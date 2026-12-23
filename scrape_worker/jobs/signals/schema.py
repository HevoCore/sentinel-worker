"""Signal extraction v2 output contract.

The same enums drive the structured-output JSON schema sent to the model and
the code validator that runs on every response, because not every provider
enforces the schema.
"""

from __future__ import annotations

from typing import Any

EVENT_TYPES = (
    "decision",
    "motion",
    "vote",
    "action_item",
    "deadline",
    "budget",
    "procurement",
    "hearing",
    "policy",
    "public_comment",
    "other",
)
SIGNAL_CLASSES = (
    "pre_rfp",
    "bid_stage",
    "closed_procurement",
    "financing_only",
    "policy_or_revenue",
    "other",
)
OUTCOMES = (
    "discussed",
    "proposed",
    "requested",
    "motion_made",
    "approved",
    "denied",
    "tabled",
    "unknown",
)
SPEAKER_ROLES = ("staff", "elected", "public_commenter", "vendor", "unknown")
SOLICITATION_LEVELS = ("explicit", "inferred", "none")
CLAIM_TYPES = ("amount", "date", "name", "scope", "program", "place")
SCOPES = (
    "design",
    "construction",
    "construction_management",
    "equipment",
    "software",
    "services",
    "other",
)
FLAGS = (
    "asr_uncertain_name",
    "asr_uncertain_number",
    "self_correction",
    "quote_topic_weak",
    "jurisdiction_ambiguous",
    "interpreted_or_translated",
    "outcome_not_in_excerpt",
)
PRE_RFP_STAGES = (
    "budget",
    "scoping",
    "feasibility",
    "procurement_planning",
    "quote",
    "cip_recommendation",
)
PROCUREMENT_PHASES = (
    "awarded",
    "bid_selected",
    "change_order",
    "cooperative_purchase",
    "authorized_purchase",
    "named_implementer",
    "bid_stage",
    "financing_only",
)
HORIZONS = ("soon", "later")

_TEXT_ATTRIBUTES = ("amount", "deadline", "actor", "agency", "state")


def _nullable(kind: str, enum: tuple[str, ...] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": [kind, "null"]}
    if enum:
        schema["enum"] = [*enum, None]
    return schema


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


EVENT_SCHEMA = _object(
    {
        "event_type": {"type": "string", "enum": list(EVENT_TYPES)},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "signal_class": {"type": "string", "enum": list(SIGNAL_CLASSES)},
        "outcome": {"type": "string", "enum": list(OUTCOMES)},
        "speaker_role": {"type": "string", "enum": list(SPEAKER_ROLES)},
        "solicitation_link": _object(
            {
                "level": {"type": "string", "enum": list(SOLICITATION_LEVELS)},
                "basis": {"type": "string"},
            }
        ),
        "references": {
            "type": "array",
            "items": _object(
                {
                    "heading": {"type": "string"},
                    "quote": {"type": "string"},
                    "start_sec": _nullable("number"),
                    "end_sec": _nullable("number"),
                }
            ),
        },
        "claims": {
            "type": "array",
            "items": _object(
                {
                    "type": {"type": "string", "enum": list(CLAIM_TYPES)},
                    "value": {"type": "string"},
                    "reference_index": {"type": "integer"},
                }
            ),
        },
        "attributes": _object(
            {
                **{name: _nullable("string") for name in _TEXT_ATTRIBUTES},
                "pre_rfp_stage": _nullable("string", PRE_RFP_STAGES),
                "procurement_phase": _nullable("string", PROCUREMENT_PHASES),
                "horizon": _nullable("string", HORIZONS),
                "awarded_scope": {"type": "array", "items": {"type": "string", "enum": list(SCOPES)}},
                "open_scope": {"type": "array", "items": {"type": "string", "enum": list(SCOPES)}},
            }
        ),
        "scores": _object(
            {
                "evidence_support": {"type": "integer"},
                "procurement_likelihood": {"type": "integer"},
            }
        ),
        "flags": {"type": "array", "items": {"type": "string", "enum": list(FLAGS)}},
        "language": {"type": "string"},
    }
)

RESPONSE_SCHEMA = _object({"events": {"type": "array", "items": EVENT_SCHEMA}})

RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "sentinel_signals_v2", "strict": True, "schema": RESPONSE_SCHEMA},
}


class SchemaError(ValueError):
    pass


def _enum(value: Any, allowed: tuple[str, ...], field: str) -> str:
    text = str(value or "").strip().lower()
    if text not in allowed:
        raise SchemaError(f"{field}={value!r} is not one of {', '.join(allowed)}")
    return text


def _optional_enum(value: Any, allowed: tuple[str, ...], field: str) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    return _enum(value, allowed, field)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _seconds(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _score(value: Any, field: str) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        raise SchemaError(f"scores.{field} is not a number") from None
    return max(0, min(100, number))


def _scope_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SchemaError(f"attributes.{field} must be a list")
    out: list[str] = []
    for item in value:
        scope = _enum(item, SCOPES, f"attributes.{field}")
        if scope not in out:
            out.append(scope)
    return out


def validate_event(raw: Any) -> dict[str, Any]:
    """Return a clean v2 event or raise SchemaError.

    Values outside the enums reject the event. Unknown flags and malformed
    claims are dropped individually because they do not change what ships.
    """
    if not isinstance(raw, dict):
        raise SchemaError("event is not an object")
    title = _text(raw.get("title"))
    summary = _text(raw.get("summary"))
    if not title:
        raise SchemaError("title is empty")
    if not summary:
        raise SchemaError("summary is empty")

    link = raw.get("solicitation_link") if isinstance(raw.get("solicitation_link"), dict) else {}
    references = []
    for item in raw.get("references") or []:
        if not isinstance(item, dict):
            continue
        quote = _text(item.get("quote"))
        if not quote:
            continue
        references.append(
            {
                "heading": (_text(item.get("heading")) or "")[:80],
                "quote": quote[:2000],
                "start_sec": _seconds(item.get("start_sec")),
                "end_sec": _seconds(item.get("end_sec")),
            }
        )
    if not references:
        raise SchemaError("no references")

    claims = []
    for item in raw.get("claims") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "").strip().lower()
        value = _text(item.get("value"))
        if kind not in CLAIM_TYPES or not value:
            continue
        try:
            index = int(item.get("reference_index"))
        except (TypeError, ValueError):
            index = -1
        claims.append({"type": kind, "value": value, "reference_index": index})

    attrs_raw = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
    attributes: dict[str, Any] = {name: _text(attrs_raw.get(name)) for name in _TEXT_ATTRIBUTES}
    attributes["pre_rfp_stage"] = _optional_enum(attrs_raw.get("pre_rfp_stage"), PRE_RFP_STAGES, "attributes.pre_rfp_stage")
    attributes["procurement_phase"] = _optional_enum(
        attrs_raw.get("procurement_phase"), PROCUREMENT_PHASES, "attributes.procurement_phase"
    )
    attributes["horizon"] = _optional_enum(attrs_raw.get("horizon"), HORIZONS, "attributes.horizon")
    attributes["awarded_scope"] = _scope_list(attrs_raw.get("awarded_scope"), "awarded_scope")
    attributes["open_scope"] = _scope_list(attrs_raw.get("open_scope"), "open_scope")

    scores_raw = raw.get("scores") if isinstance(raw.get("scores"), dict) else {}
    flags = []
    for flag in raw.get("flags") or []:
        text = str(flag or "").strip().lower()
        if text in FLAGS and text not in flags:
            flags.append(text)

    return {
        "event_type": _enum(raw.get("event_type"), EVENT_TYPES, "event_type"),
        "title": title[:512],
        "summary": summary,
        "signal_class": _enum(raw.get("signal_class"), SIGNAL_CLASSES, "signal_class"),
        "outcome": _enum(raw.get("outcome"), OUTCOMES, "outcome"),
        "speaker_role": _enum(raw.get("speaker_role"), SPEAKER_ROLES, "speaker_role"),
        "solicitation_link": {
            "level": _enum(link.get("level") or "none", SOLICITATION_LEVELS, "solicitation_link.level"),
            "basis": _text(link.get("basis")) or "",
        },
        "references": references[:5],
        "claims": claims,
        "attributes": attributes,
        "scores": {
            "evidence_support": _score(scores_raw.get("evidence_support"), "evidence_support"),
            "procurement_likelihood": _score(scores_raw.get("procurement_likelihood"), "procurement_likelihood"),
        },
        "flags": flags,
        "language": (str(raw.get("language") or "en").strip().lower() or "en")[:8],
    }


def validate_response(payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a model response into valid events and rejected ones with reasons."""
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        raise SchemaError("response has no events list")
    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for raw in events:
        try:
            valid.append(validate_event(raw))
        except SchemaError as exc:
            title = raw.get("title") if isinstance(raw, dict) else ""
            rejected.append({"title": str(title or "")[:200], "stage": "schema", "reason": str(exc)})
    return valid, rejected
