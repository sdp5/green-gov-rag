"""The test questions must stay well formed, as the quality gate relies on them."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
import yaml

DATASET = Path(__file__).parents[1] / "evals" / "golden_dataset.yml"
ENDS = {"done", "done_with_warnings", "rejected", "guardrail_blocked"}
STATUSES = {"checked", "draft"}
FIELDS = {
    "id",
    "ask",
    "council",
    "end",
    "rail",
    "answer",
    "sources",
    "absent",
    "absent_from",
    "setup",
    "status",
    "note",
}

QUESTIONS = yaml.safe_load(DATASET.read_text())
each_question = pytest.mark.parametrize("q", QUESTIONS, ids=lambda q: q["id"])


def test_there_are_fifty_different_questions() -> None:
    """Exactly fifty, with no repeats."""
    assert len(QUESTIONS) == 50
    assert len({q["id"] for q in QUESTIONS}) == 50
    # The same question may be asked again with a different document state
    asked = Counter((q["ask"], str(q.get("setup"))) for q in QUESTIONS)
    assert max(asked.values()) == 1


@each_question
def test_fields_are_known(q: dict) -> None:
    """A misspelt field would be ignored, so allow only known ones."""
    assert set(q) <= FIELDS
    assert q["ask"].strip()
    assert q["end"] in ENDS
    assert q["status"] in STATUSES


@each_question
def test_answered_questions_say_what_and_where(q: dict) -> None:
    """An answer needs its points and sources; a refusal needs its rule."""
    if q["end"] in {"rejected", "guardrail_blocked"}:
        assert q["rail"]
        assert not q.get("answer")
        assert not q.get("sources")
        return
    if q["status"] == "draft":
        assert q["note"], "a draft must say what it is waiting for"
        return
    assert q["answer"]
    assert q["sources"]
    for source in q["sources"]:
        assert source["url"].startswith("https://")
        assert source["page"] >= 1
        assert source["quote"].strip()
