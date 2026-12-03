import pytest

from yadro.app import App
from yadro.config import load_settings
from yadro.llm.mock import MockProvider
from yadro.stt.mock import MockSTT
from yadro_testkit import DoorDB, video_bytes, write_knowledge  # noqa: F401 (fixture)


@pytest.fixture
def door(tmp_path) -> DoorDB:
    return DoorDB(tmp_path / "door1_data")


@pytest.fixture
def settings(tmp_path, door, monkeypatch):
    monkeypatch.delenv("DOOR1_DATA_DIR", raising=False)
    monkeypatch.delenv("YADRO_CORE_DB_URL", raising=False)
    knowledge = write_knowledge(tmp_path / "knowledge")
    s = load_settings(core_data_dir=tmp_path / "core_data", knowledge_dir=knowledge,
                      doors={"telegram": {"data_dir": door.root}})
    s.llm.provider = "mock"
    s.analysis.mode = "full"
    s.llm.max_retries = 1
    s.llm.backoff_base_sec = 0
    s.llm.backoff_max_sec = 0
    s.llm.rpm = {}  # the Free Tier client-side limit would make tests sleep
    s.queue.concurrency = 2
    return s


@pytest.fixture
def mock_provider():
    return MockProvider()


@pytest.fixture
def mock_stt():
    return MockSTT()


@pytest.fixture
def app(settings, mock_provider, mock_stt):
    a = App(settings, provider="mock", allow_mock=True, stt_chain=[mock_stt])
    a._provider = mock_provider
    yield a
    a.close()
