"""End-to-end tests for document IDs and for updates reaching the index.

These run the real CLI commands against a fake website, a temporary SQLite
database and an in-memory Qdrant, because the bugs were in how the stages
fit together rather than in any single stage.
"""

from __future__ import annotations

import asyncio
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
from green_gov_rag.api.services import monitoring_service
from green_gov_rag.config import settings
from green_gov_rag.etl import db_writer
from green_gov_rag.etl.sources.base import ChangeDetectionResult, DiscoveredDocument
from green_gov_rag.etl.sources.cer_emissions import CEREmissionsSource
from green_gov_rag.etl.sources.factory import DocumentSourceFactory
from green_gov_rag.etl.storage_adapter import ETLStorageAdapter
from green_gov_rag.models import Chunk, DocumentFile
from green_gov_rag.models.document_version import DocumentVersion
from green_gov_rag.types import VectorStoreType

URL_A = "https://council-a.example.gov.au/Tree-Policy.pdf"
URL_B = "https://council-b.example.gov.au/Tree-Policy.pdf"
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

    def get(self, url, **_):
        """Answer a GET request."""
        if url not in self.pages:  # includes analytics sent by `unstructured`
            return self._response(url, 404)
        self.downloads += 1
        return self._response(url, 200, self.pages[url])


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
    for module in (cli, db_writer, monitoring_service):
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


# --- Monitoring -----------------------------------------------------------


class MonitoredSource:
    """A source that reports one document and a fixed check result."""

    changed = False

    def get_document_id(self, url: str) -> str:
        """Use the real ID scheme."""
        return _document_id(url)

    async def check_for_updates(self, known: dict) -> ChangeDetectionResult:
        """Record what monitoring knows and return the configured result."""
        self.known = known
        return ChangeDetectionResult(
            has_changed=self.changed,
            change_type="updated" if self.changed else "unchanged",
        )


def test_monitoring_recognises_ingested_documents(pipeline):
    """Monitoring must use ingest's IDs, and leave versions to ingest."""
    service = monitoring_service.MonitoringService()
    source = MonitoredSource()
    discovered = DiscoveredDocument(url=URL_A, title="Tree Policy")

    def check() -> str | None:
        return asyncio.run(
            service._check_document_change(source, "test", discovered)  # type: ignore[arg-type]
        ).change_type

    assert check() == "new"

    pipeline.site.pages = {URL_A: page("Rule one.")}
    pipeline.configure(entry(URL_A))
    pipeline.ingest()
    assert check() == "unchanged"
    assert source.known["content_hash"] == pipeline.rows(DocumentFile)[0].content_hash
    assert source.known["metadata"]["etag"]

    source.changed = True
    assert check() == "updated"
    assert len(pipeline.rows(DocumentVersion)) == 1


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


def test_failed_source_fails_monitoring(pipeline, monkeypatch):
    """A source that can't be checked must not look like 'no changes'."""

    async def monitor(_self, _source_type):
        raise RuntimeError("site down")

    service = monitoring_service.MonitoringService
    monkeypatch.setattr(service, "monitor_source", monitor)
    monkeypatch.setattr(
        monitoring_service.DocumentSourceRegistry,
        "get_all_sources",
        lambda _: {"cer_emissions": CEREmissionsSource},
    )
    asyncio.set_event_loop(asyncio.new_event_loop())
    result = CliRunner().invoke(cli.app, ["etl", "monitor"])
    assert result.exit_code == 1
    assert "1 source(s) failed" in result.output


def test_monitoring_nothing_is_a_failure(pipeline, monkeypatch):
    """With no sources to check, 'no changes' would be misleading."""
    monkeypatch.setattr(
        monitoring_service.DocumentSourceRegistry, "get_all_sources", lambda _: {}
    )
    asyncio.set_event_loop(asyncio.new_event_loop())
    assert exit_code("etl", "monitor") == 1


def test_monitoring_reindexes_only_changed_documents(pipeline, monkeypatch):
    """`--trigger-etl` must not add unchanged documents a second time."""
    pipeline.site.pages = {URL_A: page("Rule A."), URL_B: page("Rule B.")}
    pipeline.configure(entry(URL_A, "A"), entry(URL_B, "B"))
    pipeline.load()
    pipeline.index()

    changed = _document_id(URL_A)

    async def monitor(_self):
        return {
            "sources_checked": 1,
            "total_updated": 1,
            "changed_document_ids": [changed],
        }

    class FakePipeline:
        def __init__(self, **_):
            pass

        def load_and_parse_documents(self, _path):
            return []

        def auto_tag_documents(self, documents):
            return documents

        def chunk_documents(self, _documents):
            return [
                {
                    "content": text,
                    "metadata": {"document_id": doc_id, "file_id": doc_id},
                }
                for text, doc_id in (
                    ("Rule A amended.", changed),
                    ("Rule B.", _document_id(URL_B)),
                )
            ]

    monkeypatch.setattr(
        monitoring_service.MonitoringService, "monitor_all_sources", monitor
    )
    monkeypatch.setattr(cli, "EnhancedETLPipeline", FakePipeline)
    monkeypatch.setattr(settings, "vector_store_type", VectorStoreType.QDRANT)
    asyncio.set_event_loop(asyncio.new_event_loop())
    pipeline.run("etl", "monitor", "--trigger-etl")

    texts = sorted(point["page_content"] for point in pipeline.points())
    assert texts == ["Rule A amended.", "Rule B."]
