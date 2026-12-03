"""Checks that every evidence quote the model gave is really in the material.

Matching works on the canonical form (case, spaces, punctuation, Cyrillic/Latin, apostrophe and
new-orthography variants removed). A quote may be several parts joined with "…"; all parts must
be found in the same chunk. Short parts ("0%") must match exactly; longer ones may match fuzzily.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from yadro.config import VerifySettings
from yadro.extract.text import Canon, canon
from yadro.material import ChunkData

_ELLIPSIS = re.compile(r"\s*(?:…|\.\.\.+|\[\s*\.\.\.\s*\]|\[…\])\s*")


@dataclass
class VerifyResult:
    verified: bool
    matched_source: str | None = None
    score: float | None = None
    method: str = "none"  # exact, fuzzy, visual, none
    start: int | None = None  # span in the matched chunk's original text
    end: int | None = None
    matched_text: str | None = None
    reason: str | None = None


def _find(part: str, target: Canon, cfg: VerifySettings) -> tuple[float, int, int] | None:
    if not target.text:
        return None
    pos = target.text.find(part)
    if pos >= 0:
        return 100.0, pos, pos + len(part)
    if len(part) < cfg.min_fuzzy_len:
        return None
    al = fuzz.partial_ratio_alignment(part, target.text, score_cutoff=cfg.fuzzy_threshold)
    if al is None:
        return None
    return al.score, al.dest_start, al.dest_end


def _match_in(parts: list[str], target: Canon, cfg: VerifySettings) -> tuple[float, int, int] | None:
    scores, start, end = [], None, None
    for part in parts:
        hit = _find(part, target, cfg)
        if hit is None:
            return None
        scores.append(hit[0])
        start = hit[1] if start is None else min(start, hit[1])
        end = hit[2] if end is None else max(end, hit[2])
    return min(scores), start, end


def verify_quote(quote: str, source_id: str | None, chunks: list[ChunkData], cfg: VerifySettings) -> VerifyResult:
    raw_parts = [p for p in _ELLIPSIS.split(quote or "") if p.strip()]
    parts = [canon(p).text for p in raw_parts]
    parts = [p for p in parts if p]
    if not parts:
        return VerifyResult(False, reason="empty quote")
    if all(len(p) < cfg.min_part_len for p in parts):
        return VerifyResult(False, reason="quote too short to verify")

    ordered = sorted(chunks, key=lambda c: c.source_id != source_id)
    for c in ordered:
        hit = _match_in(parts, c.canon, cfg)
        if hit is not None:
            score, cs, ce = hit
            start, end = c.canon.span(cs, ce)
            return VerifyResult(True, c.source_id, round(score, 1), "exact" if score >= 100 else "fuzzy",
                                start, end, c.text[start:end])
    for c in ordered:
        if not c.visual_description:
            continue
        hit = _match_in(parts, c.visual_canon, cfg)
        if hit is not None:
            score, cs, ce = hit
            start, end = c.visual_canon.span(cs, ce)
            return VerifyResult(True, c.source_id, round(score, 1), "visual", start, end,
                                c.visual_description[start:end])
    return VerifyResult(False, reason="quote not found in the material")
