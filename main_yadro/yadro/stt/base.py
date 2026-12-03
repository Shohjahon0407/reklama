from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass
class Transcript:
    text: str
    language: str | None
    duration_sec: float | None
    provider: str
    model: str | None = None
    cost_usd: float = 0.0
    raw: dict = field(default_factory=dict)


class STTError(Exception):
    pass


class STTProvider(Protocol):
    name: str
    model: str | None

    def available(self) -> bool: ...

    async def transcribe(self, path: Path, language: str | None, duration_sec: float | None) -> Transcript: ...
