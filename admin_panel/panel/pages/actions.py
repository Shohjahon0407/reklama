"""Actions posted from the HTML pages (HTMX). Each answers with a short result fragment; the
operator's name is remembered in a cookie so it does not have to be typed again."""

from __future__ import annotations

import base64
from urllib.parse import quote

from fastapi import APIRouter, Form, Request

from panel import actions
from panel.data.knowledge import load_view, next_unverified
from panel.deps import settings_of
from panel.schemas import ActionOut
from panel.web import OPERATOR_COOKIE, render

router = APIRouter(include_in_schema=False)


def auth_user(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return None
    try:
        return base64.b64decode(header[6:].strip()).decode("utf-8").partition(":")[0] or None
    except Exception:
        return None


def actor_from(request: Request, operator: str | None) -> tuple[actions.Actor | None, ActionOut | None]:
    try:
        name = actions.clean_operator(operator)
    except actions.ActionError as e:
        return None, ActionOut(ok=False, action="", message=e.message)
    client = request.client.host if request.client else None
    return actions.Actor(name=name, auth_user=auth_user(request), ip=client), None


def respond(request: Request, result: ActionOut, actor: actions.Actor | None, status: int = 200,
            trigger: str | None = None, redirect: str | None = None):
    # HTMX swaps only 2xx answers by default, so failures are reported with 200 and an error style.
    resp = render(request, "partials/action_result.html", result=result)
    if actor is not None:
        resp.set_cookie(OPERATOR_COOKIE, quote(actor.name), max_age=365 * 24 * 3600, samesite="lax", httponly=True)
    if result.ok and trigger:
        resp.headers["HX-Trigger"] = trigger
    if result.ok and redirect:
        resp.headers["HX-Redirect"] = redirect
    resp.headers["X-Action-Status"] = str(status)
    return resp


@router.post("/actions/scans")
def scan(request: Request, operator: str = Form("")):
    actor, problem = actor_from(request, operator)
    if problem:
        return respond(request, problem, None, 422)
    result, status = actions.request_scan(settings_of(request), actor)
    response = respond(request, result, actor, status, trigger="scan-requested")
    if result.ok:
        response.status_code = status
    return response


@router.post("/actions/channels")
async def add_channel(request: Request, username: str = Form(""), category: str = Form(""),
                      tier: str = Form(""), operator: str = Form("")):
    actor, problem = actor_from(request, operator)
    if problem:
        return respond(request, problem, None, 422)
    result, status = await actions.add_channel(settings_of(request), actor, username, category or None, tier=tier)
    return respond(request, result, actor, status, trigger="channels-changed")


@router.post("/actions/channels/{username}/tier")
def set_tier(request: Request, username: str, tier: str = Form(""), operator: str = Form("")):
    actor, problem = actor_from(request, operator)
    if problem:
        return respond(request, problem, None, 422)
    result, status = actions.set_tier(settings_of(request), actor, username, tier)
    return respond(request, result, actor, status, trigger="channels-changed")


@router.post("/actions/channels/{username}/active")
def set_active(request: Request, username: str, active: str = Form("1"), operator: str = Form("")):
    actor, problem = actor_from(request, operator)
    if problem:
        return respond(request, problem, None, 422)
    result, status = actions.set_channel_active(settings_of(request), actor, username, active in ("1", "true", "on"))
    return respond(request, result, actor, status, trigger="channels-changed")


@router.post("/actions/items/{item_id}/requeue")
def requeue(request: Request, item_id: str, operator: str = Form("")):
    actor, problem = actor_from(request, operator)
    if problem:
        return respond(request, problem, None, 422)
    result, status = actions.requeue_item(settings_of(request), actor, item_id)
    return respond(request, result, actor, status)


@router.post("/actions/sources/{ref:path}/verify")
def verify(request: Request, ref: str, operator: str = Form("")):
    actor, problem = actor_from(request, operator)
    if problem:
        return respond(request, problem, None, 422)
    settings = settings_of(request)
    result, status = actions.verify_source(settings, actor, ref)
    redirect = None
    if result.ok:
        nxt = next_unverified(load_view(settings.knowledge_dir), after=ref)
        redirect = f"/sources/{nxt}?ok={quote(ref)}" if nxt else f"/sources?ok={quote(ref)}"
    return respond(request, result, actor, status, redirect=redirect)
