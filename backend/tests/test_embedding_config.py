"""Tests for embedding settings and rebuilding the index after a model change."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from dotenv import dotenv_values
from langchain_core.embeddings import DeterministicFakeEmbedding
from qdrant_client import QdrantClient

from green_gov_rag.rag.embeddings import create_embeddings, validate_embedding_config
from green_gov_rag.rag.stores.qdrant_store import QdrantVectorStore
from green_gov_rag.rag.vector_store_factory import create_vector_store

REPO_ROOT = Path(__file__).resolve().parents[2]
CHUNKS = [{"content": f"clause {i}", "metadata": {"n": i}} for i in range(3)]


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("azure_openai", "BAAI/bge-large-en-v1.5"),
        ("openai", "sentence-transformers/all-MiniLM-L6-v2"),
        ("huggingface", "text-embedding-3-large"),
    ],
)
def test_mismatched_provider_and_model_is_rejected(provider, model):
    """A mismatch must name both settings instead of failing on the first request."""
    with pytest.raises(ValueError, match="EMBEDDING_PROVIDER.*EMBEDDING_MODEL"):
        create_embeddings(provider, model)


@pytest.mark.parametrize(
    "template", ["backend/.env.example", "deploy/docker/.env.example"]
)
def test_env_templates_have_matching_embedding_settings(template):
    """Copying a template must give a working provider and model pair."""
    values = dotenv_values(REPO_ROOT / template)
    provider, model = values["EMBEDDING_PROVIDER"], values["EMBEDDING_MODEL"]
    assert provider and model
    validate_embedding_config(provider, model)


def _qdrant_store(url: str, dimensions: int) -> QdrantVectorStore:
    return QdrantVectorStore(
        embeddings=DeterministicFakeEmbedding(size=dimensions),
        url=url,
        collection_name="test",
    )


def test_recreate_replaces_collection_with_new_dimensions():
    """A full rebuild must drop the old vectors, whatever size they were."""
    client = QdrantClient(":memory:")
    with patch("qdrant_client.QdrantClient", return_value=client), patch(
        "langchain_qdrant.qdrant.QdrantClient", return_value=client
    ):
        _qdrant_store("http://unused", 8).build_store(CHUNKS)

        rebuilt = _qdrant_store("http://unused", 16)
        rebuilt.build_store(CHUNKS, recreate=True)
        rebuilt.build_store(CHUNKS, recreate=True)

        info = rebuilt.get_store_info()

    assert info["vector_size"] == 16
    assert info["document_count"] == len(CHUNKS)


def test_faiss_store_accepts_index_path():
    """`rag index --vector-store faiss` passes index_path through the factory."""
    with patch("green_gov_rag.rag.stores.FAISSVectorStore") as store:
        create_vector_store(Mock(), store_type="faiss", index_path="some.index")
    assert store.call_args.kwargs["index_path"] == "some.index"
