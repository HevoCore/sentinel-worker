"""Keyword transcript search for the intelligence one-off.

Command stores the global pack (phrases + precomputed variants). The worker
fetches that pack and matches needles against the transcript already in memory.
Do not morph or synonym-expand here.
"""

from __future__ import annotations

import logging
import re
from typing import Any

log = logging.getLogger(__name__)

MATCH_EXACT = "exact"
MATCH_FUZZY = "fuzzy"
MATCH_CONTEXT = "context"

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9/-]{1,}")
_SPEAKER_RE = re.compile(
    r"(?:^|\n)\s*([A-Z][A-Za-z][A-Za-z .,'-]{0,48}?):\s+",
)
_DEFAULT_CUES = (
    "rfp",
    "rfq",
    "solicitation",
    "procurement",
    "purchasing",
    "bid",
    "contract",
    "funding",
    "budget",
    "quote",
    "vendor",
    "award",
    "cip",
)


def normalize_phrase(value: str) -> str:
    return " ".join((value or "").strip().split())


def phrase_key(value: str) -> str:
    return normalize_phrase(value).lower()


def fetch_keyword_pack(
    *,
    url: str,
    token: str,
    worker_id: str,
) -> dict[str, Any]:
    """GET the Command pack. Empty phrases is a valid response."""
    import httpx

    if not url:
        raise RuntimeError("keywords_url is missing")
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Worker-Id": worker_id,
    }
    with httpx.Client(timeout=60.0) as client:
        response = client.get(url, headers=headers)
    if response.status_code >= 400:
        raise RuntimeError(
            f"Command keyword pack returned {response.status_code}: {response.text[:300]}"
        )
    body = response.json()
    if not isinstance(body, dict):
        raise RuntimeError("Command keyword pack was not an object")
    phrases = body.get("phrases") if isinstance(body.get("phrases"), list) else []
    cues = body.get("cues") if isinstance(body.get("cues"), list) else list(_DEFAULT_CUES)
    return {"phrases": phrases, "cues": cues}


def pages_text(pages: list[tuple[int, str]]) -> str:
    """Full transcript text for keyword search (not the LLM excerpt cap)."""
    parts: list[str] = []
    for number, raw in pages:
        piece = " ".join(str(raw or "").split())
        if piece:
            parts.append(piece)
    return " ".join(parts)


def page_number_for(pages: list[tuple[int, str]], needle: str) -> int:
    needle_l = (needle or "").lower()
    if len(needle_l) < 2:
        return 1
    for number, raw in pages:
        if needle_l in " ".join(str(raw or "").split()).lower():
            return int(number or 1)
    return int(pages[0][0] if pages else 1)


def extract_speaker(text: str) -> str | None:
    match = _SPEAKER_RE.search(text or "")
    if not match:
        return None
    name = " ".join(match.group(1).split()).strip(" -,")
    if len(name) < 2 or name.lower() in {"ok", "yes", "so", "and", "well", "now", "then"}:
        return None
    return name[:80]


def excerpt_around(text: str, phrase: str, *, max_len: int = 520) -> str:
    hay = " ".join((text or "").split())
    needle = normalize_phrase(phrase).lower()
    lowered = hay.lower()
    idx = lowered.find(needle) if needle else -1
    if idx < 0:
        for tok in _WORD_RE.findall(needle):
            idx = lowered.find(tok)
            if idx >= 0:
                break
    if idx < 0:
        return hay[:max_len]
    start = max(0, idx - 140)
    end = min(len(hay), idx + max(len(needle), 12) + 140)
    excerpt = hay[start:end]
    if start > 0:
        excerpt = "…" + excerpt.lstrip()
    if end < len(hay):
        excerpt = excerpt.rstrip() + "…"
    return excerpt[:max_len]


def match_transcript_with_pack(
    text: str,
    pack: dict[str, Any],
    *,
    pages: list[tuple[int, str]] | None = None,
) -> list[dict[str, Any]]:
    """Search one transcript using only needles already stored in the pack."""
    hay = " ".join((text or "").split())
    lowered = hay.lower()
    if len(lowered) < 2:
        return []
    cues = [
        str(c).lower()
        for c in (pack.get("cues") or _DEFAULT_CUES)
        if str(c).strip()
    ]
    hits: list[dict[str, Any]] = []
    for raw in pack.get("phrases") or []:
        if not isinstance(raw, dict):
            continue
        phrase = normalize_phrase(str(raw.get("phrase") or ""))
        if len(phrase) < 2:
            continue
        kind = _kind_from_needles(raw, lowered, cues)
        if kind is None:
            continue
        excerpt = excerpt_around(hay, phrase)
        page = page_number_for(pages or [], phrase) if pages else 1
        hits.append(
            {
                "phrase": phrase,
                "phrase_key": str(raw.get("phrase_key") or phrase_key(phrase)),
                "match_kind": kind,
                "excerpt": excerpt,
                "page_number": page,
                "speaker": extract_speaker(hay) or extract_speaker(excerpt),
            }
        )
    return hits


def search_meeting_keywords(
    pages: list[tuple[int, str]],
    *,
    keywords_url: str,
    token: str,
    worker_id: str,
) -> dict[str, Any]:
    """Fetch pack + match. Never raises into the caller — returns keyword_error instead."""
    try:
        if not keywords_url:
            return {"keyword_matches": [], "keyword_error": ""}
        pack = fetch_keyword_pack(url=keywords_url, token=token, worker_id=worker_id)
        if not pack.get("phrases"):
            return {"keyword_matches": [], "keyword_error": ""}
        text = pages_text(pages)
        matches = match_transcript_with_pack(text, pack, pages=pages)
        return {"keyword_matches": matches, "keyword_error": ""}
    except Exception as exc:
        log.exception("Keyword search failed")
        return {"keyword_matches": [], "keyword_error": str(exc)[:500]}


def _kind_from_needles(
    item: dict[str, Any], hay: str, cues: list[str]
) -> str | None:
    if any(
        needle and str(needle).lower() in hay
        for needle in (item.get("exact") or [])
        if len(str(needle)) >= 2
    ):
        return MATCH_EXACT
    if any(
        needle and str(needle).lower() in hay
        for needle in (item.get("fuzzy") or [])
        if len(str(needle)) >= 2
    ):
        return MATCH_FUZZY
    context_needles = [
        str(n).lower()
        for n in (item.get("context") or [])
        if len(str(n).strip()) >= 3
    ]
    if any(needle in hay for needle in context_needles):
        return MATCH_CONTEXT
    tokens = _WORD_RE.findall(str(item.get("phrase") or "").lower())
    for term in tokens or [str(item.get("phrase") or "").lower()]:
        idx = hay.find(term)
        if idx < 0 or len(term) < 2:
            continue
        span = hay[max(0, idx - 90) : idx + len(term) + 90]
        if any(cue in span for cue in cues):
            return MATCH_CONTEXT
    return None
