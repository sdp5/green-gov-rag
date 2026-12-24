"""Tests for how a clause is written in a citation and its link."""

from __future__ import annotations

import pytest

from green_gov_rag.api.utils.citation_formatter import CitationFormatter


@pytest.mark.parametrize(
    ("clause", "text", "anchor"),
    [
        ("s.3.2.1", "Section 3.2.1", "section-3-2-1"),
        ("part.IV", "part.IV", "part-iv"),
        ("sch.1 cl.5", "sch.1 cl.5", "sch-1-cl-5"),
    ],
)
def test_clause_in_a_citation(clause, text, anchor):
    """Only "s." means section, and a link can't have a space."""
    citation = CitationFormatter.format_citation("Trees Act", clause_reference=clause)
    assert citation == f"Trees Act, {text}"
    assert CitationFormatter.extract_section_id([], clause) == anchor
