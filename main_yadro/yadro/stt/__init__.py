from __future__ import annotations

from yadro.config import Settings


def build_chain(settings: Settings, *, gemini_clients=None) -> list:
    """Configured STT providers that have credentials, in the configured order."""
    from yadro.stt.aisha import AishaSTT
    from yadro.stt.gemini_stt import GeminiSTT
    from yadro.stt.voicelab import VoiceLabSTT

    chain = []
    for name in settings.stt.providers:
        if name == "aisha":
            p = AishaSTT(settings.stt.aisha)
        elif name == "voicelab":
            p = VoiceLabSTT(settings.stt.voicelab)
        elif name == "gemini":
            p = GeminiSTT(settings.stt.gemini, settings.prices, clients=gemini_clients)
        else:
            raise ValueError(f"unknown STT provider {name!r} in settings.yaml")
        if p.available():
            chain.append(p)
    return chain
