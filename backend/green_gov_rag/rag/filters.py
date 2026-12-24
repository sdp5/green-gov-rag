# rag/filters.py

"""Metadata Filters for RAG.

Provides helper functions to filter documents/chunks in a vector store
based on metadata such as jurisdiction, region, category, or topic.

1. Flexible filtering:
    - Can filter by single value ("jurisdiction": "state") or multiple options ("region": ["SA", "NSW"]).
2. Works with vector stores:
    - You can wrap this around VectorStore’s .docs list before performing RAG retrieval.
3. Plug-and-play:
    - Can be imported in rag/agent_tools.py or directly in your RAG chain for pre-filtering.
"""

from __future__ import annotations

from typing import Any


def _lower(value: Any) -> Any:
    return value.lower() if isinstance(value, str) else value


def _matches(metadata: dict, filters: dict) -> bool:
    """Check one document. Every filter must match."""
    for key, value in filters.items():
        if key == "any_of":
            if not any(_matches(metadata, option) for option in value):
                return False
            continue
        path = "spatial_metadata.lga_names" if key == "lga_names" else key
        found: Any = metadata
        for part in path.split("."):
            found = found.get(part) if isinstance(found, dict) else None
        stored = [_lower(v) for v in (found if isinstance(found, list) else [found])]
        wanted = value if isinstance(value, list) else [value]
        if not any(_lower(v) in stored for v in wanted):
            return False
    return True


def filter_by_metadata(documents: list[dict], filters: dict) -> list[dict]:
    """Filters a list of document chunks based on metadata criteria.

    Every filter must match, and capitals don't matter. A list matches if any of its
    values does. Dots reach into nested metadata.

    :param documents: List of document chunks, each chunk is a dict with 'metadata' key
    :param filters: Dictionary with metadata keys and expected values
                    Example: {"jurisdiction": "state", "region": "South Australia"}
                    "lga_names" matches the document's councils. "any_of" is a list of
                    filters of which at least one must match
    :return: Filtered list of document chunks
    """
    return [doc for doc in documents if _matches(doc.get("metadata") or {}, filters)]


# Example usage
if __name__ == "__main__":
    documents = [
        {
            "content": "Doc1 text",
            "metadata": {
                "jurisdiction": "state",
                "region": "SA",
                "topic": "biodiversity",
            },
        },
        {
            "content": "Doc2 text",
            "metadata": {
                "jurisdiction": "federal",
                "region": "Australia",
                "topic": "emissions",
            },
        },
        {
            "content": "Doc3 text",
            "metadata": {"jurisdiction": "state", "region": "NSW", "topic": "planning"},
        },
    ]

    filters = {"jurisdiction": "state"}
    filtered = filter_by_metadata(documents, filters)
    print("Filtered Docs:")
    for doc in filtered:
        print(doc["metadata"])
