"""LLM-backed verification steps that run after extraction.

- Topic-match verifier: is each quote about this signal's project?
- Outcome look-ahead: read the 90 seconds after the item for its vote.
- Translation: English renderings of non-English quotes for review.
- Procurement history and web verification: one web-search call that looks
  for prior awards and open solicitations and checks the signal against
  public sources.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from jobs.signals import schema
from jobs.signals.enrich import VOTE
from jobs.signals.transcript_index import TranscriptIndex

log = logging.getLogger(__name__)

LOOKAHEAD_SECONDS = 90
LOOKAHEAD_OUTCOMES = {"unknown", "motion_made"}

TOPIC_SYSTEM = """You check whether transcript quotes support a specific signal.
For each quote decide:
- "yes": the quote names or unambiguously refers to the signal's project or line item.
- "weak": the quote is near the item but the project cannot be identified from it.
- "no": the quote is about a different agenda item, or about procedure (agenda order, consent calendar logistics, roll call for another item, greetings).
Quotes may be in any language. Judge meaning, not wording.
Return JSON only: {"events":[{"id":0,"quotes":[{"id":0,"verdict":"yes|weak|no","reason":"short"}]}]}"""

LOOKAHEAD_SYSTEM = """You read the transcript text that follows an agenda item and report how the body acted on THAT item.
Return JSON only: {"outcome":"approved|denied|tabled|motion_made|none","quote":"","reason":""}
- "approved" / "denied" / "tabled": only when the text shows the completed vote or decision for this item (e.g. "motion carries", roll call of ayes, "passes unanimously").
- "motion_made": a motion or second is heard but no result.
- "none": the text moves to another item or shows nothing.
quote: one verbatim contiguous passage (1 to 3 sentences) from the text that shows the result, copied exactly, timestamps allowed. Empty when outcome is none."""

TRANSLATE_SYSTEM = """Translate each quote into plain English. Keep names, numbers and dates exactly.
Return JSON only: {"quotes":[{"id":0,"english":""}]}"""

RESEARCH_INSTRUCTIONS = """You verify a government procurement signal for Sentinel using web search.
Search the agency's website, bid/procurement portal, council or board minutes and local news for THIS project.
The state on file may be wrong: many place names exist in several states. Find the project first, then report the state your sources place it in.
Never cite sentinelbyhc.com; it is the system being checked.
Return JSON only, no prose, no markdown:
{
 "verification": {"status": "confirmed|not_found|contradicted", "state_code": "two-letter US state where your sources place this project, or null", "sources": [{"url": "", "title": "", "supports": "what this source confirms"}], "notes": ""},
 "procurement_history": {
   "prior_awards": [{"firm": "", "scope": "design|construction|construction_management|equipment|software|services|other", "date": "", "url": "", "evidence": ""}],
   "solicitations": [{"title": "", "status": "open|closed|awarded|unknown", "date": "", "url": ""}],
   "notes": ""
 }
}
known_portal_records are bid-portal notices Sentinel already holds for this place; check whether each is this project and include the ones that are in solicitations.
Rules: "confirmed" only when a source describes the same project at the same agency. "contradicted" only when a source shows the project, amount or action is wrong; a different state is not a contradiction, report it in state_code. List prior awards and solicitations only for this exact project, each with a URL and a date. Do not guess."""

SELF_DOMAINS = ("sentinelbyhc.com",)
AWARD_LOOKBACK_YEARS = 3
OPEN_SOLICITATION_DAYS = 180
_BUILD = re.compile(r"\bconstruct(?:ed|ion|ing)?\b|\bbuil(?:d|ding|t)\b|\brehabilitat", re.I)
_FINANCE = re.compile(r"\b(?:loans?|bonds?|warrant\s+article|SRF|financ\w*)\b", re.I)


PORTAL_MIN_SHARED = 2
_PORTAL_STOP = {
    "city", "county", "town", "village", "district", "project", "projects", "services", "service",
    "public", "works", "improvement", "improvements", "request", "proposal", "proposals", "bid", "bids",
    "rfp", "rfq", "the", "and", "for", "with", "from", "phase", "annual", "contract", "program",
}


def _words(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z][a-z0-9-]{3,}", (text or "").lower()) if word not in _PORTAL_STOP}


def _portal_status(raw: str) -> str:
    low = (raw or "").lower()
    if "award" in low:
        return "awarded"
    if any(word in low for word in ("open", "active", "published", "accepting")):
        return "open"
    if any(word in low for word in ("closed", "cancel", "expired")):
        return "closed"
    return "unknown"


def portal_matches(event: dict[str, Any], records: Any) -> list[dict[str, Any]]:
    """Bid-portal notices for this project: at least two distinctive shared words with the finding."""
    if not isinstance(records, list):
        return []
    mine = _words(f"{event.get('title') or ''} {event.get('summary') or ''}")
    found = []
    for record in records:
        if not isinstance(record, dict) or not _external(str(record.get("url") or "")):
            continue
        shared = mine & _words(f"{record.get('title') or ''} {record.get('summary') or ''}")
        if len(shared) < PORTAL_MIN_SHARED:
            continue
        found.append(
            {
                "title": str(record.get("title") or "")[:200],
                "status": _portal_status(str(record.get("status") or "")),
                "date": str(record.get("published_at") or "")[:40],
                "url": str(record.get("url") or "")[:500],
                "source": "portal",
                "shared_words": sorted(shared)[:6],
            }
        )
    found.sort(key=lambda item: -len(item["shared_words"]))
    return found[:8]


def _external(url: str) -> bool:
    return url.startswith("http") and not any(domain in url.lower() for domain in SELF_DOMAINS)


def _year_month(value: str) -> tuple[int, int] | None:
    match = re.search(r"(20\d{2})(?:-(\d{1,2}))?", value or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2) or 6)


def _months_between(a: tuple[int, int], b: tuple[int, int]) -> int:
    return (a[0] - b[0]) * 12 + (a[1] - b[1])


class HybridLLM:
    """A cheaper verifier model on the provider that served extraction."""

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        provider: str = "openai",
        web_model: str | None = None,
        web_enabled: bool = True,
        max_tokens: int = 4000,
        free_tier: bool = False,
    ) -> None:
        self.client = client
        self.model = model
        self.provider = provider
        self.free_tier = free_tier
        self.web_model = web_model or model
        self.web_enabled = web_enabled and provider == "openai"
        self.max_tokens = max_tokens
        self.usage = {"calls": 0, "web_calls": 0, "input_tokens": 0, "output_tokens": 0, "errors": 0}

    def json(self, system: str, user: str) -> dict[str, Any] | None:
        from jobs.intelligence_extract import _complete, _parse_json

        try:
            text, inp, out = _complete(
                self.client,
                model=self.model,
                temperature=0.0,
                system=system,
                user=user,
                max_tokens=self.max_tokens,
                provider=self.provider,
                free_tier=self.free_tier,
            )
            self.usage["calls"] += 1
            self.usage["input_tokens"] += inp
            self.usage["output_tokens"] += out
            return _parse_json(text)
        except Exception as exc:
            self.usage["errors"] += 1
            log.warning("hybrid %s call failed: %s", self.model, exc)
            return None

    def web_json(self, query: str) -> dict[str, Any] | None:
        if not self.web_enabled:
            return None
        try:
            response = self.client.responses.create(
                model=self.web_model,
                tools=[{"type": "web_search"}],
                instructions=RESEARCH_INSTRUCTIONS,
                input=query,
            )
            self.usage["web_calls"] += 1
            usage = getattr(response, "usage", None)
            if usage is not None:
                self.usage["input_tokens"] += int(getattr(usage, "input_tokens", 0) or 0)
                self.usage["output_tokens"] += int(getattr(usage, "output_tokens", 0) or 0)
            text = str(getattr(response, "output_text", "") or "")
            match = re.search(r"\{[\s\S]*\}", text)
            return json.loads(match.group(0)) if match else None
        except Exception as exc:
            self.usage["errors"] += 1
            log.warning("hybrid web search failed: %s", exc)
            return None


def verify_topics(events: list[dict[str, Any]], llm: HybridLLM | None) -> None:
    """Drop quotes the verifier says are about something else; flag weak ones."""
    if llm is None or not events:
        return
    payload = [
        {
            "id": i,
            "title": event["title"],
            "summary": event["summary"],
            "quotes": [{"id": j, "text": ref["quote"][:1500]} for j, ref in enumerate(event["references"])],
        }
        for i, event in enumerate(events)
    ]
    result = llm.json(TOPIC_SYSTEM, json.dumps({"signals": payload}, ensure_ascii=False))
    if not result:
        for event in events:
            event.setdefault("validation", {})["topic"] = {"status": "unavailable"}
        return
    verdicts: dict[tuple[int, int], dict[str, str]] = {}
    for item in result.get("events") or []:
        if not isinstance(item, dict):
            continue
        for quote in item.get("quotes") or []:
            if isinstance(quote, dict):
                try:
                    verdicts[(int(item.get("id")), int(quote.get("id")))] = {
                        "verdict": str(quote.get("verdict") or "").lower(),
                        "reason": str(quote.get("reason") or "")[:200],
                    }
                except (TypeError, ValueError):
                    continue
    for i, event in enumerate(events):
        kept, removed, weak = [], [], 0
        for j, ref in enumerate(event["references"]):
            verdict = verdicts.get((i, j), {"verdict": "yes", "reason": "not judged"})
            ref["topic_verdict"] = verdict["verdict"]
            if verdict["verdict"] == "no":
                removed.append({"heading": ref["heading"], "quote": ref["quote"][:300], "reason": verdict["reason"]})
                continue
            if verdict["verdict"] == "weak":
                weak += 1
            kept.append(ref)
        event["references"] = kept
        if kept and weak == len(kept) and "quote_topic_weak" not in event["flags"]:
            event["flags"].append("quote_topic_weak")
        event.setdefault("validation", {})["topic"] = {
            "status": "checked",
            "removed": removed,
            "weak": weak,
            "kept": len(kept),
        }


def outcome_lookahead(event: dict[str, Any], index: TranscriptIndex, llm: HybridLLM | None) -> None:
    """Re-read the 90 seconds after the item when the outcome is not in the excerpt."""
    if event["outcome"] not in LOOKAHEAD_OUTCOMES or not event["references"]:
        return
    last = max(event["references"], key=lambda ref: ref.get("end_offset") or 0)
    offset = last.get("end_offset")
    if offset is None:
        return
    following = index.text_after(offset, LOOKAHEAD_SECONDS)
    record: dict[str, Any] = {"from": event["outcome"], "window_chars": len(following)}
    if not following or not VOTE.search(following):
        record["result"] = "no_vote_language"
        event["outcome_lookahead"] = record
        return
    if llm is None:
        record["result"] = "vote_language_unverified"
        event["outcome_lookahead"] = record
        return
    answer = llm.json(
        LOOKAHEAD_SYSTEM,
        json.dumps(
            {
                "item": event["title"],
                "summary": event["summary"],
                "last_quote": last["quote"][-800:],
                "following_text": following,
            },
            ensure_ascii=False,
        ),
    ) or {}
    outcome = str(answer.get("outcome") or "none").lower()
    quote = str(answer.get("quote") or "")
    match = index.find(quote, min_score=90.0) if quote else None
    record.update({"answer": outcome, "reason": str(answer.get("reason") or "")[:300]})
    if outcome in {"approved", "denied", "tabled"} and match is not None:
        event["outcome"] = outcome
        if "outcome_not_in_excerpt" in event["flags"]:
            event["flags"].remove("outcome_not_in_excerpt")
        if len(event["references"]) < 5:
            event["references"].append(
                {
                    "heading": "Vote",
                    "quote": match.text,
                    "match_score": match.score,
                    "start_sec": match.start_sec,
                    "end_sec": match.end_sec,
                    "page_number": match.page_number,
                    "offset": match.start,
                    "end_offset": match.end,
                    "source": "outcome_lookahead",
                }
            )
        record["result"] = f"outcome set to {outcome}"
    else:
        record["result"] = "unchanged" if match is not None or not quote else "quote_not_verified"
    event["outcome_lookahead"] = record


def translate_quotes(event: dict[str, Any], llm: HybridLLM | None) -> None:
    if llm is None or event.get("language", "en") == "en":
        return
    answer = llm.json(
        TRANSLATE_SYSTEM,
        json.dumps({"quotes": [{"id": i, "text": ref["quote"]} for i, ref in enumerate(event["references"])]}, ensure_ascii=False),
    )
    for item in (answer or {}).get("quotes") or []:
        try:
            ref = event["references"][int(item.get("id"))]
        except (TypeError, ValueError, IndexError):
            continue
        english = " ".join(str(item.get("english") or "").split())
        if english:
            ref["quote_en"] = english


def _with_portal(history: dict[str, Any], portal: list[dict[str, Any]]) -> dict[str, Any]:
    known = {item.get("url") for item in history.get("solicitations") or []}
    extra = [item for item in portal if item["url"] not in known]
    history["solicitations"] = (list(history.get("solicitations") or []) + extra)[:12]
    if extra:
        note = f"{len(extra)} bid-portal record(s) from Sentinel's portal index."
        history["notes"] = f"{history.get('notes') or ''} {note}".strip()[:500]
    return history


def research(event: dict[str, Any], metadata: dict[str, Any], llm: HybridLLM | None) -> None:
    """Web verification plus procurement history from web search and stored bid-portal records."""
    attrs = event["attributes"]
    portal = portal_matches(event, metadata.get("portal_records"))
    meeting_date = str(metadata.get("meeting_date") or "")
    if llm is None or not llm.web_enabled:
        attrs["web_verification"] = {"status": "skipped", "reason": "web search unavailable"}
        if portal:
            attrs["procurement_history"] = _with_portal({"prior_awards": [], "solicitations": [], "notes": ""}, portal)
            apply_research(event, meeting_date=meeting_date)
        return
    query = json.dumps(
        {
            "signal_title": event["title"],
            "summary": event["summary"],
            "agency": attrs.get("agency") or metadata.get("agency"),
            "place": (attrs.get("jurisdiction") or {}).get("place"),
            "state_on_file": attrs.get("state"),
            "meeting_date": metadata.get("meeting_date"),
            "amount": attrs.get("amount"),
            "known_portal_records": [
                {"title": item["title"], "status": item["status"], "date": item["date"], "url": item["url"]}
                for item in portal
            ],
        },
        ensure_ascii=False,
    )
    answer = llm.web_json(query)
    if not answer:
        attrs["web_verification"] = {"status": "error", "reason": "no usable research answer"}
        if portal:
            attrs["procurement_history"] = _with_portal({"prior_awards": [], "solicitations": [], "notes": ""}, portal)
            apply_research(event, meeting_date=meeting_date)
        return
    verification = answer.get("verification") if isinstance(answer.get("verification"), dict) else {}
    status = str(verification.get("status") or "not_found").lower()
    if status not in {"confirmed", "not_found", "contradicted"}:
        status = "not_found"
    sources = [
        {
            "url": str(item.get("url") or "")[:500],
            "title": str(item.get("title") or "")[:200],
            "supports": str(item.get("supports") or "")[:300],
        }
        for item in verification.get("sources") or []
        if isinstance(item, dict) and _external(str(item.get("url") or ""))
    ][:5]
    attrs["web_verification"] = {
        "status": status if sources or status == "not_found" else "not_found",
        "state_code": (str(verification.get("state_code") or "").upper()[:2] or None),
        "sources": sources,
        "notes": str(verification.get("notes") or "")[:500],
    }

    history = answer.get("procurement_history") if isinstance(answer.get("procurement_history"), dict) else {}
    awards = [
        {
            "firm": str(item.get("firm") or "")[:200],
            "scope": str(item.get("scope") or "other").lower(),
            "date": str(item.get("date") or "")[:40],
            "url": str(item.get("url") or "")[:500],
            "evidence": str(item.get("evidence") or "")[:300],
        }
        for item in history.get("prior_awards") or []
        if isinstance(item, dict) and item.get("firm") and _external(str(item.get("url") or ""))
    ][:8]
    solicitations = [
        {
            "title": str(item.get("title") or "")[:200],
            "status": str(item.get("status") or "unknown").lower(),
            "date": str(item.get("date") or "")[:40],
            "url": str(item.get("url") or "")[:500],
        }
        for item in history.get("solicitations") or []
        if isinstance(item, dict) and _external(str(item.get("url") or ""))
    ][:8]
    attrs["procurement_history"] = _with_portal(
        {
            "prior_awards": awards,
            "solicitations": solicitations,
            "notes": str(history.get("notes") or "")[:500],
        },
        portal,
    )
    apply_research(event, meeting_date=meeting_date)


def apply_research(event: dict[str, Any], *, meeting_date: str = "") -> None:
    """Fold research findings into scope, class and jurisdiction."""
    attrs = event["attributes"]
    history = attrs.get("procurement_history") or {}
    changes: list[str] = []
    meeting = _year_month(meeting_date)
    researched: list[str] = []
    for award in history.get("prior_awards") or []:
        when = _year_month(award.get("date") or "")
        recent = bool(meeting and when and 0 <= _months_between(meeting, when) <= AWARD_LOOKBACK_YEARS * 12)
        award["applies"] = recent
        if not recent:
            continue
        scope = award["scope"] if award["scope"] in schema.SCOPES else "other"
        if scope not in researched and scope not in attrs["open_scope"]:
            researched.append(scope)
            changes.append(f"research award: {scope} ({award['firm']})")
    attrs["research_awarded_scope"] = researched

    quotes = " ".join(ref["quote"] for ref in event.get("references") or [])
    covered = set(researched) | set(attrs.get("awarded_scope") or [])
    if event["signal_class"] == "pre_rfp" and "design" in covered and covered & {"construction", "construction_management"}:
        if _FINANCE.search(event["summary"] + " " + quotes):
            event["signal_class"] = "financing_only"
            attrs["procurement_phase"] = "financing_only"
            changes.append("design and construction already contracted: pre_rfp -> financing_only")
        else:
            event["signal_class"] = "closed_procurement"
            attrs["procurement_phase"] = "named_implementer"
            changes.append("design and construction already contracted: pre_rfp -> closed_procurement")
    elif (
        event["signal_class"] == "pre_rfp"
        and researched
        and set(researched) <= {"design", "services"}
        and not attrs["open_scope"]
        and _BUILD.search(quotes)
    ):
        attrs["open_scope"] = ["construction"]
        changes.append("design already contracted; quotes describe construction ahead: open_scope = construction")

    for item in history.get("solicitations") or []:
        when = _year_month(item.get("date") or "")
        current = bool(meeting and when and abs(_months_between(meeting, when)) * 30 <= OPEN_SOLICITATION_DAYS)
        if item["status"] == "open" and current and event["signal_class"] == "pre_rfp":
            event["signal_class"] = "bid_stage"
            attrs["procurement_phase"] = "bid_stage"
            attrs["solicitation_open"] = True
            changes.append(f"solicitation already open ({item['title'][:80]}): pre_rfp -> bid_stage")
            break

    jurisdiction = attrs.get("jurisdiction") or {}
    found_state = (attrs.get("web_verification") or {}).get("state_code")
    if found_state and jurisdiction.get("state_code"):
        if found_state != jurisdiction["state_code"]:
            jurisdiction["status"] = "conflict"
            jurisdiction["suggested_state_code"] = found_state
            jurisdiction["topic_allowed"] = False
            jurisdiction.setdefault("evidence", []).append(f"web sources place this agency in {found_state}")
            changes.append(f"jurisdiction conflict: web says {found_state}")
        elif jurisdiction.get("status") == "ambiguous":
            jurisdiction["status"] = "confirmed"
            jurisdiction["topic_allowed"] = True
            jurisdiction.setdefault("evidence", []).append("web sources confirm the state")
    if changes:
        attrs.setdefault("research_changes", []).extend(changes)
