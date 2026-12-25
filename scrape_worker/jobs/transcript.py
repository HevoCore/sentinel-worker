"""Fetch YouTube transcript cues, render a PDF, and upload it to Command."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from io import BytesIO
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

import httpx

log = logging.getLogger(__name__)

_DEFAULT_AUTO_SINCE = "2026-11-30"


def _meeting_on_or_after_auto_since(scheduled_at: Any) -> bool:
    """Post-transcript intelligence only for meetings on/after the auto cutoff."""
    day = str(scheduled_at or "").strip()[:10]
    if len(day) != 10:
        return False
    cutoff = (os.environ.get("INTELLIGENCE_AUTO_SINCE") or _DEFAULT_AUTO_SINCE).strip()
    if len(cutoff) != 10:
        cutoff = _DEFAULT_AUTO_SINCE
    return day >= cutoff

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_JSON_PATTERNS = {
    "visitor_data": re.compile(r'"VISITOR_DATA":"([^"]+)"'),
    "client_version": re.compile(r'"INNERTUBE_CLIENT_VERSION":"([^"]+)"'),
}
_PANEL_PARAMS_RE = re.compile(
    r'"contentSourcePanelIdentifier":\{"surface":"ENGAGEMENT_PANEL_SURFACE_WATCH",'
    r'"tag":"PAmodern_transcript_view"\},"globalConfiguration":\{"params":"([^"]+)"'
)
_BOT_CHALLENGE_RE = re.compile(
    r"unusual traffic|recaptcha|our systems have detected|please show you.?re not a robot",
    re.IGNORECASE,
)


class TranscriptError(RuntimeError):
    """A transcript could not be fetched or uploaded."""

    def __init__(
        self,
        message: str,
        *,
        rate_limited: bool = False,
        reason: str | None = None,
        blocked: bool = False,
        providers: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited
        # Structured code: captcha_blocked | no_captions | rate_limited |
        # provider_unpaid | provider_error | error
        if reason:
            self.reason = reason
        elif blocked:
            self.reason = "captcha_blocked"
        elif rate_limited:
            self.reason = "rate_limited"
        else:
            self.reason = "error"
        self.blocked = blocked or self.reason == "captcha_blocked"
        self.providers = providers or {}


def extract_video_id(video_id: str | None, video_url: str | None) -> str:
    candidate = (video_id or "").strip()
    if _VIDEO_ID_RE.fullmatch(candidate):
        return candidate

    raw_url = (video_url or "").strip()
    if raw_url:
        parsed = urlparse(raw_url)
        if parsed.hostname in {"youtu.be", "www.youtu.be"}:
            candidate = parsed.path.strip("/").split("/", 1)[0]
        elif parsed.hostname and parsed.hostname.endswith("youtube.com"):
            candidate = (parse_qs(parsed.query).get("v") or [""])[0]
            if not candidate and parsed.path.startswith("/shorts/"):
                candidate = parsed.path.split("/")[2]
    if not _VIDEO_ID_RE.fullmatch(candidate):
        raise TranscriptError("A valid 11-character YouTube video_id is required")
    return candidate


def _walk(value: Any) -> Iterator[Any]:
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _simple_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("simpleText"), str):
        return value["simpleText"]
    runs = value.get("runs")
    if isinstance(runs, list):
        return "".join(str(run.get("text") or "") for run in runs if isinstance(run, dict))
    return ""


def _timestamp_seconds(value: str) -> float:
    parts = value.strip().split(":")
    try:
        total = 0.0
        for part in parts:
            total = total * 60 + float(part)
        return total
    except ValueError:
        return 0.0


def _parse_panel_cues(data: dict[str, Any]) -> list[dict[str, Any]]:
    cues: list[dict[str, Any]] = []
    for node in _walk(data):
        if not isinstance(node, dict):
            continue
        item = node.get("timelineItemViewModel")
        if not isinstance(item, dict):
            continue

        timestamp = _simple_text(item.get("timestamp"))
        text = ""
        content_items = item.get("contentItems")
        if isinstance(content_items, list):
            for content in content_items:
                if not isinstance(content, dict):
                    continue
                segment = content.get("transcriptSegmentViewModel")
                if isinstance(segment, dict):
                    text = _simple_text(segment)
                    if text:
                        break
        if not text:
            continue

        start = _timestamp_seconds(timestamp)
        for child in _walk(node):
            if isinstance(child, dict):
                endpoint = child.get("watchEndpoint")
                if isinstance(endpoint, dict) and endpoint.get("startTimeSeconds") is not None:
                    try:
                        start = float(endpoint["startTimeSeconds"])
                    except (TypeError, ValueError):
                        pass
                    break
        cues.append({"start": start, "text": text.strip()})
    return _with_cue_durations(cues)


def _with_cue_durations(cues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fill missing duration as gap to next cue start (last cue left without duration)."""
    out: list[dict[str, Any]] = []
    for idx, cue in enumerate(cues):
        row = {
            "start": float(cue.get("start") or 0),
            "text": str(cue.get("text") or "").strip(),
        }
        if not row["text"]:
            continue
        duration = cue.get("duration")
        if duration is None and idx + 1 < len(cues):
            try:
                nxt = float(cues[idx + 1].get("start") or 0)
                gap = nxt - row["start"]
                if gap > 0:
                    duration = gap
            except (TypeError, ValueError):
                duration = None
        if duration is not None:
            try:
                row["duration"] = float(duration)
            except (TypeError, ValueError):
                pass
        out.append(row)
    return out


def _is_bot_challenge(response: httpx.Response) -> bool:
    """True when YouTube/Google served a captcha or sorry-page instead of watch HTML.

    httpx follow_redirects=True turns the original 429 into a 200 on
    google.com/sorry/index, so callers must inspect the final URL and history.
    """
    urls = [str(response.url), *(str(step.url) for step in response.history)]
    if any("google.com/sorry" in url or "/sorry/index" in url for url in urls):
        return True
    if any(step.status_code in {403, 429} for step in response.history):
        return True
    snippet = response.text[:12_000]
    return bool(_BOT_CHALLENGE_RE.search(snippet))


def _build_panel_params(video_id: str) -> str:
    """
    Serialize the get_panel params proto: field 149 { 1: video_id, 3: 1 }.

    Older watch pages only ship the legacy searchable-transcript endpoint, so the
    modern params cannot always be scraped from the HTML.
    """
    inner = b"\x0a" + bytes([len(video_id)]) + video_id.encode("ascii") + b"\x18\x01"
    raw = b"\xaa\x09" + bytes([len(inner)]) + inner
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def fetch_innertube_panel(video_id: str, *, timezone: str = "America/New_York") -> list[dict[str, Any]]:
    """Use the modern Show transcript get_panel request."""
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    with httpx.Client(timeout=45.0, follow_redirects=True, headers=headers) as client:
        watch = client.get(watch_url)
        if watch.status_code in {403, 429} or _is_bot_challenge(watch):
            raise TranscriptError(
                "YouTube captcha / sorry page blocked the watch request",
                reason="captcha_blocked",
                rate_limited=True,
                blocked=True,
            )
        watch.raise_for_status()

        visitor_match = _JSON_PATTERNS["visitor_data"].search(watch.text)
        version_match = _JSON_PATTERNS["client_version"].search(watch.text)
        visitor_data = visitor_match.group(1) if visitor_match else ""
        client_version = version_match.group(1) if version_match else "2.20260728.01.00"
        if not visitor_data and "ytInitialData" not in watch.text:
            raise TranscriptError(
                "YouTube watch HTML had no ytInitialData (blocked or consent page)",
                reason="captcha_blocked",
                rate_limited=True,
                blocked=True,
            )

        context = {
            "client": {
                "hl": "en",
                "gl": "US",
                "clientName": "WEB",
                "clientVersion": client_version,
                "visitorData": visitor_data,
                "userAgent": headers["User-Agent"],
                "platform": "DESKTOP",
                "timeZone": timezone,
            },
            "user": {"lockedSafetyMode": False},
            "request": {"useSsl": True},
        }

        candidates = [_build_panel_params(video_id)]
        panel_match = _PANEL_PARAMS_RE.search(watch.text)
        if panel_match and panel_match.group(1) not in candidates:
            candidates.append(panel_match.group(1))

        for params in candidates:
            response = client.post(
                "https://www.youtube.com/youtubei/v1/get_panel?prettyPrint=false",
                json={
                    "context": context,
                    "panelId": "PAmodern_transcript_view",
                    "params": params,
                },
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Visitor-Id": visitor_data,
                },
            )
            if response.status_code in {403, 429}:
                raise TranscriptError("YouTube rate limited get_panel", rate_limited=True)
            if response.status_code >= 400:
                continue
            cues = _parse_panel_cues(response.json())
            if cues:
                return cues

        raise TranscriptError(
            "YouTube get_panel returned no transcript cues",
            reason="no_captions",
        )


def fetch_transcript_api(
    video_id: str,
    api_key: str,
    *,
    language: str = "en",
) -> list[dict[str, Any]]:
    if not api_key:
        raise TranscriptError(
            "TRANSCRIPTAPI_API_KEY is not configured",
            reason="provider_error",
        )
    with httpx.Client(timeout=90.0, follow_redirects=True) as client:
        response = client.get(
            "https://transcriptapi.com/api/v2/youtube/transcript",
            params={
                "video_url": video_id,
                "language": language,
                "format": "json",
                "include_timestamp": "true",
            },
            headers={"Authorization": f"Bearer {api_key}"},
        )
    if response.status_code == 429:
        raise TranscriptError("TranscriptAPI rate limited the request", rate_limited=True)
    if response.status_code == 404:
        # 404 from TranscriptAPI means the video has no captions at all.
        raise TranscriptError(
            f"TranscriptAPI returned 404: {response.text[:200]}",
            reason="no_captions",
        )
    if response.status_code in {401, 402, 403}:
        raise TranscriptError(
            f"TranscriptAPI returned {response.status_code}: {response.text[:200]}",
            reason="provider_unpaid" if response.status_code == 402 else "provider_error",
        )
    if response.status_code >= 400:
        raise TranscriptError(
            f"TranscriptAPI returned {response.status_code}: {response.text[:200]}",
            reason="provider_error",
        )
    data = response.json()
    rows = data if isinstance(data, list) else data.get("transcript") or data.get("segments") or []
    cues = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        item: dict[str, Any] = {
            "start": float(row.get("start") or 0),
            "text": text,
        }
        if row.get("duration") is not None:
            try:
                item["duration"] = float(row["duration"])
            except (TypeError, ValueError):
                pass
        cues.append(item)
    if not cues:
        raise TranscriptError("TranscriptAPI returned no transcript cues", reason="no_captions")
    return _with_cue_durations(cues)


def _provider_snapshot(exc: BaseException) -> dict[str, Any]:
    return {
        "ok": False,
        "reason": getattr(exc, "reason", "error"),
        "error": str(exc),
        "blocked": bool(getattr(exc, "blocked", False)),
        "rate_limited": bool(getattr(exc, "rate_limited", False)),
    }


def _combine_transcript_failures(
    primary: BaseException,
    fallback: TranscriptError,
) -> TranscriptError:
    """Keep captcha / provider / no-captions distinct instead of mashing them."""
    primary_reason = getattr(primary, "reason", "error")
    fallback_reason = fallback.reason
    primary_blocked = bool(getattr(primary, "blocked", False)) or primary_reason == "captcha_blocked"
    providers = {
        "innertube": _provider_snapshot(primary),
        "transcriptapi": _provider_snapshot(fallback),
    }
    if primary_reason == "no_captions" and fallback_reason == "no_captions":
        reason = "no_captions"
    elif primary_blocked:
        reason = "captcha_blocked"
    elif primary_reason == "rate_limited" or fallback_reason == "rate_limited":
        reason = "rate_limited"
    elif fallback_reason in {"provider_unpaid", "provider_error"}:
        reason = fallback_reason
    elif primary_reason in {"provider_unpaid", "provider_error"}:
        reason = primary_reason
    else:
        reason = "error"
    rate_limited = reason in {"captcha_blocked", "rate_limited"} or bool(
        getattr(primary, "rate_limited", False) or fallback.rate_limited
    )
    message = (
        f"Innertube: {primary_reason} — {primary}. "
        f"TranscriptAPI: {fallback_reason} — {fallback}."
    )
    return TranscriptError(
        message,
        reason=reason,
        rate_limited=rate_limited,
        blocked=primary_blocked,
        providers=providers,
    )


def fetch_transcript(
    video_id: str,
    *,
    api_key: str,
    timezone: str = "America/New_York",
    language: str = "en",
) -> tuple[list[dict[str, Any]], str]:
    try:
        return fetch_innertube_panel(video_id, timezone=timezone), "youtube_innertube"
    except Exception as exc:
        log.warning("Innertube transcript failed video_id=%s: %s", video_id, exc)
        try:
            return (
                fetch_transcript_api(video_id, api_key, language=language),
                "transcriptapi",
            )
        except TranscriptError as fallback_exc:
            raise _combine_transcript_failures(exc, fallback_exc) from fallback_exc


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def build_pdf(
    cues: list[dict[str, Any]],
    *,
    title: str,
    video_id: str,
) -> bytes:
    try:
        from reportlab.lib.pagesizes import LETTER
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ModuleNotFoundError as exc:
        raise TranscriptError(
            "reportlab is not installed (pip install reportlab)"
        ) from exc

    buffer = BytesIO()
    styles = getSampleStyleSheet()
    document = SimpleDocTemplate(
        buffer,
        pagesize=LETTER,
        rightMargin=0.65 * inch,
        leftMargin=0.65 * inch,
        topMargin=0.65 * inch,
        bottomMargin=0.65 * inch,
        title=title,
        author="Sentinel",
    )
    story = [
        Paragraph(title or f"YouTube transcript {video_id}", styles["Title"]),
        Paragraph(f"Video ID: {video_id}", styles["Normal"]),
        Spacer(1, 0.2 * inch),
    ]
    wrote = False
    for cue in cues:
        text = str(cue.get("text") or "").strip()
        if not text:
            continue
        wrote = True
        timestamp = _format_timestamp(float(cue.get("start") or 0))
        escaped = (
            text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        story.append(Paragraph(f"<b>{timestamp}</b> &nbsp; {escaped}", styles["BodyText"]))
        story.append(Spacer(1, 0.06 * inch))
    if not wrote:
        raise TranscriptError("Cannot build a PDF from an empty transcript")
    document.build(story)
    return buffer.getvalue()


def upload_pdf(
    *,
    url: str,
    token: str,
    worker_id: str,
    pdf: bytes,
    meeting_id: str | None,
    video_id: str,
    language: str,
    cues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not url:
        raise TranscriptError("Transcript callback_url is missing")
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Worker-Id": worker_id,
    }
    data: dict[str, str] = {
        "meeting_id": meeting_id or "",
        "video_id": video_id,
        "language": language,
    }
    if cues:
        # Command persists timed segments for public-feed clips.
        data["cues"] = json.dumps(
            [
                {
                    "start": float(c.get("start") or 0),
                    "text": str(c.get("text") or ""),
                    **(
                        {"duration": float(c["duration"])}
                        if c.get("duration") is not None
                        else {}
                    ),
                }
                for c in cues
                if str(c.get("text") or "").strip()
            ],
            separators=(",", ":"),
        )
    files = {"file": (f"{video_id}.pdf", pdf, "application/pdf")}
    with httpx.Client(timeout=180.0) as client:
        response = client.post(url, headers=headers, data=data, files=files)
    if response.status_code == 429:
        raise TranscriptError("Command rate limited transcript upload", rate_limited=True)
    if response.status_code >= 400:
        raise TranscriptError(
            f"Command transcript upload returned {response.status_code}: {response.text[:300]}"
        )
    try:
        stored = response.json()
    except Exception:
        stored = {}
    return stored if isinstance(stored, dict) else {}


def post_failure(
    *,
    url: str,
    token: str,
    worker_id: str,
    meeting_id: str | None,
    video_id: str | None,
    error: str,
    rate_limited: bool,
    reason: str | None = None,
    blocked: bool = False,
    providers: dict[str, Any] | None = None,
) -> None:
    if not url:
        log.error("Transcript fail_url missing: %s", error)
        return
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Worker-Id": worker_id,
        "Content-Type": "application/json",
    }
    resolved_reason = reason or (
        "captcha_blocked" if blocked else ("rate_limited" if rate_limited else "error")
    )
    body = {
        "worker_id": worker_id,
        "meeting_id": meeting_id,
        "video_id": video_id,
        "error": error,
        "rate_limited": rate_limited or resolved_reason in {"captcha_blocked", "rate_limited"},
        "blocked": blocked or resolved_reason == "captcha_blocked",
        "reason": resolved_reason,
    }
    if providers:
        body["providers"] = providers
    try:
        with httpx.Client(timeout=90.0) as client:
            response = client.post(url, headers=headers, json=body)
        if response.status_code >= 400:
            log.error("Transcript fail callback returned %s: %s", response.status_code, response.text[:300])
    except Exception:
        log.exception("Transcript fail callback failed")


def run_transcript_job(payload: dict[str, Any], env: dict[str, str], worker_id: str) -> dict[str, Any]:
    video_id = extract_video_id(payload.get("video_id"), payload.get("video_url"))
    api_key = (
        env.get("TRANSCRIPTAPI_API_KEY")
        or env.get("TRANSCRIPTAPI_KEY")
        or ""
    ).strip()
    cues, provider = fetch_transcript(
        video_id,
        api_key=api_key,
        timezone=str(payload.get("timezone") or "America/New_York"),
        language=str(payload.get("language") or "en"),
    )
    pdf = build_pdf(
        cues,
        title=str(payload.get("title") or f"YouTube transcript {video_id}"),
        video_id=video_id,
    )
    stored = upload_pdf(
        url=str(payload.get("callback_url") or ""),
        token=env.get("WORKER_SHARED_TOKEN") or env.get("WORKER_TOKEN") or "",
        worker_id=worker_id,
        pdf=pdf,
        meeting_id=payload.get("meeting_id"),
        video_id=video_id,
        language=str(payload.get("language") or "en"),
        cues=cues,
    )
    transcript_url = str((stored or {}).get("transcript_url") or "")
    if _meeting_on_or_after_auto_since(payload.get("scheduled_at")):
        intelligence = _post_derived_intelligence(
            payload,
            env,
            worker_id=worker_id,
            video_id=video_id,
            transcript_url=transcript_url,
        )
    else:
        intelligence = {
            "intelligence": "skipped",
            "intelligence_reason": "before_auto_cutoff",
        }
    return {
        "worker_id": worker_id,
        "ok": True,
        "load_type": "transcript",
        "job_id": payload.get("job_id"),
        "meeting_id": payload.get("meeting_id"),
        "video_id": video_id,
        "provider": provider,
        "cue_count": len(cues),
        "coordinator_relayed": True,
        "terminal": True,
        **intelligence,
    }


def _passages_hash(passages: list[dict[str, Any]]) -> str:
    """Hash passage text the same way Command stores it in the day pack."""
    import hashlib

    digest = hashlib.sha256()
    for index, item in enumerate(passages):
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


def _passages(
    pages: list[Any],
    embed_key: str,
    meeting_id: str,
    packed_content_hash: str = "",
    embedding_runtimes: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Embedded passages, or the plain passages and the reason when embedding is unavailable.

    When the archive already holds this transcript's content hash, the passages
    are returned unchanged and the embedding call is skipped.
    """
    from jobs.intelligence_extract import embed_passages, split_passages

    passages = split_passages(pages)
    content_hash = _passages_hash(passages)
    if packed_content_hash and packed_content_hash == content_hash:
        log.info("Skipping passage embeddings for %s; archive hash matches", meeting_id)
        return [], "", content_hash
    runtimes = [item for item in (embedding_runtimes or []) if isinstance(item, dict) and item.get("api_key")]
    if not embed_key and not runtimes:
        log.warning("No embedding key; sending %s keyword-only passages for %s", len(passages), meeting_id)
        return passages, "no embedding key", content_hash
    try:
        return embed_passages(passages, api_key=embed_key, runtimes=runtimes or None), "", content_hash
    except Exception as exc:
        log.exception("Passage embeddings failed for %s; sending keyword-only passages", meeting_id)
        return passages, f"embedding failed: {exc}"[:500], content_hash


def _archive_urls(payload: dict[str, Any], *, intelligence_url: str = "") -> tuple[str, str]:
    snapshot = str(payload.get("archive_snapshot_url") or "").strip()
    publish = str(payload.get("archive_publish_url") or "").strip()
    if snapshot and publish:
        return snapshot, publish
    day = str(payload.get("scheduled_at") or "").strip()[:10]
    intel = (intelligence_url or _intelligence_url(payload)).rstrip("/")
    suffix = "/v1/workers/intelligence"
    if len(day) == 10 and intel.endswith(suffix):
        base = intel[: -len(suffix)]
        return (
            f"{base}/v1/workers/archive/days/{day}",
            f"{base}/v1/workers/archive/days/{day}/publish",
        )
    return snapshot, publish


def _publish_passages(
    *,
    payload: dict[str, Any],
    env: dict[str, str],
    worker_id: str,
    meeting_id: str,
    intelligence_url: str,
    chunks: list[dict[str, Any]],
    content_hash: str,
    passages_unchanged: bool,
) -> dict[str, Any]:
    """Write this meeting into the day pack, then return metrics Command can record."""
    if passages_unchanged:
        return {
            "chunks": [],
            "content_hash": content_hash,
            "passages_unchanged": True,
            "pack_published": False,
        }
    if not chunks:
        return {
            "chunks": [],
            "content_hash": content_hash,
            "passages_unchanged": False,
            "pack_published": False,
        }
    from jobs.archive_pack import publish_meeting_pack

    snapshot_url, publish_url = _archive_urls(payload, intelligence_url=intelligence_url)
    token = env.get("WORKER_SHARED_TOKEN") or env.get("WORKER_TOKEN") or ""
    packed = publish_meeting_pack(
        meeting_id=meeting_id,
        day=str(payload.get("scheduled_at") or ""),
        title=str(payload.get("title") or meeting_id),
        chunks=chunks,
        snapshot_url=snapshot_url,
        publish_url=publish_url,
        token=token,
        worker_id=worker_id,
        embedding_provider=next(
            (
                str(item.get("_embedding_provider") or item.get("embedding_provider") or "")
                for item in chunks
                if isinstance(item, dict)
                and (item.get("_embedding_provider") or item.get("embedding_provider"))
            ),
            "",
        ),
        embedding_model=next(
            (
                str(item.get("_embedding_model") or item.get("embedding_model") or "")
                for item in chunks
                if isinstance(item, dict)
                and (item.get("_embedding_model") or item.get("embedding_model"))
            ),
            "",
        ),
    )
    if not packed.get("ok"):
        raise RuntimeError(str(packed.get("error") or "archive pack publish failed"))
    return {
        "chunks": [],
        "content_hash": packed.get("content_hash") or content_hash,
        "passages_unchanged": bool(packed.get("reused")),
        "pack_published": True,
        "pack_key": packed.get("pack_key") or "",
        "pack_generation": int(packed.get("generation") or 0),
        "pack_bytes": int(packed.get("bytes") or 0),
        "meeting_count": int(packed.get("meeting_count") or 0),
        "pack_chunk_count": int(packed.get("chunk_count") or 0),
        "meeting_chunk_count": int(packed.get("meeting_chunk_count") or len(chunks)),
        "packed_meetings": int(packed.get("packed_meetings") or 0),
        "held_out": int(packed.get("held_out") or 0),
        "embedding_provider": str(packed.get("embedding_provider") or ""),
        "embedding_model": str(packed.get("embedding_model") or ""),
        "fingerprint": str(packed.get("content_hash") or content_hash),
    }


def _intelligence_url(payload: dict[str, Any]) -> str:
    explicit = str(payload.get("intelligence_url") or "").strip()
    if explicit:
        return explicit
    callback = str(payload.get("callback_url") or "").strip()
    suffix = "/v1/workers/transcripts"
    if callback.endswith(suffix):
        return callback[: -len(suffix)] + "/v1/workers/intelligence"
    return ""


def _keywords_url(payload: dict[str, Any], *, intelligence_url: str = "") -> str:
    explicit = str(payload.get("keywords_url") or "").strip()
    if explicit:
        return explicit
    intel = (intelligence_url or _intelligence_url(payload)).rstrip("/")
    suffix = "/v1/workers/intelligence"
    if intel.endswith(suffix):
        return intel[: -len(suffix)] + "/v1/workers/watch-keywords"
    return ""


def _post_derived_intelligence(
    payload: dict[str, Any],
    env: dict[str, str],
    *,
    worker_id: str,
    video_id: str,
    transcript_url: str,
) -> dict[str, Any]:
    """Download the R2 transcript, extract, and post derived rows to Command."""
    from jobs.intelligence_extract import (
        download_transcript_pages,
        extract_intelligence,
        normalize_llm_configs,
        post_intelligence,
    )
    from jobs.keyword_search import search_meeting_keywords

    meeting_id = str(payload.get("meeting_id") or "").strip()
    url = _intelligence_url(payload)
    keywords_url = _keywords_url(payload, intelligence_url=url)
    include_passages = bool(payload.get("include_passages"))
    passages_only = bool(payload.get("passages_only"))
    llm_configs = normalize_llm_configs(payload.get("llm"), env=env)
    # Passage embeddings still need an OpenAI-compatible embedding key.
    embed_key = next(
        (
            str(cfg.get("api_key") or "")
            for cfg in llm_configs
            if str(cfg.get("provider") or "") in {"", "openai", "azure_openai", "gemini"}
        ),
        "",
    ) or (env.get("OPENAI_API_KEY") or "").strip()
    if not meeting_id or not url or not transcript_url:
        return {"intelligence": "skipped"}
    if not passages_only and not llm_configs:
        return {"intelligence": "skipped"}
    token = env.get("WORKER_SHARED_TOKEN") or env.get("WORKER_TOKEN") or ""
    from gemini_limit import bind_command

    acquire = str(payload.get("gemini_acquire_url") or "").strip()
    settle = str(payload.get("gemini_settle_url") or "").strip()
    if not acquire and url.endswith("/v1/workers/intelligence"):
        acquire = url[: -len("/v1/workers/intelligence")] + "/v1/workers/gemini/acquire"
        settle = url[: -len("/v1/workers/intelligence")] + "/v1/workers/gemini/settle"
    bind_command(acquire_url=acquire, settle_url=settle, token=token, worker_id=worker_id)
    if not passages_only:
        try:
            post_intelligence(
                url=url,
                token=token,
                worker_id=worker_id,
                meeting_id=meeting_id,
                payload={"status": "generating"},
            )
        except Exception:
            log.exception("Could not mark intelligence generation started for %s", meeting_id)
    try:
        pages = download_transcript_pages(transcript_url)
        packed_hash = str(payload.get("packed_content_hash") or "").strip()
        embedding_runtimes = payload.get("embedding_runtimes") if isinstance(payload.get("embedding_runtimes"), list) else []
        if passages_only:
            chunks, passages_error, content_hash = _passages(
                pages, embed_key, meeting_id, packed_hash, embedding_runtimes
            )
            derived = {
                "passages_only": True,
                "passages_error": passages_error,
                **_publish_passages(
                    payload=payload,
                    env=env,
                    worker_id=worker_id,
                    meeting_id=meeting_id,
                    intelligence_url=url,
                    chunks=chunks,
                    content_hash=content_hash,
                    passages_unchanged=bool(packed_hash and packed_hash == content_hash),
                ),
            }
        else:
            derived = extract_intelligence(
                pages=pages,
                title=str(payload.get("title") or f"YouTube transcript {video_id}"),
                location_name=str(payload.get("location_name") or ""),
                meeting_name=str(payload.get("title") or ""),
                session_date=str(payload.get("scheduled_at") or ""),
                llm_configs=llm_configs,
                signal_prompt=str(payload.get("signal_prompt") or "") or None,
                metadata=payload.get("meeting_metadata") if isinstance(payload.get("meeting_metadata"), dict) else None,
            )
            derived.pop("raw_events", None)
            if include_passages:
                chunks, passages_error, content_hash = _passages(
                    pages, embed_key, meeting_id, packed_hash, embedding_runtimes
                )
                derived.update(
                    _publish_passages(
                        payload=payload,
                        env=env,
                        worker_id=worker_id,
                        meeting_id=meeting_id,
                        intelligence_url=url,
                        chunks=chunks,
                        content_hash=content_hash,
                        passages_unchanged=bool(packed_hash and packed_hash == content_hash),
                    )
                )
                derived["passages_error"] = passages_error
            else:
                # Command only records pack metrics when chat requested passages.
                derived["chunks"] = []
            keyword_result = search_meeting_keywords(
                pages,
                keywords_url=keywords_url,
                token=token,
                worker_id=worker_id,
            )
            derived["keyword_matches"] = keyword_result.get("keyword_matches") or []
            derived["keyword_error"] = str(keyword_result.get("keyword_error") or "")
        pages = []
        derived["llm_configured"] = [
            {
                "role": str(cfg.get("role") or ("primary" if index == 0 else "secondary")),
                "provider": str(cfg.get("provider") or ""),
                "model": str(cfg.get("model") or ""),
                "position": index + 1,
            }
            for index, cfg in enumerate(llm_configs)
        ]
        post_intelligence(
            url=url,
            token=token,
            worker_id=worker_id,
            meeting_id=meeting_id,
            payload=derived,
        )
    except Exception as exc:
        log.exception("Intelligence extraction was not posted for %s", meeting_id)
        from jobs.intelligence_extract import describe_provider_error

        described = describe_provider_error(exc)
        error = described["error"][:2000]
        status_code = described["error_code"] or getattr(exc, "status_code", None)
        tried = getattr(exc, "llm_tried", None)
        fail_payload: dict[str, Any] = {
            "status": "failed",
            "error": error,
            "error_message": described["error_message"][:2000],
        }
        if status_code:
            fail_payload["error_code"] = str(status_code)
        if not (isinstance(tried, list) and tried):
            tried = [
                {
                    "role": str(cfg.get("role") or ("primary" if index == 0 else "secondary")),
                    "provider": str(cfg.get("provider") or ""),
                    "model": str(cfg.get("model") or ""),
                    "position": index + 1,
                    "ok": False,
                    "called": False,
                    "error": error,
                    "error_code": str(status_code or ""),
                    "error_message": described["error_message"][:2000],
                    "status_code": str(status_code or ""),
                    "status_message": described["error_message"][:2000],
                    "failover": "skipped",
                    "failover_reason": "The run failed before this provider was called.",
                }
                for index, cfg in enumerate(llm_configs)
            ]
        fail_payload["llm_configured"] = [
            {
                "role": str(cfg.get("role") or ("primary" if index == 0 else "secondary")),
                "provider": str(cfg.get("provider") or ""),
                "model": str(cfg.get("model") or ""),
                "position": index + 1,
            }
            for index, cfg in enumerate(llm_configs)
        ]
        if isinstance(tried, list) and tried:
            fail_payload["llm_tried"] = tried
            last = tried[-1] if isinstance(tried[-1], dict) else {}
            fail_payload["provider"] = str(last.get("provider") or "")
            fail_payload["model"] = str(last.get("model") or "")
        try:
            post_intelligence(
                url=url,
                token=token,
                worker_id=worker_id,
                meeting_id=meeting_id,
                payload=fail_payload,
            )
        except Exception:
            log.exception("Could not mark intelligence generation failed for %s", meeting_id)
        return {"intelligence": "failed", "intelligence_error": error}
    return {
        "intelligence": "posted",
        "intelligence_events": len(derived.get("events") or []),
        "intelligence_chunks": len(derived.get("chunks") or []),
        "intelligence_keyword_hits": len(derived.get("keyword_matches") or []),
        "passages_only": passages_only,
        "llm_provider": derived.get("provider"),
        "llm_model": derived.get("model"),
    }


def run_intelligence_job(payload: dict[str, Any], env: dict[str, str], worker_id: str) -> dict[str, Any]:
    """Download one stored transcript from R2 and post the derived rows."""
    posted = _post_derived_intelligence(
        payload,
        env,
        worker_id=worker_id,
        video_id=str(payload.get("video_id") or ""),
        transcript_url=str(payload.get("transcript_url") or ""),
    )
    return {
        "worker_id": worker_id,
        "ok": posted.get("intelligence") == "posted",
        "load_type": "intelligence",
        "job_id": payload.get("job_id"),
        "meeting_id": payload.get("meeting_id"),
        "coordinator_relayed": True,
        "terminal": True,
        **posted,
    }
