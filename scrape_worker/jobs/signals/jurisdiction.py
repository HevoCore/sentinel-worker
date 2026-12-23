"""Resolve a meeting's jurisdiction from source metadata.

The state comes from metadata only. The transcript is used as evidence to
confirm it or flag a conflict, never as the source of a new state. Place names
that exist in several states need that confirmation before a location topic is
generated.
"""

from __future__ import annotations

import re
from typing import Any

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa",
    "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee",
    "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
_BY_NAME = {name.lower(): code for code, name in STATES.items()}

# Place names Sentinel has seen attached to the wrong state, plus common
# duplicates. Any of these needs transcript or web confirmation.
AMBIGUOUS_PLACES = {
    "boonville", "o'fallon", "ofallon", "hammond", "waverly", "litchfield", "ellsworth",
    "springfield", "franklin", "clinton", "madison", "washington", "greenville", "salem",
    "fairfield", "georgetown", "jackson", "jefferson", "lincoln", "marion", "monroe",
    "oxford", "richmond", "columbia", "auburn", "bristol", "dover", "kingston", "milford",
    "newport", "portland", "manchester", "lebanon", "princeton", "rochester", "troy",
    "camden", "chester", "hudson", "plymouth", "concord", "lexington", "burlington",
    "jacksonville", "glendale", "aurora", "columbus", "ashland", "athens", "bloomington",
    "cleveland", "dayton", "florence", "hamilton", "harrison", "independence", "mount vernon",
    "newton", "riverside", "winchester", "woodstock",
}
# State names that are also common words or other places do not count as evidence.
_WEAK_STATE_NAMES = {"washington", "georgia"}

_PLACE_PREFIX = re.compile(
    r"^(?:city|town|village|county|township|borough|state)\s+of\s+", re.I
)
_PLACE_SUFFIX = re.compile(
    r"\s+(?:city council|town council|village board|council|commission|school district|"
    r"board of education|board of supervisors|legislature)$",
    re.I,
)


def state_code(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.upper() in STATES:
        return text.upper()
    return _BY_NAME.get(text.lower())


def base_place(name: str) -> str:
    text = str(name or "").split(",")[0].strip()
    text = _PLACE_PREFIX.sub("", text)
    previous = None
    while previous != text:
        previous = text
        text = _PLACE_SUFFIX.sub("", text).strip()
    return text


def state_mentions(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for code, name in STATES.items():
        pattern = re.compile(rf"(?<!West )\b{re.escape(name)}\b")
        hits = len(pattern.findall(text or ""))
        if name.lower() in _WEAK_STATE_NAMES:
            hits = len(re.findall(rf"\bState of {re.escape(name)}\b|\b{re.escape(name)} (?:State|Department|law|statute)", text or ""))
        if hits:
            counts[code] = hits
    return counts


def resolve(metadata: dict[str, Any], transcript_text: str) -> dict[str, Any]:
    """Jurisdiction for the meeting with a status: confirmed, ambiguous, conflict, unknown."""
    place = base_place(
        str(metadata.get("geo_name") or metadata.get("location_name") or metadata.get("agency") or "")
    )
    code = state_code(metadata.get("state_code")) or state_code(metadata.get("state_name"))
    ambiguous = place.lower() in AMBIGUOUS_PLACES
    mentions = state_mentions(transcript_text)
    own = mentions.get(code or "", 0)
    rival_code, rival_count = (None, 0)
    for other, count in sorted(mentions.items(), key=lambda kv: -kv[1]):
        if other != code:
            rival_code, rival_count = other, count
            break

    evidence: list[str] = []
    if code is None:
        status = "unknown"
        evidence.append("metadata has no state")
    elif rival_code and rival_count >= 2 and rival_count > own * 2:
        status = "conflict"
        evidence.append(
            f"transcript names {STATES[rival_code]} {rival_count}x and {STATES[code]} {own}x"
        )
    elif ambiguous and own == 0:
        status = "ambiguous"
        evidence.append(f"'{place}' exists in several states and the transcript never names {STATES[code]}")
    else:
        status = "confirmed"
        if own:
            evidence.append(f"transcript names {STATES[code]} {own}x")

    return {
        "place": place or None,
        "state_code": code,
        "state_name": STATES.get(code or ""),
        "status": status,
        "ambiguous_place": ambiguous,
        "suggested_state_code": rival_code if status == "conflict" else None,
        "evidence": evidence,
        "topic_allowed": status == "confirmed",
    }


def apply_to_event(event: dict[str, Any], jurisdiction: dict[str, Any], metadata: dict[str, Any]) -> None:
    """Agency and state come from metadata; a model-supplied state elsewhere is rejected."""
    attrs = event["attributes"]
    model_state = attrs.get("state")
    code = jurisdiction.get("state_code")
    if model_state and state_code(model_state) != code:
        event.setdefault("validation", {})["state_rejected"] = model_state
    attrs["state"] = code
    agency = str(metadata.get("agency") or "").strip()
    if agency:
        if attrs.get("agency") and attrs["agency"] != agency:
            attrs["agency_mentioned"] = attrs["agency"]
        attrs["agency"] = agency
    if jurisdiction["status"] in {"ambiguous", "conflict", "unknown"} and jurisdiction.get("ambiguous_place"):
        if "jurisdiction_ambiguous" not in event["flags"]:
            event["flags"].append("jurisdiction_ambiguous")
    attrs["jurisdiction"] = dict(jurisdiction)
