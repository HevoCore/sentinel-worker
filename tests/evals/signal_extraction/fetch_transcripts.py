"""Download stored meeting transcripts from R2 into the eval fixtures.

Usage:
    python tests/evals/signal_extraction/fetch_transcripts.py \
        --env-file ../sentinel-license/.env [meeting_id ...]

Without meeting ids, every meeting in cases.json is fetched. Each transcript
is saved as page text in transcripts/<slug>.json so evals do not need network.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from pathlib import Path

import httpx
import pdfplumber

HERE = Path(__file__).resolve().parent
TRANSCRIPTS = HERE / "transcripts"


def slug_for(meeting_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", meeting_id.strip())[:180] or "meeting"


def _env_value(name: str, env_file: str | None) -> str:
    if os.environ.get(name):
        return os.environ[name].strip()
    if env_file and Path(env_file).is_file():
        for line in Path(env_file).read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def fetch(meeting_id: str, base_url: str) -> Path:
    slug = slug_for(meeting_id)
    url = f"{base_url.rstrip('/')}/transcripts/{slug}.pdf"
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        response = client.get(url)
    response.raise_for_status()
    pages = []
    with pdfplumber.open(io.BytesIO(response.content)) as pdf:
        for number, page in enumerate(pdf.pages, start=1):
            pages.append([number, page.extract_text() or ""])
    TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
    out = TRANSCRIPTS / f"{slug}.json"
    out.write_text(json.dumps({"meeting_id": meeting_id, "pages": pages}, ensure_ascii=False, indent=1))
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default=None)
    parser.add_argument("meeting_ids", nargs="*")
    args = parser.parse_args()
    base = _env_value("R2_PUBLIC_BASE_URL", args.env_file)
    if not base:
        print("R2_PUBLIC_BASE_URL is not set", file=sys.stderr)
        return 2
    ids = list(args.meeting_ids)
    if not ids:
        cases = json.loads((HERE / "cases.json").read_text())
        ids = [case["meeting_id"] for case in cases["cases"]]
    for meeting_id in ids:
        path = fetch(meeting_id, base)
        data = json.loads(path.read_text())
        chars = sum(len(text) for _, text in data["pages"])
        print(f"{meeting_id}: {len(data['pages'])} pages, {chars} chars -> {path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
