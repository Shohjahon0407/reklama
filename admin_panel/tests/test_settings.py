from pathlib import Path

from panel.settings import PANEL_ROOT, load_settings

SOLID_ADD = PANEL_ROOT.parent


def test_defaults_point_at_main_yadro():
    s = load_settings()
    assert s.door1_db == SOLID_ADD / "main_yadro" / "door1_data" / "door1.db"
    assert s.core_db == SOLID_ADD / "main_yadro" / "core_data" / "core.db"
    assert s.knowledge_dir == SOLID_ADD / "main_yadro" / "knowledge"
    assert s.logs_dir == PANEL_ROOT / "logs"
    assert all(p.is_absolute() for p in (s.door1_data_dir, s.core_db, s.knowledge_dir, s.logs_dir))
    assert not s.sandbox


def test_environment_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("PANEL_DOOR1_DATA_DIR", "../main_yadro/core_data/sandbox/door1_data")
    monkeypatch.setenv("PANEL_CORE_DB", str(tmp_path / "core.db"))
    monkeypatch.setenv("PANEL_PORT", "8090")
    s = load_settings()
    assert s.door1_data_dir == SOLID_ADD / "main_yadro" / "core_data" / "sandbox" / "door1_data"
    assert s.core_db == tmp_path / "core.db"
    assert s.port == 8090
    assert s.sandbox


def test_overrides_win_and_resolve(tmp_path):
    s = load_settings(door1_data_dir=tmp_path / "d", port=9000, host=None)
    assert (s.door1_data_dir, s.port, s.host) == (tmp_path / "d", 9000, "127.0.0.1")
    assert load_settings(knowledge_dir="x").knowledge_dir == (PANEL_ROOT / "x").resolve()
    assert isinstance(load_settings().door1_data_dir, Path)
