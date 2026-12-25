"""Worker free-tier Gemini cadence."""

from __future__ import annotations

import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

import gemini_limit  # noqa: E402


def test_paid_worker_call_is_not_limited(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_FREE_TIER", raising=False)
    gemini_limit.reset_local()
    gemini_limit.bind_command()
    decision = gemini_limit.try_acquire(
        api_key="paid",
        model="gemini-3.5-flash-lite",
        tokens=100,
        free_tier=False,
        provider="gemini",
    )
    assert decision["granted"] is True


def test_local_flash_lite_paces_when_command_is_unbound(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_FREE_TIER", raising=False)
    gemini_limit.reset_local()
    gemini_limit.bind_command()
    clock = {"now": 50.0}
    monkeypatch.setattr(gemini_limit, "_time", lambda: clock["now"])

    first = gemini_limit.try_acquire(
        api_key="free",
        model="gemini-3.5-flash-lite",
        tokens=80,
        free_tier=True,
        provider="gemini",
    )
    second = gemini_limit.try_acquire(
        api_key="free",
        model="gemini-3.5-flash-lite",
        tokens=80,
        free_tier=True,
        provider="gemini",
    )

    assert first["granted"] is True
    assert second["granted"] is False
    assert second["wait_seconds"] > 0
