"""Quote and claim validators for v2 signal events.

Quotes must exist in the transcript the model saw. Every number, date and
proper noun the summary or attributes state must appear in a kept quote.
"""

from __future__ import annotations

import re
from typing import Any

from jobs.signals.transcript_index import TranscriptIndex, normalize

QUOTE_MIN_SCORE = 90.0
CLAIM_PENALTY = 10

_SCALE = {
    "thousand": 1e3,
    "k": 1e3,
    "million": 1e6,
    "m": 1e6,
    "mm": 1e6,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
}
_NUMBER = re.compile(
    r"(?<![\w.])\$?\s?(\d(?:[\d,]*\d)?(?:\.\d+)?)(?:\s?(thousand|million|billion|mm|bn|k|m|b)\b)?(?:st|nd|rd|th)?",
    re.I,
)
_FISCAL = re.compile(r"\bFY\s?'?(\d{2,4})\b", re.I)
_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_DATE = re.compile(
    r"\b(" + "|".join(m.capitalize() for m in _MONTHS) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4})\b)?"
)
_PROPER = re.compile(r"\b([A-Z][\w'’&.-]*(?:\s+(?:of|and|the|de|la|&)?\s*[A-Z][\w'’&.-]*)*)")
_GENERIC = {
    "a", "an", "and", "the", "of", "de", "la", "&", "for", "to", "in", "on", "at", "by",
    "city", "county", "town", "village", "township", "borough", "state", "district", "school",
    "council", "board", "commission", "committee", "subcommittee", "department", "division",
    "office", "agency", "authority", "public", "works", "mayor", "staff", "director", "manager",
    "chair", "chairman", "commissioner", "commissioners", "member", "members", "trustee",
    "trustees", "resolution", "ordinance", "agenda", "item", "items", "motion", "vote",
    "fund", "funds", "plan", "program", "project", "projects", "phase", "phases", "fiscal",
    "year", "fy", "budget", "capital", "improvement", "improvements", "cip", "grant", "loan",
    "bond", "bonds", "avenue", "street", "road", "drive", "boulevard", "lane", "highway",
    "north", "south", "east", "west", "northeast", "northwest", "southeast", "southwest",
    "rfp", "rfq", "bid", "bids", "no", "it", "this", "that", "these", "they", "he", "she",
    "we", "i", "staff's", "general", "special", "regular", "meeting", "session", "hearing",
    "legislature", "legislative", "senate", "house", "representatives", "enhancement",
    "request", "requests", "water", "sewer", "plant", "system", "systems", "facility",
    "facilities", "center", "services", "service", "management", "database", "portal",
    "renovation", "addition", "warrant", "article", "replacement", "reconstruction",
    "rehabilitation", "construction", "design", "engineering", "contract", "contractor",
    "financing", "approval", "approved", "proposed", "requested", "discussed", "monday",
    "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", *_MONTHS,
}


def _as_number(raw: str, scale: str | None) -> tuple[str, float | None]:
    digits = raw.replace(",", "")
    try:
        value = float(digits)
    except ValueError:
        return digits, None
    if scale:
        value *= _SCALE.get(scale.lower(), 1.0)
    text = digits.rstrip("0").rstrip(".") if "." in digits else digits
    return text, value


def numbers_in(text: str) -> tuple[set[str], set[float]]:
    raws: set[str] = set()
    values: set[float] = set()
    for match in _NUMBER.finditer(text or ""):
        raw, value = _as_number(match.group(1), match.group(2))
        raws.add(raw)
        if value is not None:
            values.add(round(value, 2))
            plain = float(match.group(1).replace(",", ""))
            values.add(round(plain, 2))
    for match in _FISCAL.finditer(text or ""):
        year = match.group(1)
        raws.add(year)
        raws.add(year[-2:])
    return raws, values


def _number_claims(text: str) -> list[dict[str, Any]]:
    claims = []
    dates = [(m.start(), m.end()) for m in _DATE.finditer(text or "")]
    for match in _NUMBER.finditer(text or ""):
        if any(start <= match.start() < end for start, end in dates):
            continue
        raw, value = _as_number(match.group(1), match.group(2))
        if not raw or raw in {"0", "1"}:
            continue
        claims.append({"type": "amount", "value": match.group(0).strip(), "norm": raw, "number": value})
    for match in _FISCAL.finditer(text or ""):
        year = match.group(1)
        claims.append({"type": "date", "value": match.group(0), "norm": year, "alt": year[-2:]})
    return claims


def _date_claims(text: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "date",
            "value": match.group(0),
            "month": match.group(1).lower(),
            "day": match.group(2),
            "year": match.group(3),
        }
        for match in _DATE.finditer(text or "")
    ]


def _name_claims(text: str) -> list[dict[str, Any]]:
    claims = []
    for match in _PROPER.finditer(text or ""):
        phrase = match.group(1).strip(" .,'’")
        tokens = [tok for tok in re.split(r"[\s/-]+", phrase) if tok]
        specific = [
            tok.strip(".,'’").lower()
            for tok in tokens
            if tok.strip(".,'’").lower() not in _GENERIC and not tok[0].isdigit() and len(tok.strip(".,'’")) >= 3
        ]
        if specific:
            claims.append({"type": "name", "value": phrase, "tokens": specific})
    return claims


def extract_claims(summary: str, attributes: dict[str, Any]) -> list[dict[str, Any]]:
    """Numbers, dates and proper nouns stated in the summary or attributes."""
    claims: list[dict[str, Any]] = []
    sources = [("summary", summary)]
    for name in ("amount", "deadline", "actor"):
        if attributes.get(name):
            sources.append((f"attributes.{name}", str(attributes[name])))
    for where, text in sources:
        found = _number_claims(text) + _date_claims(text)
        if where in {"summary", "attributes.actor"}:
            found += _name_claims(text)
        for claim in found:
            claim["where"] = where
            claims.append(claim)
    return claims


def _token_supported(token: str, quote_words: set[str], quote_norm: str) -> bool:
    if token in quote_words:
        return True
    if token.endswith("s") and token[:-1] in quote_words:
        return True
    if len(token) >= 5:
        from rapidfuzz import fuzz

        return fuzz.partial_ratio(token, quote_norm) >= 85
    return False


def claim_supported(
    claim: dict[str, Any],
    quotes_text: str,
    *,
    metadata_text: str = "",
) -> bool:
    quote_norm = normalize(quotes_text)
    quote_words = set(quote_norm.split())
    raws, values = numbers_in(quotes_text)
    if claim["type"] in {"amount"} or "norm" in claim:
        if claim.get("norm") in raws or (claim.get("alt") and claim["alt"] in raws):
            return True
        number = claim.get("number")
        if number is not None and round(float(number), 2) in values:
            return True
        return False
    if claim["type"] == "date" and "month" in claim:
        if claim.get("year") and claim["year"] not in raws:
            return False
        return claim["month"] in quote_words and claim["day"] in raws
    if claim["type"] == "name":
        meta_words = set(normalize(metadata_text).split())
        return all(
            _token_supported(token, quote_words, quote_norm) or token in meta_words
            for token in claim["tokens"]
        )
    value = normalize(str(claim.get("value") or ""))
    if value in quote_norm:
        return True
    tokens = [tok for tok in value.split() if tok not in _GENERIC or len(tok) > 3]
    if not tokens:
        return True
    found = sum(1 for tok in tokens if _token_supported(tok, quote_words, quote_norm))
    return found / len(tokens) >= 0.8


def validate_quotes(
    event: dict[str, Any],
    index: TranscriptIndex,
    *,
    min_score: float = QUOTE_MIN_SCORE,
) -> dict[str, Any]:
    """Keep references found in the transcript; replace them with the verbatim span."""
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    seen_spans: list[tuple[int, int]] = []
    for ref in event["references"]:
        match = index.find(ref["quote"], min_score=min_score)
        if match is None:
            dropped.append({"heading": ref["heading"], "quote": ref["quote"][:300], "reason": "not_in_transcript"})
            continue
        if any(match.start < end and start < match.end for start, end in seen_spans):
            dropped.append({"heading": ref["heading"], "quote": ref["quote"][:300], "reason": "duplicate_passage"})
            continue
        seen_spans.append((match.start, match.end))
        kept.append(
            {
                "heading": ref["heading"],
                "quote": match.text,
                "match_score": match.score,
                "start_sec": match.start_sec if match.start_sec is not None else ref.get("start_sec"),
                "end_sec": match.end_sec if match.end_sec is not None else ref.get("end_sec"),
                "page_number": match.page_number,
                "offset": match.start,
                "end_offset": match.end,
            }
        )
    event["references"] = kept
    event.setdefault("validation", {})["quotes"] = {"kept": len(kept), "dropped": dropped}
    return event


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+(?=[A-Z\"“])", text or "") if part.strip()]


def validate_claims(event: dict[str, Any], *, metadata_text: str = "") -> dict[str, Any]:
    """Remove unsupported claims and charge evidence_support for each one."""
    quotes_text = " ".join(ref["quote"] for ref in event["references"])
    attributes = event["attributes"]
    found = extract_claims(event["summary"], attributes)
    for claim in event.get("claims") or []:
        index = claim.get("reference_index", -1)
        scoped = (
            event["references"][index]["quote"]
            if isinstance(index, int) and 0 <= index < len(event["references"])
            else quotes_text
        )
        item = {"type": claim["type"], "value": claim["value"], "where": "claims", "scoped_quote": scoped}
        dated = _date_claims(claim["value"])
        if dated:
            item.update({k: v for k, v in dated[0].items() if k in {"month", "day", "year"}})
            item["type"] = "date"
        elif claim["type"] == "amount" or re.search(r"\d", claim["value"]):
            numeric = _number_claims(claim["value"])
            if numeric:
                item.update({k: v for k, v in numeric[0].items() if k in {"norm", "number", "alt"}})
        elif claim["type"] in {"name", "program", "place"}:
            tokens = [tok.lower() for tok in re.findall(r"[\w'’]+", claim["value"]) if tok.lower() not in _GENERIC and len(tok) >= 3]
            if not tokens:
                continue
            item["type"] = "name"
            item["tokens"] = tokens
        found.append(item)

    checked: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for claim in found:
        key = (claim["where"] if claim["where"] != "claims" else "summary", str(claim.get("norm") or claim["value"]).lower())
        if key in seen:
            continue
        seen.add(key)
        text = claim.pop("scoped_quote", None) or quotes_text
        ok = claim_supported(claim, text, metadata_text=metadata_text)
        if not ok and text is not quotes_text:
            ok = claim_supported(claim, quotes_text, metadata_text=metadata_text)
        record = {"type": claim["type"], "value": claim["value"], "where": claim["where"], "supported": ok}
        checked.append(record)
        if not ok:
            unsupported.append(record)

    removed_sentences: list[str] = []
    residual: list[str] = []
    if unsupported:
        sentences = _sentences(event["summary"])
        bad_values = [item["value"] for item in unsupported if item["where"] == "summary"]
        keep = [s for s in sentences if not any(value and value in s for value in bad_values)]
        if keep and len(keep) < len(sentences):
            removed_sentences = [s for s in sentences if s not in keep]
            event["summary"] = " ".join(keep)
        residual = [value for value in bad_values if value in event["summary"]]
        for item in unsupported:
            if item["where"].startswith("attributes."):
                attributes[item["where"].split(".", 1)[1]] = None
        event["claims"] = [
            claim for claim in event.get("claims") or [] if claim["value"] not in {item["value"] for item in unsupported}
        ]
        scores = event["scores"]
        scores["evidence_support"] = max(0, scores["evidence_support"] - CLAIM_PENALTY * len(unsupported))

    event.setdefault("validation", {})["claims"] = {
        "checked": len(checked),
        "unsupported": unsupported,
        "removed_sentences": removed_sentences,
        "residual": residual,
    }
    return event
