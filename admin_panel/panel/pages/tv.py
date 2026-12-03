"""TV (door 2) page: recording progress, ad breaks with their clips, unique spots and the hourly ad share.

/tv/media/... serves door2_data/blocks/, clips/ and finished raw recordings under capture/ (never files still being
written, the DB or logs), through the same path check and sandboxing headers as /media/. /tv/frame/<id> serves
a frame the core extracted, found by its extraction id in core.db (never by a path from the request).
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from panel.data import door2
from panel.deps import settings_of
from panel.pages.media import MEDIA_TYPES, safe_media_path
from panel.web import render

router = APIRouter(include_in_schema=False)
SERVED_DIRS = ("blocks", "clips", "capture")  # capture/: finished .mp4 only; in-progress .ts/.part are not media types
MEDIA_HEADERS = {
    "Cache-Control": "private, max-age=3600",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; media-src 'self'; img-src 'self'; sandbox",
}


def _day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@router.get("/tv")
def tv_page(request: Request, day: str | None = None, view: str = "all", channel: str | None = None,
            risk: str | None = None, rule: str | None = None, category: str | None = None, q: str | None = None):
    data = door2.overview(settings_of(request), _day(day), view, channel=channel, risk=risk, rule=rule,
                          category=category, q=q)
    return render(request, "tv.html", data=data, requested_day=day or "")


@router.get("/partials/tv-progress")
def tv_progress(request: Request, day: str | None = None, channel: str | None = None):
    data = door2.overview(settings_of(request), _day(day), channel=channel, analyses=False)
    return render(request, "partials/tv_progress.html", data=data, requested_day=day or "")


@router.get("/tv/frame/{extraction_id:int}")
def tv_frame(request: Request, extraction_id: int):
    """A video frame the core read (OCR) for a spot: core_data/frames/<sha256>/<n>.jpg, looked up by its id."""
    settings = settings_of(request)
    rel = door2.frame_file(settings, extraction_id)
    path = safe_media_path(settings.core_data_dir / "frames", rel) if rel else None
    if path is None or path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
        raise HTTPException(status_code=404, detail="Kadr topilmadi")
    return FileResponse(path, media_type=MEDIA_TYPES[path.suffix.lower()], headers=MEDIA_HEADERS)


@router.get("/tv/media/{rel:path}")
def tv_media(request: Request, rel: str):
    top = rel.split("/", 1)[0]
    root = door2.data_dir(settings_of(request))
    path = safe_media_path(root / top, rel.split("/", 1)[1]) if top in SERVED_DIRS and "/" in rel else None
    if path is None:
        raise HTTPException(status_code=404, detail="Fayl topilmadi")
    return FileResponse(path, media_type=MEDIA_TYPES[path.suffix.lower()], headers=MEDIA_HEADERS)
