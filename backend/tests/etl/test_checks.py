"""Tests for the checks run on each document's chunks."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from green_gov_rag.etl.checks import check_document

RULE = (
    "Fences facing a street must not be higher than 1.2 metres unless council agrees. "
)
FACT = {"page": 1, "heading": "Side setback", "row": ["First Floor", "0.9m"]}


def chunk(text: str, page: int | None = 1, last: int | None = None) -> dict:
    """Build a chunk as `etl chunk` writes it."""
    pages = [page, last or page] if page else None
    return {"content": text, "metadata": {"page_number": page, "page_range": pages}}


def problems(chunks: list[dict], pages: list[str] | None = None, facts=()) -> str:
    """Return the problems found, as one text."""
    return " ".join(check_document(chunks, pages, facts).problems)


def test_a_good_document_passes():
    """Extra spaces, dashes and line breaks aren't lost text."""
    pages = [RULE * 3, "Trees over 5 m\nneed a per\u00admit – always."]
    chunks = [chunk(RULE * 3), chunk("Trees over 5 m need a permit - always.", 2)]
    result = check_document(chunks, pages)
    assert (result.problems, result.warnings) == ([], [])
    assert result.metrics["pages"] == 2
    assert result.metrics["chunks"] == 2
    assert result.metrics["text_kept"] == 1


def test_no_chunks():
    """A parser that finds nothing doesn't raise an error."""
    assert "no chunks" in problems([], [RULE])


def test_lost_text():
    """One missing page in three can't pass."""
    assert "text" in problems([chunk(RULE * 2)], [RULE, RULE, "Pools need a gate."])


def test_repeated_text_counts_each_time():
    """The same words elsewhere don't make up for a lost page."""
    assert "text" in problems([chunk(RULE)], [RULE, RULE])


def test_fragments():
    """Single table cells can't answer a question."""
    assert "under 100 characters" in problems([chunk("0.47")] * 10 + [chunk(RULE * 2)])


def test_a_short_document_may_have_short_chunks():
    """A one-page notice isn't a fault."""
    assert problems([chunk("Pools need a gate.")] * 2) == ""


def test_missing_page_numbers():
    """A citation needs a page. Web pages have none, so aren't checked."""
    assert "page number" in problems([chunk(RULE), chunk(RULE, None)], [RULE * 2])
    assert problems([chunk(RULE, None)]) == ""


def test_pages_without_text_are_a_warning():
    """Scans and maps can't be read, but the rest is still useful."""
    result = check_document([chunk(RULE)], [RULE, " "])
    assert result.problems == []
    assert "page 2" in result.warnings[0]


@pytest.mark.parametrize(
    "chunks",
    [
        [chunk("Side setback (min.)\nGround Floor | 0.9m\nFirst  Floor | 0.9m")],
        [chunk("Location: First Floor; Side setback: 0.9m")],
        [chunk("Side setback | First Floor | 0.9m", 1, 2)],
    ],
)
def test_fact_found(chunks):
    """The layout of the table doesn't matter."""
    assert problems(chunks, facts=[FACT]) == ""


@pytest.mark.parametrize(
    "chunks",
    [
        [chunk("Side setback"), chunk("First Floor"), chunk("0.9m")],
        [chunk("First Floor | 0.9m")],
        [chunk("Side setback | First Floor | 10.9m")],
        [chunk("Side setback | First Floor | 0.9mm")],
        [chunk("Side setback | 0.9m | First Floor")],
        [chunk("Side setback | First Floor " + RULE * 4 + "0.9m")],
        [chunk("Side setback | First Floor | 0.9m", 2)],
    ],
    ids=["split", "no heading", "digit before", "unit", "order", "far", "page"],
)
def test_fact_not_found(chunks):
    """The problem names the fact, so a person can look at the page."""
    assert "First Floor, 0.9m (page 1)" in problems(chunks, facts=[FACT])


def test_facts_file():
    """A misspelt key would quietly weaken a check."""
    path = Path(__file__).parents[2] / "configs" / "document_facts.yml"
    facts = [
        fact for group in yaml.safe_load(path.read_text()).values() for fact in group
    ]
    assert len(facts) >= 30
    for fact in facts:
        assert {"page", "row"} <= set(fact) <= {"page", "heading", "row"}
        assert isinstance(fact["page"], int)
        assert all(isinstance(words, str) for words in fact["row"])
