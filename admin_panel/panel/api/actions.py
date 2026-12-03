"""JSON versions of the four actions (for scripts and the later inspector interface)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from panel import actions
from panel.deps import settings_of
from panel.pages.actions import auth_user
from panel.schemas import ActionOut

router = APIRouter(prefix="/api/actions", tags=["harakatlar"])


class OperatorIn(BaseModel):
    operator: str = Field(description="kim bajaryapti (jurnalga yoziladi)")


class AddChannelIn(OperatorIn):
    username: str = Field(description="@username yoki t.me havolasi")
    category: str | None = None
    tier: str = Field(description="high | control | off (off: ro'yxatda, lekin yig'ilmaydi)")


class TierIn(OperatorIn):
    tier: str = Field(description="high | control | off")


class ActiveIn(OperatorIn):
    active: bool


def _actor(request: Request, operator: str) -> actions.Actor | None:
    try:
        name = actions.clean_operator(operator)
    except actions.ActionError:
        return None
    return actions.Actor(name=name, auth_user=auth_user(request), ip=request.client.host if request.client else None)


def _json(result: ActionOut, status: int) -> JSONResponse:
    return JSONResponse(result.model_dump(), status_code=status)


@router.post("/channels", response_model=ActionOut, summary="Kanal qo'shish (parser add-channel)")
async def add_channel(request: Request, body: AddChannelIn):
    result, status = await actions.add_channel(settings_of(request), _actor(request, body.operator), body.username,
                                               body.category, tier=body.tier)
    return _json(result, status)


@router.post("/channels/{username}/tier", response_model=ActionOut, summary="Kanal darajasi (parser set-tier)")
def set_tier(request: Request, username: str, body: TierIn):
    result, status = actions.set_tier(settings_of(request), _actor(request, body.operator), username, body.tier)
    return _json(result, status)


@router.post("/channels/{username}/active", response_model=ActionOut, summary="Kanalni faollashtirish/o'chirish")
def set_active(request: Request, username: str, body: ActiveIn):
    result, status = actions.set_channel_active(settings_of(request), _actor(request, body.operator), username,
                                                body.active)
    return _json(result, status)


@router.post("/items/{item_id}/requeue", response_model=ActionOut, summary="Postni qayta tahlilga yuborish")
def requeue(request: Request, item_id: str, body: OperatorIn):
    result, status = actions.requeue_item(settings_of(request), _actor(request, body.operator), item_id)
    return _json(result, status)


@router.post("/sources/{ref:path}/verify", response_model=ActionOut, summary="Manbani tasdiqlash")
def verify(request: Request, ref: str, body: OperatorIn):
    result, status = actions.verify_source(settings_of(request), _actor(request, body.operator), ref)
    return _json(result, status)
