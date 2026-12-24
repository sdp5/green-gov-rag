"""Every choice on the question page must search the right rules, and only those.

A council searches that council, its state and national law. A state searches that state
and national law. Federal, State or Local then narrows the results.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from itertools import product
from pathlib import Path
from typing import Any

import pytest
import yaml
from langchain_core.documents import Document

from green_gov_rag.api.services.query_service import QueryService
from green_gov_rag.rag.filters import filter_by_metadata
from green_gov_rag.rag.search_scope import COUNCILS, PlaceNeeded, build_filters
from green_gov_rag.rag.stores.qdrant_store import QdrantVectorStore
from green_gov_rag.etl.sources.factory import DocumentSourceFactory
from green_gov_rag.types import TOPICS as KNOWN_TOPICS
from green_gov_rag.types import AustralianState

ROOT = Path(__file__).resolve().parents[2]
PAGE = (ROOT / "frontend/src/commons/constants.ts").read_text(encoding="utf-8")
CONFIG = yaml.safe_load((ROOT / "backend/configs/documents_config.yml").read_text())
DOCUMENTS: list[dict[str, Any]] = [
    # The config leaves out what these councils don't have yet, so add the launch ones
    *(
        DocumentSourceFactory().create_source(entry).get_metadata()
        for entry in CONFIG["documents"]
    ),
    *(
        {
            "title": f"{name} DCP",
            "jurisdiction": "local",
            "topics": ["planning", "development"],
            "spatial_metadata": {
                "spatial_scope": "local",
                "state": "NSW",
                "lga_names": [name],
            },
        }
        for name in ("Waverley", "City of Sydney")
    ),
]


def options(name: str) -> list[str]:
    """Read a dropdown's options from the page, so the two can't drift apart."""
    found = re.search(rf"export const {name} = \[(.*?)\]", PAGE, re.DOTALL)
    assert found, f"{name} is not in constants.ts"
    return re.findall(r"'([^']+)'", found[1])


REGIONS, JURISDICTIONS, TOPICS = map(options, ("REGIONS", "JURISDICTIONS", "TOPICS"))
PICKED_COUNCILS = [None, "Sydney", "Waverley", "Unley", "Dubbo Regional"]


def expected(
    document: dict, state: str | None, council: str | None, level: str | None
) -> bool:
    """Say whether a document applies, written apart from the code being tested."""
    place = document["spatial_metadata"]
    if level and document["jurisdiction"] != level.lower():
        return False
    if place["spatial_scope"] == "federal" or not (state or council):
        return True
    if place["spatial_scope"] == "state":
        return place["state"] == state
    names = [name.removeprefix("City of ") for name in place["lga_names"]]
    return council in names


def search(filters: dict[str, Any]) -> list[dict]:
    return [
        found["metadata"]
        for found in filter_by_metadata([{"metadata": d} for d in DOCUMENTS], filters)
    ]


# --- Every combination on the page ---


@pytest.mark.parametrize("council", PICKED_COUNCILS)
@pytest.mark.parametrize("topic", [None, *TOPICS])
@pytest.mark.parametrize("level", [None, *JURISDICTIONS])
@pytest.mark.parametrize("region", [None, *REGIONS])
def test_every_combination(region, level, topic, council) -> None:
    lgas = [council] if council else None
    topics = [topic] if topic else None
    if level == "Local" and not council:
        with pytest.raises(PlaceNeeded, match="council"):
            build_filters(region, lgas, level, topics)
        return

    # The council decides the state, even if another state is picked
    state = COUNCILS[council.lower()][0] if council else region
    applies = [d for d in DOCUMENTS if expected(d, state, council, level)]
    if topic:
        applies = [d for d in applies if topic.lower() in d["topics"]]
    found = search(build_filters(region, lgas, level, topics))
    assert [d["title"] for d in found] == [d["title"] for d in applies]


@pytest.mark.parametrize("region", REGIONS)
@pytest.mark.parametrize("council", PICKED_COUNCILS)
def test_a_place_never_hides_national_law(region, council) -> None:
    found = search(build_filters(region, [council] if council else None, None, None))
    national = [
        d for d in DOCUMENTS if d["spatial_metadata"]["spatial_scope"] == "federal"
    ]
    assert len(national) > 20
    assert all(document in found for document in national)


def test_two_councils_search_both_and_no_third() -> None:
    found = search(build_filters(None, ["Waverley", "Unley"], None, None))
    places = [d["spatial_metadata"] for d in found]
    assert {n for p in places for n in p.get("lga_names") or []} == {
        "Waverley",
        "Unley",
    }
    assert {p["state"] for p in places if p["spatial_scope"] == "state"} == {
        "NSW",
        "SA",
    }


# --- Page and backend agree ---


@pytest.mark.parametrize("region", REGIONS)
def test_every_region_on_the_page_is_known(region) -> None:
    assert AustralianState.from_name(region).value == region


@pytest.mark.parametrize("topic", TOPICS)
def test_every_topic_on_the_page_finds_something(topic) -> None:
    assert search(build_filters(None, None, None, [topic]))


def test_page_and_documents_use_the_same_topics() -> None:
    assert tuple(topic.lower() for topic in TOPICS) == KNOWN_TOPICS


def test_documents_without_topics_are_known() -> None:
    """These fit no topic on the page. Label any new document, or name it here."""
    assert {d["topic"] for d in CONFIG["documents"] if not d.get("topics")} == {
        "animal_management",
        "lga_boundaries",
        "local_government",
        "waste_management",
    }


@pytest.mark.parametrize("topic", TOPICS)
def test_a_document_without_topics_is_never_hidden(topic) -> None:
    titles = [d["title"] for d in search(build_filters("SA", None, None, [topic]))]
    assert "SA Dog and Cat Management Act 1995" in titles


@pytest.mark.parametrize(
    ("region", "topic", "law"),
    [
        ("NSW", "Planning", "EPBC Act"),
        ("NSW", "Vegetation", "EPBC Act"),
        ("NSW", "Development", "National Construction Code"),
        ("NSW", "Heritage", "NSW Environmental Planning and Assessment Act"),
        ("NSW", "Vegetation", "NSW Biodiversity Conservation Act"),
        ("NSW", "Water", "NSW Protection of the Environment Operations"),
        ("SA", "Heritage", "SA Climate Change and Heritage"),
        ("SA", "Planning", "SA Native Vegetation and Landscape"),
        ("QLD", "Development", "Queensland Vegetation Management Act"),
    ],
)
def test_a_topic_finds_all_the_law_on_it(region, topic, law) -> None:
    titles = [d["title"] for d in search(build_filters(region, None, None, [topic]))]
    assert any(title.startswith(law) for title in titles)


@pytest.mark.parametrize(
    ("title", "link", "topics"),
    [
        (
            "SA Climate Change and Heritage",
            "climate%20change",
            ["climate", "emissions"],
        ),
        (
            "SA Climate Change",
            "heritage%20places",
            ["planning", "heritage", "development"],
        ),
        ("SA Climate Change", "not-listed", None),
    ],
)
def test_each_law_in_a_mixed_entry_has_its_own_topics(title, link, topics) -> None:
    entry = next(d for d in CONFIG["documents"] if d["title"].startswith(title))
    url = next((u for u in entry["download_urls"] if link in u), "not-listed")
    source = DocumentSourceFactory().create_source(entry)
    assert source.get_file_topics(url) == (topics or entry["topics"])


@pytest.mark.parametrize("entry", CONFIG["documents"], ids=lambda d: d["title"])
def test_every_entry_is_valid(entry) -> None:
    result = DocumentSourceFactory().create_source(entry).validate()
    assert result.errors == []


@pytest.mark.parametrize(
    ("file_topics", "says"),
    [({"https://other.gov.au/a.pdf": ["water"]}, "other.gov.au"), (None, "watr")],
)
def test_a_wrong_file_topic_is_reported(file_topics, says) -> None:
    entry = dict(CONFIG["documents"][0])
    entry["file_topics"] = file_topics or {entry["download_urls"][0]: ["watr"]}
    result = DocumentSourceFactory().create_source(entry).validate()
    assert not result.is_valid
    assert says in result.errors[0]


def test_a_misspelt_topic_is_reported() -> None:
    entry = {**CONFIG["documents"][0], "topics": ["planing"]}
    result = DocumentSourceFactory().create_source(entry).validate()
    assert not result.is_valid
    assert "planing" in result.errors[0]


# --- Council names ---


@pytest.mark.parametrize(
    "name",
    ["Sydney", "sydney", "City of Sydney", " Sydney ", "city of sydney", "SYDNEY"],
)
def test_council_names_are_forgiving(name) -> None:
    titles = [d["title"] for d in search(build_filters(None, [name], "local", None))]
    assert titles == ["City of Sydney DCP"]


def test_a_council_name_works_as_the_region() -> None:
    assert build_filters("Waverley", None, None, None) == build_filters(
        None, ["Waverley"], None, None
    )


def test_a_name_in_two_states_needs_the_state() -> None:
    with pytest.raises(PlaceNeeded, match="Campbelltown.*NSW.*SA"):
        build_filters(None, ["Campbelltown"], None, None)
    # A state that has no Campbelltown doesn't settle it
    with pytest.raises(PlaceNeeded):
        build_filters("VIC", ["Campbelltown"], None, None)
    found = search(build_filters("SA", ["Campbelltown"], "State", None))
    assert {d["spatial_metadata"]["state"] for d in found} == {"SA"}


@pytest.mark.parametrize("name", ["Atlantis", "City of", ""])
def test_an_unknown_council_is_not_guessed(name) -> None:
    with pytest.raises(PlaceNeeded):
        build_filters(None, [name], None, None)


def test_council_list_matches_the_map() -> None:
    features = json.loads((ROOT / "data/geo/aus_lga.geojson").read_text())["features"]
    on_map: dict[str, set[str]] = {}
    for feature in features:
        place = feature["properties"]
        try:
            state = AustralianState.from_name(place["ste_name"][0]).value
        except ValueError:  # Other Territories
            continue
        on_map.setdefault(place["lga_name"][0].lower(), set()).add(state)
    assert {name: set(states) for name, states in COUNCILS.items()} == on_map
    assert Counter(map(len, COUNCILS.values()))[2] == 7


# --- Search stores ---


def test_qdrant_gets_the_same_rule() -> None:
    """Run Qdrant's own matching in memory on the same documents."""
    from qdrant_client import QdrantClient, models

    client = QdrantClient(":memory:")
    client.create_collection(
        "test", vectors_config=models.VectorParams(size=1, distance=models.Distance.DOT)
    )
    client.upsert(
        "test",
        [
            models.PointStruct(id=n, vector=[1.0], payload={"metadata": document})
            for n, document in enumerate(DOCUMENTS)
        ],
    )
    store = QdrantVectorStore.__new__(QdrantVectorStore)
    for region, level, topic, council in product(
        [None, "NSW", "SA"], [None, *JURISDICTIONS], [None, "Planning"], PICKED_COUNCILS
    ):
        try:
            filters = build_filters(
                region,
                [council] if council else None,
                level,
                [topic] if topic else None,
            )
        except PlaceNeeded:
            continue
        built = store._build_qdrant_filter(filters)
        points = client.scroll(
            "test",
            scroll_filter=models.Filter.model_validate(built) if built else None,
            limit=999,
        )[0]
        found = [DOCUMENTS[int(point.id)]["title"] for point in points]
        assert sorted(found) == sorted(d["title"] for d in search(filters))


# --- Nothing to answer from ---


class Agent:
    """Finds what it's given. Writing an answer from nothing is a failure."""

    def __init__(self, documents: list[Document]) -> None:
        self.documents = documents
        self.answered = False

    def retrieve(self, **_: Any) -> tuple[str, list[Document]]:
        return "text", self.documents

    def generate(self, **_: Any) -> str:
        self.answered = True
        return "An answer"


def ask(documents: list[Document], **choices: Any) -> tuple[Any, Agent]:
    service = QueryService.__new__(QueryService)
    service.rag_agent = agent = Agent(documents)  # type: ignore[assignment]
    service.cache_service = service.citation_service = None
    service._save_query_history = lambda **_: 7  # type: ignore[method-assign]
    return asyncio.run(service.execute_query(query="How high?", **choices)), agent


@pytest.mark.parametrize("trust", [True, False])
@pytest.mark.parametrize(
    ("choices", "rail", "says"),
    [
        ({"lgas": ["Waverley"], "topics": ["Water"]}, "no_live_source", "no rules"),
        ({}, "no_live_source", "no rules"),
        ({"region": "NSW", "jurisdiction": "Local"}, "place_needed", "council"),
        ({"lgas": ["Campbelltown"]}, "place_needed", "NSW"),
        ({"lgas": ["Atlantis"]}, "place_needed", "Atlantis"),
    ],
)
def test_the_ai_is_never_asked_without_rules(choices, rail, says, trust) -> None:
    response, agent = ask([], include_trust_score=trust, **choices)
    assert not agent.answered
    assert response.guardrail_blocked is True
    assert response.guardrail == rail
    assert says in response.answer
    assert response.sources == []
    assert response.trust_score is None
    assert response.query_id == 7


def test_a_normal_answer_is_not_blocked() -> None:
    response, agent = ask([Document(page_content="1.2 m", metadata={"title": "DCP"})])
    assert agent.answered
    assert response.guardrail_blocked is False
    assert response.guardrail is None
