import pytest
from sqlalchemy import select

from yadro.db.models import ApiCall
from yadro.llm.base import (
    ContentBlockedError,
    InvalidOutputError,
    ProviderUnavailableError,
    TextPart,
    TransientProviderError,
)
from yadro.llm.gateway import LLMGateway
from yadro.llm.mock import MockProvider
from yadro.schemas import SummaryOut


async def _no_sleep(_s):
    return None


def gateway(app, handlers=None):
    provider = MockProvider(handlers or {})
    return LLMGateway(app.settings, provider, app.Session, sleep=_no_sleep), provider


def calls(app):
    with app.Session() as s:
        return s.scalars(select(ApiCall).order_by(ApiCall.id)).all()


async def test_cache_and_cost(app):
    app.settings.prices["gemini-4-hydrogen"].input = 1.5
    gw, provider = gateway(app)
    r1 = await gw.complete_json("summary", "sys", [TextPart("salom")], SummaryOut)
    r2 = await gw.complete_json("summary", "sys", [TextPart("salom")], SummaryOut)
    assert not r1.from_cache and r2.from_cache and r2.cost_usd == 0
    assert len(provider.calls) == 1
    assert r1.cost_usd > 0 and gw.spent_usd == r1.cost_usd
    rows = calls(app)
    assert [(r.status, r.from_cache) for r in rows] == [("ok", False), ("ok", True)]
    r3 = await gw.complete_json("summary", "sys", [TextPart("boshqa")], SummaryOut)
    assert not r3.from_cache


async def test_repair_once_then_fail(app):
    answers = iter(['{"summary_uz": 5', '{"summary_uz": "tuzatildi"}'])
    gw, provider = gateway(app, {"summary": lambda r: next(answers)})
    res = await gw.complete_json("summary", "sys", [TextPart("x")], SummaryOut)
    assert res.data.summary_uz == "tuzatildi" and len(provider.calls) == 2
    assert "not valid JSON" in provider.calls[1].parts[-1].text
    gw, _ = gateway(app, {"summary": lambda r: "not json"})
    with pytest.raises(InvalidOutputError):
        await gw.complete_json("summary", "sys", [TextPart("y")], SummaryOut)


async def test_transient_retry_then_unavailable(app):
    app.settings.llm.stage("summary").fallback_model = None
    state = {"n": 0}

    def flaky(r):
        state["n"] += 1
        if state["n"] == 1:
            raise TransientProviderError("503")
        return {"summary_uz": "ok"}

    gw, provider = gateway(app, {"summary": flaky})
    assert (await gw.complete_json("summary", "s", [TextPart("z")], SummaryOut)).data.summary_uz == "ok"

    def down(r):
        raise TransientProviderError("429")

    gw, provider = gateway(app, {"summary": down})
    with pytest.raises(ProviderUnavailableError):
        await gw.complete_json("summary", "s", [TextPart("w")], SummaryOut)
    assert len(provider.calls) == app.settings.llm.max_retries + 1


async def test_blocked_is_recorded(app):
    def blocked(r):
        raise ContentBlockedError("answer blocked: SAFETY")

    app.settings.llm.stage("summary").fallback_model = "gemini-3.5-flash-lite"
    gw, provider = gateway(app, {"summary": blocked})
    with pytest.raises(ContentBlockedError):
        await gw.complete_json("summary", "s", [TextPart("q")], SummaryOut)
    assert calls(app)[-1].status == "blocked"
    assert len(provider.calls) == 1


async def test_unavailable_stage_uses_fallback_and_caches_it_under_its_own_model(app):
    stage = app.settings.llm.stage("summary")
    stage.fallback_model = "gemini-3.5-flash-lite"

    def unavailable(r):
        if r.model == stage.model:
            raise TransientProviderError("503")
        return {"summary_uz": "ok"}

    gw, provider = gateway(app, {"summary": unavailable})
    parts = [TextPart("reklama")]
    first = await gw.complete_json("summary", "s", parts, SummaryOut)
    second = await gw.complete_json("summary", "s", parts, SummaryOut)
    assert first.model == stage.fallback_model and first.cost_usd > 0
    assert second.from_cache and second.model == stage.fallback_model
    assert [r.model for r in provider.calls] == [stage.model, stage.model, stage.fallback_model]
    rows = calls(app)
    assert [r.status for r in rows] == ["unavailable", "ok", "ok"]
    assert rows[0].request_hash != rows[1].request_hash == rows[2].request_hash


async def test_rate_limiter_keeps_requests_per_minute_per_model():
    from yadro.llm.gateway import RateLimiter

    now = [0.0]
    slept = []

    async def sleep(sec):
        slept.append(sec)
        now[0] += sec

    rl = RateLimiter({"m": 2, "free": 0}, sleep=sleep, clock=lambda: now[0])
    assert await rl.wait("m") == 0 and await rl.wait("m") == 0
    assert await rl.wait("m") == pytest.approx(60.05)
    assert await rl.wait("other") == 0 and await rl.wait("free") == 0
    assert len(slept) == 1


def test_gemini_429_carries_the_retry_hint_and_daily_quota_stops():
    from google.genai import errors

    from yadro.llm.base import ProviderUnavailableError, TransientProviderError
    from yadro.llm.gemini_provider import map_api_error

    per_minute = errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": (
        "Quota exceeded for metric: generate_content_free_tier_requests, limit: 5, model: gemini-4-hydrogen, "
        "description: Generate content requests per minute limit exceeded on Free Tier.\nPlease retry in 34.0s.")}})
    e = map_api_error(per_minute)
    assert isinstance(e, TransientProviderError) and e.retry_after == pytest.approx(34.0)
    per_day = errors.ClientError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": (
        "Quota exceeded for metric: generate_content_free_tier_requests, limit: 25, model: gemini-4-hydrogen, "
        "description: Generate content requests per day limit exceeded on Free Tier.")}})
    assert isinstance(map_api_error(per_day), ProviderUnavailableError)


@pytest.mark.parametrize(("code", "message", "switch"), [
    (429, "Generate content requests per day limit exceeded", True),
    (402, "Prepay credits depleted", True),
    (429, "Generate content requests per minute limit exceeded", False),
    (503, "Service unavailable", False),
])
async def test_gemini_switches_only_when_credits_or_daily_quota_are_exhausted(monkeypatch, code, message, switch):
    from google.genai import errors
    from yadro.llm.gemini_provider import GeminiClients

    for slot in range(1, 6):
        suffix = str(slot) if slot > 1 else ""
        monkeypatch.setenv(f"GEMINI_API_KEY{suffix}", f"test-key-{slot}")
    monkeypatch.setattr("yadro.llm.gemini_provider.make_client", lambda key: key)
    clients = GeminiClients()
    used = []

    async def request(key):
        used.append(key)
        if key != "test-key-5":
            raise errors.ClientError(code, {"error": {"code": code, "message": message}})
        return "ok"

    if switch:
        assert await clients.call("model", request) == "ok"
        assert await clients.call("model", request) == "ok"
        assert used == [f"test-key-{i}" for i in (1, 2, 3, 4, 5, 5)]
    else:
        with pytest.raises(errors.ClientError):
            await clients.call("model", request)
        assert used == ["test-key-1"]


async def test_gemini_stt_uses_the_shared_quota_state(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from google.genai import errors

    from yadro.config import GeminiSTTSettings
    from yadro.llm.gemini_provider import GeminiClients
    from yadro.stt.gemini_stt import GeminiSTT

    monkeypatch.setenv("GEMINI_API_KEY", "test-key-1")
    monkeypatch.setenv("GEMINI_API_KEY2", "test-key-2")
    used = []

    def client_for(key):
        async def generate_content(**_):
            used.append(key)
            if key == "test-key-1":
                raise errors.ClientError(429, {"error": {"code": 429, "message": "per day quota exhausted"}})
            return SimpleNamespace(text="Salom", usage_metadata=None)

        return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))

    monkeypatch.setattr("yadro.llm.gemini_provider.make_client", client_for)
    clients = GeminiClients()
    settings = GeminiSTTSettings()
    await clients.call(settings.model, lambda client: client.aio.models.generate_content())
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"audio")
    transcript = await GeminiSTT(settings, {}, clients=clients).transcribe(path, "uz", None)
    assert transcript.text == "Salom"
    assert used == ["test-key-1", "test-key-2", "test-key-2"]
