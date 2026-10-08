"""The sample corpus and what 智能梳理 must get out of it.

This is the test that keeps `samples/README.md` honest. The corpus exists so the analysis and the
knowledge tree can be *seen* working, and a documented expectation that nothing verifies rots within
one refactor - so every claim in that README about an extracted value is asserted here.

Run it against the real corpus files, not fixtures: the point is that the documents a user imports
to try the feature are the ones under test.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "knowledge_base"))

from knowledge_base.analyze import extract_facets  # noqa: E402

CORPUS = ROOT / "samples" / "docs"

RELEASE = "release-notes-v1.2.0.md"
MEETING = "meeting-2026-10-08-review.md"
NETWORK = "网络变更-2026-10-11.md"


def facets_of(name: str) -> dict[str, set[str]]:
    text = (CORPUS / name).read_text(encoding="utf-8")
    by_dimension: dict[str, set[str]] = {}
    for facet in extract_facets(text):
        by_dimension.setdefault(facet.dimension, set()).add(facet.value)
    return by_dimension


def test_the_corpus_is_present() -> None:
    """The feature is verified against these files, so they must be in the repository."""
    assert CORPUS.is_dir(), f"missing sample corpus: {CORPUS}"
    for name in (RELEASE, MEETING, NETWORK):
        assert (CORPUS / name).exists(), f"missing sample document: {name}"
    assert (ROOT / "samples" / "README.md").exists(), "the corpus needs its expectations written down"


# --------------------------------------------------------------------- dates
# Regression: the date rule used to read "2026-10-08" as "2026-1", because a single-digit month
# won the alternation and the optional day group was then skipped. Every date in every document
# came out truncated.


def test_dates_are_extracted_in_full() -> None:
    release = facets_of(RELEASE)
    assert "2026-10-08" in release["date"], release["date"]
    assert not any(value in {"2026-1", "2026-10", "2019-03-1"} for value in release["date"]), (
        f"a truncated date survived: {sorted(release['date'])}"
    )


def test_every_meeting_date_is_complete() -> None:
    """The meeting document is full of dates; all of them must keep their day."""
    meeting = facets_of(MEETING)
    dates = meeting["date"]
    assert "2026-10-08" in dates, dates
    assert "2026-10-22" in dates, dates
    for value in dates:
        assert len(value) >= 8, f"truncated date {value!r}"


def test_a_day_prefixed_change_number_is_a_known_false_positive() -> None:
    """Documented limitation, not a silent one.

    "CHG-2026-0417" contains "2026-04", and the date rule (correctly, by its own grammar) reads that
    as April 2026. A change number is not a date. This is pinned so the behaviour cannot change
    unnoticed, and so the README can be honest about it.
    """
    network = facets_of(NETWORK)
    assert "2026-04" in network["date"], (
        "if this false positive is ever fixed, update samples/README.md and this test together"
    )


# --------------------------------------------------------------------- the rest


def test_release_note_dimensions() -> None:
    release = facets_of(RELEASE)

    assert {"6.3%", "11%", "7.8%"} <= release["percent"], release["percent"]
    assert {"66.4 MB", "61.6 MB", "90.9 MB", "4 MB"} <= release["size"], release["size"]
    assert {"TODO", "FIXME", "WARNING"} <= release["marker"], release["marker"]
    assert "zhang.wei@example.com" in release["email"]
    assert "192.168.10.20" in release["ip"]
    assert any("#412" in value for value in release["issue"]), release["issue"]
    assert any("STYTY/effect-tools" in value for value in release["url"]), release["url"]
    assert "v1.2.0" in release["version"], release["version"]
    assert "chunk_facets" in release["identifier"], release["identifier"]


def test_meeting_dimensions() -> None:
    meeting = facets_of(MEETING)

    assert "li.na@example.com" in meeting["email"]
    assert {"TODO", "NOTE"} <= meeting["marker"], meeting["marker"]
    assert any("catalog.py" in value for value in meeting["path"]), meeting["path"]
    assert any("example.com/meeting" in value for value in meeting["url"]), meeting["url"]


def test_the_meeting_document_really_has_no_percentage() -> None:
    """A dimension being absent is a correct result, not a failure.

    The README uses this document to show that "no percentage" does not mean "extraction broke", so
    the absence is asserted rather than assumed.
    """
    meeting = facets_of(MEETING)
    assert "percent" not in meeting, meeting.get("percent")


def test_network_change_dimensions() -> None:
    network = facets_of(NETWORK)

    assert {"10.20.0.11", "10.20.0.12"} <= network["ip"], network["ip"]
    assert {"v7.1.4", "v7.1.9"} <= network["version"], network["version"]
    assert "12 MB" in network["size"], network["size"]
    assert "8%" in network["percent"], network["percent"]
    assert "2026-10-11" in network["date"], network["date"]
    assert any("rollback.ps1" in value for value in network["path"]), network["path"]
    assert "WARNING" in network["marker"], network["marker"]


def test_every_document_yields_something_worth_showing() -> None:
    """The corpus is for demonstrating the feature: an empty result would defeat the purpose."""
    for name in (RELEASE, MEETING, NETWORK):
        by_dimension = facets_of(name)
        assert sum(len(values) for values in by_dimension.values()) >= 5, (name, by_dimension)
        assert len(by_dimension) >= 3, (name, sorted(by_dimension))


@pytest.mark.parametrize("name", [RELEASE, MEETING, NETWORK])
def test_no_facet_value_is_blank(name: str) -> None:
    """A blank value would render as an empty row in the knowledge tree."""
    for dimension, values in facets_of(name).items():
        for value in values:
            assert value.strip(), f"{name}: {dimension} produced a blank value"
