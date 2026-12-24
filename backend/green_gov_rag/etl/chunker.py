# etl/chunker.py

"""Chunker module for splitting documents into smaller text chunks using LangChain text splitters.

1. Uses RecursiveCharacterTextSplitter (handles paragraphs → sentences → words).
2. Configurable chunk_size, chunk_overlap, and separators.
3. Skips empty/whitespace-only texts.
4. Joins short pieces of a parsed document, so that each chunk makes sense alone.
5. Returns flat list of chunks for indexing or embeddings.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from langchain.text_splitter import RecursiveCharacterTextSplitter, TokenTextSplitter

from green_gov_rag.types import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    ChunkType,
)

# Change this whenever documents should be chunked again
CHUNKER_VERSION = "sections-1"

# Shares of a chunk
MAX_INTRO = 0.3  # for the line before a table to move with the table
MAX_HEAD = 0.5  # for the heading rows to be repeated when a table is split


class TextChunker:
    def __init__(
        self,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
        splitter_type: str = "recursive",
    ):
        """Initialize text chunker.
        :param chunk_size: Max characters or tokens per chunk
        :param chunk_overlap: Overlap between chunks
        :param splitter_type: "recursive" or "token".
        """
        self.splitter_type = splitter_type
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap

        if splitter_type == "recursive":
            self.splitter: RecursiveCharacterTextSplitter | TokenTextSplitter = (
                RecursiveCharacterTextSplitter(
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                    separators=["\n\n", "\n", " ", ""],
                )
            )
        elif splitter_type == "token":
            self.splitter = TokenTextSplitter(
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
        else:
            msg = f"Unsupported splitter_type: {splitter_type}"
            raise ValueError(msg)

    def chunk_text(self, text: str) -> list[str]:
        """Split raw text into chunks."""
        return self.splitter.split_text(text)

    def chunk_docs(self, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Split list of documents into smaller chunks.
        Each doc should have: {"content": str, "metadata": dict}.
        """
        chunked_docs = []
        for doc in docs:
            content = doc.get("content", "")
            metadata = doc.get("metadata", {})

            chunks = self.chunk_text(content)
            for i, chunk in enumerate(chunks):
                chunked_docs.append(
                    {"content": chunk, "metadata": {**metadata, "chunk_id": i}},
                )
        return chunked_docs

    def chunk_with_hierarchy(
        self, elements: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Join parsed elements into chunks that make sense on their own.

        A chunk never mixes sections, and starts with the headings it is under. These
        come on top of `chunk_size`. Tables that must be split repeat their heading rows.

        Args:
            elements: Elements from a parser, each with its content and metadata

        Returns:
            Chunks with the metadata of the elements in them
        """
        chunks: list[dict[str, Any]] = []
        headings: list[dict[str, Any]] = []  # not in any chunk yet
        section: list[dict[str, Any]] = []
        for element in elements:
            if not element["content"].strip():
                continue
            is_heading = element["metadata"].get("chunk_type") == ChunkType.HEADER.value
            if section and (
                is_heading or _hierarchy(element) != _hierarchy(section[0])
            ):
                chunks += self._chunk_section(headings, section)
                headings, section = [], []
            (headings if is_heading else section).append(element)
        chunks += self._chunk_section(headings, section)

        for number, chunk in enumerate(chunks):
            chunk["metadata"]["chunk_id"] = number  # required by the database
        return chunks

    def _chunk_section(
        self, headings: list[dict[str, Any]], section: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Chunk the text of one section, below the headings that lead to it."""
        if not section:
            text = "\n".join(heading["content"] for heading in headings)
            return [_chunk(text, headings, headings[-1])] if headings else []

        hierarchy = _hierarchy(section[0])
        # Headings of sections without text, such as the title page
        others = [h["content"] for h in headings if h["content"] not in hierarchy]
        source = headings[-1] if headings else section[0]
        chunks = []
        for number, (text, used) in enumerate(self._join(section)):
            first = number == 0
            start = [*others, *hierarchy] if first else hierarchy
            elements = [*headings, *used] if first else used
            chunks.append(_chunk("\n".join([*start, text]), elements, source))
        return chunks

    def _join(
        self, section: list[dict[str, Any]]
    ) -> Iterator[tuple[str, list[dict[str, Any]]]]:
        """Yield texts of about `chunk_size`, each with the elements it came from.

        The line before a table can add up to 30%, as it often explains the table.
        """
        waiting: list[dict[str, Any]] = []
        head: list[str] = []  # heading rows of the table just before, if any
        end = 0  # the page where that table ends
        for element in section:
            text = element["content"]
            is_table = _is_table(element)
            if is_table:
                pages = element["metadata"].get("page_range") or [0, 0]
                continues = pages[0] == end + 1
                head, rows = _split_heading_rows(element, head if continues else [])
                end = pages[1]
                text = "\n".join([*head, *rows])
                if len("\n".join(head)) > self.chunk_size * MAX_HEAD:
                    head, rows = [], [*head, *rows]
            else:
                head = []

            if _length(waiting) + len(text) > self.chunk_size:
                # The line before a table often says what it is, or when it applies
                intro = waiting[-1:] if is_table else []
                if _length(intro) > self.chunk_size * MAX_INTRO:
                    intro = []
                before = waiting[: len(waiting) - len(intro)]
                if before:
                    yield _text(before), before
                waiting = intro

            if len(text) <= self.chunk_size:
                waiting.append({**element, "content": text})
                continue
            intro_text = [_text(waiting)] if waiting else []
            parts = self._split_table(head, rows) if is_table else self.chunk_text(text)
            for number, part in enumerate(parts):
                if number == 0:
                    yield "\n".join([*intro_text, part]), [*waiting, element]
                else:
                    yield part, [element]
            waiting = []
        if waiting:
            yield _text(waiting), waiting

    def _split_table(self, head: list[str], rows: list[str]) -> Iterator[str]:
        """Split a table between its rows, starting each part with the heading rows."""
        start = "\n".join(head) + "\n" if head else ""
        part = ""
        for row in rows:
            if part and len(start) + len(part) + 1 + len(row) > self.chunk_size:
                yield start + part
                part = ""
            pieces = self.chunk_text(row) if len(row) > self.chunk_size else [row]
            for piece in pieces[:-1]:
                yield start + piece
            part = f"{part}\n{pieces[-1]}" if part else pieces[-1]
        yield start + part


def _is_heading(element: dict[str, Any]) -> bool:
    return element["metadata"].get("chunk_type") == ChunkType.HEADER.value


def _is_table(element: dict[str, Any]) -> bool:
    return element["metadata"].get("chunk_type") == ChunkType.TABLE.value


def _hierarchy(element: dict[str, Any]) -> list[str]:
    return element["metadata"].get("section_hierarchy") or []


def _text(elements: list[dict[str, Any]]) -> str:
    return "\n".join(element["content"] for element in elements)


def _length(elements: list[dict[str, Any]]) -> int:
    """Return the length of the elements when joined to another."""
    return sum(len(element["content"]) + 1 for element in elements)


def _split_heading_rows(
    table: dict[str, Any], previous: list[str]
) -> tuple[list[str], list[str]]:
    """Return a table's heading rows and its other rows.

    A table without heading rows continues one with as many columns that ended on the
    page before.
    """
    lines = table["content"].split("\n")
    count = table["metadata"].get("table_header_rows", 0)
    if count:
        return lines[:count], lines[count:]
    if previous and previous[-1].count(" | ") == lines[0].count(" | "):
        return previous, lines
    return [], lines


def _chunk(
    text: str, elements: list[dict[str, Any]], source: dict[str, Any]
) -> dict[str, Any]:
    """Build a chunk from its elements, cited by the clause of `source`."""
    first = next((e for e in elements if not _is_heading(e)), elements[-1])
    metadata = dict(first["metadata"])
    metadata.pop("table_header_rows", None)
    if "clause_reference" in metadata:
        metadata["clause_reference"] = source["metadata"].get("clause_reference")
    if any(map(_is_table, elements)):
        metadata["chunk_type"] = ChunkType.TABLE.value
    pages = [p for e in elements for p in e["metadata"].get("page_range") or []]
    if pages:
        metadata["page_number"] = min(pages)
        metadata["page_range"] = [min(pages), max(pages)]
    return {"content": text, "metadata": metadata}


# Module-level convenience functions for backward compatibility
def chunk_text(
    text: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    splitter_type: str = "recursive",
) -> list[str]:
    """Convenience function to chunk text without creating a TextChunker instance."""
    # Ensure chunk_overlap is not larger than chunk_size
    actual_overlap = min(chunk_overlap, chunk_size - 1) if chunk_size > 1 else 0
    chunker = TextChunker(
        chunk_size=chunk_size,
        chunk_overlap=actual_overlap,
        splitter_type=splitter_type,
    )
    return chunker.chunk_text(text)
