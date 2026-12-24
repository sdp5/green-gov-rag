"""The grounding check must notice when a quote no longer matches its document."""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from evals import sources
from green_gov_rag.etl.download import DownloadResult

URL = "https://council.example/dcp.pdf"


def write_pdf(path: Path, *pages: str) -> None:
    pdf = fitz.open()
    for text in pages:
        pdf.new_page().insert_text((50, 72), text)
    pdf.save(path)


@pytest.fixture
def latest(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(sources, "LATEST", tmp_path)
    monkeypatch.setattr(sources, "MANIFEST", tmp_path / "manifest.json")
    sources.read_pages.cache_clear()
    return tmp_path


def question(quote: str, page: int = 1) -> dict:
    return {"id": "q", "sources": [{"url": URL, "page": page, "quote": quote}]}


@pytest.mark.parametrize(
    ("quote", "page", "problem"),
    [
        ("Fences up to 1.2m high", 1, None),
        ("Fences up to 1.2m high", 2, "quote moved from page 2 to [1]"),
        ("Fences up to 1.2m high", 9, "quote moved from page 9 to [1]"),
        ("Fences up to 1.8m high", 1, "quote no longer in the document (was page 1)"),
    ],
)
def test_quotes_are_checked_on_their_page(latest, quote, page, problem) -> None:
    write_pdf(latest / "a.pdf", "Fences up to\n1.2m high", "Other")
    found = sources.check([question(quote, page)], {URL: {"file": "a.pdf"}})
    assert found == ({"q": [problem]} if problem else {})


def test_a_missing_document_is_a_problem(latest) -> None:
    assert sources.check([question("x")], {}) == {"q": ["no copy: never fetched"]}


def test_a_failed_download_keeps_the_old_copy_and_says_so(latest, monkeypatch) -> None:
    write_pdf(latest / "a.pdf", "Fences up to 1.2m high")
    sources.save({URL: {"file": "a.pdf"}})
    monkeypatch.setattr(sources, "resolve_download_url", lambda url: [(url, url)])
    monkeypatch.setattr(
        sources,
        "download_file",
        lambda url, path: DownloadResult(success=False, url=url, failure_reason="404"),
    )
    sources.fetch([URL])
    found = sources.check([question("Fences up to 1.2m high")], sources.load_manifest())
    assert found == {"q": ["old copy: 404"]}


def test_an_error_page_is_not_saved_as_a_pdf(latest, monkeypatch) -> None:
    def web_page(url: str, path: str) -> DownloadResult:
        Path(path).write_bytes(b"<html>Sorry</html>")
        return DownloadResult(success=True, url=url)

    monkeypatch.setattr(sources, "resolve_download_url", lambda url: [(url, url)])
    monkeypatch.setattr(sources, "download_file", web_page)
    assert sources.fetch([URL]) == {URL: {"failed": "not a PDF"}}
    assert not list(latest.glob("*.p*"))


def test_unanswerable_questions_are_checked_too(latest) -> None:
    write_pdf(latest / "a.pdf", "Rules", "The Application Fee is $100")
    asked = {"id": "q", "absent_from": [URL], "absent": ["application fee"]}
    found = sources.check([asked], {URL: {"file": "a.pdf"}})
    assert found == {"q": ["'application fee' is on page 2, so it may have an answer"]}
