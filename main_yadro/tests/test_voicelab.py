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


def _four_keys(monkeypatch):
    monkeypatch.delenv("VOICELAB_API_KEY", raising=False)
    for index in range(1, 5):
        monkeypatch.setenv(f"AISHA_API_KEY{str(index) if index > 1 else ''}", f"vlk_test_{index}")


async def _no_sleep(_):
    pass


async def test_voicelab_moves_on_when_the_job_reports_insufficient_credits(tmp_path, monkeypatch):
    """Production 2026-12-03: credential 1 had 7 credits; the upload is accepted (202) and the job fails
    with error.code insufficient_credits, so the other credentials (with credit) were never tried."""
    _four_keys(monkeypatch)
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"fake audio")
    requests, keys_used = [], []

    def respond(request):
        slot = int(request.headers["authorization"][-1])
        requests.append((request.method, slot))
        if request.method == "POST":
            keys_used.append(request.headers["idempotency-key"])
            return httpx.Response(202, json={"id": f"stt_{slot}", "status": "queued"})
        if slot == 1:
            return httpx.Response(200, json={"status": "failed", "error": {
                "code": "insufficient_credits", "details": {"available_credits": 7, "required_credits": 49}}})
        return httpx.Response(200, json={"status": "completed", "transcript": "Salom", "language": "uz"})

    settings = VoiceLabSTTSettings()
    async with httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(respond)) as client:
        provider = VoiceLabSTT(settings, client=client, sleep=_no_sleep)
        assert (await provider.transcribe(path, "uz", None)).text == "Salom"
        assert (await provider.transcribe(path, "uz", None)).text == "Salom"  # credential 1 is skipped now
    assert requests == [("POST", 1), ("GET", 1), ("POST", 2), ("GET", 2), ("POST", 2), ("GET", 2)]
    assert len(set(keys_used)) == len(keys_used)  # a fresh idempotency key per upload


async def test_voicelab_no_speech_is_an_empty_transcript(tmp_path):
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"music only")

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "stt_x", "status": "queued"})
        return httpx.Response(200, json={"status": "failed", "credits_status": "returned",
                                          "error": {"code": "no_speech_detected", "stage": "transcription"}})

    settings = VoiceLabSTTSettings()
    async with httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(respond)) as client:
        result = await VoiceLabSTT(settings, key="k", client=client, sleep=_no_sleep).transcribe(path, "uz", 12.0)
    assert (result.text, result.duration_sec, result.provider) == ("", 12.0, "voicelab")


async def test_voicelab_other_job_failures_name_the_code(tmp_path):
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"x")

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "stt_x"})
        return httpx.Response(200, json={"status": "failed", "error": {"code": "audio_unreadable"}})

    settings = VoiceLabSTTSettings()
    async with httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(STTError, match="audio_unreadable"):
            await VoiceLabSTT(settings, key="k", client=client, sleep=_no_sleep).transcribe(path, "uz", None)


async def test_voicelab_all_credentials_out_of_credit_raises(tmp_path, monkeypatch):
    _four_keys(monkeypatch)
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"x")

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "stt_x"})
        return httpx.Response(200, json={"status": "failed", "error": {"code": "insufficient_credits"}})

    settings = VoiceLabSTTSettings()
    async with httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(STTError, match="insufficient credits on all"):
            await VoiceLabSTT(settings, client=client, sleep=_no_sleep).transcribe(path, "uz", None)


async def test_voicelab_keeps_polling_through_running(tmp_path):
    """The API answers "running" (not only queued/processing) while it transcribes."""
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"x")
    states = iter(["queued", "processing", "running", "running", "completed"])

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "stt_x"})
        status = next(states)
        return httpx.Response(200, json={"status": status, **({"transcript": "Salom"} if status == "completed" else {})})

    settings = VoiceLabSTTSettings()
    async with httpx.AsyncClient(base_url=settings.base_url, transport=httpx.MockTransport(respond)) as client:
        assert (await VoiceLabSTT(settings, key="k", client=client, sleep=_no_sleep).transcribe(path, "uz", None)).text == "Salom"
