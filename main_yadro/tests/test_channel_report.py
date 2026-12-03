"""channel-report: model-free per-channel report, recommendations, proposals and the dry-run policy summary."""

from datetime import datetime, timezone

import pytest
import yaml

from yadro import channel_report, policy
from yadro.__main__ import main
from yadro.db.models import Analysis
from yadro.llm.mock import MockProvider
from tier_helpers import ensure_tier_column, set_tier

NEWS = "Toshkentda yangi bog' ochildi, aholi sayr qilmoqda."


@pytest.fixture
def cli(tmp_path, door, settings, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "core_data_dir": str(settings.core_data_dir), "knowledge_dir": str(settings.knowledge_dir),
        "doors": {"telegram": {"data_dir": str(door.root)}},
        "llm": {"provider": "mock", "stages": {k: v.model_dump() for k, v in settings.llm.stages.items()}},
        "prices": {k: v.model_dump() for k, v in settings.prices.items()},
    }))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    monkeypatch.delenv("YADRO_CORE_DB_URL", raising=False)
    return main


def statuses(door) -> dict[str, str]:
    con = door.con()
    try:
        return dict(con.execute("SELECT id, analysis_status FROM items"))
    finally:
        con.close()


def analysed(app, item_id: str, risk: str, cost: float = 0.01, tier: str = "full") -> None:
    now = datetime.now(timezone.utc)
    with app.Session.begin() as s:
        s.add(Analysis(item_id=item_id, gate="telegram", trigger="queue", status="done", started_at=now,
                       finished_at=now, risk_level=risk, cost_usd=cost, triage_tier=tier))


@pytest.fixture
def channels(app, door):
    """testkanal: off news with a strong gambling post; shop: high, 50 quiet analyses; news2: control, a high."""
    ensure_tier_column(door.path)
    shop = door.add_source("shop", "retail", "Do'kon", 1500)
    news2 = door.add_source("news2", "news", "Yangiliklar 2", 90000)
    set_tier(door.path, "testkanal", "off")
    set_tier(door.path, "shop", "high")
    set_tier(door.path, "news2", "control")
    for n in range(9):
        door.add_item(f"{NEWS} {n}")
    door.add_item("1xbet promokod BONUS: ro'yxatdan o'ting")
    door.add_item("Yangi kredit karta.\nReklama")
    for n in range(50):
        analysed(app, door.add_item(f"{NEWS} do'kon {n}", source_id=shop, status="done"), "none")
    analysed(app, door.add_item("MELBET da tikish", source_id=news2, status="done"), "high")
    door.add_item(NEWS, source_id=news2)
    return {"shop": shop, "news2": news2}


def test_report_is_model_free_and_flags_what_needs_a_person(app, door, channels, mock_provider):
    q = app.queue()
    before = {r.item_id: door.status(r.item_id) for r in q.reader.list_pending(**q.kw)}
    rep = channel_report.build(app, q)
    assert mock_provider.calls == []  # no model call at all
    assert {r.item_id: door.status(r.item_id) for r in q.reader.list_pending(**q.kw)} == before  # nothing changed

    by = {c.username: c for c in rep.channels}
    kun = by["testkanal"]
    assert kun.tier == "off" and kun.considered == 11 and kun.ad_posts == 1 and kun.pending == 11
    assert kun.risky_strong_posts == 1 and "GAMBLING" in kun.risky_kinds
    assert kun.recommended == "off" and "o'chirmang" in kun.warning
    assert by["shop"].recommended == "off" and by["shop"].warning is None
    assert by["news2"].recommended == "high"  # a high analysis
    assert kun.cost == pytest.approx(11 * 0.01)  # measured average of the 51 analyses (all full, $0.01)

    md = rep.markdown
    for heading in ("## 1. Kanallar", "## 2. Prefilter signallari toifa bo'yicha", "## 3. Tavsiya etilgan daraja",
                    "## 4. Navbat siyosati ta'siri (dry-run)", "## 5. Takliflar", "## 6. Usul: narx taxmini"):
        assert heading in md
    assert "@shop: oxirgi 50 ta tahlil qilingan postda medium/high yo'q -> control yoki off ga o'tkazish" in md
    assert "@news2: control kanalda 1 ta high tahlil -> high ga ko'tarish" in md
    assert "o'chirmang — foydalanuvchi qarori kerak" in md
    assert "| @testkanal |" in md and "full: 51 ta tahlil, o'rtacha $0.01000" in md
    assert "navbat (pending): 12 -> " in md


def test_quiet_channel_needs_fifty_analyses(app, door, channels):
    analysed(app, door.add_item("Do'kon yangiligi", source_id=channels["shop"], status="done"), "medium")
    rep = channel_report.build(app, app.queue())
    assert not any(p.startswith("@shop") for p in rep.proposals)  # the newest analysis is medium


def test_cli_writes_the_report_and_prints_the_dry_run_summary(cli, door, channels, settings, capsys, monkeypatch):
    calls = []

    async def no_model(self, request):
        calls.append(request)
        raise AssertionError("channel-report must not call a model")

    monkeypatch.setattr(MockProvider, "generate", no_model)
    before = statuses(door)
    assert cli(["channel-report"]) == 0
    out = capsys.readouterr().out
    assert calls == []
    files = list((settings.core_data_dir / "reports").glob("channel_report_*.md"))
    assert len(files) == 1 and files[0].read_text(encoding="utf-8").startswith("# Kanallar hisoboti")
    assert f"hisobot: {files[0]}" in out
    assert "Navbat siyosati (dry-run: hech narsa o'zgarmadi):" in out
    assert statuses(door) == before and policy.SKIPPED not in before.values()
