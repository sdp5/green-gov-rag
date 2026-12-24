"""Tests for HierarchicalPDFParser: Docling, with PyMuPDF as a visible backup."""

from __future__ import annotations

import sys
from unittest.mock import patch

import fitz
import pytest

from green_gov_rag.etl.chunker import TextChunker
from green_gov_rag.etl.parsers import docling_parser  # noqa: F401  (patched below)
from green_gov_rag.etl.parsers.layout_parser import HierarchicalPDFParser

MAIN = "green_gov_rag.etl.parsers.docling_parser"
BACKUP = "green_gov_rag.etl.parsers.pdf_parser.StructuredPDFParser"


@pytest.fixture()
def flood_map(tmp_path):
    """A one-page PDF."""
    path = tmp_path / "flood-map.pdf"
    document = fitz.open()
    document.new_page().insert_text((72, 72), "Trees over 5 m need a permit.")
    document.save(path)
    return path


def docling(**behaviour):
    """Replace what Docling does with a document."""
    return patch(f"{MAIN}.DoclingPDFParser.parse_with_structure", **behaviour)


def test_docling_is_used_first(flood_map):
    """Its elements are returned as they are."""
    parser = HierarchicalPDFParser()
    elements = [{"content": "hello", "metadata": {}}]
    with docling(return_value=elements) as parse:
        assert parser.parse_with_structure(str(flood_map), {"title": "Map"}) == elements
    parse.assert_called_once_with(flood_map, {"title": "Map"})
    assert parser.fell_back is False


def test_missing_packages_stop_the_parse(flood_map, monkeypatch):
    """An image without the PDF packages must not look like it works."""
    monkeypatch.setitem(sys.modules, MAIN, None)
    with pytest.raises(RuntimeError, match=r"green_gov_rag\[pdf\]"):
        HierarchicalPDFParser().parse_with_structure(flood_map)


def test_one_document_falling_back_is_reported(flood_map, caplog):
    """The warning names the document and the reason, for that document only."""
    parser = HierarchicalPDFParser()
    with docling(side_effect=OSError("no models")):
        elements = parser.parse_with_structure(flood_map, {"title": "Flood map"})
    assert "permit" in elements[0]["content"]
    assert elements[0]["metadata"]["title"] == "Flood map"
    assert "flood-map.pdf" in caplog.text
    assert "no models" in caplog.text
    assert parser.fell_back is True

    with docling(return_value=[]):
        parser.parse_with_structure(flood_map)
    assert parser.fell_back is False


def test_the_backup_parser_gives_usable_chunks(tmp_path):
    """Its sections must be chunked and cited like Docling's."""
    path = tmp_path / "act.pdf"
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "55 References to s 36", fontsize=16)
    page.insert_text((72, 100), "A reference to section 36 of this Act.", fontsize=10)
    page.insert_text((72, 200), "56 References to gazetted", fontsize=16)
    page.insert_text((72, 230), "Notified in the gazette.", fontsize=10)
    document.save(path)
    with docling(side_effect=OSError("no models")):
        elements = HierarchicalPDFParser().parse_with_structure(path)
    chunks = TextChunker().chunk_with_hierarchy(elements)
    assert [c["content"].split("\n")[0] for c in chunks] == [
        "55 References to s 36",
        "56 References to gazetted",
    ]
    assert [c["metadata"]["clause_reference"] for c in chunks] == ["s.55", "s.56"]
    assert "Notified in the gazette" in chunks[1]["content"]


def test_the_backup_parser_keeps_limits_that_look_like_headings(tmp_path):
    """Two in a row would otherwise lose the first."""
    path = tmp_path / "plan.pdf"
    document = fitz.open()
    page = document.new_page()
    for number, text in enumerate(["SIDE SETBACK 900MM", "REAR SETBACK 6 METRES"]):
        page.insert_text((72, 72 + 40 * number), text)
    document.save(path)
    with docling(side_effect=OSError("no models")):
        elements = HierarchicalPDFParser().parse_with_structure(path)
    text = " ".join(c["content"] for c in TextChunker().chunk_with_hierarchy(elements))
    assert "900MM" in text
    assert "6 METRES" in text


def test_the_backup_parser_follows_text_to_the_next_page(tmp_path):
    """The citation needs both pages."""
    path = tmp_path / "plan.pdf"
    document = fitz.open()
    for text in ("a house must be set back", "at least 6 metres."):
        document.new_page().insert_text((72, 300), text)
    document.save(path)
    with docling(side_effect=OSError("no models")):
        [only] = HierarchicalPDFParser().parse_with_structure(path)
    assert only["metadata"]["page_range"] == [1, 2]


def test_no_parser_can_read_it(flood_map):
    """An empty result would look like a document without text."""
    with docling(side_effect=OSError("no models")), patch(
        BACKUP, side_effect=OSError("damaged")
    ), pytest.raises(RuntimeError, match=r"(?s)no models.*damaged"):
        HierarchicalPDFParser().parse_with_structure(flood_map)
