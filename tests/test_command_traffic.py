"""Heartbeat coalescing and single-flight Command result relays."""

from __future__ import annotations

import asyncio
import sys
from collections import deque
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[1] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

import main
from dispatch.pool import LOAD_TYPE_SCRAPE, LOAD_TYPE_STREAM_STATUS, QueuedJob, pool


def _reset_worker_state() -> None:
    main._pending_relays = deque()
    main._coordinator_online = True
    main._heartbeat_gate_lock = None
    main._heartbeat_in_flight = False
    main._heartbeat_dirty = False
    main._heartbeat_reason = "heartbeat"
    main._heartbeat_waiters = []
    main._relay_locks = {}
    main._relay_tasks = set()
    main._terminal_relayed = set()
    if main._relay_flush_task is not None and not main._relay_flush_task.done():
        main._relay_flush_task.cancel()
    main._relay_flush_task = None
    main._relay_flush_delay = 5.0
    pool.running.clear()
    for queue in pool.queues.values():
        queue.clear()
    pool.queued_ids.clear()


def test_overlapping_heartbeats_coalesce(monkeypatch) -> None:
    _reset_worker_state()
    posts: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_send(reason: str) -> None:
        posts.append(reason)
        started.set()
        await release.wait()

    monkeypatch.setattr(main, "_send_heartbeat", fake_send)

    async def _run() -> None:
        first = asyncio.create_task(main._notify_load(reason="heartbeat"))
        await started.wait()
        second = asyncio.create_task(main._notify_load(reason="idle"))
        third = asyncio.create_task(main._notify_load(reason="idle"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second, third)

    asyncio.run(_run())
    assert posts == ["heartbeat", "idle"]


def test_accept_command_does_not_heartbeat(monkeypatch) -> None:
    _reset_worker_state()
    notified = {"count": 0}

    async def fake_enqueue(job):
        return {"ok": True, "accepted": True, "job_id": job.job_id}

    def fake_notify(*, reason: str = "heartbeat") -> None:
        notified["count"] += 1

    monkeypatch.setattr(main, "enqueue_and_drain", fake_enqueue)
    monkeypatch.setattr(main, "_request_heartbeat", fake_notify)
    monkeypatch.setattr(main, "_notify_load", fake_notify)

    async def _run() -> dict:
        return await main.command_scrape(
            main.ScrapeCommand(
                job_id="job_accept",
                source_id="austin-tx",
                scrape_request={"url": "https://example.test"},
            ),
            None,
        )

    result = asyncio.run(_run())
    assert result["accepted"] is True
    assert notified["count"] == 0


def test_finish_still_requests_heartbeat(monkeypatch) -> None:
    _reset_worker_state()
    reasons: list[str] = []

    def fake_request(*, reason: str) -> None:
        reasons.append(reason)

    monkeypatch.setattr(main, "_request_heartbeat", fake_request)
    monkeypatch.setattr(main, "_schedule_relay", lambda *args, **kwargs: None)

    pool.mark_running(
        QueuedJob(job_id="job_done", load_type=LOAD_TYPE_SCRAPE, payload={})
    )

    async def _run() -> dict:
        return await main.internal_job_result(
            "job_done",
            {
                "ok": True,
                "load_type": "scrape",
                "job_id": "job_done",
                "terminal": True,
            },
            None,
        )

    result = asyncio.run(_run())
    assert result["ok"] is True
    assert result["queued"] is True
    assert reasons == ["idle"]
    assert "job_done" not in pool.running


def test_overlapping_result_callbacks_post_once(monkeypatch) -> None:
    _reset_worker_state()
    posts: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_post(path: str, body: dict, *, attempts: int = 1) -> str:
        posts.append(path)
        started.set()
        await release.wait()
        return "ok"

    monkeypatch.setattr(main, "_post_coordinator", fake_post)
    body = {
        "ok": True,
        "load_type": "scrape",
        "job_id": "job_dup",
        "terminal": True,
        "meetings": [],
    }

    async def _run() -> None:
        first = asyncio.create_task(
            main._relay_to_coordinator("job_dup", body, fail=False)
        )
        await started.wait()
        second = asyncio.create_task(
            main._relay_to_coordinator("job_dup", body, fail=False)
        )
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, second)
        assert results == [True, True]

    asyncio.run(_run())
    assert posts == ["/v1/workers/jobs/job_dup/result"]


def test_command_503_buffers_without_stacking(monkeypatch) -> None:
    _reset_worker_state()
    posts = {"count": 0}

    async def fake_post(path: str, body: dict, *, attempts: int = 1) -> str:
        posts["count"] += 1
        assert attempts == 1
        return "retry"

    monkeypatch.setattr(main, "_post_coordinator", fake_post)
    monkeypatch.setattr(main, "_schedule_relay_flush", lambda: None)
    body = {
        "ok": True,
        "load_type": "scrape",
        "job_id": "job_503",
        "terminal": True,
    }

    async def _run() -> None:
        first = await main._relay_to_coordinator("job_503", body, fail=False)
        second = await main._relay_to_coordinator("job_503", body, fail=False)
        assert first is False
        assert second is False

    asyncio.run(_run())
    assert posts["count"] == 1
    assert len(main._pending_relays) == 1
    assert main._pending_relays[0][0] == "/v1/workers/jobs/job_503/result"


def test_stream_status_polls_still_relay_each_update(monkeypatch) -> None:
    _reset_worker_state()
    posts: list[str] = []

    async def fake_post(path: str, body: dict, *, attempts: int = 1) -> str:
        posts.append(str(body.get("status")))
        return "ok"

    monkeypatch.setattr(main, "_post_coordinator", fake_post)
    pool.mark_running(
        QueuedJob(job_id="mon_1", load_type=LOAD_TYPE_STREAM_STATUS, payload={})
    )

    async def _run() -> None:
        await main._relay_to_coordinator(
            "mon_1",
            {
                "ok": True,
                "load_type": "stream_status",
                "status": "live",
                "terminal": False,
            },
            fail=False,
        )
        await main._relay_to_coordinator(
            "mon_1",
            {
                "ok": True,
                "load_type": "stream_status",
                "status": "upcoming",
                "terminal": False,
            },
            fail=False,
        )

    asyncio.run(_run())
    assert posts == ["live", "upcoming"]


def test_flush_retries_buffered_503(monkeypatch) -> None:
    _reset_worker_state()
    outcomes = ["retry", "ok"]

    async def fake_post(path: str, body: dict, *, attempts: int = 1) -> str:
        return outcomes.pop(0)

    monkeypatch.setattr(main, "_post_coordinator", fake_post)
    monkeypatch.setattr(main, "_schedule_relay_flush", lambda: None)

    async def _run() -> None:
        await main._relay_to_coordinator(
            "job_flush",
            {"ok": True, "load_type": "scrape", "terminal": True},
            fail=False,
        )
        assert len(main._pending_relays) == 1
        await main._flush_pending_relays()

    asyncio.run(_run())
    assert list(main._pending_relays) == []
    assert "job_flush" in main._terminal_relayed


def test_coordinator_timeout_default_under_heroku_cutoff(monkeypatch) -> None:
    monkeypatch.delenv("COORDINATOR_TIMEOUT_SECONDS", raising=False)
    assert main._coordinator_timeout() == 25.0
