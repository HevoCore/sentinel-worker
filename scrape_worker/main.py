"""Sentinel scrape worker middleman: accept commands, dispatch one-offs/threads, relay results."""

from __future__ import annotations

import os
import httpx
import asyncio
import hashlib
import logging
import secrets
from pathlib import Path
from collections import deque
from dotenv import load_dotenv
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncIterator, Literal
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

from dispatch.pool import (
    LOAD_TYPE_SCRAPE,
    LOAD_TYPE_STREAM_STATUS,
    LOAD_TYPE_INTELLIGENCE,
    LOAD_TYPE_TRANSCRIPT,
    QueuedJob,
    pool,
)
from dispatch.lifecycle import clear_shutdown, request_shutdown, terminate_children
from dispatch.spawner import (
    enqueue_and_drain,
    release_and_drain,
    shutdown_dispatch,
    use_heroku,
)
from embedding_limit import acquire_gemini_slot
from log_buffer import (
    DOWNLOAD_DAYS,
    current_file_size,
    export_logs_text,
    install_log_buffer,
    query_logs,
    stats as log_buffer_stats,
    wait_for_entries_after,
)
from scraper_bridge import scraper_mode

__version__ = "2.0.0"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
install_log_buffer()
log = logging.getLogger("scrape_worker")

_allowed_sources: list[str] = ["*"]
_heartbeat_task: asyncio.Task | None = None
# Results Command could not receive yet, retried on the heartbeat tick.
_pending_relays: deque[tuple[str, dict[str, Any]]] = deque()
_coordinator_online = True
# One heartbeat POST at a time; extra requests coalesce into one follow-up.
_heartbeat_gate_lock: asyncio.Lock | None = None
_heartbeat_in_flight = False
_heartbeat_dirty = False
_heartbeat_reason = "heartbeat"
_heartbeat_waiters: list[asyncio.Future[None]] = []
# One Command result/fail relay per job at a time.
_relay_locks: dict[str, asyncio.Lock] = {}
_relay_tasks: set[asyncio.Task[Any]] = set()
_terminal_relayed: set[str] = set()
_relay_flush_task: asyncio.Task | None = None
_relay_flush_delay = 5.0


def _worker_id() -> str:
    return (os.environ.get("WORKER_ID") or "scrape-worker-1").strip()


def _worker_token() -> str:
    return (
        os.environ.get("WORKER_SHARED_TOKEN") or os.environ.get("WORKER_TOKEN") or ""
    ).strip()


def _coordinator_url() -> str:
    return (os.environ.get("COORDINATOR_URL") or "").rstrip("/")


def _public_base_url() -> str:
    return (
        os.environ.get("WORKER_PUBLIC_URL") or os.environ.get("PUBLIC_BASE_URL") or ""
    ).rstrip("/")


def _internal_token() -> str:
    return (
        os.environ.get("INTERNAL_CALLBACK_TOKEN")
        or os.environ.get("WORKER_SHARED_TOKEN")
        or os.environ.get("WORKER_TOKEN")
        or "dev-internal"
    ).strip()


def _shutdown_grace() -> float:
    try:
        return max(0.0, float(os.environ.get("SHUTDOWN_GRACE_SECONDS") or "5"))
    except ValueError:
        return 5.0


def _worker_capacity() -> int:
    # Prefer explicit HEROKU_ONEOFF_LIMIT; fall back to WORKER_CAPACITY; default 50.
    for key in ("HEROKU_ONEOFF_LIMIT", "WORKER_CAPACITY"):
        raw = (os.environ.get(key) or "").strip()
        if raw:
            try:
                return max(1, int(raw))
            except ValueError:
                pass
    return 50


def _admin_token() -> str:
    """Token for the browser log viewer (defaults to WORKER_SHARED_TOKEN)."""
    return (
        os.environ.get("ADMIN_TOKEN")
        or os.environ.get("WORKER_SHARED_TOKEN")
        or os.environ.get("WORKER_TOKEN")
        or ""
    ).strip()


def _token_matches(provided: str | None, expected: str) -> bool:
    if not expected or not provided:
        return False
    try:
        return secrets.compare_digest(provided.strip(), expected)
    except (TypeError, ValueError):
        return False


def require_admin_token(
    request: Request,
    token: Annotated[str | None, Query()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """Accept admin token via ?token= or Authorization: Bearer."""
    expected = _admin_token()
    if not expected:
        raise HTTPException(503, "ADMIN_TOKEN / WORKER_SHARED_TOKEN not configured")
    bearer = None
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization.split(" ", 1)[1].strip()
    # Prefer query token for browser pages, then Bearer.
    candidates = [token, bearer, request.cookies.get("worker_admin_token")]
    for candidate in candidates:
        if _token_matches(candidate, expected):
            return expected
    raise HTTPException(401, "Invalid or missing admin token")


def require_worker_auth(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = _worker_token()
    if not expected:
        raise HTTPException(503, "WORKER_SHARED_TOKEN not configured")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Bearer token required")
    token = authorization.split(" ", 1)[1].strip()
    if not secrets.compare_digest(token, expected):
        raise HTTPException(401, "Invalid token")


def require_internal_auth(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = _internal_token()
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Bearer token required")
    token = authorization.split(" ", 1)[1].strip()
    if not secrets.compare_digest(token, expected):
        raise HTTPException(401, "Invalid internal token")


class CommandSourcesIn(BaseModel):
    source_ids: list[str] = Field(default_factory=lambda: ["*"])


class ScrapeCommand(BaseModel):
    job_id: str
    source_id: str
    scrape_request: dict[str, Any]
    callback_url: str | None = None


class StreamStatusCommand(BaseModel):
    job_id: str
    meeting_id: str
    channel_url: str
    video_id: str | None = None
    video_url: str | None = None
    timezone: str = "America/New_York"
    callback_url: str | None = None
    poll_interval_seconds: int = 60
    max_duration_seconds: int = 28800


class TranscriptCommand(BaseModel):
    job_id: str | None = None
    meeting_id: str | None = None
    video_id: str | None = None
    video_url: str | None = None
    title: str | None = None
    source_id: str | None = None
    language: str = "en"
    timezone: str = "America/New_York"
    callback_url: str
    fail_url: str

    def pool_job_id(self) -> str:
        if self.job_id:
            return self.job_id
        identity = self.meeting_id or self.video_id
        if not identity and self.video_url:
            identity = hashlib.sha256(self.video_url.encode("utf-8")).hexdigest()[:20]
        if not identity:
            raise ValueError("meeting_id, video_id, video_url, or job_id is required")
        return f"transcript:{identity}"


class LLMRuntimeConfig(BaseModel):
    """Provider runtime pushed by Command for signal/event extraction."""

    role: str = "primary"
    provider: str = "openai"
    model: str = ""
    base_url: str | None = None
    api_key: str = ""
    timeout: float = 90.0
    max_tokens: int = 2000
    temperature: float = 0.2
    reasoning_effort: str = ""
    verifier_model: str = ""


class IntelligenceCommand(BaseModel):
    """Download a transcript that is already in R2 and post derived rows."""

    job_id: str | None = None
    meeting_id: str
    transcript_url: str
    title: str | None = None
    location_name: str | None = None
    scheduled_at: str | None = None
    video_id: str | None = None
    intelligence_url: str
    keywords_url: str | None = None
    include_passages: bool = False
    passages_only: bool = False
    packed_content_hash: str = ""
    embedding_runtimes: list[dict[str, Any]] = []
    llm: list[LLMRuntimeConfig] = []
    signal_prompt: str | None = None
    meeting_metadata: dict[str, Any] | None = None

    def pool_job_id(self) -> str:
        if self.passages_only:
            return self.job_id or f"passages:{self.meeting_id}"
        return self.job_id or f"intelligence:{self.meeting_id}"


class CancelCommand(BaseModel):
    job_id: str


def _source_allowed(source_id: str) -> bool:
    if "*" in _allowed_sources:
        return True
    return source_id in _allowed_sources


def _load_snapshot() -> dict[str, Any]:
    snap = pool.snapshot()
    # Keep pool max in sync with env capacity.
    snap["capacity"] = _worker_capacity()
    snap["oneoff_limit"] = pool.max_oneoff
    return snap


def _coordinator_timeout() -> float:
    try:
        return max(1.0, float(os.environ.get("COORDINATOR_TIMEOUT_SECONDS") or "25"))
    except ValueError:
        return 25.0


def _pending_relay_max() -> int:
    try:
        return max(0, int(os.environ.get("COORDINATOR_PENDING_MAX") or "500"))
    except ValueError:
        return 500


def _heartbeat_lock() -> asyncio.Lock:
    global _heartbeat_gate_lock
    if _heartbeat_gate_lock is None:
        _heartbeat_gate_lock = asyncio.Lock()
    return _heartbeat_gate_lock


def _relay_lock(job_id: str) -> asyncio.Lock:
    lock = _relay_locks.get(job_id)
    if lock is None:
        lock = asyncio.Lock()
        _relay_locks[job_id] = lock
    return lock


def _reason_rank(reason: str) -> int:
    return {"heartbeat": 0, "job_finished": 1, "idle": 2}.get(reason, 0)


def _job_id_from_relay_path(path: str) -> str:
    parts = path.strip("/").split("/")
    # /v1/workers/jobs/{job_id}/result|fail
    if len(parts) >= 5 and parts[0] == "v1" and parts[2] == "jobs":
        return parts[3]
    return path


# Outcome of a coordinator POST: ok | permanent client error | transient failure.
PostOutcome = Literal["ok", "gone", "retry"]


async def _post_coordinator(
    path: str,
    body: dict[str, Any],
    *,
    attempts: int = 1,
) -> PostOutcome:
    """POST to Command. Never raises.

    - ``ok``: 2xx/3xx
    - ``gone``: 4xx (Command rejected; do not buffer/retry — e.g. 409 job not active)
    - ``retry``: 5xx / network after attempts exhausted
    """
    base = _coordinator_url()
    if not base:
        log.warning("COORDINATOR_URL unset; skip callback %s", path)
        return "retry"
    headers = {
        "Authorization": f"Bearer {_worker_token()}",
        "X-Worker-Id": _worker_id(),
        "Content-Type": "application/json",
    }
    delay = 5.0
    timeout = _coordinator_timeout()
    for attempt in range(1, attempts + 1):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(f"{base}{path}", json=body, headers=headers)
            if resp.status_code < 400:
                return "ok"
            if resp.status_code < 500:
                log.error(
                    "Coordinator %s → %s %s (not retrying)",
                    path,
                    resp.status_code,
                    resp.text[:400],
                )
                return "gone"
            log.warning(
                "Coordinator %s → %s (attempt %s/%s)",
                path,
                resp.status_code,
                attempt,
                attempts,
            )
        except Exception as exc:
            log.warning(
                "Coordinator %s unreachable (attempt %s/%s): %s",
                path,
                attempt,
                attempts,
                exc,
            )
        if attempt < attempts:
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)
    return "retry"


async def _send_heartbeat(reason: str) -> None:
    global _coordinator_online
    snap = _load_snapshot()
    if reason == "idle" and snap["load"] > 0:
        reason = "job_finished"
    outcome = await _post_coordinator(
        "/v1/workers/heartbeat",
        {
            "worker_id": _worker_id(),
            "reason": reason,
            **snap,
        },
    )
    if outcome == "ok":
        # Command may have forgotten us while it was down (restart / empty state).
        if not _coordinator_online:
            log.info("Coordinator reachable again; re-registering and flushing relays")
            _coordinator_online = True
            await _register_with_coordinator()
            await _flush_pending_relays()
        log.info(
            "Load notify reason=%s load=%s by_type=%s queued=%s",
            reason,
            snap["load"],
            snap["load_by_type"],
            snap["queued_by_type"],
        )
    else:
        if _coordinator_online:
            log.error("Coordinator unreachable; worker keeps queueing and running jobs")
        _coordinator_online = False


def _finish_heartbeat_waiters() -> None:
    waiters = list(_heartbeat_waiters)
    _heartbeat_waiters.clear()
    for waiter in waiters:
        if not waiter.done():
            waiter.set_result(None)


async def _run_heartbeat_gate() -> None:
    global _heartbeat_in_flight, _heartbeat_dirty, _heartbeat_reason
    try:
        while True:
            async with _heartbeat_lock():
                reason = _heartbeat_reason
                _heartbeat_dirty = False
            await _send_heartbeat(reason)
            async with _heartbeat_lock():
                if not _heartbeat_dirty:
                    _heartbeat_in_flight = False
                    _finish_heartbeat_waiters()
                    return
    except Exception:
        log.exception("Heartbeat gate failed")
        async with _heartbeat_lock():
            _heartbeat_in_flight = False
            _finish_heartbeat_waiters()


async def _notify_load(*, reason: str = "heartbeat") -> None:
    """Send a heartbeat, coalescing overlapping requests into one in-flight POST."""
    global _heartbeat_in_flight, _heartbeat_dirty, _heartbeat_reason
    loop = asyncio.get_running_loop()
    waiter: asyncio.Future[None] = loop.create_future()
    start = False
    async with _heartbeat_lock():
        if (not _heartbeat_in_flight) or _reason_rank(reason) >= _reason_rank(
            _heartbeat_reason
        ):
            _heartbeat_reason = reason
        _heartbeat_waiters.append(waiter)
        if _heartbeat_in_flight:
            _heartbeat_dirty = True
        else:
            _heartbeat_in_flight = True
            _heartbeat_dirty = False
            start = True
    if start:
        asyncio.create_task(_run_heartbeat_gate(), name="heartbeat-gate")
    await waiter


async def _heartbeat_loop() -> None:
    interval = int(os.environ.get("WORKER_HEARTBEAT_SECONDS") or "60")
    while True:
        await _notify_load(reason="heartbeat")
        await _flush_pending_relays()
        await asyncio.sleep(interval)


async def _register_with_coordinator() -> None:
    base = _coordinator_url()
    token = _worker_token()
    public = _public_base_url()
    if not base or not token or not public:
        log.info(
            "Skip auto-register (need COORDINATOR_URL, WORKER_SHARED_TOKEN, WORKER_PUBLIC_URL)"
        )
        return
    open_reg = (os.environ.get("WORKER_REGISTRATION_OPEN") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if not open_reg:
        log.info("WORKER_REGISTRATION_OPEN not set; register worker via admin API")
        return
    body = {
        "worker_id": _worker_id(),
        "base_url": public,
        "token": token,
        "capacity": _worker_capacity(),
        "oneoff_limit": _worker_capacity(),
        "allowed_sources": _allowed_sources,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(f"{base}/v1/workers/register", json=body)
            log.info("Self-register → %s %s", resp.status_code, resp.text[:200])
    except Exception as exc:
        # Not fatal: heartbeats keep retrying and re-register once Command answers.
        log.warning("Self-register failed (will retry on heartbeat): %s", exc)


def _buffer_relay(path: str, body: dict[str, Any]) -> None:
    """Keep the latest payload per path so poll retries do not stack."""
    global _pending_relays
    limit = _pending_relay_max()
    if not limit:
        return
    kept: deque[tuple[str, dict[str, Any]]] = deque()
    replaced = False
    for pending_path, pending_body in _pending_relays:
        if pending_path == path:
            kept.append((path, body))
            replaced = True
        else:
            kept.append((pending_path, pending_body))
    if not replaced:
        if len(kept) >= limit:
            dropped_path, _ = kept.popleft()
            log.error("Pending relay buffer full; dropped oldest %s", dropped_path)
        kept.append((path, body))
    _pending_relays = kept
    log.warning("Buffered relay for retry path=%s pending=%s", path, len(_pending_relays))
    _schedule_relay_flush()


def _schedule_relay_flush() -> None:
    """Retry buffered relays with backoff instead of stacking duplicate POSTs."""
    global _relay_flush_task, _relay_flush_delay
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _relay_flush_task is not None and not _relay_flush_task.done():
        return

    delay = _relay_flush_delay

    async def _run() -> None:
        global _relay_flush_task, _relay_flush_delay
        try:
            await asyncio.sleep(delay)
            await _flush_pending_relays()
            if _pending_relays:
                _relay_flush_delay = min(_relay_flush_delay * 2, 60.0)
                _relay_flush_task = None
                _schedule_relay_flush()
            else:
                _relay_flush_delay = 5.0
        finally:
            if _relay_flush_task is asyncio.current_task():
                _relay_flush_task = None

    _relay_flush_task = loop.create_task(_run(), name="relay-flush")


async def _relay_to_coordinator(job_id: str, body: dict[str, Any], *, fail: bool) -> bool:
    """Forward a job result/failure. Buffers only for transient Command outages."""
    path = (
        f"/v1/workers/jobs/{job_id}/fail"
        if fail
        else f"/v1/workers/jobs/{job_id}/result"
    )
    # Strip middleman-only flags before forwarding
    forward = {k: v for k, v in body.items() if k != "terminal"}
    if "worker_id" not in forward:
        forward["worker_id"] = _worker_id()
    terminal = bool(
        fail
        or body.get("terminal")
        or body.get("ok") is False
        or body.get("load_type") == LOAD_TYPE_SCRAPE
    )
    async with _relay_lock(job_id):
        if terminal and job_id in _terminal_relayed:
            return True
        if terminal and any(pending_path == path for pending_path, _ in _pending_relays):
            _buffer_relay(path, forward)
            return False
        # One immediate attempt; 503/timeouts buffer and retry with backoff.
        outcome = await _post_coordinator(path, forward, attempts=1)
        if outcome == "ok":
            if terminal:
                _terminal_relayed.add(job_id)
            return True
        if outcome == "gone":
            # 404/409 etc. — Command already dropped the lease; never buffer these.
            if terminal:
                _terminal_relayed.add(job_id)
            return False
        _buffer_relay(path, forward)
        return False


def _schedule_relay(job_id: str, body: dict[str, Any], *, fail: bool) -> None:
    """Queue a Command relay without holding the one-off callback open."""
    task = asyncio.create_task(
        _relay_to_coordinator(job_id, body, fail=fail),
        name=f"relay-{job_id}",
    )
    _relay_tasks.add(task)
    task.add_done_callback(_relay_tasks.discard)


async def _flush_pending_relays() -> None:
    """Drain buffered results once Command answers again.

    Permanent 4xx responses drop the entry so one dead job cannot block the queue.
    """
    while _pending_relays:
        path, body = _pending_relays[0]
        job_id = _job_id_from_relay_path(path)
        async with _relay_lock(job_id):
            if not _pending_relays or _pending_relays[0][0] != path:
                continue
            outcome = await _post_coordinator(path, body)
            if outcome == "retry":
                _schedule_relay_flush()
                return
            if _pending_relays and _pending_relays[0][0] == path:
                _pending_relays.popleft()
            if outcome == "ok":
                if (
                    path.endswith("/fail")
                    or body.get("ok") is False
                    or job_id not in pool.running
                ):
                    _terminal_relayed.add(job_id)
                log.info(
                    "Flushed buffered relay path=%s pending=%s",
                    path,
                    len(_pending_relays),
                )
            else:
                log.warning(
                    "Dropped buffered relay path=%s (Command rejected) pending=%s",
                    path,
                    len(_pending_relays),
                )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    global _heartbeat_task, _allowed_sources
    raw = (os.environ.get("WORKER_ALLOWED_SOURCES") or "*").strip()
    if raw == "*":
        _allowed_sources = ["*"]
    else:
        _allowed_sources = [s.strip() for s in raw.split(",") if s.strip()]

    # Keep pool limit aligned with capacity (default 50).
    pool.max_oneoff = _worker_capacity()
    # A --reload restart reuses the interpreter; clear any stale shutdown flag.
    clear_shutdown()
    install_log_buffer()
    log.info("Log buffer ready (retention=%sh)", 6)

    await _register_with_coordinator()
    _heartbeat_task = asyncio.create_task(_heartbeat_loop(), name="worker-heartbeat")
    log.info(
        "scrape-worker middleman %s id=%s dispatch=%s capacity=%s scraper_mode=%s",
        __version__,
        _worker_id(),
        "heroku" if use_heroku() else "local",
        pool.max_oneoff,
        scraper_mode(),
    )
    try:
        yield
    finally:
        # Tell monitor loops to stop at their next poll boundary, then kill the
        # Playwright driver/Chromium children that daemon threads leave behind.
        request_shutdown()
        if _heartbeat_task:
            _heartbeat_task.cancel()
        if _relay_flush_task:
            _relay_flush_task.cancel()
        for task in list(_relay_tasks):
            task.cancel()
        dispatch_summary = await shutdown_dispatch()
        if dispatch_summary["running"]:
            log.info("Shutdown dispatch summary: %s", dispatch_summary)
        if _pending_relays:
            log.warning(
                "Shutting down with %s unrelayed result(s); Command will re-dispatch "
                "after lease expiry",
                len(_pending_relays),
            )
        await asyncio.to_thread(terminate_children, grace=_shutdown_grace())


app = FastAPI(
    title="Sentinel Scrape Worker (middleman)",
    version=__version__,
    lifespan=lifespan,
)


@app.get("/", response_class=HTMLResponse)
def home(request: Request, token: Annotated[str | None, Query()] = None) -> HTMLResponse:
    """Admin log viewer. Open with ?token=… or submit the login form."""
    from admin_logs_page import logs_login_html, logs_viewer_html

    expected = _admin_token()
    if not expected:
        return HTMLResponse(
            logs_login_html(error="ADMIN_TOKEN / WORKER_SHARED_TOKEN is not configured."),
            status_code=503,
        )
    provided = token or request.cookies.get("worker_admin_token")
    if not provided:
        return HTMLResponse(logs_login_html())
    if not _token_matches(provided, expected):
        return HTMLResponse(
            logs_login_html(error="Invalid admin token."),
            status_code=401,
        )
    response = HTMLResponse(
        logs_viewer_html(token=provided.strip(), worker_id=_worker_id())
    )
    response.set_cookie(
        "worker_admin_token",
        provided.strip(),
        httponly=True,
        samesite="lax",
        max_age=12 * 3600,
    )
    return response


@app.get("/v1/admin/logs")
def admin_logs(
    _: str = Depends(require_admin_token),
    since: Annotated[str | None, Query()] = None,
    until: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    level: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 2000,
) -> dict:
    """One-shot JSON snapshot (used rarely; prefer /v1/admin/logs/stream)."""
    from datetime import datetime

    def _parse_ts(raw: str | None) -> float | None:
        if not raw:
            return None
        text = raw.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            return datetime.fromisoformat(text).timestamp()
        except ValueError as exc:
            raise HTTPException(400, f"Invalid timestamp: {raw}") from exc

    entries = query_logs(
        since=_parse_ts(since),
        until=_parse_ts(until),
        q=q,
        level=level,
        limit=limit,
    )
    return {
        "ok": True,
        "stats": log_buffer_stats(),
        "entries": [e.to_dict() for e in entries],
    }


@app.get("/v1/admin/logs/stream")
async def admin_logs_stream(
    request: Request,
    _: str = Depends(require_admin_token),
    since: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    level: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 500,
) -> StreamingResponse:
    """Realtime log stream (SSE). One long-lived connection; no polling."""
    import json
    from datetime import datetime

    def _parse_ts(raw: str | None) -> float | None:
        if not raw:
            return None
        text = raw.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            return datetime.fromisoformat(text).timestamp()
        except ValueError as exc:
            raise HTTPException(400, f"Invalid timestamp: {raw}") from exc

    since_ts = _parse_ts(since)

    async def event_gen():
        snapshot = await asyncio.to_thread(
            query_logs,
            since=since_ts,
            until=None,
            q=q,
            level=level,
            limit=limit,
        )
        # Tail from the current end of worker.log so we only stream new writes.
        cursor = current_file_size()
        st = log_buffer_stats()
        payload = {
            "stats": st,
            "entries": [e.to_dict() for e in snapshot],
        }
        yield f"event: snapshot\ndata: {json.dumps(payload)}\n\n"

        while True:
            if await request.is_disconnected():
                break
            matched, cursor = await asyncio.to_thread(
                wait_for_entries_after,
                cursor,
                timeout=1.5,
                q=q,
                level=level,
            )
            if matched:
                yield (
                    "event: entries\ndata: "
                    + json.dumps(
                        {
                            "stats": log_buffer_stats(),
                            "entries": [e.to_dict() for e in matched],
                        }
                    )
                    + "\n\n"
                )
            else:
                # Keepalive + light stats so the UI can show "live" without refetching.
                yield (
                    "event: ping\ndata: "
                    + json.dumps({"stats": log_buffer_stats()})
                    + "\n\n"
                )

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/v1/admin/logs/download")
def admin_logs_download(
    _: str = Depends(require_admin_token),
    days: Annotated[int, Query(ge=1, le=31)] = DOWNLOAD_DAYS,
    q: Annotated[str | None, Query()] = None,
    level: Annotated[str | None, Query()] = None,
) -> Response:
    """Download on-disk logs for the last N calendar days (default 7, includes today)."""
    from datetime import datetime, timezone

    text, files = export_logs_text(days=days, q=q, level=level)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    filename = f"worker-logs-{_worker_id()}-{days}d-{stamp}.log"
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Log-Files": ",".join(files) if files else "",
    }
    return PlainTextResponse(content=text or "# no log files found\n", headers=headers)


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "sentinel-scrape-worker",
        "version": __version__,
        "worker_id": _worker_id(),
        "dispatch_mode": "heroku" if use_heroku() else "local",
        "scraper_mode": scraper_mode(),
        "allowed_sources": _allowed_sources,
        **_load_snapshot(),
    }


@app.post("/v1/command-sources")
def set_command_sources(
    body: CommandSourcesIn, _: None = Depends(require_worker_auth)
) -> dict:
    global _allowed_sources
    _allowed_sources = body.source_ids or ["*"]
    return {"ok": True, "allowed_sources": _allowed_sources}


@app.post("/v1/commands/scrape", status_code=202)
async def command_scrape(
    body: ScrapeCommand, _: None = Depends(require_worker_auth)
) -> dict:
    if not _source_allowed(body.source_id):
        raise HTTPException(403, f"source {body.source_id} not in command sources")
    job = QueuedJob(
        job_id=body.job_id,
        load_type=LOAD_TYPE_SCRAPE,
        payload=body.model_dump(),
    )
    result = await enqueue_and_drain(job)
    return result


@app.post("/v1/commands/stream-status", status_code=202)
async def command_stream_status(
    body: StreamStatusCommand, _: None = Depends(require_worker_auth)
) -> dict:
    job = QueuedJob(
        job_id=body.job_id,
        load_type=LOAD_TYPE_STREAM_STATUS,
        payload=body.model_dump(),
    )
    result = await enqueue_and_drain(job)
    return result


@app.post("/v1/commands/transcript", status_code=202)
async def command_transcript(
    body: TranscriptCommand, _: None = Depends(require_worker_auth)
) -> dict:
    if not body.meeting_id and not body.video_id and not body.video_url:
        raise HTTPException(422, "meeting_id, video_id, or video_url is required")
    if body.source_id and not _source_allowed(body.source_id):
        raise HTTPException(403, f"source {body.source_id} not in command sources")
    try:
        job_id = body.pool_job_id()
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    payload = body.model_dump()
    payload["job_id"] = job_id
    job = QueuedJob(
        job_id=job_id,
        load_type=LOAD_TYPE_TRANSCRIPT,
        payload=payload,
    )
    result = await enqueue_and_drain(job)
    return result


@app.post("/v1/commands/intelligence", status_code=202)
async def command_intelligence(
    body: IntelligenceCommand, _: None = Depends(require_worker_auth)
) -> dict:
    if not body.transcript_url.strip() or not body.intelligence_url.strip():
        raise HTTPException(422, "transcript_url and intelligence_url are required")
    payload = body.model_dump()
    payload["job_id"] = body.pool_job_id()
    job = QueuedJob(
        job_id=payload["job_id"],
        load_type=LOAD_TYPE_INTELLIGENCE,
        payload=payload,
    )
    result = await enqueue_and_drain(job)
    return result


@app.post("/v1/commands/{job_id}/cancel")
async def command_cancel(job_id: str, _: None = Depends(require_worker_auth)) -> dict:
    return await _cancel_job(job_id)


@app.post("/v1/commands/cancel")
async def command_cancel_body(
    body: CancelCommand, _: None = Depends(require_worker_auth)
) -> dict:
    return await _cancel_job(body.job_id)


def _request_heartbeat(*, reason: str) -> None:
    asyncio.create_task(_notify_load(reason=reason), name=f"load-notify-{reason}")


async def _cancel_job(job_id: str) -> dict:
    if pool.cancel_queued(job_id):
        _request_heartbeat(reason="idle")
        return {"ok": True, "cancelled": True, "where": "queued"}
    if job_id in pool.running:
        await release_and_drain(job_id, kill_dyno=True)
        _request_heartbeat(reason="idle")
        return {"ok": True, "cancelled": True, "where": "running"}
    return {"ok": True, "cancelled": False}


@app.post("/v1/internal/jobs/{job_id}/result")
async def internal_job_result(
    job_id: str,
    body: dict[str, Any],
    _: None = Depends(require_internal_auth),
) -> dict:
    """One-off / local thread reports progress or terminal result."""
    running = pool.running.get(job_id)
    load_type = body.get("load_type") or (running.load_type if running else None)
    status = str(body.get("status") or "").lower()

    if body.get("ok") is False:
        terminal = True
    elif body.get("terminal") is True or load_type == LOAD_TYPE_SCRAPE:
        terminal = True
    elif load_type == LOAD_TYPE_STREAM_STATUS:
        terminal = status in {"concluded", "adjourned", "skipped"}
    else:
        terminal = bool(body.get("terminal"))

    relayed = True
    # Transcript jobs upload the PDF/failure directly to their dedicated Command
    # endpoints; this internal callback exists only to release the pool slot.
    if not body.get("coordinator_relayed"):
        _schedule_relay(job_id, body, fail=False)
        relayed = False
    # Always free the slot: a job that finished has stopped consuming capacity
    # whether or not Command could be told about it.
    if terminal:
        await release_and_drain(job_id, kill_dyno=False)
        _request_heartbeat(reason="idle")
    return {
        "ok": True,
        "job_id": job_id,
        "terminal": terminal,
        "relayed": relayed,
        "queued": not body.get("coordinator_relayed"),
    }


@app.post("/v1/internal/jobs/{job_id}/fail")
async def internal_job_fail(
    job_id: str,
    body: dict[str, Any],
    _: None = Depends(require_internal_auth),
) -> dict:
    relayed = True
    if not body.get("coordinator_relayed"):
        _schedule_relay(job_id, body, fail=True)
        relayed = False
    await release_and_drain(job_id, kill_dyno=False)
    _request_heartbeat(reason="idle")
    return {
        "ok": True,
        "job_id": job_id,
        "failed": True,
        "relayed": relayed,
        "queued": not body.get("coordinator_relayed"),
    }


@app.post("/v1/internal/embeddings/acquire")
async def internal_embedding_acquire(
    body: dict[str, Any],
    _: None = Depends(require_internal_auth),
) -> dict:
    """Reserve Gemini embedding slots against the shared 100-per-minute window."""
    provider = str(body.get("provider") or "gemini").strip().lower() or "gemini"
    try:
        count = max(1, int(body.get("count") or 1))
    except (TypeError, ValueError):
        count = 1
    if provider != "gemini":
        return {"granted": True, "wait_seconds": 0.0, "used": 0, "limit": 0, "provider": provider}
    decision = acquire_gemini_slot(count=count)
    decision["provider"] = provider
    return decision
