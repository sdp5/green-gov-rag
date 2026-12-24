"""Document ingestion orchestrator for GreenGovRAG.

Single code path for all storage backends (local, AWS S3, Azure Blob).
Downloads documents, validates content, and tracks lifecycle in the database.
Actual download/validation logic lives in etl/download.py;
storage abstraction lives in etl/storage_adapter.py.
"""

from __future__ import annotations

import functools
import json
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import yaml

from green_gov_rag.config import settings
from green_gov_rag.etl.db_writer import (
    delete_document_file,
    get_existing_file_error_data,
    save_document_file,
    save_document_source,
    save_document_version,
)
from green_gov_rag.etl.legislation import (
    dropped_volume_candidates,
    resolve_download_url,
)
from green_gov_rag.etl.sources.base import DocumentSource as DocumentSourcePlugin
from green_gov_rag.etl.storage_adapter import ETLStorageAdapter
from green_gov_rag.models.document import DocumentSource
from green_gov_rag.types import (
    DOWNLOAD_ERRORS_LOG_FILENAME,
    FAILED_DOWNLOADS_FILENAME,
    DownloadResult,
    IngestResult,
)

# ---------------------------------------------------------------------------
# Lazy-initialized paths — no side effects at import time
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

_paths_initialized = False
BASE_DIR: Path
CONFIG_PATH: Path
LOG_DIR: Path


def _init_paths() -> None:
    """Initialize module paths and file-error logging (called once)."""
    global _paths_initialized, BASE_DIR, CONFIG_PATH, LOG_DIR
    if _paths_initialized:
        return
    BASE_DIR = Path(__file__).resolve().parent.parent.parent
    CONFIG_PATH = Path(settings.documents_config_path)
    LOG_DIR = BASE_DIR / "logs"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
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


# ---------------------------------------------------------------------------
# DB helpers (kept in orchestrator — not in the storage adapter)
# ---------------------------------------------------------------------------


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


def _file_metadata(result: IngestResult) -> dict[str, Any]:
    """Return what is true of this file only, not of its whole entry."""
    return {"topics": (result.metadata or {})["topics"]}


def _parse_http_date(value: str | None) -> datetime | None:
    """Parse a Last-Modified header to naive UTC, as the database stores it."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except ValueError:
        return None
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _build_error_message_json(
    result: DownloadResult | IngestResult,
    prev_error_data: dict[str, Any] | None,
) -> str:
    """Build structured JSON error_message, merging with previous attempt history."""
    prev_history = []
    if prev_error_data:
        prev_history = prev_error_data.get("attempt_history", [])

    now = datetime.now(timezone.utc).isoformat()
    status_code = getattr(result, "status_code", None)
    prev_history.append(
        {
            "at": now,
            "reason": result.failure_reason,
            "status_code": status_code,
        }
    )

    return json.dumps(
        {
            "failure_reason": result.failure_reason,
            "status_code": status_code,
            "error_detail": result.error_detail,
            "attempt_count": len(prev_history),
            "last_attempt_at": now,
            "attempt_history": prev_history,
        }
    )


def _remove_dropped_volumes(
    adapter: ETLStorageAdapter,
    source: DocumentSourcePlugin,
    configured_url: str,
    resolved: list[tuple[str, str]],
) -> None:
    """Remove volumes that the current compilation no longer has.

    Their text is no longer law, so it must also leave the vector index.
    """
    current = [stable_url for stable_url, _ in resolved]
    for link in dropped_volume_candidates(configured_url, current):
        doc_id = source.get_document_id(link)
        if adapter.is_stored(doc_id):
            # Listed first, so an interrupted removal still reaches the index
            adapter.write_changed_docs(adapter.read_changed_docs() | {doc_id})
            delete_document_file(doc_id)
            adapter.remove_document(doc_id)
            print(f"🗑️  Removed, no longer published: {link} (ID: {doc_id})")


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------


@requires_paths
def ingest_documents(
    config_path: str | Path | None = None,
    refresh_metadata: bool = False,
) -> dict[str, int]:
    """Ingest documents from config — unified path for all storage backends.

    Delegates download/validation/storage to ETLStorageAdapter.download_and_store().
    This orchestrator is responsible only for:
    - Loading config and creating source plugins
    - Feeding prev_error_data from the DB into the adapter
    - Writing DB records (DocumentSource, DocumentFile, DocumentVersion) based on results
    - Printing progress / stats

    Args:
        config_path: Path to config file. Defaults to CONFIG_PATH.
        refresh_metadata: If True, rewrite .metadata.json sidecars for existing
            files using current plugin metadata.

    Returns:
        Counts per outcome. "failed" and "errors" are problems from this run;
        "needs_attention" are known failures that are no longer retried.
    """
    from green_gov_rag.etl.sources.factory import DocumentSourceFactory

    # Load config
    if config_path is None:
        config_path = CONFIG_PATH

    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    documents = config.get("documents", [])
    adapter = ETLStorageAdapter()

    print(f"Found {len(documents)} document sources in config.")
    print(f"Storage: {adapter.provider} ({adapter.container})")

    factory = DocumentSourceFactory()
    seen_ids: set[str] = set()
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
            source = factory.create_source(doc_config)

            validation = source.validate()
            if not validation.is_valid:
                logger.error(
                    "Invalid config for %s: %s",
                    doc_config.get("title", "unknown"),
                    validation.errors,
                )
                print(f"❌ Validation failed: {doc_config.get('title')}")
                for error in validation.errors:
                    print(f"   - {error}")
                stats["errors"] += 1
                continue

            if validation.warnings:
                for warning in validation.warnings:
                    logger.warning("%s: %s", doc_config.get("title"), warning)

            urls = source.get_download_urls()
            metadata = source.get_metadata()

            downloads: list[tuple[str, str, list[str]]] = []
            for configured_url in urls:
                try:
                    resolved = resolve_download_url(configured_url)
                    topics = source.get_file_topics(configured_url)
                    downloads.extend((*links, topics) for links in resolved)
                    _remove_dropped_volumes(adapter, source, configured_url, resolved)
                except Exception as e:
                    logger.error("Failed to look up %s: %s", configured_url, e)
                    print(f"❌ Lookup failed, keeping any stored copy: {e}")
                    stats["errors"] += 1

            for stable_url, url, topics in downloads:
                try:
                    doc_id = source.get_document_id(stable_url)

                    if doc_id in seen_ids:
                        logger.warning(
                            "%s is listed more than once; ignoring it under %r",
                            url,
                            doc_config.get("title"),
                        )
                        print(
                            f"⚠️  Already listed by an earlier entry, ignored "
                            f"under '{doc_config.get('title')}': {url}"
                        )
                        continue
                    seen_ids.add(doc_id)

                    # Fetch previous error data from DB for failure gating
                    prev_error_data = None
                    try:
                        db_source_record = _upsert_source_record(
                            metadata, status="processing"
                        )
                        prev_error_data = get_existing_file_error_data(
                            db_source_record.id, url
                        )
                    except Exception as db_exc:
                        logger.error(
                            "DB unavailable for %s — failure gating disabled: %s",
                            url,
                            db_exc,
                        )
                        db_source_record = None

                    # --- Delegate to adapter (single unified path) ---
                    result = adapter.download_and_store(
                        url,
                        {**metadata, "topics": topics},
                        doc_id=doc_id,
                        prev_error_data=prev_error_data,
                        refresh_metadata=refresh_metadata,
                    )

                    # --- Write DB records based on result ---
                    if result.change_type == "unchanged":
                        _handle_unchanged(
                            result,
                            metadata,
                            url,
                            doc_id,
                            db_source_record,
                            refresh_metadata,
                            stats,
                        )

                    elif result.change_type == "skipped_failure":
                        count = (prev_error_data or {}).get("attempt_count", 0)
                        print(
                            f"  ⏭️  Skipped (needs attention): {url} "
                            f"— {result.failure_reason} x{count}"
                        )
                        stats["needs_attention"] += 1

                    elif result.success:
                        _handle_success(
                            result,
                            metadata,
                            url,
                            doc_id,
                            db_source_record,
                            stats,
                        )

                    else:
                        _handle_failure(
                            result,
                            metadata,
                            url,
                            doc_id,
                            db_source_record,
                            prev_error_data,
                            stats,
                        )

                except Exception as e:
                    logger.error("Failed to process %s: %s", url, e, exc_info=True)
                    print(f"❌ Error processing {url}: {e}")
                    stats["errors"] += 1

        except Exception as e:
            logger.error(
                "Failed to create source for %s: %s",
                doc_config.get("title", "unknown"),
                e,
                exc_info=True,
            )
            print(f"❌ Failed to process document config: {doc_config.get('title')}")
            stats["errors"] += 1

    _print_stats(stats, len(documents))
    return stats


# ---------------------------------------------------------------------------
# Result handlers (keep orchestrator loop readable)
# ---------------------------------------------------------------------------


def _handle_unchanged(
    result: IngestResult,
    metadata: dict[str, Any],
    url: str,
    doc_id: str,
    db_source_record: DocumentSource | None,
    refresh_metadata: bool,
    stats: dict[str, int],
) -> None:
    """Handle an unchanged file — upsert DB records, optionally refresh metadata."""
    try:
        if not db_source_record:
            db_source_record = _upsert_source_record(metadata, status="completed")
        else:
            _upsert_source_record(metadata, status="completed")

        db_file_record = save_document_file(
            source_id=db_source_record.id,
            id=doc_id,
            filename=result.filename,
            file_url=url,
            content_hash=result.content_hash,
            file_size_bytes=result.file_size_bytes,
            file_metadata=_file_metadata(result),
            status="completed",
        )
        save_document_version(
            file_id=db_file_record.id,
            source_id=db_source_record.id,
            content_hash=result.content_hash,
            source_url=url,
            file_size_bytes=result.file_size_bytes,
            change_type="unchanged",
            remote_etag=result.remote_etag,
            remote_last_modified=_parse_http_date(result.remote_last_modified),
        )
    except Exception as db_exc:
        logger.warning("Failed to upsert DB record for %s: %s", url, db_exc)
        print(f"  ⚠️  DB upsert failed for {doc_id}: {db_exc}")
        stats["errors"] += 1
        return

    if refresh_metadata:
        print(f"🔄 Refreshed metadata: {url} (ID: {doc_id})")
        stats["refreshed"] += 1
    else:
        print(f"⏭️  Skipped (unchanged): {url} (ID: {doc_id})")

    stats["skipped"] += 1


def _handle_success(
    result: IngestResult,
    metadata: dict[str, Any],
    url: str,
    doc_id: str,
    db_source_record: DocumentSource | None,
    stats: dict[str, int],
) -> None:
    """Handle a successful download — write DB records + version."""
    try:
        if not db_source_record:
            db_source_record = _upsert_source_record(metadata, status="completed")
        else:
            _upsert_source_record(metadata, status="completed")

        db_file_record = save_document_file(
            source_id=db_source_record.id,
            id=doc_id,
            filename=result.filename,
            file_url=url,
            content_hash=result.content_hash,
            file_size_bytes=result.file_size_bytes,
            file_metadata=_file_metadata(result),
            status="completed",
            error_message=None,
        )
        save_document_version(
            file_id=db_file_record.id,
            source_id=db_source_record.id,
            content_hash=result.content_hash,
            source_url=url,
            file_size_bytes=result.file_size_bytes,
            change_type=result.change_type,
            remote_etag=result.remote_etag,
            remote_last_modified=_parse_http_date(result.remote_last_modified),
        )
    except Exception as db_exc:
        logger.warning("Failed to write DB record for %s: %s", url, db_exc)
        print(f"  ⚠️  DB write failed for {doc_id}: {db_exc}")
        stats["errors"] += 1
        return

    label = "Updated" if result.change_type == "updated" else "Downloaded"
    print(f"✅ {label}: {url} (ID: {doc_id})")

    if result.change_type == "updated":
        stats["updated"] += 1
    else:
        stats["downloaded"] += 1


def _handle_failure(
    result: IngestResult,
    metadata: dict[str, Any],
    url: str,
    doc_id: str,
    db_source_record: DocumentSource | None,
    prev_error_data: dict[str, Any] | None,
    stats: dict[str, int],
) -> None:
    """Handle a download failure — write structured error to DB + log file."""
    error_json = _build_error_message_json(result, prev_error_data)

    try:
        if not db_source_record:
            db_source_record = _upsert_source_record(metadata, status="download_failed")
        save_document_file(
            source_id=db_source_record.id,
            id=doc_id,
            filename=result.filename,
            file_url=url,
            content_hash=result.content_hash,
            file_metadata=_file_metadata(result),
            status="download_failed",
            error_message=error_json,
        )
    except Exception as db_exc:
        logger.warning("Failed to write failure DB record for %s: %s", url, db_exc)

    # Append to flat-file log as CLI convenience
    try:
        failed_urls_file = LOG_DIR / FAILED_DOWNLOADS_FILENAME
        with open(failed_urls_file, "a", encoding="utf-8") as f:
            f.write(
                f"{datetime.now(timezone.utc).isoformat()} | "
                f"{url} | {result.failure_reason} | "
                f"attempt #{result.attempts_this_run} | "
                f"{metadata.get('title')} | {doc_id}\n"
            )
    except Exception as log_exc:
        logger.warning("Cannot write to failed downloads log: %s", log_exc)

    stats["failed"] += 1
    print(f"❌ Failed: {url} — {result.failure_reason}")


def _print_stats(stats: dict[str, int], num_sources: int) -> None:
    """Print ingestion summary."""
    total = (
        stats["downloaded"]
        + stats["skipped"]
        + stats["updated"]
        + stats["failed"]
        + stats["errors"]
        + stats["needs_attention"]
    )
    print(f"\n{'='*60}")
    print(f"Ingestion complete. {total} URL(s) across {num_sources} source(s):")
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
