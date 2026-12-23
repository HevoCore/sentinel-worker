"""Signal extraction eval: v1 against v2 on the labeled meetings.

Usage:
    python tests/evals/signal_extraction/run_eval.py run [--versions v1,v2] [--cases id,...]
    python tests/evals/signal_extraction/run_eval.py score results/<run_id>

`run` calls the model (OPENAI_API_KEY from scrape_worker/.env, never printed),
saves each raw result, then scores. `score` recomputes metrics from saved
results without calling a model. Each v2 result is also re-scored offline
with only the deterministic stages (no topic verifier, look-ahead or web
research) so the effect of the hybrid steps is visible.

Run it on every prompt change: tests/evals/test_signal_eval_current.py fails
when the v2 prompt hash has no recorded eval.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "scrape_worker"))

from jobs.intelligence_extract import extract_intelligence, page_excerpt  # noqa: E402
from jobs.signals import V2_VERSION, pipeline  # noqa: E402
from jobs.signals.transcript_index import TranscriptIndex  # noqa: E402
from jobs.signals.validators import claim_supported, extract_claims  # noqa: E402

RESULTS = HERE / "results"
WEB_SIGNAL_TYPES = {"budget", "procurement", "deadline", "hearing", "action_item", "policy"}
POST_AWARD = {
    "awarded", "award", "bid_selected", "selected", "notice_of_award", "contract_executed", "closed",
    "change_order", "contract_modification", "contract_amendment", "cooperative_purchase",
    "state_contract", "piggyback", "named_implementer", "vendor_execution", "named_vendor_contract",
    "authorized_purchase", "capital_purchase", "direct_purchase", "cip_purchase",
}


def load_cases() -> list[dict[str, Any]]:
    return json.loads((HERE / "cases.json").read_text())["cases"]


def load_pages(meeting_id: str) -> list[tuple[int, str]]:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", meeting_id)
    data = json.loads((HERE / "transcripts" / f"{slug}.json").read_text())
    return [(int(n), str(t)) for n, t in data["pages"]]


def _api_key() -> str:
    if os.environ.get("OPENAI_API_KEY"):
        return os.environ["OPENAI_API_KEY"].strip()
    env_file = ROOT / "scrape_worker" / ".env"
    for line in env_file.read_text().splitlines():
        if line.startswith("OPENAI_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("OPENAI_API_KEY is not set")


def meeting_title(pages: list[tuple[int, str]]) -> str:
    first = (pages[0][1] if pages else "").splitlines()
    return first[0].strip() if first else "Meeting"


def run_one(case: dict[str, Any], version: str, model: str, out_dir: Path) -> dict[str, Any]:
    pages = load_pages(case["meeting_id"])
    title = meeting_title(pages)
    started = time.time()
    try:
        result = extract_intelligence(
            pages,
            title=title,
            location_name=f"{case['metadata'].get('geo_name')}, {case['metadata'].get('state_code')}",
            meeting_name=title,
            session_date=case["scheduled_at"],
            llm_configs=[
                {
                    "role": "primary",
                    "provider": "openai",
                    "model": model,
                    "api_key": _api_key(),
                    "timeout": 300,
                    "max_tokens": 8000,
                    "temperature": 0.2,
                }
            ],
            signal_prompt=version,
            metadata=case["metadata"],
        )
        error = ""
    except Exception as exc:
        result = {"events": [], "raw_events": {}, "signals": {}}
        error = f"{type(exc).__name__}: {exc}"[:1000]
    result["eval"] = {
        "case": case["id"],
        "version": version,
        "model": model,
        "seconds": round(time.time() - started, 1),
        "error": error,
    }
    (out_dir / f"{case['id']}__{version}.json").write_text(json.dumps(result, indent=1, ensure_ascii=False))
    print(f"  {case['id']} {version}: {len(result['events'])} events in {result['eval']['seconds']}s {error}")
    return result


def deterministic_only(case: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    pages = load_pages(case["meeting_id"])
    full = page_excerpt(pages, max_chars=10**9)
    metadata = {**case["metadata"], "meeting_date": case["scheduled_at"]}
    return pipeline.process(
        raw, index=TranscriptIndex.build(full), full_text=full, metadata=metadata, llm=None, research=False
    )


# ---------------------------------------------------------------- scoring


def _matches(case: dict[str, Any], event: dict[str, Any]) -> bool:
    pattern = re.compile(case["target"]["match"], re.I)
    blob = " ".join(
        [str(event.get("title") or ""), str(event.get("summary") or "")]
        + [str(r.get("quote") if isinstance(r, dict) else r) for r in (event.get("references") or [])]
    )
    return bool(pattern.search(str(event.get("title") or "") + " " + str(event.get("summary") or ""))) or bool(
        pattern.search(blob)
    )


def _quotes(event: dict[str, Any]) -> list[str]:
    refs = event.get("references") or (event.get("attributes") or {}).get("references") or []
    quotes = [str(r.get("quote") if isinstance(r, dict) else r) for r in refs]
    if not quotes:
        quotes = [str(q) for q in event.get("excerpts") or [] if q] or [str(event.get("excerpt") or "")]
    return [q for q in quotes if q]


def claim_rate(events: list[dict[str, Any]], metadata: dict[str, Any]) -> tuple[int, int, list[dict[str, Any]]]:
    total = bad = 0
    examples: list[dict[str, Any]] = []
    meta_text = pipeline.metadata_text(metadata)
    for event in events:
        attrs = event.get("attributes") or {}
        quotes = " ".join(_quotes(event))
        for claim in extract_claims(str(event.get("summary") or ""), attrs):
            total += 1
            if not claim_supported(claim, quotes, metadata_text=meta_text):
                bad += 1
                if len(examples) < 40:
                    examples.append({"title": event.get("title"), "claim": claim["value"], "where": claim["where"]})
    return total, bad, examples


def v1_view(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    events = result.get("events") or []
    targets = [e for e in events if _matches(case, e)]
    target = max(targets, key=lambda e: int(e.get("confidence") or 0)) if targets else None
    raw_targets = [e for e in (result.get("raw_events") or {}).get("events") or [] if isinstance(e, dict) and _matches(case, e)]

    def shipped(e: dict[str, Any]) -> bool:
        attrs = e.get("attributes") or {}
        phase = str(attrs.get("procurement_phase") or "").lower()
        return (
            e.get("review_status") == "accepted"
            and attrs.get("signal_kind") != "award"
            and phase not in POST_AWARD
            and e.get("event_type") in WEB_SIGNAL_TYPES
        )

    view: dict[str, Any] = {"found": bool(target), "model_found": bool(raw_targets), "status": "absent"}
    if target:
        attrs = target.get("attributes") or {}
        view.update(
            {
                "status": "pre_rfp" if shipped(target) else ("award" if attrs.get("signal_kind") == "award" else "pending"),
                "title": target.get("title"),
                "event_type": target.get("event_type"),
                "outcome": attrs.get("outcome"),
                "confidence": target.get("confidence"),
                "quotes": _quotes(target),
                "jurisdiction_status": "metadata_only",
            }
        )
    elif raw_targets:
        view["status"] = "below_min_confidence"
    view["shipped_pre_rfp"] = view["status"] == "pre_rfp"
    view["all_shipped_pre_rfp"] = [e.get("title") for e in events if shipped(e)]
    return view


def v2_view(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    events = result.get("events") or []
    signals = result.get("signals") or {}
    targets = [e for e in events if _matches(case, e)]
    target = max(targets, key=lambda e: int(e.get("confidence") or 0)) if targets else None
    raw = [e for e in (result.get("raw_events") or {}).get("events") or [] if isinstance(e, dict) and _matches(case, e)]
    raw_target = raw[0] if raw else None
    dropped = [d for d in signals.get("dropped") or [] if re.search(case["target"]["match"], str(d.get("title") or ""), re.I)]

    view: dict[str, Any] = {
        "found": bool(target),
        "model_found": bool(raw_target),
        "status": "absent",
        "meeting_jurisdiction": (signals.get("jurisdiction") or {}).get("status"),
    }
    if raw_target:
        view.update(
            {
                "model_signal_class": raw_target.get("signal_class"),
                "model_outcome": raw_target.get("outcome"),
                "model_event_type": raw_target.get("event_type"),
                "model_speaker_role": raw_target.get("speaker_role"),
                "model_scores": raw_target.get("scores"),
                "model_open_scope": (raw_target.get("attributes") or {}).get("open_scope"),
                "model_awarded_scope": (raw_target.get("attributes") or {}).get("awarded_scope"),
            }
        )
    if target:
        attrs = target.get("attributes") or {}
        view.update(
            {
                "status": attrs.get("signal_tier"),
                "title": target.get("title"),
                "event_type": target.get("event_type"),
                "signal_class": attrs.get("signal_class"),
                "outcome": attrs.get("outcome"),
                "speaker_role": attrs.get("speaker_role"),
                "scores": attrs.get("scores"),
                "caps": [f"{c['score']} {c['from']}->{c['to']} ({c['reason']})" for c in attrs.get("caps") or []],
                "gate_reasons": attrs.get("gate_reasons"),
                "awarded_scope": sorted(set(attrs.get("awarded_scope") or []) | set(attrs.get("research_awarded_scope") or [])),
                "open_scope": attrs.get("open_scope"),
                "class_changes": attrs.get("class_changes"),
                "flags": attrs.get("flags"),
                "jurisdiction_status": (attrs.get("jurisdiction") or {}).get("status"),
                "jurisdiction": attrs.get("jurisdiction"),
                "lookahead": attrs.get("outcome_lookahead"),
                "web_verification": attrs.get("web_verification"),
                "procurement_history": attrs.get("procurement_history"),
                "research_changes": attrs.get("research_changes"),
                "validation": attrs.get("validation"),
                "clip": attrs.get("clip"),
                "quotes": _quotes(attrs) or _quotes(target),
                "confidence": target.get("confidence"),
                "language": attrs.get("language"),
            }
        )
    elif dropped:
        view.update({"status": "dropped", "drop_stage": dropped[0].get("stage"), "drop_reason": dropped[0].get("reason")})
        view["scores"] = dropped[0].get("scores")
        view["signal_class"] = dropped[0].get("signal_class")
        view["outcome"] = dropped[0].get("outcome")
    view["shipped_pre_rfp"] = view["status"] == "pre_rfp"
    view["all_shipped_pre_rfp"] = [
        e.get("title") for e in events if (e.get("attributes") or {}).get("signal_tier") == "pre_rfp"
    ]
    return view


def check(case: dict[str, Any], view: dict[str, Any], version: str) -> dict[str, Any]:
    exp = case["expected"]
    checks: dict[str, Any] = {}
    checks["pre_rfp"] = view["shipped_pre_rfp"] == exp["pre_rfp"]
    if "signal_class" in exp:
        value = view.get("signal_class") or view.get("model_signal_class")
        checks["signal_class"] = value in exp["signal_class"] if version != "v1" else None
    if "outcome" in exp:
        checks["outcome"] = (view.get("model_outcome") or view.get("outcome")) in exp["outcome"]
    if "event_type" in exp:
        checks["event_type"] = (view.get("model_event_type") or view.get("event_type")) in exp["event_type"]
    if "speaker_role" in exp:
        value = view.get("model_speaker_role") or view.get("speaker_role")
        checks["speaker_role"] = value in exp["speaker_role"] if version != "v1" else None
    if "max_likelihood" in exp:
        scores = view.get("scores") or {}
        value = scores.get("procurement_likelihood") if isinstance(scores, dict) else None
        if version == "v1":
            checks["max_likelihood"] = None
        else:
            checks["max_likelihood"] = value is None or value <= exp["max_likelihood"]
    for key, field in (("awarded_scope_includes", "awarded_scope"), ("open_scope_includes", "open_scope")):
        if key in exp:
            have = set(view.get(field) or view.get(f"model_{field}") or [])
            checks[key] = set(exp[key]) <= have if version != "v1" else None
    if "jurisdiction_status" in exp:
        status = view.get("jurisdiction_status") or view.get("meeting_jurisdiction")
        checks["jurisdiction"] = status in exp["jurisdiction_status"] if version != "v1" else False
    if "forbidden_quote" in exp:
        pattern = re.compile(exp["forbidden_quote"], re.I)
        checks["no_off_topic_quote"] = not any(pattern.search(q) for q in view.get("quotes") or [])
    return checks


def score(run_dir: Path) -> dict[str, Any]:
    cases = load_cases()
    variants: dict[str, dict[str, Any]] = {}
    for case in cases:
        for path in sorted(run_dir.glob(f"{case['id']}__*.json")):
            version = path.stem.split("__", 1)[1]
            result = json.loads(path.read_text())
            variants.setdefault(version, {})[case["id"]] = result
            if version == "v2" and result.get("raw_events"):
                det = deterministic_only(case, result["raw_events"])
                variants.setdefault("v2-deterministic", {})[case["id"]] = {
                    "events": det["events"],
                    "raw_events": result["raw_events"],
                    "signals": {"dropped": det["dropped"], "jurisdiction": det["jurisdiction"]},
                    "eval": result.get("eval"),
                }

    summary: dict[str, Any] = {"run": run_dir.name, "v2_prompt_version": V2_VERSION, "variants": {}}
    for version, by_case in variants.items():
        rows = []
        raw_total = raw_bad = final_total = final_bad = 0
        claim_examples: list[dict[str, Any]] = []
        tp = fp = expected_pos = 0
        outcome_hits = outcome_total = 0
        shipped_all: list[str] = []
        tokens = {"input": 0, "output": 0, "web_calls": 0, "seconds": 0.0}
        for case in cases:
            result = by_case.get(case["id"])
            if result is None:
                continue
            view = v1_view(case, result) if version == "v1" else v2_view(case, result)
            checks = check(case, view, "v1" if version == "v1" else "v2")
            rows.append({"case": case["id"], "expected": case["expected"]["summary"], "view": view, "checks": checks})
            meta = {**case["metadata"], "meeting_date": case["scheduled_at"]}
            raw_events = [e for e in (result.get("raw_events") or {}).get("events") or [] if isinstance(e, dict)]
            t, b, ex = claim_rate(raw_events, meta)
            raw_total += t
            raw_bad += b
            claim_examples += [{"case": case["id"], **item} for item in ex[:6]]
            t, b, _ = claim_rate(result.get("events") or [], meta)
            final_total += t
            final_bad += b
            if case["expected"]["pre_rfp"]:
                expected_pos += 1
            if view["shipped_pre_rfp"]:
                if case["expected"]["pre_rfp"]:
                    tp += 1
                else:
                    fp += 1
            if "outcome" in case["expected"]:
                outcome_total += 1
                outcome_hits += 1 if checks.get("outcome") else 0
            shipped_all += [f"{case['id']}: {title}" for title in view["all_shipped_pre_rfp"]]
            ev = result.get("eval") or {}
            tokens["input"] += int(result.get("input_tokens") or 0)
            tokens["output"] += int(result.get("output_tokens") or 0)
            tokens["web_calls"] += int(((result.get("signals") or {}).get("hybrid_usage") or {}).get("web_calls") or 0)
            tokens["seconds"] += float(ev.get("seconds") or 0)
        passed = sum(1 for row in rows if all(v is not False for v in row["checks"].values()))
        summary["variants"][version] = {
            "cases_passed": f"{passed}/{len(rows)}",
            "unsupported_claim_rate_model": round(raw_bad / raw_total, 3) if raw_total else None,
            "unsupported_claims_model": f"{raw_bad}/{raw_total}",
            "unsupported_claim_rate_shipped": round(final_bad / final_total, 3) if final_total else None,
            "unsupported_claims_shipped": f"{final_bad}/{final_total}",
            "outcome_accuracy": f"{outcome_hits}/{outcome_total}",
            "pre_rfp_precision": round(tp / (tp + fp), 3) if (tp + fp) else None,
            "pre_rfp_precision_counts": f"{tp}/{tp + fp}",
            "pre_rfp_recall": f"{tp}/{expected_pos}",
            "all_shipped_pre_rfp": shipped_all,
            "claim_examples": claim_examples[:20],
            "usage": tokens,
            "rows": rows,
        }
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False, default=str))
    (run_dir / "report.md").write_text(report(summary))
    latest = {k: v for k, v in summary.items() if k != "variants"}
    latest["metrics"] = {
        version: {k: v for k, v in data.items() if k not in {"rows", "claim_examples", "all_shipped_pre_rfp"}}
        for version, data in summary["variants"].items()
    }
    (RESULTS / "latest.json").write_text(json.dumps(latest, indent=1))
    return summary


def _mark(value: Any) -> str:
    return {True: "pass", False: "FAIL", None: "n/a"}.get(value, str(value))


def report(summary: dict[str, Any]) -> str:
    lines = [f"# Signal extraction eval {summary['run']}", "", f"v2 prompt: `{summary['v2_prompt_version']}`", ""]
    order = [v for v in ("v1", "v2-deterministic", "v2") if v in summary["variants"]]
    lines += ["| Metric | " + " | ".join(order) + " |", "|---|" + "---|" * len(order)]
    for key, label in (
        ("cases_passed", "Cases fully passing"),
        ("unsupported_claims_model", "Unsupported claims, model output"),
        ("unsupported_claims_shipped", "Unsupported claims, after validators"),
        ("outcome_accuracy", "Outcome accuracy"),
        ("pre_rfp_precision_counts", "Pre-RFP precision (labeled targets)"),
        ("pre_rfp_recall", "Pre-RFP recall (labeled targets)"),
    ):
        lines.append(f"| {label} | " + " | ".join(str(summary["variants"][v][key]) for v in order) + " |")
    lines.append("")
    for version in order:
        data = summary["variants"][version]
        lines += [f"## {version}", ""]
        for row in data["rows"]:
            view = row["view"]
            checks = ", ".join(f"{k} {_mark(v)}" for k, v in row["checks"].items())
            lines.append(f"- **{row['case']}** (expected: {row['expected']}) -> status `{view.get('status')}`; {checks}")
            detail = {
                k: view.get(k)
                for k in (
                    "title", "event_type", "model_signal_class", "signal_class", "class_changes", "outcome", "model_outcome",
                    "speaker_role", "scores", "caps", "gate_reasons", "awarded_scope", "open_scope", "research_changes",
                    "jurisdiction_status", "drop_stage", "drop_reason",
                )
                if view.get(k) not in (None, [], "")
            }
            if detail:
                lines.append(f"  - {json.dumps(detail, ensure_ascii=False)}")
        lines += ["", "Shipped as Pre-RFP across all meetings:"]
        lines += [f"- {item}" for item in data["all_shipped_pre_rfp"]] or ["- none"]
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--versions", default="v1,v2")
    run.add_argument("--cases", default="")
    run.add_argument("--model", default="gpt-6.1-terra")
    run.add_argument("--workers", type=int, default=4)
    run.add_argument("--reuse", default="", help="copy results for versions not being run from this run dir")
    rescore = sub.add_parser("score")
    rescore.add_argument("run_dir")
    args = parser.parse_args()

    if args.cmd == "score":
        summary = score(Path(args.run_dir))
        print(report(summary).split("\n## ")[0])
        return 0

    cases = load_cases()
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    run_dir = RESULTS / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir.mkdir(parents=True, exist_ok=True)
    versions = args.versions.split(",")
    jobs = [(case, version) for case in cases for version in versions]
    if args.reuse:
        import shutil

        rerun = {f"{case['id']}__{version}" for case, version in jobs}
        for path in Path(args.reuse).glob("*__*.json"):
            if path.stem not in rerun:
                shutil.copy(path, run_dir / path.name)
    print(f"Running {len(jobs)} extractions with {args.model} -> {run_dir}")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(lambda job: run_one(job[0], job[1], args.model, run_dir), jobs))
    summary = score(run_dir)
    print(report(summary).split("\n## ")[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
