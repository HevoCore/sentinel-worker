"""Worker extraction posts derived rows and does not keep the transcript."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

from jobs.intelligence_extract import (
    _complete,
    _parse_json,
    collect_references,
    embed_passages,
    extract_intelligence,
    reasoning_effort_for_model,
    review_status,
    split_passages,
    strip_model_text,
)


class _Message:
    def __init__(self, content: str) -> None:
        self.content = content


class _Choice:
    def __init__(self, content: str) -> None:
        self.message = _Message(content)


class _Response:
    def __init__(self, content: str) -> None:
        self.choices = [_Choice(content)]


class _Completions:
    def create(self, **kwargs):
        system = kwargs["messages"][0]["content"]
        if "Summarize ONLY" in system:
            return _Response(
                json.dumps(
                    {
                        "headline": "Council prepares a water-main RFP",
                        "summary": "The council will issue an RFP.",
                        "key_points": ["RFP to follow"],
                    }
                )
            )
        return _Response(
            json.dumps(
                {
                    "events": [
                        {
                            "event_type": "procurement",
                            "title": "Oak Street water main",
                            "summary": "Council will issue an RFP for the replacement.",
                            "excerpts": [
                                "The council will issue an RFP for the Oak Street water main."
                            ],
                            "confidence": 90,
                            "attributes": {
                                "pre_rfp_stage": "procurement_planning",
                                "horizon": "soon",
                                "amount": "$2 million",
                            },
                        }
                    ]
                }
            )
        )


class _Chat:
    completions = _Completions()


class _Client:
    chat = _Chat()


def test_extract_reads_r2_pages_and_does_not_return_the_transcript() -> None:
    derived = extract_intelligence(
        pages=[(2, "The council will issue an RFP for the Oak Street water main.")],
        title="Council",
        location_name="Austin, TX",
        meeting_name="Council",
        session_date="2026-12-02",
        api_key="test",
        client=_Client(),
        signal_prompt="v1",
    )
    assert derived["summary"]["headline"].startswith("Council prepares")
    assert derived["events"][0]["review_status"] == "accepted"
    assert derived["events"][0]["attributes"]["prompt_version"].startswith("signals-v1@")
    assert "transcript" not in derived
    assert set(derived) >= {"model", "provider", "summary", "events"}
    assert "input_tokens" in derived
    assert "llm_tried" in derived


def test_awarded_rfx_is_an_award_and_fee_hikes_stay_pending() -> None:
    attrs = {"pre_rfp_stage": "procurement_planning"}
    status = review_status(
        "procurement",
        90,
        title="Roof replacement",
        summary="Council awarded the RFP to Acme Roofing.",
        excerpt="RFP 2026-14 was awarded to Acme Roofing for $480,000.",
        attributes=attrs,
    )
    assert status == "accepted"
    assert attrs["signal_kind"] == "award"
    assert "pre_rfp_stage" not in attrs
    assert (
        review_status(
            "budget",
            90,
            title="Recreation fees",
            summary="The board approved a recreation fee increase.",
            excerpt="",
            attributes={"pre_rfp_stage": "budget", "amount": "$25"},
        )
        == "pending"
    )


def test_gpt6_sends_max_completion_tokens() -> None:
    calls: list[dict] = []

    class _Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if "max_tokens" in kwargs:
                raise RuntimeError(
                    "Error code: 400 - Unsupported parameter: 'max_tokens' is not supported with this model. "
                    "Use 'max_completion_tokens' instead."
                )
            return _Response("{}")

    class _Chat:
        completions = _Completions()

    class _Client:
        chat = _Chat()

    text, _inp, _out = _complete(
        _Client(),
        model="gpt-6.1-terra",
        temperature=0.4,
        system="system",
        user="user",
        max_tokens=8192,
        reasoning_effort="low",
    )
    assert text == "{}"
    assert len(calls) == 1
    assert calls[0]["max_completion_tokens"] == 8192
    assert "max_tokens" not in calls[0]
    assert "temperature" not in calls[0]
    assert calls[0]["reasoning_effort"] == "low"


def test_complete_retries_when_the_model_rejects_temperature() -> None:
    calls: list[dict] = []

    class _Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if "temperature" in kwargs or "max_tokens" in kwargs:
                raise RuntimeError(
                    "Unsupported parameter: 'temperature' is not supported with this model. "
                    "Use max_completion_tokens instead of max_tokens."
                )
            return _Response("{}")

    class _Chat:
        completions = _Completions()

    class _Client:
        chat = _Chat()

    text, _inp, _out = _complete(
        _Client(),
        model="gpt-4.1-mini",
        temperature=0.4,
        system="system",
        user="user",
        max_tokens=8192,
        reasoning_effort="low",
    )
    assert text == "{}"
    assert len(calls) == 2
    assert "temperature" not in calls[1]
    assert "max_tokens" not in calls[1]
    assert calls[1]["max_completion_tokens"] == 8192
    assert calls[1]["reasoning_effort"] == "low"


def test_gemma_complete_maps_low_effort_and_strips_thoughts() -> None:
    calls: list[dict] = []

    class _Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return _Response("<thought>Plan the JSON.</thought>{\"ok\": true}")

    class _Chat:
        completions = _Completions()

    class _Client:
        chat = _Chat()

    text, _inp, _out = _complete(
        _Client(),
        model="gemma-4-31b-it",
        temperature=0.2,
        system="system",
        user="user",
        max_tokens=256,
        reasoning_effort="low",
    )
    assert calls[0]["reasoning_effort"] == "minimal"
    assert text == '{"ok": true}'
    assert _parse_json("<thought>x</thought>```json\n{\"ok\": true}\n```") == {"ok": True}
    assert reasoning_effort_for_model("gemini-3.6-flash", "low") == "low"
    assert strip_model_text("<thought>only thoughts") == ""


def test_complete_does_not_retry_an_unknown_model() -> None:
    calls: list[dict] = []

    class _Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            raise RuntimeError("The model 'missing' does not exist")

    class _Chat:
        completions = _Completions()

    class _Client:
        chat = _Chat()

    try:
        _complete(
            _Client(),
            model="missing",
            temperature=0.2,
            system="system",
            user="user",
            max_tokens=2000,
        )
    except RuntimeError as exc:
        assert "does not exist" in str(exc)
    else:
        raise AssertionError("expected the unknown-model error")
    assert len(calls) == 1


def test_payment_required_on_primary_falls_back_to_secondary(monkeypatch) -> None:
    from jobs import intelligence_extract

    calls: list[str] = []

    class PaymentRequired(Exception):
        status_code = 402

    class _FailingCompletions:
        def create(self, **kwargs):
            calls.append("primary")
            raise PaymentRequired("Error code: 402")

    class _FailingClient:
        class chat:
            completions = _FailingCompletions()

    def fake_client(*, api_key, base_url=None, timeout=90.0):
        if api_key == "primary-key":
            return _FailingClient()
        calls.append(f"secondary:{base_url}")
        return _Client()

    monkeypatch.setattr(intelligence_extract, "_openai_client", fake_client)
    assert intelligence_extract._is_failover_error(PaymentRequired("Error code: 402"))

    derived = extract_intelligence(
        pages=[(1, "The council will issue an RFP for the Oak Street water main.")],
        title="Council",
        location_name="Austin, TX",
        meeting_name="Council",
        session_date="2026-12-21",
        llm_configs=[
            {
                "role": "primary",
                "provider": "openai",
                "model": "gpt-6.1-terra",
                "api_key": "primary-key",
            },
            {
                "role": "secondary",
                "provider": "gemini",
                "model": "gemini-3.8-flash",
                "api_key": "secondary-key",
            },
        ],
    )
    assert derived["provider"] == "gemini"
    assert derived["model"] == "gemini-3.8-flash"
    assert [item["ok"] for item in derived["llm_tried"]] == [False, True]
    assert derived["llm_tried"][0]["error_code"] == "402"
    assert derived["llm_tried"][0]["error_message"] == "Payment Required"
    assert derived["llm_tried"][0]["failover"] == "occurred"
    assert derived["llm_tried"][0]["provider"] == "openai"
    assert derived["llm_tried"][0]["model"] == "gpt-6.1-terra"
    assert derived["llm_tried"][1]["status_code"] == "200"
    assert derived["llm_tried"][1]["status_message"] == "OK"
    assert derived["llm_tried"][1]["provider"] == "gemini"
    assert derived["llm_tried"][1]["model"] == "gemini-3.8-flash"
    assert "secondary:https://generativelanguage.googleapis.com/v1beta/openai" in calls


def test_references_keep_each_facet_from_its_own_passage() -> None:
    references = collect_references(
        {
            "references": [
                {
                    "heading": "First mention",
                    "quote": "Staff first raised the Oak Street water main during the work session.",
                },
                {
                    "heading": "Budget allocation",
                    "quote": "The council set aside $2 million for the Oak Street water main.",
                },
                {
                    "heading": "Presentation",
                    "quote": "The engineer presented the Oak Street replacement scope.",
                },
            ],
            "excerpts": ["This neighboring item should not replace the references."],
        }
    )
    assert [item["heading"] for item in references] == [
        "First mention",
        "Budget allocation",
        "Presentation",
    ]
    assert references[1]["quote"].startswith("The council set aside $2 million")

    markdown = collect_references(
        {
            "excerpts": [
                "# First mention\n\nStaff first raised the Oak Street water main.",
                "The council set aside $2 million for the Oak Street water main.",
            ]
        }
    )
    assert markdown[0]["heading"] == "First mention"
    assert markdown[0]["quote"] == "Staff first raised the Oak Street water main."
    assert markdown[1]["heading"] == ""


def test_passages_overlap_and_do_not_keep_the_pdf() -> None:
    page = "A" * 1300
    passages = split_passages([(3, page)])
    assert len(passages) == 2
    assert passages[0]["page_number"] == 3
    assert passages[1]["chunk_index"] == 1
    assert passages[0]["content"][-200:] == passages[1]["content"][:200]

    class _Vector:
        def __init__(self, embedding):
            self.embedding = embedding

    class _Embeddings:
        def create(self, **kwargs):
            return type("R", (), {"data": [_Vector([0.2, 0.3]) for _ in kwargs["input"]]})()

    class _EmbedClient:
        embeddings = _Embeddings()

    embedded = embed_passages(passages[:1], api_key="test", client=_EmbedClient())
    assert embedded[0]["embedding"] == [0.2, 0.3]
    assert "transcript" not in embedded[0]
