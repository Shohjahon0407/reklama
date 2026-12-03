"""The material of one item as a list of chunks, each with a stable source id the LLM must cite."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from functools import cached_property

from yadro.extract.text import Canon, canon, normalize, to_latin

SHA_PREFIX = 12  # source ids carry a sha prefix: long enough to be unique within an item, short to copy


@dataclass
class ChunkData:
    source_id: str  # post_text | post_meta | image:<sha> | video_audio:<sha> | video_frame:<sha>#n
    kind: str  # post_text | post_meta | image | video_audio | video_frame
    text: str
    visual_description: str | None = None
    language: str | None = None
    media_sha256: str | None = None
    frame_index: int | None = None
    extraction_id: int | None = None
    meta: dict = field(default_factory=dict)

    @cached_property
    def text_latin(self) -> str:
        return to_latin(self.text)

    @cached_property
    def canon(self) -> Canon:
        return canon(self.text)

    @cached_property
    def visual_canon(self) -> Canon:
        return canon(self.visual_description or "")


def image_source_id(sha256: str) -> str:
    return f"image:{sha256[:SHA_PREFIX]}"


def audio_source_id(sha256: str) -> str:
    return f"video_audio:{sha256[:SHA_PREFIX]}"


def frame_source_id(sha256: str, n: int) -> str:
    return f"video_frame:{sha256[:SHA_PREFIX]}#{n}"


def render(chunks: list[ChunkData]) -> str:
    """Plain rendering used for combined_text and inside prompts."""
    blocks = []
    for c in chunks:
        lines = [f"[{c.source_id}]"]
        body = normalize(c.text).strip()
        lines.append(body if body else "(matn yo'q)")
        if c.visual_description:
            lines.append(f"(Tasvir tavsifi, iqtibos emas: {normalize(c.visual_description).strip()})")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def material_id(chunks: list[ChunkData]) -> str:
    """Deterministic per material, so prompts stay cacheable, but not guessable by a post author."""
    return hashlib.sha256(render(chunks).encode()).hexdigest()[:16]


def wrap(chunks: list[ChunkData]) -> str:
    mid = material_id(chunks)
    return f"<material id={mid}>\n{render(chunks)}\n</material id={mid}>"
