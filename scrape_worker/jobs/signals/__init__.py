"""Signal extraction v2: prompt, validators, caps, ship gate and hybrid checks."""

from __future__ import annotations

import hashlib
from pathlib import Path

_PROMPTS = Path(__file__).resolve().parent / "prompts"


def load_prompt(name: str) -> str:
    return (_PROMPTS / name).read_text(encoding="utf-8")


def prompt_version(label: str, text: str) -> str:
    return f"{label}@{hashlib.sha256(text.encode('utf-8')).hexdigest()[:10]}"


V2_SYSTEM = load_prompt("signal_extraction_v2.txt")
V2_VERSION = prompt_version("signals-v2", V2_SYSTEM)
