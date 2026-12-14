"""Worker extraction posts derived rows and does not keep the transcript."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRAPE_WORKER = Path(__file__).resolve().parents[2] / "scrape_worker"
if str(SCRAPE_WORKER) not in sys.path:
    sys.path.insert(0, str(SCRAPE_WORKER))

from jobs.intelligence_extract import embed_passages, extract_intelligence, split_passages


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
    )
    assert derived["summary"]["headline"].startswith("Council prepares")
    assert derived["events"][0]["review_status"] == "accepted"
    assert "transcript" not in derived
    assert set(derived) >= {"model", "provider", "summary", "events"}
    assert "input_tokens" in derived
    assert "llm_tried" in derived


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
