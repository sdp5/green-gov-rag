"""Keep the test questions grounded in the official documents.

    python -m evals.sources fetch   download the latest version of every source
    python -m evals.sources check   check each quote is still on its page

Run both before trusting an eval result. A quote that has gone usually means the rule
changed: read the new page, then correct the question. Never edit a quote just to pass.

Files go to data/latest, which is not in git. Nothing already in data/raw is touched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import fitz
import requests
import yaml

from green_gov_rag.etl.download import download_file, sha256sum
from green_gov_rag.etl.legislation import resolve_download_url

fitz.TOOLS.mupdf_display_errors(False)

BACKEND = Path(__file__).parents[1]
DATASET = BACKEND / "evals" / "golden_dataset.yml"
CONFIG = BACKEND / "configs" / "documents_config.yml"
LATEST = BACKEND / "data" / "latest"
MANIFEST = LATEST / "manifest.json"

# These sites block automated downloads. Save the PDF by hand with `add`.
BY_HAND = {"legislation.nsw.gov.au", "www.legislation.nsw.gov.au"}


def tidy(text: str) -> str:
    """Join lines, so that a quote matches however the page wraps it."""
    return " ".join(text.split())


def source_urls(config: Any, questions: list[dict[str, Any]]) -> list[str]:
    """List every PDF link in the config and the questions, without repeats."""
    entries = config if isinstance(config, list) else config["documents"]
    urls = [url for entry in entries for url in entry.get("download_urls") or []]
    for question in questions:
        urls += [source["url"] for source in question.get("sources") or []]
        urls += question.get("absent_from") or []
    # The register's volumes come from its undated link, already in the config
    volumes = {url for url in urls if url.rpartition("/")[0] in urls}
    return [url for url in dict.fromkeys(urls) if url not in volumes]


def record(path: Path, resolved: str) -> dict[str, Any]:
    """Describe a saved PDF, so a reader can see what it really is."""
    with fitz.open(path) as pdf:
        first = tidy(" ".join(pdf[i].get_text() for i in range(min(2, len(pdf)))))
        pages = len(pdf)
    return {
        "file": path.name,
        "resolved": resolved,
        "sha256": sha256sum(path),
        "pages": pages,
        "starts": first[:300],
        "fetched": datetime.now(timezone.utc).date().isoformat(),
    }


def fetch_one(url: str) -> dict[str, dict[str, Any]]:
    """Download one configured link, which may give several volumes."""
    if urlparse(url).hostname in BY_HAND:
        return {url: {"failed": "download by hand"}}
    try:
        targets = resolve_download_url(url)
    except (requests.RequestException, ValueError) as error:
        return {url: {"failed": str(error)}}
    found = {}
    for stable, target in targets:
        path = LATEST / f"{hashlib.sha256(stable.encode()).hexdigest()[:16]}.pdf"
        partial = path.with_suffix(".part")
        result = download_file(target, str(partial))
        if not result.success:
            found[stable] = {"failed": result.failure_reason}
        elif not partial.read_bytes()[:1024].lstrip().startswith(b"%PDF"):
            found[stable] = {"failed": "not a PDF"}
        else:
            partial.replace(path)
            found[stable] = record(path, target)
        partial.unlink(missing_ok=True)
    return found


def load_manifest() -> dict[str, dict[str, Any]]:
    """Read what was fetched before."""
    return json.loads(MANIFEST.read_text()) if MANIFEST.exists() else {}


def save(found: dict[str, dict[str, Any]]) -> None:
    """Update the manifest. A failed download keeps the copy we already have."""
    manifest = load_manifest()
    for url, entry in found.items():
        if "failed" in entry and "file" in manifest.get(url, {}):
            entry = {**manifest[url], "failed": entry["failed"]}
        manifest[url] = entry
    LATEST.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(manifest, indent=1, sort_keys=True))


def fetch(urls: list[str]) -> dict[str, dict[str, Any]]:
    """Download the links, one at a time from each site."""
    LATEST.mkdir(parents=True, exist_ok=True)
    by_site = defaultdict(list)
    for url in urls:
        by_site[urlparse(url).hostname].append(url)

    def one_site(links: list[str]) -> dict[str, dict[str, Any]]:
        return {k: v for link in links for k, v in fetch_one(link).items()}

    found = {}
    with ThreadPoolExecutor(6) as pool:
        for part in pool.map(one_site, by_site.values()):
            found.update(part)
    save(found)
    return found


@cache
def read_pages(path: Path) -> list[str]:
    """Return the text of each page."""
    with fitz.open(path) as pdf:
        return [tidy(page.get_text()) for page in pdf]


def check_source(source: dict[str, Any], manifest: dict[str, Any]) -> str | None:
    """Say what is wrong with one quoted source, or None if it is still right."""
    entry = manifest.get(source["url"], {})
    if "file" not in entry:
        return f"no copy: {entry.get('failed', 'never fetched')}"
    pages = read_pages(LATEST / entry["file"])
    quote = tidy(source["quote"])
    if source["page"] <= len(pages) and quote in pages[source["page"] - 1]:
        return f"old copy: {entry['failed']}" if "failed" in entry else None
    elsewhere = [n for n, text in enumerate(pages, 1) if quote in text]
    if elsewhere:
        return f"quote moved from page {source['page']} to {elsewhere}"
    return f"quote no longer in the document (was page {source['page']})"


def check_absent(question: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    """Check that an unanswerable question really has no answer in our documents."""
    problems = []
    for url in question.get("absent_from") or []:
        entry = manifest.get(url, {})
        if "file" not in entry:
            problems.append(f"no copy: {entry.get('failed', 'never fetched')}")
            continue
        for number, text in enumerate(read_pages(LATEST / entry["file"]), 1):
            problems += [
                f"'{words}' is on page {number}, so it may have an answer"
                for words in question["absent"]
                if words.lower() in text.lower()
            ]
    return problems


def check(
    questions: list[dict[str, Any]], manifest: dict[str, Any]
) -> dict[str, list[str]]:
    """Return the problems found, by question."""
    problems = {}
    for question in questions:
        found = [check_source(s, manifest) for s in question.get("sources") or []]
        wrong = [p for p in found if p] + check_absent(question, manifest)
        if wrong:
            problems[question["id"]] = wrong
    return problems


def main(argv: list[str] | None = None) -> int:
    """Run the command given."""
    parser = argparse.ArgumentParser(description="Keep test questions grounded.")
    commands = parser.add_subparsers(dest="command", required=True)
    get = commands.add_parser("fetch")
    get.add_argument("--only", default="", help="only links that contain this text")
    commands.add_parser("check")
    add = commands.add_parser("add", help="record a PDF you downloaded by hand")
    add.add_argument("url")
    add.add_argument("pdf", type=Path)
    args = parser.parse_args(argv)
    questions = yaml.safe_load(DATASET.read_text())

    if args.command == "fetch":
        urls = source_urls(yaml.safe_load(CONFIG.read_text()), questions)
        found = fetch([url for url in urls if args.only in url])
        failed = {url: e["failed"] for url, e in found.items() if "failed" in e}
        for url, reason in sorted(failed.items()):
            print(f"FAILED  {reason}: {url}")
        print(f"{len(found) - len(failed)} files fetched, {len(failed)} failed")
        return 0

    if args.command == "add":
        name = f"{hashlib.sha256(args.url.encode()).hexdigest()[:16]}.pdf"
        LATEST.mkdir(parents=True, exist_ok=True)
        (LATEST / name).write_bytes(args.pdf.read_bytes())
        entry = record(LATEST / name, "added by hand")
        save({args.url: entry})
        print(f"{entry['pages']} pages: {entry['starts']}")
        return 0

    problems = check(questions, load_manifest())
    for name, wrong in problems.items():
        for problem in wrong:
            print(f"{name}: {problem}")
    drafts = [q["id"] for q in questions if q["status"] == "draft"]
    print(f"{len(questions)} questions, {len(problems)} with problems")
    print(f"{len(drafts)} drafts still waiting for a document: {', '.join(drafts)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
