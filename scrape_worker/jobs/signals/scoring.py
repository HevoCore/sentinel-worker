"""Deterministic score caps and the ship gate for v2 signal events.

The model scores honestly; code owns the final numbers. Caps never raise a
score, so applying them twice is safe.
"""

from __future__ import annotations

import re
from typing import Any

PUBLIC_COMMENT_CAP = 30
NAMED_FIRM_CAP = 30
FINANCING_ONLY_CAP = 45
NO_AMOUNT_OR_TIMING_CAP = 70
CLOSED_CAP = 19
UNKNOWN_OUTCOME_EVIDENCE_CAP = 50
OFF_TOPIC_EVIDENCE_CAP = 40

SHIP_EVIDENCE = 70
SHIP_LIKELIHOOD = 50
WATCH_EVIDENCE = 50
DROP_EVIDENCE = 40

_DECISION_WORDS = re.compile(
    r"\b(?:approv(?:ed|al|es)|authori[sz](?:ed|ation)|award(?:ed)?|adopt(?:ed|ion)|passed|voted|"
    r"unanimous(?:ly)?|selected|accepted)\b",
    re.I,
)


def _cap(event: dict[str, Any], score: str, limit: int, reason: str) -> None:
    scores = event["scores"]
    if scores[score] > limit:
        event.setdefault("caps", []).append(
            {"score": score, "from": scores[score], "to": limit, "reason": reason}
        )
        scores[score] = limit


def _has_timing(event: dict[str, Any]) -> bool:
    attrs = event["attributes"]
    if attrs.get("deadline"):
        return True
    validation = event.get("validation", {}).get("claims", {})
    unsupported = {item["value"] for item in validation.get("unsupported", [])}
    return any(
        claim["type"] == "date" and claim["value"] not in unsupported for claim in event.get("claims") or []
    )


_FINANCING = re.compile(
    r"\b(?:loans?|bonds?|bond\s+anticipation\s+notes?|BANs|SRF|revolving\s+(?:loan\s+)?fund|warrant\s+article|debt\s+issuance)\b",
    re.I,
)
_SOLICITATION = re.compile(r"\b(?:bids?|bidding|rfps?|rfqs?|request\s+for\s+(?:proposals?|qualifications)|solicitation|letting)\b", re.I)
DELIVERY_SCOPES = {"construction", "construction_management", "equipment", "software"}


def _quotes(event: dict[str, Any]) -> str:
    return " ".join(ref["quote"] for ref in event.get("references") or [])


def _reclassify(event: dict[str, Any], signal_class: str, reason: str) -> None:
    event.setdefault("class_changes", []).append(f"{event['signal_class']} -> {signal_class}: {reason}")
    event["signal_class"] = signal_class


def apply_class_guards(event: dict[str, Any]) -> None:
    """Enforce prompt rules the model sometimes misses, from the verified text."""
    attrs = event["attributes"]
    quotes = _quotes(event)
    link = (event.get("solicitation_link") or {}).get("level")
    if event["signal_class"] == "closed_procurement" and event["outcome"] != "approved":
        if _FINANCING.search(event["summary"]) and _FINANCING.search(quotes):
            _reclassify(event, "financing_only", "no award was approved; the item is a loan or bond")
            attrs["procurement_phase"] = "financing_only"
        else:
            _reclassify(event, "other", "no award was approved")
    if (
        event["signal_class"] == "pre_rfp"
        and link != "explicit"
        and _FINANCING.search(event["summary"])
        and _FINANCING.search(quotes)
        and not _SOLICITATION.search(quotes)
    ):
        _reclassify(event, "financing_only", "loan or bond authorization with no future bid mentioned")
        attrs["procurement_phase"] = "financing_only"
        attrs["horizon"] = "later"
    if (
        event["signal_class"] == "bid_stage"
        and event["outcome"] in {"discussed", "unknown"}
        and not attrs.get("solicitation_open")
    ):
        _reclassify(event, "pre_rfp", "a planned letting mentioned in discussion is not a set letting")
        attrs["procurement_phase"] = None
        attrs["pre_rfp_stage"] = attrs.get("pre_rfp_stage") or "procurement_planning"
        event["solicitation_link"] = {
            "level": "explicit",
            "basis": (event.get("solicitation_link") or {}).get("basis") or "planned letting",
        }


def apply_caps(event: dict[str, Any]) -> dict[str, Any]:
    apply_class_guards(event)
    attrs = event["attributes"]
    flags = event["flags"]
    signal_class = event["signal_class"]

    public = event["speaker_role"] == "public_commenter" or event["event_type"] == "public_comment"
    if public:
        _cap(event, "procurement_likelihood", PUBLIC_COMMENT_CAP, "public_comment_only")
        if event["outcome"] == "approved":
            event["outcome"] = "unknown"
        if attrs.get("horizon") == "soon":
            attrs["horizon"] = None
        attrs["pre_rfp_stage"] = None

    researched = set(attrs.get("research_awarded_scope") or [])
    named_firm = (
        attrs.get("procurement_phase") == "named_implementer"
        or bool(attrs.get("awarded_scope"))
        or bool(researched & DELIVERY_SCOPES)
    )
    if named_firm and not attrs.get("open_scope"):
        _cap(event, "procurement_likelihood", NAMED_FIRM_CAP, "named_firm_covers_scope")

    if signal_class == "financing_only":
        _cap(event, "procurement_likelihood", FINANCING_ONLY_CAP, "financing_only")
        attrs["procurement_phase"] = attrs.get("procurement_phase") or "financing_only"
    if signal_class in {"closed_procurement", "policy_or_revenue"}:
        _cap(event, "procurement_likelihood", CLOSED_CAP, signal_class)
        attrs["pre_rfp_stage"] = None
    if signal_class == "bid_stage":
        attrs["procurement_phase"] = "bid_stage"
        attrs["pre_rfp_stage"] = None
    if signal_class != "pre_rfp":
        attrs["pre_rfp_stage"] = None

    if not attrs.get("amount") and not _has_timing(event):
        _cap(event, "procurement_likelihood", NO_AMOUNT_OR_TIMING_CAP, "no_amount_or_timing")

    if event["outcome"] != "approved" and _DECISION_WORDS.search(event["summary"]):
        reason = "outcome_unknown_summary_decision" if event["outcome"] == "unknown" else "summary_overstates_outcome"
        _cap(event, "evidence_support", UNKNOWN_OUTCOME_EVIDENCE_CAP, reason)

    if "quote_topic_weak" in flags:
        _cap(event, "evidence_support", OFF_TOPIC_EVIDENCE_CAP, "quote_topic_weak")

    verification = attrs.get("web_verification") or {}
    if verification.get("status") == "contradicted":
        _cap(event, "evidence_support", UNKNOWN_OUTCOME_EVIDENCE_CAP, "web_contradicted")
    return event


def ship_gate(event: dict[str, Any]) -> dict[str, Any]:
    """Assign the tier: pre_rfp, bid_stage, award, watch or drop."""
    scores = event["scores"]
    evidence = scores["evidence_support"]
    likelihood = scores["procurement_likelihood"]
    event["confidence"] = min(evidence, likelihood)
    signal_class = event["signal_class"]
    reasons: list[str] = []

    if evidence < DROP_EVIDENCE:
        tier = "drop"
        reasons.append(f"evidence_support {evidence} < {DROP_EVIDENCE}")
    elif signal_class == "pre_rfp":
        if evidence >= SHIP_EVIDENCE and likelihood >= SHIP_LIKELIHOOD:
            tier = "pre_rfp"
        elif evidence >= WATCH_EVIDENCE:
            tier = "watch"
            reasons.append(
                f"pre_rfp below ship bar (evidence {evidence}/{SHIP_EVIDENCE}, likelihood {likelihood}/{SHIP_LIKELIHOOD})"
            )
        else:
            tier = "drop"
            reasons.append(f"evidence_support {evidence} < {WATCH_EVIDENCE}")
    elif signal_class == "bid_stage":
        tier = "bid_stage" if evidence >= SHIP_EVIDENCE else "watch"
    elif signal_class == "closed_procurement":
        tier = "award" if evidence >= SHIP_EVIDENCE else "drop"
    elif signal_class == "financing_only":
        tier = "watch" if evidence >= WATCH_EVIDENCE else "drop"
        reasons.append("financing_only")
    else:
        tier = "drop"
        reasons.append(f"signal_class {signal_class} is not a procurement lead")

    shippable = tier in {"pre_rfp", "bid_stage", "award"}
    if shippable and event.get("review_route") == "translation":
        reasons.append("non-English excerpt held for translation review")
        tier = "watch"
    residual = (event.get("validation") or {}).get("claims", {}).get("residual")
    if shippable and residual:
        reasons.append(f"summary still states unsupported {', '.join(residual)}")
        tier = "watch"
    event["tier"] = tier
    event["gate_reasons"] = reasons
    return event
