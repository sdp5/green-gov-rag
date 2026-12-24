# CLI Reference

> Command-line reference for GreenGovRAG

## Overview

`greengovrag-cli` downloads and processes documents, builds the search index and searches it.
Add `--help` to any command to see its options.

```bash
# Install the backend with the CLI
cd backend
pip install -e .

# Check it works
greengovrag-cli version
greengovrag-cli info
```

Settings come from `.env` and environment variables. See the
[Configuration Reference](config-reference.md).

## Full ETL workflow

Run these in order. Each step reads what the one before it wrote.

```bash
greengovrag-cli etl ingest
greengovrag-cli etl parse
greengovrag-cli etl chunk
greengovrag-cli db load-chunks
greengovrag-cli rag index --vector-store faiss
```

Set `--vector-store` to match `VECTOR_STORE_TYPE`: `faiss`, `qdrant` or `pgvector`.

## `etl` - Document processing

### `etl ingest`

Download the documents listed in the config file.

| Option | Meaning | Default |
|---|---|---|
| `--config`, `-c` | Documents config file | `configs/documents_config.yml` |
| `--refresh-metadata` | Rewrite the metadata of files already downloaded, after a config change | off |

### `etl parse`

Turn downloaded PDF and HTML files into structured JSON.

| Option | Meaning | Default |
|---|---|---|
| `--workers`, `-w` | Documents to parse at once | 1 |

Documents already parsed are skipped, unless the file, its metadata or the parser has changed.
After a config change, run `etl ingest --refresh-metadata` first.

PDFs are read by Docling, on your own computer. It downloads its models the first time, or
reads them from the folder in `DOCLING_ARTIFACTS_PATH`. Expect one to two seconds a page.
Pages that are only a scanned image are skipped, as text recognition is off.

If Docling fails on a document, a simpler one is used. The command lists these
documents and tries them again next time.

Each worker needs up to 3 GB of memory. Several workers share the processors, so more of them
helps only up to the number of documents and spare memory you have.
If a worker is killed, the command carries on with the other documents, names the one that
failed and exits with an error.

### `etl chunk`

Split parsed documents into chunks.

| Option | Meaning | Default |
|---|---|---|
| `--chunk-size`, `-s` | Characters in a chunk. Headings, and the line before a table, can add to it | 1000 |
| `--chunk-overlap` | Characters repeated when a single long paragraph, item or row is split | 100 |
| `--mode`, `-m` | `full` (everything), `delta` (skip unchanged) or `auto` | `auto` |
| `--force`, `-f` | Chunk again even if output exists | off |

### `etl check`

Check that each downloaded document was read and chunked properly. It uses no AI model.

| Option | Meaning | Default |
|---|---|---|
| `--facts` | Facts read by eye from the official documents | `configs/document_facts.yml` |

A document fails if:

- it has no chunks, or only chunks of an older version of the file or its metadata
- it isn't a PDF or web page, or can't be read
- less than 95% of a PDF's text is in its chunks, or less than 80% of any page with at
  least 100 words is in the chunks that cite that page
- a page lost more than 10% of its numbers, and at least 5
- more than 20% of its chunks are under 100 characters (not judged below 10 chunks)
- a chunk of a PDF has no page number
- a fact in the facts file isn't found whole in one chunk for the right page, or it's
  about a PDF and has no page number

The command also fails if there are no documents, or if the facts file has a mistake. Facts
about documents that aren't stored are listed, but aren't a failure.

Pages without text, such as scans and maps, are listed as a warning. The numbers for each
document are saved in `checks/`. A failure gives an error exit code, but doesn't stop
`db load-chunks` from loading the document.

### `etl embed`

Generate embeddings and save them in the chunk files. Not needed for the workflow above:
`rag index` creates its own.

| Option | Meaning | Default |
|---|---|---|
| `--model`, `-m` | Embedding model | `EMBEDDING_MODEL` setting |
| `--batch-size`, `-b` | Chunks per batch | 100 |

### `etl tag-metadata`

Tag `.txt` files in `processed/` using the answer model, and write the results to `tagged/`.
Search doesn't use these files.

| Option | Meaning | Default |
|---|---|---|
| `--model`, `-m` | Model to use | `gpt-5-mini` |

### `etl pipeline`

Unfinished: it reads the config but doesn't load document text or save chunks. Use the
workflow above instead.

| Option | Meaning | Default |
|---|---|---|
| `--config`, `-c` | Config file | `configs/etl_config.yml` |
| `--tag` / `--no-tag` | Tag documents using the answer model | `--no-tag` |

## `db` - Database

### `db load-chunks`

Load chunk files into PostgreSQL. No options. Create or update the tables first with
`alembic upgrade head`.

## `rag` - Index and search

### `rag index`

Build the search index from the chunk files.

| Option | Meaning | Default |
|---|---|---|
| `--vector-store`, `-v` | `faiss`, `qdrant` or `pgvector` | `faiss` |
| `--collection` | Collection name (Qdrant) | `greengovrag` |
| `--output`, `-o` | Where to save the index (FAISS) | `data/vector_store/faiss` |
| `--model`, `-m` | Embedding model | `EMBEDDING_MODEL` setting |
| `--mode` | `full` (rebuild), `delta` (changed documents) or `auto` | `auto` |
| `--changed-files` | JSON file listing changed document IDs, for `delta` | |
| `--batch-size`, `-b` | Chunks per batch | 100 |

```bash
# Rebuild everything, for example after changing the embedding model
greengovrag-cli rag index --mode full
```

### `rag query`

Search the index and print the matching passages. It doesn't generate an answer; use the
[REST API](../api-reference/rest-api.md) for that.

| Option | Meaning | Default |
|---|---|---|
| `--index`, `-i` | Path to the index | `./data/vector_store` |
| `--top-k`, `-k` | Number of results | 5 |
| `--jurisdiction`, `-j` | `federal`, `state` or `local` | |
| `--region`, `-r` | Region or state | |
| `--topic`, `-t` | Topic, such as `emissions_reporting` | |

```bash
greengovrag-cli rag query "What are NGER reporting requirements?" --jurisdiction federal
```

### `rag geospatial-search`

Search for rules that apply to a place.

| Option | Meaning | Default |
|---|---|---|
| `--location`, `-l` | Place name (required) | |
| `--index`, `-i` | Path to the index | `./data/vector_store` |
| `--top-k`, `-k` | Number of results | 5 |

```bash
greengovrag-cli rag geospatial-search "tree preservation rules" --location Adelaide
```

### `rag list-locations`

List the councils the system knows, with their codes. No options.

## Other tasks

| Task | How |
|---|---|
| Create or update database tables | `alembic upgrade head` |
| Undo the last migration | `alembic downgrade -1` |
| Move between vector stores | See [Vector Stores](../user-guide/vector-stores.md) |

---

**Last Updated**: 2026-12-24
