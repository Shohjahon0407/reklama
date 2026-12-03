from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class TextPart:
    text: str


@dataclass(frozen=True)
class ImagePart:
    data: bytes
    mime: str
    sha256: str  # identifies the image in request hashes and logs


Part = TextPart | ImagePart


@dataclass
class LLMRequest:
    stage: str
    model: str
    system: str
    parts: list[Part]
    schema: dict  # JSON schema of the expected answer
    thinking_level: str | None = None
    max_output_tokens: int = 4096
    temperature: float | None = None


@dataclass
class Usage:
    tokens_in: int = 0  # all prompt tokens, cached ones included
    tokens_out: int = 0  # visible output
    thinking_tokens: int = 0  # billed as output
    cached_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(self.tokens_in + other.tokens_in, self.tokens_out + other.tokens_out,
                     self.thinking_tokens + other.thinking_tokens, self.cached_tokens + other.cached_tokens)


@dataclass
class ProviderResult:
    text: str
    usage: Usage
    model: str
    finish_reason: str | None = None
    raw: dict = field(default_factory=dict)


class ProviderError(Exception):
    """Base for provider failures."""


class TransientProviderError(ProviderError):
    """Worth retrying: rate limit, 5xx, network, timeout."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderUnavailableError(ProviderError):
    """The provider itself is unusable (auth, unknown model, quota, outage after retries).
    Not the item's fault: the batch stops and item attempts are not consumed."""


class RequestRejectedError(ProviderError):
    """This particular request was rejected (bad input); retrying the same request won't help."""


class ContentBlockedError(ProviderError):
    """The provider's safety system refused the prompt or the answer."""


class OutputTruncatedError(ProviderError):
    """The answer hit max_output_tokens."""


class InvalidOutputError(ProviderError):
    """The answer did not match the schema even after a repair attempt."""


class LLMProvider(Protocol):
    name: str

    async def generate(self, request: LLMRequest) -> ProviderResult: ...
