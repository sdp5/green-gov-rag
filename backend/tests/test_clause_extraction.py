"""Tests for finding the clause that a text is cited by, from the headings above it."""

from __future__ import annotations

import pytest

from green_gov_rag.etl.parsers.clauses import find_clause, open_heading


@pytest.mark.parametrize(
    ("headings", "expected"),
    [
        (["Part 3", "Section 3.2.1 Methods"], "s.3.2.1"),
        (["Part 3", "3.2.1 Market-Based Accounting"], "s.3.2.1"),
        (["Chapter 5", "5.4"], "s.5.4"),
        (["1. Purpose"], "s.1"),
        (["SECTION 5.2"], "s.5.2"),
        (["s 12 Offences"], "s.12"),
        (["Section 22A"], "s.22A"),
        (["13B Acts not to affect powers"], "s.13B"),
        (["Section 3.2: Calculation Methods"], "s.3.2"),
        (["Section 5", "5(2)(a)"], "s.5(2)(a)"),
        (["Section 5(2)"], "s.5(2)"),
        (["Clause 42"], "cl.42"),
        (["CLAUSE 42"], "cl.42"),
        (["cl. 12 Definitions"], "cl.12"),
        (["Regulation 12 Reporting Requirements"], "reg.12"),
        (["REGULATION 12"], "reg.12"),
        (["reg. 5 Compliance"], "reg.5"),
        (["Schedule 2"], "sch.2"),
        (["Schedule 1 Definitions and Abbreviations"], "sch.1"),
        (["Schedule A Definitions"], "sch.A"),
        (["Annex B Technical Specifications"], "ann.B"),
        (["Part 3 Compliance"], "part.3"),
        (["PART 4: RESIDENTIAL DEVELOPMENT"], "part.4"),
        (["Part III Administrative Provisions"], "part.III"),
        (["Part C Housing"], "part.C"),
        (["Part 3.1 Scope", "Notes"], "part.3.1"),
        (["Part 12A Forms"], "part.12A"),
        (["Schedule A1 Zones"], "sch.A1"),
        (["Appendix 1 - Parking Areas Map"], "app.1"),
        (["4.1. Setbacks"], "s.4.1"),
    ],
)
def test_number_at_the_start_of_a_heading(headings, expected):
    """The last heading is the most specific."""
    assert find_clause(headings) == expected


@pytest.mark.parametrize(
    ("headings", "expected"),
    [
        (["PART 4", "4.1.5 Streetscape", "Controls"], "s.4.1.5"),
        (["Part 5", "Division 2 Obligations", "Notes"], "part.5"),
        (["Schedule 1 Meaning", "Childrens Court"], "sch.1"),
    ],
)
def test_a_heading_without_a_number_uses_the_one_above(headings, expected):
    """Councils repeat "Controls" below every numbered section."""
    assert find_clause(headings) == expected


@pytest.mark.parametrize(
    ("heading", "expected"),
    [
        ("55 References to s 36, 48A or 49", "s.55"),
        ("4.2 Exemptions from clause 42", "s.4.2"),
        ("Exemptions from clause 42", None),
        ("Buildings 10 storeys or more", None),
        ("Part of the site", None),
        ("Clauses 5 to 9", None),
    ],
)
def test_other_numbers_in_a_heading_are_not_its_own(heading, expected):
    """The answer would cite another law's section."""
    assert find_clause([heading]) == expected


@pytest.mark.parametrize(
    "heading",
    [
        "2022 changes",
        "900 mm setbacks",
        "10m height limit",
        "2.5m setback",
        "2.5 metres setback",
        "5% rule",
        "4.5% growth",
        "14 days notice",
        "24 hour trading",
        "1,000 dwellings",
        "3 bedroom dwellings",
        "450 sqm lots",
        "100 m2 lots",
        "2 ha lots",
        "5 km radius",
        "6 months",
        "2 storeys",
        "0.5:1 floor space ratio",
        "10-20 dwellings",
        "10 to 20 dwellings",
        "1 July 2024",
        "12 March 2024",
        "1.1Purpose",
        "Schedule of fees",
    ],
)
def test_measures_and_years_are_not_clauses(heading):
    """They start with a number, but not a clause's."""
    assert find_clause([heading]) is None


def place(*headings: str) -> list[str]:
    """Return the headings still open after reading some in order."""
    still_open: list[str] = []
    for heading in headings:
        still_open = open_heading(still_open, heading)
    return still_open


@pytest.mark.parametrize(
    ("headings", "still_open", "clause"),
    [
        (
            ["Part 12 Sea", "48 Forms", "Part 12A Fees", "48A Units"],
            ["Part 12A Fees", "48A Units"],
            "s.48A",
        ),
        (
            ["Part 1 A", "Division 2 B", "5 C", "Division 2A D"],
            ["Part 1 A", "Division 2A D"],
            "part.1",
        ),
        (
            ["Part 5 A", "60 B", "Schedule 3A C", "1 D"],
            ["Schedule 3A C", "1 D"],
            "sch.3A cl.1",
        ),
        (
            ["142 A", "Schedule 6 B", "Part 2 Coal", "5 C"],
            ["Schedule 6 B", "Part 2 Coal", "5 C"],
            "sch.6 part.2 cl.5",
        ),
        (
            ["Schedule 6 B", "Part 2 Coal", "Notes"],
            ["Schedule 6 B", "Part 2 Coal", "Notes"],
            "sch.6 part.2",
        ),
        (["Schedule 6 B", "Clause 5"], ["Schedule 6 B", "Clause 5"], "sch.6 cl.5"),
        (["Schedule 1 A", "2 B", "Schedule 2 C"], ["Schedule 2 C"], "sch.2"),
        (["7.3 Waste", "Appendix A Parking"], ["Appendix A Parking"], "app.A"),
        (
            ["7.2 Reports", "Annex A Forms", "A.1 Scope"],
            ["Annex A Forms", "A.1 Scope"],
            "ann.A",
        ),
    ],
)
def test_schedules_and_lettered_parts(headings, still_open, clause):
    """Their numbers start again, so "s.1" alone would cite the Act's section 1."""
    assert place(*headings) == still_open
    assert find_clause(still_open) == clause


@pytest.mark.parametrize(
    "heading",
    [
        "Endnotes",
        "Dictionary",
        "CONTENTS",
        "Glossary",
        "References",
        "C2 OTHER RESIDENTIAL DEVELOPMENT",
        "Attachment B Plans",
    ],
)
def test_other_headings_end_the_numbered_section(heading):
    """They aren't part of the last section before them."""
    assert place("Part 9", "142 Regulations", heading) == [heading]
    assert find_clause([heading, "About these notes"]) is None


@pytest.mark.parametrize("front", ["Contents", "Glossary", "Dictionary"])
def test_a_document_goes_on_after_its_contents(front):
    """These can come first, and don't contain the parts that follow."""
    assert place(front, "Part 1 General", "2 Scope") == ["Part 1 General", "2 Scope"]


def test_endnotes_have_their_own_numbers():
    """They are at the end of Commonwealth laws, where "1" isn't section 1."""
    assert find_clause(place("142 Regulations", "Endnotes", "1 About")) is None


@pytest.mark.parametrize(
    ("section", "heading", "clause"),
    [
        ("2.10.15 Bicycles", "C16 Development must comply with:", "s.2.10.15"),
        ("4.1 Setbacks", "2.5 metres or less", "s.4.1"),
        ("4.1 Setbacks", "900 mm side setbacks", "s.4.1"),
        ("Clause 5 Fences", "Purpose", "cl.5"),
        ("Regulation 12 Reporting", "Notes", "reg.12"),
        ("Annex B", "Scope", "ann.B"),
    ],
)
def test_headings_that_stay_inside_the_section(section, heading, clause):
    """Councils number controls C1, C2 and so on, and headings can hold limits."""
    assert place(section, heading) == [section, heading]
    assert find_clause([section, heading]) == clause


@pytest.mark.parametrize("headings", [[], ["Introduction", "General Background"]])
def test_nothing_to_cite(headings):
    """No clause is better than a wrong one."""
    assert find_clause(headings) is None
