"""The v2 commands end to end through the CLI, on a temporary door and core (mock provider, no network)."""

import pytest
import yaml

from yadro.__main__ import main
from yadro_testkit import jpeg
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")


@pytest.fixture
def cli(tmp_path, door, settings, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "core_data_dir": str(settings.core_data_dir), "knowledge_dir": str(settings.knowledge_dir),
        "doors": {"telegram": {"data_dir": str(door.root)}},
        "llm": {"provider": "mock", "max_retries": 1, "backoff_base_sec": 0, "backoff_max_sec": 0,
                "stages": {k: v.model_dump() for k, v in settings.llm.stages.items()}},
        "prices": {k: v.model_dump() for k, v in settings.prices.items()},
        "triage": {"control_pct": 0},
    }))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    monkeypatch.delenv("YADRO_CORE_DB_URL", raising=False)
    return main


def test_scope_funnel_suggest_costs_and_stats(cli, door, capsys):
    algo = door.add_source("algotredinguzb", "fraud_invest", "UZB ALGOTREDING", 525)
    door.add_item("Bu saytda oyiga 1000$ daromat, @pickuz_bot", source_id=algo, forwarded_from="TRONPICK UZB",
                  entities=[{"type": "forward_source", "value": "PICKSAYTPULISHLASH", "raw": "TRONPICK UZB"},
                            {"type": "tg_username", "value": "@pickuz_bot", "raw": "@pickuz_bot"}])
    door.add_item("Toshkentda yangi do'kon ochildi, narxlar 50 000 so'mdan", images=[jpeg()])

    assert cli(["scope"]) == 0
    out = capsys.readouterr().out
    assert "algotredinguzb" in out and "sources: {" in out

    assert cli(["funnel", "rebuild"]) == 0
    assert "funnel rebuilt: 2 edges" in capsys.readouterr().out

    assert cli(["suggest-channels"]) == 0
    out = capsys.readouterr().out
    assert "Hali tekshirilmagan 1 ta nom" in out and "picksaytpulishlash" in out
    assert "bot   pickuz_bot" in out

    assert cli(["run-once", "--limit", "5", "--stratified", "--per-category", "1", "--allow-mock"]) == 0
    out = capsys.readouterr().out
    assert "stratified sample of 2 from 2 pending" in out and "costs #1: 2 analyses" in out

    assert cli(["costs"]) == 0
    assert "stratified" in capsys.readouterr().out
    assert cli(["stats"]) == 0
    out = capsys.readouterr().out
    assert "triage (tier, control):" in out
