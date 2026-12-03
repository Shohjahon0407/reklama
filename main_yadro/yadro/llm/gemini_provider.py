from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from google import genai
from google.genai import errors, types

from yadro.llm.base import (
    ContentBlockedError,
    LLMRequest,
    OutputTruncatedError,
    ProviderResult,
    ProviderUnavailableError,
    RequestRejectedError,
    TextPart,
    TransientProviderError,
    Usage,
)

_BLOCK_FINISH = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT",
                 "RECITATION", "LANGUAGE"}
log = logging.getLogger(__name__)
_KEY_ENV = re.compile(r"GEMINI_API_KEY(?:_?([1-9][0-9]*))?")
_PACIFIC = ZoneInfo("America/Los_Angeles")
# The core reads ads for alcohol, tobacco and gambling on purpose; default filters would refuse
# exactly the material it has to analyse.
_SAFETY = [
    types.SafetySetting(category=c, threshold=types.HarmBlockThreshold.BLOCK_NONE)
    for c in (types.HarmCategory.HARM_CATEGORY_HARASSMENT, types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
              types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT, types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT)
]


def api_keys() -> tuple[str, ...]:
    entries = []
    primary = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if primary:
        entries.append((1, "", primary))
    for name, value in os.environ.items():
        match = _KEY_ENV.fullmatch(name)
        if match and match[1] and value.strip():
            entries.append((int(match[1]), name, value.strip()))
    return tuple(dict.fromkeys(value for _, _, value in sorted(entries)))


def api_key() -> str | None:
    return next(iter(api_keys()), None)


def make_client(key: str | None = None) -> genai.Client:
    key = key or api_key()
    if not key:
        raise ProviderUnavailableError("GEMINI_API_KEY is not set (put it into main_yadro/.env)")
    # Retries are done by the gateway (it also accounts for them); the SDK must not retry on its own.
    return genai.Client(api_key=key, http_options=types.HttpOptions(
        retry_options=types.HttpRetryOptions(attempts=1)))


class GeminiClients:
    """Lazy clients with a cooldown for confirmed daily quota or credit exhaustion."""

    def __init__(self, key: str | None = None, client: genai.Client | None = None):
        self._keys = (key,) if key else api_keys()
        self._clients = {0: client} if client is not None else {}
        self._slots = range(1 if client is not None else len(self._keys))
        self._daily: dict[tuple[int, str], datetime] = {}
        self._credits: dict[int, datetime] = {}

    def _client(self, index: int) -> genai.Client:
        if index not in self._clients:
            self._clients[index] = make_client(self._keys[index] if self._keys else None)
        return self._clients[index]

    async def call(self, model: str, operation):
        now = datetime.now(_PACIFIC)
        for index in self._slots:
            if now < self._credits.get(index, now) or now < self._daily.get((index, model), now):
                continue
            try:
                return await operation(self._client(index))
            except errors.APIError as e:
                failed_at = datetime.now(_PACIFIC)
                if _daily_quota(e):
                    reset = (failed_at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    self._daily[index, model] = reset
                elif e.code == 402:
                    self._credits[index] = failed_at + timedelta(minutes=5)
                else:
                    raise
                log.warning("Gemini credential %d/%d exhausted for %s (HTTP %d)",
                            index + 1, len(self._slots), model, e.code)
        if not self._slots:
            raise ProviderUnavailableError("GEMINI_API_KEY is not set (put it into main_yadro/.env)")
        if all(now < self._daily.get((i, model), now) for i in self._slots):
            raise ProviderUnavailableError(f"daily quota exhausted on all Gemini credentials for {model}")
        raise ProviderUnavailableError(f"Gemini credits or daily quota exhausted on all credentials for {model}")


class GeminiProvider:
    name = "gemini"

    def __init__(self, key: str | None = None, client: genai.Client | None = None):
        self.clients = GeminiClients(key=key, client=client)

    @property
    def client(self) -> genai.Client:
        return self.clients._client(0)

    async def generate(self, request: LLMRequest) -> ProviderResult:
        parts = [types.Part.from_text(text=p.text) if isinstance(p, TextPart)
                 else types.Part.from_bytes(data=p.data, mime_type=p.mime) for p in request.parts]
        config = types.GenerateContentConfig(
            system_instruction=request.system,
            response_mime_type="application/json",
            response_json_schema=request.schema,
            max_output_tokens=request.max_output_tokens,
            safety_settings=_SAFETY,
            thinking_config=(types.ThinkingConfig(thinking_level=request.thinking_level.upper())
                             if request.thinking_level else None),
            temperature=request.temperature,
        )
        try:
            resp = await self.clients.call(request.model, lambda client: client.aio.models.generate_content(
                model=request.model, contents=[types.Content(role="user", parts=parts)], config=config))
        except errors.APIError as e:
            raise map_api_error(e) from e
        except Exception as e:
            if _is_transport(e):
                raise TransientProviderError(f"{type(e).__name__}: {e}") from e
            raise

        feedback = getattr(resp, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None):
            raise ContentBlockedError(f"prompt blocked: {_enum(feedback.block_reason)}")
        candidates = resp.candidates or []
        if not candidates:
            raise TransientProviderError("empty response (no candidates)")
        finish = _enum(candidates[0].finish_reason)
        if finish in _BLOCK_FINISH:
            raise ContentBlockedError(f"answer blocked: {finish}")
        if finish == "MAX_TOKENS":
            raise OutputTruncatedError(f"max_output_tokens={request.max_output_tokens} reached")
        um = resp.usage_metadata
        usage = Usage(
            tokens_in=(um.prompt_token_count or 0) if um else 0,
            tokens_out=(um.candidates_token_count or 0) if um else 0,
            thinking_tokens=(um.thoughts_token_count or 0) if um else 0,
            cached_tokens=(um.cached_content_token_count or 0) if um else 0,
        )
        return ProviderResult(text=resp.text or "", usage=usage, model=resp.model_version or request.model,
                              finish_reason=finish)

    async def model_names(self) -> list[str]:
        names = []
        pager = await self.client.aio.models.list()
        async for m in pager:
            names.append((m.name or "").removeprefix("models/"))
        return names


_RETRY_IN = re.compile(r"(?:retry in|retryDelay['\"]?:\s*['\"]?)\s*([\d.]+)\s*s", re.IGNORECASE)
_PER_DAY = re.compile(r"per[ _-]?day|daily", re.IGNORECASE)


def _daily_quota(e: errors.APIError) -> bool:
    return e.code == 429 and bool(_PER_DAY.search(f"{e.message} {e}"))


def map_api_error(e: errors.APIError) -> Exception:
    code = getattr(e, "code", None) or 0
    message = f"HTTP {code}: {getattr(e, 'message', None) or e}"
    if code == 429:
        if _daily_quota(e):
            # retrying within the day cannot help; the batch stops and items stay pending
            return ProviderUnavailableError(f"daily quota exhausted: {message}")
        m = _RETRY_IN.search(f"{message} {e}")
        return TransientProviderError(message, retry_after=float(m.group(1)) if m else None)
    if code >= 500:
        return TransientProviderError(message)
    if code in (401, 402, 403, 404) or "API key" in message or "API_KEY" in message:
        return ProviderUnavailableError(message)
    return RequestRejectedError(message)


def _is_transport(e: Exception) -> bool:
    name = type(e).__name__
    return any(k in name for k in ("Timeout", "Connect", "Network", "RemoteProtocol", "ReadError", "WriteError"))


def _enum(value) -> str:
    if value is None:
        return ""
    return getattr(value, "name", None) or str(value).split(".")[-1]
