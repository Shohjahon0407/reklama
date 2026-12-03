from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image

from parser.fetcher import FetchError, Fetcher
from parser.parse import ParsedMedia
from parser.safety import is_blocked_mime, is_blocked_name
from parser.settings import MediaSettings, VideoSettings

log = logging.getLogger(__name__)

_EXT_BY_MIME = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mpeg": "mp3",
    "application/pdf": "pdf",
}
CONTROL_VIDEO_REASON = "policy: control tier"
_PIL_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}

# Media statuses:
#   stored       file is in media/, sha256 and local_path are set
#   queued       video waiting for the video queue
#   deferred     video kept as link + cover only: over videos.max_mb, kept timing out, or not served
#                by the web preview at all ("Media is too big"); the core may fetch it later
#   too_large    non-video file over media.max_mb
#   unavailable  not downloaded: documents are never fetched (metadata only)
#   skipped_unsafe  installer/archive/executable or unexpected content: refused, nothing written
#   skipped      not downloaded on purpose (low disk space, downloads disabled, or a control-tier
#                channel's video: meta.reason "policy: control tier", it never enters the video queue)
#   failed       download error


@dataclass
class StoredMedia:
    parsed: ParsedMedia
    status: str
    local_path: str | None = None  # relative to door1_data/
    sha256: str | None = None
    mime: str | None = None
    size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None

    @property
    def fingerprint(self) -> str:
        # Videos are fetched later (or never), so their part of content_hash must not depend on
        # whether the file is already here.
        if self.parsed.type == "video":
            return self.parsed.fingerprint_hint()
        return self.sha256 or self.parsed.fingerprint_hint()


@dataclass
class FileResult:
    status: str  # stored, too_large, skipped_unsafe, failed
    local_path: str | None = None
    sha256: str | None = None
    mime: str | None = None
    size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None
    http_status: int | None = None


class MediaStore:
    """Content-addressed storage: media/<sha[:2]>/<sha>.<ext>, each file kept once."""

    LOW_DISK_LOG_EVERY_SEC = 600

    def __init__(self, data_dir: Path, fetcher: Fetcher, media: MediaSettings, videos: VideoSettings):
        self.data_dir = data_dir
        self.media_dir = data_dir / "media"
        self.tmp_dir = self.media_dir / ".tmp"
        self.fetcher = fetcher
        self.media = media
        self.videos = videos
        self._low_disk_logged_at: float | None = None

    def disk_ok(self) -> bool:
        free = shutil.disk_usage(self.data_dir).free
        if free >= self.media.min_free_bytes:
            if self._low_disk_logged_at is not None:
                log.warning("free disk space is back to %.1f GB; media downloads resume", free / 1024 ** 3)
                self._low_disk_logged_at = None
            return True
        now = time.monotonic()
        if self._low_disk_logged_at is None or now - self._low_disk_logged_at > self.LOW_DISK_LOG_EVERY_SEC:
            log.warning("only %.1f GB free on %s (limit %.1f GB): media downloads are paused, "
                        "posts and snapshots are still collected",
                        free / 1024 ** 3, self.data_dir, self.media.min_free_gb)
            self._low_disk_logged_at = now
        return False

    async def store(self, pm: ParsedMedia, videos: bool = True) -> StoredMedia:
        """Collection phase: images are downloaded now, videos only queued (videos=False: not even
        that), documents never."""
        if pm.type == "document":
            # Channels distribute installers and archives as documents; only their metadata is kept.
            name = pm.meta.get("file_name")
            mime = pm.meta.get("mime")
            if is_blocked_name(name) or is_blocked_mime(mime):
                return StoredMedia(pm, "skipped_unsafe", mime=mime, size_bytes=pm.meta.get("size_bytes"),
                                   error="installer/archive: never downloaded")
            return StoredMedia(pm, "unavailable", mime=mime, size_bytes=pm.meta.get("size_bytes"),
                               error=pm.unavailable_reason or "documents are never downloaded")
        if not pm.url:
            if pm.type == "video":
                return StoredMedia(pm, "deferred", error=pm.unavailable_reason or "not served in the web preview")
            return StoredMedia(pm, "unavailable", error=pm.unavailable_reason)
        if pm.type == "video":
            return StoredMedia(pm, "queued") if videos else StoredMedia(pm, "skipped", error=CONTROL_VIDEO_REASON)
        if not self.media.download:
            return StoredMedia(pm, "skipped", error="downloads disabled")
        if not self.disk_ok():
            return StoredMedia(pm, "skipped", error="low disk space")
        r = await self.download_file(pm.url, pm.type, self.media.max_bytes, self.media.timeout_sec)
        return StoredMedia(pm, r.status, local_path=r.local_path, sha256=r.sha256, mime=r.mime,
                           size_bytes=r.size_bytes, width=r.width if r.width else pm.width,
                           height=r.height if r.height else pm.height, error=r.error)

    async def download_file(self, url: str, media_type: str, max_bytes: int, timeout_sec: float, *,
                            follow_redirects: bool = True) -> FileResult:
        expect = media_type if media_type in ("image", "video", "audio") else None
        try:
            async with asyncio.timeout(timeout_sec):
                options = {} if follow_redirects else {"follow_redirects": False}
                dl = await self.fetcher.download(url, self.tmp_dir, max_bytes, expect=expect, **options)
        except TimeoutError:
            log.warning("media download timed out after %ss: %s", timeout_sec, url.split("?")[0][-60:])
            return FileResult("failed", error=f"timeout after {timeout_sec}s")
        except FetchError as e:
            log.warning("media download failed: %s", e)
            return FileResult("failed", error=str(e), http_status=e.status_code)
        except Exception as e:  # a malformed URL must not cost us the whole post
            log.warning("media download failed for %s: %r", url[:120], e)
            return FileResult("failed", error=repr(e)[:500])
        if dl.status == "unsafe":
            log.warning("refused to store %s: %s", url.split("?")[0][-60:], dl.reason)
            return FileResult("skipped_unsafe", mime=dl.content_type, error=dl.reason)
        if dl.status == "too_large":
            return FileResult("too_large", size_bytes=dl.size_bytes, mime=dl.content_type,
                              error=f"over {max_bytes} bytes")

        ext = _ext(dl.content_type, url, media_type)
        rel = Path("media") / dl.sha256[:2] / f"{dl.sha256}.{ext}"
        final = self.data_dir / rel
        final.parent.mkdir(parents=True, exist_ok=True)
        if final.exists():
            dl.tmp_path.unlink(missing_ok=True)
        else:
            os.replace(dl.tmp_path, final)

        mime, width, height = dl.content_type, None, None
        if media_type == "image":
            mime, width, height = _image_info(final, mime)
        return FileResult("stored", local_path=rel.as_posix(), sha256=dl.sha256, mime=mime,
                          size_bytes=dl.size_bytes, width=width, height=height)

    def cleanup_tmp(self) -> None:
        if self.tmp_dir.exists():
            for p in self.tmp_dir.glob("*.part"):
                p.unlink(missing_ok=True)


def _image_info(path: Path, mime: str | None) -> tuple[str | None, int | None, int | None]:
    try:
        with Image.open(path) as im:
            return _PIL_MIME.get(im.format or "", mime), im.width, im.height
    except Exception as e:  # a broken image is still evidence; keep the file, skip the metadata
        log.warning("cannot read image %s: %s", path.name, e)
        return mime, None, None


def _ext(content_type: str | None, url: str, media_type: str) -> str:
    if content_type in _EXT_BY_MIME:
        return _EXT_BY_MIME[content_type]
    suffix = Path(urlsplit(url).path).suffix.lstrip(".").lower()
    if suffix and len(suffix) <= 5 and suffix.isalnum():
        return suffix
    guessed = mimetypes.guess_extension(content_type or "") if content_type else None
    if guessed:
        return guessed.lstrip(".")
    return {"image": "jpg", "video": "mp4"}.get(media_type, "bin")
