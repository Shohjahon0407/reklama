"""Provider-independent LLM calls: request hashing, response cache, retries, timeouts, schema
validation with one repair attempt, cost accounting and an api_calls row for every call."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from collections import deque
from dataclasses import dataclass
from typing import Generic, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from yadro.config import Settings
from yadro.db.models import ApiCall
from yadro.llm.base import (
    ContentBlockedError,
    ImagePart,
    InvalidOutputError,
    LLMProvider,
    LLMRequest,
    OutputTruncatedError,
    Part,
    ProviderResult,
    ProviderUnavailableError,
    RequestRejectedError,
    TextPart,
    TransientProviderError,
    Usage,
)
from yadro.llm.pricing import llm_cost

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


@dataclass
class LLMResult(Generic[T]):
    data: T
    usage: Usage
    cost_usd: float
    model: str
    from_cache: bool
    duration_ms: int
    calls: int


def request_hash(provider: str, request: LLMRequest) -> str:
    parts = []
    for p in request.parts:
        if isinstance(p, TextPart):
            parts.append({"t": p.text})
        else:
            parts.append({"i": p.sha256, "m": p.mime})
    payload = {
        "provider": provider, "model": request.model, "stage": request.stage, "system": request.system,
        "parts": parts, "schema": request.schema, "thinking": request.thinking_level,
        "max": request.max_output_tokens, "temperature": request.temperature,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class RateLimiter:
    """At most `rpm` request starts per model in any 60-second window (provider quotas, e.g. 5/min on
    a free tier). Waiting happens before the request, so a slow quota never burns retries."""

    def __init__(self, rpm: dict[str, float], sleep=asyncio.sleep, clock=time.monotonic):
        self.rpm = {k: v for k, v in (rpm or {}).items() if v and v > 0}
        self._sleep = sleep
        self._clock = clock
        self._starts: dict[str, deque] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def wait(self, model: str) -> float:
        limit = self.rpm.get(model)
        if not limit:
            return 0.0
        lock = self._locks.setdefault(model, asyncio.Lock())
        starts = self._starts.setdefault(model, deque())
        waited = 0.0
        async with lock:
            while True:
                now = self._clock()
                while starts and now - starts[0] >= 60.0:
                    starts.popleft()
                if len(starts) < limit:
                    starts.append(now)
                    return waited
                delay = 60.0 - (now - starts[0]) + 0.05
                waited += delay
                await self._sleep(delay)


class LLMGateway:
    def __init__(self, settings: Settings, provider: LLMProvider, session_factory: sessionmaker,
                 sleep=asyncio.sleep, rng: random.Random | None = None):
        self.settings = settings
        self.provider = provider
        self.Session = session_factory
        self._sem = asyncio.Semaphore(settings.llm.max_concurrency)
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.limiter = RateLimiter(settings.llm.rpm, sleep=sleep)
        self._fallback_until: dict[str, float] = {}
        self.spent_usd = 0.0

    async def vision(self, stage: str, system: str, prompt: str, images: list[ImagePart], schema: type[T],
                     analysis_id: int | None = None, labels: list[str] | None = None) -> LLMResult[T]:
        parts: list[Part] = [TextPart(prompt)]
        for n, img in enumerate(images):
            if labels:
                parts.append(TextPart(labels[n]))
            parts.append(img)
        return await self.complete_json(stage, system, parts, schema, analysis_id=analysis_id)

    async def complete_json(self, stage: str, system: str, parts: list[Part], schema: type[T],
                            analysis_id: int | None = None, use_cache: bool = True) -> LLMResult[T]:
        cfg = self.settings.llm.stage(stage)
        request = LLMRequest(
            stage=stage, model=cfg.model, system=system, parts=list(parts),
            schema=schema.model_json_schema(), thinking_level=cfg.thinking_level,
            max_output_tokens=cfg.max_output_tokens, temperature=self.settings.llm.temperature,
        )
        fallback = cfg.fallback_model
        if not fallback or fallback == request.model:
            return await self._complete_json(request, schema, cfg.timeout_sec, analysis_id, use_cache)
        if time.monotonic() >= self._fallback_until.get(request.model, 0):
            try:
                return await self._complete_json(
                    request, schema, cfg.timeout_sec, analysis_id, use_cache,
                    max_retries=min(self.settings.llm.max_retries, 1),
                )
            except ProviderUnavailableError:
                # Give the primary a minute to recover before retrying it on another item.
                self._fallback_until[request.model] = time.monotonic() + 60
                log.warning("%s: %s unavailable, using %s", stage, request.model, fallback)
        elif use_cache:
            cached = self._cached_result(analysis_id, request, request_hash(self.provider.name, request), schema)
            if cached is not None:
                return cached
        return await self._complete_json(
            _replace(request, model=fallback), schema, cfg.timeout_sec, analysis_id, use_cache,
        )

    async def _complete_json(self, request: LLMRequest, schema: type[T], timeout_sec: float,
                             analysis_id: int | None, use_cache: bool, *,
                             max_retries: int | None = None) -> LLMResult[T]:
        rhash = request_hash(self.provider.name, request)
        if use_cache:
            cached = self._cached_result(analysis_id, request, rhash, schema)
            if cached is not None:
                return cached

        started = time.monotonic()
        usage_total = Usage()
        cost_total = 0.0
        calls = 0
        served_model = request.model
        current = request
        repaired = False
        enlarged = False
        while True:
            try:
                result = await self._call_with_retries(current, timeout_sec, max_retries)
            except OutputTruncatedError as e:
                if enlarged:
                    self._record(analysis_id, current, rhash, status="max_tokens", error=str(e))
                    raise
                enlarged = True
                current = _replace(current, max_output_tokens=current.max_output_tokens * 2)
                continue
            except ContentBlockedError as e:
                self._record(analysis_id, current, rhash, status="blocked", error=str(e))
                raise
            except ProviderUnavailableError as e:
                self._record(analysis_id, current, rhash, status="unavailable", error=str(e))
                raise
            except (RequestRejectedError, TransientProviderError) as e:
                self._record(analysis_id, current, rhash, status="error", error=str(e))
                raise
            calls += 1
            served_model = result.model or current.model
            cost = llm_cost(self.settings.prices, current.model, result.usage)
            usage_total = usage_total + result.usage
            cost_total += cost
            self.spent_usd += cost
            try:
                data = schema.model_validate_json(_strip_fences(result.text))
            except ValidationError as e:
                self._record(analysis_id, current, rhash, status="invalid", result=result, cost=cost,
                             error=_short(str(e)))
                if repaired:
                    raise InvalidOutputError(f"{request.stage}: answer does not match the schema: {_short(str(e))}") from e
                repaired = True
                current = _replace(current, parts=list(request.parts) + [TextPart(
                    "Your previous answer was not valid JSON for the required schema. Validation errors:\n"
                    f"{_short(str(e), 1500)}\nReturn the corrected JSON object only."
                )])
                continue
            self._record(analysis_id, current, rhash, status="ok", result=result,
                         cost=cost, response_json=data.model_dump_json())
            return LLMResult(data, usage_total, round(cost_total, 8), served_model, False,
                             int((time.monotonic() - started) * 1000), calls)

    async def _call_with_retries(self, request: LLMRequest, timeout_sec: float,
                                 max_retries: int | None = None) -> ProviderResult:
        llm = self.settings.llm
        retries = llm.max_retries if max_retries is None else max_retries
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                async with self._sem:
                    await self.limiter.wait(request.model)
                    async with asyncio.timeout(timeout_sec):
                        return await self.provider.generate(request)
            except TimeoutError:
                last = TransientProviderError(f"timeout after {timeout_sec}s")
                retry_after = None
            except TransientProviderError as e:
                last = e
                retry_after = e.retry_after
            if attempt == retries:
                break
            delay = min(llm.backoff_max_sec, llm.backoff_base_sec * (2 ** attempt))
            delay += self._rng.uniform(0, delay / 4)
            if retry_after:
                delay = max(delay, min(retry_after, llm.backoff_max_sec))
            log.warning("%s/%s: %s; retrying in %.1fs", request.stage, request.model, last, delay)
            await self._sleep(delay)
        raise ProviderUnavailableError(f"{request.model} unavailable after {retries + 1} attempts: {last}")

    def _cached_result(self, analysis_id: int | None, request: LLMRequest, rhash: str,
                       schema: type[T]) -> LLMResult[T] | None:
        with self.Session() as s:
            row = s.scalar(select(ApiCall.response_json)
                           .where(ApiCall.request_hash == rhash, ApiCall.status == "ok",
                                  ApiCall.response_json.is_not(None))
                           .order_by(ApiCall.id.desc()).limit(1))
        if row is None:
            return None
        try:
            cached = schema.model_validate_json(row)
        except ValidationError:
            return None
        self._record(analysis_id, request, rhash, status="ok", from_cache=True,
                     response_json=cached.model_dump_json())
        return LLMResult(cached, Usage(), 0.0, request.model, True, 0, 0)

    def _record(self, analysis_id, request: LLMRequest, rhash: str, status: str,
                result: ProviderResult | None = None, cost: float = 0.0, error: str | None = None,
                response_json: str | None = None, from_cache: bool = False) -> None:
        u = result.usage if result else Usage()
        with self.Session.begin() as s:
            s.add(ApiCall(
                analysis_id=analysis_id, stage=request.stage, provider=self.provider.name,
                model=(result.model if result and result.model else request.model), request_hash=rhash,
                from_cache=from_cache, tokens_in=u.tokens_in, tokens_out=u.tokens_out,
                thinking_tokens=u.thinking_tokens, cached_tokens=u.cached_tokens, cost_usd=cost,
                status=status, error=error, response_json=response_json,
            ))


def _replace(request: LLMRequest, **changes) -> LLMRequest:
    data = dict(request.__dict__)
    data.update(changes)
    return LLMRequest(**data)


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def _short(text: str, limit: int = 500) -> str:
    return text if len(text) <= limit else text[:limit] + "…"
