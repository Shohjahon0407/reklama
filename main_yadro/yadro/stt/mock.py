from __future__ import annotations

from pathlib import Path

from yadro.stt.base import STTError, Transcript


class MockSTT:
    name = "mock"
    model = "mock-stt"

    def __init__(self, text: str = "Mock transkripsiya: chegirma 50 foiz, buyurtma bering.", fail: bool = False,
                 available: bool = True):
        self.text = text
        self.fail = fail
        self._available = available
        self.calls: list[Path] = []

    def available(self) -> bool:
        return self._available

    async def transcribe(self, path: Path, language: str | None, duration_sec: float | None) -> Transcript:
        self.calls.append(path)
        if self.fail:
            raise STTError("mock failure")
        return Transcript(self.text, language or "uz", duration_sec, self.name, self.model, cost_usd=0.0)
