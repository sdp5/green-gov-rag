"""End-to-end tests for document IDs and for updates reaching the index.

These run the real CLI commands against a fake website, a temporary SQLite
database and an in-memory Qdrant, because the bugs were in how the stages
fit together rather than in any single stage.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import fitz
import pytest
import requests
import yaml
from langchain_core.embeddings import DeterministicFakeEmbedding
from qdrant_client import QdrantClient
from sqlmodel import Session, SQLModel, create_engine, select
from typer.testing import CliRunner

from green_gov_rag import cli
from green_gov_rag.config import settings
from green_gov_rag.etl import db_writer
from green_gov_rag.etl.parsers import docling_parser, layout_parser
from green_gov_rag.etl.sources.factory import DocumentSourceFactory
from green_gov_rag.etl.storage_adapter import ETLStorageAdapter
from green_gov_rag.models import Chunk, DocumentFile
from green_gov_rag.models.document_version import DocumentVersion

URL_A = "https://council-a.example.gov.au/Tree-Policy.pdf"
URL_B = "https://council-b.example.gov.au/Tree-Policy.pdf"
URL_C = "https://council-c.example.gov.au/Tree-Policy.pdf"
REGISTER_API = "https://api.prod.legislation.gov.au/v1"
ACT = "https://www.legislation.gov.au/C2004A00001/latest/text/original/pdf"
CHANGED_DOCS = "chunks/changed_docs.json"


def page(*clauses: str) -> bytes:
    """Build an HTML document large enough to pass content validation."""
    body = "".join(f"<p>{clause}</p>" for clause in clauses)
    padding = f"<!-- {'x' * 600} -->"
    return f"<html><body>{body}</body></html>{padding}".encode()


def pdf(*clauses: str) -> bytes:
    """Build a PDF with one clause per page."""
    document = fitz.open()
    for clause in clauses:
        document.new_page().insert_text((72, 72), clause)
    return document.tobytes()


def act_url(start: str) -> str:
    """Return the address of one compilation of the test Act."""
    return ACT.replace("latest", f"{start}/{start}")


def entry(url: str, title: str = "Tree Policy", **overrides) -> dict:
    """Build a documents_config.yml entry."""
    return {
        "title": title,
        "source_url": "https://example.gov.au",
        "download_urls": [url],
        "jurisdiction": "local",
        "category": "policy",
        "topic": "trees",
        "region": "SA",
        "spatial_metadata": {"spatial_scope": "local", "state": "SA"},
        **overrides,
    }


class FakeSite:
    """Serves pages to `requests`, with an ETag unless told otherwise."""

    def __init__(self):
        self.pages: dict[str, bytes] = {}
        self.validators = True
        self.head_status = 200
        self.downloads = 0
        self.register: tuple[str, int] | None = None
        self.in_force: str | None = None  # if later than the newest PDF

    def _response(self, url: str, status: int, body: bytes = b"") -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response._content = body
        response.url = url
        if self.validators and url in self.pages:
            response.headers["ETag"] = str(hash(self.pages[url]))
            response.headers["Content-Length"] = str(len(self.pages[url]))
        return response

    def head(self, url, **_):
        """Answer a HEAD request."""
        return self._response(url, self.head_status)

    def get(self, url, params=None, **_):
        """Answer a GET request."""
        if url.startswith(REGISTER_API):
            return self._register_response(url, params["$filter"])
        if url not in self.pages:
            return self._response(url, 404)
        self.downloads += 1
        return self._response(url, 200, self.pages[url])

    def publish(self, start: str, *volumes: str) -> None:
        """Make a compilation of the test Act the one in force."""
        self.register = (start, len(volumes))
        for number, text in enumerate(volumes, 1):
            suffix = f"/{number}" if len(volumes) > 1 else ""
            self.pages[act_url(start) + suffix] = pdf(text)

    def _register_response(self, url: str, query: str) -> requests.Response:
        """Answer like the Federal Register of Legislation's API."""
        if not self.register:
            return self._response(url, 503)
        start, volumes = self.register
        rows: list[dict] = []
        if "C2004A00001" in query:
            if url.endswith("/versions"):
                start = self.in_force or start
            elif f"start eq {start}" not in query and "start le" not in query:
                volumes = 0
            version = {"start": f"{start}T00:00:00", "retrospectiveStart": start}
            numbers = range(1, volumes + 1) if volumes > 1 else [0] * volumes
            rows = (
                [version]
                if url.endswith("/versions")
                else [{**version, "volumeNumber": n} for n in reversed(numbers)]
            )
        return self._response(url, 200, json.dumps({"value": rows}).encode())


class Pipeline:
    """Runs CLI stages and exposes what ended up in the database and index."""

    def __init__(self, tmp_path, site, engine, qdrant):
        self.site, self.engine, self.qdrant = site, engine, qdrant
        self.config = tmp_path / "documents.yml"
        self.adapter = ETLStorageAdapter()

    def configure(self, *entries: dict) -> None:
        """Write the document config."""
        self.config.write_text(yaml.safe_dump({"documents": list(entries)}))

    def run(self, *args: str) -> str:
        """Run one CLI command and return its output."""
        result = CliRunner().invoke(cli.app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    def ingest(self) -> None:
        """Run only the download stage."""
        self.run("etl", "ingest", "--config", str(self.config))

    def load(self) -> None:
        """Run every stage up to the database."""
        self.ingest()
        self.run("etl", "parse")
        self.run("etl", "chunk", "--chunk-size", "60", "--chunk-overlap", "0")
        self.run("db", "load-chunks")

    def index(self, *args: str) -> str:
        """Run the index stage."""
        return self.run("rag", "index", "--vector-store", "qdrant", *args)

    def rows(self, model) -> list:
        """Return every row of a table."""
        with Session(self.engine) as session:
            return list(session.exec(select(model)).all())

    def points(self) -> list[dict]:
        """Return every indexed point's payload."""
        found, _ = self.qdrant.scroll("greengovrag", limit=1000)
        return [point.payload for point in found]

    def indexed_text(self) -> str:
        """Return all indexed text."""
        return " ".join(point["page_content"] for point in self.points())

    def changed(self) -> list[str]:
        """Return the document IDs waiting to be indexed."""
        return self.adapter.read_json(CHANGED_DOCS)["changed_document_ids"]


@pytest.fixture()
def pipeline(tmp_path, monkeypatch):
    """A pipeline with isolated storage, database, website and vector store."""
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    SQLModel.metadata.create_all(engine)
    for module in (cli, db_writer):
        monkeypatch.setattr(module, "engine", engine)

    monkeypatch.setattr(settings, "cloud_provider", "local")
    monkeypatch.setattr(settings, "local_storage_path", str(tmp_path / "storage"))
    monkeypatch.chdir(tmp_path)

    site = FakeSite()
    monkeypatch.setattr(requests, "get", site.get)
    monkeypatch.setattr(requests, "head", site.head)
    monkeypatch.setattr("time.sleep", lambda _: None)
    # `rag index` reconfigures the root logger onto CliRunner's short-lived stream
    monkeypatch.setattr("logging.basicConfig", lambda **_: None)

    class FakeEmbedder:
        def __init__(self, **_):
            self.embedder = DeterministicFakeEmbedding(size=8)

    monkeypatch.setattr(cli, "ChunkEmbedder", FakeEmbedder)
    qdrant = QdrantClient(":memory:")
    with patch("qdrant_client.QdrantClient", return_value=qdrant), patch(
        "langchain_qdrant.qdrant.QdrantClient", return_value=qdrant
    ):
        yield Pipeline(tmp_path, site, engine, qdrant)


# --- Document IDs ---------------------------------------------------------


def _document_id(url: str, **overrides) -> str:
    source = DocumentSourceFactory().create_source(entry(url, **overrides))
    return source.get_document_id(url)


def test_document_id_depends_only_on_the_url():
    """Editing an entry's title or category must not orphan its document."""
    assert _document_id(URL_A) == _document_id(URL_A, topic="other", title="Renamed")
    assert _document_id(URL_A) != _document_id(URL_B)


def test_document_id_is_a_safe_filename_stem():
    """IDs name files, and a dot would be taken for an extension."""
    doc_id = _document_id("https://x.gov.au/a%20b/2017.24.auth.pdf?v=1.2")
    assert doc_id.replace("_", "").isalnum()


def test_same_filename_on_two_sites_stays_two_documents(pipeline):
    """Two councils' Tree-Policy.pdf must not overwrite each other."""
    pipeline.site.pages = {
        URL_A: page("Council A rule."),
        URL_B: page("Council B rule."),
    }
    pipeline.configure(entry(URL_A, "A"), entry(URL_B, "B"))

    pipeline.load()
    pipeline.index()

    assert len(pipeline.rows(DocumentFile)) == 2
    assert "Council A" in pipeline.indexed_text()
    assert "Council B" in pipeline.indexed_text()


def test_url_listed_twice_is_ingested_once(pipeline):
    """The first entry owns a shared URL, and the clash is reported."""
    pipeline.site.pages = {URL_A: page("Shared rule.")}
    pipeline.configure(entry(URL_A, "First"), entry(URL_A, "Second", topic="other"))

    pipeline.ingest()
    pipeline.run("etl", "parse")

    assert pipeline.site.downloads == 1
    assert len(pipeline.adapter.list_inbound_files([".html"])) == 1
    assert len(pipeline.rows(DocumentFile)) == 1


def test_one_id_is_used_in_every_stage(pipeline):
    """Citation checks look up versions by the file_id stored in the index."""
    pipeline.site.pages = {URL_A: page("Rule one.")}
    pipeline.configure(entry(URL_A))
    pipeline.load()
    pipeline.index()

    doc_id = _document_id(URL_A)
    metadata = pipeline.points()[0]["metadata"]
    assert metadata["file_id"] == metadata["document_id"] == doc_id
    assert [f.id for f in pipeline.rows(DocumentFile)] == [doc_id]
    assert {c.file_id for c in pipeline.rows(Chunk)} == {doc_id}
    assert {v.file_id for v in pipeline.rows(DocumentVersion)} == {doc_id}
    assert all(c.embedding_model for c in pipeline.rows(Chunk))


# --- Updates --------------------------------------------------------------


def test_updated_document_replaces_the_old_one_everywhere(pipeline):
    """An amended regulation must replace the old text, not sit beside it."""
    old = page(*(f"Old clause number {i} about clearing trees." for i in range(6)))
    pipeline.site.pages = {URL_A: old, URL_B: page("Unrelated rule.")}
    pipeline.configure(entry(URL_A, "A"), entry(URL_B, "B"))
    pipeline.load()
    pipeline.index()
    assert "Old clause" in pipeline.indexed_text()

    pipeline.site.pages[URL_A] = page("New clause.")
    pipeline.load()
    assert pipeline.changed() == [_document_id(URL_A)]
    output = pipeline.index()
    assert "Indexing mode: delta" in output
    assert "building the full index" not in output
    assert "Loaded 1 chunks" in output

    text = pipeline.indexed_text()
    assert "New clause" in text
    assert "Old clause" not in text
    assert text.count("Unrelated rule") == 1
    assert not [c for c in pipeline.rows(Chunk) if "Old clause" in c.text]
    versions = [
        v for v in pipeline.rows(DocumentVersion) if v.file_id == _document_id(URL_A)
    ]
    assert [(v.version_number, v.is_current) for v in versions] == [
        (1, False),
        (2, True),
    ]


@pytest.mark.parametrize("build", [page, pdf])
def test_rerun_without_changes_does_nothing(pipeline, build):
    """A daily run with no updates must not re-embed or add versions."""
    pipeline.site.pages = {URL_A: build("Rule one.", "Rule two.")}
    pipeline.configure(entry(URL_A))
    pipeline.load()
    pipeline.index()
    points = len(pipeline.points())

    pipeline.load()

    assert pipeline.site.downloads == 1
    assert pipeline.changed() == []
    assert "Skipping indexing" in pipeline.index()
    assert len(pipeline.points()) == points
    assert len(pipeline.rows(DocumentVersion)) == 1


def test_changes_wait_until_they_are_indexed(pipeline):
    """A second load before indexing must not lose the first one's changes."""
    pipeline.site.pages = {URL_A: page("Rule one.")}
    pipeline.configure(entry(URL_A))
    pipeline.load()
    pipeline.load()

    assert pipeline.changed() == [_document_id(URL_A)]
    pipeline.index()
    assert pipeline.changed() == []


def test_failed_delete_does_not_add_duplicates(pipeline):
    """If old vectors can't be removed, stop and keep the change pending."""
    pipeline.site.pages = {URL_A: page("Rule one.")}
    pipeline.configure(entry(URL_A))
    pipeline.load()
    pipeline.index()
    points = len(pipeline.points())
    pipeline.site.pages[URL_A] = page("Rule two.")
    pipeline.load()

    with patch.object(pipeline.qdrant, "delete", side_effect=RuntimeError("down")):
        result = CliRunner().invoke(
            cli.app, ["rag", "index", "--vector-store", "qdrant"]
        )

    assert result.exit_code == 1, result.output
    assert len(pipeline.points()) == points
    assert pipeline.changed() == [_document_id(URL_A)]


def test_missing_collection_is_built_from_every_document(pipeline):
    """With no collection, a change list must not limit what gets indexed."""
    pipeline.site.pages = {URL_A: page("Rule A."), URL_B: page("Rule B.")}
    pipeline.configure(entry(URL_A, "A"), entry(URL_B, "B"))
    pipeline.load()
    pipeline.adapter.write_json(
        CHANGED_DOCS, {"changed_document_ids": [_document_id(URL_A)]}
    )

    pipeline.index()

    assert "Rule A" in pipeline.indexed_text()
    assert "Rule B" in pipeline.indexed_text()


# --- Change detection -----------------------------------------------------


def test_update_is_found_when_server_sends_no_validators(pipeline):
    """Without ETag, date or size, only downloading can reveal a change."""
    pipeline.site.validators = False
    pipeline.site.pages = {URL_A: page("Rule one.")}
    pipeline.configure(entry(URL_A))
    pipeline.ingest()

    pipeline.ingest()
    assert len(pipeline.rows(DocumentVersion)) == 1

    pipeline.site.pages[URL_A] = page("Rule two.")
    pipeline.ingest()
    assert len(pipeline.rows(DocumentVersion)) == 2


def test_update_is_found_in_cloud_storage(pipeline, monkeypatch):
    """Cloud storage has no local path, which used to mean never updating."""
    storage = type(pipeline.adapter.storage)
    monkeypatch.setattr(storage, "get_local_path", lambda *_: None)
    pipeline.site.pages = {URL_A: page("Rule one.")}
    pipeline.configure(entry(URL_A))
    pipeline.load()
    first_hash = pipeline.rows(DocumentFile)[0].content_hash

    pipeline.load()
    assert pipeline.rows(DocumentFile)[0].content_hash == first_hash

    pipeline.site.pages[URL_A] = page("Rule two.")
    pipeline.load()
    pipeline.index()
    assert "Rule two" in pipeline.indexed_text()


def test_failed_update_keeps_the_stored_copy(pipeline):
    """A broken download must not destroy the last good version."""
    pipeline.site.pages = {URL_A: page("Rule one.")}
    pipeline.configure(entry(URL_A))
    pipeline.ingest()
    [key] = pipeline.adapter.list_inbound_files([".html"])
    good_hash = pipeline.rows(DocumentFile)[0].content_hash

    pipeline.site.pages[URL_A] = b""
    assert exit_code("etl", "ingest", "--config", str(pipeline.config)) == 1

    assert b"Rule one" in pipeline.adapter.ensure_local(key).read_bytes()
    assert pipeline.rows(DocumentFile)[0].content_hash == good_hash


def test_each_file_keeps_its_own_topics(pipeline):
    """Files of one entry can be about different things, in search and on the page."""
    pipeline.site.pages = {URL_A: page("Heritage."), URL_B: page("Climate.")}
    pipeline.site.publish("2025-01-01", "Old clause.")
    topics = {URL_A: ["heritage"], ACT: ["water"]}
    pipeline.configure(
        entry(
            URL_A,
            download_urls=[URL_A, URL_B, ACT],
            topics=["climate"],
            file_topics=topics,
        )
    )
    expected = {
        _document_id(URL_A): ["heritage"],
        _document_id(URL_B): ["climate"],
        _document_id(ACT): ["water"],
    }

    pipeline.ingest()
    saved = {f.id: f.file_metadata for f in pipeline.rows(DocumentFile)}
    assert saved == {name: {"topics": found} for name, found in expected.items()}

    pipeline.load()
    pipeline.index()
    saved = {f.id: f.file_metadata for f in pipeline.rows(DocumentFile)}
    assert saved == {name: {"topics": found} for name, found in expected.items()}
    searched = {
        p["metadata"]["file_id"]: p["metadata"]["topics"] for p in pipeline.points()
    }
    assert searched == expected


# --- Current federal legislation -------------------------------------------


def test_new_compilation_replaces_the_old_one(pipeline):
    """A dated link would never change, so the register is asked each time."""
    pipeline.site.publish("2025-01-01", "Old clause.")
    pipeline.configure(entry(ACT))
    pipeline.load()
    pipeline.index()
    assert pipeline.points()[0]["metadata"]["source_pdf_url"] == act_url("2025-01-01")

    pipeline.site.publish("2026-01-01", "New clause.")
    pipeline.load()
    pipeline.index()

    [point] = pipeline.points()
    assert "New clause" in point["page_content"]
    assert point["metadata"]["source_pdf_url"] == act_url("2026-01-01")
    assert point["metadata"]["file_id"] == _document_id(ACT)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (["One.", "Two."], ["One.", "Two amended.", "Three."]),
        (["One.", "Two.", "Three."], ["One and two."]),
        (["One."], ["One.", "Two."]),
        (["One.", "Two.", "Three."], ["One.", "Two."]),
    ],
)
def test_volumes_can_be_added_and_dropped(pipeline, before, after):
    """Text from a volume that no longer exists must leave every store."""
    pipeline.site.publish("2025-01-01", *before)
    pipeline.configure(entry(ACT))
    pipeline.load()
    pipeline.index()
    assert len(pipeline.points()) == len(before)

    pipeline.site.publish("2026-01-01", *after)
    pipeline.load()
    pipeline.index()

    indexed = sorted(point["page_content"].strip() for point in pipeline.points())
    assert indexed == sorted(after)
    assert sorted(chunk.text.strip() for chunk in pipeline.rows(Chunk)) == sorted(after)
    assert len(pipeline.rows(DocumentFile)) == len(after)
    assert len(pipeline.adapter.list_inbound_files([".pdf"])) == len(after)


def test_dropped_volume_alone_is_removed_from_the_index(pipeline):
    """A run with nothing to add must still delete."""
    pipeline.site.publish("2025-01-01", "One.", "Two.", "Three.")
    pipeline.configure(entry(ACT))
    pipeline.load()
    pipeline.index()

    pipeline.site.publish("2025-01-01", "One.", "Two.")
    pipeline.load()
    pipeline.index()
    assert len(pipeline.points()) == 2


def test_latest_pdf_is_used_until_a_new_one_is_published(pipeline):
    """The register can list a version in force before it has a PDF."""
    pipeline.site.publish("2025-01-01", "One.")
    pipeline.site.in_force = "2026-01-01"
    pipeline.configure(entry(ACT))
    pipeline.ingest()
    [stored] = pipeline.rows(DocumentFile)
    assert stored.file_url == act_url("2025-01-01")


@pytest.mark.parametrize("register", [None, ("2026-01-01", 0)])
def test_failed_lookup_keeps_the_stored_act(pipeline, register):
    """If the register is down or empty, keep the Act and report the problem."""
    pipeline.site.publish("2025-01-01", "One.", "Two.")
    pipeline.configure(entry(ACT))
    pipeline.ingest()

    pipeline.site.register = register
    if register:
        pipeline.site._register_response = lambda url, _: pipeline.site._response(
            url, 200, b'{"value": []}'
        )
    assert exit_code("etl", "ingest", "--config", str(pipeline.config)) == 1
    assert len(pipeline.adapter.list_inbound_files([".pdf"])) == 2


# --- Failures -------------------------------------------------------------


def exit_code(*args: str) -> int:
    """Run one CLI command and return its exit code."""
    return CliRunner().invoke(cli.app, list(args)).exit_code


def test_failed_download_fails_ingest_but_keeps_the_rest(pipeline):
    """One missing page must be reported, and must not block other documents."""
    pipeline.site.pages = {URL_A: page("Rule A.")}
    pipeline.configure(entry(URL_B, "B"), entry(URL_A, "A"))
    ingest = ("etl", "ingest", "--config", str(pipeline.config))

    assert exit_code(*ingest) == 1
    assert len(pipeline.adapter.list_inbound_files([".html"])) == 1

    # After three identical failures it is left to the dashboard
    assert exit_code(*ingest) == 1
    assert exit_code(*ingest) == 1
    assert exit_code(*ingest) == 0


def test_invalid_config_entry_fails_ingest(pipeline):
    """An entry that can't be ingested must not look like success."""
    pipeline.configure(entry(URL_A, spatial_metadata={}))
    assert exit_code("etl", "ingest", "--config", str(pipeline.config)) == 1


def test_database_failure_fails_ingest(pipeline):
    """Downloads without database records must not look like success."""
    pipeline.site.pages = {URL_A: page("Rule A.")}
    pipeline.configure(entry(URL_A))
    SQLModel.metadata.drop_all(pipeline.engine)
    assert exit_code("etl", "ingest", "--config", str(pipeline.config)) == 1


@pytest.mark.parametrize(
    ("command", "broken"),
    [
        (("etl", "parse"), "parse_file_structured"),
        (("etl", "chunk"), "TextChunker.chunk_with_hierarchy"),
        (("db", "load-chunks"), "replace_chunks"),
    ],
)
def test_stage_fails_if_any_document_does(pipeline, monkeypatch, command, broken):
    """Each stage must process what it can and still report the failure."""
    pipeline.site.pages = {URL_A: page("Rule A."), URL_B: page("Rule B.")}
    pipeline.configure(entry(URL_A, "A"), entry(URL_B, "B"))
    pipeline.ingest()
    for earlier in (("etl", "parse"), ("etl", "chunk"), ("db", "load-chunks")):
        if earlier == command:
            break
        pipeline.run(*earlier)

    owner, _, name = broken.rpartition(".")
    target = getattr(cli, owner) if owner else cli
    original = getattr(target, name)
    calls: list[int] = []

    def fail_first(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("broken document")
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, fail_first)
    assert exit_code(*command) == 1
    assert len(calls) == 2
    assert exit_code(*command) == 0  # only the failed document is left


# --- Parsing in parallel --------------------------------------------------


def parsed(pipeline) -> dict[str, list]:
    """Return every parsed document by URL."""
    adapter = pipeline.adapter
    keys = adapter.list_files_by_prefix("processed/", suffix="_parsed.json")
    return {
        elements[0]["metadata"]["source_pdf_url"]: elements
        for elements in map(adapter.read_json, keys)
    }


def break_rule_a(monkeypatch, action) -> None:
    """Run `action` in place of parsing the document that contains Rule A."""
    original = cli.parse_file_structured

    def parse(path, **kwargs):
        if b"Rule A" in Path(path).read_bytes():
            action()
        return original(path, **kwargs)

    monkeypatch.setattr(cli, "parse_file_structured", parse)


@pytest.fixture()
def three_documents(pipeline):
    """A pipeline with three downloaded documents, Rule A to Rule C."""
    pipeline.site.pages = {
        url: page(f"Rule {name}.") for url, name in zip((URL_A, URL_B, URL_C), "ABC")
    }
    pipeline.configure(*(entry(url, url) for url in pipeline.site.pages))
    pipeline.ingest()
    return pipeline


@pytest.mark.parametrize("option", [("--workers", "2"), ("-w", "3")])
def test_workers_parse_in_other_processes(three_documents, monkeypatch, option):
    """The option must do more than be accepted."""

    def report_process(path, base_metadata, **_):
        return [{"content": str(os.getpid()), "metadata": base_metadata}]

    monkeypatch.setattr(cli, "parse_file_structured", report_process)
    three_documents.run("etl", "parse", *option)
    processes = {e[0]["content"] for e in parsed(three_documents).values()}
    assert processes and str(os.getpid()) not in processes


@pytest.mark.parametrize("workers", ["2", "8"], ids=["fewer", "more than documents"])
def test_workers_give_the_same_result_as_one(three_documents, workers):
    """Citations and text can't depend on how many workers there were."""
    three_documents.run("etl", "parse")
    expected = parsed(three_documents)
    for key in three_documents.adapter.list_files_by_prefix("processed/"):
        three_documents.adapter.storage.delete_file(
            three_documents.adapter.container, key
        )
    assert not parsed(three_documents)

    three_documents.run("etl", "parse", "--workers", workers)
    assert len(expected) == 3
    assert parsed(three_documents) == expected


@pytest.mark.parametrize("workers", ["1", "2"])
def test_only_an_amended_document_is_parsed_again(three_documents, workers):
    """An amended law must replace the old text; the rest is left alone."""
    three_documents.run("etl", "parse", "--workers", workers)
    three_documents.site.pages[URL_A] = page("Rule A, amended.")
    three_documents.ingest()
    output = three_documents.run("etl", "parse", "--workers", workers)
    assert "Skipped 2 already-parsed" in output
    assert "amended" in json.dumps(parsed(three_documents)[URL_A])


@pytest.mark.parametrize("workers", ["1", "2"])
@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (RuntimeError("broken document"), "broken document"),
        (MemoryError(), "MemoryError"),
        (RuntimeError("can't be sent", lambda: None), "can't be sent"),
    ],
    ids=["with a message", "without a message", "can't leave its process"],
)
def test_a_failed_document_is_reported(
    three_documents, monkeypatch, workers, error, shown
):
    """One bad document fails the run, but not the other documents."""
    parse = ["etl", "parse", "--workers", workers]

    def fail():
        raise error

    with monkeypatch.context() as patched:
        break_rule_a(patched, fail)
        result = CliRunner().invoke(cli.app, parse)
    assert result.exit_code == 1
    assert shown in result.output
    assert set(parsed(three_documents)) == {URL_B, URL_C}
    three_documents.run(*parse)
    assert set(parsed(three_documents)) == {URL_A, URL_B, URL_C}


@pytest.mark.parametrize(
    "die",
    [lambda: os.kill(os.getpid(), signal.SIGKILL), lambda: os._exit(1)],
    ids=["killed", "exits"],
)
def test_lost_worker_fails_only_its_own_document(three_documents, monkeypatch, die):
    """Running out of memory kills a worker without raising anything."""

    def too_slow(*_):
        raise TimeoutError("parse hung after its worker was killed")

    previous = signal.signal(signal.SIGALRM, too_slow)
    signal.alarm(60)
    try:
        break_rule_a(monkeypatch, die)
        result = CliRunner().invoke(cli.app, ["etl", "parse", "--workers", "2"])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert result.exit_code == 1
    assert "✗ 1 failed" in result.output
    assert "out of memory" in result.output
    assert set(parsed(three_documents)) == {URL_B, URL_C}


@pytest.mark.parametrize("text", ["green_gov_rag[pdf]", "[red]", "[/closed]"])
def test_square_brackets_in_an_error_are_shown(three_documents, monkeypatch, text):
    """The console reads them as styling: they vanish, or stop the command."""

    def fail():
        raise RuntimeError(text)

    break_rule_a(monkeypatch, fail)
    result = CliRunner().invoke(cli.app, ["etl", "parse"])
    assert text in result.output
    assert "Parsed 2 documents" in result.output


@pytest.mark.parametrize(
    ("workers", "message"),
    [
        ("0", "not in the range"),
        ("-1", "not in the range"),
        ("1.5", "not a valid integer"),
        ("two", "not a valid integer"),
    ],
)
def test_workers_must_be_a_positive_whole_number(workers, message):
    """Zero would otherwise mean something different on each machine."""
    result = CliRunner().invoke(cli.app, ["etl", "parse", "--workers", workers])
    assert result.exit_code == 2
    assert message in result.output


URL_PDF = "https://example.gov.au/plan.pdf"


@pytest.fixture()
def one_pdf(pipeline):
    """A pipeline with one downloaded PDF."""
    pipeline.site.pages = {URL_PDF: pdf("Read by the simpler parser.")}
    pipeline.configure(entry(URL_PDF))
    pipeline.ingest()
    return pipeline


@pytest.fixture()
def docling(monkeypatch):
    """Replace Docling, whose models are a large download. Lists what it read."""
    read = []

    def parse(_, path, metadata):
        read.append(Path(path).name)
        return [
            {
                "content": f"Docling: {page.get_text()}",
                "metadata": {
                    **metadata,
                    "page_number": number,
                    "page_range": [number, number],
                },
            }
            for number, page in enumerate(fitz.open(path), 1)
            if page.get_text().strip()
        ]

    monkeypatch.setattr(docling_parser.DoclingPDFParser, "parse_with_structure", parse)
    return read


def test_a_new_parser_reads_every_pdf_again(one_pdf, docling, monkeypatch):
    """Documents read by an older parser would otherwise keep its mistakes."""
    one_pdf.run("etl", "parse")
    one_pdf.run("etl", "chunk")
    assert "Skipped 1" in one_pdf.run("etl", "parse")
    assert len(docling) == 1

    monkeypatch.setattr(layout_parser, "PDF_PARSER_VERSION", "newer")
    one_pdf.run("etl", "parse")
    assert len(docling) == 2
    assert "Chunked 1 documents" in one_pdf.run("etl", "chunk")


@pytest.mark.parametrize("setting", [None, "3"])
def test_workers_share_the_processors(monkeypatch, setting):
    """Docling takes four threads each, so several workers would compete."""
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.delenv("DOCLING_NUM_THREADS", raising=False)
    if setting:
        monkeypatch.setenv("DOCLING_NUM_THREADS", setting)

    def report_threads():
        raise RuntimeError(os.environ["DOCLING_NUM_THREADS"])

    monkeypatch.setattr(cli, "ETLStorageAdapter", report_threads)
    for workers, share in ((2, "4"), (8, "1"), (16, "1")):
        [(_, result)] = cli._parse_in_parallel(["a.pdf"], workers)
        assert result.error == (setting or share)
    assert os.environ.get("DOCLING_NUM_THREADS") == setting


@pytest.mark.parametrize("workers", ["1", "2"])
@pytest.mark.parametrize("error", [MemoryError(), OSError("no models")], ids=repr)
def test_the_simpler_parser_is_only_a_stopgap(
    one_pdf, docling, monkeypatch, workers, error
):
    """After a passing problem, the next run must use the main parser."""

    def fail(*_, **__):
        raise error

    with monkeypatch.context() as patched:
        patched.setattr(docling_parser.DoclingPDFParser, "parse_with_structure", fail)
        output = one_pdf.run("etl", "parse", "--workers", workers)
    assert "1 document(s) read by the simpler parser" in output
    assert "simpler parser." in parsed(one_pdf)[URL_PDF][0]["content"]

    assert "simpler" not in one_pdf.run("etl", "parse", "--workers", workers)
    assert parsed(one_pdf)[URL_PDF][0]["content"].startswith("Docling: ")


@pytest.mark.parametrize("unsaved", ["_parsed.json", ".metadata.json"])
def test_output_that_was_not_saved_is_a_failure(one_pdf, docling, monkeypatch, unsaved):
    """Some storage errors have no message, and nothing may look finished."""
    write_json = ETLStorageAdapter.write_json

    def fail(self, key, data):
        if key.endswith(unsaved):
            raise OSError
        write_json(self, key, data)

    with monkeypatch.context() as patched:
        patched.setattr(ETLStorageAdapter, "write_json", fail)
        result = CliRunner().invoke(cli.app, ["etl", "parse"])
    assert result.exit_code == 1
    assert "OSError" in result.output
    finished = one_pdf.adapter.list_files_by_prefix(
        "processed/", suffix=".metadata.json"
    )
    assert finished == []
    assert "Parsed 1 documents" in one_pdf.run("etl", "parse")


@pytest.mark.parametrize("workers", [2, 4])
def test_ctrl_c_stops_the_workers(tmp_path, workers):
    """Otherwise every waiting document is still parsed, without a word."""
    log = tmp_path / "log"
    log.touch()
    script = f"""
import time
from green_gov_rag import cli

def parse(key):
    with open({str(log)!r}, "a") as file:
        print(key, file=file)
    time.sleep(1)

cli._parse_document = parse
list(cli._parse_in_parallel([str(n) for n in range(20)], {workers}))
"""
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", script],
        env={**os.environ, "DEBUG": "true"},
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        while not log.read_text():
            assert process.poll() is None, "the script failed to start"
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGINT)
        assert process.wait(timeout=15) != 0
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert len(log.read_text().split()) <= 2 * workers


@pytest.fixture()
def check(three_documents, tmp_path):
    """Run `etl check`, with one fact about document A."""
    path = tmp_path / "facts.yml"

    def run(page_number=None, row=("Rule A",)):
        facts = [{"page": page_number, "row": [*row]}]
        path.write_text(yaml.safe_dump([{"url": URL_A, "facts": facts}]))
        return CliRunner().invoke(cli.app, ["etl", "check", "--facts", str(path)])

    return run


def test_check_passes_and_saves_the_numbers(three_documents, check):
    """The saved numbers later feed the document's history."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    result = check()
    assert result.exit_code == 0, result.output
    saved = reports(three_documents)
    assert [report["metrics"]["chunks"] for report in saved] == [1, 1, 1]
    assert all(report["sha256"] and not report["problems"] for report in saved)


def test_check_uses_the_facts_for_that_document_only(three_documents, check):
    """One failure is named, and the other documents still pass."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    result = check(row=("Rule Z",))
    assert result.exit_code == 1
    assert "Rule Z" in result.output
    assert "1 failed" in result.output


def reports(pipeline) -> list[dict]:
    """Return every report that `etl check` saved."""
    adapter = pipeline.adapter
    return [adapter.read_json(k) for k in adapter.list_files_by_prefix("checks/")]


def test_check_fails_documents_that_were_not_chunked(three_documents, check):
    """The saved reports must say so too."""
    result = check()
    assert result.exit_code == 1
    assert "3 failed" in result.output
    assert [len(report["problems"]) for report in reports(three_documents)] == [1, 1, 1]


def test_check_replaces_an_old_report_when_it_cannot_check(three_documents, check):
    """The last good report would otherwise still vouch for the document."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    assert check().exit_code == 0
    adapter = three_documents.adapter
    for key in adapter.list_files_by_prefix("chunks/", suffix="_chunks.json"):
        adapter.ensure_local(key).write_text("[{")
    result = check()
    assert "3 failed" in result.output
    assert "aren't stored" not in result.output
    assert all(report["problems"] for report in reports(three_documents))


@pytest.mark.parametrize(
    "change", [{"title": "Renamed"}, {"region": "NSW"}, {"topics": ["water"]}]
)
def test_new_metadata_reaches_the_chunks(three_documents, check, change):
    """The file is the same, but answers would cite the old title or place."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    three_documents.configure(
        *(entry(url, **{"title": url, **change}) for url in three_documents.site.pages)
    )
    config = str(three_documents.config)
    three_documents.run("etl", "ingest", "--config", config, "--refresh-metadata")
    assert "3 failed" in check().output

    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    assert check().exit_code == 0
    [(field, value)] = change.items()
    adapter = three_documents.adapter
    for key in adapter.list_files_by_prefix("chunks/", suffix="_chunks.json"):
        assert all(c["metadata"][field] == value for c in adapter.read_json(key))


@pytest.mark.parametrize(
    "field", ["etag", "last_modified", "download_timestamp", "size_bytes"]
)
def test_a_new_download_alone_changes_nothing(three_documents, check, field):
    """Servers often change these, and parsing everything again takes hours."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    adapter = three_documents.adapter
    for key in adapter.list_files_by_prefix("inbound/", suffix=".metadata.json"):
        adapter.write_json(key, {**adapter.read_json(key), field: "new"})
    assert "Skipped 3" in three_documents.run("etl", "parse")
    assert check().exit_code == 0


def test_check_fails_files_that_nothing_can_read(three_documents, check):
    """A Word file is stored, but never parsed, so it can't be searched."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    adapter = three_documents.adapter
    for name in ("plan.docx", "plan"):
        adapter.write_json(f"inbound/{name}", "text")
        adapter.write_json(f"inbound/{name}.metadata.json", {"sha256": "x"})
    result = check()
    assert result.exit_code == 1
    assert "2 failed: plan, plan.docx" in result.output.replace("\n", " ")
    assert result.output.count("not a PDF or web page") == 2


def test_check_finds_facts_for_an_act(pipeline, tmp_path):
    """Its download address changes with each compilation; the config's doesn't."""
    path = tmp_path / "facts.yml"
    path.write_text(
        yaml.safe_dump([{"url": ACT, "facts": [{"page": 1, "row": ["Section Z"]}]}])
    )
    pipeline.configure(entry(ACT))
    for start in ("2024-01-01", "2024-07-01"):
        pipeline.site.publish(start, f"Section A, from {start}.")
        pipeline.ingest()
        pipeline.run("etl", "parse")
        pipeline.run("etl", "chunk")
        result = CliRunner().invoke(cli.app, ["etl", "check", "--facts", str(path)])
        assert "Section Z" in result.output
        assert result.exit_code == 1


def test_check_deletes_its_copy_of_each_file(three_documents, check, monkeypatch):
    """With S3 or Azure, every download would otherwise stay until the end."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    storage = type(three_documents.adapter.storage)
    monkeypatch.setattr(storage, "get_local_path", lambda *_: None)
    folders = []

    def read_pages(path):
        folders.append((path.parent, len(list(path.parent.iterdir()))))

    monkeypatch.setattr(cli, "read_pages", read_pages)
    assert check().exit_code == 0
    assert [count for _, count in folders] == [1, 1, 1]
    assert not any(folder.exists() for folder, _ in folders)


def test_removing_a_document_removes_its_report(three_documents, check):
    """It would look like a document that is still there."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    check()
    adapter = three_documents.adapter
    key = adapter.list_inbound_files(extensions=[".html"])[0]
    adapter.remove_document(Path(key).stem)
    assert len(reports(three_documents)) == 2
    assert not any(Path(key).stem in k for k in adapter.list_files_by_prefix(""))


def test_check_ignores_chunks_of_an_older_version(three_documents, check):
    """Old chunks can't vouch for an amended document."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    three_documents.site.pages[URL_A] = page("Rule A, amended.")
    three_documents.ingest()
    result = check()
    assert result.exit_code == 1
    assert "1 failed" in result.output


def test_check_needs_the_facts_file(three_documents):
    """A wrong path must not look like every fact passed."""
    result = CliRunner().invoke(cli.app, ["etl", "check", "--facts", "missing.yml"])
    assert result.exit_code != 0
    assert "missing.yml" in result.output


def test_check_compares_the_file_itself(three_documents, check):
    """An interrupted ingest leaves a new file beside its old metadata."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    adapter = three_documents.adapter
    key = adapter.list_inbound_files(extensions=[".html"])[0]
    adapter.ensure_local(key).write_bytes(page("Rule A, amended."))
    assert "1 failed" in check(row=("Rule",)).output


def test_check_does_not_trust_missing_metadata(three_documents, check):
    """Without it, nothing shows that the chunks belong to the file."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    adapter = three_documents.adapter
    for prefix in ("inbound/", "chunks/"):
        for key in adapter.list_files_by_prefix(prefix, suffix=".metadata.json"):
            adapter.ensure_local(key).unlink()
    result = check(row=("Rule Z",))
    assert result.exit_code == 1
    assert "3 failed" in result.output


def test_check_without_documents_is_an_error(pipeline, tmp_path):
    """A wrong storage folder must not look like success."""
    path = tmp_path / "facts.yml"
    path.write_text(
        yaml.safe_dump([{"url": URL_A, "facts": [{"page": 1, "row": ["Rule"]}]}])
    )
    result = CliRunner().invoke(cli.app, ["etl", "check", "--facts", str(path)])
    assert result.exit_code == 1
    assert "No documents" in result.output


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("- url: https://a\n  facts: [{page: 1, row: []}]", "row"),
        ("- url: https://a\n  facts: [{page: 1, row: [4.4]}]", " [type=string_type"),
        ("- url: [", "expected"),
    ],
    ids=["empty row", "number", "not YAML"],
)
def test_check_explains_a_mistake_in_the_facts_file(
    three_documents, tmp_path, text, message
):
    """It says what is wrong instead of printing a traceback."""
    path = tmp_path / "facts.yml"
    path.write_text(text)
    result = CliRunner().invoke(cli.app, ["etl", "check", "--facts", str(path)])
    assert result.exit_code == 2
    assert message in result.output


def test_check_carries_on_after_an_error(three_documents, check, monkeypatch):
    """One unreadable file fails, by name, and the rest are still checked."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    calls = []

    def read_pages(path):
        calls.append(path)
        if len(calls) == 1:
            msg = "broken [file]"
            raise RuntimeError(msg)

    monkeypatch.setattr(cli, "read_pages", read_pages)
    result = check(row=("Rule",))
    assert result.exit_code == 1
    assert "broken [file]" in result.output
    assert "1 failed" in result.output
    assert len(calls) == 3


def test_check_reads_a_pdf_page_by_page(pipeline, docling, tmp_path):
    """The page checks only run on PDFs, so web pages can't test them."""
    url = "https://example.gov.au/plan.pdf"
    pipeline.site.pages = {url: pdf("Rule A.", "", "Rule C.")}
    pipeline.configure(entry(url))
    pipeline.ingest()
    pipeline.run("etl", "parse")
    pipeline.run("etl", "chunk")
    path = tmp_path / "facts.yml"
    facts = [
        {"url": url, "facts": [{"page": 3, "row": ["Rule C"]}]},
        {"url": URL_B, "facts": [{"page": 1, "row": ["Rule B"]}]},
    ]
    path.write_text(yaml.safe_dump(facts))

    output = pipeline.run("etl", "check", "--facts", str(path))
    assert "no text on page 2" in output
    not_checked = output[output.index("Facts not checked") :].replace("\n", "")
    assert URL_B in not_checked
    assert url not in not_checked

    [key] = pipeline.adapter.list_files_by_prefix("checks/")
    report = pipeline.adapter.read_json(key)
    assert report.pop("sha256") == hashlib.sha256(pipeline.site.pages[url]).hexdigest()
    assert report == {
        "metrics": {
            "chunks": 1,
            "short_chunks": 1.0,
            "pages": 3,
            "text_kept": 1.0,
            "pages_without_text": 1,
            "facts": 1,
            "facts_found": 1,
        },
        "problems": [],
        "warnings": ["no text on page 2"],
    }


@pytest.mark.parametrize(
    ("parsed_as", "warning"),
    [("pymupdf", "simpler parser"), ("docling-0", "older parser")],
)
def test_check_says_when_a_document_should_be_parsed_again(
    one_pdf, docling, monkeypatch, tmp_path, parsed_as, warning
):
    """The parse only says so once, and its text may still pass every check."""
    path = tmp_path / "facts.yml"
    path.write_text(
        yaml.safe_dump([{"url": URL_B, "facts": [{"page": 1, "row": ["Rule B"]}]}])
    )
    with monkeypatch.context() as patched:
        patched.setattr(layout_parser, "PDF_PARSER_VERSION", parsed_as)
        one_pdf.run("etl", "parse")
    one_pdf.run("etl", "chunk")
    assert warning in one_pdf.run("etl", "check", "--facts", str(path))

    one_pdf.run("etl", "parse")
    one_pdf.run("etl", "chunk")
    assert "parser" not in one_pdf.run("etl", "check", "--facts", str(path))


def test_another_chunk_size_or_chunker_makes_new_chunks(three_documents, monkeypatch):
    """Web pages are the same file and parser, and would keep their old chunks."""
    three_documents.run("etl", "parse")
    three_documents.run("etl", "chunk")
    assert "Chunked 0 documents" in three_documents.run("etl", "chunk")
    for option in (
        ("--chunk-size", "500"),
        ("--chunk-size", "500", "--chunk-overlap", "9"),
    ):
        assert "Chunked 3 documents" in three_documents.run("etl", "chunk", *option)
    monkeypatch.setattr(cli, "CHUNKER_VERSION", "newer")
    assert "Chunked 3 documents" in three_documents.run("etl", "chunk", *option)
    assert "Chunked 0 documents" in three_documents.run("etl", "chunk", *option)
