"""After recording: cuts + chromaprint -> repeated stretches -> pieces -> ad blocks -> creatives and
airings -> clips -> one core item per creative. Then the raw recording is deleted: only the ad blocks
(evidence clips), one clip per creative and the chromaprint (for later matching) are kept.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from tv import fingerprint as fpm
from tv import segment
from tv.epg import programme_at
from tv.media import MediaError, chromaprint, extract_clip, extract_frame, probe, sha256_file
from tv.capture import MAX_WINDOW_ATTEMPTS
from tv.settings import Settings
from tvdb.models import AdWindow, Airing, Block, Capture, Creative, Item, Media, Snapshot, Source

log = logging.getLogger("tv.process")

REPEAT_SHARE = 0.5  # a piece counts as repeated when this share of it lies in a repeated stretch
EDGE_SEC = 1.0  # a piece this close to the recording edge may be cut off: kept in blocks, not a creative
SAME_AIRING_SHARE = 0.5  # two airings on one channel overlapping this much are one airing (recorded twice)
AIRING_SAMPLE = 50
# Black+silent cuts are the boundaries; a repeated stretch only labels pieces. Its edges are blurred by
# +-1-2 s (one chromaprint value sums up ~2 s of audio, plus smoothing), so an edge splits a piece only
# where no cut is near, i.e. between two spots that have no black gap.
SNAP_SEC = 3.0
LOOP_SHARE = 0.5  # a recording repeating itself at one fixed lag over more than this is broken
SLIVER_SEC = 1.0  # shorter pieces are gaps between spots: they neither join nor break a block


@dataclass
class Piece:
    start: float
    end: float
    repeated: bool = False
    truncated: bool = False

    @property
    def dur(self) -> float:
        return self.end - self.start


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def split_points(duration: float, cuts: list[float], repeats: list[tuple[float, float]], merge_sec: float) -> list[float]:
    edges = [x for r in repeats for x in r if not any(abs(x - c) <= SNAP_SEC for c in cuts)]
    pts = sorted({0.0, duration, *cuts, *edges})
    out: list[float] = []
    for p in pts:
        p = min(max(p, 0.0), duration)
        if out and p - out[-1] < merge_sec:
            if p == duration:
                out[-1] = duration
            continue
        out.append(p)
    if out[-1] != duration:
        out.append(duration)
    return out


def pieces_of(duration: float, cuts: list[float], repeats: list[tuple[float, float]], merge_sec: float) -> list[Piece]:
    pts = split_points(duration, cuts, repeats, merge_sec)
    out = []
    for a, b in zip(pts, pts[1:]):
        rep = sum(_overlap(a, b, r0, r1) for r0, r1 in repeats)
        out.append(Piece(a, b, repeated=(b - a) > 0 and rep >= REPEAT_SHARE * (b - a),
                         truncated=a < EDGE_SEC or b > duration - EDGE_SEC))
    return out


def blocks_of(pieces: list[Piece], min_sec: float, max_sec: float, min_pieces: int) -> list[list[Piece]]:
    """Runs of consecutive ad-length pieces with a repeat in them, or long enough without one."""
    blocks, run = [], []
    for p in pieces + [Piece(0, 1e9)]:  # sentinel (programme-length) closes the last run
        if p.dur < SLIVER_SEC:
            continue
        if min_sec <= p.dur <= max_sec:
            run.append(p)
            continue
        if run and (any(x.repeated for x in run) or len(run) >= min_pieces):
            blocks.append(run)
        run = []
    return blocks


class Processor:
    def __init__(self, Session: sessionmaker, settings: Settings):
        self.Session = Session
        self.s = settings
        self.creatives: list[tuple[int, np.ndarray, float]] = []

    # -------------------------------------------------------------- entry point

    def run(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        stats = {"captures": 0, "blocks": 0, "pieces": 0, "new_creatives": 0, "airings": 0, "raw_deleted": 0,
                 "errors": 0}
        with self.Session() as s:
            new = list(s.scalars(select(Capture).where(Capture.status == "ok", Capture.processed_at.is_(None),
                                                       Capture.path.is_not(None)).order_by(Capture.start_at)))
            for c in new:
                s.expunge(c)
        if not new:
            return stats
        for cap in new:
            try:
                self._analyse(cap)
            except MediaError as e:
                log.warning("capture %s: %s", cap.id, e)
                self._mark_error(cap.id, str(e))
                stats["errors"] += 1
        horizon = now - timedelta(days=self.s.fingerprint.match_days)
        with self.Session() as s:
            corpus = {c.id: c for c in s.scalars(select(Capture).where(
                Capture.fingerprint.is_not(None),
                (Capture.start_at >= horizon) | Capture.id.in_([c.id for c in new])))}
            for c in corpus.values():
                s.expunge(c)
        fps = {cid: fpm.from_bytes(c.fingerprint) for cid, c in corpus.items()}
        new_ids = {c.id for c in new if c.id in fps}
        f = self.s.fingerprint
        matches = fpm.mine(fps, new_ids, threshold=f.ber_threshold, smooth=f.smooth_items,
                           min_items=fpm.sec_to_items(f.min_match_sec), min_hits=f.min_hits,
                           max_occurrences=f.max_value_occurrences)
        log.info("repeats: %s matched stretch(es) over %s recording(s), %s new", len(matches), len(fps), len(new_ids))
        self._load_creatives()
        for cid in sorted(new_ids, key=lambda i: corpus[i].start_at):
            st = self._build(corpus[cid], fps[cid], matches, corpus)
            for k in ("blocks", "pieces", "new_creatives", "airings"):
                stats[k] += st[k]
            stats["captures"] += 1
            if not self.s.capture.keep_raw and self._delete_raw(cid):
                stats["raw_deleted"] += 1
        return stats

    # -------------------------------------------------------------- per recording

    def _analyse(self, cap: Capture) -> None:
        path = self.s.data_dir / cap.path
        meta = probe(path)
        fp = chromaprint(path)
        share, lag = fpm.loop_share(fp)
        if share > LOOP_SHARE:
            raise MediaError(f"recording repeats itself every {lag:.1f} s over {share:.0%} of it (playlist read "
                             f"in a loop); not processed")
        scan = segment.scan(path, self.s.segment, meta["duration"]) if meta["has_video"] else segment.CutScan([], [], [])
        with self.Session.begin() as s:
            row = s.get(Capture, cap.id)
            row.duration_sec = meta["duration"]
            row.fingerprint = fpm.to_bytes(fp)
            row.cuts = [round(c, 3) for c in scan.cuts]
        cap.duration_sec, cap.fingerprint, cap.cuts = meta["duration"], fpm.to_bytes(fp), scan.cuts

    def _mark_error(self, cap_id: int, error: str) -> None:
        with self.Session.begin() as s:
            row = s.get(Capture, cap_id)
            row.status = "failed"
            row.error = error
            row.processed_at = datetime.now(timezone.utc)
            w = s.get(AdWindow, row.window_id) if row.window_id else None
            if w is not None:  # the window is recorded again, up to MAX_WINDOW_ATTEMPTS
                w.attempts += 1
                w.last_error = error
                w.status = "failed" if w.attempts >= MAX_WINDOW_ATTEMPTS else "pending"

    def _load_creatives(self) -> None:
        with self.Session() as s:
            self.creatives = [(c.id, fpm.from_bytes(c.fingerprint), c.duration_sec)
                              for c in s.scalars(select(Creative))]

    def _match_creative(self, fp: np.ndarray, dur: float) -> tuple[int | None, float | None]:
        best: tuple[int | None, float | None] = (None, None)
        shift = fpm.sec_to_items(1.5)
        for cid, cfp, cdur in self.creatives:
            if abs(cdur - dur) > max(1.0, 0.15 * cdur):
                continue
            ber, _ = fpm.best_alignment(fp, cfp, shift)
            if ber < self.s.fingerprint.cluster_ber and (best[1] is None or ber < best[1]):
                best = (cid, ber)
        return best

    def _build(self, cap: Capture, fp: np.ndarray, matches: list[fpm.Match], corpus: dict[int, Capture]) -> dict:
        st = {"blocks": 0, "pieces": 0, "new_creatives": 0, "airings": 0}
        duration = cap.duration_sec or fpm.items_to_sec(len(fp))
        repeats = fpm.repeated_intervals(matches, cap.id)
        pieces = pieces_of(duration, list(cap.cuts or []), repeats, self.s.segment.cut_merge_sec)
        blocks = blocks_of(pieces, self.s.ads.min_sec, self.s.ads.max_sec, self.s.ads.block_min_pieces)
        raw = self.s.data_dir / cap.path
        with self.Session() as s:
            source = s.get(Source, cap.source_id)
            s.expunge(source)
        touched: set[int] = set()
        for run in blocks:
            block_id = self._save_block(cap, source, run, raw)
            st["blocks"] += 1
            for p in run:
                st["pieces"] += 1
                if p.truncated:
                    continue
                i0, i1 = fpm.sec_to_items(p.start), fpm.sec_to_items(p.end)
                pfp = fp[i0:i1]
                if len(pfp) < fpm.sec_to_items(self.s.ads.min_sec) // 2:
                    continue
                cid, ber = self._match_creative(pfp, p.dur)
                if cid is None:
                    cid = self._new_creative(cap, source, p, pfp, raw)
                    st["new_creatives"] += 1
                    ber = None
                else:
                    self._mark_repeated(cid)  # it was already known, so this is at least its second airing
                if self._add_airing(cid, cap, p.start, p.end, ber, block_id):
                    st["airings"] += 1
                touched.add(cid)
                st["airings"] += self._airings_from_matches(cid, cap, p, matches, corpus)
        for cid in touched:
            self._upsert_item(cid, cap.source_id)
        with self.Session.begin() as s:
            row = s.get(Capture, cap.id)
            row.processed_at = datetime.now(timezone.utc)
            if row.window_id:
                w = s.get(AdWindow, row.window_id)
                if w.status == "captured":
                    w.status = "processed"
        log.info("%s %s: %s piece(s), %s block(s), %s new creative(s)", source.username,
                 cap.start_at.astimezone(self.s.tz).strftime("%Y-%m-%d %H:%M"), len(pieces), st["blocks"],
                 st["new_creatives"])
        return st

    def _save_block(self, cap: Capture, source: Source, run: list[Piece], raw: Path) -> int:
        a, b = run[0].start, run[-1].end
        start = cap.start_at + timedelta(seconds=a)
        end = cap.start_at + timedelta(seconds=b)
        with self.Session.begin() as s:
            # warning: a recording whose processing stopped half-way is built again on the next run; its blocks
            # are reused, otherwise every retry adds the same block (and its clip) once more
            blk = s.scalars(select(Block).where(Block.capture_id == cap.id, Block.start_at == start,
                                                Block.end_at == end).order_by(Block.id).limit(1)).first()
            if blk is None:
                blk = Block(capture_id=cap.id, source_id=cap.source_id, start_at=start, end_at=end)
                s.add(blk)
            blk.pieces = len(run)
            blk.repeated_pieces = sum(p.repeated for p in run)
            blk.method = "repeat" if any(p.repeated for p in run) else "cuts"
            s.flush()
            block_id, has_clip = blk.id, bool(blk.clip_path)
        if has_clip:
            return block_id
        local = start.astimezone(self.s.tz)
        clip = self.s.blocks_dir / source.username / local.strftime("%Y-%m-%d") / f"{local:%H%M%S}-{block_id}.mp4"
        try:
            c = self.s.clips
            extract_clip(raw, clip, a, b, c.height, c.crf, c.audio_kbps)
            with self.Session.begin() as s:
                blk = s.get(Block, block_id)
                blk.clip_path = str(clip.relative_to(self.s.data_dir))
                blk.clip_sha256 = sha256_file(clip)
        except MediaError as e:
            log.warning("block %s clip: %s", block_id, e)
        return block_id

    def _new_creative(self, cap: Capture, source: Source, p: Piece, pfp: np.ndarray, raw: Path) -> int:
        aired = cap.start_at + timedelta(seconds=p.start)
        with self.Session.begin() as s:
            c = Creative(fingerprint=fpm.to_bytes(pfp), duration_sec=round(p.dur, 2), first_aired_at=aired,
                         last_aired_at=aired, seen_once=not p.repeated)
            s.add(c)
            s.flush()
            cid = c.id
        clip = self.s.clips_dir / f"{cid}.mp4"
        thumb = self.s.clips_dir / f"{cid}.jpg"
        k = self.s.clips
        try:
            extract_clip(raw, clip, p.start, p.end, k.height, k.crf, k.audio_kbps)
            extract_frame(raw, thumb, (p.start + p.end) / 2, k.height)
            with self.Session.begin() as s:
                c = s.get(Creative, cid)
                c.clip_path = str(clip.relative_to(self.s.data_dir))
                c.clip_sha256 = sha256_file(clip)
                c.thumb_path = str(thumb.relative_to(self.s.data_dir))
        except MediaError as e:
            log.warning("creative %s clip: %s", cid, e)
        self.creatives.append((cid, pfp, p.dur))
        return cid

    def _mark_repeated(self, cid: int) -> None:
        with self.Session.begin() as s:
            c = s.get(Creative, cid)
            if c.seen_once:
                c.seen_once = False

    def _add_airing(self, cid: int, cap: Capture, a: float, b: float, ber: float | None, block_id: int | None) -> bool:
        start = cap.start_at + timedelta(seconds=a)
        end = cap.start_at + timedelta(seconds=b)
        with self.Session.begin() as s:
            near = s.scalars(select(Airing).where(Airing.source_id == cap.source_id,
                                                  Airing.start_at < end, Airing.end_at > start)).all()
            for x in near:
                # warning: (source_id, start_at) is unique; a longer cut starting at the very instant of a known
                # airing (e.g. a piece that swallowed that spot) is the same airing, and inserting it would fail
                # the whole recording on every run
                if abs(x.start_at.timestamp() - start.timestamp()) < 0.001:
                    return False
                if _overlap(x.start_at.timestamp(), x.end_at.timestamp(), start.timestamp(),
                            end.timestamp()) >= SAME_AIRING_SHARE * (b - a):
                    return False
            before, after = programme_at(self.Session, cap.source_id, start)
            s.add(Airing(creative_id=cid, source_id=cap.source_id, capture_id=cap.id, block_id=block_id,
                         start_at=start, end_at=end, ber=ber, programme_before=before, programme_after=after))
            c = s.get(Creative, cid)
            c.first_aired_at = min(c.first_aired_at or start, start)
            c.last_aired_at = max(c.last_aired_at or start, start)
            c.updated_at = datetime.now(timezone.utc)
        return True

    def _airings_from_matches(self, cid: int, cap: Capture, p: Piece, matches: list[fpm.Match],
                              corpus: dict[int, Capture]) -> int:
        """The other side of every repeat of this piece is an airing too (also in recordings already
        processed, whose raw file is gone but whose chromaprint is kept)."""
        added = 0
        for m in matches:
            for mine_key, m0, m1, other_key, o0 in ((m.a, m.a0, m.a1, m.b, m.b0), (m.b, m.b0, m.b1, m.a, m.a0)):
                if mine_key != cap.id:
                    continue
                s0, s1 = fpm.items_to_sec(m0), fpm.items_to_sec(m1)
                if _overlap(s0, s1, p.start, p.end) < REPEAT_SHARE * p.dur:
                    continue
                other = corpus.get(other_key)
                if other is None:
                    continue
                shift = fpm.items_to_sec(o0 - m0)
                if other.id == cap.id and abs(shift) < 1:
                    continue
                if self._add_airing(cid, other, p.start + shift, p.end + shift, m.ber, None):
                    added += 1
        return added

    # -------------------------------------------------------------- core item

    def _upsert_item(self, cid: int, source_id: int | None = None) -> None:
        """source_id: the recording's channel, used when the creative has no airing of its own (its only
        airing was merged into an overlapping recording's), so the item never lacks a channel."""
        now = datetime.now(timezone.utc)
        with self.Session.begin() as s:
            c = s.get(Creative, cid)
            airings = list(s.scalars(select(Airing).where(Airing.creative_id == cid).order_by(Airing.start_at)))
            sources = {x.id: x for x in s.scalars(select(Source).where(
                Source.id.in_({a.source_id for a in airings})))}
            per_channel: dict[int, int] = {}
            for a in airings:
                per_channel[a.source_id] = per_channel.get(a.source_id, 0) + 1
            c.airings_count = len(airings)
            c.channels_count = len(per_channel)
            tz = self.s.tz
            meta = {
                "creative_id": cid,
                "duration_sec": c.duration_sec,
                "seen_once": c.seen_once,
                "airings_count": len(airings),
                "channels_count": len(per_channel),
                "channels": [{"slug": sources[k].username, "title": sources[k].title, "airings": n}
                             for k, n in sorted(per_channel.items(), key=lambda kv: -kv[1])],
                "first_aired_at": c.first_aired_at.isoformat() if c.first_aired_at else None,
                "last_aired_at": c.last_aired_at.isoformat() if c.last_aired_at else None,
                "airings": [{"channel": sources[a.source_id].username,
                             "start_local": a.start_at.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S"),
                             "end_local": a.end_at.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S"),
                             "programme": a.programme_before, "next_programme": a.programme_after}
                            for a in airings[-AIRING_SAMPLE:]],
            }
            first_source = airings[0].source_id if airings else source_id
            if c.item_id is None:
                if not c.clip_path:
                    return  # nothing to hand over yet
                content = c.clip_sha256 or hashlib.sha256(c.fingerprint).hexdigest()
                item = Item(gate="tv", source_id=first_source, external_ref=f"creative:{cid}", text="",
                            posted_at=c.first_aired_at, fetched_at=now, content_hash=content, raw_meta=meta,
                            analysis_status="pending")
                s.add(item)
                s.flush()
                dur = int(round(c.duration_sec))
                s.add(Media(item_id=item.id, type="video", local_path=c.clip_path, sha256=c.clip_sha256,
                            mime="video/mp4", duration_sec=dur, position=0, status="stored",
                            meta={"kind": "tv_spot", "thumb_path": c.thumb_path}))
                s.add(Snapshot(item_id=item.id, version=1, captured_at=now, content_hash=content,
                               state={"clip_sha256": c.clip_sha256, "duration_sec": c.duration_sec}))
                c.item_id = item.id
            else:
                item = s.get(Item, c.item_id)
                item.raw_meta = meta
                item.posted_at = c.first_aired_at

    def _delete_raw(self, cap_id: int) -> bool:
        with self.Session.begin() as s:
            row = s.get(Capture, cap_id)
            if not row.path:
                return False
            path = self.s.data_dir / row.path
            # Warning: removes the whole recording; ad blocks and creative clips were cut from it above.
            path.unlink(missing_ok=True)
            row.path = None
            row.raw_deleted_at = datetime.now(timezone.utc)
        return True
