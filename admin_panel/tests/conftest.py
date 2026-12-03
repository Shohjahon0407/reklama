import shutil

import pytest
from fastapi.testclient import TestClient

from builder import Fixture
from panel.app import create_app
from panel.settings import load_settings

ORIGIN = {"Origin": "http://testserver"}
ENV_VARS = ("PANEL_DOOR1_DATA_DIR", "PANEL_CORE_DB", "PANEL_KNOWLEDGE_DIR", "PANEL_LOGS_DIR", "PANEL_CHANNELS_YAML",
            "PANEL_HOST", "PANEL_PORT", "PANEL_USER", "PANEL_PASSWORD", "DOOR1_DATA_DIR", "DOOR1_DATABASE_URL",
            "DOOR1_SETTINGS", "YADRO_CORE_DB_URL", "YADRO_SETTINGS", "DATA_ROOT")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(scope="session")
def template(tmp_path_factory) -> Fixture:
    return Fixture(tmp_path_factory.mktemp("template")).build()


@pytest.fixture
def fx(template, tmp_path) -> Fixture:
    """A private copy of the fixture databases and files for one test."""
    root = tmp_path / "fx"
    shutil.copytree(template.root, root, symlinks=True)
    return Fixture(root, now=template.now)


@pytest.fixture
def settings(fx):
    return load_settings(door1_data_dir=fx.door_dir, core_db=fx.core_db, knowledge_dir=fx.knowledge,
                         logs_dir=fx.logs, channels_yaml=fx.channels_yaml)


@pytest.fixture
def client(settings):
    return TestClient(create_app(settings))
