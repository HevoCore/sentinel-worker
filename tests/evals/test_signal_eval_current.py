"""Fail when the v2 signal prompt changed without a recorded eval run."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scrape_worker"))

from jobs.signals import V2_VERSION  # noqa: E402

LATEST = Path(__file__).parent / "signal_extraction" / "results" / "latest.json"


def test_current_prompt_has_an_eval_run() -> None:
    assert LATEST.exists(), "run tests/evals/signal_extraction/run_eval.py run"
    recorded = json.loads(LATEST.read_text())["v2_prompt_version"]
    assert recorded == V2_VERSION, (
        f"prompt is {V2_VERSION} but the last eval ran {recorded}; "
        "run tests/evals/signal_extraction/run_eval.py run --versions v1,v2"
    )
