"""Gemini embedding rate limit and provider retry backoff."""

from __future__ import annotations

import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

import embedding_limit  # noqa: E402
import jobs.intelligence_extract as extract  # noqa: E402
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

PASSAGE = [{"chunk_index": 0, "page_number": 1, "content": "water"}]
RUNTIMES = [
    {"provider": "gemini", "model": "embed-one", "dimensions": 1536, "api_key": "a"},
    {"provider": "openai", "model": "embed-two", "dimensions": 1536, "api_key": "b"},
]


def _quota_error(provider: str) -> RuntimeError:
    error = RuntimeError(f"{provider} HTTP 429 rate limit")
    error.status_code = 429
    return error


def test_gemini_window_grants_the_configured_limit(monkeypatch) -> None:
    monkeypatch.setenv("EMBEDDING_GEMINI_RPM", "2")
    embedding_limit.reset_limiter()

    first = embedding_limit.acquire_gemini_slot()
    second = embedding_limit.acquire_gemini_slot()
    third = embedding_limit.acquire_gemini_slot()

    assert first["granted"] is True
    assert second["granted"] is True
    assert third["granted"] is False
    assert third["wait_seconds"] > 0
    assert third["limit"] == 2


def test_wait_for_slot_sleeps_until_the_window_frees(monkeypatch) -> None:
    monkeypatch.setenv("EMBEDDING_GEMINI_RPM", "1")
    embedding_limit.reset_limiter()
    clock = {"now": 100.0}
    sleeps: list[float] = []

    monkeypatch.setattr(embedding_limit, "_monotonic", lambda: clock["now"])

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(embedding_limit, "_sleep", fake_sleep)
    assert embedding_limit.acquire_gemini_slot()["granted"] is True

    embedding_limit.wait_for_gemini_embedding_slot()

    assert sleeps
    assert clock["now"] >= 160.0
    assert embedding_limit.acquire_gemini_slot()["granted"] is False


def test_gemini_batches_wait_for_a_slot(monkeypatch) -> None:
    waits: list[int] = []

    class _Vector:
        embedding = [0.4]

    class _Embeddings:
        def create(self, **kwargs):
            return type("R", (), {"data": [_Vector() for _ in kwargs["input"]]})()

    class _Client:
        embeddings = _Embeddings()

    import gemini_limit

    monkeypatch.setattr(
        gemini_limit,
        "wait_for_slot",
        lambda **kwargs: waits.append(int(kwargs.get("tokens") or 1)) or {"reservation_id": ""},
    )
    embedded = extract._embed_passages_once(
        PASSAGE,
        api_key="a",
        model="embed-one",
        dimensions=1536,
        provider="gemini",
        client=_Client(),
        free_tier=True,
    )

    assert waits
    assert embedded[0]["embedding"] == [0.4]


def test_openai_batches_skip_the_gemini_window(monkeypatch) -> None:
    waits: list[int] = []

    class _Vector:
        embedding = [0.5]

    class _Embeddings:
        def create(self, **kwargs):
            return type("R", (), {"data": [_Vector() for _ in kwargs["input"]]})()

    class _Client:
        embeddings = _Embeddings()

    import gemini_limit

    monkeypatch.setattr(
        gemini_limit,
        "wait_for_slot",
        lambda **kwargs: waits.append(int(kwargs.get("tokens") or 1)) or {"reservation_id": ""},
    )
    extract._embed_passages_once(
        PASSAGE,
        api_key="a",
        model="embed-two",
        dimensions=1536,
        provider="openai",
        client=_Client(),
        free_tier=True,
    )

    assert waits == []


def test_both_providers_retry_with_exponential_backoff(monkeypatch) -> None:
    calls: list[str] = []
    sleeps: list[float] = []
    clock = {"now": 0.0}

    def fake_embed(passages, *, api_key, model, dimensions, provider, base_url="", client=None, free_tier=False):
            calls.append(provider)
            if len(calls) <= 4:
                raise _quota_error(provider)
            return [{**item, "embedding": [0.3], "embedding_provider": provider} for item in passages]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(extract, "_embed_passages_once", fake_embed)
    monkeypatch.setattr(extract, "_embed_retry_sleep", fake_sleep)
    monkeypatch.setattr(extract, "_embed_retry_monotonic", lambda: clock["now"])

    embedded = extract.embed_passages(PASSAGE, runtimes=RUNTIMES)

    assert calls == ["gemini", "openai", "gemini", "openai", "gemini"]
    assert sleeps == [5.0, 10.0]
    assert embedded[0]["embedding_provider"] == "gemini"


def test_embedding_retry_stops_after_fifteen_minutes(monkeypatch) -> None:
    calls: list[str] = []
    sleeps: list[float] = []
    clock = {"now": 0.0}

    def fake_embed(passages, *, api_key, model, dimensions, provider, base_url="", client=None, free_tier=False):
            calls.append(provider)
            raise _quota_error(provider)

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(extract, "_embed_passages_once", fake_embed)
    monkeypatch.setattr(extract, "_embed_retry_sleep", fake_sleep)
    monkeypatch.setattr(extract, "_embed_retry_monotonic", lambda: clock["now"])

    try:
        extract.embed_passages(PASSAGE, runtimes=RUNTIMES)
    except RuntimeError as exc:
        assert "429" in str(exc)
    else:
        raise AssertionError("embedding should stop after the retry budget")

    assert calls
    assert sleeps
    assert sum(sleeps) <= 15 * 60
    assert clock["now"] <= 15 * 60
    assert sleeps[0] == 5.0
    assert sleeps[1] == 10.0


def test_bad_request_does_not_retry(monkeypatch) -> None:
    calls: list[str] = []

    def fake_embed(passages, *, api_key, model, dimensions, provider, base_url="", client=None, free_tier=False):
            calls.append(provider)
            error = RuntimeError("Error code: 400")
            error.status_code = 400
            raise error

    def boom(seconds: float) -> None:
        raise AssertionError("a 400 should not wait for another embedding attempt")

    monkeypatch.setattr(extract, "_embed_passages_once", fake_embed)
    monkeypatch.setattr(extract, "_embed_retry_sleep", boom)

    try:
        extract.embed_passages(PASSAGE, runtimes=RUNTIMES)
    except RuntimeError as exc:
        assert "400" in str(exc)
    else:
        raise AssertionError("a 400 should stay on the first provider")
    assert calls == ["gemini"]


def test_acquire_endpoint_shares_the_gemini_window(monkeypatch) -> None:
    monkeypatch.setenv("EMBEDDING_GEMINI_RPM", "1")
    embedding_limit.reset_limiter()
    client = TestClient(main.app)
    token = main._internal_token()
    headers = {"Authorization": f"Bearer {token}"}

    denied = client.post("/v1/internal/embeddings/acquire", json={"provider": "gemini"})
    assert denied.status_code == 401

    first = client.post(
        "/v1/internal/embeddings/acquire",
        headers=headers,
        json={"provider": "gemini", "count": 1},
    )
    second = client.post(
        "/v1/internal/embeddings/acquire",
        headers=headers,
        json={"provider": "gemini", "count": 1},
    )
    openai = client.post(
        "/v1/internal/embeddings/acquire",
        headers=headers,
        json={"provider": "openai", "count": 1},
    )

    assert first.status_code == 200
    assert first.json()["granted"] is True
    assert second.status_code == 200
    assert second.json()["granted"] is False
    assert openai.status_code == 200
    assert openai.json()["granted"] is True
