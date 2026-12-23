"""Check that configured council codes match the map file.

A wrong code points at a different council, or at none, so every code used in
KnownLGA and documents_config.yml must exist in the map under the same name.
"""

import json
from pathlib import Path

import pytest
import yaml

from green_gov_rag.types import KnownLGA, LGAInfo

BACKEND_DIR = Path(__file__).resolve().parents[1]
GEOJSON_PATH = BACKEND_DIR.parent / "data" / "geo" / "aus_lga.geojson"
CONFIG_PATH = BACKEND_DIR / "configs" / "documents_config.yml"


def _normalise(name: str) -> str:
    """Drop the "City of" prefix, which the map file leaves out."""
    return name.lower().removeprefix("city of ").strip()


@pytest.fixture(scope="module")
def map_names() -> dict[str, str]:
    """Map each LGA code to its name in the map file."""
    features = json.loads(GEOJSON_PATH.read_text(encoding="utf-8"))["features"]
    return {
        feature["properties"]["lga_code"][0]: _normalise(
            feature["properties"]["lga_name"][0]
        )
        for feature in features
    }


@pytest.mark.parametrize(
    "lga", sorted(set(KnownLGA.get_all().values())), ids=lambda lga: lga.name
)
def test_known_lga_matches_map(lga: LGAInfo, map_names: dict[str, str]) -> None:
    """Each known council has the code the map uses for it."""
    assert map_names.get(lga.code) == _normalise(lga.name)


def test_configured_lgas_match_map(map_names: dict[str, str]) -> None:
    """Each council in the document config has the code the map uses for it."""
    documents = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))["documents"]
    checked = 0
    mismatches: list[tuple[str, object, object]] = []
    for document in documents:
        spatial = document.get("spatial_metadata") or {}
        codes = [str(code) for code in spatial.get("lga_codes") or []]
        names = [_normalise(name) for name in spatial.get("lga_names") or []]
        if len(codes) != len(names):
            mismatches.append((document["title"], codes, names))
            continue
        for code, name in zip(codes, names, strict=True):
            checked += 1
            if map_names.get(code) != name:
                mismatches.append((document["title"], code, name))

    assert checked > 0
    assert mismatches == []
