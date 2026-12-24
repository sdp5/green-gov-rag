"""Tests for searching embeddings stored in PostgreSQL.

They need a PostgreSQL server with pgvector, given by TEST_POSTGRES_URL. Each
test gets its own temporary database, so nothing on the server is touched.
"""

from __future__ import annotations

import os
from unittest.mock import patch
from uuid import uuid4

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding
from sqlalchemy import create_engine, make_url, text
from sqlmodel import Session, SQLModel, select
from typer.testing import CliRunner

from green_gov_rag import cli
from green_gov_rag.config import settings
from green_gov_rag.etl import db_writer
from green_gov_rag.etl.storage_adapter import ETLStorageAdapter
from green_gov_rag.models import Chunk
from green_gov_rag.rag.agent_tools import RAGAgent
from green_gov_rag.rag.stores import pgvector_store
from green_gov_rag.rag.vector_store_factory import create_vector_store

SERVER = os.environ.get("TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not SERVER, reason="TEST_POSTGRES_URL is not set")

NSW_ACT = {
    "region": "New South Wales",
    "topic": "planning",
    "spatial_metadata": {"lga_names": ["Dubbo", "Orange"]},
}
SA_CODE = {
    "region": "South Australia",
    "topic": "vegetation",
    "spatial_metadata": {"lga_names": ["Unley"]},
}


class Index:
    """Drives the load and index commands against a temporary database."""

    def __init__(self, engine):
        self.engine = engine
        self.adapter = ETLStorageAdapter()
        self.store = create_vector_store(
            DeterministicFakeEmbedding(size=3072), store_type="pgvector"
        )

    def write(self, file_id: str, *texts: str, **metadata) -> None:
        """Write a document's chunk file, as `etl chunk` does."""
        shared = {
            "file_id": file_id,
            "sha256": "0" * 64,
            "title": file_id,
            "source_url": f"https://example.gov.au/{file_id}",
            **metadata,
        }
        self.adapter.write_json(
            f"chunks/{file_id}_chunks.json",
            [
                {"content": content, "metadata": {**shared, "chunk_id": number}}
                for number, content in enumerate(texts)
            ],
        )

    def run(self, *args: str, exit_code: int = 0) -> str:
        """Run a CLI command."""
        result = CliRunner().invoke(cli.app, list(args))
        assert result.exit_code == exit_code, result.output
        return result.output

    def load(self) -> None:
        """Load the chunk files into the database."""
        self.run("db", "load-chunks")

    def index(self, *args: str, exit_code: int = 0) -> str:
        """Index what was loaded."""
        return self.run(
            "rag", "index", "--vector-store", "pgvector", *args, exit_code=exit_code
        )

    def search(self, query: str = "anything", **filters) -> list[str]:
        """Return the text of every match."""
        found = self.store.similarity_search(query, k=50, metadata_filters=filters)
        return [document.page_content for document in found]


@pytest.fixture()
def index(tmp_path, monkeypatch):
    """Provide an index in a temporary database."""
    name = f"greengovrag_{uuid4().hex}"
    server = create_engine(SERVER, isolation_level="AUTOCOMMIT")
    with server.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    engine = create_engine(make_url(SERVER).set(database=name))
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION vector"))
    SQLModel.metadata.create_all(engine)

    for module in (cli, db_writer, pgvector_store):
        monkeypatch.setattr(module, "engine", engine)
    monkeypatch.setattr(settings, "database_url", SERVER)
    monkeypatch.setattr("logging.basicConfig", lambda **_: None)
    monkeypatch.setattr(settings, "cloud_provider", "local")
    monkeypatch.setattr(settings, "local_storage_path", str(tmp_path))
    with patch(
        "green_gov_rag.rag.embeddings.create_embeddings",
        return_value=DeterministicFakeEmbedding(size=3072),
    ):
        yield Index(engine)

    engine.dispose()
    with server.connect() as connection:
        connection.execute(text(f"DROP DATABASE {name}"))
    server.dispose()


@pytest.fixture()
def two_documents(index):
    """Provide an index holding one NSW and one SA document."""
    index.write("nsw", "Planning clause.", "Consent clause.", **NSW_ACT)
    index.write("sa", "Vegetation clause.", **SA_CODE)
    index.load()
    index.index()
    return index


def test_best_match_comes_first_with_its_metadata(two_documents):
    """Results must carry what citations are built from."""
    [best, *_] = two_documents.store.similarity_search("Consent clause.", k=2)
    assert best.page_content == "Consent clause."
    assert best.metadata["file_id"] == "nsw"
    assert best.metadata["spatial_metadata"] == NSW_ACT["spatial_metadata"]


@pytest.mark.parametrize(
    ("filters", "documents"),
    [
        ({}, {"nsw", "sa"}),
        ({"region": "South Australia"}, {"sa"}),
        ({"region": "south australia"}, set()),
        ({"region": ["South Australia", "New South Wales"]}, {"nsw", "sa"}),
        ({"region": []}, set()),
        ({"lga_names": ["Orange", "Perth"]}, {"nsw"}),
        ({"lga_names": "Unley"}, {"sa"}),
        ({"lga_names": ["Unley"], "topic": "planning"}, set()),
        ({"any_of": [{"topic": "planning"}, {"lga_names": ["Unley"]}]}, {"nsw", "sa"}),
        ({"any_of": [{"topic": "planning", "lga_names": ["Unley"]}]}, set()),
        ({"any_of": [{"region": "South Australia"}], "topic": "planning"}, set()),
        ({"any_of": []}, set()),
        ({"spatial_metadata.lga_names": "Dubbo"}, {"nsw"}),
        ({"unknown": "x"}, set()),
        ({"region": "x' OR '1'='1"}, set()),
    ],
)
def test_filters_match_like_qdrant(two_documents, filters, documents):
    """Switching store must not change which documents a filter finds."""
    found = two_documents.store.similarity_search(
        "clause", k=50, metadata_filters=filters
    )
    assert {document.metadata["file_id"] for document in found} == documents


def test_delta_replaces_only_the_changed_document(two_documents):
    """Old text must go, and other documents must not be embedded again."""
    two_documents.write("nsw", "New planning clause.", **NSW_ACT)
    two_documents.load()
    output = two_documents.index()

    assert "Processed 1 changed files, skipped 1" in output
    assert sorted(two_documents.search()) == [
        "New planning clause.",
        "Vegetation clause.",
    ]


def test_removed_document_leaves_the_index(two_documents):
    """Deleting a file's record must also remove it from search."""
    db_writer.delete_document_file("nsw")
    assert two_documents.search() == ["Vegetation clause."]


def test_full_rebuild_drops_documents_without_chunk_files(two_documents):
    """A full rebuild must hold exactly what was given to it."""
    two_documents.adapter.storage.delete_file(
        two_documents.adapter.container, "chunks/nsw_chunks.json"
    )
    two_documents.index("--mode", "full")
    assert two_documents.search() == ["Vegetation clause."]


def test_failed_rebuild_keeps_the_old_index(two_documents):
    """Wrong embedding settings must not empty a working index."""
    with patch(
        "green_gov_rag.rag.embeddings.create_embeddings",
        return_value=DeterministicFakeEmbedding(size=384),
    ):
        output = two_documents.index("--mode", "full", exit_code=1)
    assert "384" in output
    assert "3072" in output
    assert len(two_documents.search()) == 3


def test_indexing_before_loading_is_an_error(index):
    """Embeddings live on the chunk rows, so the rows must exist."""
    index.write("nsw", "Planning clause.")
    assert "load-chunks" in index.index("--mode", "full", exit_code=1)


def test_deleting_keeps_the_chunk_text(two_documents):
    """Removing a document from the index must not delete the document."""
    assert two_documents.store.delete_by_metadata({"file_id": "nsw"}) == 2
    assert two_documents.search() == ["Vegetation clause."]
    with Session(two_documents.engine) as session:
        assert len(session.exec(select(Chunk)).all()) == 3


def test_api_agent_uses_pgvector(two_documents, monkeypatch):
    """The API must open the store from settings and count its documents."""
    monkeypatch.setattr(settings, "vector_store_type", cli.VectorStoreType.PGVECTOR)
    agent = RAGAgent()
    assert agent._get_vector_store_count() == 3
    context, documents = agent.retrieve(
        "Vegetation clause.", {"region": "South Australia"}
    )
    assert "Vegetation clause." in context
    assert len(documents) == 1
