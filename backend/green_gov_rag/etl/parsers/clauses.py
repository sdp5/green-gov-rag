"""Work out from headings which clause a text is in, and how headings are nested."""

from __future__ import annotations

import re
from typing import NamedTuple

from green_gov_rag.types import ClausePrefix

_MONTHS = (
    "january|february|march|april|may|june|july|august|september|october"
    "|november|december"
)
_UNITS = (
    r"%|(?:per\s?cent|mm|cm|m|m2|m²|km|ha|hectares?|hours?|days?|weeks?|months?|years?"
    r"|storeys?|metres?|dwellings?|bedrooms?|sqm)\b"
)
# 3.2.1, 22A or 5(2)(a), but not a year, a date, a range or a measure such as 2.5 metres.
# "++" and "*+" never give back a digit, so that 2.5 isn't then tried as 2.
_NUMBER = (
    r"(\d{1,3}+(?:\.\d{1,3}+)*+(?-i:[A-Z]{0,3}+)(?:\([a-z0-9]{1,4}\))*+)\.?+(?=[\s:–—-]|$)"
    rf"(?!\s*(?:{_UNITS}|:\d|[–-]\s*\d|(?:to|or|and)\b|(?:{_MONTHS})\b(?:\s+\d|\s*$)))"
)
_LETTER_OR_NUMBER = (
    r"((?-i:\d+(?:\.\d+)*[A-Z]{0,3}|[IVXLC]+[A-Z]?|[A-Z]\d*))(?=[\s:.,–—-]|$)"
)

_NUMBERED = 5  # level of "3"; 3.2 and 3.2.1 follow
_UNNUMBERED = 100


class _Heading(NamedTuple):
    level: int  # it ends every open heading with this level or a higher one
    prefix: ClausePrefix | None = None
    number: str = ""
    restarts: bool = False  # clause numbers start again below it


# Tried in this order. The number in the pattern, if any, is what the heading is cited by.
_KINDS = [
    (rf"schedule\s+{_LETTER_OR_NUMBER}", _Heading(0, ClausePrefix.SCHEDULE, "", True)),
    (rf"appendix\s+{_LETTER_OR_NUMBER}", _Heading(0, ClausePrefix.APPENDIX, "", True)),
    (
        rf"annex(?:ure)?\s+{_LETTER_OR_NUMBER}",
        _Heading(0, ClausePrefix.ANNEX, "", True),
    ),
    (r"(?:schedule|endnotes?)\s*$|attachment\s+\w+\b", _Heading(0, restarts=True)),
    (rf"chapter\s+{_LETTER_OR_NUMBER}|(?-i:[A-Z]\d+\s+[A-Z][A-Z ]{{4}})", _Heading(0)),
    (rf"part\s+{_LETTER_OR_NUMBER}", _Heading(1, ClausePrefix.PART)),
    (rf"division\s+{_LETTER_OR_NUMBER}", _Heading(2)),
    (rf"subdivision\s+{_LETTER_OR_NUMBER}", _Heading(3)),
    (rf"(?:clause\s+|cl\.?\s*){_NUMBER}", _Heading(_NUMBERED, ClausePrefix.CLAUSE)),
    (
        rf"(?:regulation\s+|reg\.?\s*){_NUMBER}",
        _Heading(_NUMBERED, ClausePrefix.REGULATION),
    ),
    (rf"(?:section\s+|s\.?\s*)?{_NUMBER}", _Heading(_NUMBERED, ClausePrefix.SECTION)),
]
# These end every open heading too, but what follows isn't inside them
_ALONE = r"(?:table\s+of\s+)?contents|dictionary|glossary|references|bibliography|index"


def _read(heading: str) -> _Heading:
    for pattern, kind in _KINDS:
        match = re.match(pattern, heading, re.IGNORECASE)
        if match:
            number = match[1] if match.re.groups and match[1] else ""
            is_section = kind.level == _NUMBERED
            depth = number.count(".") + number.count("(") if is_section else 0
            return kind._replace(level=kind.level + depth, number=number)
    return _Heading(_UNNUMBERED)


def open_heading(headings: list[str], heading: str) -> list[str]:
    """Return the headings that a text is under after one more heading.

    Args:
        headings: The headings open so far, from widest to narrowest
        heading: The next heading in the document

    Returns:
        The headings still open, with the new one last
    """
    if re.fullmatch(_ALONE, heading.strip(), re.IGNORECASE):
        return [heading]
    level = _read(heading).level
    for position, other in enumerate(headings):
        if _read(other).level >= level:
            return [*headings[:position], heading]
    return [*headings, heading]


def find_clause(headings: list[str]) -> str | None:
    """Return the clause that a text is cited by, from the headings above it.

    Only the number at the start of a heading counts: "55 References to s 36" is
    section 55. A heading without one uses the nearest above it that has one. Numbers
    start again in a schedule or appendix, so its own number is included.

    Args:
        headings: The headings above a text, from widest to narrowest

    Returns:
        A reference such as "s.3.2.1", "part.IV" or "sch.1 cl.5", or None
    """
    clause = part = ""
    for heading in reversed([_read(heading) for heading in headings]):
        if heading.restarts:
            if not heading.prefix:
                return None
            clause = re.sub(r"^s\.", "cl.", clause)
            above = f"{heading.prefix.value}.{heading.number}"
            return " ".join(filter(None, [above, part, clause]))
        if heading.prefix == ClausePrefix.PART:
            part = part or f"part.{heading.number}"
        elif heading.prefix:
            clause = clause or f"{heading.prefix.value}.{heading.number}"
    return clause or part or None
