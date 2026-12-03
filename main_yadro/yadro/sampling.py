"""Stratified pick of pending items for a first real run: at least N per category, the rest at random.

A category "has" an item when one of its rules is triggered by the deterministic prefilter on the post
text (signal, strong signal or feature). No model call is made here.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from main_yadro.core_contract import CoreInput
from yadro import prefilter
from yadro.extract.text import normalize
from yadro.knowledge import Knowledge
from yadro.material import ChunkData
from yadro.pipeline import post_meta_text
from yadro.triage import triage

LOAD_BATCH = 400


@dataclass
class Sample:
    ids: list[str]
    per_category: dict[str, int] = field(default_factory=dict)  # chosen for that category
    available: dict[str, int] = field(default_factory=dict)  # pending items that category could use
    random_fill: int = 0
    pending: int = 0


@dataclass
class Hits:
    categories: set[str]  # rules fired by a regex signal, a strong signal or a feature flag
    strong: bool
    signal_rules: set[str]  # rules fired by a regex signal or strong signal (no feature flags)
    strong_rules: set[str]


def _hits(chunks: list[ChunkData], knowledge: Knowledge, entities=None) -> Hits:
    f = prefilter.features(chunks, knowledge, entities)
    flags = f.flags
    cats = set()
    for rule in knowledge.active_rules():
        if rule.id in f.signal_hits or rule.id in f.strong_hits or any(flags.get(n) for n in rule.features):
            cats.add(rule.category)
    return Hits(cats, bool(f.strong_hits), set(f.signal_hits) | set(f.strong_hits), set(f.strong_hits))


def prefilter_hits(item: CoreInput, knowledge: Knowledge) -> Hits:
    chunks = []
    if item.text.strip():
        chunks.append(ChunkData("post_text", "post_text", normalize(item.text)))
    meta = post_meta_text(item.extras)
    if meta:
        chunks.append(ChunkData("post_meta", "post_meta", meta))
    return _hits(chunks, knowledge, item.entities)


def text_hits(text: str, knowledge: Knowledge) -> Hits:
    """The same prefilter over a bare post text (e.g. a t.me/s/ preview post)."""
    chunks = [ChunkData("post_text", "post_text", normalize(text))] if (text or "").strip() else []
    return _hits(chunks, knowledge)


def categories_hit(item: CoreInput, knowledge: Knowledge) -> tuple[set[str], bool]:
    """(categories whose rules fire on the post text, any strong hit)."""
    h = prefilter_hits(item, knowledge)
    return h.categories, h.strong


def stratified(items: list[CoreInput], knowledge: Knowledge, limit: int, per_category: int = 5,
               seed: int = 20261202) -> Sample:
    rng = random.Random(seed)
    by_cat: dict[str, list[tuple[int, float, str]]] = {c: [] for c in sorted(knowledge.categories)}
    for it in items:
        cats, strong = categories_hit(it, knowledge)
        tier = triage(it, knowledge, control_pct=0).tier
        # strong hits first, then items triage would analyse in full, then the rest (random order)
        rank = 0 if strong else (1 if tier == "full" else 2)
        for c in cats:
            by_cat.setdefault(c, []).append((rank, rng.random(), it.item_id))
    chosen: list[str] = []
    sample = Sample(ids=chosen, pending=len(items))
    taken = set()
    for cat, cands in by_cat.items():
        cands.sort()
        sample.available[cat] = len(cands)
        n = 0
        for _, _, item_id in cands:
            if n >= per_category or len(chosen) >= limit:
                break
            if item_id in taken:
                continue
            chosen.append(item_id)
            taken.add(item_id)
            n += 1
        sample.per_category[cat] = n
    rest = [it.item_id for it in items if it.item_id not in taken]
    rng.shuffle(rest)
    fill = rest[:max(0, limit - len(chosen))]
    chosen.extend(fill)
    sample.random_fill = len(fill)
    return sample


def load_pending(queue, refs) -> list[CoreInput]:
    ids = [r.item_id for r in refs]
    items: list[CoreInput] = []
    for n in range(0, len(ids), LOAD_BATCH):
        items.extend(queue.reader.load_items(ids[n:n + LOAD_BATCH], **queue.kw))
    return items
