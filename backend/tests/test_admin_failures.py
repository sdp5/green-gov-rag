"""Tests for the admin download-failure dashboard."""

from __future__ import annotations

import importlib
import json
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from sqlmodel import Session, SQLModel, create_engine

from green_gov_rag.etl import db_writer
from green_gov_rag.models import DocumentFile, DocumentSource

# Imported once, here: importing it connects to Qdrant, and conftest unloads
# modules first imported during a test
with patch("qdrant_client.QdrantClient", return_value=QdrantClient(":memory:")):
    admin = importlib.import_module("green_gov_rag.api.admin.router")

ATTEMPT = {"reason": "http_404", "status_code": 404}


@pytest.fixture()
def engine(tmp_path):
    """A database with one structured and one plain-text download failure."""
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    SQLModel.metadata.create_all(engine)
    errors = {
        "structured": json.dumps(
            {
                "failure_reason": "http_404",
                "status_code": 404,
                "attempt_count": 3,
                "last_attempt_at": "2026-12-01T00:00:00+00:00",
                "attempt_history": [ATTEMPT] * 3,
            }
        ),
        "plain": "Connection reset",
    }
    with Session(engine) as session:
        session.add(
            DocumentSource(
                id="source",
                title="Tree Policy",
                source_url="https://example.gov.au",
                jurisdiction="local",
                topic="trees",
                spatial_metadata={"state": "SA", "lga_names": ["Marion"]},
            )
        )
        session.commit()
        for file_id, error in errors.items():
            session.add(
                DocumentFile(
                    id=file_id,
                    source_id="source",
                    filename="a.pdf",
                    file_url=f"https://example.gov.au/{file_id}.pdf",
                    content_hash="",
                    status="download_failed",
                    error_message=error,
                )
            )
        session.commit()
    return engine


@pytest.fixture()
def client(engine, monkeypatch):
    """The admin API on its own, without a Qdrant server."""
    monkeypatch.setattr(admin, "engine", engine)
    monkeypatch.setattr(admin.limiter, "enabled", False)
    monkeypatch.setattr(db_writer, "engine", engine)
    app = FastAPI()
    app.state.limiter = admin.limiter
    app.include_router(admin.router)
    return TestClient(app)


@pytest.mark.parametrize(
    ("group_by", "expected"),
    [
        ("reason", {"http_404": 1, "legacy": 1}),
        ("state", {"SA": 2}),
        ("lga", {"Marion": 2}),
        ("jurisdiction", {"local": 2}),
    ],
)
def test_failures_are_grouped(client, group_by, expected):
    """The dashboard summary must load for every grouping."""
    response = client.get("/admin/download-failures", params={"group_by": group_by})
    body = response.json()
    assert {g["group_key"]: g["count"] for g in body["groups"]} == expected
    assert body["total_needs_attention"] == 1


def test_failures_are_listed(client):
    """The detail view must show each failure with its source."""
    response = client.get(
        "/admin/download-failures/detail", params={"needs_attention_only": True}
    )
    [failure] = response.json()["failures"]
    assert failure["file_id"] == "structured"
    assert failure["status_code"] == 404
    assert failure["attempt_count"] == 3
    assert failure["state"] == "SA"


def test_retry_keeps_the_attempt_history(client):
    """A reset must allow a new download without forgetting earlier attempts."""
    assert client.post("/admin/download-failures/structured/retry").is_success

    data = db_writer.get_existing_file_error_data(
        "source", "https://example.gov.au/structured.pdf"
    )
    assert data is not None
    reasons = [attempt["reason"] for attempt in data["attempt_history"]]
    assert reasons == ["http_404"] * 3 + ["admin_reset"]
