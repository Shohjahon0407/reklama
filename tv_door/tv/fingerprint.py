"""Repeated audio between recordings (= ad spots), from raw chromaprints. No model, no network.

mine(): exact chromaprint values shared by two recordings vote for a time offset; every offset with
enough votes is verified item by item (bit error rate, smoothed) and the stretches that stay under the
threshold become matches. Re-encoded copies of the same audio give a BER around 0.06, unrelated audio
about 0.37 (measured on AAC/MP3 re-encodes with a volume change).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

import numpy as np

from tv.media import CHROMA_ITEM_SEC

_POP8 = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)


def popcount32(x: np.ndarray) -> np.ndarray:
    x = x.astype(np.uint32, copy=False)
    return (_POP8[x & 255].astype(np.uint16) + _POP8[(x >> 8) & 255] + _POP8[(x >> 16) & 255]
            + _POP8[(x >> 24) & 255])


def sec_to_items(sec: float) -> int:
    return int(round(sec / CHROMA_ITEM_SEC))


def items_to_sec(n: float) -> float:
    return n * CHROMA_ITEM_SEC


def to_bytes(fp: np.ndarray) -> bytes:
    return fp.astype("<u4").tobytes()


def from_bytes(b: bytes | None) -> np.ndarray:
    return np.frombuffer(b or b"", dtype="<u4").copy()


@dataclass(frozen=True)
class Match:
    a: int  # capture key
    a0: int  # item range [a0, a1) in a
    a1: int
    b: int
    b0: int
    b1: int
    ber: float


def _errors(a: np.ndarray, b: np.ndarray, d: int, tolerance: int = 1) -> tuple[int, np.ndarray]:
    """Per-item bit error fraction of a[i] vs b[i+d] over their overlap, the best of d-tol..d+tol per item
    (two recordings rarely sit on the same chromaprint frame grid). Returns (first i, errors)."""
    lo = max(0, -d + tolerance)
    hi = min(len(a), len(b) - d - tolerance)
    if hi - lo <= 0:
        return lo, np.zeros(0)
    seg = a[lo:hi]
    best = None
    for t in range(-tolerance, tolerance + 1):
        e = popcount32(seg ^ b[lo + d + t:hi + d + t]) / 32.0
        best = e if best is None else np.minimum(best, e)
    return lo, best


def _runs(mask: np.ndarray, min_len: int) -> list[tuple[int, int]]:
    if mask.size == 0:
        return []
    padded = np.concatenate([[False], mask, [False]])
    edges = np.flatnonzero(padded[1:] != padded[:-1])
    return [(int(s), int(e)) for s, e in zip(edges[::2], edges[1::2]) if e - s >= min_len]


def verify(a: np.ndarray, b: np.ndarray, d: int, threshold: float, smooth: int, min_items: int) -> list[tuple[int, int, float]]:
    """Stretches [i0, i1) of a where a[i] ~ b[i+d]: smoothed BER under the threshold for >= min_items."""
    lo, err = _errors(a, b, d)
    if err.size < min_items:
        return []
    k = max(1, smooth)
    sm = np.convolve(err, np.ones(k) / k, mode="same")
    return [(lo + s, lo + e, float(err[s:e].mean())) for s, e in _runs(sm < threshold, min_items)]


def best_alignment(a: np.ndarray, b: np.ndarray, max_shift: int) -> tuple[float, int]:
    """Lowest mean BER of a against b over shifts -max_shift..max_shift (overlap >= 60% of the shorter)."""
    need = int(0.6 * min(len(a), len(b)))
    best = (1.0, 0)
    for d in range(-max_shift, max_shift + 1):
        lo, hi = max(0, -d), min(len(a), len(b) - d)
        if hi - lo < max(need, 1):
            continue
        ber = float((popcount32(a[lo:hi] ^ b[lo + d:hi + d]) / 32.0).mean())
        if ber < best[0]:
            best = (ber, d)
    return best


def mine(fps: dict[int, np.ndarray], new: set[int] | None = None, threshold: float = 0.25, smooth: int = 12,
         min_items: int = 32, min_hits: int = 3, max_occurrences: int = 40) -> list[Match]:
    """Repeated stretches between (and within) recordings. Only pairs touching a recording in `new`
    are examined (all pairs when new is None)."""
    counts: Counter = Counter()
    for fp in fps.values():
        counts.update(fp.tolist())
    index: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for key in sorted(fps):
        for pos, v in enumerate(fps[key].tolist()):
            if counts[v] <= max_occurrences:
                index[v].append((key, pos))
    votes: Counter = Counter()
    for occ in index.values():
        if len(occ) < 2:
            continue
        for i in range(len(occ)):
            ka, pa = occ[i]
            for j in range(i + 1, len(occ)):
                kb, pb = occ[j]
                if new is not None and ka not in new and kb not in new:
                    continue
                if ka == kb and pb - pa < min_items:
                    continue  # a recording against itself: only stretches that do not overlap
                votes[(ka, kb, pb - pa)] += 1
    # neighbouring offsets are the same alignment (frame grid jitter)
    by_pair: dict[tuple[int, int], dict[int, int]] = defaultdict(dict)
    for (ka, kb, d), n in votes.items():
        by_pair[(ka, kb)][d] = n
    matches: list[Match] = []
    for (ka, kb), offsets in by_pair.items():
        taken: set[int] = set()
        for d, _ in sorted(offsets.items(), key=lambda x: -x[1]):
            if d in taken:
                continue
            total = sum(offsets.get(d + t, 0) for t in (-2, -1, 0, 1, 2))
            taken.update(d + t for t in (-2, -1, 0, 1, 2))
            if total < min_hits:
                continue
            for i0, i1, ber in verify(fps[ka], fps[kb], d, threshold, smooth, min_items):
                matches.append(Match(ka, i0, i1, kb, i0 + d, i1 + d, ber))
    return _dedupe(matches)


def _dedupe(matches: list[Match]) -> list[Match]:
    out: list[Match] = []
    for m in sorted(matches, key=lambda m: (m.a, m.b, m.a0, m.ber)):
        if out and out[-1].a == m.a and out[-1].b == m.b and m.a0 < out[-1].a1 and abs(
                (m.b0 - m.a0) - (out[-1].b0 - out[-1].a0)) <= 2:
            continue
        out.append(m)
    return out


def repeated_intervals(matches: list[Match], key: int) -> list[tuple[float, float]]:
    """Seconds of recording `key` that repeat somewhere (merged)."""
    spans = []
    for m in matches:
        if m.a == key:
            spans.append((m.a0, m.a1))
        if m.b == key:
            spans.append((m.b0, m.b1))
    spans.sort()
    merged: list[list[int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(items_to_sec(s), items_to_sec(e)) for s, e in merged]


def loop_share(fp: np.ndarray, min_lag_sec: float = 20.0, max_lag_sec: float = 120.0, window_sec: float = 5.0,
               threshold: float = 0.15) -> tuple[float, float]:
    """(share, lag seconds) of the recording that repeats itself at one constant lag.

    The share is of the whole length, so a spot aired twice in a short clip stays small (a 14 s spot twice in
    100 s gives ~0.14); the broken 61 min recording of a 44 s window gave ~0.8.

    A real broadcast repeats spots at changing distances; a recording that repeats at a fixed lag over most
    of its length is a playlist that was read in a loop and must not be processed."""
    n = len(fp)
    w = max(1, sec_to_items(window_sec))
    lo, hi = max(1, sec_to_items(min_lag_sec)), min(n - w - 1, sec_to_items(max_lag_sec))
    best = (0.0, 0.0)
    if hi <= lo:
        return best
    kernel = np.ones(w) / (32.0 * w)
    for lag in range(lo, hi + 1):
        e = np.convolve(popcount32(fp[:-lag] ^ fp[lag:]).astype(np.float64), kernel, mode="valid")
        share = float(np.count_nonzero(e < threshold)) / n  # of the whole recording: short repeats stay small
        if share > best[0]:
            best = (share, items_to_sec(lag))
    return best
