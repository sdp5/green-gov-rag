"""CLI commands for GreenGovRAG.

A comprehensive command-line interface for managing ETL pipelines,
RAG operations, and metadata tagging for Australian ESG/NGER documents.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict
from pathlib import Path
from typing import Any, NamedTuple, Optional

import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from sqlmodel import Session, select

# Import all required modules at the top
from green_gov_rag.config import settings
from green_gov_rag.etl import ingest
from green_gov_rag.etl.checks import (
    CheckResult,
    Fact,
    check_document,
    load_facts,
    read_pages,
)
from green_gov_rag.etl.chunker import CHUNKER_VERSION, TextChunker
from green_gov_rag.etl.db_writer import (
    get_chunks_by_file,
    replace_chunks,
    save_document_file,
    save_document_source,
    save_document_version,
    update_document_file_status,
    update_document_source_status,
)
from green_gov_rag.etl.download import sha256sum
from green_gov_rag.etl.metadata_tagger import MetadataTagger
from green_gov_rag.etl.parsers import layout_parser, parse_file_structured
from green_gov_rag.etl.pipeline import EnhancedETLPipeline
from green_gov_rag.etl.sources.base import generate_document_id
from green_gov_rag.etl.storage_adapter import CHANGED_DOCS_KEY, ETLStorageAdapter
from green_gov_rag.models.base import engine
from green_gov_rag.models.chunk import Chunk
from green_gov_rag.rag.embeddings import ChunkEmbedder
from green_gov_rag.rag.hybrid_search import HybridGeospatialSearch, SpatialQuery
from green_gov_rag.rag.location_ner import LocationNER
from green_gov_rag.rag.vector_store import VectorStore
from green_gov_rag.rag.vector_store_factory import create_vector_store
from green_gov_rag.types import VectorStoreType, get_lga_mappings

app = typer.Typer(
    help="GreenGovRAG CLI: AI Assistant for Australian Environmental & Planning Regulations",
    no_args_is_help=True,
)

# Create sub-applications for better organization
etl_app = typer.Typer(
    help="ETL Pipeline: Document ingestion, parsing, and processing",
    no_args_is_help=True,
)
rag_app = typer.Typer(
    help="RAG Operations: Query, search, and retrieval",
    no_args_is_help=True,
)
db_app = typer.Typer(
    help="Database Operations: Load and manage documents and chunks",
    no_args_is_help=True,
)

app.add_typer(etl_app, name="etl")
app.add_typer(rag_app, name="rag")
app.add_typer(db_app, name="db")

console = Console()


def _exit_if_failed(failed: list[str]) -> None:
    """Exit with an error if any document failed, after processing the rest."""
    if failed:
        console.print(f"[red]✗ {len(failed)} failed: {', '.join(failed)}[/red]")
        raise typer.Exit(1)


PARSED_TYPES = [".pdf", ".html", ".htm"]

# Change with a download even if the document doesn't
DOWNLOAD_FIELDS = {"size_bytes", "etag", "last_modified", "download_timestamp"}

# Everything recorded about a document that can change its chunks: the hash of its
# file, its title, place and other metadata, and the parser and chunker used
Version = dict[str, Any]


def _version(adapter: ETLStorageAdapter, metadata_key: str) -> Version:
    """Return the version recorded in a metadata file, empty if there is none."""
    if not adapter.file_exists(metadata_key):
        return {}
    return _without_download_fields(adapter.read_json(metadata_key))


def _without_download_fields(metadata: dict[str, Any]) -> Version:
    return {k: v for k, v in metadata.items() if k not in DOWNLOAD_FIELDS}


def _is_up_to_date(
    adapter: ETLStorageAdapter,
    out_key: str,
    out_metadata_key: str,
    version: Version,
) -> bool:
    """Check that an output exists and came from the version given."""
    return (
        adapter.file_exists(out_key) and _version(adapter, out_metadata_key) == version
    )


def _chunks_fingerprint(chunks: list[tuple[str, dict]]) -> str:
    """Hash chunk text and metadata, to compare a chunk file with the database.

    Leaves out fields that change on a download without changing the content,
    and source_id, which is only added when chunks are saved.
    """
    ignored = {*DOWNLOAD_FIELDS, "sha256", "source_id"}
    content = [
        [text, {k: v for k, v in metadata.items() if k not in ignored}]
        for text, metadata in chunks
    ]
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


class ParseResult(NamedTuple):
    """What happened to one document."""

    elements: int | None = None  # None if already parsed, or failed
    error: str | None = None
    fell_back: bool = False  # read by the simpler PyMuPDF parser


def _parse_document(doc_key: str) -> ParseResult:
    """Parse one stored document, unless this version is already parsed.

    Runs in a worker process when there are several, so it creates its own
    storage client, and returns errors as text because not every exception
    can be sent between processes.
    """
    stem = Path(doc_key).stem
    out_key = f"processed/{stem}_parsed.json"
    processed_meta_key = f"processed/{stem}.metadata.json"
    meta_key = f"{doc_key}.metadata.json"

    try:
        with ETLStorageAdapter() as adapter:
            # Load base_metadata from ingestion sidecar
            base_metadata: dict = {}
            if adapter.file_exists(meta_key):
                base_metadata = adapter.read_json(meta_key)

            is_pdf = doc_key.lower().endswith(".pdf")
            parse_as = layout_parser.PDF_PARSER_VERSION if is_pdf else "html"
            version = {**_without_download_fields(base_metadata), "parsed_as": parse_as}
            if _is_up_to_date(adapter, out_key, processed_meta_key, version):
                return ParseResult()

            # Ensure file is local (no-op for local backend, download for cloud)
            local_path = adapter.ensure_local(doc_key)

            # Structured parse: PDF → layout-aware, HTML → text wrapper
            parser = layout_parser.HierarchicalPDFParser()
            structured_elements = parse_file_structured(
                str(local_path), base_metadata=base_metadata, pdf_parser=parser
            )
            adapter.write_json(out_key, structured_elements)

            # Written last: it marks the parsed output as complete. "pymupdf" never
            # matches the version above, so the next run tries the main parser again.
            parsed_as = "pymupdf" if parser.fell_back else parse_as
            adapter.write_json(
                processed_meta_key, {**base_metadata, "parsed_as": parsed_as}
            )
            return ParseResult(len(structured_elements), fell_back=parser.fell_back)
    except Exception as e:
        return ParseResult(error=str(e) or type(e).__name__)


def _start_worker(threads: int) -> None:
    """Prepare a worker process.

    Python workers normally survive Ctrl-C, and would work through the whole queue.
    Docling takes four threads, so several workers would compete for the processors.
    """
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.environ.setdefault("DOCLING_NUM_THREADS", str(threads))


def _parse_in_parallel(
    doc_keys: list[str], workers: int
) -> Iterator[tuple[str, ParseResult]]:
    """Parse documents in worker processes, yielding each as it finishes.

    A killed worker stops the whole pool, without saying which document it had.
    The unfinished ones are then parsed one at a time, each in a new process, so
    only the document that kills its worker fails.
    """
    unfinished = []
    threads = max(1, (os.cpu_count() or 1) // workers)
    start: dict[str, Any] = {"initializer": _start_worker, "initargs": (threads,)}
    with ProcessPoolExecutor(workers, **start) as pool:
        futures = {pool.submit(_parse_document, key): key for key in doc_keys}
        for future in as_completed(futures):
            try:
                yield futures[future], future.result()
            except BrokenProcessPool:
                unfinished.append(futures[future])

    if unfinished:
        console.print(
            f"[yellow]⚠ A worker was killed. Parsing the remaining "
            f"{len(unfinished)} document(s) one at a time.[/yellow]"
        )
    for doc_key in unfinished:
        with ProcessPoolExecutor(1, **start) as pool:
            try:
                yield doc_key, pool.submit(_parse_document, doc_key).result()
            except BrokenProcessPool:
                error = "worker killed, possibly out of memory"
                yield doc_key, ParseResult(error=error)


# ============================================================================
# ETL Commands
# ============================================================================


@etl_app.command("ingest")
def etl_ingest(
    config_path: str = typer.Option(
        "configs/documents_config.yml",
        "--config",
        "-c",
        help="Path to documents configuration YAML file",
    ),
    refresh_metadata: bool = typer.Option(
        False,
        "--refresh-metadata",
        help="Rewrite .metadata.json sidecars for existing files with full plugin "
        "metadata (backfills spatial_metadata, esg_metadata, region, etc.)",
    ),
) -> None:
    """Download documents listed in the configuration file.

    Fetches ESG/NGER documents from URLs specified in the config and saves
    them to a hierarchical directory structure organized by jurisdiction,
    category, and topic.

    Documents are stored via ETLStorageAdapter (local or cloud, based on
    CLOUD_PROVIDER setting).

    Example:
    -------
        greengovrag-cli etl ingest --config configs/my_docs.yml
        greengovrag-cli etl ingest --refresh-metadata

    """
    console.print(f"[bold blue]Loading config from {config_path}...[/bold blue]")
    if refresh_metadata:
        console.print(
            "[bold yellow]Refreshing metadata sidecars for existing files...[/bold yellow]"
        )

    stats = ingest.ingest_documents(
        config_path=config_path,
        refresh_metadata=refresh_metadata,
    )
    problems = stats["failed"] + stats["errors"]
    if problems:
        console.print(f"[red]✗ Ingestion finished with {problems} problem(s)[/red]")
        raise typer.Exit(1)

    console.print(
        "[bold green]✓ Ingestion complete. Documents saved to configured storage.[/bold green]",
    )


@etl_app.command("parse")
def etl_parse(
    workers: int = typer.Option(
        1,
        "--workers",
        "-w",
        min=1,
        help="Documents to parse at once. Allow 3 GB of memory for each",
    ),
) -> None:
    """Parse documents into structured JSON with layout metadata.

    Reads raw PDFs/HTML from ``inbound/`` in configured storage and writes
    ``*_parsed.json`` files to ``processed/``.  Works identically for local
    filesystem and cloud (S3, Azure Blob) backends.

    Example:
    -------
        greengovrag-cli etl parse
        greengovrag-cli etl parse --workers 4

    """
    adapter = ETLStorageAdapter()
    console.print(
        f"[bold blue]Parsing documents from storage "
        f"({adapter.provider})...[/bold blue]"
    )

    doc_keys = adapter.list_inbound_files(extensions=PARSED_TYPES)
    console.print(f"Found {len(doc_keys)} document(s) in inbound/")

    results: Iterator[tuple[str, ParseResult]]
    if workers == 1:
        results = ((key, _parse_document(key)) for key in doc_keys)
    else:
        console.print(f"Workers: {workers}")
        results = _parse_in_parallel(doc_keys, workers)

    parsed_count = 0
    failed: list[str] = []
    fell_back: list[str] = []
    skipped_count = 0

    for doc_key, (element_count, error, used_fallback) in results:
        name = Path(doc_key).name
        if used_fallback:
            fell_back.append(name)
        if error is not None:
            console.print(f"  ✗ Failed to parse {name}: {escape(error)}", style="red")
            failed.append(name)
        elif element_count is None:
            skipped_count += 1
            console.print(f"  ⊘ Skipped: {name} (already parsed)")
        else:
            parsed_count += 1
            console.print(f"  ✓ Parsed: {name} ({element_count} elements)")

    console.print(
        f"[bold green]✓ Parsed {parsed_count} documents to processed/[/bold green]",
    )
    if skipped_count > 0:
        console.print(
            f"[dim]Checkpoint: Skipped {skipped_count} already-parsed files[/dim]"
        )
    if fell_back:
        console.print(
            f"[yellow]⚠ {len(fell_back)} document(s) read by the simpler parser, to be "
            f"tried again next time: {', '.join(fell_back)}[/yellow]"
        )
    _exit_if_failed(failed)


@etl_app.command("chunk")
def etl_chunk(
    chunk_size: int = typer.Option(
        1000,
        "--chunk-size",
        "-s",
        help="Characters in a chunk. Headings, and the line before a table, can add to it",
    ),
    chunk_overlap: int = typer.Option(
        100,
        "--chunk-overlap",
        help="Characters repeated when a single long paragraph, item or row is split",
    ),
    mode: str = typer.Option(
        "auto",
        "--mode",
        "-m",
        help="Chunking mode: 'full' (process all), 'delta' (skip unchanged), 'auto' (use delta if output exists)",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Force re-chunking even if output exists (overrides delta mode)",
    ),
) -> None:
    """Split parsed documents into smaller text chunks.

    Reads ``*_parsed.json`` files from ``processed/`` in configured storage
    and writes ``*_chunks.json`` files to ``chunks/``.  Works identically
    for local filesystem and cloud (S3, Azure Blob) backends.

    Modes:
    - full: Process all files (ignores existing chunks)
    - delta: Skip files already chunked from the current source file
    - auto: Use delta mode by default (recommended)

    Example:
    -------
        greengovrag-cli etl chunk
        greengovrag-cli etl chunk --mode full --chunk-size 500

    """
    # Validate mode
    if mode not in ["full", "delta", "auto"]:
        console.print(f"[red]Error: Invalid mode '{mode}'[/red]")
        console.print("Valid modes: full, delta, auto")
        raise typer.Exit(1)

    effective_mode = mode
    if mode == "auto":
        effective_mode = "delta"
    if force:
        effective_mode = "full"

    adapter = ETLStorageAdapter()
    console.print(
        f"[bold blue]Chunking documents from storage "
        f"({adapter.provider})...[/bold blue]"
    )
    console.print(
        f"Chunk size: {chunk_size}, Overlap: {chunk_overlap}, Mode: {effective_mode}"
    )

    chunker = TextChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap)

    parsed_keys = adapter.list_files_by_prefix("processed/", suffix="_parsed.json")
    console.print(f"Found {len(parsed_keys)} parsed file(s) in processed/")

    chunked_count = 0
    failed: list[str] = []
    skipped_count = 0

    for parsed_key in parsed_keys:
        base_stem = Path(parsed_key).name.removesuffix("_parsed.json")
        out_key = f"chunks/{base_stem}_chunks.json"
        meta_key = f"processed/{base_stem}.metadata.json"
        out_meta_key = f"chunks/{base_stem}.metadata.json"

        try:
            chunked_as = f"{CHUNKER_VERSION}, {chunk_size}, {chunk_overlap}"
            version = {**_version(adapter, meta_key), "chunked_as": chunked_as}
            if effective_mode == "delta" and _is_up_to_date(
                adapter, out_key, out_meta_key, version
            ):
                skipped_count += 1
                console.print(f"  ⊘ Skipped: {Path(parsed_key).name} (already chunked)")
                continue

            structured_elements = adapter.read_json(parsed_key)

            if not structured_elements:
                console.print(f"  [yellow]⚠ Empty: {Path(parsed_key).name}[/yellow]")
                continue

            # Join short elements of a section, and split long ones
            chunks = chunker.chunk_with_hierarchy(structured_elements)

            adapter.write_json(out_key, chunks)
            # Written last: it marks the chunk file as complete
            metadata = (
                adapter.read_json(meta_key) if adapter.file_exists(meta_key) else {}
            )
            adapter.write_json(out_meta_key, {**metadata, "chunked_as": chunked_as})

            chunked_count += 1
            console.print(f"  ✓ Chunked: {base_stem} ({len(chunks)} chunks)")
        except Exception as e:
            console.print(
                f"  ✗ Failed to chunk {Path(parsed_key).name}: {e}", style="red"
            )
            failed.append(Path(parsed_key).name)

    console.print(
        f"[bold green]✓ Chunked {chunked_count} documents to chunks/[/bold green]",
    )
    if skipped_count > 0:
        console.print(
            f"[dim]Delta mode: Skipped {skipped_count} already-chunked files[/dim]"
        )
    _exit_if_failed(failed)


@etl_app.command("check")
def etl_check(
    facts_path: Path = typer.Option(
        Path("configs/document_facts.yml"),
        "--facts",
        exists=True,
        dir_okay=False,
        help="Facts read by eye from the official documents",
    ),
) -> None:
    """Check that every downloaded document was read and chunked properly.

    Compares ``chunks/`` with the files in ``inbound/`` and writes the numbers for
    each document to ``checks/``. Exits with an error if any document fails, but
    doesn't stop later commands from loading it.

    Example:
    -------
        greengovrag-cli etl check

    """
    try:
        facts = {
            generate_document_id(url): (url, facts)
            for url, facts in load_facts(facts_path).items()
        }
    except (ValueError, yaml.YAMLError) as e:
        raise typer.BadParameter(str(e), param_hint="--facts") from e
    adapter = ETLStorageAdapter()
    doc_keys = [k for k in adapter.list_inbound_files() if not _is_metadata(k)]
    if not doc_keys:
        console.print("[red]✗ No documents found in inbound/[/red]")
        raise typer.Exit(1)
    failed: list[str] = []

    for doc_key in doc_keys:
        name, stem = Path(doc_key).name, Path(doc_key).stem
        _, document_facts = facts.pop(stem, ("", []))
        source_hash = None
        try:
            source_hash, result = _check_stored_document(
                adapter, doc_key, document_facts
            )
        except Exception as e:
            reason = str(e) or type(e).__name__
            result = CheckResult({}, [f"could not be checked: {reason}"])
        finally:
            adapter.cleanup()  # a copy downloaded from cloud storage
        # Saved after an error too, or an old report would still vouch for the document
        adapter.write_json(
            f"checks/{stem}.json", {"sha256": source_hash, **asdict(result)}
        )

        if result.problems:
            failed.append(name)
        console.print(f"  {'✗' if result.problems else '✓'} {name}")
        for problem in result.problems:
            console.print(f"      {escape(problem)}", style="red")
        for warning in result.warnings:
            console.print(f"      {escape(warning)}", style="yellow")

    console.print(f"Checked {len(doc_keys)} document(s)")
    if facts:
        console.print(
            f"[yellow]⚠ Facts not checked, as their documents aren't stored: "
            f"{escape(', '.join(url for url, _ in facts.values()))}[/yellow]"
        )
    _exit_if_failed(failed)


def _is_metadata(key: str) -> bool:
    return key.endswith(".metadata.json")


def _check_stored_document(
    adapter: ETLStorageAdapter, doc_key: str, facts: list[Fact]
) -> tuple[str, CheckResult]:
    """Check one stored document, and return its file's hash with the result."""
    path = adapter.ensure_local(doc_key)
    source_hash = sha256sum(path)
    if path.suffix.lower() not in PARSED_TYPES:
        problem = "not a PDF or web page, so it can't be searched"
        return source_hash, CheckResult({}, [problem])

    # Chunks of an older version count as none. The file's own hash is compared too,
    # because an interrupted ingest leaves a new file beside its old metadata.
    chunks_key = f"chunks/{Path(doc_key).stem}_chunks.json"
    stored = _version(adapter, f"{doc_key}.metadata.json")
    chunked = _version(adapter, f"chunks/{Path(doc_key).stem}.metadata.json")
    parsed_as = chunked.pop("parsed_as", None)
    chunked.pop("chunked_as", None)
    current = stored == chunked and stored.get("sha256") == source_hash
    current = current and adapter.file_exists(chunks_key)
    chunks = adapter.read_json(chunks_key) if current else []
    result = check_document(chunks, read_pages(path), facts)
    if chunks and path.suffix.lower() == ".pdf":
        if parsed_as == "pymupdf":
            result.warnings.append("read by the simpler parser, which has no tables")
        elif parsed_as != layout_parser.PDF_PARSER_VERSION:
            result.warnings.append("read by an older parser: run etl parse again")
    return source_hash, result


@etl_app.command("embed")
def etl_embed(
    embedding_model: str = typer.Option(
        settings.embedding_model,
        "--model",
        "-m",
        help="Embedding model to use",
    ),
    batch_size: int = typer.Option(
        100,
        "--batch-size",
        "-b",
        help="Chunks per embedding batch",
    ),
) -> None:
    """Generate and cache embeddings for all chunk files.

    Reads ``*_chunks.json`` files from ``chunks/`` in configured storage,
    runs the embedding model, and writes vectors back in-place.  Works
    identically for local filesystem and cloud backends.

    Example:
    -------
        greengovrag-cli etl embed

    """
    adapter = ETLStorageAdapter()
    console.print(
        f"[bold blue]Embedding chunks from storage "
        f"({adapter.provider})...[/bold blue]"
    )

    embedder = ChunkEmbedder(model_name=embedding_model)
    chunk_keys = adapter.list_files_by_prefix("chunks/", suffix="_chunks.json")
    console.print(f"Found {len(chunk_keys)} chunk file(s) in chunks/")

    embedded_files = 0
    failed: list[str] = []

    for chunk_key in chunk_keys:
        try:
            chunks = adapter.read_json(chunk_key)

            if not chunks:
                continue

            embedded = embedder.embed_chunks(chunks, batch_size=batch_size)

            # Write back in-place with embedding vectors
            adapter.write_json(chunk_key, embedded)

            embedded_files += 1
            console.print(
                f"  ✓ Embedded: {Path(chunk_key).name} ({len(embedded)} chunks)"
            )
        except Exception as e:
            console.print(
                f"  ✗ Failed to embed {Path(chunk_key).name}: {e}", style="red"
            )
            failed.append(Path(chunk_key).name)

    console.print(
        f"[bold green]✓ Embedding complete — {embedded_files} files processed[/bold green]"
    )
    _exit_if_failed(failed)


@etl_app.command("tag-metadata")
def etl_tag_metadata(
    model: str = typer.Option(
        "gpt-5-mini",
        "--model",
        "-m",
        help="LLM model for metadata extraction",
    ),
) -> None:
    """Auto-tag documents with ESG/NGER metadata using LLM.

    Reads ``.txt`` files from ``processed/`` in configured storage and
    writes ``*_metadata.json`` files to ``tagged/``.  Works identically
    for local filesystem and cloud (S3, Azure Blob) backends.

    Example:
    -------
        greengovrag-cli etl tag-metadata --model gpt-5-mini

    """
    adapter = ETLStorageAdapter()
    console.print(
        f"[bold blue]Auto-tagging documents from storage "
        f"({adapter.provider})...[/bold blue]"
    )
    console.print(f"Using model: {model}")

    tagger = MetadataTagger(model_name=model)
    tagged_count = 0
    failed: list[str] = []

    txt_keys = adapter.list_files_by_prefix("processed/", suffix=".txt")
    console.print(f"Found {len(txt_keys)} text file(s) in processed/")

    for txt_key in txt_keys:
        try:
            text = adapter.read_text(txt_key)

            # Extract metadata
            esg_metadata = tagger.tag_esg_metadata(text[:2000])  # First 2k chars
            doc_metadata = tagger.tag_document_metadata(text[:2000])

            # Combine metadata
            combined_metadata = {
                "file": Path(txt_key).name,
                "esg": esg_metadata,
                "document": doc_metadata,
            }

            out_key = f"tagged/{Path(txt_key).stem}_metadata.json"
            adapter.write_json(out_key, combined_metadata)

            tagged_count += 1
            console.print(f"  ✓ Tagged: {Path(txt_key).name}")
        except Exception as e:
            console.print(f"  ✗ Failed to tag {Path(txt_key).name}: {e}", style="red")
            failed.append(Path(txt_key).name)

    console.print(
        f"[bold green]✓ Tagged {tagged_count} documents to tagged/[/bold green]",
    )
    _exit_if_failed(failed)


@etl_app.command("pipeline")
def etl_pipeline(
    config_path: str = typer.Option(
        "configs/etl_config.yml",
        "--config",
        "-c",
        help="Path to ETL pipeline configuration",
    ),
    enable_tagging: bool = typer.Option(
        False,
        "--tag/--no-tag",
        help="Enable automated metadata tagging",
    ),
) -> None:
    """Run the complete ETL pipeline end-to-end.

    Executes all ETL stages: document loading, parsing, metadata tagging,
    chunking, and embedding generation.

    Example:
    -------
        greengovrag-cli etl pipeline --config configs/etl_config.yml

    """
    console.print("[bold blue]Starting ETL pipeline...[/bold blue]")

    pipeline = EnhancedETLPipeline(enable_auto_tagging=enable_tagging)

    console.print("Step 1: Loading and parsing documents...")
    documents = pipeline.load_and_parse_documents(config_path)
    console.print(f"  ✓ Loaded {len(documents)} documents")

    if enable_tagging:
        console.print("Step 2: Auto-tagging with ESG metadata...")
        documents = pipeline.auto_tag_documents(documents)
        console.print(f"  ✓ Tagged {len(documents)} documents")

    console.print("Step 3: Chunking documents...")
    chunks = pipeline.chunk_documents(documents)
    console.print(f"  ✓ Created {len(chunks)} chunks")

    console.print("[bold green]✓ ETL Pipeline completed successfully![/bold green]")


# ============================================================================
# RAG Commands
# ============================================================================


@rag_app.command("index")
def rag_index(
    vector_store: str = typer.Option(
        "faiss",
        "--vector-store",
        "-v",
        help="Vector store type: faiss, qdrant or pgvector (chromadb coming soon)",
    ),
    collection: str = typer.Option(
        settings.collection_name,
        "--collection",
        help="Collection/index name (for qdrant/chromadb)",
    ),
    output_path: Optional[str] = typer.Option(
        None,
        "--output",
        "-o",
        help="Output path for index (FAISS only, default: data/vector_store/<store_type>)",
    ),
    embedding_model: str = typer.Option(
        settings.embedding_model,
        "--model",
        "-m",
        help="Embedding model to use",
    ),
    changed_files: Optional[str] = typer.Option(
        None,
        "--changed-files",
        help="JSON file with list of changed document IDs (for delta/incremental indexing)",
    ),
    mode: str = typer.Option(
        "auto",
        "--mode",
        help="Indexing mode: 'full' (rebuild entire index), 'delta' (update only changed), 'auto' (default, use delta if changed_files provided)",
    ),
    batch_size: int = typer.Option(
        100,
        "--batch-size",
        "-b",
        help="Number of chunks to process per batch (default: 100, recommended: 50-200)",
    ),
) -> None:
    """Build vector search index from document chunks.

    Reads ``*_chunks.json`` from ``chunks/`` in configured storage.
    Supports FAISS (local), Qdrant (server-based) and pgvector (the
    application's PostgreSQL database, after `db load-chunks`).

    Indexing modes:
    - Full: Rebuild entire index from all chunks (default when no --changed-files)
    - Delta: Update only changed documents (use with --changed-files)
    - Auto: Automatically use delta if --changed-files provided, otherwise full

    Examples:
    --------
        greengovrag-cli rag index --vector-store faiss
        greengovrag-cli rag index --vector-store qdrant --collection greengovrag
        greengovrag-cli rag index --vector-store pgvector
        greengovrag-cli rag index --mode delta --changed-files chunks/changed_docs.json

    """
    adapter = ETLStorageAdapter()

    # Validate vector store type
    valid_stores = ["faiss", "qdrant", "pgvector"]
    available_stores = ["faiss", "qdrant", "pgvector", "chromadb (coming soon)"]
    if vector_store.lower() not in valid_stores:
        console.print(
            f"[red]✗ Invalid vector store: {vector_store}[/red]",
            style="bold",
        )
        console.print(f"Available options: {', '.join(available_stores)}")
        raise typer.Exit(1)

    # Auto-detect changed files for smart indexing
    if mode == "auto" and not changed_files:
        # Try to find changed_docs.json generated by db load-chunks
        if adapter.file_exists(CHANGED_DOCS_KEY):
            changed_files = CHANGED_DOCS_KEY
            console.print(
                f"[dim]Auto-detected changed documents: {CHANGED_DOCS_KEY}[/dim]"
            )
        else:
            # No changed_docs.json found - check if this is first run or no changes
            # For Qdrant, check if collection exists
            # For FAISS, check if index file exists
            index_exists = False

            if vector_store in ("qdrant", "pgvector"):
                # Check if the index exists (will check later)
                index_exists = True  # Assume exists, will verify during indexing
            elif vector_store == "faiss":
                # Check if FAISS index file exists
                index_path = (
                    output_path
                    if output_path
                    else f"{settings.vector_store_path}/{vector_store}.index"
                )
                index_exists = Path(index_path).exists()

            if index_exists:
                console.print(
                    "[yellow]⚠ No document changes detected. Skipping indexing.[/yellow]"
                )
                console.print(
                    "[dim]Tip: If you want to force re-indexing, use --mode full[/dim]"
                )
                return  # Exit early, no indexing needed

    # Determine indexing mode
    if mode == "auto":
        indexing_mode = "delta" if changed_files else "full"
    else:
        indexing_mode = mode

    # Validate mode
    if indexing_mode not in ["full", "delta"]:
        console.print(
            f"[red]✗ Invalid mode: {indexing_mode}[/red]",
            style="bold",
        )
        console.print("Valid modes: full, delta, auto")
        raise typer.Exit(1)

    # Validate delta mode requires changed_files
    if indexing_mode == "delta" and not changed_files:
        console.print(
            "[red]✗ Delta mode requires --changed-files parameter[/red]",
            style="bold",
        )
        console.print(
            "Tip: Use --mode auto (or omit --mode) to automatically detect delta vs full indexing"
        )
        raise typer.Exit(1)

    # Load changed document IDs if provided
    changed_doc_ids: set[str] = set()
    if changed_files:
        if not adapter.file_exists(changed_files):
            console.print(
                f"[red]✗ Changed files JSON not found: {changed_files}[/red]",
                style="bold",
            )
            raise typer.Exit(1)

        changed_data = adapter.read_json(changed_files)
        changed_doc_ids = set(changed_data.get("changed_document_ids", []))

        console.print(
            f"[dim]Loaded {len(changed_doc_ids)} changed document IDs from {changed_files}[/dim]"
        )

        if indexing_mode == "delta" and not changed_doc_ids:
            console.print("[yellow]No changed documents. Skipping indexing.[/yellow]")
            return

    console.print("[bold blue]Building vector search index...[/bold blue]")
    console.print(f"Vector store: {vector_store}")
    console.print(f"Embedding model: {embedding_model}")
    console.print(f"Indexing mode: {indexing_mode}")
    console.print(f"Batch size: {batch_size}")

    # Determine output path
    if output_path is None:
        output_path = f"{settings.vector_store_path}/{vector_store}"
        if vector_store == "faiss":
            output_path += ".index"

    store_kwargs = {}
    if vector_store == "qdrant":
        store_kwargs["collection_name"] = collection
    elif vector_store == "chromadb":
        store_kwargs["collection_name"] = collection
        store_kwargs["persist_directory"] = output_path
    elif vector_store == "faiss":
        store_kwargs["index_path"] = output_path

    try:
        embedder = ChunkEmbedder(model_name=embedding_model)
        vs = create_vector_store(
            embeddings=embedder.embedder,
            store_type=vector_store,
            **store_kwargs,
        )
        if vector_store == "qdrant":
            vs.load(collection)  # opens the collection if there is one
    except Exception as e:
        console.print(f"[red]✗ Failed to open vector store: {e}[/red]")
        raise typer.Exit(1)

    # A delta needs an existing index, and one that can delete old chunks
    if vector_store == "pgvector":
        can_update = vs.get_store_info()["document_count"] > 0
    else:
        can_update = vector_store == "qdrant" and getattr(vs, "store", None) is not None
    if indexing_mode == "delta" and not can_update:
        console.print(
            "[yellow]Delta update isn't possible here; building the full index.[/yellow]"
        )
        indexing_mode = "full"

    # Load chunks from storage
    all_chunks: list[dict] = []
    skipped_files = 0
    processed_files = 0

    chunk_keys = adapter.list_files_by_prefix("chunks/", suffix="_chunks.json")
    console.print(f"Found {len(chunk_keys)} chunk file(s) in chunks/")

    for chunk_key in chunk_keys:
        # Chunk files are named after the document ID
        if indexing_mode == "delta":
            doc_id = Path(chunk_key).name.removesuffix("_chunks.json")
            if doc_id not in changed_doc_ids:
                skipped_files += 1
                continue

        chunks = adapter.read_json(chunk_key)
        chunk_stem = Path(chunk_key).stem

        # Normalize chunks to dict format
        normalized_chunks = []
        for i, chunk in enumerate(chunks):
            if isinstance(chunk, str):
                # Legacy format - convert string chunks to dict format
                chunk_metadata = {
                    "source": chunk_stem,
                    "chunk_index": i,
                }
                normalized_chunks.append(
                    {
                        "content": chunk,
                        "metadata": chunk_metadata,
                    }
                )
            elif isinstance(chunk, dict):
                normalized_chunks.append(chunk)
            else:
                console.print(
                    f"[yellow]⚠ Skipping invalid chunk type: {type(chunk)}[/yellow]"
                )

        all_chunks.extend(normalized_chunks)
        processed_files += 1

    if indexing_mode == "delta":
        console.print(
            f"[dim]Delta mode: Processed {processed_files} changed files, skipped {skipped_files} unchanged files[/dim]"
        )

    # A delta may only have to delete documents that were removed
    if not all_chunks and indexing_mode == "full":
        console.print("[red]✗ No chunks found in chunks/[/red]")
        raise typer.Exit(1)

    console.print(f"Loaded {len(all_chunks)} chunks")

    # Create embeddings
    console.print("Generating embeddings...")
    console.print(
        f"[dim]Note: This may take 20-60 minutes for {len(all_chunks)} chunks on CPU[/dim]"
    )

    # Configure logging to show progress from vector stores
    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        force=True,
    )

    # Build vector store
    console.print(f"Building {vector_store} vector store...")
    console.print(
        f"[dim]Processing {len(all_chunks)} chunks in batches of {batch_size}...[/dim]"
    )

    try:
        # Handle delta vs full indexing
        if indexing_mode == "delta":
            # Delta mode: Delete old versions of changed docs, then add new versions
            console.print(
                "[dim]Delta mode: Deleting old versions of changed documents...[/dim]"
            )

            total_deleted = 0
            for doc_id in changed_doc_ids:
                # A failure here must stop the run: adding would duplicate chunks
                total_deleted += vs.delete_by_metadata({"file_id": doc_id})

            console.print(f"[dim]Deleted {total_deleted} old chunks[/dim]")

            # Add new chunks (only for changed documents)
            console.print("[dim]Adding updated chunks...[/dim]")
            if all_chunks:
                vs.add_chunks(all_chunks)

        else:
            # Full mode: Rebuild entire index
            vs.build_store(all_chunks, recreate=True)

        # Write embedding metadata back to DB.
        # For FAISS: write positional embedding_index (insertion order == all_chunks order).
        # For Qdrant/other: only write embedding_model (no meaningful positional index).
        is_positional_store = vector_store == VectorStoreType.FAISS
        console.print("[dim]Writing embedding metadata to database...[/dim]")
        try:
            with Session(engine) as session:
                updated_count = 0
                for idx, chunk in enumerate(all_chunks):
                    meta = chunk.get("metadata", {})
                    file_id = meta.get("file_id")
                    chunk_idx = meta.get("chunk_id", meta.get("chunk_index"))
                    if file_id and chunk_idx is not None:
                        db_chunk = session.exec(
                            select(Chunk)
                            .where(Chunk.file_id == file_id)
                            .where(Chunk.chunk_index == int(chunk_idx))
                        ).first()
                        if db_chunk:
                            if is_positional_store:
                                db_chunk.embedding_index = idx
                            db_chunk.embedding_model = embedding_model
                            session.add(db_chunk)
                            updated_count += 1
                session.commit()
            console.print(
                f"[dim]✓ Updated embedding metadata for {updated_count} chunks[/dim]"
            )
        except Exception as e:
            console.print(
                f"[yellow]⚠ Could not write embedding metadata to DB: {e}[/yellow]"
            )

        # Persist for file-based stores
        if vector_store in ["faiss", "chromadb"]:
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            vs.persist(output_path)
            console.print(
                f"[bold green]✓ Vector index built and saved to {output_path}[/bold green]",
            )
        elif vector_store == "pgvector":
            console.print("[bold green]✓ Vector index built in PostgreSQL[/bold green]")
        else:
            mode_str = f" ({indexing_mode} mode)" if indexing_mode == "delta" else ""
            console.print(
                f"[bold green]✓ Vector index built in {vector_store} collection: {collection}{mode_str}[/bold green]",
            )

        # Everything pending is now indexed
        if indexing_mode == "full" or changed_files == CHANGED_DOCS_KEY:
            adapter.write_changed_docs(set())

    except Exception as e:
        console.print(f"[red]✗ Failed to build vector store: {e}[/red]")
        raise typer.Exit(1)


@rag_app.command("query")
def rag_query(
    query: str = typer.Argument(..., help="Query string to search for"),
    index_path: str = typer.Option(
        settings.vector_store_path,
        "--index",
        "-i",
        help="Path to vector store index",
    ),
    top_k: int = typer.Option(5, "--top-k", "-k", help="Number of results to return"),
    jurisdiction: Optional[str] = typer.Option(
        None,
        "--jurisdiction",
        "-j",
        help="Filter by jurisdiction (federal/state/local)",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="Filter by region/state (e.g., SA, NSW)",
    ),
    topic: Optional[str] = typer.Option(
        None,
        "--topic",
        "-t",
        help="Filter by topic (e.g., emissions_reporting)",
    ),
) -> None:
    """Query the RAG system with semantic search.

    Performs hybrid search combining vector similarity with metadata filtering
    for precise, context-aware document retrieval.

    Example:
    -------
        greengovrag-cli rag query "What are NGER reporting requirements?" --region SA

    """
    console.print(f"[bold blue]Searching for:[/bold blue] {query}")

    embedder = ChunkEmbedder()
    vector_store = VectorStore(embeddings=embedder.embedder, index_path=index_path)

    # Build metadata filters
    metadata_filters = {}
    if jurisdiction:
        metadata_filters["jurisdiction"] = jurisdiction
    if region:
        metadata_filters["region"] = region
    if topic:
        metadata_filters["topic"] = topic

    # Perform search
    search_engine = HybridGeospatialSearch(vector_store)
    results = search_engine.search(
        query=query,
        metadata_filters=metadata_filters or None,
        k=top_k,
    )

    # Display results
    console.print(f"\n[bold green]Found {len(results)} results:[/bold green]\n")

    for i, doc in enumerate(results, 1):
        console.print(f"[bold cyan]Result {i}:[/bold cyan]")
        console.print(f"  Content: {doc.page_content[:200]}...")
        console.print(f"  Metadata: {doc.metadata}")
        console.print()


@rag_app.command("geospatial-search")
def rag_geospatial_search(
    query: str = typer.Argument(..., help="Query string to search for"),
    location: str = typer.Option(
        ...,
        "--location",
        "-l",
        help="Location name (e.g., 'Adelaide', 'Port Adelaide')",
    ),
    index_path: str = typer.Option(
        settings.vector_store_path,
        "--index",
        "-i",
        help="Path to vector store index",
    ),
    top_k: int = typer.Option(5, "--top-k", "-k", help="Number of results to return"),
) -> None:
    """Perform geospatial search with location-based filtering.

    Combines semantic search with automatic location extraction and
    hierarchical spatial filtering (federal → state → local).

    Example:
    -------
        greengovrag-cli rag geospatial-search "tree preservation rules" --location Adelaide

    """
    console.print(f"[bold blue]Geospatial search:[/bold blue] {query}")
    console.print(f"[bold blue]Location:[/bold blue] {location}")

    # Extract location information
    ner = LocationNER(use_llm=False)
    locations = ner.extract_locations(location)

    console.print(f"Detected LGAs: {[lga['name'] for lga in locations['lgas']]}")
    console.print(f"Detected States: {locations['states']}")

    # Create spatial query
    if locations["lgas"]:
        lga_codes = [lga["code"] for lga in locations["lgas"]]
        state = locations["lgas"][0]["state"] if locations["lgas"] else None
        spatial_query = SpatialQuery(
            location_name=location,
            lga_codes=lga_codes,
            state=state,
        )
    else:
        console.print("[yellow]⚠ No LGA codes found for location[/yellow]")
        spatial_query = None

    # Load vector store and search
    embedder = ChunkEmbedder()
    vector_store = VectorStore(embeddings=embedder.embedder, index_path=index_path)

    search_engine = HybridGeospatialSearch(vector_store)
    results = search_engine.search(
        query=query,
        spatial_query=spatial_query,
        k=top_k,
    )

    # Display results
    console.print(f"\n[bold green]Found {len(results)} results:[/bold green]\n")

    for i, doc in enumerate(results, 1):
        console.print(f"[bold cyan]Result {i}:[/bold cyan]")
        console.print(f"  Content: {doc.page_content[:200]}...")
        console.print(f"  Region: {doc.metadata.get('region', 'N/A')}")
        console.print(f"  Jurisdiction: {doc.metadata.get('jurisdiction', 'N/A')}")
        console.print()


@rag_app.command("list-locations")
def rag_list_locations() -> None:
    """List all known LGA (Local Government Area) locations.

    Displays the built-in database of Australian LGAs with their codes
    and state assignments.

    Example:
    -------
        greengovrag-cli rag list-locations

    """
    lga_mappings = get_lga_mappings()

    console.print("[bold blue]Known LGA Locations:[/bold blue]\n")

    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("LGA Name", style="cyan")
    table.add_column("Official Name", style="green")
    table.add_column("LGA Code", style="yellow")
    table.add_column("State", style="blue")

    for lga_name, lga_info in sorted(lga_mappings.items()):
        table.add_row(
            lga_name,
            lga_info.name,
            lga_info.code,
            lga_info.state.value,
        )

    console.print(table)
    console.print(f"\n[bold green]Total: {len(lga_mappings)} LGA entries[/bold green]")


# ============================================================================
# Utility Commands
# ============================================================================


# ============================================================================
# Database Commands
# ============================================================================


def _build_citation(title: str, metadata: dict) -> str:
    """Build formatted citation string from chunk metadata.

    Format: "{Title} {clause_ref}, pp.{page_range}"
    Example: "NGER Act 2007 (Cth) s.10.2, pp.42-45"

    Args:
    ----
        title: Document title
        metadata: Chunk metadata dict

    Returns:
    -------
        Formatted citation string

    """
    parts = [title]

    # Add clause reference if available (e.g., "s.3.2.1")
    clause_ref = metadata.get("clause_reference")
    if clause_ref:
        parts.append(clause_ref)

    # Add page information
    page_range = metadata.get("page_range")
    page_number = metadata.get("page_number")

    if page_range and len(page_range) == 2:
        start, end = page_range
        if start == end:
            parts.append(f"p.{start}")
        else:
            parts.append(f"pp.{start}-{end}")
    elif page_number:
        parts.append(f"p.{page_number}")

    return " ".join(parts)


@db_app.command("load-chunks")
def load_chunks() -> None:
    """Load chunk files into PostgreSQL database with metadata.

    Reads ``*_chunks.json`` from ``chunks/`` in configured storage and
    populates the document_sources, document_files, and document_chunks
    tables.  Works identically for local and cloud backends.

    Example:
    -------
        greengovrag-cli db load-chunks

    """
    adapter = ETLStorageAdapter()
    console.print(f"[bold]Loading chunks from storage ({adapter.provider})...[/bold]")

    chunk_keys = adapter.list_files_by_prefix("chunks/", suffix="_chunks.json")

    if not chunk_keys:
        console.print("[red]No chunk files found in chunks/[/red]")
        raise typer.Exit(1)

    console.print(f"[dim]Found {len(chunk_keys)} chunk files[/dim]")

    total_documents = 0
    total_chunks = 0
    changed_count = 0
    failed: list[str] = []
    pending = adapter.read_changed_docs()  # not indexed yet, from earlier runs

    for chunk_key in chunk_keys:
        chunk_name = Path(chunk_key).name
        chunk_stem = Path(chunk_key).stem
        try:
            data = adapter.read_json(chunk_key)

            # Extract document metadata from first chunk
            if not data:
                console.print(f"[yellow]Skipping empty file: {chunk_name}[/yellow]")
                continue

            # Validate chunk format
            first_chunk = data[0]
            if isinstance(first_chunk, str):
                console.print(
                    f"[yellow]Warning: {chunk_name} contains legacy string format. "
                    f"Please re-run chunking to generate proper metadata.[/yellow]"
                )
                failed.append(chunk_name)
                continue

            # Extract document-level metadata from first chunk
            metadata = first_chunk.get("metadata", {})
            title = metadata.get("title", chunk_stem.replace("_chunks", ""))

            # Save document source record
            source = save_document_source(
                title=title,
                source_url=metadata.get("source_url", ""),
                jurisdiction=metadata.get("jurisdiction", "unknown"),
                topic=metadata.get("topic", "general"),
                region=metadata.get("region"),
                category=metadata.get("category"),
                esg_metadata=metadata.get("esg_metadata"),
                spatial_metadata=metadata.get("spatial_metadata"),
                metadata=metadata,
                status="completed",
            )

            # Create a document file entry
            filename = metadata.get("filename", f"{chunk_stem}.pdf")
            source_pdf_url = metadata.get("source_pdf_url", "")

            # Ingest writes the ID and source hash into the metadata sidecar
            file_id = metadata["file_id"]
            content_hash = metadata["sha256"]
            doc_file = save_document_file(
                source_id=source.id,
                filename=filename,
                file_url=source_pdf_url,
                content_hash=content_hash,
                file_size_bytes=metadata.get("size_bytes"),
                file_metadata={"topics": metadata.get("topics")},
                status="completed",
                id=file_id,
            )

            content_has_changed = _chunks_fingerprint(
                [(c.get("content", ""), c.get("metadata", {})) for c in data]
            ) != _chunks_fingerprint(
                [
                    (c.text, c.metadata_ or {})
                    for c in sorted(
                        get_chunks_by_file(file_id), key=lambda c: c.chunk_index
                    )
                ]
            )

            total_documents += 1

            # Only write chunks if they differ from what the database holds
            chunk_count_for_doc = len(data)
            if content_has_changed:
                changed_count += 1
                # Recorded first, so a crash can't leave a change unindexed
                pending.add(file_id)
                adapter.write_changed_docs(pending)

                new_chunks = []
                for i, chunk in enumerate(data):
                    chunk_metadata = chunk.get("metadata", {})

                    citation = chunk_metadata.get("citation")
                    if not citation:
                        citation = _build_citation(title, chunk_metadata)

                    deep_link = chunk_metadata.get("deep_link")
                    if not deep_link and chunk_metadata.get("page_number"):
                        page_num = chunk_metadata.get("page_number")
                        source_url = chunk_metadata.get("source_url", "")
                        filename = chunk_metadata.get("filename", "")

                        if source_url and source_url.lower().endswith(".pdf"):
                            deep_link = f"{source_url}#page={page_num}"
                        elif filename and filename.lower().endswith(".pdf"):
                            deep_link = (
                                f"/api/documents/files/{filename}#page={page_num}"
                            )

                    new_chunks.append(
                        Chunk(
                            source_id=source.id,
                            file_id=file_id,
                            chunk_index=chunk_metadata.get("chunk_id", i),
                            text=chunk.get("content", ""),
                            page_number=chunk_metadata.get("page_number"),
                            page_range=chunk_metadata.get("page_range"),
                            section_title=chunk_metadata.get("section_title"),
                            section_hierarchy=chunk_metadata.get("section_hierarchy"),
                            clause_reference=chunk_metadata.get("clause_reference"),
                            source_pdf_url=source_pdf_url,
                            deep_link=deep_link,
                            citation=citation,
                            metadata_=chunk_metadata,
                        )
                    )

                replace_chunks(source.id, file_id, new_chunks)
                total_chunks += len(new_chunks)
                console.print(f"[dim]  Loaded {len(new_chunks)} chunks[/dim]")

                update_document_source_status(
                    source_id=source.id,
                    status="completed",
                    chunk_count=chunk_count_for_doc,
                )

                update_document_file_status(
                    file_id=file_id,
                    status="completed",
                    chunk_count=chunk_count_for_doc,
                )
            else:
                console.print(
                    f"[dim]  Skipped chunk insertion for {filename} (content unchanged)[/dim]"
                )

            # Normally ingest has recorded this version already. Recorded after
            # the chunks, so a version never points at text that isn't there.
            save_document_version(
                file_id=doc_file.id,
                source_id=source.id,
                content_hash=content_hash,
                source_url=source_pdf_url,
                file_size_bytes=metadata.get("size_bytes"),
            )

        except KeyError as e:
            console.print(
                f"[red]Error loading {chunk_name}: missing {e} in its metadata. "
                f"Re-run ingest, parse and chunk.[/red]"
            )
            failed.append(chunk_name)
        except Exception as e:
            console.print(f"[red]Error loading {chunk_name}: {e}[/red]")
            failed.append(chunk_name)
            continue

    console.print(
        f"\n[bold green]✓ Loaded {total_chunks} chunks from "
        f"{total_documents} documents[/bold green]"
    )

    adapter.write_changed_docs(pending)
    console.print(
        f"[dim]{changed_count} document(s) changed, {len(pending)} waiting to be "
        f"indexed[/dim]"
    )
    _exit_if_failed(failed)


# ============================================================================
# General Commands
# ============================================================================


@app.command("version")
def show_version() -> None:
    """Display GreenGovRAG version information."""
    try:
        from green_gov_rag._version import version

        console.print(f"[bold green]GreenGovRAG version {version}[/bold green]")
    except ImportError:
        console.print("[yellow]Version information not available[/yellow]")


@app.command("info")
def show_info() -> None:
    """Display system information and available commands."""
    console.print(
        "[bold cyan]GreenGovRAG - AI Assistant for Australian Environmental & "
        "Planning Regulations[/bold cyan]\n",
    )

    console.print("[bold]Available command groups:[/bold]")
    console.print("  • [cyan]etl[/cyan]  - ETL Pipeline operations")
    console.print("  • [cyan]rag[/cyan]  - RAG query and search operations")
    console.print("  • [cyan]db[/cyan]   - Database load and management\n")

    console.print("[bold]Quick start:[/bold]")
    console.print("  1. greengovrag-cli etl ingest")
    console.print("  2. greengovrag-cli etl parse")
    console.print("  3. greengovrag-cli etl chunk")
    console.print("  4. greengovrag-cli db load-chunks")
    console.print("  5. greengovrag-cli rag index")
    console.print("  6. greengovrag-cli rag query 'your question here'\n")

    console.print("Use --help with any command for more details")


if __name__ == "__main__":
    app()
