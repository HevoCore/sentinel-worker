"""Locate quotes and time windows inside transcript text.

Transcript PDFs carry inline cue timestamps ("10:28", "1:02:03") before each
caption line. The index keeps their character offsets so a matched quote can
be turned into start/end seconds and a time window can be turned back into
text for clips and outcome look-ahead.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field

_CUE = re.compile(r"(?<![\d:.,$])(\d{1,2}:\d{2}(?::\d{2})?)(?![\d:])")
_PAGE = re.compile(r"\[Page (\d+)\]")
_MAX_CUE_JUMP = 900


def parse_timestamp(value: str) -> int:
    parts = [int(part) for part in value.split(":")]
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def format_timestamp(seconds: float | int | None) -> str:
    if seconds is None:
        return ""
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def normalize(text: str) -> str:
    """Lowercase words only: no timestamps, page labels or punctuation."""
    stripped = _PAGE.sub(" ", text or "")
    stripped = _CUE.sub(" ", stripped)
    stripped = re.sub(r"[^\w$%]+", " ", stripped.lower())
    return " ".join(stripped.split())


@dataclass
class QuoteMatch:
    score: float
    start: int
    end: int
    text: str
    start_sec: int | None
    end_sec: int | None
    page_number: int | None


@dataclass
class TranscriptIndex:
    text: str
    cue_offsets: list[int] = field(default_factory=list)
    cue_seconds: list[int] = field(default_factory=list)
    page_offsets: list[int] = field(default_factory=list)
    page_numbers: list[int] = field(default_factory=list)
    _norm: str = ""
    _norm_map: list[int] = field(default_factory=list)

    @classmethod
    def build(cls, text: str) -> "TranscriptIndex":
        index = cls(text=text or "")
        last = -1
        for match in _CUE.finditer(index.text):
            seconds = parse_timestamp(match.group(1))
            if last >= 0 and not (last <= seconds <= last + _MAX_CUE_JUMP):
                continue
            index.cue_offsets.append(match.start())
            index.cue_seconds.append(seconds)
            last = seconds
        for match in _PAGE.finditer(index.text):
            index.page_offsets.append(match.start())
            index.page_numbers.append(int(match.group(1)))
        index._build_norm()
        return index

    def _build_norm(self) -> None:
        masked = list(self.text)
        for pattern in (_PAGE, _CUE):
            for match in pattern.finditer(self.text):
                for pos in range(match.start(), match.end()):
                    masked[pos] = " "
        chars: list[str] = []
        mapping: list[int] = []
        space = True
        for pos, char in enumerate(masked):
            lowered = char.lower()
            if re.match(r"[\w$%]", lowered):
                chars.append(lowered)
                mapping.append(pos)
                space = False
            elif not space:
                chars.append(" ")
                mapping.append(pos)
                space = True
        self._norm = "".join(chars)
        self._norm_map = mapping

    @property
    def has_timestamps(self) -> bool:
        return len(self.cue_offsets) >= 3

    def seconds_at(self, offset: int) -> int | None:
        if not self.cue_offsets:
            return None
        pos = bisect.bisect_right(self.cue_offsets, offset) - 1
        if pos < 0:
            return self.cue_seconds[0]
        return self.cue_seconds[pos]

    def seconds_after(self, offset: int) -> int | None:
        if not self.cue_offsets:
            return None
        pos = bisect.bisect_left(self.cue_offsets, offset)
        if pos >= len(self.cue_offsets):
            return self.cue_seconds[-1]
        return self.cue_seconds[pos]

    def page_at(self, offset: int) -> int | None:
        if not self.page_offsets:
            return None
        pos = bisect.bisect_right(self.page_offsets, offset) - 1
        return self.page_numbers[max(0, pos)]

    def offset_for_seconds(self, seconds: float) -> int:
        if not self.cue_seconds:
            return 0
        pos = bisect.bisect_left(self.cue_seconds, seconds)
        if pos >= len(self.cue_offsets):
            return len(self.text)
        return self.cue_offsets[pos]

    def window(self, start_sec: float, end_sec: float) -> str:
        """Transcript text spoken between two times."""
        if not self.has_timestamps:
            return ""
        start = self.offset_for_seconds(start_sec)
        end = self.offset_for_seconds(end_sec + 0.5)
        return " ".join(self.text[start:end].split())

    def text_after(self, offset: int, seconds: float, *, max_chars: int = 2500) -> str:
        """Text that follows an offset for a span of seconds (or chars without cues)."""
        end = self.end_offset_after(offset, seconds, max_chars=max_chars)
        return " ".join(self.text[offset:end].split())[:max_chars]

    def end_offset_after(self, offset: int, seconds: float, *, max_chars: int = 6000) -> int:
        if self.has_timestamps:
            begin = self.seconds_at(offset)
            if begin is not None:
                return min(len(self.text), max(offset, self.offset_for_seconds(begin + seconds + 0.5)), offset + max_chars * 3)
        return min(len(self.text), offset + max_chars)

    def search_after(self, pattern: "re.Pattern[str]", offset: int, seconds: float) -> "re.Match[str] | None":
        """First match of a pattern within a span of seconds after an offset."""
        return pattern.search(self.text, offset, self.end_offset_after(offset, seconds))

    def find(self, quote: str, *, min_score: float = 90.0) -> QuoteMatch | None:
        """Best verbatim or near-verbatim location of a quote, else None."""
        needle = normalize(quote)
        if len(needle) < 12 or not self._norm:
            return None
        pos = self._norm.find(needle)
        if pos >= 0:
            return self._match(100.0, pos, pos + len(needle))
        from rapidfuzz import fuzz

        alignment = fuzz.partial_ratio_alignment(needle, self._norm, score_cutoff=min_score)
        if alignment is None or alignment.score < min_score:
            return None
        return self._match(float(alignment.score), alignment.dest_start, alignment.dest_end)

    def _match(self, score: float, norm_start: int, norm_end: int) -> QuoteMatch:
        norm_end = max(norm_start + 1, min(norm_end, len(self._norm_map)))
        start = self._norm_map[norm_start]
        end = self._norm_map[norm_end - 1] + 1
        while end < len(self.text) and re.match(r"[\w.,!?%)'\"]", self.text[end]):
            end += 1
        span = " ".join(self.text[start:end].split())
        start_sec = self.seconds_at(start) if self.has_timestamps else None
        end_sec = self.seconds_after(end) if self.has_timestamps else None
        if start_sec is not None and end_sec is not None and end_sec < start_sec:
            end_sec = start_sec
        return QuoteMatch(
            score=round(score, 1),
            start=start,
            end=end,
            text=span,
            start_sec=start_sec,
            end_sec=end_sec,
            page_number=self.page_at(start),
        )
