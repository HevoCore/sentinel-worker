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
    chunks, error = transcript._passages(PAGES, "", "meet-1")

    assert chunks
    assert all("embedding" not in item for item in chunks)
    assert error == "no embedding key"


def test_embedding_failure_sends_plain_passages(monkeypatch) -> None:
    def boom(passages, *, api_key, **kwargs):
        raise RuntimeError("402 insufficient credits")

    monkeypatch.setattr(extract, "embed_passages", boom)

    chunks, error = transcript._passages(PAGES, "key", "meet-1")

    assert chunks
    assert error.startswith("embedding failed: 402")


def test_embedded_passages_carry_vectors(monkeypatch) -> None:
    monkeypatch.setattr(
        extract,
        "embed_passages",
        lambda passages, *, api_key, **kwargs: [{**item, "embedding": [0.1]} for item in passages],
    )

    chunks, error = transcript._passages(PAGES, "key", "meet-1")

    assert error == ""
    assert chunks[0]["embedding"] == [0.1]
