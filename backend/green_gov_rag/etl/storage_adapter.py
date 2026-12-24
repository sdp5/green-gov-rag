"""ETL Storage Adapter - Cloud-agnostic storage layer for ETL pipeline.

Provides high-level storage operations for document ingestion, processing,
and chunk storage across local filesystem, AWS S3, and Azure Blob Storage.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from green_gov_rag.cloud.storage import StorageBackend, create_storage_backend
from green_gov_rag.config import settings
from green_gov_rag.etl.download import (
    check_needs_attention,
    check_remote_changed,
    detect_file_type,
    download_file,
    safe_filename,
    sha256sum,
    validate_downloaded_content,
)
from green_gov_rag.types import DEFAULT_HTTP_HEADERS, IngestResult

logger = logging.getLogger(__name__)

# Documents changed in the database but not yet in the vector index
CHANGED_DOCS_KEY = "chunks/changed_docs.json"


class ETLStorageAdapter:
    """High-level storage adapter for ETL pipeline operations.

    Provides a unified interface for document and chunk storage operations
    across different cloud providers (AWS S3, Azure Blob, local filesystem).

    Paths written by the ETL commands, the same for every backend:
    - Documents: {container}/inbound/{document_id}{extension}
    - Metadata: {container}/inbound/{document_id}{extension}.metadata.json
    - Chunks: {container}/chunks/{document_id}/{chunk_id}.json
    """

    def __init__(self, provider: str | None = None, container: str | None = None):
        """Initialize ETL storage adapter.

        Args:
            provider: Cloud provider ('local', 'aws', 'azure'). Defaults to settings.
            container: Storage container/bucket name. Defaults to settings.
        """
        self.storage: StorageBackend = create_storage_backend(provider=provider)
        self.container = container or settings.storage_container
        self.provider = provider or settings.cloud_provider

        logger.info(
            f"Initialized ETL storage adapter: provider={self.provider}, "
            f"container={self.container}"
        )

    @property
    def local_inbound_dir(self) -> Path | None:
        """Resolved filesystem path for the inbound directory, or None if cloud.

        Returns:
            Path to the local inbound directory, or None for cloud backends.
        """
        return self.storage.get_local_path(self.container, "inbound")

    def _generate_document_id(self, url: str, title: str) -> str:
        """Generate unique document ID from URL and title.

        Args:
            url: Source URL
            title: Document title

        Returns:
            MD5 hash as document ID
        """
        content = f"{url}::{title}"
        return hashlib.md5(content.encode()).hexdigest()[:16]

    def _build_document_path(
        self,
        jurisdiction: str,
        category: str,
        topic: str,
        filename: str,
    ) -> str:
        """Build storage path for a document.

        Args:
            jurisdiction: Document jurisdiction (federal/state/local)
            category: Document category
            topic: Document topic
            filename: Document filename

        Returns:
            Storage path
        """
        # Sanitize path components
        jurisdiction = jurisdiction.replace(" ", "_").lower()
        category = category.replace(" ", "_").lower()
        topic = topic.replace(" ", "_").lower()

        return f"inbound/{jurisdiction}/{category}/{topic}/{filename}"

    def _build_metadata_path(
        self,
        jurisdiction: str,
        category: str,
        topic: str,
        filename: str,
    ) -> str:
        """Build storage path for document metadata.

        Args:
            jurisdiction: Document jurisdiction
            category: Document category
            topic: Document topic
            filename: Document filename

        Returns:
            Metadata storage path
        """
        # Sanitize path components
        jurisdiction = jurisdiction.replace(" ", "_").lower()
        category = category.replace(" ", "_").lower()
        topic = topic.replace(" ", "_").lower()

        # Store metadata alongside documents (consistent with local mode)
        return f"inbound/{jurisdiction}/{category}/{topic}/{filename}.metadata.json"

    def download_from_url(
        self,
        url: str,
        metadata: dict[str, Any],
        retries: int = 3,
        backoff: int = 2,
    ) -> str:
        """Download file from URL and store in cloud storage.

        Args:
            url: URL to download from
            metadata: Document metadata (title, jurisdiction, category, topic)
            retries: Number of retry attempts
            backoff: Backoff multiplier for retries

        Returns:
            Document ID

        Raises:
            RuntimeError: If download fails after all retries
        """
        import time

        title = metadata.get("title", "untitled")
        jurisdiction = metadata.get("jurisdiction", "unknown")
        category = metadata.get("category", "misc")
        topic = metadata.get("topic", "general")

        # Extract filename from URL
        from urllib.parse import urlparse

        parsed = urlparse(url)
        filename = Path(parsed.path).name or "downloaded_file"

        # Build storage paths
        doc_path = self._build_document_path(jurisdiction, category, topic, filename)
        meta_path = self._build_metadata_path(jurisdiction, category, topic, filename)

        # Check if already exists
        if self.storage.file_exists(self.container, doc_path):
            logger.info(f"Document already exists: {doc_path}")
            doc_id = self._generate_document_id(url, title)
            return doc_id

        # Download with retries (using browser-like headers to avoid bot detection)
        attempt = 0
        last_error: Exception | None = None
        last_status_code = None

        while attempt < retries:
            try:
                logger.info(f"Downloading {url} (attempt {attempt + 1}/{retries})")
                response = requests.get(
                    url,
                    timeout=30,
                    headers=DEFAULT_HTTP_HEADERS,
                    allow_redirects=True,
                )
                last_status_code = response.status_code

                # Check for bot protection (403/503 from Cloudflare, etc.)
                if response.status_code in (403, 503):
                    # Check if it's Cloudflare protection
                    is_cloudflare = (
                        "cloudflare" in response.headers.get("Server", "").lower()
                        or "cf-ray" in response.headers
                        or "cf-mitigated" in response.headers
                    )
                    if is_cloudflare:
                        logger.warning(
                            f"Cloudflare protection detected for {url}. "
                            "Manual download required."
                        )
                        msg = (
                            f"Cloudflare bot protection blocking access to {url}. "
                            "Please download manually or use alternative methods."
                        )
                        raise RuntimeError(msg)

                response.raise_for_status()

                # Upload document to storage
                from io import BytesIO

                file_obj = BytesIO(response.content)
                self.storage.upload_fileobj(file_obj, self.container, doc_path)

                # Generate document ID and add to metadata
                doc_id = self._generate_document_id(url, title)
                enriched_metadata = {
                    **metadata,
                    "document_id": doc_id,
                    "source_url": url,
                    "filename": filename,
                    "download_timestamp": datetime.now(timezone.utc).isoformat(),
                    "storage_path": doc_path,
                    "storage_provider": self.provider,
                    "sha256": hashlib.sha256(response.content).hexdigest(),
                    "size_bytes": len(response.content),
                }

                # Save metadata
                self.save_metadata(doc_id, enriched_metadata, meta_path)

                logger.info(f"Successfully downloaded and stored: {doc_path}")
                return doc_id

            except requests.exceptions.HTTPError as e:
                last_error = e
                attempt += 1

                # Don't retry on 403/401 - likely bot protection
                if last_status_code in (403, 401):
                    logger.error(
                        f"Access denied (HTTP {last_status_code}) for {url}. "
                        "Likely bot protection or authentication required."
                    )
                    break

                logger.warning(
                    f"HTTP error on attempt {attempt} for {url}: {e}",
                    exc_info=True,
                )
                if attempt < retries:
                    time.sleep(backoff**attempt)

            except Exception as e:
                last_error = e
                attempt += 1
                logger.warning(
                    f"Download attempt {attempt} failed for {url}: {e}",
                    exc_info=True,
                )
                if attempt < retries:
                    time.sleep(backoff**attempt)

        # All retries failed
        msg = f"Failed to download {url} after {retries} attempts: {last_error}"
        raise RuntimeError(msg)

    def download_and_store(
        self,
        url: str,
        metadata: dict[str, Any],
        *,
        doc_id: str,
        prev_error_data: dict[str, Any] | None = None,
        retries: int = 3,
        backoff: int = 2,
        refresh_metadata: bool = False,
    ) -> IngestResult:
        """Download a URL, validate, and store — unified path for all backends.

        Files are named after the document ID, and the new version replaces the
        stored one only after it has been downloaded and validated.

        1. Change detection (skip if unchanged)
        2. Failure history check (skip if 3+ same-reason failures)
        3. Download to a temp file, with retries
        4. Content validation (zero-byte, error pages, truncated PDFs)
        5. Hash comparison (skip if the content is the same after all)
        6. Store the file, then its metadata sidecar

        Args:
            url: URL to download
            metadata: Document metadata dict (title, jurisdiction, category, topic, etc.)
            doc_id: Stable document identifier from source plugin
            prev_error_data: Previous error history from DB (for failure gating)
            retries: Number of download retry attempts
            backoff: Backoff multiplier for retries
            refresh_metadata: If True, rewrite metadata sidecar for existing files

        Returns:
            IngestResult with outcome details for DB tracking
        """
        stored = self._find_stored(doc_id)
        stored_hash = stored.get("sha256", "")

        def failed(change_type: str, reason: str, detail: str = "", attempts: int = 0):
            # Keep the stored hash: the last good copy is still in place
            return IngestResult(
                success=False,
                doc_id=doc_id,
                url=url,
                filename=stored.get("filename") or safe_filename(url),
                content_hash=stored_hash,
                change_type=change_type,
                failure_reason=reason,
                error_detail=detail,
                attempts_this_run=attempts,
                metadata=metadata,
            )

        def unchanged(etag: str | None, last_modified: str | None, rewrite: bool):
            key = stored["storage_path"]
            if rewrite:
                enriched = self._build_sidecar_metadata(
                    metadata,
                    url,
                    doc_id,
                    key,
                    stored["filename"],
                    content_hash=stored_hash,
                    file_size=stored["size_bytes"],
                    etag=etag or stored.get("etag"),
                    last_modified=last_modified or stored.get("last_modified"),
                )
                self._write_metadata_sidecar(f"{key}.metadata.json", enriched)
            local_path = self.storage.get_local_path(self.container, key)
            return IngestResult(
                success=True,
                doc_id=doc_id,
                url=url,
                filename=stored["filename"],
                content_hash=stored_hash,
                file_size_bytes=stored["size_bytes"],
                storage_path=key,
                local_path=str(local_path) if local_path else None,
                change_type="unchanged",
                remote_etag=etag,
                remote_last_modified=last_modified,
                metadata=metadata,
            )

        etag: str | None = None
        last_modified: str | None = None
        # A new address means a new compilation, so there is nothing to compare
        if stored and stored["source_pdf_url"] == url:
            changed, etag, last_modified = check_remote_changed(url, stored)
            if not changed:
                return unchanged(etag, last_modified, rewrite=refresh_metadata)

        if check_needs_attention(prev_error_data):
            reason = (prev_error_data or {}).get("failure_reason", "unknown")
            return failed("skipped_failure", reason)

        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        dl_path = Path(tmp.name)
        try:
            result = download_file(url, tmp.name, retries=retries, backoff=backoff)
            attempts = result.attempts_this_run
            if not result.success:
                return failed(
                    "new", result.failure_reason, result.error_detail, attempts
                )

            validation_error = validate_downloaded_content(dl_path)
            if validation_error:
                logger.warning(
                    "Content validation failed for %s: %s", url, validation_error
                )
                return failed("new", "content_invalid", validation_error, attempts)

            # Prefer the HEAD validators: the next check compares against HEAD
            etag = etag or result.etag
            last_modified = last_modified or result.last_modified
            content_hash = sha256sum(dl_path)
            if stored and content_hash == stored_hash:
                return unchanged(etag, last_modified, rewrite=True)

            filename = safe_filename(url)
            detected_ext = detect_file_type(dl_path)
            if detected_ext and not filename.lower().endswith(detected_ext):
                filename = f"{filename}{detected_ext}"
            extension = detected_ext or Path(filename).suffix.lower()
            doc_key = f"inbound/{doc_id}{extension}"
            file_size = dl_path.stat().st_size

            enriched = self._build_sidecar_metadata(
                metadata,
                url,
                doc_id,
                doc_key,
                filename,
                content_hash=content_hash,
                file_size=file_size,
                etag=etag,
                last_modified=last_modified,
            )
            self.storage.upload_file(tmp.name, self.container, doc_key)
            self._write_metadata_sidecar(f"{doc_key}.metadata.json", enriched)

            # The file type changed, so the old copy has a different name
            if stored and stored["storage_path"] != doc_key:
                self.storage.delete_file(self.container, stored["storage_path"])
                self.storage.delete_file(
                    self.container, f"{stored['storage_path']}.metadata.json"
                )

            local_path = self.storage.get_local_path(self.container, doc_key)
            return IngestResult(
                success=True,
                doc_id=doc_id,
                url=url,
                filename=filename,
                content_hash=content_hash,
                file_size_bytes=file_size,
                storage_path=doc_key,
                local_path=str(local_path) if local_path else None,
                change_type="updated" if stored else "new",
                attempts_this_run=attempts,
                remote_etag=etag,
                remote_last_modified=last_modified,
                metadata=enriched,
            )
        finally:
            dl_path.unlink(missing_ok=True)

    def read_changed_docs(self) -> set[str]:
        """Return the IDs of documents waiting to be indexed."""
        if not self.file_exists(CHANGED_DOCS_KEY):
            return set()
        return set(self.read_json(CHANGED_DOCS_KEY).get("changed_document_ids", []))

    def write_changed_docs(self, doc_ids: set[str]) -> None:
        """Save the IDs of documents waiting to be indexed."""
        self.write_json(
            CHANGED_DOCS_KEY,
            {"changed_document_ids": sorted(doc_ids), "total_changed": len(doc_ids)},
        )

    def is_stored(self, doc_id: str) -> bool:
        """Check whether a downloaded copy of a document is stored."""
        return bool(self._find_stored(doc_id))

    def remove_document(self, doc_id: str) -> None:
        """Delete a document's files from every stage.

        The download goes last: while it exists, an interrupted removal is
        picked up again by the next run.
        """
        inbound_key = self._find_stored(doc_id)["storage_path"]
        for key in (
            f"checks/{doc_id}.json",
            f"chunks/{doc_id}.metadata.json",
            f"chunks/{doc_id}_chunks.json",
            f"processed/{doc_id}.metadata.json",
            f"processed/{doc_id}_parsed.json",
            inbound_key,
            f"{inbound_key}.metadata.json",
        ):
            if self.file_exists(key):
                self.storage.delete_file(self.container, key)

    def _find_stored(self, doc_id: str) -> dict[str, Any]:
        """Return the sidecar metadata of a stored document, or an empty dict."""
        for extension in (".pdf", ".html", ".htm", ""):
            key = f"inbound/{doc_id}{extension}"
            if self.file_exists(key) and self.file_exists(f"{key}.metadata.json"):
                return self.read_json(f"{key}.metadata.json")
        return {}

    def _build_sidecar_metadata(
        self,
        metadata: dict[str, Any],
        url: str,
        doc_id: str,
        storage_path: str,
        filename: str,
        content_hash: str,
        file_size: int,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> dict[str, Any]:
        """Build enriched metadata dict for sidecar JSON."""
        enriched = {
            **metadata,
            "document_id": doc_id,
            "file_id": doc_id,  # name used by citation checks
            "source_pdf_url": url,
            "filename": filename,
            "storage_path": storage_path,
            "storage_provider": self.provider,
            "download_timestamp": datetime.now(timezone.utc).isoformat(),
            "sha256": content_hash,
            "size_bytes": file_size,
            "etag": etag,
            "last_modified": last_modified,
        }
        return enriched

    def _write_metadata_sidecar(self, meta_key: str, metadata: dict[str, Any]) -> None:
        """Write metadata JSON to storage alongside the document."""
        from io import BytesIO

        metadata_json = json.dumps(metadata, indent=2)
        file_obj = BytesIO(metadata_json.encode("utf-8"))
        self.storage.upload_fileobj(file_obj, self.container, meta_key)

    # ------------------------------------------------------------------
    # Generic ETL stage helpers (parse / chunk / embed)
    # ------------------------------------------------------------------

    def list_files_by_prefix(self, prefix: str, suffix: str | None = None) -> list[str]:
        """List storage keys under *prefix*, optionally filtered by *suffix*.

        Args:
            prefix: Storage key prefix (e.g. ``"inbound/"``, ``"processed/"``).
            suffix: If given, only return keys ending with this string
                (e.g. ``"_parsed.json"``).

        Returns:
            Sorted list of storage keys.
        """
        keys = self.storage.list_files(self.container, prefix)
        if suffix:
            keys = [k for k in keys if k.endswith(suffix)]
        return sorted(keys)

    def list_inbound_files(self, extensions: list[str] | None = None) -> list[str]:
        """List document files in the ``inbound/`` prefix.

        Args:
            extensions: Allowed file extensions (e.g. ``[".pdf", ".html"]``).
                If *None*, all files are returned.

        Returns:
            Sorted list of storage keys.
        """
        keys = self.storage.list_files(self.container, "inbound/")
        if extensions:
            exts = {e.lower() for e in extensions}
            keys = [k for k in keys if Path(k).suffix.lower() in exts]
        return sorted(keys)

    def ensure_local(self, key: str) -> Path:
        """Return a local filesystem path for *key*.

        * **Local backend** — returns the resolved path directly (zero-copy).
        * **Cloud backend** — downloads the object to a cache directory and
          returns the local path.  Repeated calls for the same key reuse the
          cached file.

        Args:
            key: Storage key (e.g. ``"inbound/federal/legislation/doc.pdf"``).

        Returns:
            Path to a local file that can be opened directly.
        """
        local = self.storage.get_local_path(self.container, key)
        if local is not None:
            return local

        # Cloud mode — download to a cache dir
        if not hasattr(self, "_cache_dir"):
            self._cache_dir = Path(tempfile.mkdtemp(prefix="etl_cache_"))
        cached = self._cache_dir / key.replace("/", "_")
        if not cached.exists():
            cached.parent.mkdir(parents=True, exist_ok=True)
            self.storage.download_file(self.container, key, str(cached))
        return cached

    def read_json(self, key: str) -> Any:
        """Read and parse a JSON file from storage.

        Args:
            key: Storage key for the JSON file.

        Returns:
            Parsed JSON (usually a dict or list).
        """
        from io import BytesIO

        buf = BytesIO()
        self.storage.download_fileobj(self.container, key, buf)
        buf.seek(0)
        return json.loads(buf.read().decode("utf-8"))

    def read_text(self, key: str, encoding: str = "utf-8") -> str:
        """Read a text file from storage and return its content as a string.

        Args:
            key: Storage key for the text file.
            encoding: Character encoding (default ``utf-8``).

        Returns:
            File content as a string.
        """
        from io import BytesIO

        buf = BytesIO()
        self.storage.download_fileobj(self.container, key, buf)
        buf.seek(0)
        return buf.read().decode(encoding)

    def write_json(self, key: str, data: Any) -> None:
        """Serialize *data* as JSON and write to storage.

        Args:
            key: Destination storage key.
            data: JSON-serializable object.
        """
        from io import BytesIO

        payload = json.dumps(data, indent=2).encode("utf-8")
        self.storage.upload_fileobj(BytesIO(payload), self.container, key)

    def write_file(self, local_path: str | Path, key: str) -> None:
        """Upload a local file to storage.

        Args:
            local_path: Path to the file on the local filesystem.
            key: Destination storage key.
        """
        self.storage.upload_file(str(local_path), self.container, key)

    def file_exists(self, key: str) -> bool:
        """Check whether *key* exists in storage.

        Args:
            key: Storage key to check.

        Returns:
            True if the object exists.
        """
        return self.storage.file_exists(self.container, key)

    # ------------------------------------------------------------------
    # Lifecycle / cleanup
    # ------------------------------------------------------------------

    def cleanup(self) -> None:
        """Remove the temporary cache directory, if one was created."""
        import shutil as _shutil  # noqa: PLC0415

        cache = getattr(self, "_cache_dir", None)
        if cache is not None and cache.exists():
            _shutil.rmtree(cache, ignore_errors=True)
            del self._cache_dir

    def __del__(self) -> None:
        """Best-effort cleanup on garbage collection."""
        self.cleanup()

    def __enter__(self) -> "ETLStorageAdapter":
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()

    def save_document(
        self,
        content: bytes | str,
        metadata: dict[str, Any],
    ) -> str:
        """Save document content and metadata to storage.

        Args:
            content: Document content (bytes or string)
            metadata: Document metadata

        Returns:
            Document ID
        """
        jurisdiction = metadata.get("jurisdiction", "unknown")
        category = metadata.get("category", "misc")
        topic = metadata.get("topic", "general")
        filename = metadata.get("filename", "document")

        # Build storage paths
        doc_path = self._build_document_path(jurisdiction, category, topic, filename)
        meta_path = self._build_metadata_path(jurisdiction, category, topic, filename)

        # Convert content to bytes if string
        if isinstance(content, str):
            content_bytes = content.encode("utf-8")
        else:
            content_bytes = content

        # Upload document
        from io import BytesIO

        file_obj = BytesIO(content_bytes)
        self.storage.upload_fileobj(file_obj, self.container, doc_path)

        # Generate document ID
        doc_id = self._generate_document_id(
            metadata.get("source_url", ""), metadata.get("title", "")
        )

        # Enrich metadata
        enriched_metadata = {
            **metadata,
            "document_id": doc_id,
            "storage_path": doc_path,
            "storage_provider": self.provider,
            "upload_timestamp": datetime.now(timezone.utc).isoformat(),
            "sha256": hashlib.sha256(content_bytes).hexdigest(),
            "size_bytes": len(content_bytes),
        }

        # Save metadata
        self.save_metadata(doc_id, enriched_metadata, meta_path)

        logger.info(f"Saved document: {doc_path}")
        return doc_id

    def load_document(self, document_id: str, metadata: dict[str, Any]) -> bytes:
        """Load document content from storage.

        Args:
            document_id: Document ID
            metadata: Document metadata (with storage_path)

        Returns:
            Document content as bytes

        Raises:
            ValueError: If document not found
        """
        storage_path = metadata.get("storage_path")
        if not storage_path:
            msg = f"No storage_path in metadata for document {document_id}"
            raise ValueError(msg)

        if not self.storage.file_exists(self.container, storage_path):
            msg = f"Document not found: {storage_path}"
            raise ValueError(msg)

        # Download document
        from io import BytesIO

        file_obj = BytesIO()
        self.storage.download_fileobj(self.container, storage_path, file_obj)
        file_obj.seek(0)

        return file_obj.read()

    def save_metadata(
        self,
        document_id: str,
        metadata: dict[str, Any],
        metadata_path: str | None = None,
    ) -> None:
        """Save document metadata to storage.

        Args:
            document_id: Document ID
            metadata: Metadata dictionary
            metadata_path: Optional custom metadata path
        """
        if metadata_path is None:
            metadata_path = f"metadata/{document_id}.json"

        # Convert metadata to JSON
        metadata_json = json.dumps(metadata, indent=2)

        # Upload metadata
        from io import BytesIO

        file_obj = BytesIO(metadata_json.encode("utf-8"))
        self.storage.upload_fileobj(file_obj, self.container, metadata_path)

        logger.debug(f"Saved metadata: {metadata_path}")

    def load_metadata(self, document_id: str) -> dict[str, Any]:
        """Load document metadata from storage.

        Args:
            document_id: Document ID

        Returns:
            Metadata dictionary

        Raises:
            ValueError: If metadata not found
        """
        metadata_path = f"metadata/{document_id}.json"

        if not self.storage.file_exists(self.container, metadata_path):
            msg = f"Metadata not found for document: {document_id}"
            raise ValueError(msg)

        # Download metadata
        from io import BytesIO

        file_obj = BytesIO()
        self.storage.download_fileobj(self.container, metadata_path, file_obj)
        file_obj.seek(0)

        return json.loads(file_obj.read().decode("utf-8"))

    def save_chunks(self, chunks: list[dict[str, Any]], document_id: str) -> None:
        """Save processed chunks to storage.

        Args:
            chunks: List of chunk dictionaries
            document_id: Parent document ID
        """
        for i, chunk in enumerate(chunks):
            chunk_path = f"chunks/{document_id}/{i:06d}.json"
            chunk_data = json.dumps(chunk, indent=2)

            # Upload chunk
            from io import BytesIO

            file_obj = BytesIO(chunk_data.encode("utf-8"))
            self.storage.upload_fileobj(file_obj, self.container, chunk_path)

        logger.info(f"Saved {len(chunks)} chunks for document {document_id}")

    def load_chunks(self, document_id: str) -> list[dict[str, Any]]:
        """Load all chunks for a document from storage.

        Args:
            document_id: Document ID

        Returns:
            List of chunk dictionaries
        """
        chunk_prefix = f"chunks/{document_id}/"
        chunk_files = self.storage.list_files(self.container, chunk_prefix)

        chunks = []
        for chunk_file in sorted(chunk_files):
            from io import BytesIO

            file_obj = BytesIO()
            self.storage.download_fileobj(self.container, chunk_file, file_obj)
            file_obj.seek(0)

            chunk_data = json.loads(file_obj.read().decode("utf-8"))
            chunks.append(chunk_data)

        logger.info(f"Loaded {len(chunks)} chunks for document {document_id}")
        return chunks

    def list_documents(
        self,
        jurisdiction: str | None = None,
        category: str | None = None,
        topic: str | None = None,
    ) -> list[dict[str, Any]]:
        """List documents in storage with optional filters.

        Args:
            jurisdiction: Filter by jurisdiction
            category: Filter by category
            topic: Filter by topic

        Returns:
            List of document metadata dictionaries
        """
        prefix = "inbound/"
        filters = {"jurisdiction": jurisdiction, "category": category, "topic": topic}

        # List metadata files (*.metadata.json)
        metadata_files = self.storage.list_files(self.container, prefix)

        documents = []
        for meta_file in metadata_files:
            if not meta_file.endswith(".metadata.json"):
                continue

            try:
                from io import BytesIO

                file_obj = BytesIO()
                self.storage.download_fileobj(self.container, meta_file, file_obj)
                file_obj.seek(0)

                metadata = json.loads(file_obj.read().decode("utf-8"))
                if all(
                    str(metadata.get(field, "")).lower() == wanted.lower()
                    for field, wanted in filters.items()
                    if wanted
                ):
                    documents.append(metadata)
            except Exception as e:
                logger.warning(f"Failed to load metadata from {meta_file}: {e}")
                continue

        logger.info(f"Listed {len(documents)} documents matching {filters}")
        return documents

    def delete_document(self, document_id: str, metadata: dict[str, Any]) -> None:
        """Delete document and associated data from storage.

        Args:
            document_id: Document ID
            metadata: Document metadata (with storage paths)
        """
        # Delete document
        if storage_path := metadata.get("storage_path"):
            if self.storage.file_exists(self.container, storage_path):
                self.storage.delete_file(self.container, storage_path)
                logger.info(f"Deleted document: {storage_path}")

            # Delete metadata (stored alongside document)
            metadata_path = f"{storage_path}.metadata.json"
            if self.storage.file_exists(self.container, metadata_path):
                self.storage.delete_file(self.container, metadata_path)
                logger.info(f"Deleted metadata: {metadata_path}")

        # Delete chunks
        chunk_prefix = f"chunks/{document_id}/"
        chunk_files = self.storage.list_files(self.container, chunk_prefix)
        for chunk_file in chunk_files:
            self.storage.delete_file(self.container, chunk_file)

        logger.info(f"Deleted {len(chunk_files)} chunks for document {document_id}")

    def get_storage_info(self) -> dict[str, Any]:
        """Get information about the storage backend.

        Returns:
            Dictionary with storage backend information
        """
        return {
            "provider": self.provider,
            "container": self.container,
            "backend_type": type(self.storage).__name__,
        }
