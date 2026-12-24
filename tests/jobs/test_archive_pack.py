"""Workers merge day packs and retry when Command reports a stale generation."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import zstandard

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

from jobs import archive_pack


def _install_store(monkeypatch) -> dict[str, bytes]:
    uploaded: dict[str, bytes] = {}

    monkeypatch.setattr(
        "jobs.archive_r2.put_archive_bytes",
        lambda **kwargs: uploaded.__setitem__(kwargs["key"], kwargs["data"]),
    )
    monkeypatch.setattr("jobs.archive_r2.get_archive_bytes", lambda key: uploaded[key])
    monkeypatch.setattr("jobs.archive_r2.delete_archive_key", lambda key: uploaded.pop(key, None))
    return uploaded


def _pack_meetings(uploaded: dict[str, bytes], pack_key: str) -> list[str]:
    raw = zstandard.ZstdDecompressor().decompress(uploaded[pack_key])
    pack = sqlite3.connect(":memory:")
    pack.deserialize(raw)
    return [row[0] for row in pack.execute("SELECT meeting_id FROM meetings ORDER BY meeting_id")]


def _accepting_command(command: dict[str, Any]):
    def snapshot(url, token, worker_id):
        return {
            "generation": command["generation"],
            "pack_key": command["pack_key"],
            "exists": command["exists"],
        }

    def publish(url, token, worker_id, payload):
        if int(payload.get("expected_generation") or 0) != int(command["generation"]):
            raise archive_pack.PackVersionChanged("pack version changed")
        if payload.get("reused"):
            return {"ok": True, "generation": command["generation"], "pack_key": command["pack_key"]}
        command["generation"] = int(payload["generation"])
        command["pack_key"] = payload["pack_key"]
        command["exists"] = True
        return {"ok": True, "generation": command["generation"], "pack_key": command["pack_key"]}

    return snapshot, publish


def test_worker_retries_when_command_rejects_stale_generation(monkeypatch) -> None:
    uploaded = _install_store(monkeypatch)
    command: dict[str, Any] = {"generation": 0, "pack_key": "", "exists": False}
    snapshot, accept = _accepting_command(command)
    winner = {"done": False}

    def publish(url, token, worker_id, payload):
        if not winner["done"] and payload.get("meeting_id") == "meet-a":
            winner["done"] = True
            original_publish = archive_pack._publish
            archive_pack._publish = accept
            try:
                first = archive_pack.publish_meeting_pack(
                    meeting_id="meet-other",
                    day="2026-12-09",
                    title="Board",
                    chunks=[
                        {
                            "chunk_index": 0,
                            "page_number": 1,
                            "content": "other meeting",
                            "embedding": [0.2],
                        }
                    ],
                    snapshot_url="snap",
                    publish_url="pub",
                    token="tok",
                    worker_id="w2",
                )
            finally:
                archive_pack._publish = original_publish
            assert first["ok"] is True
            raise archive_pack.PackVersionChanged("pack version changed")
        return accept(url, token, worker_id, payload)

    monkeypatch.setattr(archive_pack, "_snapshot", snapshot)
    monkeypatch.setattr(archive_pack, "_publish", publish)

    result = archive_pack.publish_meeting_pack(
        meeting_id="meet-a",
        day="2026-12-09",
        title="Council",
        chunks=[{"chunk_index": 0, "page_number": 1, "content": "water project", "embedding": [0.1]}],
        snapshot_url="https://cmd.example/v1/workers/archive/days/2026-12-09",
        publish_url="https://cmd.example/v1/workers/archive/days/2026-12-09/publish",
        token="tok",
        worker_id="w1",
    )

    assert result["ok"] is True
    assert result["generation"] == 2
    assert _pack_meetings(uploaded, result["pack_key"]) == ["meet-a", "meet-other"]
    manifest = json.loads(uploaded["archive/days/2026-12-09/manifest.json"])
    assert manifest["pack_key"] == result["pack_key"]
    assert manifest["meeting_count"] == 2
