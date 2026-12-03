"""TV (door 2) page: recording progress, ad breaks with their clips, unique spots and the hourly ad share.

/tv/media/... serves door2_data/blocks/, clips/ and finished raw recordings under capture/ (never files still being
written, the DB or logs), through the
same path check and sandboxing headers as /media/.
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


def _day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@router.get("/tv")
def tv_page(request: Request, day: str | None = None, view: str = "all"):
    data = door2.overview(settings_of(request), _day(day), view)
    return render(request, "tv.html", data=data, requested_day=day or "")


@router.get("/partials/tv-progress")
def tv_progress(request: Request, day: str | None = None):
    data = door2.overview(settings_of(request), _day(day))
    return render(request, "partials/tv_progress.html", data=data, requested_day=day or "")


@router.get("/tv/media/{rel:path}")
def tv_media(request: Request, rel: str):
    top = rel.split("/", 1)[0]
    root = door2.data_dir(settings_of(request))
    path = safe_media_path(root / top, rel.split("/", 1)[1]) if top in SERVED_DIRS and "/" in rel else None
    if path is None:
        raise HTTPException(status_code=404, detail="Fayl topilmadi")
    return FileResponse(path, media_type=MEDIA_TYPES[path.suffix.lower()], headers={
        "Cache-Control": "private, max-age=3600",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; media-src 'self'; img-src 'self'; sandbox",
    })
