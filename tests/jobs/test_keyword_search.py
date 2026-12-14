"""Keyword pack matching on the intelligence one-off."""

from __future__ import annotations

import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

from jobs.keyword_search import (
    MATCH_CONTEXT,
    MATCH_EXACT,
    MATCH_FUZZY,
    match_transcript_with_pack,
    pages_text,
    search_meeting_keywords,
)


def test_match_exact_and_fuzzy_from_pack_needles() -> None:
    pack = {
        "phrases": [
            {
                "phrase": "HVAC replacement",
                "phrase_key": "hvac replacement",
                "exact": ["hvac replacement"],
                "fuzzy": ["replacement of the hvac"],
                "context": [],
            },
            {
                "phrase": "bridge",
                "phrase_key": "bridge",
                "exact": ["bridge"],
                "fuzzy": ["bridges"],
                "context": [],
            },
        ],
        "cues": ["rfp", "bid"],
    }
    text = (
        "Director Chen: replacement of the HVAC units is funded "
        "after the bridge vote."
    )
    hits = match_transcript_with_pack(text, pack, pages=[(3, text)])
    by_key = {h["phrase_key"]: h for h in hits}
    assert by_key["hvac replacement"]["match_kind"] == MATCH_FUZZY
    assert by_key["bridge"]["match_kind"] == MATCH_EXACT
    assert by_key["bridge"]["page_number"] == 3
    assert by_key["hvac replacement"]["speaker"] == "Director Chen"


def test_match_context_uses_cues_near_phrase_token() -> None:
    pack = {
        "phrases": [
            {
                "phrase": "water main",
                "phrase_key": "water main",
                "exact": ["water main"],
                "fuzzy": [],
                "context": [],
            }
        ],
        "cues": ["rfp", "bid"],
    }
    # exact needle absent; token "water" near cue "rfp"
    text = "Staff will issue an RFP for the water line downtown next quarter."
    hits = match_transcript_with_pack(text, pack)
    # "water" is a token of "water main"; cue rfp within 90 chars → context
    assert len(hits) == 1
    assert hits[0]["match_kind"] == MATCH_CONTEXT


def test_search_meeting_keywords_swallows_fetch_errors(monkeypatch) -> None:
    def boom(**kwargs):
        raise RuntimeError("pack down")

    monkeypatch.setattr("jobs.keyword_search.fetch_keyword_pack", boom)
    result = search_meeting_keywords(
        [(1, "The bridge replacement")],
        keywords_url="https://example.test/v1/workers/watch-keywords",
        token="tok",
        worker_id="w1",
    )
    assert result["keyword_matches"] == []
    assert "pack down" in result["keyword_error"]


def test_search_meeting_keywords_empty_pack(monkeypatch) -> None:
    monkeypatch.setattr(
        "jobs.keyword_search.fetch_keyword_pack",
        lambda **kwargs: {"phrases": [], "cues": ["rfp"]},
    )
    result = search_meeting_keywords(
        [(1, "RFP for HVAC replacement")],
        keywords_url="https://example.test/v1/workers/watch-keywords",
        token="tok",
        worker_id="w1",
    )
    assert result == {"keyword_matches": [], "keyword_error": ""}


def test_pages_text_joins_all_pages() -> None:
    assert pages_text([(1, "Hello"), (2, "  world  ")]) == "Hello world"
