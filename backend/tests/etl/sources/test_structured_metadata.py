"""Tests that structured metadata in the config reaches the documents."""

from __future__ import annotations

import pytest

from green_gov_rag.etl.sources.factory import DocumentSourceFactory


@pytest.mark.parametrize("jurisdiction", ["federal", "state", "local"])
@pytest.mark.parametrize("category", ["legislation", "environment"])
def test_every_kind_of_source_passes_it_on(jurisdiction, category):
    """Search filters on it, so no source type may drop it."""
    entry = {
        "title": "Test",
        "jurisdiction": jurisdiction,
        "category": category,
        "topic": "emissions_reporting",
        "esg_metadata": {"frameworks": ["NGER"]},
        "spatial_metadata": {"state": "SA"},
    }
    metadata = DocumentSourceFactory().create_source(entry).get_metadata()
    for key in ("esg_metadata", "spatial_metadata"):
        assert metadata[key] == entry[key]
