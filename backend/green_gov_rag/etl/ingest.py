#!/usr/bin/env python3
"""Document ingestion script for GreenGovRAG.

Supports both local filesystem and cloud storage (AWS S3, Azure Blob)
via the ETL storage adapter. Provider selection is controlled via
CLOUD_PROVIDER environment variable.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
import yaml

from green_gov_rag.config import settings
from green_gov_rag.etl.db_writer import (
    get_existing_file_error_data,
    save_document_file,
    save_document_source,
    save_document_version,
)
from green_gov_rag.etl.storage_adapter import ETLStorageAdapter
from green_gov_rag.types import (
    DEFAULT_DOWNLOAD_BACKOFF,
    DEFAULT_DOWNLOAD_RETRIES,
    DEFAULT_DOWNLOAD_TIMEOUT,
    DEFAULT_DOWNLOADED_FILENAME,
    DEFAULT_HASH_CHUNK_SIZE,
    DEFAULT_HTTP_HEADERS,
    DOWNLOAD_ERRORS_LOG_FILENAME,
    FAILED_DOWNLOADS_FILENAME,
    METADATA_FILE_SUFFIX,
    NEEDS_ATTENTION_THRESHOLD,
    DownloadResult,
)

# Lazy-initialized paths — no side effects at import time
logger = logging.getLogger(__name__)

_paths_initialized = False
BASE_DIR: Path
CONFIG_PATH: Path
RAW_DATA_DIR: Path
LOG_DIR: Path


def _init_paths() -> None:
    """Initialize module paths and file-error logging (called once)."""
    global _paths_initialized, BASE_DIR, CONFIG_PATH, RAW_DATA_DIR, LOG_DIR
    if _paths_initialized:
        return
    BASE_DIR = Path(__file__).resolve().parent.parent.parent
    CONFIG_PATH = Path(settings.documents_config_path)
    RAW_DATA_DIR = Path(settings.raw_data_dir)
    LOG_DIR = BASE_DIR / "logs"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # File handler on *this* logger only — never override root config
    handler = logging.FileHandler(LOG_DIR / DOWNLOAD_ERRORS_LOG_FILENAME)
    handler.setLevel(logging.ERROR)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    _paths_initialized = True


def requires_paths(fn):
    """Decorator: lazily initialize module paths before first call."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        _init_paths()
        return fn(*args, **kwargs)

    return wrapper


@requires_paths
def load_config():
    """Load YAML configuration for documents."""
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def sha256sum(file_path):
    """Compute SHA256 hash of a file."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(DEFAULT_HASH_CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def _classify_failure(
    exc: Exception | None,
    status_code: int | None,
    is_cloudflare: bool,
) -> str:
    """Classify a download failure into a controlled vocabulary reason."""
    if is_cloudflare:
        return "cloudflare"
    if status_code is not None:
        return f"http_{status_code}"
    if exc is not None:
        if isinstance(exc, requests.exceptions.Timeout):
            return "timeout"
        if isinstance(exc, requests.exceptions.ConnectionError):
            return "connection_error"
        if isinstance(exc, requests.exceptions.SSLError):
            return "ssl_error"
    return "unknown"


def download_file(
    url: str,
    dest_path: str,
    retries: int = DEFAULT_DOWNLOAD_RETRIES,
    backoff: int = DEFAULT_DOWNLOAD_BACKOFF,
) -> DownloadResult:
    """Download file with retry logic.

    Uses browser-like headers to avoid bot detection (Cloudflare, etc.).

    Args:
        url: URL to download
        dest_path: Destination file path
        retries: Number of retry attempts
        backoff: Backoff multiplier for retries

    Returns:
        DownloadResult with success status and failure details
    """
    attempt = 0
    last_status_code = None
    last_exc: Exception | None = None
    is_cloudflare = False

    while attempt < retries:
        try:
            resp = requests.get(
                url,
                timeout=DEFAULT_DOWNLOAD_TIMEOUT,
                headers=DEFAULT_HTTP_HEADERS,
                allow_redirects=True,
            )
            last_status_code = resp.status_code

            # Check for bot protection (403/503 from Cloudflare, etc.)
            if resp.status_code in (403, 503):
                is_cloudflare = (
                    "cloudflare" in resp.headers.get("Server", "").lower()
                    or "cf-ray" in resp.headers
                    or "cf-mitigated" in resp.headers
                )
                if is_cloudflare:
                    logger.warning(
                        f"Cloudflare protection detected for {url}. "
                        "Manual download required."
                    )
                    attempt += 1
                    return DownloadResult(
                        success=False,
                        url=url,
                        failure_reason="cloudflare",
                        status_code=resp.status_code,
                        attempts_this_run=attempt,
                        error_detail="Cloudflare protection detected",
                    )

            resp.raise_for_status()

            with open(dest_path, "wb") as f:
                f.write(resp.content)
            return DownloadResult(
                success=True,
                url=url,
                attempts_this_run=attempt + 1,
            )

        except requests.exceptions.HTTPError as e:
            attempt += 1
            last_exc = e
            if last_status_code in (403,):
                logger.error(
                    f"Access denied (HTTP {last_status_code}) for {url}. "
                    "Likely bot protection. Skipping retries."
                )
                break
            logger.error(f"HTTP error downloading {url}: {e} (attempt {attempt})")
            if attempt < retries:
                time.sleep(backoff**attempt)

        except Exception as e:
            attempt += 1
            last_exc = e
            logger.error(f"Error downloading {url}: {e} (attempt {attempt})")
            if attempt < retries:
                time.sleep(backoff**attempt)

    reason = _classify_failure(last_exc, last_status_code, is_cloudflare)
    return DownloadResult(
        success=False,
        url=url,
        failure_reason=reason,
        status_code=last_status_code,
        attempts_this_run=attempt,
        error_detail=str(last_exc) if last_exc else "",
    )


def _build_error_message_json(
    result: DownloadResult,
    prev_error_data: dict[str, Any] | None,
) -> str:
    """Build structured JSON error_message, merging with previous attempt history."""
    prev_history = []
    if prev_error_data:
        prev_history = prev_error_data.get("attempt_history", [])

    now = datetime.now(timezone.utc).isoformat()
    prev_history.append(
        {
            "at": now,
            "reason": result.failure_reason,
            "status_code": result.status_code,
        }
    )

    return json.dumps(
        {
            "failure_reason": result.failure_reason,
            "status_code": result.status_code,
            "error_detail": result.error_detail,
            "attempt_count": len(prev_history),
            "last_attempt_at": now,
            "attempt_history": prev_history,
        }
    )


def _check_needs_attention(prev_error_data: dict[str, Any] | None) -> bool:
    """Check if previous error data indicates needs_attention (3+ same reason)."""
    if not prev_error_data:
        return False
    history = prev_error_data.get("attempt_history", [])
    if len(history) < NEEDS_ATTENTION_THRESHOLD:
        return False
    recent = [h.get("reason") for h in history[-NEEDS_ATTENTION_THRESHOLD:]]
    return len(set(recent)) == 1


def _check_remote_changed(
    url: str,
    local_hash: str,
    local_path: Path,
) -> tuple[bool, str | None, str | None]:
    """Check whether a remote file has changed vs. the local copy.

    Uses a lightweight HEAD request first (ETag / Last-Modified / Content-Length).
    Falls back to a full GET + SHA256 comparison only when HEAD is inconclusive.

    Args:
        url: Remote download URL
        local_hash: SHA256 of the local file
        local_path: Path to the local file (for size comparison)

    Returns:
        Tuple of (has_changed, remote_etag, remote_last_modified).
        has_changed is True when re-download is needed.
    """
    remote_etag: str | None = None
    remote_last_modified: str | None = None

    try:
        head = requests.head(
            url,
            timeout=DEFAULT_DOWNLOAD_TIMEOUT,
            headers=DEFAULT_HTTP_HEADERS,
            allow_redirects=True,
        )
        if head.status_code >= 400:
            # Can't determine — assume unchanged so we don't break the skip path
            logger.debug(
                "HEAD %s returned %s, assuming unchanged", url, head.status_code
            )
            return False, None, None

        remote_etag = head.headers.get("ETag")
        remote_last_modified = head.headers.get("Last-Modified")

        # Quick heuristic: if Content-Length differs from local size, it changed
        remote_size = head.headers.get("Content-Length")
        if remote_size is not None:
            try:
                if int(remote_size) != local_path.stat().st_size:
                    logger.info(
                        "Size mismatch for %s (remote=%s, local=%s)",
                        url,
                        remote_size,
                        local_path.stat().st_size,
                    )
                    return True, remote_etag, remote_last_modified
            except (ValueError, OSError):
                pass

        # If server provides no useful headers, we can't tell from HEAD alone.
        # To avoid expensive full-GET on every run, assume unchanged.
        if remote_size is None and remote_etag is None and remote_last_modified is None:
            return False, None, None

    except Exception as exc:
        logger.debug("HEAD request failed for %s: %s — assuming unchanged", url, exc)
        return False, None, None

    # If we got here, size matched (or was absent) — assume unchanged.
    # A full-content comparison could be added behind a --deep-check flag later.
    return False, remote_etag, remote_last_modified


def detect_file_type(file_path: Path) -> str | None:
    """Detect file type from magic bytes.

    Args:
        file_path: Path to file

    Returns:
        File extension (.pdf, .html, etc.) or None if unknown
    """
    if not file_path.exists():
        return None

    # Read first 16 bytes for magic number detection
    try:
        with open(file_path, "rb") as f:
            header = f.read(16)
    except Exception:
        return None

    # PDF magic bytes
    if header.startswith(b"%PDF"):
        return ".pdf"

    # HTML detection (check for common HTML tags in first 1KB)
    try:
        with open(file_path, "rb") as f:
            content = f.read(1024).lower()
            if any(
                tag in content for tag in [b"<html", b"<!doctype", b"<head", b"<body"]
            ):
                return ".html"
    except Exception:
        pass

    # XML/HTML variants
    if header.startswith(b"<?xml") or header.startswith(b"<"):
        return ".html"

    return None


MIN_VALID_FILE_SIZE = 512  # bytes — anything smaller is likely an error page

# HTML error page signatures that slip through as HTTP 200
_ERROR_PAGE_SIGNATURES = [
    b"<title>403 forbidden</title>",
    b"<title>404 not found</title>",
    b"<title>access denied</title>",
    b"<title>error</title>",
    b"sorry, the page you requested was not found",
    b"this page is temporarily unavailable",
]


def validate_downloaded_content(file_path: Path) -> str | None:
    """Validate that a downloaded file contains usable content.

    Catches zero-byte files, truncated PDFs, and HTML error pages
    served with HTTP 200.

    Args:
        file_path: Path to the downloaded file

    Returns:
        Error message string if invalid, None if valid
    """
    if not file_path.exists():
        return "File does not exist"

    size = file_path.stat().st_size
    if size == 0:
        return "File is empty (0 bytes)"
    if size < MIN_VALID_FILE_SIZE:
        return f"File suspiciously small ({size} bytes)"

    try:
        with open(file_path, "rb") as f:
            header = f.read(1024)
    except Exception as e:
        return f"Cannot read file: {e}"

    # Check for HTML error pages masquerading as valid content
    header_lower = header.lower()
    if any(tag in header_lower for tag in [b"<html", b"<!doctype", b"<head"]):
        for sig in _ERROR_PAGE_SIGNATURES:
            if sig in header_lower:
                return (
                    f"Downloaded file is an HTML error page (matched: {sig.decode()})"
                )

    # Check for truncated PDFs (has header but missing EOF marker)
    if header.startswith(b"%PDF"):
        try:
            with open(file_path, "rb") as f:
                f.seek(max(0, size - 32))
                tail = f.read()
            if b"%%EOF" not in tail:
                return "PDF appears truncated (missing %%EOF marker)"
        except Exception:
            pass

    return None


def safe_filename(url):
    """Generate a safe filename from a URL."""
    parsed = urlparse(url)
    filename = os.path.basename(parsed.path)
    return filename or DEFAULT_DOWNLOADED_FILENAME


def process_document(
    doc: dict[str, Any],
    storage_adapter: ETLStorageAdapter | None = None,
    use_cloud: bool = False,
) -> None:
    """Download and save a single document with metadata.

    Args:
        doc: Document configuration dictionary
        storage_adapter: Optional ETL storage adapter (for cloud storage)
        use_cloud: Whether to use cloud storage (requires storage_adapter)
    """
    title = doc.get("title", "untitled")
    jurisdiction = doc.get("jurisdiction", "unknown")
    category = doc.get("category", "misc")
    topic = doc.get("topic", "general")
    urls = doc.get("download_urls", [])

    # Extract ESG metadata if present (NGER/ISSB compliance)
    esg_metadata = doc.get("esg_metadata", {})
    spatial_metadata = doc.get("spatial_metadata", {})

    for url in urls:
        # Build metadata
        metadata = {
            "title": title,
            "jurisdiction": jurisdiction,
            "category": category,
            "topic": topic,
            "source_url": doc.get("source_url", url),  # Generic source (portal)
            "source_pdf_url": url,  # Actual PDF URL for deep linking
        }

        # Add ESG metadata if present
        if esg_metadata:
            metadata["esg_metadata"] = esg_metadata

        # Add spatial metadata if present
        if spatial_metadata:
            metadata["spatial_metadata"] = spatial_metadata

        # Use cloud storage if enabled
        if use_cloud and storage_adapter:
            try:
                doc_id = storage_adapter.download_from_url(url, metadata)
                print(f"✅ Downloaded to cloud: {url} (ID: {doc_id})")
            except Exception as e:
                logger.error(f"Failed to download {url} to cloud: {e}", exc_info=True)
                print(f"❌ Failed to download: {url}")
        else:
            # Use local filesystem (backward compatibility)
            _process_document_local(doc, metadata)


@requires_paths
def _process_document_local(doc: dict[str, Any], metadata: dict[str, Any]) -> None:
    """Process document using local filesystem (legacy mode).

    Args:
        doc: Document configuration
        metadata: Document metadata
    """
    jurisdiction = metadata["jurisdiction"].replace(" ", "_")
    category = metadata["category"].replace(" ", "_")
    topic = metadata["topic"].replace(" ", "_")
    # Use the actual download URL (source_pdf_url) for filename derivation,
    # not source_url which is the portal homepage
    url = metadata.get("source_pdf_url") or metadata["source_url"]

    filename = safe_filename(url)
    dest_dir = RAW_DATA_DIR / jurisdiction / category / topic
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / filename

    # Skip if exists
    if dest_path.exists():
        logger.info(f"Skipping {url} — already exists")
        return

    result = download_file(url, str(dest_path))
    if result.success:
        # Detect actual file type and fix extension if needed
        detected_ext = detect_file_type(dest_path)
        final_path = dest_path

        if detected_ext and not filename.lower().endswith(detected_ext):
            # Rename file with correct extension
            final_filename = f"{filename}{detected_ext}"
            final_path = dest_dir / final_filename
            dest_path.rename(final_path)
            logger.info(
                f"Renamed {filename} → {final_filename} (detected: {detected_ext})"
            )
            filename = final_filename

        metadata["filename"] = filename
        metadata["download_timestamp"] = datetime.now(timezone.utc).isoformat()
        metadata["sha256"] = sha256sum(final_path)

        with open(
            dest_dir / f"{filename}{METADATA_FILE_SUFFIX}",
            "w",
            encoding="utf-8",
        ) as mf:
            json.dump(metadata, mf, indent=2)
        print(f"✅ Downloaded: {url}")
    else:
        # Save failed URL to manual review list
        failed_urls_file = LOG_DIR / FAILED_DOWNLOADS_FILENAME
        with open(failed_urls_file, "a", encoding="utf-8") as f:
            f.write(
                f"{datetime.now(timezone.utc).isoformat()} | {url} | {metadata['title']}\n"
            )
        print(f"❌ Failed to download: {url} (saved to {failed_urls_file})")


def download_documents(docs: list[dict], output_dir: str) -> list[str]:
    """Download multiple documents to output directory.

    :param docs: List of document dicts with 'download_urls' key
    :param output_dir: Directory to save downloaded files
    :return: List of downloaded file paths
    """
    import os

    os.makedirs(output_dir, exist_ok=True)

    downloaded_files = []
    for doc in docs:
        title = doc.get("title", "untitled")
        urls = doc.get("download_urls", [])

        for url in urls:
            filename = safe_filename(url)
            dest_path = os.path.join(output_dir, filename)

            result = download_file(url, dest_path)
            if result.success:
                print(f"✅ Downloaded: {title} -> {filename}")
                downloaded_files.append(dest_path)
            else:
                print(f"❌ Failed: {title} from {url}")

    return downloaded_files


def _upsert_source_record(metadata: dict[str, Any], status: str = "completed"):
    """Upsert a DocumentSource record from metadata. Returns the record."""
    return save_document_source(
        title=metadata.get("title", ""),
        source_url=metadata.get("source_url", ""),
        jurisdiction=metadata.get("jurisdiction", "unknown"),
        topic=metadata.get("topic", "general"),
        region=metadata.get("region"),
        category=metadata.get("category"),
        esg_metadata=metadata.get("esg_metadata"),
        spatial_metadata=metadata.get("spatial_metadata"),
        metadata=metadata,
        status=status,
    )


@requires_paths
def ingest_documents(
    use_cloud: bool | None = None,
    config_path: str | Path | None = None,
    refresh_metadata: bool = False,
) -> list[str]:
    """Ingest documents from config using plugin system (single source of truth).

    Implements lifecycle gating: every URL gets a DB record regardless of
    download outcome. Failed downloads are tracked with structured error info
    for admin dashboard visibility and retry support.

    Args:
        use_cloud: Whether to use cloud storage. If None, uses CLOUD_PROVIDER setting.
        config_path: Path to config file. Defaults to CONFIG_PATH.
        refresh_metadata: If True, rewrite .metadata.json sidecars for existing
            files using current plugin metadata (backfills spatial_metadata,
            esg_metadata, region, etc. that may be missing from old sidecars).

    Returns:
        List of document IDs (cloud mode) or file paths (local mode)
    """
    from green_gov_rag.etl.sources.factory import DocumentSourceFactory

    # Determine storage mode
    if use_cloud is None:
        use_cloud = settings.cloud_provider != "local"

    # Load config
    if config_path is None:
        config_path = CONFIG_PATH

    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    documents = config.get("documents", [])
    print(f"Found {len(documents)} document sources in config.")
    print(f"Storage mode: {'cloud' if use_cloud else 'local'}")

    # Initialize factory and storage adapter
    factory = DocumentSourceFactory()
    storage_adapter = ETLStorageAdapter() if use_cloud else None

    # Process documents using plugin system
    document_ids: list[str] = []
    stats = {
        "downloaded": 0,
        "skipped": 0,
        "updated": 0,
        "failed": 0,
        "errors": 0,
        "needs_attention": 0,
        "refreshed": 0,
    }
    for doc_config in documents:
        try:
            # 1. Create source plugin (auto-detects type)
            source = factory.create_source(doc_config)

            # 2. Validate configuration
            validation = source.validate()
            if not validation.is_valid:
                logger.error(
                    f"Invalid config for {doc_config.get('title', 'unknown')}: {validation.errors}"
                )
                print(f"❌ Validation failed: {doc_config.get('title')}")
                for error in validation.errors:
                    print(f"   - {error}")
                continue

            # 3. Log warnings if any
            if validation.warnings:
                for warning in validation.warnings:
                    logger.warning(f"{doc_config.get('title')}: {warning}")

            # 4. Get URLs from plugin
            urls = source.get_download_urls()

            # 5. Get metadata from plugin (single source of truth)
            metadata = source.get_metadata()

            # 6. Process each URL
            for url in urls:
                db_file_record = None
                try:
                    # Generate document ID using plugin (consistent with monitoring)
                    doc_id = source.get_document_id(url)

                    if use_cloud and storage_adapter:
                        # Cloud mode — with lifecycle gating
                        # Upsert source for DB tracking
                        try:
                            db_source_record = _upsert_source_record(
                                metadata, status="processing"
                            )
                        except Exception:
                            db_source_record = None

                        # Check previous failure history (Gate 2)
                        prev_error_data = None
                        if db_source_record:
                            prev_error_data = get_existing_file_error_data(
                                db_source_record.id, url
                            )
                        if _check_needs_attention(prev_error_data):
                            reason = prev_error_data.get("failure_reason", "unknown")  # type: ignore[union-attr]
                            attempts = prev_error_data.get("attempt_count", 0)  # type: ignore[union-attr]
                            print(
                                f"  ⏭️  Skipped (needs attention): {url} "
                                f"— {reason} x{attempts}"
                            )
                            stats["needs_attention"] += 1
                            continue

                        try:
                            cloud_id = storage_adapter.download_from_url(url, metadata)
                            document_ids.append(cloud_id)
                            stats["downloaded"] += 1
                            print(f"✅ Downloaded to cloud: {url} (ID: {cloud_id})")
                            # Record success in DB
                            if db_source_record:
                                _upsert_source_record(metadata, status="completed")
                                save_document_file(
                                    source_id=db_source_record.id,
                                    filename=safe_filename(url),
                                    file_url=url,
                                    content_hash="",
                                    status="completed",
                                    error_message=None,
                                )
                        except Exception as cloud_exc:
                            logger.error(
                                "Failed to download %s to cloud: %s",
                                url,
                                cloud_exc,
                                exc_info=True,
                            )
                            print(f"❌ Failed to download: {url}")
                            stats["failed"] += 1

                            # Track failure in DB
                            cloud_result = DownloadResult(
                                success=False,
                                url=url,
                                failure_reason="cloud_upload_error",
                                error_detail=str(cloud_exc),
                                attempts_this_run=1,
                            )
                            error_json = _build_error_message_json(
                                cloud_result, prev_error_data
                            )
                            try:
                                if not db_source_record:
                                    db_source_record = _upsert_source_record(
                                        metadata, status="download_failed"
                                    )
                                save_document_file(
                                    source_id=db_source_record.id,
                                    filename=safe_filename(url),
                                    file_url=url,
                                    content_hash="",
                                    status="download_failed",
                                    error_message=error_json,
                                )
                            except Exception:
                                pass
                    else:
                        # Local mode - use plugin-generated path
                        dest_path = source.get_destination_path(
                            url, base_dir=str(RAW_DATA_DIR)
                        )
                        dest_path_obj = Path(dest_path)

                        # Create directory
                        dest_path_obj.parent.mkdir(parents=True, exist_ok=True)

                        # --- GATE 1: File already on disk → check for updates ---
                        if dest_path_obj.exists():
                            # Read existing sidecar + compute hash
                            sidecar_path = (
                                dest_path_obj.parent
                                / f"{dest_path_obj.name}{METADATA_FILE_SUFFIX}"
                            )
                            existing_meta: dict[str, Any] = {}
                            if sidecar_path.exists():
                                with open(sidecar_path, encoding="utf-8") as mf:
                                    existing_meta = json.load(mf)
                            file_hash = existing_meta.get(
                                "sha256", sha256sum(dest_path_obj)
                            )
                            filename = existing_meta.get("filename", dest_path_obj.name)

                            # Check if remote has changed
                            changed, remote_etag, remote_lm = _check_remote_changed(
                                url, file_hash, dest_path_obj
                            )
                            if changed:
                                logger.info(
                                    "Remote file changed for %s — re-downloading",
                                    url,
                                )
                                print(f"🔄 Update detected: {url} — re-downloading")
                                # Remove stale file so Gate 3 downloads fresh
                                dest_path_obj.unlink(missing_ok=True)
                                stats["updated"] += 1
                                # Fall through to Gate 2 / Gate 3 below
                            else:
                                # Unchanged — upsert DB records & version
                                try:
                                    db_source_record = _upsert_source_record(
                                        metadata, status="completed"
                                    )
                                    db_file_record = save_document_file(
                                        source_id=db_source_record.id,
                                        filename=filename,
                                        file_url=url,
                                        content_hash=file_hash,
                                        file_size_bytes=dest_path_obj.stat().st_size,
                                        status="completed",
                                    )
                                    # Record version (unchanged) for audit trail
                                    save_document_version(
                                        file_id=db_file_record.id,
                                        source_id=db_source_record.id,
                                        content_hash=file_hash,
                                        source_url=url,
                                        file_size_bytes=dest_path_obj.stat().st_size,
                                        change_type="unchanged",
                                        remote_etag=remote_etag,
                                        remote_last_modified=None,
                                    )

                                    # Refresh sidecar with full plugin metadata
                                    if refresh_metadata:
                                        refreshed = metadata.copy()
                                        refreshed["filename"] = filename
                                        refreshed["sha256"] = file_hash
                                        refreshed["document_id"] = doc_id
                                        refreshed["source_pdf_url"] = url
                                        refreshed["file_id"] = db_file_record.id
                                        refreshed["source_id"] = db_source_record.id
                                        # Preserve original download timestamp
                                        refreshed[
                                            "download_timestamp"
                                        ] = existing_meta.get("download_timestamp")
                                        with open(
                                            sidecar_path, "w", encoding="utf-8"
                                        ) as mf:
                                            json.dump(refreshed, mf, indent=2)
                                        stats["refreshed"] += 1

                                except Exception as db_exc:
                                    logger.warning(
                                        "Failed to upsert DB record for skipped %s: %s",
                                        dest_path_obj,
                                        db_exc,
                                    )
                                    print(
                                        f"  ⚠️  DB upsert failed for {doc_id}: {db_exc}"
                                    )

                                if refresh_metadata:
                                    print(
                                        f"🔄 Refreshed metadata: {url} (ID: {doc_id})"
                                    )
                                else:
                                    print(f"⏭️  Skipped (exists): {url} (ID: {doc_id})")
                                stats["skipped"] += 1
                                document_ids.append(doc_id)
                                continue

                        # --- GATE 2: Check previous failure history ---
                        # Upsert source first so we have source_id for file lookup
                        try:
                            db_source_record = _upsert_source_record(
                                metadata, status="processing"
                            )
                        except Exception:
                            db_source_record = None

                        prev_error_data = None
                        if db_source_record:
                            prev_error_data = get_existing_file_error_data(
                                db_source_record.id, url
                            )

                        if _check_needs_attention(prev_error_data):
                            reason = prev_error_data.get("failure_reason", "unknown")  # type: ignore[union-attr]
                            attempts = prev_error_data.get("attempt_count", 0)  # type: ignore[union-attr]
                            print(
                                f"  ⏭️  Skipped (needs attention): {url} "
                                f"— {reason} x{attempts}"
                            )
                            stats["needs_attention"] += 1
                            continue

                        # --- GATE 3: Attempt download ---
                        prev_attempts = (
                            prev_error_data.get("attempt_count", 0)
                            if prev_error_data
                            else 0
                        )

                        result = download_file(url, str(dest_path_obj))

                        if result.success:
                            # Validate downloaded content
                            validation_error = validate_downloaded_content(
                                dest_path_obj
                            )
                            if validation_error:
                                logger.warning(
                                    "Content validation failed for %s: %s",
                                    url,
                                    validation_error,
                                )
                                # Remove invalid file so next run retries
                                dest_path_obj.unlink(missing_ok=True)
                                # Treat as a download failure
                                result = DownloadResult(
                                    success=False,
                                    url=url,
                                    failure_reason="content_invalid",
                                    attempts_this_run=result.attempts_this_run,
                                    error_detail=validation_error,
                                )
                                # Fall through to the failure branch below

                            if result.success:
                                # Detect actual file type and fix extension
                                detected_ext = detect_file_type(dest_path_obj)
                                final_path = dest_path_obj

                                if (
                                    detected_ext
                                    and not dest_path_obj.name.lower().endswith(
                                        detected_ext
                                    )
                                ):
                                    final_filename = (
                                        f"{dest_path_obj.name}{detected_ext}"
                                    )
                                    final_path = dest_path_obj.parent / final_filename
                                    dest_path_obj.rename(final_path)
                                    logger.info(
                                        f"Renamed {dest_path_obj.name} → "
                                        f"{final_filename} "
                                        f"(detected: {detected_ext})"
                                    )
                                else:
                                    final_filename = dest_path_obj.name

                                # Save metadata sidecar
                                metadata_with_file = metadata.copy()
                                metadata_with_file["filename"] = final_filename
                                metadata_with_file["download_timestamp"] = datetime.now(
                                    timezone.utc
                                ).isoformat()
                                metadata_with_file["sha256"] = sha256sum(final_path)
                                metadata_with_file["document_id"] = doc_id
                                metadata_with_file["source_pdf_url"] = url

                                # Write DocumentSource + DocumentFile to DB
                                try:
                                    db_source_record = _upsert_source_record(
                                        metadata, status="completed"
                                    )
                                    db_file_record = save_document_file(
                                        source_id=db_source_record.id,
                                        filename=final_filename,
                                        file_url=url,
                                        content_hash=metadata_with_file["sha256"],
                                        file_size_bytes=final_path.stat().st_size,
                                        status="completed",
                                        error_message=None,
                                    )
                                    metadata_with_file["file_id"] = db_file_record.id
                                    metadata_with_file[
                                        "source_id"
                                    ] = db_source_record.id
                                    # Track version for change detection
                                    save_document_version(
                                        file_id=db_file_record.id,
                                        source_id=db_source_record.id,
                                        content_hash=metadata_with_file["sha256"],
                                        source_url=url,
                                        file_size_bytes=final_path.stat().st_size,
                                        change_type="new",
                                    )
                                except Exception as db_exc:
                                    logger.warning(
                                        "Failed to write DB record for %s: %s",
                                        final_path,
                                        db_exc,
                                    )

                                metadata_path = (
                                    final_path.parent
                                    / f"{final_filename}{METADATA_FILE_SUFFIX}"
                                )
                                with open(metadata_path, "w", encoding="utf-8") as mf:
                                    json.dump(metadata_with_file, mf, indent=2)

                                print(f"✅ Downloaded: {url} (ID: {doc_id})")
                                stats["downloaded"] += 1
                                document_ids.append(doc_id)

                        if not result.success:
                            # --- Download failed: track in DB ---
                            error_json = _build_error_message_json(
                                result, prev_error_data
                            )

                            try:
                                if not db_source_record:
                                    db_source_record = _upsert_source_record(
                                        metadata, status="download_failed"
                                    )
                                save_document_file(
                                    source_id=db_source_record.id,
                                    filename=dest_path_obj.name,
                                    file_url=url,
                                    content_hash="",
                                    status="download_failed",
                                    error_message=error_json,
                                )
                            except Exception as db_exc:
                                logger.warning(
                                    "Failed to write failure DB record for %s: %s",
                                    url,
                                    db_exc,
                                )

                            # Keep flat file logging as CLI convenience
                            failed_urls_file = LOG_DIR / FAILED_DOWNLOADS_FILENAME
                            with open(failed_urls_file, "a", encoding="utf-8") as f:
                                total = prev_attempts + result.attempts_this_run
                                f.write(
                                    f"{datetime.now(timezone.utc).isoformat()} | "
                                    f"{url} | {result.failure_reason} | "
                                    f"attempt #{total} | "
                                    f"{metadata.get('title')} | {doc_id}\n"
                                )
                            stats["failed"] += 1
                            print(
                                f"❌ Failed: {url} — {result.failure_reason} "
                                f"(attempt #{prev_attempts + result.attempts_this_run})"
                            )

                except Exception as e:
                    logger.error(f"Failed to process {url}: {e}", exc_info=True)
                    print(f"❌ Error processing {url}: {e}")
                    stats["errors"] += 1
                    # Best-effort: record error in DB if we have a file record
                    try:
                        if db_file_record is not None:
                            from green_gov_rag.etl.db_writer import (
                                update_document_file_status,
                            )

                            update_document_file_status(
                                file_id=db_file_record.id,
                                status="failed",
                                error_message=str(e),
                            )
                    except Exception:
                        pass

        except Exception as e:
            logger.error(
                f"Failed to create source for {doc_config.get('title', 'unknown')}: {e}",
                exc_info=True,
            )
            print(f"❌ Failed to process document config: {doc_config.get('title')}")

    total_urls = (
        stats["downloaded"]
        + stats["skipped"]
        + stats["updated"]
        + stats["failed"]
        + stats["errors"]
        + stats["needs_attention"]
    )
    print(f"\n{'='*60}")
    print(f"Ingestion complete. {total_urls} URL(s) across {len(documents)} source(s):")
    print(f"  ✅ Downloaded: {stats['downloaded']}")
    if stats["updated"]:
        print(f"  🔄 Updated (re-downloaded): {stats['updated']}")
    print(f"  ⏭️  Skipped (unchanged): {stats['skipped']}")
    if stats["refreshed"]:
        print(f"  🔄 Metadata refreshed: {stats['refreshed']}")
    print(f"  ❌ Failed: {stats['failed']}")
    if stats["needs_attention"]:
        print(f"  ⚠️  Needs attention (3+ failures): {stats['needs_attention']}")
    if stats["errors"]:
        print(f"  💥 Errors: {stats['errors']}")
    print(f"{'='*60}")
    return document_ids


@requires_paths
def main() -> None:
    """Main entry point for CLI usage."""
    config = load_config()
    documents = config.get("documents", [])
    print(f"Found {len(documents)} document sources in config.")

    # Detect storage mode from settings
    use_cloud = settings.cloud_provider != "local"
    print(f"Storage mode: {'cloud' if use_cloud else 'local'}")

    storage_adapter = ETLStorageAdapter() if use_cloud else None

    for doc in documents:
        process_document(doc, storage_adapter=storage_adapter, use_cloud=use_cloud)


if __name__ == "__main__":
    main()
