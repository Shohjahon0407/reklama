"""VoiceLab audio upload and asynchronous transcript retrieval."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

from yadro.config import VoiceLabSTTSettings
from yadro.stt.base import STTError, Transcript

log = logging.getLogger(__name__)
_KEY_ENV = re.compile(r"(VOICELAB|AISHA)_API_KEY(?:_?([1-9][0-9]*))?")
_CREDIT_RECHECK_SEC = 300
_FINAL = frozenset({"completed", "failed", "canceled", "cancelled", "error", "expired"})


def _load_keys() -> tuple[str, ...]:
    choices = []
    for name, value in os.environ.items():
        match = _KEY_ENV.fullmatch(name)
        if match is None:
            continue
        provider, number = match.groups()
        value = value.strip()
        if value and (provider == "VOICELAB" or value.startswith("vlk_")):
            choices.append((int(number or 1), provider != "VOICELAB", name, value))
    return tuple(dict.fromkeys(value for _, _, _, value in sorted(choices)))


class VoiceLabSTT:
    name = "voicelab"
    model = None

    def __init__(self, cfg: VoiceLabSTTSettings, key: str | None = None,
                 client: httpx.AsyncClient | None = None, sleep=asyncio.sleep):
        self.cfg = cfg
        self._keys = _load_keys() if key is None else ((key,) if key else ())
        self._credit_retry_at: dict[int, float] = {}
        self._client = client
        self._sleep = sleep

    def available(self) -> bool:
        return bool(self._keys)

    def _out_of_credit(self, index: int, how: str) -> None:
        self._credit_retry_at[index] = time.monotonic() + _CREDIT_RECHECK_SEC
        log.warning("VoiceLab credential %d/%d has no credit (%s)", index + 1, len(self._keys), how)

    async def _upload(self, client: httpx.AsyncClient, path: Path, audio: bytes, lang: str
                      ) -> tuple[int, httpx.Response, dict[str, str]]:
        """Uploads with the first credential that is not known to be out of credit."""
        for index, key in enumerate(self._keys):
            if time.monotonic() < self._credit_retry_at.get(index, 0):
                continue
            auth = {"Authorization": f"Bearer {key}"}
            # A new key per upload: VoiceLab replays the stored job for a reused key, so a key derived from
            # the audio would return the same failed job (e.g. "insufficient_credits") forever.
            response = await client.post(
                "/v1/stt", headers={**auth, "Idempotency-Key": str(uuid.uuid4())},
                files={"audio": (path.name, audio, "audio/mpeg")},
                data={"language": lang, "include_speakers": "false"},
            )
            if response.status_code != 402:
                return index, response, auth
            self._out_of_credit(index, "HTTP 402")
        raise STTError("VoiceLab: insufficient credits on all configured credentials")

    async def _poll(self, client: httpx.AsyncClient, response: httpx.Response, auth: dict[str, str]) -> dict:
        job_id = _json(response).get("id")
        if not isinstance(job_id, str) or not job_id:
            raise STTError("VoiceLab did not return a transcription ID")
        endpoint = f"/v1/stt/transcriptions/{quote(job_id, safe='')}"
        while True:
            retry = response.headers.get("Retry-After", "")
            await self._sleep(max(1, int(retry)) if retry.isascii() and retry.isdecimal() else 1)
            response = await client.get(endpoint, headers=auth)
            if response.status_code == 429:
                continue
            result = _json(response)
            if result.get("status") in _FINAL:  # anything else (queued, processing, running, ...) is pending
                return result

    async def transcribe(self, path: Path, language: str | None, duration_sec: float | None) -> Transcript:
        if not self.available():
            raise STTError("VOICELAB_API_KEY is not set")
        lang = language if language in ("uz", "ru", "en") else "auto"
        audio = path.read_bytes()
        client = self._client or httpx.AsyncClient(base_url=self.cfg.base_url, timeout=30)
        try:
            async with asyncio.timeout(self.cfg.timeout_sec):
                while True:  # ends: a transcript, or every credential out of credit (raised by _upload)
                    index, response, auth = await self._upload(client, path, audio, lang)
                    result = await self._poll(client, response, auth)
                    error = result.get("error") if isinstance(result.get("error"), dict) else {}
                    code = error.get("code")
                    if result.get("status") == "completed" and isinstance(result.get("transcript"), str):
                        duration = result.get("duration_ms")
                        seconds = duration / 1000 if isinstance(duration, (int, float)) else duration_sec
                        return Transcript(result["transcript"], result.get("language") or lang, seconds,
                                          self.name, raw=result)
                    if code == "no_speech_detected":  # music-only audio: an answer, not a failure
                        return Transcript("", language, duration_sec, self.name,
                                          raw={"status": "no_speech", "error": error})
                    if code == "insufficient_credits":  # reported on the job, not as HTTP 402
                        self._out_of_credit(index, f"job: {error.get('details') or code}")
                        continue
                    raise STTError(f"VoiceLab transcription {result.get('status') or 'failed'}: {code or '-'}")
        except (TimeoutError, httpx.HTTPError) as e:
            raise STTError(f"VoiceLab request failed ({type(e).__name__})") from e
        finally:
            if self._client is None:
                await client.aclose()


def _json(response: httpx.Response) -> dict:
    if response.status_code == 402:
        raise STTError("VoiceLab: insufficient credits (HTTP 402)")
    if not response.is_success:
        raise STTError(f"VoiceLab HTTP {response.status_code}")
    try:
        result = response.json()
    except ValueError as e:
        raise STTError("VoiceLab returned invalid JSON") from e
    if not isinstance(result, dict):
        raise STTError("VoiceLab returned an unexpected response")
    return result
