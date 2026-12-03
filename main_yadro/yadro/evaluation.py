"""Evaluation (YADRO v3, section 5): a blind labelling batch and a report against its labels.

`eval-export` writes eval/batch_NNN/ and never overwrites an existing batch: labels.csv (gold columns
empty), view.html (an offline page with each post's text and media and a labelling form), media/,
README.md (how to label) and selection.json (strata counts only, nothing per item). Items are chosen
from the door with deterministic, model-free signals only (channel, triage tier, prefilter category
hits); core.db is not read, and nothing a model said about an item is written: labelling stays blind.

`eval --batch NNN` compares the labels with each item's current analysis (the current_analyses view;
an analysis made by `--run-missing`, trigger eval, when there is none) and writes report.md. Every
number comes from labels.csv and core.db; without labels the report only counts rows.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import html
import io
import json
import logging
import math
import random
import re
import shutil
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from rapidfuzz import fuzz, process
from sqlalchemy import case, column, func, select, table
from sqlalchemy.orm import selectinload, sessionmaker

from main_yadro import readers
from main_yadro.core_contract import CoreInput
from yadro.config import Settings
from yadro.costs import CostGuard, record_run
from yadro.db.models import Analysis, EvalRun, Violation
from yadro.extract.text import canon_text, normalize
from yadro.knowledge import OTHER, Knowledge, load_knowledge
from yadro.llm.base import ProviderUnavailableError
from yadro.pipeline import PIPELINE_VERSION
from yadro.precedents import Precedents
from yadro.prompts import prompt_version
from yadro.sampling import categories_hit
from yadro.triage import TIERS, triage

log = logging.getLogger(__name__)

GATE = "telegram"
COLUMNS = ["item_id", "channel", "post_url", "text_excerpt", "gold_is_ad", "gold_category", "gold_violation",
           "gold_rule_ids", "labeler", "notes"]
NONE = "NONE"
DEFAULT_N = 150
DEFAULT_SEED = 20261202
EXCERPT_CHARS = 500
MIN_PER_STRATUM = 5  # items per triage tier and per prefilter category in a stratified batch
CLEAN_SHARE = 0.1  # at least this share of a stratified batch comes from clean channels
# Channels expected to carry few or no violating ads: news, sport and a compliant retailer (asaxiyuz).
CLEAN_CATEGORIES = {"news", "business_news", "sport", "retail_control"}
POOL_PER_SOURCE = 2000  # newest posts per channel that are considered
LOAD_BATCH = 400
VIDEO_MAX_MB = 8.0  # larger videos are not copied into the batch (their cover image is)
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".m4v"}
# The same overlap test as yadro.knowledge._leakage: an exported post must not look like a rule example.
LEAK_SCORE = 90
LEAK_MIN_LEN = 20
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
BATCH_ARG = re.compile(r"(?:batch_)?(\d{1,6})")
BATCH_DIR = re.compile(r"batch_(\d+)")
EXAMPLES = 3
EXAMPLE_CHARS = 160

KIND_LABELS = {
    "photo": "rasm", "video": "video", "video_thumb": "video muqovasi", "link_preview_image": "havola rasmi",
    "document": "hujjat", "sticker": "stiker", "round_video": "dumaloq video", "voice": "ovozli xabar",
}
STATUS_LABELS = {
    "queued": "navbatda", "deferred": "yuklanmagan", "failed": "yuklashda xato", "skipped": "o'tkazib yuborilgan",
    "skipped_unsafe": "xavfli fayl turi, hech qachon yuklanmaydi", "too_large": "juda katta",
    "unavailable": "veb-ko'rinishda berilmaydi",
}
YES = {"yes", "y", "ha", "h", "true", "1", "da", "+"}
NO = {"no", "n", "yoq", "false", "0", "net", "-"}
UNSURE = {"unsure", "?", "bilmayman", "noaniq", "aniq emas"}


class EvalError(RuntimeError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --- batches and labels.csv -----------------------------------------------------------------------

def batch_name(value: str | int) -> str:
    """'1', '001' or 'batch_001' -> 'batch_001'."""
    m = BATCH_ARG.fullmatch(str(value).strip())
    if not m:
        raise EvalError(f"bad batch {value!r}: expected a number such as 001 (or batch_001)")
    return f"batch_{int(m.group(1)):03d}"


def next_batch(eval_dir: Path) -> str:
    nums = [int(m.group(1)) for p in (eval_dir.iterdir() if eval_dir.is_dir() else [])
            if p.is_dir() and (m := BATCH_DIR.fullmatch(p.name))]
    return f"batch_{max(nums, default=0) + 1:03d}"


def batch_dir(settings: Settings, batch: str | int) -> Path:
    path = settings.eval_dir / batch_name(batch)
    if not (path / "labels.csv").is_file():
        raise EvalError(f"{path / 'labels.csv'} not found (create a batch with `python -m yadro eval-export`)")
    return path


def read_rows(path: Path) -> list[dict]:
    """labels.csv as written here or re-saved by a spreadsheet: UTF-8 with or without BOM, comma or
    semicolon separated; keys and values stripped."""
    try:
        text = path.read_text(encoding="utf-8-sig")
        first = text.split("\n", 1)[0]
        delimiter = ";" if first.count(";") > first.count(",") else ","
        rows = list(csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter))
    except (UnicodeDecodeError, csv.Error) as e:
        raise EvalError(f"{path}: not a UTF-8 CSV file ({e})") from None
    return [{k.strip(): (v or "").strip() for k, v in row.items() if isinstance(k, str) and not isinstance(v, list)}
            for row in rows]


def labelled_texts(path: Path) -> list[str]:
    """Texts of evaluation items for the knowledge leakage check (yadro.knowledge._leakage).

    Given the eval folder: the text_excerpt of every eval/batch_*/labels.csv row (an exported item counts
    whether it is labelled yet or not) plus the `text` column of a legacy eval/labels.csv. Given a file:
    its text_excerpt or text column."""
    path = Path(path)
    if path.is_dir():
        files = sorted(path.glob("batch_*/labels.csv"))
        if (path / "labels.csv").is_file():
            files.append(path / "labels.csv")
    else:
        files = [path] if path.is_file() else []
    texts = []
    for f in files:
        texts.extend(row.get("text_excerpt") or row.get("text") or "" for row in read_rows(f))
    return texts


def excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    """First `limit` characters, line breaks shown as " / "."""
    lines = (" ".join(line.split()) for line in normalize(text).split("\n"))
    flat = " / ".join(line for line in lines if line)
    if len(flat) > limit:
        flat = flat[:limit].rstrip() + "…"
    # Spreadsheets run a cell that starts with = + - @ as a formula; post texts are untrusted.
    return "'" + flat if flat.startswith(FORMULA_START) else flat


# --- the pool and the sample ----------------------------------------------------------------------

@dataclass(frozen=True)
class Candidate:
    item_id: str
    channel: str
    clean: bool  # a news / sport / compliant-retail channel
    tier: str  # what triage would decide (no control sample)
    categories: frozenset[str]  # prefilter category hits


@dataclass
class Pool:
    candidates: list[Candidate] = field(default_factory=list)
    sources: int = 0
    door_items: int = 0
    empty: int = 0  # no text and no media
    overlap: int = 0  # looks like a rule example or signal test


@dataclass
class Selection:
    ids: list[str]
    method: str
    quotas: dict[str, int] = field(default_factory=dict)
    not_covered: list[str] = field(default_factory=list)


def has_content(item: CoreInput) -> bool:
    ex = item.extras
    return bool((item.text or "").strip() or ex.get("buttons") or ex.get("link_preview") or ex.get("poll")
                or item.media or item.missing_media)


def rule_samples(knowledge: Knowledge) -> list[str]:
    out = []
    for r in knowledge.rules.values():
        for s in r.examples_violation + r.examples_ok + r.signal_tests.positive + r.signal_tests.negative:
            cs = canon_text(s)
            if len(cs) >= LEAK_MIN_LEN:
                out.append(cs)
    return out


def overlaps_rules(text: str, samples: list[str]) -> bool:
    if not samples:
        return False
    for t in {canon_text(text), canon_text(excerpt(text))}:
        if t and process.extractOne(t, samples, scorer=fuzz.partial_ratio, score_cutoff=LEAK_SCORE):
            return True
    return False


def build_pool(settings: Settings, knowledge: Knowledge, reader=None, kw: dict | None = None) -> Pool:
    """Every channel's newest posts with their model-free strata. Empty posts are left out, and so are
    posts that look like a rule example or signal test: they would leak into the rules (and make
    `rules check` fail once exported)."""
    reader = reader or readers.door(GATE)
    kw = settings.door_kwargs(GATE) if kw is None else kw
    precedents = Precedents.load(settings.knowledge_dir)
    samples = rule_samples(knowledge)
    pool = Pool()
    for src in reader.list_sources(**kw):
        if not src["items"]:
            continue
        pool.sources += 1
        clean = (src["category"] or "").lower() in CLEAN_CATEGORIES
        ids = reader.source_item_ids(src["id"], limit=min(src["items"], POOL_PER_SOURCE), **kw)
        for n in range(0, len(ids), LOAD_BATCH):
            for item in reader.load_items(ids[n:n + LOAD_BATCH], **kw):
                pool.door_items += 1
                if not has_content(item):
                    pool.empty += 1
                    continue
                if overlaps_rules(item.text or "", samples):
                    pool.overlap += 1
                    continue
                cats, _ = categories_hit(item, knowledge)
                tier = triage(item, knowledge, precedents.match(item), control_pct=0).tier
                pool.candidates.append(Candidate(item.item_id, src["username"], clean, tier, frozenset(cats)))
    log.info("eval pool: %d items from %d channels (%d empty, %d overlapping rule examples left out)",
             len(pool.candidates), pool.sources, pool.empty, pool.overlap)
    return pool


def _shuffled(cands: list[Candidate], rng: random.Random) -> list[Candidate]:
    pool = sorted(cands, key=lambda c: c.item_id)
    rng.shuffle(pool)
    return pool


def random_sample(cands: list[Candidate], n: int, seed: int) -> Selection:
    return Selection([c.item_id for c in _shuffled(cands, random.Random(seed))[:n]], "random")


def strata_keys(c: Candidate) -> list[str]:
    keys = [f"category:{x}" for x in sorted(c.categories)]
    keys.append(f"tier:{c.tier}")
    if c.clean:
        keys.append("clean")
    keys.append(f"channel:{c.channel}")
    return keys


def largest_remainder(total: int, sizes: dict) -> dict:
    """Splits `total` over the keys in proportion to their sizes (never more than a size)."""
    whole = sum(sizes.values())
    total = min(total, whole)
    if total <= 0:
        return {}
    alloc = {k: total * v // whole for k, v in sizes.items()}
    rest = {k: total * v % whole for k, v in sizes.items()}
    for k in sorted(sizes, key=lambda k: (-rest[k], str(k)))[:total - sum(alloc.values())]:
        alloc[k] += 1
    return alloc


def stratified_sample(cands: list[Candidate], n: int, seed: int) -> Selection:
    """Coverage first: every prefilter category and triage tier gets up to MIN_PER_STRATUM items, clean
    channels at least CLEAN_SHARE of the batch, every channel one item (each pick prefers an item that
    also fills other strata still short). The rest is filled in proportion to the (channel, tier) cells
    of what is left. Deterministic for the same pool and seed; the final order is shuffled so that it
    says nothing about the strata."""
    rng = random.Random(seed)
    pool = _shuffled(cands, rng)
    keys = [strata_keys(c) for c in pool]
    members: dict[str, list[int]] = {}
    for i, ks in enumerate(keys):
        for k in ks:
            members.setdefault(k, []).append(i)
    cats = sorted(k for k in members if k.startswith("category:"))
    tiers = [f"tier:{t}" for t in TIERS if f"tier:{t}" in members]
    channels = sorted(k for k in members if k.startswith("channel:"))
    clean = ["clean"] if "clean" in members else []
    per = max(1, min(MIN_PER_STRATUM, n // (len(cats) + len(tiers) + 1)))
    want = {k: per for k in cats + tiers}
    want.update({k: max(per, round(n * CLEAN_SHARE)) for k in clean})
    want.update({k: 1 for k in channels})
    quotas = {k: min(q, len(members[k])) for k, q in want.items()}
    order = cats + tiers + clean + channels

    count: Counter = Counter()
    taken: list[int] = []
    used: set[int] = set()
    for k in order:
        while count[k] < quotas[k] and len(taken) < n:
            best, gain = None, -1
            for i in members[k]:
                if i in used:
                    continue
                g = sum(count[x] < quotas.get(x, 0) for x in keys[i])
                if g > gain:
                    best, gain = i, g
            if best is None:
                break
            used.add(best)
            taken.append(best)
            for x in keys[best]:
                count[x] += 1
    not_covered = [k for k in order if count[k] < quotas[k]]

    cells: dict[tuple[str, str], list[int]] = {}
    for i, c in enumerate(pool):
        if i not in used:
            cells.setdefault((c.channel, c.tier), []).append(i)
    for cell, k in largest_remainder(n - len(taken), {c: len(v) for c, v in cells.items()}).items():
        taken.extend(cells[cell][:k])
    ids = [pool[i].item_id for i in taken]
    rng.shuffle(ids)
    return Selection(ids, "stratified", quotas, not_covered)


def strata_counts(cands: list[Candidate], chosen: set[str]) -> dict:
    """pool / selected counts per stratum (aggregates only)."""
    out: dict = {"channel": {}, "tier": {}, "category": {}, "clean_channels": {"pool": 0, "selected": 0}}

    def bump(group: dict, key: str, picked: bool) -> None:
        row = group.setdefault(key, {"pool": 0, "selected": 0})
        row["pool"] += 1
        row["selected"] += picked

    for c in cands:
        picked = c.item_id in chosen
        bump(out["channel"], c.channel, picked)
        bump(out["tier"], c.tier, picked)
        for cat in sorted(c.categories) or [NONE]:
            bump(out["category"], cat, picked)
        if c.clean:
            out["clean_channels"]["pool"] += 1
            out["clean_channels"]["selected"] += picked
    out["channel"] = dict(sorted(out["channel"].items()))
    out["tier"] = {t: out["tier"][t] for t in TIERS if t in out["tier"]}
    out["category"] = dict(sorted(out["category"].items()))
    return out


# --- export ---------------------------------------------------------------------------------------

@dataclass
class MediaView:
    label: str
    kind: str  # image, video, note
    path: str | None = None  # relative to the batch folder
    note: str | None = None


@dataclass
class Entry:
    number: int
    item: CoreInput
    channel: str
    excerpt: str
    media: list[MediaView]


@dataclass
class Export:
    batch: str
    path: Path
    selected: int
    method: str
    seed: int
    pool: Pool
    media_files: int = 0
    media_bytes: int = 0
    videos_not_copied: int = 0
    not_covered: list[str] = field(default_factory=list)


@dataclass
class _Copied:
    files: dict[str, str] = field(default_factory=dict)  # sha256 -> path relative to the batch
    bytes: int = 0
    videos_not_copied: int = 0


def _missing_note(label: str, m: dict, meta: dict) -> str:
    name = meta.get("file_name")
    size = meta.get("size_text")
    reason = meta.get("reason")
    return (f"{label}{': ' + name if name else ''}{f' ({size})' if size else ''} — "
            f"{STATUS_LABELS.get(m['status'], m['status'])}{f' ({reason})' if reason else ''}")


def _copy_media(rows: list[dict], door_root: Path, target: Path, video_max_bytes: int,
                copied: _Copied) -> list[MediaView]:
    out = []
    for m in rows:
        meta = m.get("meta") or {}
        kind = meta.get("kind") or m["type"]
        label = KIND_LABELS.get(kind, kind)
        if m["status"] != "stored" or not m.get("local_path"):
            out.append(MediaView(label, "note", note=_missing_note(label, m, meta)))
            continue
        src = (door_root / m["local_path"]).resolve()
        ext = src.suffix.lower()
        if not src.is_relative_to(door_root) or not src.is_file():
            out.append(MediaView(label, "note", note=f"{label}: fayl door1_data da topilmadi"))
            continue
        if m["type"] == "image" and ext in IMAGE_EXT:
            view = "image"
        elif m["type"] == "video" and ext in VIDEO_EXT:
            size = src.stat().st_size
            if size > video_max_bytes:
                copied.videos_not_copied += 1
                out.append(MediaView(label, "note", note=(
                    f"{label} ({size / 1e6:.1f} MB) nusxalanmadi: {video_max_bytes / 1e6:g} MB dan katta; "
                    "muqovasi shu yerda, o'zini post havolasida ko'ring")))
                continue
            view = "video"
        else:
            out.append(MediaView(label, "note", note=f"{label}: {ext or m.get('mime') or '?'} fayli ko'rsatilmaydi"))
            continue
        # Named by the bytes actually copied: the door row's sha256 is not trusted as a file name.
        data = src.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        rel = copied.files.get(sha)
        if rel is None:
            rel = f"media/{sha}{ext}"
            (target / "media").mkdir(exist_ok=True)
            (target / rel).write_bytes(data)
            copied.files[sha] = rel
            copied.bytes += len(data)
        out.append(MediaView(label, view, path=rel))
    return out


def export_batch(settings: Settings, n: int = DEFAULT_N, seed: int = DEFAULT_SEED, batch: str | int | None = None,
                 *, stratify: bool = False, knowledge: Knowledge | None = None,
                 video_max_mb: float = VIDEO_MAX_MB, now: datetime | None = None) -> Export:
    """Creates the next free eval/batch_NNN/ (or `batch`); an existing batch is never touched."""
    if n < 1:
        raise EvalError("n must be at least 1")
    know = knowledge or load_knowledge(settings.knowledge_dir)
    name = batch_name(batch) if batch is not None else next_batch(settings.eval_dir)
    target = settings.eval_dir / name
    try:
        target.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise EvalError(f"{target} already exists; a batch is never overwritten (export a new one)") from None
    try:
        return _export(settings, know, target, n, seed, stratify, video_max_mb, now or utcnow())
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def _export(settings: Settings, know: Knowledge, target: Path, n: int, seed: int, stratify: bool,
            video_max_mb: float, now: datetime) -> Export:
    reader, kw = readers.door(GATE), settings.door_kwargs(GATE)
    pool = build_pool(settings, know, reader, kw)
    if not pool.candidates:
        raise EvalError("the door has no items with text or media to export")
    sel = (stratified_sample if stratify else random_sample)(pool.candidates, n, seed)
    items = {i.item_id: i for i in reader.load_items(sel.ids, **kw)}
    ids = [i for i in sel.ids if i in items]
    door_root = reader.data_root(kw.get("data_dir")).resolve()
    copied = _Copied()
    entries = []
    for number, item_id in enumerate(ids, start=1):
        item = items[item_id]
        media = _copy_media(reader.item_media(item_id, **kw), door_root, target, int(video_max_mb * 1e6), copied)
        entries.append(Entry(number, item, item.source.get("username") or "", excerpt(item.text or ""), media))

    with (target / "labels.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for e in entries:
            w.writerow([e.item.item_id, e.channel, e.item.url or "", e.excerpt] + [""] * (len(COLUMNS) - 4))
    token = hashlib.sha256("\n".join(ids).encode()).hexdigest()[:12]
    (target / "view.html").write_text(render_view(target.name, token, entries, know, now), encoding="utf-8")
    (target / "README.md").write_text(render_batch_readme(target.name, len(entries), sel.method, seed, know, now),
                                      encoding="utf-8")
    (target / ".gitignore").write_text("# copies of door media: door data never goes to git\nmedia/\n",
                                       encoding="utf-8")
    exp = Export(target.name, target, len(entries), sel.method, seed, pool, len(copied.files), copied.bytes,
                 copied.videos_not_copied, sel.not_covered)
    selection = {
        "batch": target.name, "created_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "method": sel.method, "seed": seed, "n_requested": n, "n_selected": len(entries),
        "rules_version": know.version,
        "door": {"channels": pool.sources, "items": pool.door_items},
        "excluded": {"empty": pool.empty, "rule_example_overlap": pool.overlap},
        "pool": len(pool.candidates),
        "quotas": sel.quotas, "not_covered": sel.not_covered,
        "strata": strata_counts(pool.candidates, set(ids)),
        "media": {"files": exp.media_files, "bytes": exp.media_bytes, "videos_not_copied": exp.videos_not_copied,
                  "video_max_mb": video_max_mb},
    }
    (target / "selection.json").write_text(json.dumps(selection, ensure_ascii=False, indent=2) + "\n",
                                           encoding="utf-8")
    log.info("eval batch %s: %d items, %d media files (%.1f MB)", target.name, len(entries), exp.media_files,
             exp.media_bytes / 1e6)
    return exp


# --- view.html and README.md ----------------------------------------------------------------------

def h(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _https(url: str | None) -> bool:
    return bool(url) and re.fullmatch(r"https://[^\s<>\"'()]+", url) is not None


def _when(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if dt else "-"


def _rules_of(know: Knowledge, code: str) -> list:
    return sorted((r for r in know.rules.values() if r.category == code and r.enabled), key=lambda r: r.id)


def _legend_html(know: Knowledge) -> str:
    parts = ["<dl>"]
    for code in sorted(know.categories):
        parts.append(f"<dt><code>{h(code)}</code> — {h(know.categories[code].title)}</dt>")
        parts.extend(f"<dd><code>{h(r.id)}</code> — {h(r.title)}</dd>" for r in _rules_of(know, code))
    parts.append(f"<dt><code>{OTHER}</code> — reklama, lekin yuqoridagi toifalarning hech biriga tushmaydi</dt>")
    parts.append(f"<dt><code>{NONE}</code> — reklama emas</dt></dl>")
    return "".join(parts)


def _extras_html(item: CoreInput) -> str:
    ex = item.extras
    out = []
    if ex.get("forwarded_from"):
        out.append(f'<div class="extra">Forward: {h(ex["forwarded_from"])}</div>')
    for b in ex.get("buttons") or []:
        b = b or {}
        url = f" — {h(b.get('url'))}" if b.get("url") else ""
        out.append(f'<div class="extra">Tugma: {h(b.get("text"))}{url}</div>')
    lp = ex.get("link_preview") or {}
    if lp:
        fields = " — ".join(h(lp.get(k)) for k in ("site_name", "title", "description", "url") if lp.get(k))
        out.append(f'<div class="extra">Havola ko\'rinishi: {fields}</div>')
    poll = ex.get("poll") or {}
    if poll:
        opts = "; ".join(h((o or {}).get("text")) for o in poll.get("options") or [])
        out.append(f'<div class="extra">So\'rovnoma: {h(poll.get("question"))} — {opts}</div>')
    return "".join(out)


def _media_html(media: list[MediaView]) -> str:
    if not media:
        return ""
    out = ['<div class="media">']
    for m in media:
        if m.kind == "image":
            out.append(f'<figure><img src="{h(m.path)}" alt="{h(m.label)}" loading="lazy">'
                       f'<figcaption>{h(m.label)}</figcaption></figure>')
        elif m.kind == "video":
            out.append(f'<figure><video src="{h(m.path)}" controls preload="metadata"></video>'
                       f'<figcaption>{h(m.label)}</figcaption></figure>')
        else:
            out.append(f'<div class="note">{h(m.note)}</div>')
    out.append("</div>")
    return "".join(out)


AD_CHOICES = [("yes", "ha"), ("no", "yo'q")]
VIOLATION_CHOICES = [("yes", "ha"), ("no", "yo'q"), ("unsure", "aniq emas")]


def _radios(number: int, group: str, field_name: str, choices: list[tuple[str, str]]) -> str:
    return " ".join(f'<label><input type="radio" name="{group}{number}" data-field="{field_name}" value="{value}"> '
                    f'{h(text)}</label>' for value, text in choices)


def _form_html(number: int, codes: list[str]) -> str:
    options = "".join(f'<option value="{h(c)}">{h(c)}</option>' for c in codes)
    return ('<form class="gold" onsubmit="return false">'
            f'<span>Reklama: {_radios(number, "ad", "gold_is_ad", AD_CHOICES)}</span>'
            f'<label>Toifa: <select data-field="gold_category"><option value=""></option>{options}</select></label>'
            f'<span>Buzilish: {_radios(number, "vio", "gold_violation", VIOLATION_CHOICES)}</span>'
            '<label>Qoidalar: <input type="text" data-field="gold_rule_ids" list="rule-ids" '
            'placeholder="GAMBLING_01;FINANCE_02"></label>'
            '<label>Izoh: <input type="text" data-field="notes"></label>'
            '</form>')


def _item_html(e: Entry, codes: list[str]) -> str:
    it = e.item
    title = it.source.get("title")
    channel = f"@{h(e.channel)}" + (f" ({h(title)})" if title and title != e.channel else "")
    link = (f'<a href="{h(it.url)}" target="_blank" rel="noopener noreferrer">{h(it.url)}</a>' if _https(it.url)
            else h(it.url or "-"))
    text = normalize(it.text or "").strip()
    body = f'<div class="text">{h(text)}</div>' if text else '<div class="note">(matn yo\'q)</div>'
    return (f'<section class="item" id="n{e.number}" data-item-id="{h(it.item_id)}" data-channel="{h(e.channel)}" '
            f'data-post-url="{h(it.url or "")}" data-excerpt="{h(e.excerpt)}">'
            f'<div class="meta"><b>#{e.number}</b> · {channel} · {h(_when(it.posted_at))} · {link}</div>'
            f'<div class="meta">item_id <code>{h(it.item_id)}</code></div>'
            f'{body}{_extras_html(it)}{_media_html(e.media)}{_form_html(e.number, codes)}</section>')


VIEW_CSS = """
body { font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f3f4f6;
       color: #1f2430; }
main { max-width: 940px; margin: 0 auto; padding: 0 16px 48px; }
h1 { font-size: 22px; margin: 20px 0 4px; }
.lead { color: #4a5160; margin: 0 0 12px; }
.bar { position: sticky; top: 0; z-index: 2; background: #fff; border-bottom: 1px solid #d5d9e0;
       padding: 8px 16px; display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; }
.bar button { font: inherit; padding: 4px 12px; cursor: pointer; }
details.legend { background: #fff; border: 1px solid #d5d9e0; border-radius: 6px; padding: 8px 14px; }
details.legend dd { margin-left: 20px; }
.item { background: #fff; border: 1px solid #d5d9e0; border-left: 5px solid #c4c9d2; border-radius: 6px;
        margin: 16px 0; padding: 10px 16px; }
.item.labelled { border-left-color: #2e7d32; }
.meta { color: #59606e; font-size: 13px; overflow-wrap: anywhere; }
.text { white-space: pre-wrap; overflow-wrap: anywhere; margin: 8px 0; }
.extra { background: #f6f7f9; border-radius: 4px; padding: 4px 8px; margin: 6px 0; font-size: 14px;
         overflow-wrap: anywhere; }
.media { display: flex; flex-wrap: wrap; gap: 10px; margin: 8px 0; align-items: flex-start; }
.media figure { margin: 0; }
.media img, .media video { display: block; max-width: 100%; max-height: 420px; border-radius: 4px; }
figcaption, .note { font-size: 12px; color: #59606e; }
form.gold { display: flex; flex-wrap: wrap; gap: 6px 18px; align-items: center; margin-top: 10px; padding-top: 8px;
            border-top: 1px dashed #d5d9e0; font-size: 14px; }
form.gold input[type=text] { font: inherit; padding: 2px 6px; width: 190px; }
code { font-size: 12px; }
"""

# The form reads and writes only the page and the browser's localStorage: nothing is sent anywhere.
VIEW_JS = r"""
(function () {
  "use strict";
  var root = document.getElementById("eval");
  var KEY = "yadro-eval:" + root.getAttribute("data-batch") + ":" + root.getAttribute("data-token");
  var COLS = ["item_id", "channel", "post_url", "text_excerpt", "gold_is_ad", "gold_category", "gold_violation",
              "gold_rule_ids", "labeler", "notes"];
  var RADIOS = ["gold_is_ad", "gold_violation"];
  var FIELDS = ["gold_category", "gold_rule_ids", "notes"];
  var items = Array.prototype.slice.call(document.querySelectorAll("section.item"));
  var labeler = document.getElementById("labeler");
  var progress = document.getElementById("progress");
  var state = {};
  try { state = JSON.parse(window.localStorage.getItem(KEY)) || {}; } catch (e) { state = {}; }
  if (!state.items) { state.items = {}; }

  function save() {
    try { window.localStorage.setItem(KEY, JSON.stringify(state)); } catch (e) { /* storage unavailable */ }
  }
  function ruleIds(value) {
    return (value || "").toUpperCase().split(/[\s;,]+/).filter(function (x) { return x; }).join(";");
  }
  function values(el) {
    var form = el.querySelector("form.gold"), out = {};
    RADIOS.forEach(function (k) {
      var checked = form.querySelector('[data-field="' + k + '"]:checked');
      out[k] = checked ? checked.value : "";
    });
    FIELDS.forEach(function (k) { out[k] = form.querySelector('[data-field="' + k + '"]').value.trim(); });
    out.gold_rule_ids = ruleIds(out.gold_rule_ids);
    return out;
  }
  function restore(el) {
    var saved = state.items[el.getAttribute("data-item-id")];
    if (!saved) { return; }
    var form = el.querySelector("form.gold");
    RADIOS.forEach(function (k) {
      Array.prototype.forEach.call(form.querySelectorAll('[data-field="' + k + '"]'), function (r) {
        r.checked = (r.value === saved[k]);
      });
    });
    FIELDS.forEach(function (k) {
      if (typeof saved[k] === "string") { form.querySelector('[data-field="' + k + '"]').value = saved[k]; }
    });
  }
  function labelled(v) { return v.gold_is_ad !== "" || v.gold_violation !== ""; }
  function update() {
    var done = 0;
    items.forEach(function (el) {
      var v = values(el);
      state.items[el.getAttribute("data-item-id")] = v;
      if (labelled(v)) { done += 1; }
      el.classList.toggle("labelled", labelled(v));
    });
    state.labeler = labeler.value.trim();
    progress.textContent = done + " / " + items.length;
    save();
  }
  function cell(value) {
    var s = value == null ? "" : String(value);
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }
  function csv() {
    var lines = [COLS.join(",")];
    items.forEach(function (el) {
      var v = values(el);
      var row = [el.getAttribute("data-item-id"), el.getAttribute("data-channel"), el.getAttribute("data-post-url"),
                 el.getAttribute("data-excerpt"), v.gold_is_ad, v.gold_category, v.gold_violation, v.gold_rule_ids,
                 labelled(v) ? labeler.value.trim() : "", v.notes];
      lines.push(row.map(cell).join(","));
    });
    return lines.join("\r\n") + "\r\n";
  }
  document.getElementById("download").addEventListener("click", function () {
    update();
    var a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([csv()], {type: "text/csv;charset=utf-8"}));
    a.download = "labels.csv";
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  });
  items.forEach(restore);
  labeler.value = state.labeler || "";
  document.addEventListener("input", update);
  document.addEventListener("change", update);
  update();
})();
"""


def render_view(batch: str, token: str, entries: list[Entry], know: Knowledge, now: datetime) -> str:
    codes = sorted(know.categories) + [OTHER, NONE]
    rule_options = "".join(f'<option value="{h(r.id)}">{h(r.title)}</option>'
                           for r in sorted(know.rules.values(), key=lambda r: r.id) if r.enabled)
    body = "".join(_item_html(e, codes) for e in entries)
    return (
        '<!doctype html>\n<html lang="uz"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>Baholash: {h(batch)}</title><style>{VIEW_CSS}</style></head><body>'
        '<div class="bar"><label>Yorliqchi: <input type="text" id="labeler" placeholder="ismingiz"></label>'
        '<span>Belgilandi: <b id="progress">0</b></span>'
        '<button type="button" id="download">labels.csv ni yuklab olish</button></div>'
        f'<main id="eval" data-batch="{h(batch)}" data-token="{h(token)}">'
        f'<h1>Baholash partiyasi {h(batch)}</h1>'
        f'<p class="lead">{len(entries)} ta post · yaratildi {h(_when(now))} · Ko\'r-ko\'rona yorliqlash: bu sahifada '
        'model bashorati yo\'q. Postlar tartibi labels.csv qatorlari bilan bir xil.</p>'
        '<noscript><p class="lead">Forma JavaScript bilan ishlaydi; u o\'chirilgan bo\'lsa labels.csv ni '
        'to\'g\'ridan-to\'g\'ri to\'ldiring.</p></noscript>'
        '<details class="legend"><summary>Yorliqlash qoidalari, toifalar va qoidalar ro\'yxati</summary>'
        '<p><b>Reklama</b>: post reklamami (ha / yo\'q). <b>Toifa</b>: bitta kod; reklama bo\'lib hech bir toifaga '
        f'tushmasa {OTHER}, reklama bo\'lmasa {NONE}. <b>Buzilish</b>: qoidabuzarlik bor / yo\'q / aniq emas. '
        '<b>Qoidalar</b>: buzilgan qoidalar kodlari, ";" bilan. "labels.csv ni yuklab olish" tugmasi to\'ldirilgan '
        'jadvalni beradi: uni shu papkadagi labels.csv o\'rniga qo\'ying. Belgilar shu brauzerda saqlanadi.</p>'
        f'{_legend_html(know)}</details>'
        f'<datalist id="rule-ids">{rule_options}</datalist>'
        f'{body}</main><script>{VIEW_JS}</script></body></html>\n'
    )


def render_batch_readme(batch: str, count: int, method: str, seed: int, know: Knowledge, now: datetime) -> str:
    num = batch.split("_", 1)[1]
    how = ("tabaqalashtirilgan: kanal, triage darajasi, prefilter toifasi + toza kanallar" if method == "stratified"
           else "oddiy tasodifiy")
    lines = [
        f"# Baholash partiyasi: {batch}",
        "",
        f"Yaratildi: {_when(now)}. Postlar: {count} (tanlov: {how}; seed {seed}).",
        "",
        "**Ko'r-ko'rona yorliqlash.** Bu papkadagi fayllarda model bashorati yo'q: reklama, xavf va toifa",
        "xulosalari, triage darajasi va prefilter signallari post bo'yicha yozilmagan. Yorliq qo'yib",
        "bo'lguncha admin paneldagi yoki `python -m yadro analyze` natijalariga qaramang.",
        "",
        "## Fayllar",
        "",
        "- `view.html` — har bir postning matni, tugmalari, havola ko'rinishi va media'si (internetsiz ochiladi).",
        "  Har post ostidagi forma bilan yorliq qo'yish mumkin; \"labels.csv ni yuklab olish\" tugmasi to'ldirilgan",
        "  jadvalni beradi — uni shu papkadagi `labels.csv` o'rniga qo'ying. Belgilar shu brauzerda saqlanadi.",
        "- `labels.csv` — yorliqlar jadvali (UTF-8, vergul bilan ajratilgan). Qatorlar tartibi `view.html` dagi",
        "  raqamlar bilan bir xil.",
        "- `media/` — `view.html` dagi rasm va videolar (door ma'lumoti nusxasi, git'ga kirmaydi).",
        "- `selection.json` — tanlov statistikasi: qatlamlar bo'yicha sonlar (post bo'yicha emas).",
        "",
        "## Ustunlar",
        "",
        "| ustun | qiymat |",
        "|---|---|",
        "| `gold_is_ad` | `yes` — post reklama; `no` — reklama emas |",
        f"| `gold_category` | bitta toifa kodi (pastda); reklama, lekin hech bir toifaga tushmasa `{OTHER}`; "
        f"reklama bo'lmasa `{NONE}` |",
        "| `gold_violation` | `yes` — qoidabuzarlik bor; `no` — yo'q; `unsure` — aniq emas (metrikalarga kirmaydi) |",
        "| `gold_rule_ids` | buzilgan qoidalar, `;` bilan: `GAMBLING_01;LANGUAGE_CURRENCY_01` "
        "(`gold_violation` = `yes` bo'lsa) |",
        "| `labeler` | yorliq qo'ygan odam |",
        "| `notes` | izoh (ixtiyoriy) |",
        "",
        "`item_id`, `channel`, `post_url`, `text_excerpt` ustunlarini o'zgartirmang.",
        "",
        "## Toifalar va qoidalar (bilim bazasidan)",
        "",
    ]
    for code in sorted(know.categories):
        lines.append(f"- `{code}` — {know.categories[code].title}")
        lines.extend(f"  - `{r.id}` — {r.title}" for r in _rules_of(know, code))
    lines += [
        f"- `{OTHER}` — reklama, lekin yuqoridagi toifalarning hech biriga tushmaydi",
        f"- `{NONE}` — reklama emas",
        "",
        "## Keyin",
        "",
        "```bash",
        f"python -m yadro eval --batch {num}                              # report.md",
        f"python -m yadro eval --batch {num} --run-missing --max-cost 1   # tahlili yo'q yorliqli postlarni ham",
        "```",
        "",
        "`report.md` (shu papkaga yoziladi) da model natijalari va xato misollari bor: uni yorliq qo'yib",
        "bo'lgandan keyin oching.",
        "",
    ]
    return "\n".join(lines)


# --- gold labels ----------------------------------------------------------------------------------

@dataclass
class Gold:
    row: int  # data row number in labels.csv (1 = first post)
    item_id: str
    channel: str
    post_url: str
    excerpt: str
    is_ad: bool | None = None
    category: str | None = None
    violation: str | None = None  # yes, no, unsure
    rule_ids: list[str] = field(default_factory=list)
    labeler: str = ""
    notes: str = ""

    @property
    def labelled(self) -> bool:
        return self.is_ad is not None or self.violation is not None

    def violation_categories(self, know: Knowledge) -> set[str]:
        """Categories of the gold rule ids; without rule ids, the gold category when it is a real one."""
        cats = {know.rules[r].category for r in self.rule_ids if r in know.rules}
        if not cats and self.category in know.categories:
            cats.add(self.category)
        return cats


def _answer(value: str) -> str | None:
    v = value.strip().lower()
    if not v:
        return None
    for key in (v, canon_text(v)):
        if key in YES:
            return "yes"
        if key in NO:
            return "no"
        if key in UNSURE:
            return "unsure"
    raise ValueError(value)


def parse_labels(path: Path, know: Knowledge) -> tuple[list[Gold], list[str]]:
    """Gold rows of labels.csv and the problems found in them (unknown codes, unreadable answers)."""
    rows = read_rows(path)
    if rows and "item_id" not in rows[0]:
        raise EvalError(f"{path}: no item_id column (expected columns: {', '.join(COLUMNS)})")
    golds: list[Gold] = []
    problems: list[str] = []
    seen: dict[str, int] = {}
    for n, row in enumerate(rows, start=1):
        item_id = row.get("item_id", "")
        if not item_id:
            problems.append(f"{n}-qator: item_id bo'sh, qator o'tkazildi")
            continue
        if item_id in seen:
            problems.append(f"{n}-qator: item_id {seen[item_id]}-qatorda ham bor, oxirgisi olindi")
            golds = [g for g in golds if g.item_id != item_id]
        seen[item_id] = n
        g = Gold(n, item_id, row.get("channel", ""), row.get("post_url", ""), row.get("text_excerpt", ""),
                 labeler=row.get("labeler", ""), notes=row.get("notes", ""))
        raw = row.get("gold_is_ad", "")
        try:
            ad = _answer(raw)
            if ad == "unsure":
                raise ValueError(raw)
            g.is_ad = None if ad is None else ad == "yes"
        except ValueError:
            problems.append(f"{n}-qator: gold_is_ad {raw!r} tushunilmadi (yes yoki no)")
        raw = row.get("gold_violation", "")
        try:
            g.violation = _answer(raw)
        except ValueError:
            problems.append(f"{n}-qator: gold_violation {raw!r} tushunilmadi (yes, no yoki unsure)")
        cat = row.get("gold_category", "").upper()
        if cat in know.categories or cat in (OTHER, NONE):
            g.category = cat
        elif cat:
            problems.append(f"{n}-qator: gold_category {cat!r} bilim bazasida yo'q")
        for rid in dict.fromkeys(x.upper() for x in re.split(r"[;,\s]+", row.get("gold_rule_ids", "")) if x):
            if rid in know.rules:
                g.rule_ids.append(rid)
            else:
                problems.append(f"{n}-qator: gold_rule_ids da noma'lum qoida {rid!r}")
        if g.rule_ids and g.violation != "yes":
            problems.append(f"{n}-qator: gold_rule_ids to'ldirilgan, lekin gold_violation yes emas")
        if g.violation == "yes" and g.is_ad is False:
            problems.append(f"{n}-qator: gold_violation yes, lekin gold_is_ad no")
        golds.append(g)
    return golds, problems


# --- predictions ----------------------------------------------------------------------------------

CURRENT = table("current_analyses", column("id"), column("gate"), column("item_id"))


@dataclass
class PredViolation:
    rule_id: str
    category: str
    verified: bool
    counted: bool  # verified quote and a severity that counts in the risk score
    quote: str


@dataclass
class Pred:
    analysis_id: int
    source: str  # current, eval
    is_ad: bool | None
    ad_confidence: float | None
    risk_level: str | None
    tier: str | None
    control: bool
    cost_usd: float
    duration_ms: int | None
    rules_version: str | None
    violations: list[PredViolation]

    @property
    def ad(self) -> bool:
        return self.is_ad is True

    def categories(self) -> set[str]:
        return {v.category for v in self.violations if v.counted}


def _chunks(ids: list, size: int = 500):
    for n in range(0, len(ids), size):
        yield ids[n:n + size]


def load_predictions(session_factory: sessionmaker, ids: list[str], weights: dict[str, float]) -> dict[str, Pred]:
    """item_id -> its current analysis or, when it has none, its latest done eval analysis."""
    source: dict[int, str] = {}
    found: set[str] = set()
    with session_factory() as s:
        for part in _chunks(list(ids)):
            for aid, item_id in s.execute(select(CURRENT.c.id, CURRENT.c.item_id)
                                          .where(CURRENT.c.gate == GATE, CURRENT.c.item_id.in_(part))):
                source[aid] = "current"
                found.add(item_id)
        for part in _chunks([i for i in ids if i not in found]):
            for (aid,) in s.execute(select(func.max(Analysis.id))
                                    .where(Analysis.gate == GATE, Analysis.status == "done",
                                           Analysis.trigger == "eval", Analysis.item_id.in_(part))
                                    .group_by(Analysis.item_id)):
                source[aid] = "eval"
        out: dict[str, Pred] = {}
        for part in _chunks(list(source)):
            for a in s.scalars(select(Analysis).where(Analysis.id.in_(part))
                               .options(selectinload(Analysis.violations))):
                out[a.item_id] = Pred(
                    analysis_id=a.id, source=source[a.id], is_ad=a.is_ad, ad_confidence=a.ad_confidence,
                    risk_level=a.risk_level, tier=a.triage_tier, control=bool(a.triage_control),
                    cost_usd=float(a.cost_usd or 0.0), duration_ms=a.duration_ms, rules_version=a.rules_version,
                    violations=[PredViolation(v.rule_id, v.category, bool(v.verified_evidence),
                                              bool(v.verified_evidence) and weights.get(v.severity, 0) > 0,
                                              v.evidence_quote or "")
                                for v in a.violations])
    return out


# --- metrics --------------------------------------------------------------------------------------

@dataclass
class Confusion:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def add(self, gold: bool, pred: bool) -> None:
        if gold and pred:
            self.tp += 1
        elif pred:
            self.fp += 1
        elif gold:
            self.fn += 1
        else:
            self.tn += 1

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None

    @property
    def f1(self) -> float | None:
        p, r = self.precision, self.recall
        if p is None or r is None:
            return None
        return 2 * p * r / (p + r) if p + r else 0.0

    def to_json(self) -> dict:
        return {"tp": self.tp, "fp": self.fp, "fn": self.fn, "tn": self.tn, "precision": self.precision,
                "recall": self.recall, "f1": self.f1}


@dataclass
class Example:
    gold: Gold
    detail: str


@dataclass
class CostRow:
    label: str
    n: int
    avg_cost: float | None
    avg_ms: float | None
    p50_ms: float | None
    p90_ms: float | None


@dataclass
class Metrics:
    rows: int = 0
    labelled: int = 0
    with_pred: dict[str, int] = field(default_factory=dict)  # current / eval
    without_pred: int = 0
    violation_answers: dict[str, int] = field(default_factory=dict)
    is_ad_n: int = 0
    is_ad: Confusion = field(default_factory=Confusion)
    violations_n: int = 0
    any_violation: Confusion = field(default_factory=Confusion)
    per_category: dict[str, Confusion] = field(default_factory=dict)
    yes_uncategorized: int = 0  # gold "yes" without rule ids or category: only in the any-violation row
    quotes_batch: tuple[int, int] = (0, 0)  # verified, all
    quotes_all: tuple[int, int] = (0, 0)
    min_conf: float = 0.5
    control_all: tuple[int, int] = (0, 0)  # ads or risky, control-sample analyses
    skip_labelled: int = 0
    skip_gold_ad: int = 0
    skip_gold_violation: int = 0
    costs: list[CostRow] = field(default_factory=list)
    rules_versions: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[Example]] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "rows": self.rows, "labelled": self.labelled, "with_prediction": self.with_pred,
            "labelled_without_prediction": self.without_pred, "gold_violation": self.violation_answers,
            "is_ad": {"n": self.is_ad_n, **self.is_ad.to_json()},
            "violation_any": {"n": self.violations_n, **self.any_violation.to_json()},
            "violation_by_category": {k: v.to_json() for k, v in self.per_category.items()},
            "violation_yes_uncategorized": self.yes_uncategorized,
            "verified_quotes_batch": {"verified": self.quotes_batch[0], "total": self.quotes_batch[1]},
            "verified_quotes_all_current": {"verified": self.quotes_all[0], "total": self.quotes_all[1]},
            "triage_control_all_current": {"ads_or_risky": self.control_all[0], "total": self.control_all[1]},
            "triage_skip_labelled": {"skip": self.skip_labelled, "gold_ad": self.skip_gold_ad,
                                     "gold_violation": self.skip_gold_violation},
            "cost_latency": [asdict(c) for c in self.costs],
            "rules_versions": self.rules_versions,
        }


def _percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered), max(1, math.ceil(q * len(ordered)))) - 1]


def _cost_row(label: str, rows: list[tuple[float, int | None]]) -> CostRow:
    ms = [float(d) for _, d in rows if d is not None]
    return CostRow(label, len(rows), sum(c for c, _ in rows) / len(rows) if rows else None,
                   sum(ms) / len(ms) if ms else None, _percentile(ms, 0.5), _percentile(ms, 0.9))


def _global_stats(session_factory: sessionmaker, min_conf: float) -> tuple[tuple[int, int], tuple[int, int], CostRow]:
    """Over every current analysis outside out_of_scope sources (as `stats` counts them)."""
    current = select(CURRENT.c.id).where(CURRENT.c.gate == GATE)
    where = (Analysis.id.in_(current), func.coalesce(Analysis.scope, "") != "out_of_scope")
    with session_factory() as s:
        ctrl = s.execute(select(Analysis.is_ad, Analysis.ad_confidence, Analysis.risk_level)
                         .where(*where, Analysis.triage_control.is_(True))).all()
        quotes = s.execute(select(func.count(Violation.id),
                                  func.coalesce(func.sum(case((Violation.verified_evidence.is_(True), 1), else_=0)), 0))
                           .select_from(Violation).join(Analysis, Violation.analysis_id == Analysis.id)
                           .where(*where)).one()
        costs = s.execute(select(Analysis.cost_usd, Analysis.duration_ms).where(*where)).all()
    missed = sum(1 for is_ad, conf, level in ctrl if (is_ad and (conf or 0) >= min_conf) or (level or "none") != "none")
    return ((missed, len(ctrl)), (int(quotes[1]), int(quotes[0])),
            _cost_row("Barcha joriy tahlillar (out_of_scope'siz)", [(float(c or 0), d) for c, d in costs]))


def compute(golds: list[Gold], preds: dict[str, Pred], know: Knowledge, session_factory: sessionmaker,
            min_conf: float) -> Metrics:
    m = Metrics(rows=len(golds), min_conf=min_conf)
    labelled = [g for g in golds if g.labelled]
    m.labelled = len(labelled)
    m.with_pred = dict(Counter(preds[g.item_id].source for g in labelled if g.item_id in preds))
    m.without_pred = sum(1 for g in labelled if g.item_id not in preds)
    m.violation_answers = {k: sum(g.violation == k for g in labelled) for k in ("yes", "no", "unsure")}
    m.per_category = {c: Confusion() for c in sorted(know.categories)}
    m.examples = {k: [] for k in ("ad_fp", "ad_fn", "violation_fp", "violation_fn", "triage_skip")}

    def example(kind: str, g: Gold, detail: str) -> None:
        if len(m.examples[kind]) < EXAMPLES:
            m.examples[kind].append(Example(g, detail))

    for g in labelled:
        p = preds.get(g.item_id)
        if p is None:
            continue
        if g.is_ad is not None:
            m.is_ad_n += 1
            m.is_ad.add(g.is_ad, p.ad)
            if p.ad and not g.is_ad:
                example("ad_fp", g, f"model: reklama{_conf(p)}; gold: reklama emas")
            elif g.is_ad and not p.ad:
                example("ad_fn", g, f"model: {_model_ad(p)}; gold: reklama")
        if g.violation in ("yes", "no"):
            m.violations_n += 1
            gold_cats = g.violation_categories(know) if g.violation == "yes" else set()
            pred_cats = p.categories()
            m.any_violation.add(g.violation == "yes", bool(pred_cats))
            uncategorized = g.violation == "yes" and not gold_cats
            if uncategorized:
                m.yes_uncategorized += 1
            else:
                for code in sorted(gold_cats | pred_cats):
                    m.per_category.setdefault(code, Confusion()).add(code in gold_cats, code in pred_cats)
            detail = f"model: {_model_violations(p)}; gold: {_gold_violation(g)}"
            if pred_cats - gold_cats and not uncategorized:
                example("violation_fp", g, detail)
            if gold_cats - pred_cats or (g.violation == "yes" and not pred_cats):
                example("violation_fn", g, detail)
        if p.tier == "skip":
            m.skip_labelled += 1
            m.skip_gold_ad += g.is_ad is True
            m.skip_gold_violation += g.violation == "yes"
            if g.is_ad:
                example("triage_skip", g, "triage: skip" + (" (nazorat namunasi)" if p.control else "")
                        + f"; model: {_model_ad(p)}; gold: reklama"
                        + (f", {_gold_violation(g)}" if g.violation == "yes" else ""))

    analysed = [preds[g.item_id] for g in golds if g.item_id in preds]
    batch_violations = [v for p in analysed for v in p.violations]
    m.quotes_batch = (sum(v.verified for v in batch_violations), len(batch_violations))
    m.control_all, m.quotes_all, all_costs = _global_stats(session_factory, min_conf)
    m.costs = [_cost_row("Partiya postlari (tahlili bor)", [(p.cost_usd, p.duration_ms) for p in analysed])]
    for tier in TIERS[::-1]:
        rows = [(p.cost_usd, p.duration_ms) for p in analysed if p.tier == tier]
        if rows:
            m.costs.append(_cost_row(f"— triage {tier}", rows))
    m.costs.append(all_costs)
    m.rules_versions = dict(Counter(p.rules_version or "-" for p in analysed).most_common())
    return m


def _conf(p: Pred) -> str:
    return f" ({p.ad_confidence:.2f})" if p.ad_confidence is not None else ""


def _model_ad(p: Pred) -> str:
    if p.is_ad is None:
        return "model chaqirilmagan (triage skip)" if p.tier == "skip" else "aniqlanmagan"
    return ("reklama" if p.is_ad else "reklama emas") + _conf(p)


def _model_violations(p: Pred) -> str:
    counted = [v for v in p.violations if v.counted]
    if not counted:
        return "buzilish yo'q"
    return "; ".join(f"{v.rule_id} \"{v.quote[:80]}\"" for v in counted)


def _gold_violation(g: Gold) -> str:
    if g.violation != "yes":
        return "buzilish yo'q"
    return "buzilish " + (", ".join(g.rule_ids) or g.category or "(toifasiz)")


# --- report ---------------------------------------------------------------------------------------

_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>|#~])")


def md(text) -> str:
    return _MD_SPECIAL.sub(r"\\\1", " ".join(str(text or "").split()))


def _ratio(num: int, den: int) -> str:
    return f"{num / den:.2f} ({num}/{den})" if den else "—"


def _share(num: int, den: int) -> str:
    return f"{num}/{den} ({num / den:.0%})" if den else "—"


def _usd(value: float | None) -> str:
    return "—" if value is None else f"${value:.5f}"


def _sec(ms: float | None) -> str:
    return "—" if ms is None else f"{ms / 1000:.1f} s"


def _post_link(g: Gold) -> str:
    label = md(f"@{g.channel}" if g.channel else g.item_id[:8])
    return f"[{label}]({g.post_url})" if _https(g.post_url) else label


def _example_lines(examples: list[Example]) -> list[str]:
    if not examples:
        return ["—"]
    out = []
    for n, e in enumerate(examples, start=1):
        text = e.gold.excerpt[1:] if e.gold.excerpt.startswith("'") else e.gold.excerpt
        short = text[:EXAMPLE_CHARS].rstrip() + ("…" if len(text) > EXAMPLE_CHARS else "")
        line = (f"{n}. {_post_link(e.gold)} `{e.gold.item_id[:8]}` (labels.csv, {e.gold.row}-qator) — "
                f"«{md(short)}» — {md(e.detail)}")
        if e.gold.notes:
            line += f". Izoh: {md(e.gold.notes)}"
        out.append(line)
    return out


@dataclass
class Report:
    batch: str
    path: Path
    metrics: Metrics
    problems: list[str]
    eval_run_id: int | None


def run_report(settings: Settings, session_factory: sessionmaker, batch: str | int, *,
               knowledge: Knowledge | None = None, eval_run_id: int | None = None,
               now: datetime | None = None) -> Report:
    """Writes eval/batch_NNN/report.md (replacing an older report) and, when there are labels, records
    the numbers in eval_runs (filling `eval_run_id` when given)."""
    folder = batch_dir(settings, batch)
    know = knowledge or load_knowledge(settings.knowledge_dir)
    now = now or utcnow()
    labels = folder / "labels.csv"
    golds, problems = parse_labels(labels, know)
    sha = hashlib.sha256(labels.read_bytes()).hexdigest()
    preds = load_predictions(session_factory, [g.item_id for g in golds], settings.scoring.weights)
    metrics = compute(golds, preds, know, session_factory, settings.gating.min_ad_confidence)
    if metrics.labelled:
        eval_run_id = _record(session_factory, folder.name, sha, metrics, know, settings, now, eval_run_id)
        text = render_report(folder.name, metrics, problems, know, _selection(folder), sha, now, eval_run_id)
    else:
        text = render_unlabelled(folder.name, metrics, problems, sha, now)
    path = folder / "report.md"
    path.write_text(text, encoding="utf-8")
    return Report(folder.name, path, metrics, problems, eval_run_id)


def _selection(folder: Path) -> dict:
    try:
        return json.loads((folder / "selection.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def start_eval_run(session_factory: sessionmaker, batch: str, settings: Settings, know: Knowledge,
                   labels_sha256: str | None = None) -> int:
    with session_factory.begin() as s:
        run = EvalRun(split=batch, labels_sha256=labels_sha256, rules_version=know.version,
                      pipeline_version=f"{PIPELINE_VERSION}-{prompt_version()}",
                      models={k: v.model for k, v in settings.llm.stages.items()})
        s.add(run)
        s.flush()
        return run.id


def _record(session_factory: sessionmaker, batch: str, sha: str, metrics: Metrics, know: Knowledge,
            settings: Settings, now: datetime, eval_run_id: int | None) -> int:
    if eval_run_id is None:
        eval_run_id = start_eval_run(session_factory, batch, settings, know, sha)
    with session_factory.begin() as s:
        run = s.get(EvalRun, eval_run_id)
        run.finished_at = now
        run.labels_sha256 = sha
        run.n_items = metrics.labelled
        run.metrics = metrics.to_json()
        run.report_path = f"{batch}/report.md"
    return eval_run_id


def _problem_lines(problems: list[str]) -> list[str]:
    if not problems:
        return []
    return ["## Yorliqlardagi muammolar", ""] + [f"- {md(p)}" for p in problems] + [""]


def render_unlabelled(batch: str, m: Metrics, problems: list[str], sha: str, now: datetime) -> str:
    num = batch.split("_", 1)[1]
    lines = [
        f"# Baholash hisoboti: {batch}",
        "",
        f"Yaratildi: {_when(now)} · labels.csv sha256 `{sha[:12]}`",
        "",
        f"**Hali yorliq qo'yilmagan** (0 / {m.rows} post). Raqamlar faqat haqiqiy yorliqlardan hisoblanadi, "
        "shuning uchun bu hisobotda metrikalar yo'q.",
        "",
        "| | soni |",
        "|---|---:|",
        f"| Partiyadagi postlar | {m.rows} |",
        "| Yorliq qo'yilgan | 0 |",
        f"| Yorliqsiz | {m.rows} |",
        "",
        f"Yorliq qo'yish: `{batch}/README.md` (`view.html` yoki `labels.csv`), keyin "
        f"`python -m yadro eval --batch {num}`.",
        "",
    ]
    return "\n".join(lines + _problem_lines(problems))


EXAMPLE_TITLES = {
    "ad_fp": "Reklama: false positive (model \"reklama\", gold \"reklama emas\")",
    "ad_fn": "Reklama: false negative (gold \"reklama\", model topmagan)",
    "violation_fp": "Buzilish: false positive (model topgan toifa gold'da yo'q)",
    "violation_fn": "Buzilish: false negative (gold'dagi buzilishni model topmagan)",
    "triage_skip": "Triage: \"skip\" degan, gold bo'yicha reklama",
}


def render_report(batch: str, m: Metrics, problems: list[str], know: Knowledge, selection: dict, sha: str,
                  now: datetime, eval_run_id: int | None) -> str:
    num = batch.split("_", 1)[1]
    method = {"stratified": "tabaqalashtirilgan (kanal, triage darajasi, prefilter toifasi + toza kanallar)",
              "random": "oddiy tasodifiy"}.get(selection.get("method"), "noma'lum")
    seed = f", seed {selection['seed']}" if "seed" in selection else ""
    versions = ", ".join(f"`{v}` × {n}" for v, n in m.rules_versions.items()) or "—"
    c, a = m.is_ad, m.any_violation
    lines = [
        f"# Baholash hisoboti: {batch}",
        "",
        f"Yaratildi: {_when(now)} · labels.csv sha256 `{sha[:12]}` · joriy qoidalar versiyasi `{know.version}` · "
        f"eval_runs #{eval_run_id}",
        "",
        f"Namuna: {m.rows} ta post, tanlov: {method}{seed}. Tabaqalashtirilgan namunada raqamlar shu namunaga "
        "tegishli, butun oqimdagi ulushni bildirmaydi.",
        "",
        "Model bashorati: har post uchun joriy tahlil (`current_analyses`); joriy tahlili bo'lmasa — "
        f"`--run-missing` qilgan eval tahlili. Tahlillar qoidalar versiyasi: {versions}.",
        "",
        "## Yorliqlar",
        "",
        "| | soni |",
        "|---|---:|",
        f"| Partiyadagi postlar | {m.rows} |",
        f"| Yorliq qo'yilgan | {m.labelled} |",
        f"| Yorliqsiz | {m.rows - m.labelled} |",
        f"| Yorliqli, joriy tahlili bor | {m.with_pred.get('current', 0)} |",
        f"| Yorliqli, eval tahlili bor | {m.with_pred.get('eval', 0)} |",
        f"| Yorliqli, tahlili yo'q | {m.without_pred} |",
        f"| gold_violation: yes / no / unsure | {m.violation_answers['yes']} / {m.violation_answers['no']} / "
        f"{m.violation_answers['unsure']} |",
        "",
    ]
    if m.without_pred:
        lines += ["Tahlili yo'q postlar metrikalarga kirmaydi. Ularni tahlil qilish: "
                  f"`python -m yadro eval --batch {num} --run-missing --max-cost 1`.", ""]
    lines += [
        "## Reklama (is_ad)",
        "",
        f"{m.is_ad_n} ta post (gold_is_ad to'ldirilgan, tahlili bor). Model \"reklama\" — tahlilda is_ad = true; "
        "is_ad = false yoki model chaqirilmagan (triage skip) — \"reklama emas\".",
        "",
        "| TP | FP | FN | TN | precision | recall | F1 |",
        "|---:|---:|---:|---:|---:|---:|---:|",
        f"| {c.tp} | {c.fp} | {c.fn} | {c.tn} | {_ratio(c.tp, c.tp + c.fp)} | {_ratio(c.tp, c.tp + c.fn)} | "
        f"{'—' if c.f1 is None else f'{c.f1:.2f}'} |",
        "",
        "## Qoidabuzarliklar (toifalar bo'yicha)",
        "",
        f"{m.violations_n} ta post (gold_violation yes yoki no, tahlili bor; unsure hisobga olinmaydi). Model "
        "buzilishi — iqtibosi verify'dan o'tgan va xavf hisobiga kiradigan buzilish. Gold toifasi — "
        "gold_rule_ids dagi qoidalar toifasi, ular bo'lmasa gold_category.",
        "",
        "| Toifa | gold | model | TP | FP | FN | precision | recall |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        f"| **Har qanday buzilish (post bo'yicha)** | {a.tp + a.fn} | {a.tp + a.fp} | {a.tp} | {a.fp} | {a.fn} | "
        f"{_ratio(a.tp, a.tp + a.fp)} | {_ratio(a.tp, a.tp + a.fn)} |",
    ]
    for code, cc in m.per_category.items():
        title = f" {md(know.categories[code].title)}" if code in know.categories else ""
        lines.append(f"| `{code}`{title} | {cc.tp + cc.fn} | {cc.tp + cc.fp} | {cc.tp} | {cc.fp} | {cc.fn} | "
                     f"{_ratio(cc.tp, cc.tp + cc.fp)} | {_ratio(cc.tp, cc.tp + cc.fn)} |")
    if m.yes_uncategorized:
        lines += ["", f"Toifasi ko'rsatilmagan {m.yes_uncategorized} ta \"yes\" faqat \"har qanday buzilish\" "
                      "qatoriga kirdi."]
    lines += [
        "",
        "## Iqtiboslar tekshiruvi (verify)",
        "",
        f"- Partiya postlari tahlillaridagi buzilishlar: iqtibosi materialda tasdiqlangani {_share(*m.quotes_batch)}.",
        f"- Barcha joriy tahlillar (out_of_scope'siz): {_share(*m.quotes_all)}.",
        "",
        "## Triage xatosi",
        "",
        "- Nazorat namunasi (triage \"skip\" degan, lekin to'liq tahlil qilingan; barcha joriy tahlillar, "
        f"out_of_scope'siz): reklama (ishonch ≥ {m.min_conf:g}) yoki xavfli chiqqani {_share(*m.control_all)}.",
        f"- Yorliqli postlar: triage \"skip\" degani {m.skip_labelled} ta, shundan gold bo'yicha reklama "
        f"{_share(m.skip_gold_ad, m.skip_labelled)}, gold bo'yicha buzilish {m.skip_gold_violation} ta.",
        "",
        "## Narx va kechikish (bitta post)",
        "",
        "Tahlil narxi (`analyses.cost_usd`, ro'yxat narxida, keshdan olingan javoblar hisobga olingan) va "
        "davomiyligi (`analyses.duration_ms`).",
        "",
        "| | tahlillar | o'rtacha narx | o'rtacha vaqt | median | p90 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    lines += [f"| {md(r.label)} | {r.n} | {_usd(r.avg_cost)} | {_sec(r.avg_ms)} | {_sec(r.p50_ms)} | "
              f"{_sec(r.p90_ms)} |" for r in m.costs]
    lines += ["", f"## Xato misollari (har turdan {EXAMPLES} tagacha)", ""]
    for key, title in EXAMPLE_TITLES.items():
        lines += [f"### {title}", ""] + _example_lines(m.examples[key]) + [""]
    lines += _problem_lines(problems)
    lines += ["---", "", "Raqamlar labels.csv dagi yorliqlardan va core.db dagi tahlillardan hisoblangan.", ""]
    return "\n".join(lines)


# --- analysing labelled items that have no analysis -----------------------------------------------

@dataclass
class MissingRun:
    wanted: int = 0
    analysed: int = 0
    failed: int = 0
    not_found: int = 0
    cost_usd: float = 0.0
    stopped: str | None = None
    eval_run_id: int | None = None


async def run_missing(app, batch: str | int, max_cost_usd: float) -> MissingRun:
    """Analyses (trigger eval: always the full path, door status untouched) the labelled items of the
    batch that have neither a current nor an eval analysis. No new item is started once this run has
    spent max_cost_usd or the UTC day its budget."""
    settings = app.settings
    folder = batch_dir(settings, batch)
    golds, _ = parse_labels(folder / "labels.csv", app.knowledge)
    labelled = [g.item_id for g in golds if g.labelled]
    have = load_predictions(app.Session, labelled, settings.scoring.weights)
    missing = [i for i in labelled if i not in have]
    res = MissingRun(wanted=len(missing))
    if not missing:
        return res
    q = app.queue(GATE)
    items = q.reader.load_items(missing, **q.kw)
    res.not_found = len(missing) - len(items)
    res.eval_run_id = start_eval_run(app.Session, folder.name, settings, app.knowledge)
    started = utcnow()
    guard = CostGuard(app.Session, max_cost_usd, settings.budget.max_cost_usd_per_day, started)
    sem = asyncio.Semaphore(settings.queue.concurrency)

    async def one(item: CoreInput) -> None:
        async with sem:
            if res.stopped is None:
                res.stopped = guard.exceeded()
            if res.stopped:
                return
            try:
                out = await asyncio.wait_for(app.pipeline.analyze(item, trigger="eval", eval_run_id=res.eval_run_id),
                                             settings.queue.item_timeout_sec)
            except ProviderUnavailableError as e:
                res.stopped = f"provider unavailable: {e}"
                return
            except Exception:
                log.exception("eval analysis of %s failed", item.item_id)
                res.failed += 1
                return
            res.analysed += 1
            res.cost_usd += out.cost_usd

    await asyncio.gather(*(one(i) for i in items))
    if res.analysed or res.failed:
        record_run(app.Session, "eval", started, "eval", gate=GATE, note=folder.name)
    return res
