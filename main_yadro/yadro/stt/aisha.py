"""Aisha STT (Uzbek/Russian/English speech to text), https://aisha.group/en/api-documentation/speech-to-text

Short audio: POST /api/v1/stt/post/ (multipart `audio`, `language`), answer has `transcript`.
Long audio: POST /api/v2/stt/post/ -> {id, task_id}; poll GET /task-status/{task_id}/?instance_id={id}
until `result.transcript` is present.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import httpx

from yadro.config import AishaSettings
from yadro.stt.base import STTError, Transcript

_FAILED = {"FAILURE", "FAILED", "ERROR", "REVOKED"}


class AishaSTT:
    name = "aisha"
    model = None

    def __init__(self, cfg: AishaSettings, key: str | None = None, client: httpx.AsyncClient | None = None,
                 sleep=asyncio.sleep):
        self.cfg = cfg
        self.key = key if key is not None else os.environ.get("AISHA_API_KEY")
        self._client = client
        self._sleep = sleep

    def available(self) -> bool:
        return bool(self.key and not self.key.strip().startswith("vlk_"))

    def _http(self) -> httpx.AsyncClient:
        return self._client or httpx.AsyncClient(base_url=self.cfg.base_url, timeout=self.cfg.timeout_sec)

    async def transcribe(self, path: Path, language: str | None, duration_sec: float | None) -> Transcript:
        if not self.key:
            raise STTError("AISHA_API_KEY is not set")
        lang = language if language in ("uz", "ru", "en") else "uz"
        headers = {"X-Api-Key": self.key}
        client = self._http()
        try:
            data = {"language": lang, "has_diarization": "false", "has_offset": "false"}
            files = {"audio": (path.name, path.read_bytes(), "audio/mpeg")}
            if duration_sec is not None and duration_sec <= self.cfg.sync_max_sec:
                r = await client.post("/api/v1/stt/post/", data=data, files=files, headers=headers)
                body = _json(r)
                text = body.get("transcript")
                if text is None:
                    raise STTError(f"unexpected response: {str(body)[:300]}")
                return Transcript(text, lang, body.get("duration") or duration_sec, self.name, raw=body)
            r = await client.post("/api/v2/stt/post/", data=data, files=files, headers=headers)
            body = _json(r)
            task_id, instance_id = body.get("task_id"), body.get("id")
            if not task_id or instance_id is None:
                raise STTError(f"unexpected response: {str(body)[:300]}")
            deadline = time.monotonic() + self.cfg.timeout_sec
            while time.monotonic() < deadline:
                await self._sleep(self.cfg.poll_interval_sec)
                r = await client.get(f"/task-status/{task_id}/", params={"instance_id": instance_id}, headers=headers)
                st = _json(r)
                result = st.get("result") or {}
                if isinstance(result, dict) and result.get("transcript") is not None:
                    return Transcript(result["transcript"], lang, duration_sec, self.name, raw=st)
                if str(st.get("status", "")).upper() in _FAILED:
                    raise STTError(f"transcription failed: {str(st)[:300]}")
            raise STTError(f"transcription not ready after {self.cfg.timeout_sec}s")
        finally:
            if self._client is None:
                await client.aclose()


def _json(r: httpx.Response) -> dict:
    if r.status_code == 402:
        raise STTError("Aisha: insufficient balance (HTTP 402)")
    if r.status_code >= 400:
        raise STTError(f"Aisha HTTP {r.status_code}: {r.text[:300]}")
    try:
        return r.json()
    except ValueError as e:
        raise STTError(f"Aisha: not JSON: {r.text[:200]}") from e
