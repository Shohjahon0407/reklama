"""Speech to text with Gemini.

A dedicated transcription model (name containing "transcribe") is called with an audio transcription
config. Any other model name is used as a general multimodal model that is asked for a verbatim
transcript; its cost comes from the token usage. On 2026-12-02 `gemini-3.5-transcribe` answered 404 for
this project's key, so settings.yaml points at gemini-3.5-flash-lite."""

from __future__ import annotations

import re
from functools import partial
from pathlib import Path

from google.genai import errors, types

from yadro.config import GeminiSTTSettings, Price
from yadro.llm.base import ProviderUnavailableError, Usage
from yadro.llm.gemini_provider import GeminiClients, _SAFETY, api_key
from yadro.llm.pricing import llm_cost, minutes_cost
from yadro.stt.base import STTError, Transcript

_NON_SPEECH = re.compile(r"<[^>]{1,30}>|\[[^\]]{1,30}\]|\((?:music|musiqa|noise|shovqin|silence)[^)]{0,20}\)|"
                        r"\b\d{1,2}:\d{2}(?::\d{1,2})?\b", re.IGNORECASE)


def clean_transcript(text: str) -> str:
    """Drops markers such as <noise>, [music] or bare timestamps the model emits for non-speech."""
    out = _NON_SPEECH.sub(" ", text or "")
    out = re.sub(r"[ \t]+", " ", out).strip()
    return out if re.search(r"[^\W\d_]", out) else ""


PROMPT = ("Transcribe all speech in this audio verbatim, in the language actually spoken (Uzbek, Russian or "
          "other), without translating, summarising or correcting it. Keep numbers, prices, names and "
          "phone numbers exactly as said. Output only the transcript text; output nothing if there is no "
          "speech.")


class GeminiSTT:
    name = "gemini"

    def __init__(self, cfg: GeminiSTTSettings, prices: dict[str, Price], client=None, *, clients=None):
        self.cfg = cfg
        self.model = cfg.model
        self.prices = prices
        self._client = client
        self._clients = clients or GeminiClients(client=client)

    def available(self) -> bool:
        return self._client is not None or bool(api_key())

    async def transcribe(self, path: Path, language: str | None, duration_sec: float | None) -> Transcript:
        try:
            return await self._clients.call(self.model, partial(self._transcribe, path, language, duration_sec))
        except (errors.APIError, ProviderUnavailableError) as e:
            raise STTError(f"Gemini transcription failed: {e}") from e

    async def _transcribe(self, path: Path, language: str | None, duration_sec: float | None, client) -> Transcript:
        if "transcribe" not in self.model:
            return await self._via_prompt(client, path, language, duration_sec)
        codes = list(self.cfg.language_codes)
        if language == "ru" and "ru-RU" in codes:
            codes = ["ru-RU"] + [c for c in codes if c != "ru-RU"]
        audio = path.read_bytes()
        try:
            resp = await client.aio.models.generate_content(
                model=self.model,
                contents=[types.Part.from_bytes(data=audio, mime_type="audio/mpeg")],
                config=types.GenerateContentConfig(
                    audio_transcription_config=types.AudioTranscriptionConfig(language_codes=codes)),
            )
            text = resp.text or ""
        except errors.APIError as e:
            if getattr(e, "code", None) not in (400, 404):
                raise
            text = await self._via_interactions(client, path, codes)
        return Transcript(text.strip(), language, duration_sec, self.name, self.model,
                          cost_usd=minutes_cost(self.prices, self.model, duration_sec or 0.0))

    async def _via_prompt(self, client, path: Path, language: str | None, duration_sec: float | None) -> Transcript:
        hint = {"ru": " The speech is probably Russian.", "uz": " The speech is probably Uzbek."}.get(language or "", "")
        resp = await client.aio.models.generate_content(
            model=self.model,
            contents=[types.Part.from_bytes(data=path.read_bytes(), mime_type="audio/mpeg"), PROMPT + hint],
            config=types.GenerateContentConfig(
                safety_settings=_SAFETY, max_output_tokens=8192,
                thinking_config=types.ThinkingConfig(thinking_level="MINIMAL")),
        )
        um = resp.usage_metadata
        usage = Usage(tokens_in=(um.prompt_token_count or 0) if um else 0,
                      tokens_out=(um.candidates_token_count or 0) if um else 0,
                      thinking_tokens=(um.thoughts_token_count or 0) if um else 0,
                      cached_tokens=(um.cached_content_token_count or 0) if um else 0)
        return Transcript(clean_transcript(resp.text or ""), language, duration_sec, self.name, self.model,
                          cost_usd=llm_cost(self.prices, self.model, usage),
                          raw={"tokens_in": usage.tokens_in, "tokens_out": usage.tokens_out})

    async def _via_interactions(self, client, path: Path, codes: list[str]) -> str:
        uploaded = await client.aio.files.upload(file=str(path))
        interaction = await client.aio.interactions.create(
            model=self.model, input=[uploaded],
            generation_config={"transcription_config": {"language_codes": codes}},
        )
        return getattr(interaction, "output_text", "") or ""
