"""Passages still reach the archive as keyword-only text when embeddings are unavailable."""

from __future__ import annotations

import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

import jobs.intelligence_extract as extract  # noqa: E402
from jobs import transcript  # noqa: E402

PAGES = [(1, "The council discussed the water treatment plant expansion bid. " * 20)]


def test_missing_key_sends_plain_passages() -> None:
    chunks, error, content_hash = transcript._passages(PAGES, "", "meet-1")

    assert chunks
    assert all("embedding" not in item for item in chunks)
    assert error == "no embedding key"
    assert content_hash == transcript._passages_hash(chunks)


def test_embedding_failure_sends_plain_passages(monkeypatch) -> None:
    def boom(passages, *, api_key, **kwargs):
        raise RuntimeError("402 insufficient credits")

    monkeypatch.setattr(extract, "embed_passages", boom)

    chunks, error, content_hash = transcript._passages(PAGES, "key", "meet-1")

    assert chunks
    assert error.startswith("embedding failed: 402")
    assert content_hash


def test_embedded_passages_carry_vectors(monkeypatch) -> None:
    monkeypatch.setattr(
        extract,
        "embed_passages",
        lambda passages, *, api_key, **kwargs: [{**item, "embedding": [0.1]} for item in passages],
    )

    chunks, error, content_hash = transcript._passages(PAGES, "key", "meet-1")

    assert error == ""
    assert chunks[0]["embedding"] == [0.1]
    assert content_hash == transcript._passages_hash(chunks)


def test_embedding_failover_uses_the_second_provider(monkeypatch) -> None:
    for status, message in (
        (401, "Error code: 401"),
        (402, "Error code: 402"),
        (403, "HTTP 403 forbidden"),
        (429, "HTTP 429 rate limit"),
        (503, "HTTP 503 temporarily unavailable"),
        (None, "insufficient_quota"),
        (None, "connection error"),
        (None, "timed out"),
    ):
        calls: list[str] = []

        def fake_embed(
            passages,
            *,
            api_key,
            model,
            dimensions,
            provider,
            base_url="",
            client=None,
            free_tier=False,
            status=status,
            message=message,
        ):
            calls.append(provider)
            if provider == "openai":
                error = RuntimeError(message)
                if status is not None:
                    error.status_code = status
                raise error
            return [
                {
                    **item,
                    "embedding": [0.2],
                    "embedding_provider": provider,
                    "embedding_model": model,
                    "embedding_dimensions": 1,
                }
                for item in passages
            ]

        monkeypatch.setattr(extract, "_embed_passages_once", fake_embed)
        embedded = extract.embed_passages(
            [{"chunk_index": 0, "page_number": 1, "content": "water"}],
            runtimes=[
                {"provider": "openai", "model": "model-one", "dimensions": 1536, "api_key": "a"},
                {"provider": "gemini", "model": "model-two", "dimensions": 1536, "api_key": "b"},
            ],
        )
        assert calls == ["openai", "gemini"]
        assert embedded[0]["embedding_provider"] == "gemini"
        assert embedded[0]["embedding_model"] == "model-two"


def test_embedding_bad_request_does_not_fail_over(monkeypatch) -> None:
    calls: list[str] = []

    def fake_embed(passages, *, api_key, model, dimensions, provider, base_url="", client=None, free_tier=False):
        calls.append(provider)
        error = RuntimeError("Error code: 400")
        error.status_code = 400
        raise error

    monkeypatch.setattr(extract, "_embed_passages_once", fake_embed)
    try:
        extract.embed_passages(
            [{"chunk_index": 0, "page_number": 1, "content": "water"}],
            runtimes=[
                {"provider": "openai", "model": "model-one", "dimensions": 1536, "api_key": "a"},
                {"provider": "gemini", "model": "model-two", "dimensions": 1536, "api_key": "b"},
            ],
        )
    except RuntimeError as exc:
        assert "400" in str(exc)
    else:
        raise AssertionError("a 400 should stay on the first provider")
    assert calls == ["openai"]
