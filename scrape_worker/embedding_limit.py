"""Shared Gemini embedding rate limit.

Free Gemini embeddings are capped at 100 requests per rolling minute. Production
jobs run as separate one-off processes, so the worker middleman keeps the
window and each job asks for a slot before it calls Gemini.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DEFAULT_GEMINI_RPM = 100
WINDOW_SECONDS = 60.0

_sleep = time.sleep
_monotonic = time.monotonic


def gemini_rpm_limit() -> int:
    raw = (os.environ.get("EMBEDDING_GEMINI_RPM") or "").strip()
    if not raw:
        return DEFAULT_GEMINI_RPM
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_GEMINI_RPM


def uses_gemini_embedding(provider: str, base_url: str = "") -> bool:
    name = (provider or "").strip().lower()
    if name == "gemini":
        return True
    return "generativelanguage.googleapis.com" in (base_url or "").lower()


class SlidingWindowLimiter:
    """Grant up to ``limit`` slots in a rolling window."""

    def __init__(self, limit: int, window_seconds: float = WINDOW_SECONDS) -> None:
        self.limit = max(1, int(limit))
        self.window_seconds = float(window_seconds)
        self._times: deque[float] = deque()
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._times.clear()

    def try_acquire(self, count: int = 1, *, now: float | None = None) -> dict[str, Any]:
        need = max(1, int(count))
        stamp = _monotonic() if now is None else float(now)
        with self._lock:
            self._evict(stamp)
            if need > self.limit:
                need = self.limit
            if len(self._times) + need <= self.limit:
                for _ in range(need):
                    self._times.append(stamp)
                return {
                    "granted": True,
                    "wait_seconds": 0.0,
                    "used": len(self._times),
                    "limit": self.limit,
                }
            overflow = len(self._times) + need - self.limit
            wait_until = self._times[overflow - 1] + self.window_seconds
            wait = max(0.05, wait_until - stamp)
            return {
                "granted": False,
                "wait_seconds": wait,
                "used": len(self._times),
                "limit": self.limit,
            }

    def _evict(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._times and self._times[0] <= cutoff:
            self._times.popleft()


_limiter = SlidingWindowLimiter(gemini_rpm_limit())
_limiter_limit = _limiter.limit


def shared_limiter() -> SlidingWindowLimiter:
    """Process-local limiter. The middleman is the shared owner in production."""
    global _limiter, _limiter_limit
    limit = gemini_rpm_limit()
    if _limiter_limit != limit:
        _limiter = SlidingWindowLimiter(limit)
        _limiter_limit = limit
    return _limiter


def reset_limiter() -> None:
    shared_limiter().reset()


def acquire_gemini_slot(*, count: int = 1) -> dict[str, Any]:
    return shared_limiter().try_acquire(count)


def _middleman_acquire_url() -> str:
    callback = (os.environ.get("ARG_CALLBACK_URL") or "").strip()
    marker = "/v1/internal/jobs/"
    if marker in callback:
        return callback.split(marker, 1)[0].rstrip("/") + "/v1/internal/embeddings/acquire"
    if not (os.environ.get("ARG_JOB_ID") or "").strip():
        return ""
    base = (
        os.environ.get("WORKER_PUBLIC_URL")
        or os.environ.get("PUBLIC_BASE_URL")
        or ""
    ).rstrip("/")
    if not base:
        return ""
    parsed = urlsplit(base)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return base + "/v1/internal/embeddings/acquire"


def _middleman_token() -> str:
    return (
        os.environ.get("ARG_CALLBACK_TOKEN")
        or os.environ.get("INTERNAL_CALLBACK_TOKEN")
        or os.environ.get("WORKER_SHARED_TOKEN")
        or os.environ.get("WORKER_TOKEN")
        or ""
    ).strip()


def _acquire_from_middleman(count: int) -> dict[str, Any] | None:
    url = _middleman_acquire_url()
    token = _middleman_token()
    if not url or not token:
        return None
    try:
        import httpx

        with httpx.Client(timeout=10.0) as client:
            response = client.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"provider": "gemini", "count": max(1, int(count))},
            )
        if response.status_code >= 400:
            log.warning(
                "Gemini embedding limiter returned %s; using the local window",
                response.status_code,
            )
            return None
        payload = response.json()
        if not isinstance(payload, dict) or "granted" not in payload:
            log.warning("Gemini embedding limiter returned an unexpected body; using the local window")
            return None
        return payload
    except Exception as exc:
        log.warning("Gemini embedding limiter unreachable (%s); using the local window", exc)
        return None


def wait_for_gemini_embedding_slot(*, count: int = 1) -> None:
    """Block until the shared or local Gemini window has room for this call."""
    while True:
        decision = _acquire_from_middleman(count)
        if decision is None:
            decision = acquire_gemini_slot(count=count)
        if decision.get("granted"):
            return
        try:
            wait = float(decision.get("wait_seconds") or 0.25)
        except (TypeError, ValueError):
            wait = 0.25
        wait = min(max(wait, 0.05), 30.0)
        log.info("Gemini embedding limit of %s per minute reached; waiting %.2fs", gemini_rpm_limit(), wait)
        _sleep(wait)
