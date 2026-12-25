"""Derive meeting intelligence from a transcript object stored in R2.

The prompts and accept rules follow the desktop extractor
(services/intelligence/events.py and opportunities.py). This module does not
store the transcript. It returns a payload Command can write into the
intelligence database.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from typing import Any

log = logging.getLogger(__name__)

HIGH_CONFIDENCE = 75
MIN_CONFIDENCE = 35
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200
PRE_RFP_TYPES = {"budget", "procurement", "deadline", "hearing"}
AWARD_TYPES = {"procurement", "budget", "decision", "motion", "vote", "other"}
POST_AWARD_PHASES = {
    "awarded",
    "award",
    "bid_selected",
    "selected",
    "notice_of_award",
    "contract_executed",
    "closed",
    "change_order",
    "contract_modification",
    "contract_amendment",
    "cooperative_purchase",
    "state_contract",
    "piggyback",
    "named_implementer",
    "vendor_execution",
    "named_vendor_contract",
    "authorized_purchase",
    "capital_purchase",
    "direct_purchase",
    "cip_purchase",
}
_FUTURE = (
    re.compile(r"\bwill\s+(?:be\s+)?award", re.I),
    re.compile(r"\bplans?\s+to\s+award\b", re.I),
    re.compile(r"\bprepare(?:d)?\s+(?:an?\s+)?(?:rfp|rfq)\b", re.I),
    re.compile(r"\bwill\s+issue\s+(?:an?\s+)?(?:rfp|rfq)\b", re.I),
    re.compile(r"\b(?:drafting|preparing|issue|issuing)\s+(?:an?\s+)?(?:rfp|rfq|solicitation)\b", re.I),
    re.compile(r"\bfuture\s+(?:rfp|rfq|solicitation)\b", re.I),
    re.compile(r"\bgo(?:ing)?\s+out\s+to\s+bid\b", re.I),
)
_FEE = re.compile(
    r"\b(?:fee|fees|rates?|tuition)\s+(?:increase|hike|raise)\b|\btax\s+(?:increase|hike|levy|millage)\b",
    re.I,
)

SUMMARY_SYSTEM = """You are a government intelligence analyst for Sentinel.
Summarize ONLY from the provided transcript excerpts.
Be precise, evidence-based, and non-speculative.
Return strict JSON with keys:
- headline: one sentence intelligence headline
- summary: 2-4 short paragraphs of what happened
- key_points: array of 3-7 concrete bullet strings (decisions, votes, budgets, next steps)
Do not invent facts. If evidence is thin, say so in the summary.
"""

EVENT_SYSTEM = """You are a government intelligence analyst for Sentinel.
Primary mission: detect Pre-RFP signals BEFORE a solicitation is posted publicly.
Extract concrete events from the transcript excerpts ONLY.
Return strict JSON:
{
  "events": [
    {
      "event_type": "decision|motion|vote|action_item|deadline|budget|procurement|hearing|policy|public_comment|other",
      "title": "short title",
      "summary": "1-2 sentences naming the project/topic, dollar amounts when stated, and what action foreshadows a future solicitation",
      "references": [
        {
          "heading": "First mention",
          "quote": "verbatim contiguous passage where this signal is first raised"
        },
        {
          "heading": "Budget allocation",
          "quote": "a different verbatim passage, from another part of the transcript, that states the money for this same signal"
        }
      ],
      "excerpts": [
        "the same quote strings, in the same order, without the headings"
      ],
      "excerpt": "optional alias for the first quote when references is omitted",
      "page_number": 1,
      "confidence": 0-100,
      "attributes": {
        "amount": null,
        "outcome": null,
        "deadline": null,
        "actor": null,
        "agency": null,
        "pre_rfp_stage": null,
        "procurement_phase": null,
        "horizon": null
      }
    }
  ]
}
Rules:
- Only extract Pre-RFP when a vendor could read the card and decide whether to prepare a bid:
  name the project or asset, the jurisdiction, the phase (funding, quote, RFP prep, CIP recommendation),
  and pricing or timing when stated. Do not extract vague "maybe someday" capital-plan overviews.
- Prioritize language that foreshadows a future solicitation: budget requests for named work, draft CIP
  items advancing toward council, scope/feasibility studies, consultant selection to *prepare* an RFP
  (not to perform the project work), procurement planning, "will issue an RFP/RFQ", vendor quotes for
  replacements, end-of-service upgrades, or funding authorization for a project that has not yet been
  bid or awarded.
- Set attributes.horizon to "soon" when the body is seeking funds now, has a vendor quote, cites
  end-of-service/urgency, approved a budget amendment for named work, or is preparing/issuing an RFP.
  Set "later" for multi-year CIP drafts still in board review with no near-term solicitation.
- Do NOT extract citywide multi-year capital investment plan briefings, funding-mix talks
  ("70% cash / 30% debt"), or summaries that only say a plan "indicates future procurement
  opportunities for various projects." Those are not Pre-RFP.
- Summaries must be concrete: name the project or line item, amounts/dates if present, and the
  solicitation-relevant action (funding request, scoping, RFP prep). Avoid vague restatements like
  "council discussed the capital plan" when specific projects or dollar figures are evidenced.
- Also extract decisions, motions, votes, action items, hearings, and policy items when evidenced.
- Set attributes.pre_rfp_stage when the signal is still pre-solicitation, e.g. "budget", "scoping",
  "feasibility", "procurement_planning". Do NOT set pre_rfp_stage for user fee/rate/tax increases,
  parks & recreation program fees, utility rate hikes, millage/levy discussions, sales/use/
  transactions taxes, or ballot/voter revenue measures — those are budget/policy items, not Pre-RFP
  opportunities.
- Set attributes.procurement_phase to "awarded" or "bid_selected" when the body has already chosen a
  vendor, awarded a bid/contract, authorized a named firm to perform the work, approved a contract
  with a named vendor (e.g. "approved a contract with Metron … for the purchase of"), or closed
  bidding (bids received and a winner selected). Those are NOT Pre-RFP.
- Infer the procurement outcome from the full evidence, not an exact keyword. A completed selection
  may be expressed as "successful/preferred bidder", "ranked first", a recommended or chosen firm,
  or an authorized agreement with a named provider for actual services. If an RFP already occurred
  and a provider was chosen, classify the item as "bid_selected" even when nobody says "awarded".
  Do not describe that closed procurement as indicating future opportunities for similar services.
- Set attributes.procurement_phase to "change_order" when the body approves, authorizes, or adopts a
  change order, contract modification, or contract amendment on an existing award. Those are NOT
  Pre-RFP — they modify work already under contract.
- Set attributes.procurement_phase to "cooperative_purchase" when the body authorizes buying from a
  named vendor under an existing state, DOT, cooperative, Sourcewell, NASPO, or piggyback contract,
  including phrasing like "purchase … through Sourcewell" (the host solicitation already happened).
  Those are NOT Pre-RFP.
- Set attributes.procurement_phase to "authorized_purchase" when the body already authorized or
  approved the purchase of specific equipment/vehicles as part of an approved CIP / Capital
  Improvement Plan, under budget, or to replace existing apparatus — that is budget execution, not
  foreshadowing a future solicitation. CIP *planning* or funding that still anticipates an RFP/RFQ
  can remain Pre-RFP.
- Set attributes.procurement_phase to "named_implementer" when a named company is already preparing
  to work with / partner with an agency to implement a project that is already funded. Those are NOT
  Pre-RFP — budget funding alone can be Pre-RFP, but a named firm positioned to implement is not an
  open solicitation signal.
- Do NOT treat as Pre-RFP / do NOT set pre_rfp_stage for: "award" / "awarded to", "resolution to award",
  "selected [contractor]", "low bid" / "lowest bid", "acceptance of the low bid", "authorize acceptance
  of the bid", "notice of award", "enter into a contract with", "approved a contract with [vendor]",
  approving/authorizing a change order, contract modification/amendment, purchasing under a
  DOT/state/cooperative contract, authorizing a CIP/under-budget equipment purchase (e.g. rescue boat
  trailer in an approved Capital Improvement Plan), a named firm "preparing to work with" an agency to
  implement funded work, authorizing a named company to provide the project services for a stated
  contract amount, or fee/rate/tax increases (including parks & recreation program fees,
  sales/use/transactions taxes, and ballot revenue measures).
- Title by stable project topic (what is being procured/funded), not by speech act or stage.
  Prefer the same short topic across related mentions (e.g. "Water main replacement on Oak St")
  instead of "Council discusses RFP timing" or "Budget amendment for water work".
- Evidence references (critical):
  - Return "references": 1 to 5 objects. Each object is one facet of THIS signal.
  - Shape: {"heading": "what this passage contributes", "quote": "verbatim passage"}.
  - The heading names the role of that passage for this signal. Use a specific label such as
    "First mention", "Budget allocation", "Presentation", "Staff recommendation", "Scope",
    "Timeline", "Motion", or "Vote". Only include a facet the transcript actually contains.
    Do not repeat the signal title as the heading, and do not invent a facet to fill the list.
  - The quote must speak only to that facet of this signal. Name who acted, the project, and any
    amount or date that facet states. Do not quote a neighboring agenda item. Do not stitch two
    distant moments into one quote. Each quote is one contiguous verbatim passage.
  - When the same signal appears in more than one place, take each reference from a different
    place (the opening mention, the presentation, the budget figure, the motion or vote). Those
    places may be different pages or chunks. Cap at 5. Drop a passage that repeats another quote.
  - Prefer 2–5 complete sentences (roughly 200–700 characters) per quote. A fragment such as
    "the council gave the utilities commission the authority to approve uh that bond" is not
    enough unless the surrounding sentences name the bond, the purpose, or the next step.
  - Also set "excerpts" to those quote strings in the same order, without headings.
  - Every quote must appear verbatim in the provided transcript (filler words like "uh" may remain).
- Do not invent facts. If nothing qualifies, return {"events": []}.
"""

_MARKDOWN_REFERENCE = re.compile(r"^#+\s*(.+?)\s*\n+([\s\S]+)$")
_MAX_REFERENCES = 5


def _clean_quote(value: Any) -> str:
    text = " ".join(str(value or "").split()).strip()
    return text[:2000]


def _split_reference(value: Any) -> tuple[str, str]:
    """A labeled quote, a markdown section, or a plain passage."""
    if isinstance(value, dict):
        heading = _clean_quote(value.get("heading") or value.get("label") or "")[:80]
        quote = _clean_quote(value.get("quote") or value.get("excerpt") or value.get("text") or "")
        return heading, quote
    text = str(value or "").strip()
    match = _MARKDOWN_REFERENCE.match(text)
    if match:
        return _clean_quote(match.group(1))[:80], _clean_quote(match.group(2))
    return "", _clean_quote(value)


def collect_references(raw: dict[str, Any]) -> list[dict[str, str]]:
    """Labeled quotes for one signal, drawn from references, excerpts, or excerpt.

    References win when the model returned them. Each quote is kept once.
    """
    collected: list[dict[str, str]] = []
    seen: set[str] = set()

    def push(value: Any) -> None:
        heading, quote = _split_reference(value)
        if not quote:
            return
        key = quote.lower()
        if key in seen:
            return
        seen.add(key)
        collected.append({"heading": heading, "quote": quote})

    raw_refs = raw.get("references")
    if isinstance(raw_refs, list) and raw_refs:
        for item in raw_refs:
            push(item)
            if len(collected) >= _MAX_REFERENCES:
                return collected
        if collected:
            return collected

    raw_list = raw.get("excerpts")
    if isinstance(raw_list, list):
        for item in raw_list:
            push(item)
            if len(collected) >= _MAX_REFERENCES:
                return collected
    if not collected:
        push(raw.get("excerpt"))
    return collected[:_MAX_REFERENCES]


def _parse_json(raw: str) -> dict[str, Any]:
    text = strip_model_text(raw)
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("model did not return a JSON object")
    return data


def download_transcript_pages(url: str) -> list[tuple[int, str]]:
    """Download the transcript object from R2 and return page text.

    The worker does not keep the file. Command already stored it in the bucket.
    """
    import httpx

    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        response = client.get(url)
    response.raise_for_status()
    data = response.content
    if data.startswith(b"%PDF"):
        return _pdf_pages(data)
    text = data.decode("utf-8", errors="replace").strip()
    return [(1, text)] if text else []


def _pdf_pages(data: bytes) -> list[tuple[int, str]]:
    import io

    import pdfplumber

    pages: list[tuple[int, str]] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for index, page in enumerate(pdf.pages, start=1):
            pages.append((index, page.extract_text() or ""))
    return pages


def _future(text: str) -> bool:
    return any(pat.search(text) for pat in _FUTURE)


_RFX = r"(?:rfps?|rfqs?|rfis?|rfxs?|ifbs?|itbs?)"
_AWARDED_RFX = (
    re.compile(rf"\bawarded\s+(?:the\s+)?{_RFX}\b", re.I),
    re.compile(rf"\b{_RFX}\b.{{0,80}}\b(?:was|were|been)\s+awarded\b", re.I),
    re.compile(rf"\baward\s+of\s+(?:the\s+)?{_RFX}\b", re.I),
    re.compile(rf"\b(?:successful|winning)\s+(?:bidder|proposer|proposal)\b.{{0,80}}\b{_RFX}\b", re.I),
)
_PORTFOLIO = re.compile(
    r"\b(?:citywide|countywide|multi-year)\s+capital\s+(?:investment|improvement)\s+plan\b",
    re.I,
)


def _post_award(attributes: dict[str, Any], text: str = "") -> bool:
    phase = str(attributes.get("procurement_phase") or attributes.get("pre_rfp_stage") or "").strip().lower()
    if phase in POST_AWARD_PHASES:
        return True
    outcome = str(attributes.get("outcome") or "").strip().lower()
    if outcome in {"awarded", "award", "selected", "bid_accepted", "change_order"}:
        return True
    return any(pat.search(text) for pat in _AWARDED_RFX)


def _actionable(title: str, summary: str, excerpt: str, attributes: dict[str, Any]) -> bool:
    blob = " ".join(part for part in (title, summary, excerpt) if part)
    if _FEE.search(blob):
        return False
    stage = str(attributes.get("pre_rfp_stage") or "").strip().lower()
    if stage in {"budget", "scoping", "feasibility", "procurement_planning"}:
        return True
    if _future(blob):
        return True
    return bool(attributes.get("amount")) and bool(re.search(r"\b(?:project|replacement|construction|upgrade)\b", blob, re.I))


def review_status(
    event_type: str,
    confidence: int,
    *,
    title: str,
    summary: str,
    excerpt: str,
    attributes: dict[str, Any],
) -> str:
    """Same gate as the desktop auto-accept: pre-RFP first, then awards."""
    blob = " ".join(part for part in (title, summary, excerpt) if part)
    post = _post_award(attributes, blob)
    if not post and (_FEE.search(blob) or _PORTFOLIO.search(blob)):
        return "pending"
    if (
        not post
        and _actionable(title, summary, excerpt, attributes)
        and event_type in PRE_RFP_TYPES
        and confidence >= HIGH_CONFIDENCE
    ):
        return "accepted"
    if post and event_type in AWARD_TYPES and confidence >= HIGH_CONFIDENCE:
        attributes["signal_kind"] = "award"
        attributes["procurement_phase"] = attributes.get("procurement_phase") or "awarded"
        attributes.pop("pre_rfp_stage", None)
        return "accepted"
    return "pending"


def _usage_from_response(response: Any) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0
    return int(getattr(usage, "prompt_tokens", 0) or 0), int(
        getattr(usage, "completion_tokens", 0) or 0
    )


def _parameter_rejected(exc: BaseException) -> bool:
    """GPT-6 and other reasoning models reject temperature and max_tokens."""
    return _parameter_rejected_text(str(exc))


def _parameter_rejected_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(
        marker in lowered
        for marker in (
            "temperature",
            "max_tokens",
            "max_completion_tokens",
            "unsupported parameter",
            "unsupported value",
        )
    )


def _prefers_completion_tokens(model: str) -> bool:
    """GPT-5 and later reject max_tokens. Older chat models still accept it."""
    name = (model or "").strip().lower()
    return name.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4"))


# Gemma 4 on the Gemini OpenAI-compat endpoint accepts thinking levels
# ``minimal`` (off) and ``high`` (on). The profile default ``low`` is rejected.
_GEMMA_EFFORT = {
    "": "minimal",
    "none": "minimal",
    "minimal": "minimal",
    "low": "minimal",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
}
_THOUGHT_BLOCK = re.compile(r"<thought>.*?</thought>", re.DOTALL | re.IGNORECASE)
_THOUGHT_OPEN = re.compile(r"<thought>.*\Z", re.DOTALL | re.IGNORECASE)


def _is_gemma_model(model: str) -> bool:
    name = (model or "").strip().lower()
    return name.startswith("gemma-") or "/gemma-" in name


def reasoning_effort_for_model(model: str, effort: str) -> str:
    """Map a profile reasoning effort onto a value the target model accepts."""
    value = (effort or "").strip().lower()
    if not _is_gemma_model(model):
        return value
    return _GEMMA_EFFORT.get(value, "minimal")


def strip_model_text(text: str) -> str:
    """Drop Gemma thought markup so JSON extraction sees the answer."""
    cleaned = _THOUGHT_BLOCK.sub("", text or "")
    cleaned = _THOUGHT_OPEN.sub("", cleaned)
    return cleaned.strip()


def _complete(
    client: Any,
    *,
    model: str,
    temperature: float,
    system: str,
    user: str,
    max_tokens: int | None = None,
    reasoning_effort: str = "",
    response_format: dict[str, Any] | None = None,
    provider: str = "",
    base_url: str = "",
    api_key: str = "",
    free_tier: bool = False,
) -> tuple[str, int, int]:
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    base: dict[str, Any] = {
        "model": model,
        "response_format": response_format or {"type": "json_object"},
        "messages": messages,
    }
    effort = reasoning_effort_for_model(model, reasoning_effort)
    if effort:
        base["reasoning_effort"] = effort
    budget = int(max_tokens) if max_tokens is not None and int(max_tokens) > 0 else 0
    classic = dict(base)
    classic["temperature"] = temperature
    if budget:
        classic["max_tokens"] = budget
    modern = dict(base)
    if budget:
        modern["max_completion_tokens"] = budget
    payloads = (modern, classic) if _prefers_completion_tokens(model) else (classic, modern)
    last_exc: BaseException | None = None
    reservation_id = ""
    from gemini_limit import (
        estimate_tokens,
        fit_max_tokens,
        free_tier_applies,
        settle,
        wait_for_slot,
    )

    runtime_base = base_url or str(getattr(client, "base_url", "") or "")
    runtime_key = api_key or str(getattr(client, "api_key", "") or "")
    if free_tier_applies(
        provider=provider, base_url=runtime_base, model=model, profile_free=free_tier
    ):
        prompt_tokens = estimate_tokens(system) + estimate_tokens(user)
        fitted = fit_max_tokens(prompt_tokens, int(max_tokens or 2000), model)
        if max_tokens is None or fitted < int(max_tokens):
            max_tokens = fitted
            classic["max_tokens"] = fitted
            modern["max_completion_tokens"] = fitted
            payloads = (modern, classic) if _prefers_completion_tokens(model) else (classic, modern)
        decision = wait_for_slot(
            api_key=runtime_key,
            model=model,
            tokens=prompt_tokens + int(max_tokens or fitted),
            free_tier=True,
            provider=provider or "gemini",
            base_url=runtime_base,
        )
        reservation_id = str(decision.get("reservation_id") or "")
    for index, payload in enumerate(payloads):
        try:
            response = client.chat.completions.create(**payload)
        except Exception as exc:
            last_exc = exc
            if index == 0 and _parameter_rejected(exc):
                log.warning("LLM rejected temperature/max_tokens for %s; retrying with the other token field", model)
                continue
            raise
        text = strip_model_text(response.choices[0].message.content or "") or "{}"
        inp, out = _usage_from_response(response)
        if reservation_id:
            settle(reservation_id, max(1, inp + out))
        return text, inp, out
    assert last_exc is not None
    raise last_exc


V1_VERSION = ""
V2_MIN_OUTPUT_TOKENS = 16000
DEFAULT_VERIFIER_MODELS = {"openai": "gpt-5.4-mini"}


def signal_prompt_version(requested: str | None = None) -> str:
    """'v1' or 'v2'. The dispatch payload wins over SIGNAL_PROMPT_VERSION."""
    value = str(requested or os.environ.get("SIGNAL_PROMPT_VERSION") or "v2").strip().lower()
    return "v1" if value in {"1", "v1"} else "v2"


def _v1_version() -> str:
    global V1_VERSION
    if not V1_VERSION:
        from jobs.signals import prompt_version

        V1_VERSION = prompt_version("signals-v1", EVENT_SYSTEM)
    return V1_VERSION


def _schema_rejected(exc: BaseException) -> bool:
    lowered = str(exc).lower()
    return any(marker in lowered for marker in ("response_format", "json_schema", "schema", "strict"))


def _complete_events(
    client: Any,
    *,
    version: str,
    model: str,
    temperature: float,
    user: str,
    max_tokens: int | None,
    reasoning_effort: str,
    provider: str = "",
    base_url: str = "",
    api_key: str = "",
    free_tier: bool = False,
) -> tuple[str, int, int, bool]:
    """Event extraction call. v2 asks for strict structured output first."""
    limit = {
        "provider": provider,
        "base_url": base_url,
        "api_key": api_key,
        "free_tier": free_tier,
    }
    if version != "v2":
        text, inp, out = _complete(
            client,
            model=model,
            temperature=temperature,
            system=EVENT_SYSTEM,
            user=user,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            **limit,
        )
        return text, inp, out, False
    from jobs.signals import V2_SYSTEM
    from jobs.signals.schema import RESPONSE_FORMAT

    budget = max(int(max_tokens or 0), V2_MIN_OUTPUT_TOKENS)
    try:
        text, inp, out = _complete(
            client,
            model=model,
            temperature=temperature,
            system=V2_SYSTEM,
            user=user,
            max_tokens=budget,
            reasoning_effort=reasoning_effort,
            response_format=RESPONSE_FORMAT,
            **limit,
        )
        return text, inp, out, True
    except Exception as exc:
        if not _schema_rejected(exc):
            raise
        log.warning("%s rejected structured output; using JSON mode with code validation: %s", model, exc)
    text, inp, out = _complete(
        client,
        model=model,
        temperature=temperature,
        system=V2_SYSTEM,
        user=user,
        max_tokens=budget,
        reasoning_effort=reasoning_effort,
        **limit,
    )
    return text, inp, out, False


def v2_context(
    text: str,
    *,
    title: str,
    location_name: str,
    meeting_name: str,
    session_date: str,
    metadata: dict[str, Any],
) -> str:
    from jobs.signals.jurisdiction import STATES, state_code

    code = state_code(metadata.get("state_code")) or state_code(metadata.get("state_name"))
    lines = [
        "METADATA",
        f"agency: {metadata.get('agency') or 'unknown'}",
        f"state: {f'{code} ({STATES[code]})' if code else 'unknown'}",
        f"place: {metadata.get('geo_name') or location_name or 'unknown'}",
        f"meeting: {meeting_name or title or 'Meeting'}",
        f"meeting_date: {(session_date or '')[:10] or 'unknown'}",
        "",
        "TRANSCRIPT EXCERPTS",
        text,
    ]
    return "\n".join(lines)


def _openai_client(
    *,
    api_key: str,
    base_url: str | None = None,
    timeout: float = 90.0,
) -> Any:
    from openai import OpenAI

    if not api_key:
        raise RuntimeError("LLM API key is not set")
    kwargs: dict[str, Any] = {"api_key": api_key, "timeout": float(timeout or 90.0)}
    url = (base_url or "").strip().rstrip("/")
    if url:
        kwargs["base_url"] = url
    return OpenAI(**kwargs)


def describe_provider_error(exc: BaseException) -> dict[str, str]:
    """Keep the provider status code and a readable failure message.

    Some provider errors stringify as only ``Error code: 429`` when the response
    body is empty. The HTTP reason phrase and any response body still describe
    that failure.
    """
    import json
    from http import HTTPStatus

    text = str(exc).strip()
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    code = str(status or "").strip()

    if not code:
        match = re.search(
            r"(?:error\s*code|status\s*code)\s*[:=]?\s*([1-5]\d{2})\b",
            text,
            re.IGNORECASE,
        )
        if match:
            code = match.group(1)

    code_only = bool(
        re.fullmatch(
            r"(?:error\s*code|status\s*code)\s*[:=]?\s*[1-5]\d{2}",
            text,
            re.IGNORECASE,
        )
    )
    details: list[str] = []
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error_body = body.get("error")
        if isinstance(error_body, dict) and error_body.get("message"):
            details.append(str(error_body["message"]).strip())
        elif isinstance(error_body, str) and error_body.strip():
            details.append(error_body.strip())
        elif body.get("message"):
            details.append(str(body["message"]).strip())
        elif body:
            details.append(json.dumps(body, ensure_ascii=False))
    elif isinstance(body, list) and body:
        details.append(json.dumps(body, ensure_ascii=False))
    elif isinstance(body, str) and body.strip():
        details.append(body.strip())

    if not details and response is not None:
        try:
            content = response.text.strip()
        except Exception:
            content = ""
        if content:
            details.append(content)

    if code_only or not text:
        message = " - ".join(dict.fromkeys(part for part in details if part))
        if not message and code.isdigit():
            try:
                message = HTTPStatus(int(code)).phrase
            except ValueError:
                message = ""
        if not message and response is not None:
            message = str(getattr(response, "reason_phrase", "") or "").strip()
    else:
        message = text

    error = text
    if code_only and message:
        error = f"{text} - {message}"
    elif not error:
        error = message
    return {
        "error": error[:2000],
        "error_code": code,
        "error_message": (message or error)[:2000],
    }


def _is_failover_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    text = str(exc).lower()
    markers = (
        "timed out",
        "timeout",
        "connection",
        "401",
        "402",
        "403",
        "404",
        "429",
        "500",
        "502",
        "503",
        "504",
        "rate limit",
        "overloaded",
        "temporarily unavailable",
        "incorrect api key",
        "invalid api key",
        "authentication",
        "payment required",
        "insufficient_quota",
        "quota",
        "billing",
    )
    if any(m in text for m in markers):
        return True
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None
    return code in {401, 402, 403, 404, 429, 500, 502, 503, 504}


_DEFAULT_EMBED_RETRY_MAX_SECONDS = 15 * 60
_DEFAULT_EMBED_RETRY_BASE_SECONDS = 5.0
_DEFAULT_EMBED_RETRY_CAP_SECONDS = 60.0
_embed_retry_sleep = time.sleep
_embed_retry_monotonic = time.monotonic


def embedding_retry_max_seconds() -> float:
    raw = (os.environ.get("EMBEDDING_RETRY_MAX_SECONDS") or "").strip()
    if not raw:
        return float(_DEFAULT_EMBED_RETRY_MAX_SECONDS)
    try:
        return max(0.0, float(raw))
    except ValueError:
        return float(_DEFAULT_EMBED_RETRY_MAX_SECONDS)


def embedding_retry_base_seconds() -> float:
    raw = (os.environ.get("EMBEDDING_RETRY_BASE_SECONDS") or "").strip()
    if not raw:
        return _DEFAULT_EMBED_RETRY_BASE_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _DEFAULT_EMBED_RETRY_BASE_SECONDS


def embedding_retry_cap_seconds() -> float:
    raw = (os.environ.get("EMBEDDING_RETRY_CAP_SECONDS") or "").strip()
    if not raw:
        return _DEFAULT_EMBED_RETRY_CAP_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _DEFAULT_EMBED_RETRY_CAP_SECONDS


def normalize_llm_configs(
    raw: list[dict[str, Any]] | None,
    *,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Prefer Command-dispatched LLM configs; fall back to worker env keys."""
    out: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        api_key = str(item.get("api_key") or "").strip()
        model = str(item.get("model") or "").strip()
        if not api_key or not model:
            continue
        try:
            timeout = max(10.0, float(item.get("timeout") or 90.0))
        except (TypeError, ValueError):
            timeout = 90.0
        try:
            max_tokens = max(256, int(item.get("max_tokens") or 2000))
        except (TypeError, ValueError):
            max_tokens = 2000
        try:
            temperature = min(2.0, max(0.0, float(item.get("temperature") or 0.2)))
        except (TypeError, ValueError):
            temperature = 0.2
        out.append(
            {
                "role": str(item.get("role") or "primary"),
                "provider": str(item.get("provider") or "openai").strip().lower() or "openai",
                "model": model,
                "base_url": (
                    str(item.get("base_url") or "").strip().rstrip("/")
                    or (
                        "https://generativelanguage.googleapis.com/v1beta/openai"
                        if str(item.get("provider") or "").strip().lower() == "gemini"
                        else None
                    )
                ),
                "api_key": api_key,
                "timeout": timeout,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "reasoning_effort": str(item.get("reasoning_effort") or "").strip().lower(),
                "verifier_model": str(item.get("verifier_model") or "").strip(),
                "free_tier": bool(item.get("free_tier")),
            }
        )
    if out:
        return out
    env = env or {}
    api_key = (env.get("OPENAI_API_KEY") or env.get("CONTENT_LLM_API_KEY") or "").strip()
    if not api_key:
        return []
    model = (
        env.get("OPENAI_CHAT_MODEL")
        or env.get("CONTENT_LLM_MODEL")
        or "gpt-4.1-mini"
    ).strip()
    base = (env.get("OPENAI_BASE_URL") or env.get("CONTENT_LLM_BASE_URL") or "").strip().rstrip("/")
    return [
        {
            "role": "primary",
            "provider": (env.get("CONTENT_LLM_PROVIDER") or "openai").strip().lower() or "openai",
            "model": model,
            "base_url": base or None,
            "api_key": api_key,
            "timeout": 90.0,
            "max_tokens": 2000,
            "temperature": 0.2,
            "reasoning_effort": "",
        }
    ]


def page_excerpt(pages: list[tuple[int, str]], *, max_chars: int = 24000) -> str:
    parts: list[str] = []
    total = 0
    for number, raw in pages:
        piece = " ".join(str(raw or "").split())
        if not piece:
            continue
        block = f"[Page {number}]\n{piece}"
        if total + len(block) > max_chars:
            remaining = max_chars - total
            if remaining > 200:
                parts.append(block[:remaining])
            break
        parts.append(block)
        total += len(block) + 2
    return "\n\n".join(parts)


def split_passages(pages: list[tuple[int, str]]) -> list[dict[str, Any]]:
    """Overlapping page passages. The full transcript is not retained."""
    passages: list[dict[str, Any]] = []
    index = 0
    for number, raw in pages:
        text = str(raw or "")
        start = 0
        while start < len(text):
            end = min(len(text), start + CHUNK_SIZE)
            piece = text[start:end].strip()
            if piece:
                passages.append(
                    {"chunk_index": index, "page_number": int(number or 1), "content": piece}
                )
                index += 1
            if end >= len(text):
                break
            start = end - CHUNK_OVERLAP
    return passages


def _embed_passages_once(
    passages: list[dict[str, Any]],
    *,
    api_key: str,
    model: str,
    dimensions: int,
    provider: str,
    base_url: str = "",
    client: Any = None,
    free_tier: bool = False,
) -> list[dict[str, Any]]:
    if client is None:
        from openai import OpenAI

        if not api_key:
            raise RuntimeError("embedding API key is not set")
        kwargs: dict[str, Any] = {"api_key": api_key, "timeout": 90.0}
        if base_url:
            kwargs["base_url"] = base_url
        client = OpenAI(**kwargs)
    embedded: list[dict[str, Any]] = []
    from gemini_limit import estimate_texts, free_tier_applies, limits_for, settle, wait_for_slot

    limited = free_tier_applies(
        provider=provider, base_url=base_url, model=model, profile_free=free_tier
    )
    start = 0
    while start < len(passages):
        step = 32
        batch = passages[start : start + step]
        if limited:
            tpm = limits_for(model, embedding=True)["tpm"]
            while len(batch) > 1 and estimate_texts([item["content"] for item in batch]) > tpm:
                batch = batch[:-1]
        create_kwargs: dict[str, Any] = {
            "model": model,
            "input": [item["content"] for item in batch],
        }
        if dimensions > 0:
            create_kwargs["dimensions"] = dimensions
        reservation_id = ""
        if limited:
            decision = wait_for_slot(
                api_key=api_key,
                model=model,
                tokens=estimate_texts([item["content"] for item in batch]),
                embedding=True,
                free_tier=True,
                provider=provider,
                base_url=base_url,
            )
            reservation_id = str(decision.get("reservation_id") or "")
        response = client.embeddings.create(**create_kwargs)
        if reservation_id:
            settle(reservation_id, estimate_texts([item["content"] for item in batch]))
        vectors = [item.embedding for item in response.data]
        for item, vector in zip(batch, vectors):
            embedded.append(
                {
                    **item,
                    "embedding": vector,
                    "embedding_provider": provider,
                    "embedding_model": model,
                    "embedding_dimensions": len(vector),
                }
            )
        start += len(batch)
    return embedded


def _embed_passages_with_failover(
    passages: list[dict[str, Any]],
    *,
    api_key: str,
    model: str,
    client: Any,
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    last_error: BaseException | None = None
    for index, runtime in enumerate(candidates):
        try:
            return _embed_passages_once(
                passages,
                api_key=str(runtime.get("api_key") or api_key),
                model=str(runtime.get("model") or model),
                dimensions=int(runtime.get("dimensions") or 1536),
                provider=str(runtime.get("provider") or "openai"),
                base_url=str(runtime.get("base_url") or runtime.get("url") or "").removesuffix("/embeddings"),
                client=client if index == 0 else None,
                free_tier=bool(runtime.get("free_tier")),
            )
        except Exception as exc:
            last_error = exc
            if index + 1 < len(candidates) and _is_failover_error(exc):
                log.warning("Embedding failover from %s: %s", runtime.get("provider"), exc)
                continue
            raise
    if last_error:
        raise last_error
    return []


def embed_passages(
    passages: list[dict[str, Any]],
    *,
    api_key: str = "",
    model: str | None = None,
    client: Any = None,
    runtimes: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Attach an embedding to each passage. The PDF is not included.

    The whole meeting stays on one model. If that provider returns a failover
    error such as an auth, quota, rate-limit, timeout, connection, or 5xx failure,
    the meeting is embedded again with the next runtime. When every runtime fails
    with a failover error, the cycle is retried with exponential backoff for up
    to 15 minutes before the caller stores keyword-only passages.
    """
    if not passages:
        return []
    chosen = (model or os.environ.get("OPENAI_EMBEDDING_MODEL") or "text-embedding-3-small").strip()
    candidates = [item for item in (runtimes or []) if isinstance(item, dict) and item.get("api_key")]
    if not candidates:
        candidates = [{"api_key": api_key, "model": chosen, "dimensions": 1536, "provider": "openai"}]
    started = _embed_retry_monotonic()
    delay = embedding_retry_base_seconds()
    budget = embedding_retry_max_seconds()
    cap = embedding_retry_cap_seconds()
    while True:
        try:
            return _embed_passages_with_failover(
                passages,
                api_key=api_key,
                model=chosen,
                client=client,
                candidates=candidates,
            )
        except Exception as exc:
            if getattr(exc, "daily_exhausted", False) or not _is_failover_error(exc):
                raise
            elapsed = _embed_retry_monotonic() - started
            remaining = budget - elapsed
            if remaining <= 0:
                raise
            wait = min(delay if delay > 0 else remaining, remaining, cap if cap > 0 else remaining)
            if wait <= 0:
                raise
            log.warning(
                "Embedding providers failed; retrying in %.1fs (%.0fs of %.0fs used): %s",
                wait,
                elapsed,
                budget,
                exc,
            )
            _embed_retry_sleep(wait)
            delay = min(delay * 2 if delay > 0 else cap, cap if cap > 0 else delay * 2)


def _v1_events(event_payload: dict[str, Any], version_tag: str) -> list[dict[str, Any]]:
    events = []
    for item in event_payload.get("events") or []:
        if not isinstance(item, dict):
            continue
        event_title = str(item.get("title") or "").strip()
        references = collect_references(item)
        excerpts = [part["quote"] for part in references]
        if not event_title or not excerpts:
            continue
        try:
            confidence = int(item.get("confidence") or 50)
        except (TypeError, ValueError):
            confidence = 50
        confidence = max(0, min(100, confidence))
        if confidence < MIN_CONFIDENCE:
            continue
        attributes = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        attributes = dict(attributes)
        attributes["excerpts"] = excerpts
        attributes["references"] = references
        attributes["prompt_version"] = version_tag
        event_type = str(item.get("event_type") or "other").strip().lower().replace(" ", "_").replace("-", "_")
        summary = str(item.get("summary") or event_title).strip()
        status = review_status(
            event_type,
            confidence,
            title=event_title,
            summary=summary,
            excerpt=excerpts[0],
            attributes=attributes,
        )
        events.append(
            {
                "event_type": event_type,
                "title": event_title[:512],
                "summary": summary,
                "excerpt": excerpts[0],
                "excerpts": excerpts,
                "page_number": 1,
                "confidence": confidence,
                "attributes": attributes,
                "review_status": status,
                "dedupe_key": hashlib.sha256(
                    "|".join(
                        (
                            event_type,
                            event_title.lower(),
                            excerpts[0][:120].lower(),
                        )
                    ).encode("utf-8")
                ).hexdigest(),
            }
        )
    return events


def verifier_for(
    runtime: Any,
    *,
    provider: str,
    model: str,
    verifier_model: str = "",
    web_enabled: bool | None = None,
    free_tier: bool = False,
) -> Any:
    from jobs.signals.hybrid import HybridLLM

    chosen = (
        verifier_model
        or os.environ.get("SIGNAL_VERIFIER_MODEL")
        or DEFAULT_VERIFIER_MODELS.get(provider)
        or model
    ).strip()
    if web_enabled is None:
        web_enabled = os.environ.get("SIGNAL_WEB_RESEARCH", "1").strip().lower() not in {"0", "false", "no", "off"}
    return HybridLLM(
        runtime,
        model=chosen,
        provider=provider,
        web_enabled=web_enabled,
        free_tier=free_tier,
    )


def extract_intelligence(
    pages: list[tuple[int, str]],
    *,
    title: str,
    location_name: str,
    meeting_name: str,
    session_date: str,
    api_key: str = "",
    model: str | None = None,
    client: Any = None,
    llm_configs: list[dict[str, Any]] | None = None,
    signal_prompt: str | None = None,
    metadata: dict[str, Any] | None = None,
    hybrid: bool = True,
) -> dict[str, Any]:
    """Return a summary and events. Raises if the model cannot be called."""
    text = page_excerpt(pages)
    if not text.strip():
        raise ValueError("No transcript text available for intelligence extraction")

    version = signal_prompt_version(signal_prompt)
    metadata = dict(metadata or {})
    metadata.setdefault("location_name", location_name)
    metadata.setdefault("title", meeting_name or title)
    metadata.setdefault("meeting_date", (session_date or "")[:10])
    legacy_context = (
        f"Location: {location_name or 'Unknown location'}\n"
        f"Meeting: {meeting_name or title or 'Meeting'}\n"
        f"Date: {(session_date or '')[:10]}\n\n"
        f"Transcript excerpts:\n{text}"
    )
    event_context = (
        v2_context(
            text,
            title=title,
            location_name=location_name,
            meeting_name=meeting_name,
            session_date=session_date,
            metadata=metadata,
        )
        if version == "v2"
        else legacy_context
    )

    configs = list(llm_configs or [])
    llm_tried: list[dict[str, Any]] = []
    input_tokens = 0
    output_tokens = 0
    structured = False
    used_runtime: Any = None
    used_cfg: dict[str, Any] = {}
    if client is not None:
        # Test/injected client path keeps the old single-shot behavior.
        chosen = (model or os.environ.get("OPENAI_CHAT_MODEL") or "gpt-4.1-mini").strip()
        summary_text_raw, s_in, s_out = _complete(
            client, model=chosen, temperature=0.2, system=SUMMARY_SYSTEM, user=legacy_context
        )
        event_text_raw, e_in, e_out, structured = _complete_events(
            client,
            version=version,
            model=chosen,
            temperature=0.1,
            user=event_context,
            max_tokens=None,
            reasoning_effort="",
        )
        summary_payload = _parse_json(summary_text_raw)
        event_payload = _parse_json(event_text_raw)
        used_model = chosen
        used_provider = "openai"
        used_runtime = client
        input_tokens = s_in + e_in
        output_tokens = s_out + e_out
        llm_tried.append(
            {
                "role": "primary",
                "provider": used_provider,
                "model": used_model,
                "ok": True,
                "status_code": "200",
                "status_message": "OK",
                "failover": "not_needed",
                "failover_reason": "Provider 1 succeeded, so failover was not needed.",
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            }
        )
    else:
        if not configs:
            configs = normalize_llm_configs(
                None,
                env={
                    "OPENAI_API_KEY": api_key or os.environ.get("OPENAI_API_KEY") or "",
                    "OPENAI_CHAT_MODEL": model or os.environ.get("OPENAI_CHAT_MODEL") or "",
                    "CONTENT_LLM_MODEL": os.environ.get("CONTENT_LLM_MODEL") or "",
                    "CONTENT_LLM_API_KEY": os.environ.get("CONTENT_LLM_API_KEY") or "",
                    "CONTENT_LLM_PROVIDER": os.environ.get("CONTENT_LLM_PROVIDER") or "",
                    "CONTENT_LLM_BASE_URL": os.environ.get("CONTENT_LLM_BASE_URL") or "",
                    "OPENAI_BASE_URL": os.environ.get("OPENAI_BASE_URL") or "",
                },
            )
        if not configs:
            raise RuntimeError("No LLM API key configured for intelligence extraction")

        last_exc: Exception | None = None
        summary_payload = None
        event_payload = None
        used_model = ""
        used_provider = "openai"
        for index, cfg in enumerate(configs):
            provider = str(cfg.get("provider") or "openai")
            model_name = str(cfg.get("model") or "").strip()
            role = str(cfg.get("role") or ("primary" if index == 0 else "secondary"))
            if provider == "anthropic":
                last_exc = RuntimeError(
                    "Anthropic is not supported on the worker OpenAI-compatible client; "
                    "use an OpenAI/Gemini/Azure OpenAI-compatible profile"
                )
                has_next = index + 1 < len(configs)
                llm_tried.append(
                    {
                        "role": role,
                        "provider": provider,
                        "model": model_name,
                        "position": index + 1,
                        "ok": False,
                        "error": str(last_exc)[:2000],
                        "error_code": "",
                        "error_message": str(last_exc)[:2000],
                        "status_code": "",
                        "status_message": str(last_exc)[:2000],
                        "failover": "occurred" if has_next else "skipped",
                        "failover_reason": (
                            "The next configured provider was tried."
                            if has_next
                            else "No further provider is configured."
                        ),
                    }
                )
                continue
            try:
                provider_base_url = cfg.get("base_url")
                if not provider_base_url and provider == "gemini":
                    provider_base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
                runtime = _openai_client(
                    api_key=str(cfg["api_key"]),
                    base_url=provider_base_url,
                    timeout=float(cfg.get("timeout") or 90.0) * (3 if version == "v2" else 1),
                )
                max_tokens = int(cfg.get("max_tokens") or 2000)
                effort = str(cfg.get("reasoning_effort") or "").strip()
                limit = {
                    "provider": provider,
                    "base_url": str(provider_base_url or ""),
                    "api_key": str(cfg.get("api_key") or ""),
                    "free_tier": bool(cfg.get("free_tier")),
                }
                summary_text_raw, s_in, s_out = _complete(
                    runtime,
                    model=model_name,
                    temperature=float(cfg.get("temperature") or 0.2),
                    system=SUMMARY_SYSTEM,
                    user=legacy_context,
                    max_tokens=max_tokens,
                    reasoning_effort=effort,
                    **limit,
                )
                event_text_raw, e_in, e_out, structured = _complete_events(
                    runtime,
                    version=version,
                    model=model_name,
                    temperature=min(0.1, float(cfg.get("temperature") or 0.1)),
                    user=event_context,
                    max_tokens=max_tokens,
                    reasoning_effort=effort,
                    **limit,
                )
                summary_payload = _parse_json(summary_text_raw)
                event_payload = _parse_json(event_text_raw)
                used_model = model_name
                used_provider = provider
                used_runtime = runtime
                used_cfg = cfg
                input_tokens = s_in + e_in
                output_tokens = s_out + e_out
                llm_tried.append(
                    {
                        "role": role,
                        "provider": provider,
                        "model": model_name,
                        "position": index + 1,
                        "ok": True,
                        "status_code": "200",
                        "status_message": "OK",
                        "failover": "not_needed",
                        "failover_reason": (
                            f"Provider {index + 1} succeeded, so failover was not needed."
                        ),
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                    }
                )
                break
            except Exception as exc:
                last_exc = exc
                described = describe_provider_error(exc)
                has_next = index + 1 < len(configs)
                can_failover = has_next and _is_failover_error(exc)
                if can_failover:
                    failover = "occurred"
                    failover_reason = "The next configured provider was tried."
                elif not has_next:
                    failover = "skipped"
                    failover_reason = "No further provider is configured."
                else:
                    failover = "skipped"
                    failover_reason = "This failure did not qualify for failover to the next provider."
                llm_tried.append(
                    {
                        "role": role,
                        "provider": provider,
                        "model": model_name,
                        "position": index + 1,
                        "ok": False,
                        "error": described["error"][:2000],
                        "error_code": described["error_code"],
                        "error_message": described["error_message"][:2000],
                        "status_code": described["error_code"],
                        "status_message": described["error_message"][:2000],
                        "failover": failover,
                        "failover_reason": failover_reason,
                    }
                )
                if can_failover:
                    log.warning(
                        "intelligence llm failover from %s/%s model=%s: %s",
                        cfg.get("role"),
                        provider,
                        cfg.get("model"),
                        described["error"],
                    )
                    continue
                setattr(exc, "llm_tried", llm_tried)
                raise
        if summary_payload is None or event_payload is None:
            err = last_exc or RuntimeError("Intelligence extraction failed")
            setattr(err, "llm_tried", llm_tried)
            raise err

    headline = str(summary_payload.get("headline") or f"{meeting_name or title} summary").strip()[:512]
    summary_text = str(summary_payload.get("summary") or "").strip()
    points = summary_payload.get("key_points") or []
    if not isinstance(points, list):
        points = []
    key_points = [str(item).strip() for item in points if str(item).strip()][:10]

    signals: dict[str, Any] = {"prompt": version, "structured_output": structured}
    if version == "v2":
        from jobs.signals import V2_VERSION, pipeline
        from jobs.signals.schema import SchemaError
        from jobs.signals.transcript_index import TranscriptIndex

        full_text = page_excerpt(pages, max_chars=10**9)
        verifier = (
            verifier_for(
                used_runtime,
                provider=used_provider,
                model=used_model,
                verifier_model=str(used_cfg.get("verifier_model") or ""),
                free_tier=bool(used_cfg.get("free_tier")),
            )
            if hybrid and used_runtime is not None
            else None
        )
        try:
            result = pipeline.process(
                event_payload,
                index=TranscriptIndex.build(full_text),
                full_text=full_text,
                metadata=metadata,
                llm=verifier,
                research=hybrid,
            )
        except SchemaError as exc:
            result = {
                "events": [],
                "dropped": [{"title": "", "stage": "schema", "reason": str(exc)}],
                "jurisdiction": {},
                "prompt_version": V2_VERSION,
                "hybrid_usage": dict(verifier.usage) if verifier is not None else {},
            }
        events = result["events"]
        signals.update(
            {
                "prompt_version": result["prompt_version"],
                "candidates": len(event_payload.get("events") or []),
                "shipped": sum(1 for event in events if event["review_status"] == "accepted"),
                "watch": sum(1 for event in events if event["review_status"] != "accepted"),
                "dropped": result["dropped"],
                "jurisdiction": result["jurisdiction"],
                "hybrid_usage": result["hybrid_usage"],
            }
        )
        usage = result["hybrid_usage"] or {}
        input_tokens += int(usage.get("input_tokens") or 0)
        output_tokens += int(usage.get("output_tokens") or 0)
    else:
        signals["prompt_version"] = _v1_version()
        events = _v1_events(event_payload, signals["prompt_version"])

    return {
        "model": used_model,
        "provider": used_provider,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "llm_tried": llm_tried,
        "prompt_version": signals["prompt_version"],
        "signals": signals,
        "raw_events": event_payload,
        "summary": {
            "headline": headline,
            "summary_text": summary_text,
            "key_points": key_points,
        },
        "events": events,
    }

def post_intelligence(
    *,
    url: str,
    token: str,
    worker_id: str,
    meeting_id: str,
    payload: dict[str, Any],
) -> None:
    import httpx

    if not url:
        raise RuntimeError("Intelligence callback URL is missing")
    body = {"meeting_id": meeting_id, **payload}
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Worker-Id": worker_id,
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=120.0) as client:
        response = client.post(url, headers=headers, json=body)
    if response.status_code >= 400:
        raise RuntimeError(
            f"Command intelligence post returned {response.status_code}: {response.text[:300]}"
        )
