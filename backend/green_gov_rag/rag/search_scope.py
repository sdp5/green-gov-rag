"""Turn the choices on the question page into a search filter.

A council searches that council, its state and national law. A state searches that state
and national law. Federal, State or Local then narrows the results, as does a topic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from green_gov_rag.types import TOPIC_MAPPING, AustralianState

# Every council on the map, with its state. Seven names are in two states
_ON_MAP: dict[str, list[str]] = json.loads(
    Path(__file__).with_name("councils.json").read_text(encoding="utf-8")
)
COUNCILS = {name.lower(): states for name, states in _ON_MAP.items()}
# Stores match capitals exactly
_SPELLING = {name.lower(): name for name in _ON_MAP}

# Documents and visitors may add one of these to the name on the map
PREFIXES = ("City of ", "Shire of ", "Town of ", "District of ")

SCOPE = "spatial_metadata.spatial_scope"
STATE = "spatial_metadata.state"


class PlaceNeeded(ValueError):
    """The choices don't settle whose rules apply. The message is for the visitor."""


def _state(region: str) -> str | None:
    try:
        return AustralianState.from_name(region).value
    except ValueError:
        return None


def _council(name: str, state: str | None) -> tuple[list[str], str]:
    """Return the ways a council's name may be stored, and its state."""
    name = name.strip()
    for prefix in PREFIXES:
        if name.lower().startswith(prefix.lower()):
            name = name[len(prefix) :]
    states = COUNCILS.get(name.lower())
    if not states:
        msg = f'We don\'t know a council called "{name}". Choose it on the map.'
        raise PlaceNeeded(msg)
    if len(states) > 1:
        if state not in states:
            msg = (
                f"There is a {name} council in {' and in '.join(states)}. "
                "Choose the state too, so you get the right rules."
            )
            raise PlaceNeeded(msg)
        states = [state]
    name = _SPELLING[name.lower()]
    return [name, *(prefix + name for prefix in PREFIXES)], states[0]


def build_filters(
    region: str | None,
    lgas: list[str] | None,
    jurisdiction: str | None,
    topics: list[str] | None,
) -> dict[str, Any]:
    """Build the filter for a search.

    Args:
        region: State or territory, short or in full. A council's name also works
        lgas: Council names. They decide the state, whatever the region says
        jurisdiction: Federal, State or Local
        topics: Topics on the page, or topic codes

    Returns:
        Filter for a vector store. Every entry must match, a list matches if any of its
        values does, and "any_of" holds whole filters of which one must match

    Raises:
        PlaceNeeded: If it isn't clear whose rules apply
    """
    state = _state(region) if region else None
    if region and not state and not lgas:
        lgas = [region]
    level = jurisdiction.lower() if jurisdiction else None
    if level == "local" and not lgas:
        msg = "Local rules differ between councils. Choose a council on the map."
        raise PlaceNeeded(msg)

    filters: dict[str, Any] = {}
    if lgas:
        councils = [_council(name, state) for name in lgas]
        states = list(dict.fromkeys(place for _, place in councils))
    else:
        councils = []
        states = [state] if state else []
    if states:
        filters["any_of"] = [
            {SCOPE: "federal"},
            {SCOPE: "state", STATE: states},
            *(
                {SCOPE: "local", STATE: place, "lga_names": names}
                for names, place in councils
            ),
        ]
    if level:
        filters["jurisdiction"] = level
    if topics:
        codes = [
            code
            for topic in topics
            for code in TOPIC_MAPPING.get(
                topic.lower(), [topic.lower().replace(" ", "_")]
            )
        ]
        filters["topic"] = list(dict.fromkeys(codes))
    return filters
