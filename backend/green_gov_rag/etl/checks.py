"""Checks that a document was read and chunked properly, before it can be searched.

They need no AI model. Table facts are read from the page by a person, because
software that finds tables makes mistakes of its own on council documents.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import fitz
import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, TypeAdapter

MIN_TEXT_KEPT = 0.95  # share of the document's words found in its chunks
MIN_PAGE_KEPT = 0.8  # the same, for each page
MIN_WORDS_TO_JUDGE_PAGE = 100  # diagram labels are often misread
MAX_NUMBERS_LOST = 0.1  # share of a page's numbers, which hold most of its limits
MIN_NUMBERS_LOST = 5  # fewer may be a page number or a date
SHORT_CHUNK = 100  # characters
MAX_SHORT_CHUNKS = 0.2  # share of chunks
MIN_CHUNKS_TO_JUDGE_SIZE = 10  # a one-page notice may well have only short ones
MAX_GAP = 200  # characters between two parts of a fact
EDGE = 0.12  # share of a page's height that can hold a header, and a footer


Words = Annotated[str, Field(min_length=1)]


class Fact(BaseModel):
    """Something a person read on a page. configs/document_facts.yml explains the fields."""

    model_config = ConfigDict(extra="forbid")

    page: PositiveInt | None
    row: Annotated[list[Words], Field(min_length=1)]
    heading: Words | None = None
    before: Words | None = None


class DocumentFacts(BaseModel):
    """The facts for one file."""

    model_config = ConfigDict(extra="forbid")

    url: Words
    facts: Annotated[list[Fact], Field(min_length=1)]


@dataclass
class CheckResult:
    """What the checks measured, and what they found wrong."""

    metrics: dict[str, Any]
    problems: list[str] = field(default_factory=list)  # should not be searched
    warnings: list[str] = field(default_factory=list)


def load_facts(path: Path) -> dict[str, list[Fact]]:
    """Read the facts file, by document URL. Raises ValueError if it has a mistake."""
    adapter: TypeAdapter[list[DocumentFacts]] = TypeAdapter(
        Annotated[list[DocumentFacts], Field(min_length=1)]
    )
    entries = adapter.validate_python(yaml.safe_load(path.read_text(encoding="utf-8")))
    facts: dict[str, list[Fact]] = defaultdict(list)
    for entry in entries:
        facts[entry.url] += entry.facts
    return dict(facts)


def read_pages(path: Path) -> list[str] | None:
    """Return the text of each PDF page, or None for other files.

    Uses PyMuPDF rather than the main parser, so that text the parser loses is noticed.
    Text that PyMuPDF itself can't read isn't. Leaves out headers and footers, which the
    parser drops on purpose: lines at the edge of a page, repeated on another page.
    """
    if path.suffix.lower() != ".pdf":
        return None
    with fitz.open(path) as pdf:
        pages = [_lines(page) for page in pdf]
    seen: Counter[str] = Counter()
    for number, page in enumerate(pages):
        seen.update(
            {f for line, at_edge in page if at_edge for f in _footers(line, number)}
        )
    return [
        "\n".join(
            line
            for line, at_edge in page
            if not at_edge or all(seen[f] < 2 for f in _footers(line, number))
        )
        for number, page in enumerate(pages)
    ]


def _lines(page: fitz.Page) -> list[tuple[str, bool]]:
    """Return each line of a page, and whether it is where headers and footers are."""
    height = page.rect.height
    lines = []
    for *box, text, _, kind in page.get_text("blocks"):
        if kind == 0:
            shown = fitz.Rect(box) * page.rotation_matrix
            at_edge = shown.y1 < height * EDGE or shown.y0 > height * (1 - EDGE)
            lines += [(line, at_edge) for line in text.splitlines()]
    return lines


def _footers(line: str, page: int) -> set[str]:
    """Return forms of a line that are the same on another page if it is a footer.

    One is the line itself. In the others, a number is replaced by its distance from
    the page, as page numbers rise with the pages. Limits such as 900 mm never count.
    """
    # Laws print the page's section at the top, such as [s 13B]
    line = re.sub(r"\[s \w+\]", "[s]", _normalise(line))
    if not line or re.search(r"\d\s*(?:%|mm|cm|m|m2|m3|km|ha|metres?)(?!\w)", line):
        return set()
    return {line} | {
        f"{line[: n.start()]}#{int(n[0]) - page}{line[n.end() :]}"
        for n in re.finditer(r"(?<![\w.,])\d{1,4}(?![\w,]|\.\d)", line)
    }


def check_document(
    chunks: list[dict[str, Any]],
    pages: list[str] | None,
    facts: Sequence[Fact] = (),
) -> CheckResult:
    """Check one document's chunks against its own text and any known facts.

    Args:
        chunks: Chunks as `etl chunk` writes them
        pages: Text of each page, or None if the file has no pages
        facts: What a person read in this document

    Returns:
        The measurements, problems and warnings
    """
    if not chunks:
        return CheckResult(
            {"chunks": 0}, ["no chunks for this version of the document"]
        )

    texts = [_normalise(chunk["content"]) for chunk in chunks]
    short = sum(len(text) < SHORT_CHUNK for text in texts) / len(texts)
    result = CheckResult({"chunks": len(chunks), "short_chunks": round(short, 3)})

    if short > MAX_SHORT_CHUNKS and len(chunks) >= MIN_CHUNKS_TO_JUDGE_SIZE:
        result.problems.append(
            f"{short:.0%} of chunks are under {SHORT_CHUNK} characters"
        )

    if pages is not None:
        _check_pages(result, chunks, texts, [_normalise(page) for page in pages])
        result.problems += [
            f"fact needs a page number: {', '.join(fact.row)}"
            for fact in facts
            if fact.page is None
        ]
    missing = [fact for fact in facts if not _has_fact(chunks, texts, fact)]
    if facts:
        result.metrics["facts"] = len(facts)
        result.metrics["facts_found"] = len(facts) - len(missing)
    result.problems += [
        f"fact not found: {', '.join(fact.row)} (page {fact.page})" for fact in missing
    ]
    return result


def _check_pages(
    result: CheckResult,
    chunks: list[dict[str, Any]],
    texts: list[str],
    pages: list[str],
) -> None:
    """Check that each page's text is in the chunks that cite that page.

    Page by page, because words repeated by overlapping chunks would otherwise make
    up for a lost page, and a few lost pages hardly change a long document's total.
    """
    found: dict[int, Counter[str]] = defaultdict(Counter)
    for chunk, text in zip(chunks, texts):
        first, last = _page_range(chunk)
        for number in range(first, last + 1):
            found[number].update(_words(text))

    total = lost = 0
    incomplete, numbers, empty = [], [], []
    for number, page in enumerate(pages, 1):
        words = Counter(_words(page))
        missing_words = words - found[number]
        missing = missing_words.total()
        missing_numbers = _count_numbers(missing_words)
        total += words.total()
        lost += missing
        if not page:
            empty.append(str(number))
        elif (
            words.total() >= MIN_WORDS_TO_JUDGE_PAGE
            and 1 - missing / words.total() < MIN_PAGE_KEPT
        ):
            incomplete.append(str(number))
        elif (
            missing_numbers >= MIN_NUMBERS_LOST
            and missing_numbers / _count_numbers(words) > MAX_NUMBERS_LOST
        ):
            numbers.append(str(number))

    kept = 1 - lost / total if total else 0.0
    result.metrics.update(pages=len(pages), text_kept=round(kept, 3))
    if kept < MIN_TEXT_KEPT:
        result.problems.append(f"only {kept:.0%} of the text is in the chunks")
    if incomplete:
        result.metrics["incomplete_pages"] = len(incomplete)
        result.problems.append(
            f"text missing, or in chunks for another page: page {', '.join(incomplete)}"
        )

    if numbers:
        result.metrics["pages_missing_numbers"] = len(numbers)
        result.problems.append(f"numbers missing: page {', '.join(numbers)}")

    unnumbered = sum(not chunk["metadata"].get("page_number") for chunk in chunks)
    if unnumbered:
        result.problems.append(f"{unnumbered} chunks have no page number")

    if empty:
        result.metrics["pages_without_text"] = len(empty)
        result.warnings.append(f"no text on page {', '.join(empty)}")


def _page_range(chunk: dict[str, Any]) -> tuple[int, int]:
    """Return the first and last page a chunk covers, or (0, -1) if unknown."""
    metadata = chunk["metadata"]
    number = metadata.get("page_number")
    first, last = metadata.get("page_range") or (number, number)
    return (first, last) if first and last else (0, -1)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text)


def _count_numbers(words: Counter[str]) -> int:
    """Count the words that start with a digit, such as 900mm."""
    return sum(count for word, count in words.items() if word[0].isdigit())


def _normalise(text: str) -> str:
    """Remove differences in spacing, dashes, letter forms and raised numbers (m2)."""
    text = re.sub("\u00ad\\s*|[\u200a-\u200d]", "", text)
    text = re.sub("[\u2010-\u2015\u2212]", "-", unicodedata.normalize("NFKC", text))
    text = " ".join(text.replace("\u2019", "'").lower().split())
    return re.sub(r"(?<=\d) ?m ?([23])\b", r"m\1", text)


def _pattern(words: str) -> str:
    """Match whole words and numbers, so that 0.9m isn't found in 10.9m or -0.9m."""
    return rf"(?<![\w.-])(?<!\d,){re.escape(_normalise(words))}(?!\w|[.,]\d)"


def _has_fact(chunks: list[dict[str, Any]], texts: list[str], fact: Fact) -> bool:
    """Check that one chunk for the right page holds the whole fact."""
    character = f"(?!{_pattern(fact.before)})." if fact.before else "."
    row = re.compile(f"(?:{character}){{0,{MAX_GAP}}}?".join(map(_pattern, fact.row)))
    heading = re.compile(_pattern(fact.heading or ""))
    for chunk, text in zip(chunks, texts):
        first, last = _page_range(chunk)
        if (
            (fact.page is None or first <= fact.page <= last)
            and row.search(text)
            and (fact.heading is None or heading.search(text))
        ):
            return True
    return False
