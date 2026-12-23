"""Language routing, clip windows and derived legacy fields for v2 events."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from jobs.signals.transcript_index import TranscriptIndex

CLIP_PAD_BEFORE = 30
CLIP_PAD_AFTER = 45
CLIP_VOTE_SEARCH = 180
CLIP_VOTE_TAIL = 10

_STOPWORDS = {
    "en": {"the", "and", "of", "to", "is", "that", "for", "we", "this", "with", "you", "on", "are", "have", "be", "it", "will", "our"},
    "es": {"el", "la", "los", "las", "de", "que", "y", "en", "es", "para", "con", "por", "una", "del", "se", "lo", "muy", "pero"},
    "fr": {"le", "la", "les", "des", "est", "et", "que", "pour", "dans", "une", "du", "nous", "pas", "sur", "avec"},
    "pt": {"o", "os", "as", "do", "da", "que", "e", "para", "com", "uma", "não", "nos", "dos", "das", "em"},
    "de": {"der", "die", "das", "und", "ist", "nicht", "mit", "für", "auf", "wir", "ein", "eine", "zu", "den"},
}

VOTE = re.compile(
    r"all\s+(?:those\s+)?in\s+favou?r|\bayes?\b|\bnays?\b|motion\s+(?:carries|carried|passes|passed|fails|failed)|"
    r"\bpasses\b|\bunanimous(?:ly)?\b|roll\s+call|any\s+opposed|opposed\?|"
    r"(?:\b[A-Z][a-z]+,?\s+(?:yes|aye)\.?\s+){2,}|votos?\b|a\s+favor|aprobad[oa]",
    re.I,
)
_MOTION = re.compile(r"\b(?:move|moved|motion|second(?:ed)?|so\s+moved|moci[oó]n|secund)\b", re.I)


def detect_language(text: str) -> tuple[str, float]:
    words = re.findall(r"[a-záéíóúñçãõâêôàèìòùäöüß]+", (text or "").lower())
    if not words:
        return "en", 0.0
    scores = {lang: sum(1 for w in words if w in stops) for lang, stops in _STOPWORDS.items()}
    lang = max(scores, key=lambda key: scores[key])
    total = sum(scores.values()) or 1
    if scores[lang] == 0:
        return "en", 0.0
    return lang, round(scores[lang] / total, 2)


def route_language(event: dict[str, Any]) -> None:
    """Detect the quotes' language; non-English goes to translation review."""
    text = " ".join(ref["quote"] for ref in event["references"])
    lang, share = detect_language(text)
    event["language"] = lang
    event["language_confidence"] = share
    if lang != "en":
        if "interpreted_or_translated" not in event["flags"]:
            event["flags"].append("interpreted_or_translated")
        event["review_route"] = "translation"


def has_vote(text: str) -> bool:
    return bool(VOTE.search(text or ""))


def clip_windows(event: dict[str, Any], index: TranscriptIndex) -> None:
    """Pad each reference clip and extend a motion clip through its vote."""
    if not index.has_timestamps:
        return
    clips = []
    for ref in event["references"]:
        start, end = ref.get("start_sec"), ref.get("end_sec")
        if start is None:
            continue
        end = end if end is not None else start
        clip_start = max(0, int(start) - CLIP_PAD_BEFORE)
        clip_end = int(end) + CLIP_PAD_AFTER
        extended = False
        motion = ref["heading"].lower() in {"motion"} or _MOTION.search(ref["quote"])
        if motion and not has_vote(ref["quote"]) and ref.get("end_offset") is not None:
            found = index.search_after(VOTE, ref["end_offset"], CLIP_VOTE_SEARCH)
            vote_sec = index.seconds_after(found.end()) if found else None
            if vote_sec is not None:
                clip_end = max(clip_end, vote_sec + CLIP_VOTE_TAIL)
                extended = True
        ref["clip"] = {"start_sec": clip_start, "end_sec": clip_end, "extended_to_vote": extended}
        clips.append(ref["clip"])
    if clips:
        event["clip"] = dict(clips[0])


def legacy_fields(event: dict[str, Any]) -> dict[str, Any]:
    """excerpt / excerpts / page_number derived from the verified references."""
    refs = event["references"]
    excerpts = [ref["quote"] for ref in refs]
    page = next((ref.get("page_number") for ref in refs if ref.get("page_number")), None)
    return {"excerpt": excerpts[0] if excerpts else "", "excerpts": excerpts, "page_number": int(page or 1)}


def dedupe_key(event_type: str, title: str, excerpt: str) -> str:
    return hashlib.sha256(
        "|".join((event_type, title.lower(), excerpt[:120].lower())).encode("utf-8")
    ).hexdigest()
