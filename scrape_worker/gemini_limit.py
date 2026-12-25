"""Free-tier Gemini cadence for worker jobs.

Command owns the shared RPM, TPM, and RPD window. A job asks Command for a
slot before it calls Gemini. If Command is unreachable, this process keeps a
local window so one worker still stays inside the free caps.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

PACIFIC = ZoneInfo("America/Los_Angeles")
WINDOW_SECONDS = 60.0

FREE_LIMITS: dict[str, dict[str, int]] = {
    "embedding": {"rpm": 100, "tpm": 30_000, "rpd": 1_000},
    "flash_lite": {"rpm": 15, "tpm": 250_000, "rpd": 500},
    "gemma_31b": {"rpm": 30, "tpm": 16_000, "rpd": 14_400},
}

_sleep = time.sleep
_time = time.time
_LOCK = threading.Lock()
_LOCAL: dict[str, deque[tuple[float, int]]] = {}
_LOCAL_DAY: dict[str, tuple[str, int]] = {}
_BOUND: dict[str, str] = {}


class GeminiLimitError(RuntimeError):
    def __init__(self, message: str, *, daily_exhausted: bool = False) -> None:
        super().__init__(message)
        self.status_code = 429
        self.daily_exhausted = daily_exhausted


def env_free_tier() -> bool:
    return (os.environ.get("GEMINI_FREE_TIER") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _model_name(model: str) -> str:
    return (model or "").strip().lower().removeprefix("models/")


def is_gemini_target(provider: str = "", base_url: str = "", model: str = "") -> bool:
    slug = (provider or "").strip().lower()
    if slug == "gemini":
        return True
    if "generativelanguage.googleapis.com" in (base_url or "").lower():
        return True
    if slug and slug != "gemini":
        return False
    name = _model_name(model)
    return name.startswith(("gemini-", "gemma-")) or "gemini-embedding" in name


def free_tier_applies(
    *,
    provider: str = "",
    base_url: str = "",
    model: str = "",
    profile_free: bool = False,
) -> bool:
    if not is_gemini_target(provider, base_url, model):
        return False
    return bool(profile_free) or env_free_tier()


def estimate_tokens(text: str) -> int:
    return max(1, (len(text or "") + 3) // 4)


def estimate_texts(texts: list[str]) -> int:
    return max(1, sum(estimate_tokens(item) for item in texts))


def limit_bucket(model: str, *, embedding: bool = False) -> str:
    name = _model_name(model)
    if embedding or "embed" in name:
        return "embedding"
    if "gemma" in name:
        return "gemma_31b"
    return "flash_lite"


def limits_for(model: str, *, embedding: bool = False) -> dict[str, int]:
    return dict(FREE_LIMITS[limit_bucket(model, embedding=embedding)])


def fit_max_tokens(prompt_tokens: int, max_tokens: int, model: str) -> int:
    tpm = limits_for(model)["tpm"]
    room = tpm - max(0, int(prompt_tokens))
    budget = max(1, int(max_tokens or 1))
    if room < 1:
        return budget
    return max(1, min(budget, room))


def bind_command(
    *,
    acquire_url: str = "",
    settle_url: str = "",
    token: str = "",
    worker_id: str = "",
) -> None:
    _BOUND["acquire_url"] = (acquire_url or "").strip()
    _BOUND["settle_url"] = (settle_url or "").strip()
    _BOUND["token"] = (token or "").strip()
    _BOUND["worker_id"] = (worker_id or "").strip()


def reset_local() -> None:
    with _LOCK:
        _LOCAL.clear()
        _LOCAL_DAY.clear()


def _key(api_key: str, bucket: str) -> str:
    digest = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:24]
    return f"{digest}:{bucket}"


def _local_acquire(api_key: str, model: str, tokens: int, *, embedding: bool) -> dict[str, Any]:
    limits = limits_for(model, embedding=embedding)
    bucket = limit_bucket(model, embedding=embedding)
    slot = _key(api_key, bucket)
    now = float(_time())
    day = datetime.fromtimestamp(now, PACIFIC).date().isoformat()
    need = max(1, int(tokens or 1))
    charge = need if need <= limits["tpm"] else limits["tpm"]
    with _LOCK:
        day_key, used = _LOCAL_DAY.get(slot, (day, 0))
        if day_key != day:
            used = 0
        if used >= limits["rpd"]:
            current = datetime.fromtimestamp(now, PACIFIC)
            nxt = datetime.combine(current.date() + timedelta(days=1), datetime.min.time(), PACIFIC)
            return {
                "granted": False,
                "daily_exhausted": True,
                "wait_seconds": max(1.0, (nxt - current).total_seconds()),
                "reservation_id": "",
            }
        window = _LOCAL.setdefault(slot, deque())
        cutoff = now - WINDOW_SECONDS
        while window and window[0][0] <= cutoff:
            window.popleft()
        waits: list[float] = []
        pace = WINDOW_SECONDS / max(1, limits["rpm"])
        if window and now < window[-1][0] + pace:
            waits.append(window[-1][0] + pace - now)
        if len(window) >= limits["rpm"]:
            waits.append(window[0][0] + WINDOW_SECONDS - now)
        tpm_used = sum(item[1] for item in window)
        if need > limits["tpm"]:
            if window:
                waits.append(window[0][0] + WINDOW_SECONDS - now)
        elif tpm_used + charge > limits["tpm"]:
            running = tpm_used
            freed_at = now + WINDOW_SECONDS
            for stamp, amount in window:
                running -= amount
                if running + charge <= limits["tpm"]:
                    freed_at = stamp + WINDOW_SECONDS
                    break
            waits.append(freed_at - now)
        if waits:
            return {
                "granted": False,
                "daily_exhausted": False,
                "wait_seconds": max(0.05, max(waits)),
                "reservation_id": "",
            }
        window.append((now, charge))
        _LOCAL_DAY[slot] = (day, used + 1)
        return {
            "granted": True,
            "daily_exhausted": False,
            "wait_seconds": 0.0,
            "reservation_id": f"local:{slot}:{now}",
            "tokens": charge,
        }


def _command_post(url: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    token = _BOUND.get("token") or ""
    worker_id = _BOUND.get("worker_id") or ""
    if not url or not token or not worker_id:
        return None
    try:
        import httpx

        with httpx.Client(timeout=10.0) as client:
            response = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Worker-Id": worker_id,
                    "Content-Type": "application/json",
                },
                json=payload,
            )
        if response.status_code >= 400:
            log.warning("Command Gemini limiter returned %s; using the local window", response.status_code)
            return None
        body = response.json()
        if not isinstance(body, dict) or "granted" not in body and "ok" not in body:
            return None
        return body
    except Exception as exc:
        log.warning("Command Gemini limiter unreachable (%s); using the local window", exc)
        return None


def try_acquire(
    *,
    api_key: str,
    model: str,
    tokens: int,
    embedding: bool = False,
    free_tier: bool = False,
    provider: str = "",
    base_url: str = "",
) -> dict[str, Any]:
    if not free_tier_applies(
        provider=provider, base_url=base_url, model=model, profile_free=free_tier
    ):
        return {"granted": True, "limited": False, "reservation_id": "", "daily_exhausted": False}
    remote = _command_post(
        _BOUND.get("acquire_url") or "",
        {
            "api_key": api_key,
            "model": model,
            "tokens": max(1, int(tokens or 1)),
            "embedding": embedding,
            "free_tier": True,
            "provider": provider,
            "base_url": base_url,
        },
    )
    if remote is not None:
        return remote
    return _local_acquire(api_key, model, tokens, embedding=embedding)


def settle(reservation_id: str, tokens: int) -> None:
    rid = (reservation_id or "").strip()
    if not rid or rid.startswith("local:"):
        return
    _command_post(
        _BOUND.get("settle_url") or "",
        {"reservation_id": rid, "tokens": max(1, int(tokens or 1))},
    )


def wait_for_slot(
    *,
    api_key: str,
    model: str,
    tokens: int,
    embedding: bool = False,
    free_tier: bool = False,
    provider: str = "",
    base_url: str = "",
) -> dict[str, Any]:
    while True:
        decision = try_acquire(
            api_key=api_key,
            model=model,
            tokens=tokens,
            embedding=embedding,
            free_tier=free_tier,
            provider=provider,
            base_url=base_url,
        )
        if decision.get("granted"):
            return decision
        if decision.get("daily_exhausted"):
            raise GeminiLimitError(
                f"Free Gemini daily limit reached for {limit_bucket(model, embedding=embedding)}",
                daily_exhausted=True,
            )
        wait = float(decision.get("wait_seconds") or 0.25)
        wait = min(max(wait, 0.05), 30.0)
        log.info("Free Gemini %s limit reached; waiting %.2fs", model or "gemini", wait)
        _sleep(wait)
