# etl/parsers/pdf_parser.py

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF

from green_gov_rag.etl.parsers.clauses import find_clause, open_heading
from green_gov_rag.etl.utils import clean_text
from green_gov_rag.types import (
    PDF_HEADING_FONT_SIZE_THRESHOLD,
    PDF_HEADING_MAX_LENGTH,
    PDF_HEADING_TITLE_CASE_MAX_LENGTH,
    ChunkType,
)


class PDFParser:
    """Parser for extracting and cleaning text from PDF files."""

    def __init__(self, filepath: str | Path):
        self.filepath = Path(filepath)

    def extract_text(self) -> str:
        """Extract raw text from the entire PDF."""
        text = []
        with fitz.open(self.filepath) as doc:
            for page in doc:
                text.append(page.get_text())
        return "\n".join(text)

    def parse(self) -> list[str]:
        """Parse the PDF and return a list of cleaned text chunks.
        You could later add chunking logic here (e.g., 500 tokens).
        """
        raw_text = self.extract_text()
        cleaned = clean_text(raw_text)
        return [cleaned] if cleaned else []


class StructuredPDFParser:
    """Parser for extracting structured content with citation metadata from PDFs.

    Uses PyMuPDF to detect headings, extract page numbers, and build section hierarchy.
    This is a backup for a document that Docling can't read.
    """

    def __init__(self, filepath: str | Path):
        """Initialize structured PDF parser.

        Args:
        ----
            filepath: Path to PDF file

        """
        self.filepath = Path(filepath)

    def parse_with_structure(
        self, base_metadata: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Extract chunks with hierarchical metadata from PDF.

        Args:
        ----
            base_metadata: Base metadata to include in all chunks

        Returns:
        -------
            List of chunk dictionaries with citation metadata

        """
        elements: list[dict[str, Any]] = []
        headings: list[str] = []

        def add(text: str, page: int, chunk_type: ChunkType) -> None:
            elements.append(
                {
                    "content": text,
                    "metadata": {
                        **(base_metadata or {}),
                        "chunk_id": len(elements),
                        "chunk_type": chunk_type.value,
                        "page_number": page,
                        "page_range": [page, page],
                        "section_title": headings[-1] if headings else "",
                        "section_hierarchy": headings,
                        "section_level": len(headings),
                        "clause_reference": find_clause(headings),
                    },
                }
            )

        with fitz.open(self.filepath) as doc:
            for number, page in enumerate(doc, 1):
                for block in page.get_text("dict")["blocks"]:
                    for line in block.get("lines", []):
                        text = "".join(span["text"] for span in line["spans"])
                        if not text.strip():
                            continue
                        sizes = [span["size"] for span in line["spans"]]
                        if self._is_heading(text, sum(sizes) / len(sizes)):
                            headings = open_heading(headings, text.strip())
                            add(text.strip(), number, ChunkType.HEADER)
                            continue
                        last = elements[-1] if elements else None
                        if last and last["metadata"]["chunk_type"] != ChunkType.HEADER:
                            last["content"] += text + " "
                            last["metadata"]["page_range"][1] = number
                        else:
                            add(text + " ", number, ChunkType.PARAGRAPH)
        return elements

    def _is_heading(self, text: str, font_size: float) -> bool:
        """Detect if text is a heading based on heuristics.

        Args:
        ----
            text: Text to check
            font_size: Average font size

        Returns:
        -------
            True if text appears to be a heading

        """
        text_stripped = text.strip()

        # Check font size (headings typically larger than threshold)
        if font_size > PDF_HEADING_FONT_SIZE_THRESHOLD:
            return True

        # Check for numbered sections (e.g., "1.", "1.1.", "Section 1")
        if re.match(r"^\d+\.?\s+[A-Z]", text_stripped):
            return True
        if re.match(
            r"^(Chapter|Part|Section|Clause)\s+\d+", text_stripped, re.IGNORECASE
        ):
            return True

        # Check for ALL CAPS (but not too long)
        if text_stripped.isupper() and 5 < len(text_stripped) < PDF_HEADING_MAX_LENGTH:
            return True

        # Check for title case with short length
        if (
            text_stripped.istitle()
            and len(text_stripped) < PDF_HEADING_TITLE_CASE_MAX_LENGTH
            and not text_stripped.endswith(".")
        ):
            return True

        return False


def parse_pdf(file_path: str | Path) -> str:
    """Parse a PDF file and return cleaned text.

    Args:
        file_path: Path to the PDF file

    Returns:
        Cleaned text content from the PDF
    """
    parser = PDFParser(file_path)
    chunks = parser.parse()
    return "\n".join(chunks) if chunks else ""
