"""A failed YouTube scrape must carry the readable cause in `error`."""

from __future__ import annotations

import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

from jobs.runner import _run_scrape


def _stub_scrape(monkeypatch, result: dict) -> None:
    def _run(coro):
        coro.close()
        return result

    monkeypatch.setattr("jobs.runner.asyncio.run", _run)


def test_youtube_fetch_failure_sets_top_level_error(monkeypatch):
    _stub_scrape(
        monkeypatch,
        {
            "meetings": [],
            "meta": {
                "youtube_fetch_ok": False,
                "youtube_error": "ytInitialData missing or unreadable",
                "youtube_fetch_error": "ytInitialData missing or unreadable",
            },
        },
    )
    body = _run_scrape(
        {
            "job_id": "job_abc",
            "source_id": "austin-tx",
            "scrape_request": {"schedule_type": "youtube_table"},
        },
        "scrape-worker-1",
    )
    assert body["ok"] is False
    assert body["error"] == "ytInitialData missing or unreadable"
    assert body["meta"]["youtube_error"] == "ytInitialData missing or unreadable"


def test_successful_scrape_omits_error(monkeypatch):
    _stub_scrape(
        monkeypatch,
        {
            "meetings": [{"Meeting name": "Council"}],
            "meta": {"youtube_fetch_ok": True},
        },
    )
    body = _run_scrape(
        {
            "job_id": "job_ok",
            "source_id": "austin-tx",
            "scrape_request": {"schedule_type": "youtube_table"},
        },
        "scrape-worker-1",
    )
    assert body["ok"] is True
    assert "error" not in body
