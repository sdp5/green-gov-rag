"""Tests for joining parsed elements into chunks that make sense on their own."""

from __future__ import annotations

import pytest

from green_gov_rag.etl.chunker import TextChunker

SETBACKS = ["4 Homes", "4.1 Setbacks"]


def element(text, kind="paragraph", section=(), page=1, **metadata):
    """Return an element as the PDF parser writes it."""
    return {
        "content": text,
        "metadata": {
            "title": "DCP",
            "chunk_type": kind,
            "section_hierarchy": [*section],
            "page_number": page,
            "page_range": [page, page],
            "clause_reference": None,
            **metadata,
        },
    }


def heading(*section, page=1, **metadata):
    """Return the element for a section's own heading."""
    return element(section[-1], "header", section, page, **metadata)


def table(*rows, headers=1, **options):
    """Return a table whose first rows are its heading."""
    return element("\n".join(rows), "table", table_header_rows=headers, **options)


def chunk(*elements, size=100):
    """Chunk a document."""
    return TextChunker(size, 0).chunk_with_hierarchy([*elements])


def texts(*elements, size=100):
    """Return only the text of each chunk."""
    return [c["content"] for c in chunk(*elements, size=size)]


def test_short_pieces_of_a_section_are_joined():
    """A list item alone can't be understood, or found."""
    [only] = chunk(
        heading(*SETBACKS, page=7, clause_reference="s.4.1"),
        element("A house must be:", section=SETBACKS, page=7),
        element("(a) 900 mm away", "list", SETBACKS, 8, clause_reference="cl.42"),
    )
    assert only["content"] == (
        "4 Homes\n4.1 Setbacks\nA house must be:\n(a) 900 mm away"
    )
    expected = {
        "title": "DCP",
        "chunk_id": 0,
        "chunk_type": "paragraph",
        "page_number": 7,
        "page_range": [7, 8],
        "section_hierarchy": SETBACKS,
        "clause_reference": "s.4.1",
    }
    assert expected.items() <= only["metadata"].items()


def test_a_new_section_starts_a_new_chunk():
    """Otherwise the text would be cited by the wrong section."""
    chunks = chunk(
        heading("1 Trees", clause_reference="s.1"),
        element("Rule A", section=["1 Trees"]),
        heading("2 Homes", page=2, clause_reference="s.2"),
        element("Rule B", section=["2 Homes"], page=2),
    )
    assert [c["content"] for c in chunks] == ["1 Trees\nRule A", "2 Homes\nRule B"]
    assert [c["metadata"]["page_number"] for c in chunks] == [1, 2]
    assert [c["metadata"]["clause_reference"] for c in chunks] == ["s.1", "s.2"]
    assert [c["metadata"]["chunk_id"] for c in chunks] == [0, 1]


def test_a_long_section_repeats_its_headings():
    """Every part must say what it is about, and cite only its own pages."""
    chunks = chunk(
        heading(*SETBACKS, page=1, clause_reference="s.4.1"),
        element("a" * 60, section=SETBACKS, page=1),
        element("b" * 60, section=SETBACKS, page=2),
        element("c" * 30, section=SETBACKS, page=3),
    )
    start = "4 Homes\n4.1 Setbacks\n"
    assert [c["content"] for c in chunks] == [
        start + "a" * 60,
        f"{start}{'b' * 60}\n{'c' * 30}",
    ]
    assert [c["metadata"]["page_range"] for c in chunks] == [[1, 1], [2, 3]]
    assert {c["metadata"]["clause_reference"] for c in chunks} == {"s.4.1"}


def test_a_long_paragraph_is_split():
    """Each part keeps the headings and the page."""
    chunks = chunk(element("word " * 50, section=["1 Trees"], page=5))
    assert len(chunks) == 3
    for part in chunks:
        assert part["content"].startswith("1 Trees\nword")
        assert len(part["content"]) <= 108
        assert part["metadata"]["page_range"] == [5, 5]


def test_headings_without_text_are_not_chunks():
    """They lead into the next text, or stay together at the end."""
    assert texts(
        heading("DRAFT"),
        heading("Part 1"),
        heading("Part 1", "1 Title", page=2),
        element("Text.", section=["Part 1", "1 Title"], page=2),
        heading("Notes"),
        heading("End"),
    ) == ["DRAFT\nPart 1\n1 Title\nText.", "Notes\nEnd"]


def test_a_small_table_stays_with_the_text():
    """There is no reason to separate them."""
    assert texts(element("Limits:"), table("Zone | Max", "R1 | 9 m")) == [
        "Limits:\nZone | Max\nR1 | 9 m"
    ]


def test_a_table_takes_the_line_before_it():
    """That line often says what the table is, or when it applies."""
    intro, rows = "Table 4: heights", ["Zone | Max", *(f"R{i} | 9 m" for i in range(9))]
    chunks = chunk(element("a" * 70), element(intro), table(*rows))
    assert [c["content"] for c in chunks] == ["a" * 70, "\n".join([intro, *rows])]
    assert [c["metadata"]["chunk_type"] for c in chunks] == ["paragraph", "table"]


def test_a_long_table_keeps_the_line_before_it():
    """The first part has the line and its page, the rest only the table."""
    rows = [f"Zone R{n} | {n} m" for n in range(20)]
    first, second, *_ = chunk(
        element("Only in flood zones:", page=4), table("Zone | Height", *rows, page=5)
    )
    assert first["content"].startswith("Only in flood zones:\nZone | Height\n")
    assert first["metadata"]["page_range"] == [4, 5]
    assert second["metadata"]["page_range"] == [5, 5]


def test_a_heading_at_the_foot_of_a_page():
    """The citation covers the heading's page too."""
    [only] = chunk(
        heading("Fences", page=1), element("Up to 1.2 m.", section=["Fences"], page=2)
    )
    assert only["metadata"]["page_range"] == [1, 2]


def test_a_long_paragraph_is_not_moved_to_the_table():
    """The chunk would be too long, for text that isn't a caption."""
    long = "a" * 90
    rows = "\n".join(["Zone | Max", "R1 | 9 m"])
    assert texts(element(long), table(*rows.split("\n"))) == [long, rows]


@pytest.mark.parametrize("headers", [1, 2])
def test_a_long_table_repeats_its_heading_rows(headers):
    """A row of numbers means nothing without its column names."""
    head = ["Zone | Side | Rear", " | m | m"][:headers]
    rows = [f"Zone R{i} | 0.9 | {i}" for i in range(20)]
    chunks = chunk(
        heading("4 Homes"), table(*head, *rows, headers=headers, section=["4 Homes"])
    )
    assert len(chunks) > 2
    start = "\n".join(["4 Homes", *head]) + "\n"
    kept = []
    for part in chunks:
        assert part["content"].startswith(start)
        assert len(part["content"]) <= len("4 Homes\n") + 100
        assert "table_header_rows" not in part["metadata"]
        kept += part["content"].removeprefix(start).splitlines()
    assert kept == rows


def test_a_table_without_a_heading_row_repeats_nothing():
    """Its first row is a rule like any other."""
    rows = [f"Zone R{i} | 0.9 | {i}" for i in range(20)]
    assert "\n".join(texts(table(*rows, headers=0))).splitlines() == rows


def test_a_table_that_continues_on_the_next_page():
    """The second part has no heading row of its own."""
    first = table("Zone | Max", *(f"R{i} | 9 m" for i in range(9)), page=1)
    same = table(*(f"S{i} | 9 m" for i in range(9)), headers=0, page=2)
    other = table(*(f"T{i} | 9 m | x" for i in range(9)), headers=0, page=3)
    parts = texts(first, same, other)
    assert parts[1].startswith("Zone | Max\nS0")
    assert parts[2].startswith("T0")
    after_text = texts(first, element("b" * 90), same)
    assert after_text[-1].startswith("S0")


def test_long_heading_rows_are_not_repeated():
    """Docling can take most of a table for its heading."""
    head = [f"Zone H{i} | 0.9 | {i}" for i in range(9)]
    parts = texts(table(*head, "R1 | 0.9 | 1", headers=9))
    assert "\n".join(parts).splitlines() == [*head, "R1 | 0.9 | 1"]
    assert all(len(part) <= 100 for part in parts)


def test_another_table_on_the_same_page_keeps_its_own_meaning():
    """ "Minimum setback" above parking spaces would be a false rule."""
    first = table("Lot width | Minimum setback", "Under 6 m | 0.9 m")
    second = table("Dwelling | 2 spaces", headers=0)
    [only] = texts(first, second)
    assert only.count("Minimum setback") == 1


def test_a_very_long_table_row_is_split():
    """Some council tables hold whole pages of text in one row."""
    parts = texts(table("Item | Rule", "Trees | " + "word " * 50))
    assert len(parts) >= 3
    assert all(p.startswith("Item | Rule\n") and len(p) <= 115 for p in parts)


def test_elements_without_sections_or_pages():
    """Web pages have neither."""
    page = {"content": "Rule A. " * 30, "metadata": {"title": "Act", "chunk_id": 0}}
    chunks = chunk(page)
    assert len(chunks) == 3
    assert [c["metadata"] for c in chunks] == [
        {"title": "Act", "chunk_id": i} for i in range(3)
    ]


def test_blank_documents_have_no_chunks():
    """An empty chunk would be found by any question."""
    assert chunk(element("  "), element("")) == []
    assert chunk() == []
