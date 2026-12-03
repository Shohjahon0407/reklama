"""Image -> verbatim text + visual description, cached by file hash."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from yadro.config import Settings
from yadro.extract.cache import ExtractionCache
from yadro.llm.base import ContentBlockedError, ImagePart, InvalidOutputError, OutputTruncatedError, RequestRejectedError
from yadro.llm.gateway import LLMGateway
from yadro.prompts import prompt
from yadro.schemas import ImageOut

log = logging.getLogger(__name__)
KIND = "image_ocr"


@dataclass
class ImageText:
    sha256: str
    ok: bool
    text: str = ""
    visual_description: str | None = None
    language: str | None = None
    extraction_id: int | None = None
    cost_usd: float = 0.0
    from_cache: bool = False
    model: str | None = None
    error: str | None = None


def extractor_version(settings: Settings) -> str:
    payload = {"prompt": prompt("image"), "schema": ImageOut.model_json_schema(), "max_px": settings.image.max_px,
               "model": settings.llm.stage("vision").model}
    return "img-" + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:10]


def prepare_image(path: Path, max_px: int) -> tuple[bytes, str]:
    """EXIF rotation, first frame of animations, transparency on white, bounded size, JPEG."""
    with Image.open(path) as im:
        if getattr(im, "is_animated", False):
            im.seek(0)
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")
        if max(im.size) > max_px:
            im.thumbnail((max_px, max_px))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
    return buf.getvalue(), "image/jpeg"


class ImageExtractor:
    def __init__(self, settings: Settings, gateway: LLMGateway, cache: ExtractionCache):
        self.settings = settings
        self.gateway = gateway
        self.cache = cache
        self.version = extractor_version(settings)
        self._inflight: dict[str, asyncio.Task] = {}

    async def extract(self, sha256: str, path: Path, analysis_id: int | None) -> ImageText:
        cached = self.cache.get(sha256, KIND, self.version)
        if cached is not None:
            return ImageText(sha256, True, cached.text, cached.visual_description, cached.language, cached.id,
                             0.0, True, cached.model)
        # The same picture often appears in several posts of one batch: pay for it once.
        task = self._inflight.get(sha256)
        if task is None:
            task = asyncio.ensure_future(self._run(sha256, path, analysis_id))
            self._inflight[sha256] = task
            task.add_done_callback(lambda _t: self._inflight.pop(sha256, None))
            return await task
        res = await asyncio.shield(task)
        return ImageText(**{**res.__dict__, "cost_usd": 0.0, "from_cache": True})

    async def _run(self, sha256: str, path: Path, analysis_id: int | None) -> ImageText:
        try:
            data, mime = await asyncio.to_thread(prepare_image, path, self.settings.image.max_px)
        except (OSError, ValueError) as e:
            log.warning("cannot read image %s: %s", path, e)
            self.cache.save(sha256, KIND, self.version, status="error", error=f"unreadable: {e}")
            return ImageText(sha256, False, error=f"unreadable image: {e}")
        try:
            res = await self.gateway.vision("vision", prompt("image"), "Read this image.",
                                            [ImagePart(data, mime, sha256)], ImageOut, analysis_id=analysis_id)
        except (ContentBlockedError, InvalidOutputError, OutputTruncatedError, RequestRejectedError) as e:
            self.cache.save(sha256, KIND, self.version, status="error", error=str(e)[:500],
                            model=self.settings.llm.stage("vision").model)
            return ImageText(sha256, False, error=f"{type(e).__name__}: {e}")
        out = res.data
        language = out.languages[0] if out.languages else None
        ext_id = self.cache.save(
            sha256, KIND, self.version, status="ok", text=out.text or "", visual_description=out.visual_description,
            language=language, provider=self.gateway.provider.name, model=res.model,
            meta={"brands": out.brands, "has_price": out.has_price, "languages": out.languages},
            tokens_in=res.usage.tokens_in, tokens_out=res.usage.tokens_out + res.usage.thinking_tokens,
            cost_usd=res.cost_usd, duration_ms=res.duration_ms, error=None,
        )
        return ImageText(sha256, True, out.text or "", out.visual_description, language, ext_id, res.cost_usd,
                         res.from_cache, res.model)
