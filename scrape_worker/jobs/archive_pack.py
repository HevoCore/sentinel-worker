"""Merge one meeting into its day pack from the worker.

The worker downloads the current Cloudflare pack, writes a candidate for the
next generation, and asks Command to publish that path only if the generation
pointer is unchanged. A lost race reloads the newer pack and merges again.
Command never decompresses the pack during this write.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import struct
import tempfile
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
import zstandard

from jobs import archive_r2

log = logging.getLogger(__name__)

_MAX_ATTEMPTS = 32


def _day_of(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return ""


def _vector(raw: Any) -> list[float] | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        try:
            return [float(item) for item in raw]
        except (TypeError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text[0] == "[":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list):
            try:
                return [float(item) for item in parsed]
            except (TypeError, ValueError):
                return None
    return None


def _float16_blob(values: list[float]) -> bytes:
    packed = bytearray()
    for value in values:
        number = float(value)
        if number > 65504:
            number = 65504.0
        elif number < -65504:
            number = -65504.0
        packed.extend(struct.pack("<e", number))
    return bytes(packed)


def chunks_content_hash(chunks: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for index, item in enumerate(chunks):
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()[:4000]
        if not content:
            continue
        chunk_index = item.get("chunk_index")
        digest.update(str(int(chunk_index if chunk_index is not None else index)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(content.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _meeting_chunks(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, item in enumerate(chunks):
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()[:4000]
        if not content:
            continue
        chunk_index = item.get("chunk_index")
        out.append(
            {
                "id": str(item.get("id") or item.get("chunk_id") or uuid.uuid4()),
                "chunk_index": int(chunk_index if chunk_index is not None else index),
                "page_number": int(item.get("page_number") or 1),
                "content": content,
                "embedding": _vector(item.get("embedding")),
                "embedding_provider": str(
                    item.get("_embedding_provider") or item.get("embedding_provider") or ""
                ),
                "embedding_model": str(
                    item.get("_embedding_model") or item.get("embedding_model") or ""
                ),
                "embedding_dimensions": int(
                    item.get("embedding_dimensions")
                    or item.get("_embedding_dimensions")
                    or (len(item["embedding"]) if isinstance(item.get("embedding"), list) else 0)
                    or 0
                ),
            }
        )
    return out


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS meetings (
            meeting_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            meeting_date TEXT NOT NULL,
            embedding_provider TEXT NOT NULL,
            embedding_model TEXT NOT NULL,
            chunk_count INTEGER NOT NULL,
            vectors_included INTEGER NOT NULL,
            content_hash TEXT NOT NULL DEFAULT ''
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id TEXT PRIMARY KEY,
            meeting_id TEXT NOT NULL,
            chunk_index INTEGER NOT NULL,
            page_number INTEGER NOT NULL,
            content TEXT NOT NULL,
            vector BLOB,
            embedding_provider TEXT NOT NULL DEFAULT '',
            embedding_model TEXT NOT NULL DEFAULT '',
            embedding_dimensions INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    db.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(content, chunk_id UNINDEXED)"
    )
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(meetings)").fetchall()}
    if "content_hash" not in columns:
        db.execute("ALTER TABLE meetings ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
    chunk_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(chunks)").fetchall()}
    if "embedding_provider" not in chunk_columns:
        db.execute("ALTER TABLE chunks ADD COLUMN embedding_provider TEXT NOT NULL DEFAULT ''")
    if "embedding_model" not in chunk_columns:
        db.execute("ALTER TABLE chunks ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''")
    if "embedding_dimensions" not in chunk_columns:
        db.execute("ALTER TABLE chunks ADD COLUMN embedding_dimensions INTEGER NOT NULL DEFAULT 0")


def _load_pack_file(path: str, pack_key: str) -> None:
    compressed = archive_r2.get_archive_bytes(pack_key)
    raw = zstandard.ZstdDecompressor().decompress(compressed)
    with open(path, "wb") as handle:
        handle.write(raw)


def _pack_model(db: sqlite3.Connection) -> tuple[str, str]:
    row = db.execute(
        """
        SELECT embedding_provider, embedding_model
        FROM meetings
        WHERE vectors_included = 1 AND embedding_model != ''
        ORDER BY chunk_count DESC
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        return "", ""
    return str(row[0] or ""), str(row[1] or "")


def _embedding_spaces(db: sqlite3.Connection) -> list[dict[str, Any]]:
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(chunks)").fetchall()}
    if "embedding_model" not in columns:
        return []
    rows = db.execute(
        """
        SELECT embedding_provider, embedding_model, embedding_dimensions, COUNT(*) AS n
        FROM chunks
        WHERE vector IS NOT NULL AND embedding_model != ''
        GROUP BY embedding_provider, embedding_model, embedding_dimensions
        ORDER BY n DESC
        """
    ).fetchall()
    spaces = []
    for row in rows:
        spaces.append(
            {
                "provider": str(row[0] or ""),
                "model": str(row[1] or ""),
                "dimensions": int(row[2] or 0),
                "chunks": int(row[3] or 0),
            }
        )
    return spaces


def _stored_vectors(db: sqlite3.Connection, meeting_id: str) -> bool:
    row = db.execute(
        "SELECT vectors_included FROM meetings WHERE meeting_id = ?",
        (meeting_id,),
    ).fetchone()
    return bool(row and int(row[0] or 0))


def _stored_hash(db: sqlite3.Connection, meeting_id: str) -> str:
    row = db.execute(
        "SELECT content_hash FROM meetings WHERE meeting_id = ?",
        (meeting_id,),
    ).fetchone()
    stored = str(row[0] or "") if row is not None else ""
    if stored:
        return stored
    chunks = db.execute(
        """
        SELECT chunk_index, content FROM chunks
        WHERE meeting_id = ?
        ORDER BY chunk_index
        """,
        (meeting_id,),
    ).fetchall()
    if not chunks:
        return ""
    return chunks_content_hash(
        [{"chunk_index": item[0], "content": item[1]} for item in chunks]
    )


def _remove_meeting(db: sqlite3.Connection, meeting_id: str) -> None:
    rows = db.execute(
        "SELECT chunk_id FROM chunks WHERE meeting_id = ?",
        (meeting_id,),
    ).fetchall()
    for row in rows:
        db.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (row[0],))
    db.execute("DELETE FROM chunks WHERE meeting_id = ?", (meeting_id,))
    db.execute("DELETE FROM meetings WHERE meeting_id = ?", (meeting_id,))


def _insert_meeting(
    db: sqlite3.Connection,
    *,
    day: str,
    meeting_id: str,
    title: str,
    provider: str,
    model: str,
    chunks: list[dict[str, Any]],
    pack_provider: str,
    pack_model: str,
    content_hash: str,
) -> dict[str, Any]:
    has_vectors = any(isinstance(item.get("embedding"), list) and item.get("embedding") for item in chunks)
    meeting_model = model or next(
        (str(item.get("embedding_model") or "") for item in chunks if item.get("embedding_model")),
        "",
    )
    meeting_provider = provider or next(
        (str(item.get("embedding_provider") or "") for item in chunks if item.get("embedding_provider")),
        "",
    )
    include_vectors = bool(has_vectors)
    db.execute(
        """
        INSERT INTO meetings (
            meeting_id, title, meeting_date, embedding_provider, embedding_model,
            chunk_count, vectors_included, content_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            meeting_id,
            title or meeting_id,
            day,
            meeting_provider,
            meeting_model,
            len(chunks),
            1 if include_vectors else 0,
            content_hash,
        ),
    )
    dimensions = 0
    for item in chunks:
        blob = None
        vector = item.get("embedding") if include_vectors else None
        chunk_provider = str(item.get("embedding_provider") or meeting_provider)
        chunk_model = str(item.get("embedding_model") or meeting_model)
        chunk_dimensions = int(item.get("embedding_dimensions") or 0)
        if isinstance(vector, list) and vector:
            chunk_dimensions = chunk_dimensions or len(vector)
            dimensions = dimensions or len(vector)
            blob = _float16_blob(vector)
        db.execute(
            """
            INSERT INTO chunks (
                chunk_id, meeting_id, chunk_index, page_number, content, vector,
                embedding_provider, embedding_model, embedding_dimensions
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item["id"],
                meeting_id,
                int(item["chunk_index"]),
                int(item["page_number"]),
                item["content"],
                blob,
                chunk_provider if blob else "",
                chunk_model if blob else "",
                chunk_dimensions if blob else 0,
            ),
        )
        db.execute(
            "INSERT INTO chunks_fts (content, chunk_id) VALUES (?, ?)",
            (item["content"], item["id"]),
        )
    return {
        "include_vectors": include_vectors,
        "dimensions": dimensions,
        "embedding_provider": meeting_provider or pack_provider,
        "embedding_model": meeting_model or pack_model,
    }


def _stats(db: sqlite3.Connection) -> dict[str, Any]:
    meetings = db.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(chunk_count), 0) AS chunks FROM meetings"
    ).fetchone()
    packed = db.execute(
        "SELECT COUNT(*) AS n FROM meetings WHERE vectors_included = 1"
    ).fetchone()
    held = db.execute(
        "SELECT COUNT(*) AS n FROM meetings WHERE vectors_included = 0"
    ).fetchone()
    provider, model = _pack_model(db)
    spaces = _embedding_spaces(db)
    return {
        "meeting_count": int(meetings[0] if meetings else 0),
        "chunk_count": int(meetings[1] if meetings else 0),
        "packed_meetings": int(packed[0] if packed else 0),
        "held_out": int(held[0] if held else 0),
        "embedding_provider": provider,
        "embedding_model": model,
        "embedding_models": spaces,
        "single_provider": len(spaces) <= 1,
    }


def _headers(token: str, worker_id: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Worker-Id": worker_id,
        "Content-Type": "application/json",
    }


def _snapshot(snapshot_url: str, token: str, worker_id: str) -> dict[str, Any]:
    with httpx.Client(timeout=30.0) as client:
        response = client.get(snapshot_url, headers=_headers(token, worker_id))
    if response.status_code >= 400:
        raise RuntimeError(
            f"Command archive snapshot returned {response.status_code}: {response.text[:300]}"
        )
    body = response.json()
    if not isinstance(body, dict) or not body.get("ok"):
        raise RuntimeError(str((body or {}).get("error") or "archive snapshot failed"))
    return {
        "generation": int(body.get("generation") or 0),
        "pack_key": str(body.get("pack_key") or ""),
        "exists": bool(body.get("exists")),
    }


class PackVersionChanged(RuntimeError):
    """Command refused the publish because another writer already advanced the day pack."""


def _publish(
    publish_url: str,
    token: str,
    worker_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    with httpx.Client(timeout=30.0) as client:
        response = client.post(publish_url, headers=_headers(token, worker_id), json=payload)
    try:
        body = response.json()
    except Exception:
        body = {}
    if response.status_code == 409:
        raise PackVersionChanged(str((body or {}).get("error") or "pack version changed"))
    if response.status_code >= 400:
        raise RuntimeError(
            f"Command archive publish returned {response.status_code}: {response.text[:300]}"
        )
    if not isinstance(body, dict) or not body.get("ok"):
        raise RuntimeError(str((body or {}).get("error") or "archive publish failed"))
    return body


def publish_meeting_pack(
    *,
    meeting_id: str,
    day: str,
    title: str = "",
    chunks: list[dict[str, Any]],
    snapshot_url: str,
    publish_url: str,
    token: str,
    worker_id: str,
    embedding_provider: str = "",
    embedding_model: str = "",
) -> dict[str, Any]:
    """Download the day pack, merge this meeting, and overwrite Cloudflare with CAS."""
    mid = (meeting_id or "").strip()
    day = _day_of(day)
    prepared = _meeting_chunks(chunks)
    if not mid or not day:
        return {"ok": False, "error": "meeting_id and day are required"}
    if not prepared:
        return {"ok": False, "error": "no indexable chunks"}
    if not snapshot_url or not publish_url:
        return {"ok": False, "error": "archive snapshot and publish URLs are required"}
    content_hash = chunks_content_hash(prepared)
    last_error = "pack version changed"
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        snap = _snapshot(snapshot_url, token, worker_id)
        expected = int(snap["generation"])
        previous_key = str(snap["pack_key"] or "")
        if previous_key:
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    raw_path = os.path.join(tmp, "pack.sqlite")
                    _load_pack_file(raw_path, previous_key)
                    db = sqlite3.connect(raw_path)
                    try:
                        _ensure_schema(db)
                        incoming_vectors = any(
                            isinstance(item.get("embedding"), list) and item.get("embedding")
                            for item in prepared
                        )
                        unchanged = _stored_hash(db, mid) == content_hash and (
                            _stored_vectors(db, mid) or not incoming_vectors
                        )
                        stats = _stats(db) if unchanged else {}
                    finally:
                        db.close()
                if unchanged:
                    published = _publish(
                        publish_url,
                        token,
                        worker_id,
                        {
                            "meeting_id": mid,
                            "expected_generation": expected,
                            "generation": expected,
                            "pack_key": previous_key,
                            "reused": True,
                            "meeting_chunk_count": len(prepared),
                            "content_hash": content_hash,
                            "embedding_provider": embedding_provider,
                            "embedding_model": embedding_model,
                            **stats,
                        },
                    )
                    return {
                        "ok": True,
                        "reused": True,
                        "meeting_id": mid,
                        "day": day,
                        "meeting_chunk_count": len(prepared),
                        "generation": expected,
                        "pack_key": previous_key,
                        "content_hash": content_hash,
                        **stats,
                        **{k: published.get(k) for k in ("pack_key", "generation") if published.get(k) is not None},
                    }
            except PackVersionChanged:
                last_error = "pack version changed"
                time.sleep(min(0.4, 0.05 * attempt))
                continue
            except Exception:
                log.exception("Could not read archive pack %s before upserting %s", day, mid)
        new_generation = expected + 1
        candidate_key = f"archive/days/{day}/pack-{new_generation}-{uuid.uuid4().hex[:10]}.sqlite.zst"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                raw_path = os.path.join(tmp, "pack.sqlite")
                if previous_key:
                    _load_pack_file(raw_path, previous_key)
                db = sqlite3.connect(raw_path)
                try:
                    _ensure_schema(db)
                    pack_provider, pack_model = _pack_model(db)
                    _remove_meeting(db, mid)
                    inserted = _insert_meeting(
                        db,
                        day=day,
                        meeting_id=mid,
                        title=title or mid,
                        provider=embedding_provider,
                        model=embedding_model,
                        chunks=prepared,
                        pack_provider=pack_provider,
                        pack_model=pack_model,
                        content_hash=content_hash,
                    )
                    db.commit()
                    stats = _stats(db)
                    if inserted["include_vectors"] and not stats["embedding_model"]:
                        stats["embedding_provider"] = inserted["embedding_provider"]
                        stats["embedding_model"] = inserted["embedding_model"]
                finally:
                    db.close()
                with open(raw_path, "rb") as handle:
                    compressed = zstandard.ZstdCompressor(level=6).compress(handle.read())
            digest = hashlib.sha256(compressed).hexdigest()
            archive_r2.put_archive_bytes(
                key=candidate_key,
                data=compressed,
                content_type="application/zstd",
            )
            try:
                _publish(
                    publish_url,
                    token,
                    worker_id,
                    {
                        "meeting_id": mid,
                        "expected_generation": expected,
                        "generation": new_generation,
                        "pack_key": candidate_key,
                        "previous_pack_key": previous_key,
                        "reused": False,
                        "meeting_chunk_count": len(prepared),
                        "content_hash": content_hash,
                        "fingerprint": content_hash,
                        "sha256": digest,
                        "bytes": len(compressed),
                        **stats,
                    },
                )
            except PackVersionChanged:
                try:
                    archive_r2.delete_archive_key(candidate_key)
                except Exception:
                    log.exception("Could not delete stale archive candidate %s", candidate_key)
                last_error = "pack version changed"
                log.info(
                    "Archive pack %s version %s was stale on attempt %s; reloading",
                    day,
                    expected,
                    attempt,
                )
                time.sleep(min(0.4, 0.05 * attempt))
                continue
            manifest = {
                "day": day,
                "generation": new_generation,
                "embedding_provider": stats["embedding_provider"],
                "embedding_model": stats["embedding_model"],
                "embedding_models": stats.get("embedding_models") or [],
                "single_provider": bool(stats.get("single_provider")),
                "meeting_count": stats["meeting_count"],
                "packed_meetings": stats["packed_meetings"],
                "held_out": stats["held_out"],
                "chunk_count": stats["chunk_count"],
                "pack_key": candidate_key,
                "sha256": digest,
                "bytes": len(compressed),
                "built_at": datetime.now(timezone.utc).isoformat(),
            }
            archive_r2.put_archive_bytes(
                key=f"archive/days/{day}/manifest.json",
                data=json.dumps(manifest, separators=(",", ":")).encode("utf-8"),
                content_type="application/json",
            )
            if previous_key and previous_key != candidate_key:
                try:
                    archive_r2.delete_archive_key(previous_key)
                except Exception:
                    log.exception("Could not delete previous archive pack %s", previous_key)
            return {
                "ok": True,
                "reused": False,
                "meeting_id": mid,
                "day": day,
                "meeting_chunk_count": len(prepared),
                "generation": new_generation,
                "attempts": attempt,
                "content_hash": content_hash,
                "pack_published": True,
                **manifest,
            }
        except PackVersionChanged:
            last_error = "pack version changed"
            continue
        except Exception as exc:
            last_error = str(exc)[:500]
            log.exception("Archive pack merge failed for %s on %s", mid, day)
            try:
                archive_r2.delete_archive_key(candidate_key)
            except Exception:
                pass
            if attempt >= _MAX_ATTEMPTS:
                break
    return {"ok": False, "meeting_id": mid, "day": day, "error": last_error}
