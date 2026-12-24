"""Intelligence job posts keyword_matches and skips them on passages_only."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

from jobs import transcript as transcript_job


def test_keywords_url_falls_back_from_intelligence_url() -> None:
    assert (
        transcript_job._keywords_url(
            {},
            intelligence_url="https://cmd.example/v1/workers/intelligence",
        )
        == "https://cmd.example/v1/workers/watch-keywords"
    )
    assert (
        transcript_job._keywords_url(
            {"keywords_url": "https://cmd.example/v1/workers/watch-keywords"},
            intelligence_url="",
        )
        == "https://cmd.example/v1/workers/watch-keywords"
    )


def test_post_derived_intelligence_includes_keyword_matches(monkeypatch) -> None:
    posted: list[dict[str, Any]] = []

    monkeypatch.setattr(
        "jobs.intelligence_extract.download_transcript_pages",
        lambda url: [(1, "Director Chen: HVAC replacement RFP next quarter.")],
    )
    monkeypatch.setattr(
        "jobs.intelligence_extract.extract_intelligence",
        lambda **kwargs: {
            "provider": "openai",
            "model": "test",
            "summary": {"headline": "h", "summary_text": "s", "key_points": []},
            "events": [],
        },
    )
    monkeypatch.setattr(
        "jobs.intelligence_extract.normalize_llm_configs",
        lambda llm, env=None: [{"provider": "openai", "api_key": "k", "model": "m"}],
    )
    monkeypatch.setattr(
        "jobs.keyword_search.search_meeting_keywords",
        lambda pages, **kwargs: {
            "keyword_matches": [
                {
                    "phrase": "HVAC replacement",
                    "phrase_key": "hvac replacement",
                    "match_kind": "exact",
                    "excerpt": "HVAC replacement RFP",
                    "page_number": 1,
                    "speaker": "Director Chen",
                }
            ],
            "keyword_error": "",
        },
    )

    def capture_post(**kwargs):
        posted.append(kwargs.get("payload") or {})

    monkeypatch.setattr("jobs.intelligence_extract.post_intelligence", capture_post)

    result = transcript_job._post_derived_intelligence(
        {
            "meeting_id": "meet-1",
            "title": "Council",
            "location_name": "Austin, TX",
            "scheduled_at": "2026-12-02",
            "intelligence_url": "https://cmd.example/v1/workers/intelligence",
            "keywords_url": "https://cmd.example/v1/workers/watch-keywords",
            "include_passages": False,
            "passages_only": False,
            "llm": [{"provider": "openai", "api_key": "k", "model": "m"}],
        },
        {"WORKER_SHARED_TOKEN": "tok", "OPENAI_API_KEY": "k"},
        worker_id="w1",
        video_id="vid",
        transcript_url="https://r2.example/t.pdf",
    )
    assert result["intelligence"] == "posted"
    assert result["intelligence_keyword_hits"] == 1
    # generating + final
    final = posted[-1]
    assert final["chunks"] == []
    assert final["keyword_matches"][0]["phrase"] == "HVAC replacement"
    assert final["keyword_error"] == ""


def test_passages_only_skips_keyword_search(monkeypatch) -> None:
    posted: list[dict[str, Any]] = []
    searched = {"called": False}

    monkeypatch.setattr(
        "jobs.intelligence_extract.download_transcript_pages",
        lambda url: [(1, "Oak Street water main.")],
    )
    monkeypatch.setattr(
        "jobs.intelligence_extract.embed_passages",
        lambda passages, api_key: [{"chunk_index": 0, "page_number": 1, "content": "x", "embedding": [0.1]}],
    )
    monkeypatch.setattr(
        "jobs.intelligence_extract.split_passages",
        lambda pages: [{"chunk_index": 0, "page_number": 1, "content": "x"}],
    )
    monkeypatch.setattr(
        "jobs.intelligence_extract.normalize_llm_configs",
        lambda llm, env=None: [{"provider": "openai", "api_key": "k", "model": "m"}],
    )

    def mark_search(*args, **kwargs):
        searched["called"] = True
        return {"keyword_matches": [], "keyword_error": ""}

    monkeypatch.setattr("jobs.keyword_search.search_meeting_keywords", mark_search)
    monkeypatch.setattr(
        "jobs.intelligence_extract.post_intelligence",
        lambda **kwargs: posted.append(kwargs.get("payload") or {}),
    )
    monkeypatch.setattr(
        "jobs.archive_pack.publish_meeting_pack",
        lambda **kwargs: {
            "ok": True,
            "reused": False,
            "pack_key": "archive/days/2026-12-02/pack-1-abc.sqlite.zst",
            "generation": 1,
            "meeting_chunk_count": 1,
            "content_hash": "hash",
            "bytes": 12,
            "meeting_count": 1,
            "chunk_count": 1,
            "packed_meetings": 1,
            "held_out": 0,
        },
    )

    result = transcript_job._post_derived_intelligence(
        {
            "meeting_id": "meet-1",
            "scheduled_at": "2026-12-02",
            "intelligence_url": "https://cmd.example/v1/workers/intelligence",
            "keywords_url": "https://cmd.example/v1/workers/watch-keywords",
            "include_passages": True,
            "passages_only": True,
        },
        {"WORKER_SHARED_TOKEN": "tok", "OPENAI_API_KEY": "k"},
        worker_id="w1",
        video_id="vid",
        transcript_url="https://r2.example/t.pdf",
    )
    assert result["intelligence"] == "posted"
    assert searched["called"] is False
    assert "keyword_matches" not in posted[-1]
    assert posted[-1]["chunks"] == []
    assert posted[-1]["pack_published"] is True
    assert posted[-1]["pack_key"].endswith(".sqlite.zst")


def test_matching_archive_hash_skips_embedding(monkeypatch) -> None:
    posted: list[dict[str, Any]] = []
    embedded = {"called": False}
    passages = [{"chunk_index": 0, "page_number": 1, "content": "x"}]
    packed = transcript_job._passages_hash(passages)

    monkeypatch.setattr(
        "jobs.intelligence_extract.download_transcript_pages",
        lambda url: [(1, "Oak Street water main.")],
    )

    def mark_embed(passages, api_key):
        embedded["called"] = True
        return passages

    monkeypatch.setattr("jobs.intelligence_extract.embed_passages", mark_embed)
    monkeypatch.setattr("jobs.intelligence_extract.split_passages", lambda pages: passages)
    monkeypatch.setattr(
        "jobs.intelligence_extract.normalize_llm_configs",
        lambda llm, env=None: [{"provider": "openai", "api_key": "k", "model": "m"}],
    )
    monkeypatch.setattr(
        "jobs.intelligence_extract.post_intelligence",
        lambda **kwargs: posted.append(kwargs.get("payload") or {}),
    )
    published = {"called": False}

    def mark_publish(**kwargs):
        published["called"] = True
        return {"ok": True}

    monkeypatch.setattr("jobs.archive_pack.publish_meeting_pack", mark_publish)

    result = transcript_job._post_derived_intelligence(
        {
            "meeting_id": "meet-1",
            "scheduled_at": "2026-12-02",
            "intelligence_url": "https://cmd.example/v1/workers/intelligence",
            "include_passages": True,
            "passages_only": True,
            "packed_content_hash": packed,
        },
        {"WORKER_SHARED_TOKEN": "tok", "OPENAI_API_KEY": "k"},
        worker_id="w1",
        video_id="vid",
        transcript_url="https://r2.example/t.pdf",
    )

    assert result["intelligence"] == "posted"
    assert embedded["called"] is False
    assert posted[-1]["passages_unchanged"] is True
    assert posted[-1]["chunks"] == []
    assert posted[-1]["content_hash"] == packed
    assert published["called"] is False
