"""Checks that a document was read and chunked properly, before it can be searched.

They need no AI model. Table facts are read from the page by a person, because
software that finds tables makes mistakes of its own on council documents.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import fitz

MIN_TEXT_KEPT = 0.95  # share of the document's words found in its chunks
SHORT_CHUNK = 100  # characters
MAX_SHORT_CHUNKS = 0.2  # share of chunks
MIN_CHUNKS_TO_JUDGE_SIZE = 10  # a one-page notice may well have only short ones
MAX_GAP = 200  # characters between two parts of a fact


@dataclass
class CheckResult:
    """What the checks measured, and what they found wrong."""

    metrics: dict[str, Any]
    problems: list[str] = field(default_factory=list)  # should not be searched
    warnings: list[str] = field(default_factory=list)


def read_pages(path: Path) -> list[str] | None:
    """Return the text of each PDF page, or None for other files.

    Uses PyMuPDF rather than the main parser, so that text the parser loses is noticed.
    """
    if path.suffix.lower() != ".pdf":
        return None
    with fitz.open(path) as pdf:
        return [page.get_text() for page in pdf]


def check_document(
    chunks: list[dict[str, Any]],
    pages: list[str] | None,
    facts: Iterable[dict[str, Any]] = (),
) -> CheckResult:
    """Check one document's chunks against its own text and any known facts.

    Args:
        chunks: Chunks as `etl chunk` writes them
        pages: Text of each page, or None if the file has no pages
        facts: Entries from configs/document_facts.yml

    Returns:
        The measurements, problems and warnings
    """
    if not chunks:
        return CheckResult({"chunks": 0}, ["no chunks"])

    texts = [_normalise(chunk["content"]) for chunk in chunks]
    short = sum(len(text) < SHORT_CHUNK for text in texts) / len(texts)
    result = CheckResult({"chunks": len(chunks), "short_chunks": round(short, 3)})

    if short > MAX_SHORT_CHUNKS and len(chunks) >= MIN_CHUNKS_TO_JUDGE_SIZE:
        result.problems.append(
            f"{short:.0%} of chunks are under {SHORT_CHUNK} characters"
        )

    if pages is not None:
        _check_pages(result, chunks, texts, [_normalise(page) for page in pages])

    facts = list(facts)
    missing = [fact for fact in facts if not _has_fact(chunks, texts, fact)]
    if facts:
        result.metrics["facts"] = len(facts)
        result.metrics["facts_found"] = len(facts) - len(missing)
    result.problems += [
        f"fact not found: {', '.join(fact['row'])} (page {fact['page']})"
        for fact in missing
    ]
    return result


def _check_pages(
    result: CheckResult,
    chunks: list[dict[str, Any]],
    texts: list[str],
    pages: list[str],
) -> None:
    """Check that the text was kept, and that each chunk can be cited by page."""
    words = Counter(re.findall(r"\w+", " ".join(pages)))
    lost = words - Counter(re.findall(r"\w+", " ".join(texts)))
    kept = 1 - lost.total() / words.total() if words else 0.0
    result.metrics.update(pages=len(pages), text_kept=round(kept, 3))
    if kept < MIN_TEXT_KEPT:
        result.problems.append(f"only {kept:.0%} of the text is in the chunks")

    unnumbered = sum(not chunk["metadata"].get("page_number") for chunk in chunks)
    if unnumbered:
        result.problems.append(f"{unnumbered} chunks have no page number")

    empty = [str(number) for number, page in enumerate(pages, 1) if not page]
    if empty:
        result.metrics["pages_without_text"] = len(empty)
        result.warnings.append(f"no text on page {', '.join(empty)}")


def _normalise(text: str) -> str:
    """Remove differences in spacing, dashes and letter forms."""
    text = re.sub("\u00ad\\s*|[\u200a-\u200d]", "", text)
    text = re.sub("[\u2010-\u2015\u2212]", "-", unicodedata.normalize("NFKC", text))
    return " ".join(text.replace("\u2019", "'").lower().split())


def _pattern(words: str) -> str:
    """Match whole words and numbers, so that 0.9m isn't found in 10.9m."""
    return rf"(?<![\w.]){re.escape(_normalise(words))}(?!\w|\.\d)"


def _has_fact(chunks: list[dict[str, Any]], texts: list[str], fact: dict) -> bool:
    """Check that one chunk for the right page holds the whole fact."""
    row = re.compile(f".{{0,{MAX_GAP}}}?".join(map(_pattern, fact["row"])))
    heading = re.compile(_pattern(fact.get("heading", "")))
    for chunk, text in zip(chunks, texts):
        metadata = chunk["metadata"]
        number = metadata.get("page_number")
        first, last = metadata.get("page_range") or (number, number)
        on_page = fact["page"] is None or (first and first <= fact["page"] <= last)
        if (
            on_page
            and row.search(text)
            and ("heading" not in fact or heading.search(text))
        ):
            return True
    return False
