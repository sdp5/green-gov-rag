"""Tests for the checks run on each document's chunks."""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest
from pydantic import ValidationError

from green_gov_rag.etl.checks import Fact, check_document, load_facts, read_pages

RULE = (
    "Fences facing a street must not be higher than 1.2 metres unless council agrees. "
)
FACT = Fact(page=1, heading="Side setback", row=["First Floor", "0.9m"])


def chunk(text: str, page: int | None = 1, last: int | None = None) -> dict:
    """Build a chunk as `etl chunk` writes it."""
    pages = [page, last or page] if page else None
    return {"content": text, "metadata": {"page_number": page, "page_range": pages}}


def problems(chunks: list[dict], pages: list[str] | None = None, facts=()) -> str:
    """Return the problems found, as one text."""
    return " ".join(check_document(chunks, pages, facts).problems)


def test_a_good_document_passes():
    """Extra spaces, dashes and line breaks aren't lost text."""
    pages = [RULE * 3, "Trees over 5 m\nneed a per\u00ad\nmit – al\u200bways."]
    chunks = [chunk(RULE * 3), chunk("Trees over 5 m need a permit - always.", 2)]
    result = check_document(chunks, pages)
    assert (result.problems, result.warnings) == ([], [])
    assert result.metrics["pages"] == 2
    assert result.metrics["chunks"] == 2
    assert result.metrics["text_kept"] == 1


def test_no_chunks():
    """A parser that finds nothing doesn't raise an error."""
    assert "no chunks" in problems([], [RULE])


def words(start: int, count: int) -> str:
    """Return words that appear nowhere else."""
    return " ".join(f"word{number}" for number in range(start, start + count))


def test_lost_text():
    """The limit is 95% of the document's words, however its pages score."""
    pages = [words(0, 100)]
    assert problems([chunk(words(0, 95))], pages) == ""
    assert "only 94% of the text" in problems([chunk(words(0, 94))], pages)


def test_a_pdf_without_any_text():
    """Nothing to compare with isn't a perfect score."""
    assert "only 0% of the text" in problems([chunk(RULE)], [""])


def test_one_lost_page_in_a_long_document():
    """Too small a share of the whole to notice, but the page's rules are gone."""
    pages = [words(100 * number, 100) for number in range(50)]
    chunks = [chunk(text, number) for number, text in enumerate(pages, 1)]
    assert problems(chunks, pages) == ""
    assert "page 20" in problems(chunks[:19] + chunks[20:], pages)
    chunks[19] = chunk(words(1900, 79), 20)
    assert "page 20" in problems(chunks, pages)
    chunks[19] = chunk(words(1900, 80), 20)
    assert problems(chunks, pages) == ""
    assert "page 20, 30" in problems(chunks[:19] + chunks[20:29] + chunks[30:], pages)


def test_overlap_does_not_hide_lost_text():
    """Words repeated by overlapping chunks don't make up for lost ones."""
    pages = [words(0, 100), words(40, 20)]
    chunks = [chunk(words(0, 60)), chunk(words(40, 60))]
    assert "only 83% of the text" in problems(chunks, pages)


def test_wrong_page_numbers():
    """The text is all there, but its citations would be wrong."""
    pages = [words(0, 100), words(100, 100)]
    assert "page 2" in problems([chunk(pages[0]), chunk(pages[1], 1)], pages)


def test_a_chunk_can_cover_two_pages():
    """A rule may run over the end of a page."""
    pages = [words(0, 60), words(60, 60)]
    assert problems([chunk(words(0, 120), 1, 2)], pages) == ""


@pytest.mark.parametrize(("count", "fails"), [(99, False), (100, True)])
def test_a_short_page_is_not_judged_alone(count, fails):
    """Losing the labels of a small diagram isn't a lost rule."""
    pages = [words(0, 2000), words(2000, count)]
    assert ("page 2" in problems([chunk(pages[0])], pages)) is fails


def numbers(count: int) -> str:
    """Return a page of one number for every ten words."""
    return " ".join(f"at most {n} metres " + "in any zone " * 2 for n in range(count))


@pytest.mark.parametrize(
    ("on_page", "lost", "fails"),
    [(20, 20, True), (5, 5, True), (4, 4, False), (50, 5, False), (50, 6, True)],
)
def test_lost_numbers(on_page, lost, fails):
    """A page can keep nearly all its words and lose every limit in it."""
    page = numbers(on_page)
    kept = page.split()
    for n in range(lost):
        kept[kept.index(str(n))] = "lost"
    pages = ["zone " * 9000, page]
    found = problems([chunk(pages[0]), chunk(" ".join(kept), 2)], pages)
    assert ("numbers missing: page 2" in found) is fails


def test_a_lost_page_is_reported_once():
    """Its numbers are gone too, but that is the same problem."""
    pages = ["zone " * 9000, numbers(20)]
    found = problems([chunk(pages[0])], pages)
    assert "page 2" in found
    assert "numbers missing" not in found


def test_repeated_text_counts_each_time():
    """The same words elsewhere don't make up for a lost page."""
    assert "text" in problems([chunk(RULE)], [RULE, RULE])


def test_fragments():
    """Single table cells can't answer a question."""
    assert "under 100 characters" in problems([chunk("0.47")] * 10 + [chunk(RULE * 2)])


@pytest.mark.parametrize(
    ("short", "long", "fails"), [(2, 8, False), (3, 7, True), (3, 6, False)]
)
def test_share_of_short_chunks(short, long, fails):
    """Up to a fifth may be short, in a document of ten chunks or more."""
    chunks = [chunk("x" * 99)] * short + [chunk("x" * 100)] * long
    assert ("under 100 characters" in problems(chunks)) is fails


def test_a_short_document_may_have_short_chunks():
    """A one-page notice isn't a fault."""
    assert problems([chunk("Pools need a gate.")] * 2) == ""


def test_missing_page_numbers():
    """A citation needs a page. Web pages have none, so aren't checked."""
    assert "page number" in problems([chunk(RULE), chunk(RULE, None)], [RULE * 2])
    assert problems([chunk(RULE, None)]) == ""


def test_pages_without_text_are_a_warning():
    """Scans and maps can't be read, but the rest is still useful."""
    result = check_document([chunk(RULE)], [RULE, " "])
    assert result.problems == []
    assert "page 2" in result.warnings[0]


@pytest.mark.parametrize(
    "chunks",
    [
        [chunk("Side setback (min.)\nGround Floor | 0.9m\nFirst  Floor | 0.9m")],
        [chunk("Location: First Floor; Side setback: 0.9m")],
        [chunk("Side setback | First Floor | 0.9m", 1, 2)],
    ],
)
def test_fact_found(chunks):
    """The layout of the table doesn't matter."""
    assert problems(chunks, facts=[FACT]) == ""


@pytest.mark.parametrize(
    "chunks",
    [
        [chunk("Side setback"), chunk("First Floor"), chunk("0.9m")],
        [chunk("First Floor | 0.9m")],
        [chunk("Side setback | First Floor | 10.9m")],
        [chunk("Side setback | First Floor | 0.9mm")],
        [chunk("Side setback | 0.9m | First Floor")],
        [chunk("Side setback | First Floor " + RULE * 4 + "0.9m")],
        [chunk("Side setback | First Floor | 0.9m", 2)],
        [chunk("Side setbacks | First Floor | 0.9m")],
    ],
    ids=[
        "split",
        "no heading",
        "digit before",
        "unit",
        "order",
        "far",
        "page",
        "other heading",
    ],
)
def test_fact_not_found(chunks):
    """The problem names the fact, so a person can look at the page."""
    assert "First Floor, 0.9m (page 1)" in problems(chunks, facts=[FACT])


@pytest.mark.parametrize(
    "text",
    [
        "Side setback | Ground Floor | 1.2m\nFirst Floor | 0.9m",
        "Side setback | Ground Floor | \nFirst Floor | 0.9m",
    ],
    ids=["wrong", "blank"],
)
def test_a_value_from_the_next_row_does_not_count(text):
    """A wrong or empty cell must not borrow the value below it."""
    fact = Fact(page=1, row=["Ground Floor", "0.9m"], before="First Floor")
    assert "Ground Floor" in problems([chunk(text)], facts=[fact])
    right = "Ground Floor | 0.9m\nFirst Floor | 0.9m"
    assert problems([chunk(right)], facts=[fact]) == ""


@pytest.mark.parametrize("page", [1, 2, 3, 4, 5])
def test_fact_in_a_chunk_covering_pages_two_to_four(page):
    """Only the pages that the chunk covers can be cited."""
    fact = Fact(page=page, row=["First Floor", "0.9m"])
    found = problems([chunk("First Floor 0.9m", 2, 4)], facts=[fact]) == ""
    assert found is (page in (2, 3, 4))


@pytest.mark.parametrize("gap", [200, 201])
def test_parts_of_a_fact_must_be_close(gap):
    """Words far apart probably belong to different rules."""
    text = "First Floor" + " " + "x" * (gap - 2) + " " + "0.9m"
    fact = Fact(page=1, row=["First Floor", "0.9m"])
    assert (problems([chunk(text)], facts=[fact]) == "") is (gap == 200)


@pytest.mark.parametrize(
    ("words_in_fact", "text"),
    [
        ("1 per 300m² GFA", "1 per 300m2 GFA"),
        ("Backpackers' rooms", "BACKPACKERS’ ROOMS"),
        ("0 - 300sqm", "0 – 300sqm"),
        ("ofﬁce", "office"),
        ("6.3.5 Lintels", " 6.3.5 \xa0Lintels"),
    ],
)
def test_the_same_words_in_other_characters(words_in_fact, text):
    """PDFs write the same thing in many ways."""
    assert problems([chunk(text)], facts=[Fact(page=1, row=[words_in_fact])]) == ""


@pytest.mark.parametrize(
    ("number", "text"),
    [
        ("4", "4.4"),
        ("4", "14"),
        ("800", "1,800"),
        ("1", "1,800"),
        ("0.36", "-0.36"),
        ("0.36", "\u22120.36"),
        ("4.4", "4x4"),
    ],
)
def test_part_of_a_number_does_not_count(number, text):
    """These are different values."""
    assert "not found" in problems([chunk(text)], facts=[Fact(page=1, row=[number])])


def test_a_fact_about_a_pdf_needs_its_page():
    """Without one it would match any page, right or wrong."""
    fact = Fact(page=None, row=["higher than 1.2 metres"])
    assert "needs a page number" in problems([chunk(RULE)], [RULE], [fact])
    assert problems([chunk(RULE, None)], facts=[fact]) == ""


def test_facts_file():
    """The real file has no mistakes in its format."""
    facts = load_facts(Path(__file__).parents[2] / "configs" / "document_facts.yml")
    assert sum(map(len, facts.values())) >= 30


GOOD = "- url: https://a\n  facts:\n    - {page: 1, row: [Rule A]}\n"


def test_facts_for_a_document_listed_twice_are_all_kept(tmp_path):
    """A second block for the same document must not replace the first."""
    path = tmp_path / "facts.yml"
    path.write_text(GOOD + GOOD.replace("Rule A", "Rule B"))
    assert [fact.row for fact in load_facts(path)["https://a"]] == [
        ["Rule A"],
        ["Rule B"],
    ]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "- url: https://a\n  facts: []\n",
        GOOD.replace("[Rule A]", "[]"),
        GOOD.replace("[Rule A]", "['']"),
        GOOD.replace("[Rule A]", "Rule A"),
        GOOD.replace("[Rule A]", "[4.4]"),
        GOOD.replace("row:", "headng: Side, row:"),
        GOOD.replace("page: 1, ", ""),
        GOOD.replace("page: 1", "page: 0"),
    ],
    ids=[
        "empty file",
        "no facts",
        "empty row",
        "empty words",
        "row is text",
        "number without quotes",
        "misspelt key",
        "no page",
        "page zero",
    ],
)
def test_a_mistake_in_the_facts_file_is_an_error(tmp_path, text):
    """Each of these used to weaken or skip a check without a word."""
    path = tmp_path / "facts.yml"
    path.write_text(text)
    with pytest.raises(ValidationError):
        load_facts(path)


def make_pdf(path, *pages):
    """Write a PDF from the text at each height, in points from the top of 842."""
    document = fitz.open()
    for lines in pages:
        page = document.new_page(height=842)
        for height, text in lines.items():
            page.insert_text((72, height), text)
    document.save(path)
    return path


def test_repeated_headers_and_footers_are_not_expected_in_chunks(tmp_path):
    """The parser leaves them out, as they would split sentences between pages."""
    path = make_pdf(
        tmp_path / "act.pdf",
        {40: "[s 13B] Trees Act", 300: "Rule A.", 800: "Page 11"},
        {40: "[s 14] Trees Act", 300: "Rule B.", 800: "Page 12"},
    )
    assert [page.split() for page in read_pages(path) or []] == [
        ["Rule", "A."],
        ["Rule", "B."],
    ]


def test_other_text_is_expected_wherever_it_is(tmp_path):
    """A note at the foot of one page, or a row found on every page, is a rule too."""
    path = make_pdf(
        tmp_path / "plan.pdf",
        {300: "Maximum 9 m", 800: "Except in flood zones."},
        {300: "Maximum 9 m"},
    )
    pages = read_pages(path) or []
    assert "Except in flood zones." in pages[0]
    assert all("Maximum 9 m" in page for page in pages)


@pytest.mark.parametrize(
    "texts",
    [
        ("Maximum height 8.5m", "Maximum height 9.5m"),
        ("Side setback 900 mm", "Side setback 1500 mm"),
        ("900mm", "450mm"),
        ("25%", "40%"),
        ("600mm to face of pole", "600mm to face of pole"),
    ],
)
def test_limits_near_the_edge_are_expected(tmp_path, texts):
    """Losing them must be noticed, though they look like a repeated footer."""
    path = make_pdf(tmp_path / "plan.pdf", *({800: text} for text in texts))
    assert [page.strip() for page in read_pages(path) or []] == list(texts)


@pytest.mark.parametrize(
    "footer", ["Page {}", "{}", "Marrickville DCP 2011 {}", "- {} -", "{} | Part 2"]
)
def test_page_numbers_in_any_footer(tmp_path, footer):
    """The number changes on each page, and the rest is the same."""
    pages = [{300: "Rule.", 800: footer.format(n)} for n in (9, 10, 11)]
    path = make_pdf(tmp_path / "plan.pdf", *pages)
    assert [page.strip() for page in read_pages(path) or []] == ["Rule."] * 3


def test_edges_of_a_page_on_its_side(tmp_path):
    """Its text is stored as if upright, so the edges are elsewhere."""
    path = tmp_path / "map.pdf"
    document = fitz.open()
    for _ in range(2):
        page = document.new_page(width=595, height=842)
        page.set_rotation(90)
        for name, x, y in (("Header", 300, 40), ("Limit", 150, 420)):
            place = fitz.Point(x, y) * page.derotation_matrix
            page.insert_text(place, name, rotate=90)
    document.save(path)
    assert [page.strip() for page in read_pages(path) or []] == ["Limit", "Limit"]


@pytest.mark.parametrize(
    ("pages", "expected"),
    [
        ([{40: "Trees", 300: "Trees"}, {40: "Trees"}], ["Trees", ""]),
        ([{200: "Rule nine"}, {200: "Rule nine"}], ["Rule nine", "Rule nine"]),
        ([{40: "Trees", 80: "Trees"}], ["Trees\nTrees"]),
    ],
    ids=["same words in the body", "below the header", "twice on one page"],
)
def test_only_lines_repeated_at_the_edge_are_left_out(tmp_path, pages, expected):
    """Anything else that is lost must be noticed."""
    path = make_pdf(tmp_path / "plan.pdf", *pages)
    assert [page.strip() for page in read_pages(path) or []] == expected


def test_a_scanned_page_with_a_footer_has_no_text(tmp_path):
    """Its rules can't be found, and the footer would hide that."""
    path = make_pdf(tmp_path / "scan.pdf", {800: "Page 1"}, {800: "Page 2"})
    assert [page.strip() for page in read_pages(path) or []] == ["", ""]


@pytest.mark.parametrize("written", ["100m2", "100m 2", "100 m2", "100 m 2", "100m²"])
def test_square_metres_are_read_in_any_form(written):
    """PDF readers disagree on the space before a raised 2."""
    facts = [Fact(page=1, row=["1 per 100m2"])]
    chunks = [chunk(f"Shops: 1 per {written} of floor", 1)]
    assert check_document(chunks, ["Shops: 1 per 100m2 of floor"], facts).problems == []


def test_a_wrong_area_is_still_rejected():
    """Ignoring spaces must not ignore the number."""
    facts = [Fact(page=1, row=["1 per 100m2"])]
    for wrong in ("1 per 1100m 2", "1 per 100m 20", "1 per 100m 3", "1 per 10 0m2"):
        assert check_document([chunk(wrong, 1)], [wrong], facts).problems
