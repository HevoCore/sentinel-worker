"""Run every v2 post-processing stage on one meeting's model response.

Order matters: quotes are verified first so every later stage reads real
transcript text, claims are checked after look-ahead may add the vote quote,
and caps run before the gate and again after research changes scope.
"""

from __future__ import annotations

from typing import Any

from jobs.signals import V2_VERSION, enrich, hybrid, jurisdiction, schema, scoring, validators
from jobs.signals.transcript_index import TranscriptIndex

SHIP_TIERS = {"pre_rfp", "bid_stage", "award"}
RESEARCH_TIERS = {"pre_rfp", "bid_stage", "watch"}
RESEARCH_CLASSES = {"pre_rfp", "bid_stage", "financing_only"}


def metadata_text(metadata: dict[str, Any]) -> str:
    return " ".join(
        str(metadata.get(key) or "")
        for key in ("agency", "geo_name", "location_name", "state_name", "state_code", "title")
    )


def _drop(dropped: list[dict[str, Any]], event: dict[str, Any], stage: str, reason: str) -> None:
    dropped.append(
        {
            "title": event["title"],
            "stage": stage,
            "reason": reason,
            "signal_class": event.get("signal_class"),
            "outcome": event.get("outcome"),
            "scores": dict(event.get("scores") or {}),
            "validation": event.get("validation"),
        }
    )


def process(
    payload: dict[str, Any],
    *,
    index: TranscriptIndex,
    full_text: str,
    metadata: dict[str, Any],
    llm: hybrid.HybridLLM | None = None,
    research: bool = True,
    prompt_version: str = V2_VERSION,
) -> dict[str, Any]:
    """Validated, capped and gated events plus a record of everything dropped."""
    events, rejected = schema.validate_response(payload)
    dropped: list[dict[str, Any]] = list(rejected)
    meta_text = metadata_text(metadata)
    place = jurisdiction.resolve(metadata, full_text)

    live: list[dict[str, Any]] = []
    for event in events:
        event["model_outcome"] = event["outcome"]
        event["model_scores"] = dict(event["scores"])
        validators.validate_quotes(event, index)
        if not event["references"]:
            _drop(dropped, event, "quote", "no quote found in the transcript")
            continue
        live.append(event)

    hybrid.verify_topics(live, llm)
    kept: list[dict[str, Any]] = []
    for event in live:
        if not event["references"]:
            _drop(dropped, event, "topic", "no quote is about this signal")
            continue
        kept.append(event)

    out: list[dict[str, Any]] = []
    for event in kept:
        enrich.route_language(event)
        hybrid.outcome_lookahead(event, index, llm)
        validators.validate_claims(event, metadata_text=meta_text)
        jurisdiction.apply_to_event(event, place, metadata)
        scoring.apply_caps(event)
        scoring.ship_gate(event)
        if research and event["tier"] in RESEARCH_TIERS and event["signal_class"] in RESEARCH_CLASSES:
            hybrid.research(event, metadata, llm)
            scoring.apply_caps(event)
            scoring.ship_gate(event)
        if event["tier"] == "drop":
            _drop(dropped, event, "gate", "; ".join(event.get("gate_reasons") or []) or "below gate")
            continue
        hybrid.translate_quotes(event, llm)
        enrich.clip_windows(event, index)
        out.append(to_payload_event(event, prompt_version))

    return {
        "events": out,
        "dropped": dropped,
        "jurisdiction": place,
        "prompt_version": prompt_version,
        "hybrid_usage": dict(llm.usage) if llm is not None else {},
    }


def to_payload_event(event: dict[str, Any], prompt_version: str) -> dict[str, Any]:
    """The worker payload shape Command already stores, with v2 detail in attributes."""
    legacy = enrich.legacy_fields(event)
    tier = event["tier"]
    references = [
        {
            key: ref.get(key)
            for key in ("heading", "quote", "quote_en", "start_sec", "end_sec", "page_number", "clip", "match_score", "topic_verdict", "source")
            if ref.get(key) is not None
        }
        for ref in event["references"]
    ]
    attributes = dict(event["attributes"])
    attributes.update(
        {
            "signal_class": event["signal_class"],
            "signal_tier": tier,
            "signal_kind": {"pre_rfp": "pre_rfp", "bid_stage": "bid_stage", "award": "award"}.get(tier, "watch"),
            "outcome": event["outcome"],
            "model_outcome": event["model_outcome"],
            "speaker_role": event["speaker_role"],
            "solicitation_link": event["solicitation_link"],
            "scores": event["scores"],
            "model_scores": event["model_scores"],
            "caps": event.get("caps") or [],
            "class_changes": event.get("class_changes") or [],
            "gate_reasons": event.get("gate_reasons") or [],
            "flags": event["flags"],
            "language": event.get("language", "en"),
            "review_route": event.get("review_route") or "",
            "claims": event.get("claims") or [],
            "validation": event.get("validation") or {},
            "outcome_lookahead": event.get("outcome_lookahead") or {},
            "clip": event.get("clip") or {},
            "references": references,
            "excerpts": legacy["excerpts"],
            "prompt_version": prompt_version,
        }
    )
    if tier == "award":
        attributes["procurement_phase"] = attributes.get("procurement_phase") or "awarded"
    return {
        "event_type": event["event_type"],
        "title": event["title"],
        "summary": event["summary"],
        "excerpt": legacy["excerpt"],
        "excerpts": legacy["excerpts"],
        "page_number": legacy["page_number"],
        "confidence": event["confidence"],
        "attributes": attributes,
        "review_status": "accepted" if tier in SHIP_TIERS else "pending",
        "dedupe_key": enrich.dedupe_key(event["event_type"], event["title"], legacy["excerpt"]),
    }
