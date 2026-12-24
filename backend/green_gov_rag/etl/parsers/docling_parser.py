"""Read PDFs with Docling, which finds headings, lists, tables and page numbers.

It runs on this computer with no outside service. Its models are downloaded on first
use, or read from the folder in DOCLING_ARTIFACTS_PATH.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterator
from functools import lru_cache
from itertools import takewhile
from pathlib import Path
from typing import Any

from docling.backend.docling_parse_backend import (
    ThreadedDoclingParseDocumentBackend,
)
from docling.backend.pdf_backend import PdfDocumentBackend
from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
from docling.datamodel.base_models import ConversionStatus, InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc import DocItem, DocItemLabel, DoclingDocument, TableItem

from green_gov_rag.etl.parsers.clauses import find_clause, open_heading
from green_gov_rag.types import ChunkType

logger = logging.getLogger(__name__)

CHUNK_TYPES = {
    DocItemLabel.TITLE: ChunkType.HEADER,
    DocItemLabel.SECTION_HEADER: ChunkType.HEADER,
    DocItemLabel.LIST_ITEM: ChunkType.LIST,
    DocItemLabel.TABLE: ChunkType.TABLE,
    DocItemLabel.DOCUMENT_INDEX: ChunkType.TABLE,
}

# How Docling gets the text out of a PDF. The first is its default. It can't decode some
# old fonts, and returns "\ufffd" for each letter without an error, but the second can.
READERS = (ThreadedDoclingParseDocumentBackend, PyPdfiumDocumentBackend)
MAX_GARBLED = 0.1  # share of a page's characters, and of a document's pages


@lru_cache(maxsize=len(READERS))
def _converter(reader: type[PdfDocumentBackend]) -> DocumentConverter:
    """Return the converter, loading its models only once in each process."""
    option = PdfFormatOption(
        pipeline_options=PdfPipelineOptions(do_ocr=False), backend=reader
    )
    return DocumentConverter(format_options={InputFormat.PDF: option})


def _read(pdf_path: Path) -> DoclingDocument:
    """Read a PDF, trying again with the other reader if any page is garbled."""
    readings = []
    for reader in READERS:
        result = _converter(reader).convert(pdf_path)
        if result.status != ConversionStatus.SUCCESS:
            details = "; ".join(
                str(getattr(e, "error_message", e)) for e in result.errors
            )
            msg = f"Docling could not read every page: {details}"
            raise RuntimeError(msg)
        garbled, pages = _garbled_pages(result.document)
        if not garbled:
            return result.document
        readings.append((garbled, pages, result.document))

    garbled, pages, document = min(readings, key=lambda reading: len(reading[0]))
    if len(garbled) > pages * MAX_GARBLED:
        msg = "Docling returned garbled text"
        raise RuntimeError(msg)
    numbers = ", ".join(map(str, garbled))
    logger.warning("%s: unreadable text on page %s", pdf_path.name, numbers)
    return document


def _garbled_pages(document: DoclingDocument) -> tuple[list[int], int]:
    """Return the pages with garbled text, and how many pages have text."""
    pages: defaultdict[int, str] = defaultdict(str)
    for item in _items(document):
        if item.prov:
            pages[item.prov[0].page_no] += _text(item)
    garbled = [
        number
        for number, text in pages.items()
        if text.count("\ufffd") > len(text) * MAX_GARBLED
    ]
    return sorted(garbled), len(pages)


class DoclingPDFParser:
    """Split a PDF into elements that know their page and section."""

    def parse_with_structure(
        self, pdf_path: str | Path, base_metadata: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Read a PDF.

        Args:
            pdf_path: Path to the PDF
            base_metadata: Metadata to add to every element, such as the title

        Returns:
            Elements in reading order, each with its content and metadata

        Raises:
            RuntimeError: If any page can't be read, or the text is garbled
        """
        pdf_path = Path(pdf_path)
        document = _read(pdf_path)
        elements: list[dict[str, Any]] = []
        hierarchy: list[str] = []  # Docling gives every heading the same level
        for item in _items(document):
            text = _text(item)
            pages = [place.page_no for place in item.prov]
            if not text:
                if isinstance(item, TableItem):
                    page = min(pages, default="?")
                    logger.warning("%s: empty table on page %s", pdf_path.name, page)
                continue
            chunk_type = CHUNK_TYPES.get(item.label, ChunkType.PARAGRAPH)
            if chunk_type == ChunkType.HEADER:
                if text in hierarchy:
                    continue  # still open, but printed again at the top of a page
                hierarchy = open_heading(hierarchy, text)

            table = (
                {"table_header_rows": _heading_rows(item)}
                if isinstance(item, TableItem)
                else {}
            )
            elements.append(
                {
                    "content": text,
                    "metadata": {
                        **(base_metadata or {}),
                        **table,
                        "chunk_id": len(elements),
                        "chunk_type": chunk_type.value,
                        "page_number": min(pages, default=None),
                        "page_range": [min(pages), max(pages)] if pages else None,
                        "section_hierarchy": hierarchy,
                        "section_title": hierarchy[-1] if hierarchy else "",
                        "section_level": len(hierarchy),
                        "parent_sections": hierarchy[:-1],
                        "clause_reference": find_clause(hierarchy),
                        "heading_hierarchy": hierarchy,
                    },
                }
            )
        return elements


def _items(document: DoclingDocument) -> Iterator[DocItem]:
    """Yield everything in reading order, with each table's caption before the table."""
    done = set()
    for item, _ in document.iterate_items(traverse_pictures=True):
        captions = item.captions if isinstance(item, TableItem) else []
        for part in (*(caption.resolve(document) for caption in captions), item):
            if isinstance(part, DocItem) and part.self_ref not in done:
                done.add(part.self_ref)
                yield part


def _text(item: DocItem) -> str:
    """Return an item's text as printed.

    `text` leaves out list numbers such as "(2)", and is empty for formulas.
    """
    if isinstance(item, TableItem):
        return _table_text(item)
    return (getattr(item, "orig", "") or getattr(item, "text", "")).strip()


def _table_text(table: TableItem) -> str:
    """Return a table with one line for each row.

    A cell merged over several rows is repeated, so that each row makes sense alone.
    One merged over columns is written once, then left blank to keep the columns.
    """
    return "\n".join(" | ".join(row) for row, _ in _rows(table))


def _heading_rows(table: TableItem) -> int:
    """Count the heading rows at the top of a table."""
    return len([*takewhile(lambda row: row[1], _rows(table))])


def _rows(table: TableItem) -> Iterator[tuple[list[str], bool]]:
    """Yield the cells of each row that isn't blank, and whether it is a heading."""
    for row in table.data.grid:
        cells = [
            " ".join(cell.text.split()) if cell.start_col_offset_idx == column else ""
            for column, cell in enumerate(row)
        ]
        if any(cells):
            yield cells, any(cell.column_header for cell in row)
