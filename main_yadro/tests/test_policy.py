"""Channel tier queue policy: policy apply, the queue's own enforcement, reprocess --channel, old door DBs."""

import sqlite3
import uuid

import pytest
import yaml
from alembic import command
from sqlalchemy import select

from yadro import policy
from yadro.__main__ import main
from yadro.db.models import Analysis, QueueState
from yadro.db.session import alembic_config
from yadro.prefilter import find_ad_marker, policy_ad_marker
from yadro.triage import is_control
from tier_helpers import drop_tier_column, ensure_tier_column, set_tier

NEWS = "Toshkentda yangi bog' ochildi, aholi sayr qilmoqda."


def statuses(door) -> dict[str, str]:
    con = door.con()
    try:
        return dict(con.execute("SELECT id, analysis_status FROM items"))
    finally:
        con.close()


def tiered_door(door) -> dict[str, int]:
    """testkanal (id 1) off, news2 control, shop high."""
    ensure_tier_column(door.path)
    ids = {"off": 1, "control": door.add_source("news2", "news"), "high": door.add_source("shop", "retail")}
    set_tier(door.path, "testkanal", "off")
    set_tier(door.path, "news2", "control")
    set_tier(door.path, "shop", "high")
    return ids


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


def test_policy_ad_marker_adds_sponsor_markers_without_changing_analysis():
    for text in ("Yangi filial ochildi.\nHomiy: Uzum Bank", "Matn\n#homiy", "Material homiylik asosida tayyorlandi"):
        assert policy_ad_marker(text) == "homiy"
        assert find_ad_marker(text) is None  # the analysis keeps its own marker list
    assert policy_ad_marker("Yangilik matni.\nReklama") == "reklama"
    assert policy_ad_marker("Bugun (реклама) narxlar") == "reklama"
    assert policy_ad_marker("Homiy kompaniyalar haqida uzun maqola: ular ko'p yillardan beri ishlaydi") is None
    assert policy_ad_marker(NEWS) is None


def test_control_sample_is_about_ten_percent():
    p = policy.Policy(type("S", (), {"policy": type("P", (), {"control_sample_pct": 10})()})(), lambda: None)
    ids = [str(uuid.UUID(int=n * 7919 + 13)) for n in range(2000)]
    kept = sum(1 for i in ids if (p.quick(i, "control") or policy.Decision(False, "")).keep)
    assert 0.08 * len(ids) <= kept <= 0.12 * len(ids)
    assert all(p.quick(i, "high").keep for i in ids[:50])
    assert all(p.quick(i, "off") is None for i in ids[:50])
    assert all(p.quick(i, "off", override=True).keep for i in ids[:50])


def test_apply_skips_off_and_unsampled_control_keeps_markers_strong_and_high(app, door):
    tiers = tiered_door(door)
    off_plain = [door.add_item(f"{NEWS} {n}", source_id=tiers["off"]) for n in range(6)]
    off_marked = [door.add_item("Yangi kredit karta.\nReklama", source_id=tiers["off"]),
                  door.add_item("Yangi filial ochildi.\nHomiy: Uzum Bank", source_id=tiers["off"])]
    ctrl_plain = [door.add_item(f"{NEWS} nazorat {n}", source_id=tiers["control"]) for n in range(30)]
    ctrl_strong = [door.add_item(f"MELBET da 100% kafolat bilan yutuq {n}", source_id=tiers["control"])
                   for n in range(5)]
    high = [door.add_item(f"{NEWS} do'kon {n}", source_id=tiers["high"]) for n in range(4)]
    before = statuses(door)

    q = app.queue()
    est = policy.CostEstimator(app.Session, app.settings, app.knowledge)
    dry = policy.plan(q, q.policy, est)
    assert statuses(door) == before  # planning (= --dry-run) changes nothing
    changed = policy.apply(q, policy.plan(q, q.policy, est))
    st = statuses(door)

    assert all(st[i] == policy.SKIPPED for i in off_plain)
    assert all(st[i] == "pending" for i in off_marked + ctrl_strong + high)
    for i in ctrl_plain:
        assert st[i] == ("pending" if is_control(i, 10) else policy.SKIPPED)
    expected = len(off_plain) + sum(1 for i in ctrl_plain if not is_control(i, 10))
    assert changed == expected == len(dry.skip_ids)
    assert dry.before == len(before) and dry.after == len(before) - expected
    assert dry.tiers["high"].skip == 0 and dry.tiers["high"].keep == 4
    assert dry.tiers["off"].keep == 2


def test_cli_dry_run_changes_nothing_and_apply_does(cli, door, capsys):
    tiers = tiered_door(door)
    plain = door.add_item(NEWS, source_id=tiers["off"])
    marked = door.add_item("Chegirmalar haftaligi.\n#reklama", source_id=tiers["off"])
    assert cli(["policy", "apply", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "navbat (pending): 2 -> 1" in out and "taxminiy narx" in out
    assert door.status(plain) == door.status(marked) == "pending"
    assert cli(["policy", "apply"]) == 0
    assert "amalda o'zgartirildi 1" in capsys.readouterr().out
    assert door.status(plain) == policy.SKIPPED and door.status(marked) == "pending"
    assert cli(["stats"]) == 0
    assert "skipped_by_policy (kanal darajasi bo'yicha o'tkazilgan): 1" in capsys.readouterr().out


async def test_claim_skips_excluded_items_and_claims_overridden_ones(app, door):
    app.settings.policy.control_sample_pct = 0
    tiers = tiered_door(door)
    off_plain = door.add_item(NEWS, source_id=tiers["off"])
    off_marked = door.add_item("Yangi kredit karta.\nReklama", source_id=tiers["off"])
    unsampled = door.add_item(NEWS, source_id=tiers["control"])
    high = door.add_item(NEWS, source_id=tiers["high"])

    report = await app.runner().run_batch(20)
    st = statuses(door)
    assert st[off_plain] == st[unsampled] == policy.SKIPPED
    assert st[off_marked] == st[high] == "done"
    assert report.skipped_by_policy == 2 and report.claimed == report.done == 2
    with app.Session() as s:
        analysed = set(s.scalars(select(Analysis.item_id)))
    assert analysed == {off_marked, high}

    q = app.queue()
    q.set_override([off_plain])
    door.set_status(off_plain, "pending")
    assert [c.item_id for c in q.claim(10)] == [off_plain]
    with app.Session() as s:
        assert s.get(QueueState, ("telegram", off_plain)).policy_override is True


async def test_peek_and_pending_refs_leave_excluded_items_alone(app, door):
    tiers = tiered_door(door)
    off_plain = door.add_item(NEWS, source_id=tiers["off"])
    high = door.add_item(NEWS, source_id=tiers["high"])
    q = app.queue()
    assert q.peek(10) == [high]
    assert [r.item_id for r in q.pending_refs()] == [high]
    assert door.status(off_plain) == "pending"  # dry paths never write
    report = await app.runner().run_batch(10, dry_run=True)
    assert report.claimed == 1 and door.status(off_plain) == "pending"


def test_reprocess_channel_restores_skipped_items_and_they_get_analysed(cli, door, capsys):
    tiers = tiered_door(door)
    items = [door.add_item(f"{NEWS} {n}", source_id=tiers["off"]) for n in range(3)]
    other = door.add_item(NEWS, source_id=tiers["control"])
    door.set_status(other, policy.SKIPPED)
    assert cli(["run-once", "--limit", "10", "--allow-mock"]) == 0
    capsys.readouterr()
    assert all(door.status(i) == policy.SKIPPED for i in items)

    assert cli(["reprocess", "--channel", "@TestKanal", "--yes", "--allow-mock"]) == 0
    out = capsys.readouterr().out
    assert "3 ta element navbatga qaytadi (skipped_by_policy=3)" in out and "navbatga qaytarildi: 3" in out
    assert all(door.status(i) == "pending" for i in items) and door.status(other) == policy.SKIPPED

    assert cli(["run-once", "--limit", "10", "--allow-mock"]) == 0
    assert all(door.status(i) == "done" for i in items)
    assert door.status(other) == policy.SKIPPED

    assert cli(["reprocess", "--channel", "testkanal", "--include-done", "--yes", "--allow-mock"]) == 0
    out = capsys.readouterr().out
    assert "done=3" in out and all(door.status(i) == "pending" for i in items)
    assert cli(["reprocess", "--channel", "nosuchchannel", "--allow-mock"]) == 2


async def test_old_door_db_without_tier_column_treats_every_source_as_high(app, door):
    drop_tier_column(door.path)
    src = door.add_source("news2", "news")
    items = [door.add_item(f"{NEWS} {n}", source_id=src) for n in range(5)] + [door.add_item(NEWS)]
    q = app.queue()
    assert not q.reader.has_source_tier(**q.kw)
    assert {s["tier"] for s in q.reader.list_sources(**q.kw)} == {"high"}
    assert {r.source_tier for r in q.reader.list_pending(**q.kw)} == {"high"}
    assert {i.extras["source_tier"] for i in q.reader.load_items(items, **q.kw)} == {"high"}
    p = policy.plan(q, q.policy, policy.CostEstimator(app.Session, app.settings, app.knowledge))
    assert p.skip_ids == [] and not p.has_tier_column
    report = await app.runner().run_batch(10)
    assert report.claimed == 6 and report.skipped_by_policy == 0
    assert set(statuses(door).values()) == {"done"}


def test_reader_tiers_normalize_null_and_unknown_to_off(app, door):
    ensure_tier_column(door.path)
    door.add_source("a_high", "news")
    door.add_source("b_weird", "news")
    set_tier(door.path, "a_high", " HIGH ")
    set_tier(door.path, "b_weird", "sometimes")
    q = app.queue()
    tiers = {s["username"]: s["tier"] for s in q.reader.list_sources(**q.kw)}
    assert tiers == {"testkanal": "off", "a_high": "high", "b_weird": "off"}
    item = door.add_item(NEWS)
    ref = q.reader.list_pending(**q.kw)[0]
    assert (ref.item_id, ref.source_username, ref.source_tier) == (item, "testkanal", "off")


def test_migration_0004_up_and_down(tmp_path):
    url = f"sqlite:///{tmp_path / 'core.db'}"
    cfg = alembic_config(url)

    def cols(table):
        con = sqlite3.connect(tmp_path / "core.db")
        try:
            return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        finally:
            con.close()

    command.upgrade(cfg, "head")
    assert "policy_override" in cols("queue_state") and "signal_posts" in cols("funnel_nodes")
    con = sqlite3.connect(tmp_path / "core.db")
    con.execute("INSERT INTO queue_state (gate, item_id, attempts, policy_override) VALUES ('telegram', 'x', 0, 1)")
    con.commit()
    con.close()
    command.downgrade(cfg, "0003")
    assert "policy_override" not in cols("queue_state") and "signal_posts" not in cols("funnel_nodes")
    con = sqlite3.connect(tmp_path / "core.db")
    assert con.execute("SELECT item_id FROM queue_state").fetchall() == [("x",)]  # rows survive
    assert con.execute("SELECT COUNT(*) FROM current_analyses").fetchone() == (0,)  # the view still works
    con.close()
    command.upgrade(cfg, "head")
    assert "policy_override" in cols("queue_state")
    with sqlite3.connect(tmp_path / "core.db") as con:
        assert con.execute("SELECT version_num FROM alembic_version").fetchone() == ("0004",)
