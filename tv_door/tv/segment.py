"""Cut points between ads: moments where the picture is black AND the sound is silent at the same time.

Either one alone is not used: films fade to black over music, and quiet scenes are not black, while TV
ad breaks put a short black + silent gap between spots.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from tv.media import run
from tv.settings import SegmentSettings

_BLACK = re.compile(r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)")
_SIL_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SIL_END = re.compile(r"silence_end:\s*([\d.]+)")


@dataclass
class CutScan:
    cuts: list[float]
    black: list[tuple[float, float]]
    silence: list[tuple[float, float]]


def parse_detect_log(log: str, duration: float | None = None) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    black = [(float(a), float(b)) for a, b in _BLACK.findall(log)]
    silence: list[tuple[float, float]] = []
    start = None
    for line in log.splitlines():
        if (m := _SIL_START.search(line)):
            start = max(0.0, float(m.group(1)))
        elif (m := _SIL_END.search(line)) and start is not None:
            silence.append((start, float(m.group(1))))
            start = None
    if start is not None and duration:
        silence.append((start, duration))
    return black, silence


def cuts_from(black: list[tuple[float, float]], silence: list[tuple[float, float]], merge_sec: float) -> list[float]:
    cuts = []
    for ba, bb in black:
        for sa, sb in silence:
            a, b = max(ba, sa), min(bb, sb)
            if b >= a:
                cuts.append((a + b) / 2)
    cuts.sort()
    merged: list[float] = []
    for c in cuts:
        if merged and c - merged[-1] < merge_sec:
            merged[-1] = (merged[-1] + c) / 2
        else:
            merged.append(c)
    return merged


def scan(path: Path, s: SegmentSettings, duration: float | None = None, timeout: float = 900) -> CutScan:
    p = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
             "-map", "0:v:0", "-vf", f"scale=160:-2,blackdetect=d={s.black_min_sec}:pix_th={s.black_pix_th}"
                                     f":pic_th={s.black_pic_th}",
             "-map", "0:a:0", "-af", f"silencedetect=n={s.silence_db}dB:d={s.silence_min_sec}",
             "-f", "null", "-"], timeout)
    log = p.stderr.decode("utf-8", "replace")
    black, silence = parse_detect_log(log, duration)
    return CutScan(cuts_from(black, silence, s.cut_merge_sec), black, silence)
