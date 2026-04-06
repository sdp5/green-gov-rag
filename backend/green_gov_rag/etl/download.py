"""Pure download and validation utilities for ETL pipeline.

Stateless functions for HTTP downloads, content validation, file type
detection, and remote change detection. Used by ETLStorageAdapter and
the ingest orchestrator.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from green_gov_rag.types import (
    DEFAULT_DOWNLOAD_BACKOFF,
    DEFAULT_DOWNLOAD_RETRIES,
    DEFAULT_DOWNLOAD_TIMEOUT,
    DEFAULT_DOWNLOADED_FILENAME,
    DEFAULT_HASH_CHUNK_SIZE,
    DEFAULT_HTTP_HEADERS,
    NEEDS_ATTENTION_THRESHOLD,
    DownloadResult,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Content validation constants
# ---------------------------------------------------------------------------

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

# ---------------------------------------------------------------------------
# File hashing
# ---------------------------------------------------------------------------


def sha256sum(file_path: str | Path) -> str:
    """Compute SHA256 hash of a file."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(DEFAULT_HASH_CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Filename helpers
# ---------------------------------------------------------------------------


def safe_filename(url: str) -> str:
    """Generate a safe filename from a URL."""
    parsed = urlparse(url)
    filename = os.path.basename(parsed.path)
    return filename or DEFAULT_DOWNLOADED_FILENAME


# ---------------------------------------------------------------------------
# Download failure classification
# ---------------------------------------------------------------------------


def classify_failure(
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


# ---------------------------------------------------------------------------
# HTTP download with retries
# ---------------------------------------------------------------------------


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
                        "Cloudflare protection detected for %s. "
                        "Manual download required.",
                        url,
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
                    "Access denied (HTTP %s) for %s. "
                    "Likely bot protection. Skipping retries.",
                    last_status_code,
                    url,
                )
                break
            logger.error("HTTP error downloading %s: %s (attempt %s)", url, e, attempt)
            if attempt < retries:
                time.sleep(backoff**attempt)

        except Exception as e:
            attempt += 1
            last_exc = e
            logger.error("Error downloading %s: %s (attempt %s)", url, e, attempt)
            if attempt < retries:
                time.sleep(backoff**attempt)

    reason = classify_failure(last_exc, last_status_code, is_cloudflare)
    return DownloadResult(
        success=False,
        url=url,
        failure_reason=reason,
        status_code=last_status_code,
        attempts_this_run=attempt,
        error_detail=str(last_exc) if last_exc else "",
    )


# ---------------------------------------------------------------------------
# Content validation
# ---------------------------------------------------------------------------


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
        except Exception as e:
            return f"Cannot verify PDF integrity: {e}"

    return None


# ---------------------------------------------------------------------------
# File type detection
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Remote change detection
# ---------------------------------------------------------------------------


def check_remote_changed(
    url: str,
    local_hash: str,
    local_path: Path,
) -> tuple[bool, str | None, str | None]:
    """Check whether a remote file has changed vs. the local copy.

    Uses a lightweight HEAD request (ETag / Last-Modified / Content-Length).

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

        # If server provides no useful headers, assume unchanged
        if remote_size is None and remote_etag is None and remote_last_modified is None:
            return False, None, None

    except Exception as exc:
        logger.warning("HEAD request failed for %s: %s — assuming unchanged", url, exc)
        return False, None, None

    # Size matched (or was absent) — assume unchanged
    return False, remote_etag, remote_last_modified


# ---------------------------------------------------------------------------
# Failure gating
# ---------------------------------------------------------------------------


def check_needs_attention(prev_error_data: dict[str, Any] | None) -> bool:
    """Check if previous error data indicates needs_attention (3+ same reason)."""
    if not prev_error_data:
        return False
    history = prev_error_data.get("attempt_history", [])
    if len(history) < NEEDS_ATTENTION_THRESHOLD:
        return False
    recent = [h.get("reason") for h in history[-NEEDS_ATTENTION_THRESHOLD:]]
    return len(set(recent)) == 1
