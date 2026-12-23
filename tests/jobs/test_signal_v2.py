"""v2 signal pipeline: schema, quote and claim validators, caps, gate, jurisdiction."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

from jobs.intelligence_extract import extract_intelligence  # noqa: E402
from jobs.signals import V2_VERSION, enrich, jurisdiction, pipeline, schema, scoring, validators  # noqa: E402
from jobs.signals.transcript_index import TranscriptIndex  # noqa: E402

TRANSCRIPT = (
    "[Page 1]\n"
    "11:30 Next item. 11:44 Resolution 26-223, a resolution setting bid letting date and setting public "
    "hearing date for review and approval of the plan, specifications, form of contract, and estimated cost "
    "for the 13th Avenue Southwest reconstruction project. 12:00 The bid letting is set for January 19, 2027. "
    "Do I have a motion? 12:06 I'll move approval. 12:08 Second. 12:10 Roll call please. 12:12 Roie, yes. "
    "12:14 Wolf, yes. 12:16 Motion carries. 12:20 Next, staff say the department's FY28 request includes "
    "$100,000 for the water appropriation database upgrade. 12:40 That is a new enhancement request."
)


def _raw_event(**overrides):
    event = {
        "event_type": "procurement",
        "title": "13th Avenue Southwest reconstruction",
        "summary": "A resolution sets the bid letting date of January 19, 2027 for the 13th Avenue Southwest reconstruction project.",
        "signal_class": "bid_stage",
        "outcome": "motion_made",
        "speaker_role": "elected",
        "solicitation_link": {"level": "explicit", "basis": "reference 0"},
        "references": [
            {
                "heading": "Motion",
                "quote": "Resolution 26-223, a resolution setting bid letting date and setting public hearing date for "
                "review and approval of the plan, specifications, form of contract, and estimated cost for the 13th "
                "Avenue Southwest reconstruction project. The bid letting is set for January 19, 2027.",
                "start_sec": None,
                "end_sec": None,
            }
        ],
        "claims": [{"type": "date", "value": "January 19, 2027", "reference_index": 0}],
        "attributes": {
            "amount": None,
            "deadline": "January 19, 2027",
            "actor": None,
            "agency": None,
            "state": "AL",
            "pre_rfp_stage": None,
            "procurement_phase": "bid_stage",
            "horizon": "soon",
            "awarded_scope": [],
            "open_scope": [],
        },
        "scores": {"evidence_support": 88, "procurement_likelihood": 75},
        "flags": [],
        "language": "en",
    }
    event.update(overrides)
    return event


def test_schema_rejects_values_outside_the_enums() -> None:
    valid, rejected = schema.validate_response(
        {"events": [_raw_event(), _raw_event(signal_class="maybe_rfp"), _raw_event(outcome="authorized")]}
    )
    assert len(valid) == 1
    assert [item["stage"] for item in rejected] == ["schema", "schema"]
    assert "signal_class" in rejected[0]["reason"]


def test_schema_is_strict_for_structured_output() -> None:
    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(schema.RESPONSE_SCHEMA)


def test_quote_validator_keeps_verbatim_span_with_timestamps_and_drops_invented_quotes() -> None:
    index = TranscriptIndex.build(TRANSCRIPT)
    event = schema.validate_event(
        _raw_event(
            references=[
                _raw_event()["references"][0],
                {"heading": "Budget", "quote": "The council approved $4 million for a new library on Main Street.", "start_sec": None, "end_sec": None},
            ]
        )
    )
    validators.validate_quotes(event, index)
    assert len(event["references"]) == 1
    ref = event["references"][0]
    assert "12:00" in ref["quote"]
    assert ref["start_sec"] == 704 and ref["end_sec"] >= 720
    assert event["validation"]["quotes"]["dropped"][0]["reason"] == "not_in_transcript"


def test_quote_validator_accepts_near_verbatim_quotes() -> None:
    index = TranscriptIndex.build(TRANSCRIPT)
    quote = "resolution setting bid letting date and setting public hearing date for review and aproval of the plan specifications form of contract"
    match = index.find(quote)
    assert match is not None and match.score >= 90


def test_claim_validator_removes_unsupported_figures_and_charges_evidence() -> None:
    index = TranscriptIndex.build(TRANSCRIPT)
    event = schema.validate_event(
        _raw_event(
            summary="A resolution sets the bid letting date of January 19, 2027 for the 13th Avenue Southwest reconstruction project. The project is estimated at $2.4 million by Snyder & Associates.",
        )
    )
    validators.validate_quotes(event, index)
    validators.validate_claims(event, metadata_text="Waverly City Council Waverly AL")
    unsupported = {item["value"] for item in event["validation"]["claims"]["unsupported"]}
    assert "$2.4 million" in unsupported
    assert any("Snyder" in value for value in unsupported)
    assert "2.4" not in event["summary"]
    assert event["scores"]["evidence_support"] == 88 - 10 * len(unsupported)


def test_claim_numbers_normalize_millions_and_self_corrections() -> None:
    quotes = "we were awarded uh 7.5 million Sarah 7.1 $7.1 million for improvements to Skyline Drive"
    claim = validators.extract_claims("A $7.1 million grant funds Skyline Drive.", {})[0]
    assert validators.claim_supported(claim, quotes)
    wrong = validators.extract_claims("A $7.3 million grant.", {})[0]
    assert not validators.claim_supported(wrong, quotes)


@pytest.mark.parametrize(
    ("overrides", "score", "limit"),
    [
        ({"speaker_role": "public_commenter", "signal_class": "other"}, "procurement_likelihood", 30),
        ({"signal_class": "financing_only"}, "procurement_likelihood", 45),
        (
            {"signal_class": "pre_rfp", "attributes": {**_raw_event()["attributes"], "procurement_phase": "named_implementer", "awarded_scope": ["design"]}},
            "procurement_likelihood",
            30,
        ),
        ({"outcome": "unknown", "summary": "The council approved the reconstruction project."}, "evidence_support", 50),
    ],
)
def test_caps(overrides, score, limit) -> None:
    raw = _raw_event(**overrides)
    raw["scores"] = {"evidence_support": 95, "procurement_likelihood": 90}
    event = schema.validate_event(raw)
    scoring.apply_caps(event)
    assert event["scores"][score] <= limit


def test_no_amount_or_timing_caps_likelihood_at_70() -> None:
    raw = _raw_event(signal_class="pre_rfp", claims=[], summary="Staff discussed replacing the roof.")
    raw["attributes"] = {**raw["attributes"], "deadline": None}
    raw["scores"] = {"evidence_support": 90, "procurement_likelihood": 90}
    event = schema.validate_event(raw)
    scoring.apply_caps(event)
    assert event["scores"]["procurement_likelihood"] == 70


def test_loan_or_bond_authorization_without_a_bid_is_financing_only() -> None:
    raw = _raw_event(
        signal_class="pre_rfp",
        outcome="approved",
        solicitation_link={"level": "inferred", "basis": "loan"},
        summary="The council approved a $1.5 million loan for the lagoon and intake improvements.",
    )
    raw["references"][0]["quote"] = "Approve the $1.5 million loan from the Municipal Bond Bank for the lagoon and intake."
    raw["attributes"] = {**raw["attributes"], "procurement_phase": None}
    raw["scores"] = {"evidence_support": 90, "procurement_likelihood": 90}
    event = schema.validate_event(raw)
    scoring.apply_caps(event)
    scoring.ship_gate(event)
    assert event["signal_class"] == "financing_only"
    assert event["scores"]["procurement_likelihood"] <= 45
    assert event["tier"] == "watch"


def test_closed_procurement_needs_an_approved_award() -> None:
    raw = _raw_event(
        signal_class="closed_procurement",
        outcome="proposed",
        summary="A warrant article would fund the school renovation with $38 million in bonds.",
    )
    raw["references"][0]["quote"] = "Authorize the issuance of 38,000,000 of bonds or notes for the renovation."
    event = schema.validate_event(raw)
    scoring.apply_caps(event)
    assert event["signal_class"] == "financing_only"


def test_planned_letting_in_discussion_stays_pre_rfp() -> None:
    raw = _raw_event(outcome="discussed", speaker_role="vendor")
    event = schema.validate_event(raw)
    scoring.apply_caps(event)
    assert event["signal_class"] == "pre_rfp"
    assert event["solicitation_link"]["level"] == "explicit"
    assert event["attributes"]["pre_rfp_stage"] == "procurement_planning"


def test_summary_with_unremovable_unsupported_figure_is_held_at_watch() -> None:
    raw = _raw_event(summary="The council set a $9 million bid letting for January 19, 2027.")
    event = schema.validate_event(raw)
    validators.validate_claims(event)
    assert event["validation"]["claims"]["residual"] == ["$9 million"]
    scoring.apply_caps(event)
    scoring.ship_gate(event)
    assert event["tier"] == "watch"


def test_research_ignores_own_site_old_awards_and_reclassifies_contracted_projects() -> None:
    from jobs.signals import hybrid

    raw = _raw_event(signal_class="pre_rfp", outcome="requested", summary="A $38 million bond for the school renovation.")
    event = schema.validate_event(raw)
    event["attributes"]["procurement_history"] = {
        "prior_awards": [
            {"firm": "Harriman", "scope": "design", "date": "2025-03", "url": "https://example.gov/a"},
            {"firm": "Harvey", "scope": "construction_management", "date": "2025-05", "url": "https://example.gov/b"},
            {"firm": "Old Co", "scope": "software", "date": "2019-01", "url": "https://example.gov/c"},
        ],
        "solicitations": [],
    }
    hybrid.apply_research(event, meeting_date="2026-12-17")
    assert event["attributes"]["research_awarded_scope"] == ["design", "construction_management"]
    assert event["signal_class"] == "financing_only"
    assert hybrid._external("https://www.sentinelbyhc.com/opportunities/x") is False


def test_portal_records_for_the_project_reach_research_without_web_search() -> None:
    from jobs.signals import hybrid

    raw = _raw_event(
        signal_class="pre_rfp",
        outcome="requested",
        title="Skyline Drive rehabilitation construction",
        summary="Staff plan the Skyline Drive rehabilitation construction letting.",
    )
    event = schema.validate_event(raw)
    records = [
        {
            "title": "Skyline Drive Rehabilitation - Quincy Street to Tower Road",
            "status": "Open",
            "published_at": "2026-11-20",
            "url": "https://rapidcity.bonfirehub.com/opportunities/1",
        },
        {"title": "Airport terminal paving", "status": "Open", "published_at": "2026-11-20", "url": "https://x.bonfirehub.com/2"},
        {"title": "Skyline Drive rehabilitation", "status": "Open", "published_at": "2026-11-20", "url": "https://www.sentinelbyhc.com/x"},
    ]
    matched = hybrid.portal_matches(event, records)
    assert [item["url"] for item in matched] == ["https://rapidcity.bonfirehub.com/opportunities/1"]

    hybrid.research(event, {"portal_records": records, "meeting_date": "2026-12-17"}, None)

    history = event["attributes"]["procurement_history"]
    assert history["solicitations"][0]["source"] == "portal"
    assert event["signal_class"] == "bid_stage"
    assert event["attributes"]["solicitation_open"] is True


@pytest.mark.parametrize(
    ("signal_class", "evidence", "likelihood", "tier"),
    [
        ("pre_rfp", 80, 60, "pre_rfp"),
        ("pre_rfp", 69, 90, "watch"),
        ("pre_rfp", 90, 49, "watch"),
        ("pre_rfp", 45, 90, "drop"),
        ("bid_stage", 80, 10, "bid_stage"),
        ("financing_only", 80, 45, "watch"),
        ("closed_procurement", 85, 10, "award"),
        ("policy_or_revenue", 90, 10, "drop"),
        ("other", 39, 10, "drop"),
    ],
)
def test_ship_gate(signal_class, evidence, likelihood, tier) -> None:
    event = {"signal_class": signal_class, "scores": {"evidence_support": evidence, "procurement_likelihood": likelihood}}
    scoring.ship_gate(event)
    assert event["tier"] == tier
    assert event["confidence"] == min(evidence, likelihood)


def test_non_english_quotes_route_to_translation_review() -> None:
    event = {"references": [{"quote": "Así que seguiremos el orden de los eventos en el calendario de consentimiento para la ciudad."}], "flags": []}
    enrich.route_language(event)
    assert event["language"] == "es"
    assert event["review_route"] == "translation"
    assert "interpreted_or_translated" in event["flags"]


def test_jurisdiction_takes_state_from_metadata_and_flags_conflicts() -> None:
    text = "Welcome to Waverly, Iowa. The Iowa DOT letting. Iowa code requires a hearing."
    place = jurisdiction.resolve({"geo_name": "Waverly", "state_code": "AL"}, text)
    assert place["status"] == "conflict"
    assert place["suggested_state_code"] == "IA"
    assert place["topic_allowed"] is False

    event = schema.validate_event(_raw_event())
    event["attributes"]["state"] = "IA"
    jurisdiction.apply_to_event(event, place, {"agency": "Waverly City Council", "state_code": "AL"})
    assert event["attributes"]["state"] == "AL"
    assert event["validation"]["state_rejected"] == "IA"
    assert "jurisdiction_ambiguous" in event["flags"]

    clean = jurisdiction.resolve({"geo_name": "Rapid City", "state_code": "SD"}, "Rapid City, South Dakota")
    assert clean["status"] == "confirmed" and clean["topic_allowed"] is True
    unnamed = jurisdiction.resolve({"geo_name": "Hammond", "state_code": "IN"}, "the council met")
    assert unnamed["status"] == "ambiguous"


def test_clip_is_padded_and_extended_through_the_vote() -> None:
    index = TranscriptIndex.build(TRANSCRIPT)
    event = schema.validate_event(
        _raw_event(references=[{"heading": "Motion", "quote": "Do I have a motion? 12:06 I'll move approval. 12:08 Second.", "start_sec": None, "end_sec": None}])
    )
    validators.validate_quotes(event, index)
    enrich.clip_windows(event, index)
    clip = event["references"][0]["clip"]
    assert clip["start_sec"] == event["references"][0]["start_sec"] - enrich.CLIP_PAD_BEFORE
    assert clip["extended_to_vote"] is True
    assert clip["end_sec"] >= 12 * 60 + 12


class _FakeVerifier:
    def __init__(self, answers):
        self.answers = list(answers)
        self.usage = {"calls": 0, "web_calls": 0, "input_tokens": 0, "output_tokens": 0, "errors": 0}
        self.web_enabled = False

    def json(self, system, user):
        self.usage["calls"] += 1
        return self.answers.pop(0) if self.answers else None

    def web_json(self, query):
        return None


def test_pipeline_runs_topic_check_lookahead_and_gate() -> None:
    index = TranscriptIndex.build(TRANSCRIPT)
    payload = {
        "events": [
            _raw_event(
                references=[
                    {"heading": "Motion", "quote": "Resolution 26-223, a resolution setting bid letting date and setting public hearing date for review and approval of the plan, specifications, form of contract, and estimated cost for the 13th Avenue Southwest reconstruction project.", "start_sec": None, "end_sec": None},
                    {"heading": "Budget", "quote": "Next, staff say the department's FY28 request includes $100,000 for the water appropriation database upgrade.", "start_sec": None, "end_sec": None},
                ],
                claims=[],
                summary="A resolution sets a bid letting date for the 13th Avenue Southwest reconstruction project.",
            )
        ]
    }
    verifier = _FakeVerifier(
        [
            {"events": [{"id": 0, "quotes": [{"id": 0, "verdict": "yes"}, {"id": 1, "verdict": "no", "reason": "other item"}]}]},
            {"outcome": "approved", "quote": "Roie, yes. 12:14 Wolf, yes. 12:16 Motion carries.", "reason": "roll call"},
        ]
    )
    result = pipeline.process(
        payload,
        index=index,
        full_text=TRANSCRIPT + " Waverly, Iowa. Iowa DOT.",
        metadata={"agency": "Waverly City Council", "geo_name": "Waverly", "state_code": "AL"},
        llm=verifier,
        research=False,
    )
    [event] = result["events"]
    attrs = event["attributes"]
    assert attrs["signal_tier"] == "bid_stage"
    assert event["review_status"] == "accepted"
    assert attrs["model_outcome"] == "motion_made" and attrs["outcome"] == "approved"
    assert [ref["heading"] for ref in attrs["references"]] == ["Motion", "Vote"]
    assert attrs["validation"]["topic"]["removed"][0]["reason"] == "other item"
    assert attrs["jurisdiction"]["status"] == "conflict"
    assert attrs["prompt_version"] == V2_VERSION
    assert event["excerpt"] == attrs["references"][0]["quote"]


def test_extract_intelligence_v2_stamps_prompt_version_and_ships_through_gate() -> None:
    class _Message:
        def __init__(self, content):
            self.content = content

    class _Choice:
        def __init__(self, content):
            self.message = _Message(content)

    class _Response:
        def __init__(self, content):
            self.choices = [_Choice(content)]
            self.usage = None

    class _Completions:
        def __init__(self):
            self.calls = []

        def create(self, **kwargs):
            self.calls.append(kwargs)
            if "Summarize" in kwargs["messages"][0]["content"]:
                return _Response(json.dumps({"headline": "Council sets letting", "summary": "s", "key_points": []}))
            return _Response(json.dumps({"events": [_raw_event()]}))

    class _Client:
        def __init__(self):
            self.chat = type("Chat", (), {"completions": _Completions()})()

    client = _Client()
    derived = extract_intelligence(
        pages=[(1, TRANSCRIPT.replace("[Page 1]\n", ""))],
        title="Council",
        location_name="Waverly, AL",
        meeting_name="Council",
        session_date="2026-12-21",
        client=client,
        signal_prompt="v2",
        metadata={"agency": "Waverly City Council", "geo_name": "Waverly", "state_code": "AL"},
        hybrid=False,
    )
    event_call = client.chat.completions.calls[1]
    assert event_call["response_format"]["type"] == "json_schema"
    assert "state: AL (Alabama)" in event_call["messages"][1]["content"]
    assert derived["prompt_version"] == V2_VERSION
    [event] = derived["events"]
    assert event["attributes"]["signal_tier"] == "bid_stage"
    assert event["attributes"]["prompt_version"] == V2_VERSION


@pytest.mark.parametrize(
    ("name", "place"),
    [
        ("Rapid City", "Rapid City"),
        ("Kansas City, MO", "Kansas City"),
        ("Ellsworth City Council", "Ellsworth"),
        ("City of Santa Barbara", "Santa Barbara"),
        ("Orange County Board of Supervisors", "Orange County"),
    ],
)
def test_base_place_keeps_city_in_the_name(name, place) -> None:
    assert jurisdiction.base_place(name) == place


def test_intelligence_command_keeps_signal_prompt_and_metadata() -> None:
    import main

    body = main.IntelligenceCommand(
        meeting_id="waverly:1",
        transcript_url="https://r2.example/t.json",
        intelligence_url="https://cmd.example/v1/workers/intelligence",
        signal_prompt="v2",
        meeting_metadata={"agency": "Waverly City Council", "state_code": "AL"},
    )
    payload = body.model_dump()
    assert payload["signal_prompt"] == "v2"
    assert payload["meeting_metadata"]["state_code"] == "AL"


def test_admin_verifier_model_reaches_the_verifier() -> None:
    import main
    from jobs.intelligence_extract import normalize_llm_configs, verifier_for

    command = main.IntelligenceCommand(
        meeting_id="m1",
        transcript_url="https://r2/x.json",
        intelligence_url="https://web/v1/workers/intelligence",
        llm=[{"provider": "openai", "model": "gpt-5.4", "api_key": "sk-x", "verifier_model": "gpt-5.4-nano"}],
    )
    configs = normalize_llm_configs(command.model_dump()["llm"])
    assert configs[0]["verifier_model"] == "gpt-5.4-nano"
    verifier = verifier_for(object(), provider="openai", model="gpt-5.4", verifier_model=configs[0]["verifier_model"], web_enabled=False)
    assert verifier.model == "gpt-5.4-nano"
