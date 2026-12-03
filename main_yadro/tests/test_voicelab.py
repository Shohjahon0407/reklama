import uuid

import httpx
import pytest

from yadro.config import VoiceLabSTTSettings
from yadro.stt import build_chain
from yadro.stt.base import STTError
from yadro.stt.voicelab import VoiceLabSTT


async def test_voicelab_upload_and_poll(tmp_path):
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"fake audio")
    requests = []

    def respond(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer test-key"
        if request.method == "POST":
            assert request.url.path == "/v1/stt"
            uuid.UUID(request.headers["idempotency-key"])
            assert b"fake audio" in request.content
            return httpx.Response(202, json={"id": "stt_test", "status": "queued"})
        assert request.url.path == "/v1/stt/transcriptions/stt_test"
        return httpx.Response(200, json={"status": "completed", "transcript": "Salom",
                                          "language": "uz", "duration_ms": 1500})

    async def no_sleep(_):
        pass

    settings = VoiceLabSTTSettings()
    async with httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(respond)) as client:
        provider = VoiceLabSTT(settings, key="test-key", client=client, sleep=no_sleep)
        result = await provider.transcribe(path, "uz", None)
    assert (result.text, result.duration_sec, result.provider) == ("Salom", 1.5, "voicelab")
    assert [request.method for request in requests] == ["POST", "GET"]


def test_voice_lab_key_in_old_setting_routes_to_voicelab(settings, monkeypatch):
    monkeypatch.delenv("VOICELAB_API_KEY", raising=False)
    monkeypatch.setenv("AISHA_API_KEY", "vlk_test")
    settings.stt.providers = ["voicelab", "aisha"]
    assert [provider.name for provider in build_chain(settings)] == ["voicelab"]


@pytest.mark.parametrize("first_status", [402, 429])
async def test_voicelab_rotates_only_for_rejected_uploads_with_no_credit(tmp_path, monkeypatch, first_status):
    monkeypatch.delenv("VOICELAB_API_KEY", raising=False)
    for index in range(1, 5):
        suffix = str(index) if index > 1 else ""
        monkeypatch.setenv(f"AISHA_API_KEY{suffix}", f"vlk_test_{index}")
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"fake audio")
    requests = []

    def respond(request):
        slot = int(request.headers["authorization"][-1])
        requests.append((request.method, slot))
        if request.method == "GET":
            return httpx.Response(200, json={"status": "completed", "transcript": "Salom"})
        if slot < 4:
            return httpx.Response(first_status)
        return httpx.Response(202, json={"id": "stt_test"})

    async def no_sleep(_):
        pass

    settings = VoiceLabSTTSettings()
    async with httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(respond)) as client:
        provider = VoiceLabSTT(settings, client=client, sleep=no_sleep)
        if first_status == 429:
            with pytest.raises(STTError, match="HTTP 429"):
                await provider.transcribe(path, "uz", None)
            assert requests == [("POST", 1)]
        else:
            for _ in range(2):
                assert (await provider.transcribe(path, "uz", None)).text == "Salom"
            assert requests == [("POST", 1), ("POST", 2), ("POST", 3),
                                ("POST", 4), ("GET", 4), ("POST", 4), ("GET", 4)]
