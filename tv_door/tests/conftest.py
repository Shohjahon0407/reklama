import pytest

from tv.settings import AdSettings, Settings
from tv.store import open_db


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings(data_dir=tmp_path / "door2_data", env_file=tmp_path / "none.env",
                 ads=AdSettings(min_sec=4, max_sec=30, block_min_pieces=3))
    s.http.min_interval_sec = 0
    s.http.backoff_base_sec = 0
    s.capture.min_free_gb = 0
    return s


@pytest.fixture
def db(settings):
    return open_db(settings)
