"""Files from door1_data/media/ (content-addressed images and videos).

The requested path is resolved (symlinks and ".." included) and must stay inside the resolved media
directory; anything else is a 404. Only media types are served, with a sandboxing CSP, so a stored
file can never run as a page of the panel. FileResponse answers Range requests (video seeking).
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from panel.deps import settings_of

router = APIRouter(include_in_schema=False)

MEDIA_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime", ".m4v": "video/mp4",
    ".ogg": "audio/ogg", ".oga": "audio/ogg", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".pdf": "application/pdf",
}


def safe_media_path(media_dir: Path, rel: str) -> Path | None:
    if not rel or "\x00" in rel or rel.startswith(("/", "\\")) or ":" in rel:
        return None
    try:
        root = media_dir.resolve(strict=True)
        candidate = (root / rel).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    if candidate.suffix.lower() not in MEDIA_TYPES:
        return None
    return candidate


@router.get("/media/{rel:path}")
def media_file(request: Request, rel: str):
    path = safe_media_path(settings_of(request).media_dir, rel)
    if path is None:
        raise HTTPException(status_code=404, detail="Fayl topilmadi")
    return FileResponse(path, media_type=MEDIA_TYPES[path.suffix.lower()], headers={
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; media-src 'self'; img-src 'self'; sandbox",
    })
