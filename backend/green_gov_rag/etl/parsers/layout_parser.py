"""Read PDFs with sections and page numbers, which answers cite.

Docling reads them. PyMuPDF is a simpler backup for a document that Docling can't read.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Change this whenever PDFs should be read again, such as after a fix to
# docling_parser.py or a Docling release that reads them better
PDF_PARSER_VERSION = "docling-1"


class HierarchicalPDFParser:
    """Parse PDFs into elements with their section and page.

    Example:
    -------
        >>> parser = HierarchicalPDFParser()
        >>> elements = parser.parse_with_structure("policy.pdf")
        >>> elements[0]["metadata"]["section_hierarchy"]
        ["Chapter 3", "Section 3.2", "3.2.1 Calculation Methods"]

    """

    def __init__(self) -> None:
        """Initialize the parser."""
        self.fell_back = False  # whether the last document needed the backup parser

    def parse_with_structure(
        self, pdf_path: str | Path, base_metadata: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Parse one PDF.

        Args:
            pdf_path: Path to the PDF
            base_metadata: Metadata to add to every element, such as the title

        Returns:
            Elements in reading order, each with its content and metadata

        Raises:
            RuntimeError: If Docling isn't installed, or no parser can read the PDF
        """
        pdf_path = Path(pdf_path)
        base_metadata = base_metadata or {}
        self.fell_back = False

        # Without its packages every document would get the weaker parser, so stop
        try:
            from green_gov_rag.etl.parsers.docling_parser import DoclingPDFParser
        except ImportError as e:
            msg = (
                f"PDF parser can't load ({e}). "
                "Install it with: pip install 'green_gov_rag[pdf]'"
            )
            raise RuntimeError(msg) from e

        try:
            return DoclingPDFParser().parse_with_structure(pdf_path, base_metadata)
        except Exception as e:
            logger.warning(
                "%s: Docling failed, using the simpler PyMuPDF parser: %s",
                pdf_path.name,
                e,
            )
            self.fell_back = True
            try:
                from green_gov_rag.etl.parsers.pdf_parser import StructuredPDFParser

                return StructuredPDFParser(pdf_path).parse_with_structure(base_metadata)
            except Exception as backup_error:
                msg = (
                    f"No parser can read this PDF.\n"
                    f"Docling error: {e}\n"
                    f"PyMuPDF error: {backup_error}"
                )
                raise RuntimeError(msg) from backup_error
