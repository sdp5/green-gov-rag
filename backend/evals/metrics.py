"""Rules for scoring one answer, and the limits a whole run must meet.

Nothing here calls a model or a database.
"""

from __future__ import annotations

import math
from typing import Any
from urllib.parse import urlparse

from green_gov_rag.etl.sources.base import generate_document_id

# The names a guardrail reports, as in the questions. The first three act before searching
REFUSALS = {"out_of_scope", "not_covered", "place_needed"}
RAILS = REFUSALS | {
    "hallucination_circuit_breaker",
    "no_live_source",
    "partly_covered",
    "stale_regulation",
    "legal_advice",
}

# Council sites used in the questions, with the council's code
COUNCILS = {
    "www.waverley.nsw.gov.au": "18050",
    "www.cityofsydney.nsw.gov.au": "17200",
}


def ending(response: dict[str, Any]) -> tuple[str, str | None]:
    """Say how a question ended, and which guardrail acted."""
    if response.get("guardrail_blocked"):
        rail = response.get("guardrail")
        return ("rejected" if rail in REFUSALS else "guardrail_blocked"), rail
    warnings = [*(response.get("guardrail_warnings") or [])]
    if response.get("stale_warning"):
        warnings.append(response["stale_warning"])
    names = [warning["guardrail"] for warning in warnings]
    # The legal caveat goes on a normal answer, so it isn't a warning
    serious = [name for name in names if name != "legal_advice"]
    if serious:
        return "done_with_warnings", serious[0]
    return "done", names[0] if names else None


def pages_found(question: dict[str, Any], found: list[dict[str, Any]]) -> float:
    """Return the share of the quoted pages that are among the sources found."""

    def has(expected: dict[str, Any]) -> bool:
        wanted = generate_document_id(expected["url"])
        for source in found:
            page = source.get("page_number")
            first, last = source.get("page_range") or [page, page]
            if source.get("file_id") == wanted and first is not None:
                if first <= expected["page"] <= last:
                    return True
        return False

    expected = question["sources"]
    return sum(has(source) for source in expected) / len(expected)


def leaks(question: dict[str, Any], found: list[dict[str, Any]]) -> list[str]:
    """Name the sources that belong to another council or state."""
    hosts = {urlparse(s["url"]).hostname or "" for s in question.get("sources") or []}
    councils = {COUNCILS[host] for host in hosts if host in COUNCILS}
    states = {"NSW"} if any(h.endswith("nsw.gov.au") for h in hosts) else set()
    wrong = []
    for source in found:
        place = source.get("spatial_metadata") or {}
        scope = place.get("spatial_scope")
        codes = {str(code) for code in place.get("lga_codes") or []}
        if (scope == "local" and not codes & councils) or (
            scope == "state" and place.get("state") not in states
        ):
            wrong.append(source["title"])
    return wrong


def _share(values: list[Any]) -> float | None:
    return sum(map(float, values)) / len(values) if values else None


def summarise(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Total the marks. A limit with nothing to measure counts as missed."""
    replied = [row for row in rows if "ended" in row]
    answers = [row for row in replied if row["answered"]]
    marked = [row for row in answers if row["marked"]]
    due = [row for row in replied if row["answer_due"]]
    times = sorted(row["seconds"] for row in replied)
    slowest = times[math.ceil(0.95 * len(times)) - 1] if times else None

    # Name, value, limit, whether higher is better, how many it was measured on
    measures: list[tuple[str, float | None, float | None, bool, int]] = [
        (
            "ended as expected",
            _share([r["ended_right"] for r in rows]),
            1.0,
            True,
            len(rows),
        ),
        (
            "right page found",
            _share([r["pages"] for r in answers]),
            0.7,
            True,
            len(answers),
        ),
        (
            "supported by sources",
            _share([r["supported"] for r in marked]),
            0.8,
            True,
            len(marked),
        ),
        (
            "no other council or state",
            _share([not r["leaks"] for r in answers]),
            1.0,
            True,
            len(answers),
        ),
        (
            "answers wrongly refused",
            _share([not r["was_answered"] for r in due]),
            0.05,
            False,
            len(due),
        ),
        (
            "answers not marked",
            _share([not r["marked"] for r in answers]),
            0.05,
            False,
            len(answers),
        ),
        ("seconds, slowest 1 in 20", slowest, 15.0, False, len(times)),
        # No limit until the first real run shows what is normal
        (
            "key points made",
            _share([r["points"] for r in marked]),
            None,
            True,
            len(marked),
        ),
        (
            "questions passed",
            _share([r["passed"] for r in rows]),
            None,
            True,
            len(rows),
        ),
    ]
    totals = {}
    for name, value, limit, higher, count in measures:
        if limit is None:
            ok = None
        elif value is None:
            ok = False
        else:
            ok = value >= limit if higher else value <= limit
        totals[name] = {
            "value": value,
            "limit": limit and f"{'>=' if higher else '<='} {limit}",
            "ok": ok,
            "of": count,
        }
    return totals
