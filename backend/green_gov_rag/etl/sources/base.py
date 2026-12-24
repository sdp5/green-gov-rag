"""Base interface for document sources.

This module defines the core abstraction for document sources,
enabling a plugin-based architecture for adding new document types.
"""

from __future__ import annotations

import hashlib
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from green_gov_rag.types import TOPICS
from urllib.parse import unquote, urlparse


@dataclass
class ValidationResult:
    """Result of document source validation."""

    is_valid: bool
    errors: list[str]
    warnings: list[str]

    @classmethod
    def success(cls) -> ValidationResult:
        """Create a successful validation result."""
        return cls(is_valid=True, errors=[], warnings=[])

    @classmethod
    def failure(
        cls, errors: list[str], warnings: list[str] | None = None
    ) -> ValidationResult:
        """Create a failed validation result."""
        return cls(is_valid=False, errors=errors, warnings=warnings or [])


def generate_document_id(url: str) -> str:
    """Generate a document's ID from its address in the config.

    The ID is derived from the URL alone, so editing an entry's title or
    category never orphans its document. It names storage files, database
    rows and vectors, so it contains only letters, digits and underscores.

    Args:
        url: Download URL

    Returns:
        Readable filename slug plus a hash of the full URL
    """
    stem = PurePosixPath(unquote(urlparse(url).path)).stem.lower()
    slug = re.sub(r"[^a-z0-9]+", "_", stem).strip("_")[:60] or "document"
    return f"{slug}_{hashlib.sha256(url.encode()).hexdigest()[:16]}"


class DocumentSource(ABC):
    """Base interface for document sources.

    Each document source type (federal legislation, emissions reporting, etc.)
    should implement this interface to enable standardized processing.

    Example:
        >>> class MySource(DocumentSource):
        ...     def __init__(self, config: dict):
        ...         self.config = config
        ...
        ...     def validate(self) -> ValidationResult:
        ...         # Validation logic
        ...         return ValidationResult.success()
        ...
        ...     def get_download_urls(self) -> list[str]:
        ...         return self.config.get("download_urls", [])
        ...
        ...     def get_metadata(self) -> dict:
        ...         return {"title": self.config["title"]}
    """

    def __init__(self, config: dict[str, Any]):
        """Initialize document source with configuration.

        Args:
            config: Document configuration dictionary from YAML
        """
        self.config = config

    @abstractmethod
    def validate(self) -> ValidationResult:
        """Validate the document source configuration.

        Returns:
            ValidationResult indicating success/failure with errors/warnings
        """
        pass

    @abstractmethod
    def get_download_urls(self) -> list[str]:
        """Get list of URLs to download for this document.

        Returns:
            List of download URLs
        """
        pass

    @abstractmethod
    def get_metadata(self) -> dict[str, Any]:
        """Get metadata for this document.

        Returns:
            Dictionary containing document metadata (title, jurisdiction, etc.)
            Should include esg_metadata and spatial_metadata if present in config.
        """
        pass

    def _extract_structured_metadata(self) -> dict[str, Any]:
        """Extract topics, esg_metadata and spatial_metadata from config.

        Returns:
            Dictionary with those keys. A document without topics gets them all, so
            that picking a topic can't hide it
        """
        metadata: dict[str, Any] = {"topics": self.config.get("topics") or list(TOPICS)}

        # Extract ESG metadata if present
        if "esg_metadata" in self.config:
            metadata["esg_metadata"] = self.config["esg_metadata"]

        # Extract spatial metadata if present
        if "spatial_metadata" in self.config:
            metadata["spatial_metadata"] = self.config["spatial_metadata"]

        return metadata

    def get_file_topics(self, url: str) -> list[str]:
        """Return the topics of one file.

        Args:
            url: One of the entry's download_urls

        Returns:
            Its own topics if "file_topics" in the config has any, or the entry's
        """
        own = self.config.get("file_topics") or {}
        return own.get(url) or self._extract_structured_metadata()["topics"]

    @abstractmethod
    def get_document_id(self, url: str) -> str:
        """Generate unique document ID for delta indexing.

        This ID must be:
        - Stable: Same URL always generates same ID
        - Unique: Different documents have different IDs

        Args:
            url: Download URL for the document

        Returns:
            Unique document identifier (e.g., "epbc_act_3f2a9c...")

        Example:
            >>> source.get_document_id("https://legislation.gov.au/epbc/2025.pdf")
            '2025_3f2a9c0b1d4e5f67'
        """
        pass

    @abstractmethod
    def get_destination_path(self, url: str, base_dir: str = "data/raw") -> str:
        """Get local filesystem path for downloaded document.

        Creates hierarchical directory structure based on document metadata:
        {base_dir}/{jurisdiction}/{category}/{topic}/{filename}

        Args:
            url: Download URL for the document
            base_dir: Base directory for raw documents (default: data/raw)

        Returns:
            Full path where document should be saved

        Example:
            >>> source.get_destination_path("https://example.gov/doc.pdf")
            'data/raw/federal/legislation/biodiversity/epbc_act.pdf'
        """
        pass

    def get_source_type(self) -> str:
        """Get the type identifier for this source.

        Returns:
            String identifier (e.g., 'federal_legislation', 'emissions_reporting')
        """
        return self.__class__.__name__.replace("Source", "").lower()

    def get_required_fields(self) -> list[str]:
        """Get list of required configuration fields.

        Returns:
            List of required field names
        """
        return ["title", "jurisdiction", "category", "topic"]

    def get_optional_fields(self) -> list[str]:
        """Get list of optional configuration fields.

        Returns:
            List of optional field names
        """
        return [
            "source_url",
            "download_urls",
            "topics",
            "file_topics",
            "region",
            "sovereign",
            "esg_metadata",
            "spatial_metadata",
        ]

    def _validate_required_fields(self) -> list[str]:
        """Check that all required fields are present.

        Returns:
            List of error messages for missing fields
        """
        errors = []
        for field in self.get_required_fields():
            if field not in self.config:
                errors.append(f"Missing required field: {field}")
        return errors

    def _validate_urls(self) -> list[str]:
        """Validate URL fields.

        Returns:
            List of error messages for invalid URLs
        """
        errors = []
        source_url = self.config.get("source_url", "")
        if source_url and not (
            source_url.startswith("http://") or source_url.startswith("https://")
        ):
            errors.append(f"Invalid source_url: {source_url}")

        download_urls = self.config.get("download_urls", [])
        for url in download_urls:
            if not (url.startswith("http://") or url.startswith("https://")):
                errors.append(f"Invalid download URL: {url}")

        return errors

    def _validate_topics(self) -> list[str]:
        """Check that topics are ones the question page offers, on files we have.

        Returns:
            List of error messages for unknown topics and links
        """
        file_topics = self.config.get("file_topics") or {}
        links = self.config.get("download_urls") or []
        used = [self.config.get("topics") or [], *file_topics.values()]
        return [
            f"Unknown topic '{topic}', expected one of: {', '.join(TOPICS)}"
            for topics in used
            for topic in topics
            if topic not in TOPICS
        ] + [
            f"file_topics has a link that isn't in download_urls: {url}"
            for url in file_topics
            if url not in links
        ]

    def _generate_document_id(self, url: str) -> str:
        """Generate the document ID used by every pipeline stage."""
        return generate_document_id(url)

    def _generate_destination_path(self, url: str, base_dir: str = "data/raw") -> str:
        """Generate destination path from metadata and URL.

        Default implementation creates hierarchical structure:
        {base_dir}/{jurisdiction}/{category}/{topic}/{filename}

        Subclasses can override for custom directory structures.

        Args:
            url: Download URL
            base_dir: Base directory for raw documents

        Returns:
            Full path for downloaded file
        """
        import re
        from pathlib import Path
        from urllib.parse import urlparse

        # Extract metadata
        jurisdiction = self.config.get("jurisdiction", "unknown")
        category = self.config.get("category", "misc")
        topic = self.config.get("topic", "general")

        # Normalize directory names (replace spaces with underscores)
        jurisdiction = re.sub(r"[^\w\s-]", "", jurisdiction).replace(" ", "_")
        category = re.sub(r"[^\w\s-]", "", category).replace(" ", "_")
        topic = re.sub(r"[^\w\s-]", "", topic).replace(" ", "_")

        # Get filename from URL
        parsed = urlparse(url)
        filename = Path(parsed.path).name
        if not filename:
            filename = "downloaded_file"

        # Build path
        dest_path = Path(base_dir) / jurisdiction / category / topic / filename

        return str(dest_path)
