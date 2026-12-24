"""Tests for turning Docling's output into elements with sections and pages."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from docling.backend.docling_parse_backend import (
    ThreadedDoclingParseDocumentBackend,
)
from docling.datamodel.base_models import ConversionStatus, InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling_core.types.doc import (
    BoundingBox,
    ContentLayer,
    DocItemLabel,
    DoclingDocument,
    ProvenanceItem,
    TableCell,
    TableData,
)

from green_gov_rag.etl.parsers import docling_parser
from green_gov_rag.etl.parsers.docling_parser import DoclingPDFParser

BOX = BoundingBox(l=0, t=0, r=1, b=1)


def at(page: int) -> ProvenanceItem:
    """Place an item on a page."""
    return ProvenanceItem(page_no=page, bbox=BOX, charspan=(0, 1))


def parse(document, status=ConversionStatus.SUCCESS, **base_metadata):
    """Parse a document as if Docling had read it from a PDF."""
    result = SimpleNamespace(status=status, document=document, errors=["page 3: bad"])
    converter = SimpleNamespace(convert=lambda _: result)
    with patch.object(docling_parser, "_converter", return_value=converter):
        return DoclingPDFParser().parse_with_structure("plan.pdf", base_metadata)


@pytest.fixture()
def document() -> DoclingDocument:
    """Return an empty document."""
    return DoclingDocument(name="plan")


def cell(text, row, col, rows=1, cols=1, header=False) -> TableCell:
    """Return a table cell, merged over several rows or columns if asked."""
    return TableCell(
        text=text,
        start_row_offset_idx=row,
        end_row_offset_idx=row + rows,
        start_col_offset_idx=col,
        end_col_offset_idx=col + cols,
        row_span=rows,
        col_span=cols,
        column_header=header,
    )


def table(*cells) -> TableData:
    """Return a table that is just large enough for its cells."""
    return TableData(
        table_cells=list(cells),
        num_rows=max(c.end_row_offset_idx for c in cells),
        num_cols=max(c.end_col_offset_idx for c in cells),
    )


def test_text_keeps_its_page_section_and_document(document):
    """These are what a citation is built from."""
    document.add_heading("4.1.2 Setbacks", prov=at(7))
    document.add_text(DocItemLabel.TEXT, "At least 900 mm.", prov=at(8))
    heading, text = parse(document, title="DCP", region="NSW")
    assert heading["metadata"]["chunk_type"] == "header"
    assert text["content"] == "At least 900 mm."
    expected = {
        "title": "DCP",
        "region": "NSW",
        "chunk_id": 1,
        "chunk_type": "paragraph",
        "page_number": 8,
        "page_range": [8, 8],
        "section_title": "4.1.2 Setbacks",
        "section_hierarchy": ["4.1.2 Setbacks"],
        "clause_reference": "s.4.1.2",
    }
    assert expected.items() <= text["metadata"].items()


def test_a_law_mentioned_in_the_text_is_not_its_clause(document):
    """The text would be cited as part of another section."""
    document.add_heading("55 References to s 36", prov=at(1))
    document.add_text(DocItemLabel.TEXT, "See section 48A.", prov=at(1))
    clauses = [e["metadata"]["clause_reference"] for e in parse(document)]
    assert clauses == ["s.55", "s.55"]


def test_subsection_numbers_are_kept(document):
    """Docling moves them out of the text, but a rule is cited by them."""
    group = document.add_list_group()
    document.add_list_item(
        "A person must not clear trees.",
        enumerated=True,
        marker="(2)",
        orig="(2) A person must not clear trees.",
        parent=group,
        prov=at(1),
    )
    [item] = parse(document)
    assert item["content"] == "(2) A person must not clear trees."
    assert item["metadata"]["chunk_type"] == "list"


def test_formulas_are_kept(document):
    """Without its formula model, Docling leaves their text empty."""
    document.add_text(DocItemLabel.FORMULA, "", orig="E = Q × EF / 1000", prov=at(1))
    assert parse(document)[0]["content"] == "E = Q × EF / 1000"


def test_text_inside_pictures_is_kept(document):
    """Setback diagrams hold limits that are written nowhere else."""
    picture = document.add_picture(prov=at(3))
    document.add_text(DocItemLabel.TEXT, "max 8.5 m", parent=picture, prov=at(3))
    [item] = parse(document)
    assert item["content"] == "max 8.5 m"
    assert item["metadata"]["page_number"] == 3


def test_a_paragraph_that_continues_on_the_next_page(document):
    """Its page range covers both."""
    item = document.add_text(DocItemLabel.TEXT, "In an Act", prov=at(10))
    item.prov.append(at(9))
    [text] = parse(document)
    assert text["metadata"]["page_number"] == 9
    assert text["metadata"]["page_range"] == [9, 10]


def test_blank_items_are_left_out(document):
    """They would become chunks without content."""
    document.add_text(DocItemLabel.TEXT, "  ", prov=at(1))
    document.add_picture(prov=at(1))
    assert parse(document) == []


def test_table_rows_keep_their_columns(document):
    """An empty cell stays, and two equal values are still two values."""
    data = table(
        cell("Zone", 0, 0, header=True),
        cell("Side", 0, 1, header=True),
        cell("Rear", 0, 2, header=True),
        cell("R1", 1, 0),
        cell("0.9 m", 1, 1),
        cell("0.9 m", 1, 2),
        cell("R2", 2, 0),
        cell("", 2, 1),
        cell("6 m", 2, 2),
    )
    document.add_table(data, prov=at(4))
    [item] = parse(document)
    assert item["content"].splitlines() == [
        "Zone | Side | Rear",
        "R1 | 0.9 m | 0.9 m",
        "R2 |  | 6 m",
    ]
    assert item["metadata"]["chunk_type"] == "table"
    assert item["metadata"]["page_number"] == 4
    assert item["metadata"]["table_header_rows"] == 1


def test_merged_table_cells(document):
    """A cell over several rows applies to each; one over columns is written once."""
    data = table(
        cell("Dwelling", 0, 0, rows=2),
        cell("First floor", 0, 1),
        cell("0.9 m", 0, 2),
        cell("Ground floor", 1, 1),
        cell("6 m", 1, 2),
        cell("Notes apply", 2, 0, cols=2),
        cell("x", 2, 2),
    )
    document.add_table(data, prov=at(1))
    assert parse(document)[0]["content"].splitlines() == [
        "Dwelling | First floor | 0.9 m",
        "Dwelling | Ground floor | 6 m",
        "Notes apply |  | x",
    ]


@pytest.mark.parametrize("caption_first", [True, False])
def test_a_table_comes_after_its_caption(document, caption_first):
    """Docling puts it after the table, where it would join the next text."""
    if caption_first:
        caption = document.add_text(DocItemLabel.CAPTION, "Table 1", prov=at(1))
    grid = document.add_table(table(cell("R1", 0, 0), cell("9 m", 0, 1)), prov=at(1))
    if not caption_first:
        caption = document.add_text(
            DocItemLabel.CAPTION, "Table 1", prov=at(1), parent=grid
        )
    grid.captions.append(caption.get_ref())
    document.add_text(DocItemLabel.TEXT, "Next rule.", prov=at(1))
    assert [e["content"] for e in parse(document)] == [
        "Table 1",
        "R1 | 9 m",
        "Next rule.",
    ]


def test_heading_rows_are_counted_from_the_top(document):
    """The chunker repeats them, so a heading inside the table doesn't count."""
    data = table(
        cell("", 0, 0),
        cell("Setbacks", 0, 1, header=True),
        cell("Zone", 1, 0, header=True),
        cell("Side", 1, 1, header=True),
        cell("R1", 2, 0),
        cell("0.9 m", 2, 1),
        cell("Zone", 3, 0, header=True),
        cell("Side", 3, 1, header=True),
    )
    document.add_table(data, prov=at(1))
    assert parse(document)[0]["metadata"]["table_header_rows"] == 2


@pytest.mark.parametrize(
    ("headings", "expected"),
    [
        (["Purpose", "Scope"], ["Scope"]),
        (["4 Homes", "4.1 Setbacks", "4.1.1 Side"], None),
        (["4.1.1 Side", "4.2 Height"], ["4.2 Height"]),
        (["4.1 Setbacks", "Purpose", "Scope"], ["4.1 Setbacks", "Scope"]),
        (["Part 1 Preliminary", "1 Short title"], None),
        (["Part 1 Preliminary", "2 Title", "Part 2 Meaning"], ["Part 2 Meaning"]),
        (["Chapter 1 A", "Part 2 B", "Division 3 C", "Subdivision 1 D", "14A E"], None),
        (["Section 3.2 Methods", "3.2.1 Measuring"], None),
        (["PART C Housing", "Schedule 1 Zones"], ["Schedule 1 Zones"]),
        (["3 Definitions", "2022 changes"], None),
        (["Part of the site", "Scope"], ["Scope"]),
    ],
)
def test_headings_are_nested_by_their_numbers(document, headings, expected):
    """Docling gives every heading the same level. None means each contains the next."""
    for heading in headings:
        document.add_heading(heading, prov=at(1))
    document.add_text(DocItemLabel.TEXT, "Text.", prov=at(1))
    metadata = parse(document)[-1]["metadata"]
    expected = expected or headings
    assert metadata["section_hierarchy"] == expected
    assert metadata["heading_hierarchy"] == expected
    assert metadata["parent_sections"] == expected[:-1]
    assert metadata["section_title"] == expected[-1]
    assert metadata["section_level"] == len(expected)


def test_a_heading_repeated_on_every_page_does_not_end_the_section(document):
    """The rest of 2.10.5 would lose its number at each new page."""
    for page, heading in enumerate(["PART 2: GENERAL", "2.10.5 Parking"], 1):
        document.add_heading(heading, prov=at(page))
    document.add_heading("PART 2: GENERAL", prov=at(3))
    document.add_text(DocItemLabel.TEXT, "C2 Text.", prov=at(3))
    *headings, text = parse(document)
    assert len(headings) == 2
    assert text["metadata"]["clause_reference"] == "s.2.10.5"


def test_the_same_heading_in_another_section_is_kept(document):
    """Councils repeat "Controls" below every numbered section."""
    for heading in ("4.1 Side", "Controls", "4.2 Rear", "Controls"):
        document.add_heading(heading, prov=at(1))
    assert parse(document)[-1]["metadata"]["section_hierarchy"] == [
        "4.2 Rear",
        "Controls",
    ]


@pytest.mark.parametrize(
    "status", [ConversionStatus.PARTIAL_SUCCESS, ConversionStatus.FAILURE]
)
def test_missing_pages_are_an_error(document, status):
    """Docling returns the pages it could read, as if that were all of them."""
    document.add_text(DocItemLabel.TEXT, "Only page 1.", prov=at(1))
    with pytest.raises(RuntimeError, match="page 3: bad"):
        parse(document, status=status)


GARBLED = "\ufffd\ufffd\ufffd \ufffd\ufffd"


def read_with(monkeypatch, *readings):
    """Parse a PDF for which each of Docling's PDF readers gives other pages.

    A page is its text, or a list for a table with one cell.
    """
    readers: list[type] = []

    def converter(reader):
        document = DoclingDocument(name="plan")
        for number, page in enumerate(readings[len(readers)], 1):
            if isinstance(page, list):
                document.add_table(table(cell(page[0], 0, 0)), prov=at(number))
            else:
                document.add_text(DocItemLabel.TEXT, page, prov=at(number))
        readers.append(reader)
        result = SimpleNamespace(status=ConversionStatus.SUCCESS, document=document)
        return SimpleNamespace(convert=lambda _: result)

    monkeypatch.setattr(docling_parser, "_converter", converter)
    elements = DoclingPDFParser().parse_with_structure("plan.pdf")
    return [element["content"] for element in elements], readers


@pytest.mark.parametrize(
    "garbled", [f"Max {GARBLED}", [GARBLED]], ids=["text", "table"]
)
def test_a_garbled_page_is_read_another_way(monkeypatch, garbled):
    """Docling's usual reader can't decode some old fonts, and doesn't say so."""
    good = ["Rule. " * 50] * 150
    texts, readers = read_with(monkeypatch, [*good, garbled], [*good, "Max 3.5 m"])
    assert texts[-1] == "Max 3.5 m"
    assert len(set(readers)) == 2


@pytest.mark.parametrize("text", ["Max 3.5 m", f"{'Rule. ' * 50} \ufffd"])
def test_readable_text_is_read_once(monkeypatch, text):
    """Reading takes over a second a page, and one odd symbol does no harm."""
    texts, readers = read_with(monkeypatch, [text])
    assert texts == [text]
    assert len(readers) == 1


def test_a_page_neither_reader_can_read_is_reported(monkeypatch, caplog):
    """The rest of the document is still worth having."""
    pages = [*["Rule."] * 20, GARBLED]
    texts, _ = read_with(monkeypatch, pages, pages)
    assert len(texts) == 21
    assert "plan.pdf: unreadable text on page 21" in caplog.text


def test_garbled_text_in_both_readers_is_an_error(monkeypatch):
    """The backup parser may still read it."""
    with pytest.raises(RuntimeError, match="garbled"):
        read_with(monkeypatch, [GARBLED], [GARBLED])


def test_a_table_without_cells_is_reported(document, caplog):
    """Docling found a table but not what is in it."""
    document.add_table(TableData(), prov=at(4))
    assert parse(document) == []
    assert "plan.pdf: empty table on page 4" in caplog.text


@pytest.mark.parametrize("reader", docling_parser.READERS)
def test_docling_options(reader):
    """The image has no text recognition models, and the readers must differ."""
    option = docling_parser._converter(reader).format_to_options[InputFormat.PDF]
    assert option.backend is reader
    assert isinstance(option.pipeline_options, PdfPipelineOptions)
    assert option.pipeline_options.do_ocr is False
    assert option.pipeline_options.do_table_structure


def test_page_headers_are_left_out(document):
    """They would split a sentence that continues on the next page."""
    document.add_text(
        DocItemLabel.PAGE_HEADER,
        "DCP 2011",
        prov=at(1),
        content_layer=ContentLayer.FURNITURE,
    )
    document.add_text(DocItemLabel.TEXT, "Rule.", prov=at(1))
    assert [e["content"] for e in parse(document)] == ["Rule."]


def test_a_table_cell_is_one_line(document):
    """The chunker splits a table at its line breaks."""
    document.add_table(table(cell("Side\nsetback", 0, 0)), prov=at(1))
    assert parse(document)[0]["content"] == "Side setback"


def test_models_are_loaded_once():
    """Loading them takes longer than reading a short document."""
    docling_parser._converter.cache_clear()
    with patch.object(docling_parser, "DocumentConverter") as converter:
        first = docling_parser._converter(ThreadedDoclingParseDocumentBackend)
        assert docling_parser._converter(ThreadedDoclingParseDocumentBackend) is first
    docling_parser._converter.cache_clear()
    converter.assert_called_once()
