"""FastAPI application: HTML pages, the JSON API (/api/...), media files and the actions."""

from __future__ import annotations

import base64
import binascii
import secrets
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers

from panel.api import actions as api_actions
from panel.api import read as api_read
from panel.data.db import CoreUnavailable, DataUnavailable
from panel.pages import actions as page_actions
from panel.pages import extra, media, tv, tv_live, views
from panel.settings import Settings, load_settings
from panel.web import render

STATIC_DIR = Path(__file__).parent / "static"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class Guard:
    """HTTP Basic auth (when PANEL_USER/PANEL_PASSWORD are set) and an Origin check on every
    state-changing request, so another site open in the same browser cannot post to the panel."""

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        if self.settings.auth_enabled and not self._authorized(headers.get("authorization")):
            response = PlainTextResponse("Panelga kirish uchun login va parol kerak.", status_code=401,
                                         headers={"WWW-Authenticate": 'Basic realm="panel", charset="UTF-8"'})
            return await response(scope, receive, send)
        if scope["method"] not in SAFE_METHODS and self.settings.read_only:
            response = PlainTextResponse("DEMO nusxa (DATA_ROOT): panel faqat o'qiydi, harakatlar o'chirilgan.",
                                         status_code=403)
            return await response(scope, receive, send)
        if scope["method"] not in SAFE_METHODS and not self._same_origin(headers):
            response = PlainTextResponse("So'rov rad etildi: u panel sahifasidan kelmagan (Origin mos emas).",
                                         status_code=403)
            return await response(scope, receive, send)
        await self.app(scope, receive, send)

    def _authorized(self, header: str | None) -> bool:
        if not header or not header.lower().startswith("basic "):
            return False
        try:
            user, _, password = base64.b64decode(header[6:].strip()).decode("utf-8").partition(":")
        except (binascii.Error, UnicodeDecodeError):
            return False
        ok_user = secrets.compare_digest(user.encode(), self.settings.user.encode())
        ok_password = secrets.compare_digest(password.encode(), self.settings.password.encode())
        return ok_user and ok_password

    @staticmethod
    def _same_origin(headers: Headers) -> bool:
        origin = headers.get("origin") or headers.get("referer")
        if origin:
            return urlsplit(origin).netloc == headers.get("host")
        # Browsers always send Origin on cross-site POSTs; a request without it is a script or curl,
        # which has to say it sends JSON (a plain HTML form cannot).
        return headers.get("content-type", "").startswith("application/json")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(
        title="Monitoring paneli API",
        description="Parser (1-eshik) va yadro holati, postlar, tahlillar va buzilishlar. Faqat o'qish; "
                    "/api/actions/... harakatlari parser va yadro modullari orqali bajariladi.",
        version="0.1.0",
        docs_url="/docs" if settings.is_local else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.is_local else None,
    )
    app.state.settings = settings
    app.add_middleware(Guard, settings=settings)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(views.router)
    app.include_router(media.router)
    app.include_router(extra.router)
    app.include_router(tv_live.router)
    app.include_router(tv.router)
    app.include_router(page_actions.router)
    app.include_router(api_read.router)
    app.include_router(api_actions.router)

    def failure(request: Request, message: str, status: int = 503):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": message}, status_code=status)
        return render(request, "error.html", status_code=status, message=message)

    @app.exception_handler(DataUnavailable)
    async def _no_door(request: Request, exc: DataUnavailable):
        return failure(request, str(exc))

    @app.exception_handler(CoreUnavailable)
    async def _no_core(request: Request, exc: CoreUnavailable):
        return failure(request, str(exc))

    @app.exception_handler(sqlite3.Error)
    async def _db_error(request: Request, exc: sqlite3.Error):
        return failure(request, f"Bazani o'qishda xato: {exc}")

    return app
