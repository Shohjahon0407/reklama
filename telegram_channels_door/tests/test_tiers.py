"""Channel tiers: high every cycle with videos, control every tiers.control_interval_hours without videos,
off never requested. FakeTelegram records every URL, so "no request" is checked literally."""

import asyncio
import json
import signal
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from sqlalchemy import func, select

from db.models import FetchRun, Item, Media, ScanCycle, Snapshot, Source
from db.session import alembic_config
from parser import __main__ as cli
from parser.__main__ import App, build_parser, cmd_backfill, cmd_purge_media
from parser.channels import ChannelCfg, ChannelConfigError, load_channels, parse_channels, set_tier_in_file
from parser.deleted import check_deleted
from parser.manage import add_channel, purge_media_report, set_tier
from parser.media import CONTROL_VIDEO_REASON
from parser.scans import ScanQueue
from parser.settings import DOOR_ROOT
from tests.conftest import load_fixture

CHANNELS = """\
# Watched channels (comment kept)
channels:
  # news
  - username: kunuz
    category: news
    tier: high
  - username: daryo   # inline comment
    category: news

  # finance
  - username: uzumbank
    category: finance
    tier: control   # checked twice a day
  - username: closedch
    tier: off
"""


def serve(tg):
    tg.page("/s/kunuz", load_fixture("s_kunuz.html"))
    tg.page("/s/kunuz?before=101740", load_fixture("s_kunuz_before_1.html"))
    tg.page("/s/uzumbank", load_fixture("s_uzumbank.html"))
    tg.page("/s/uzumbank?before=1634", load_fixture("s_kunuz_before_1.html"))


def requested(env, channel: str) -> list[str]:
    return [u for u in env.tg.requests if f"t.me/s/{channel}" in u or f"t.me/{channel}/" in u
            or u.rstrip("/").endswith(f"t.me/{channel}")]


def video_rows(env, channel: str) -> list[Media]:
    with env.store.Session() as s:
        return s.scalars(select(Media).join(Item).where(Item.external_ref.like(f"{channel}/%"),
                                                        Media.type == "video").order_by(Media.id)).all()


def sources(env) -> dict[str, Source]:
    with env.store.Session() as s:
        return {x.username: x for x in s.scalars(select(Source))}


@pytest.fixture
def listed(env):
    env.settings.channels_path.write_text(CHANNELS, encoding="utf-8")
    env.store.sync_sources(load_channels(env.settings.channels_path))
    serve(env.tg)
    return env


# ---- channels.yaml ----

def test_yaml_tiers_missing_is_off_unknown_is_an_error():
    cfg = {c.username: c for c in parse_channels(CHANNELS)}
    assert {u: c.tier for u, c in cfg.items()} == {
        "kunuz": "high", "daryo": "off", "uzumbank": "control", "closedch": "off"}
    assert parse_channels("channels:\n  - kunuz\n")[0].tier == "off"
    assert parse_channels("channels:\n  - username: kunuz\n    tier: 'off'\n")[0].tier == "off"
    with pytest.raises(ChannelConfigError, match=r"@kunuz: unknown tier 'medium'"):
        parse_channels("channels:\n  - username: kunuz\n    tier: medium\n")
    with pytest.raises(ChannelConfigError, match="@daryo"):
        parse_channels("channels:\n  - username: kunuz\n  - username: daryo\n    tier: on\n")


def test_shipped_channels_yaml_still_loads():
    chans = load_channels(DOOR_ROOT / "config" / "channels.yaml")
    assert chans and all(c.tier in ("high", "control", "off") for c in chans)


def test_sync_writes_tier_as_given(env):
    env.store.sync_sources([ChannelCfg("kunuz", tier="high"), ChannelCfg("daryo", active=False, tier="control"),
                            ChannelCfg("uzumbank")])
    got = {u: (s.tier, s.is_active) for u, s in sources(env).items()}
    assert got == {"kunuz": ("high", True), "daryo": ("control", False), "uzumbank": ("off", True)}
    assert [s.username for s in env.store.collected_sources()] == ["kunuz"]
    env.store.sync_sources([ChannelCfg("kunuz", tier="off"), ChannelCfg("daryo", tier="control"),
                            ChannelCfg("uzumbank", tier="high")])
    assert [s.username for s in env.store.collected_sources()] == ["daryo", "uzumbank"]


# ---- collection ----

async def test_cycle_never_requests_off_channels_and_control_only_when_due(listed, caplog):
    env = listed
    with caplog.at_level(logging.INFO, logger="parser.runner"):
        results = await env.runner.run_cycle("daemon")
    assert sorted(u for u, _, _ in results) == ["kunuz", "uzumbank"]
    assert requested(env, "kunuz") and requested(env, "uzumbank")
    assert requested(env, "daryo") == [] and requested(env, "closedch") == []
    assert any("off, no requests: 2 (daryo, closedch)" in r.getMessage() for r in caplog.records)

    # control was fetched just now: not due again; high is
    env.tg.requests.clear()
    results = await env.runner.run_cycle("daemon")
    assert [u for u, _, _ in results] == ["kunuz"]
    assert requested(env, "uzumbank") == []

    src = sources(env)["uzumbank"]
    env.store.update_source(src.id, last_fetched_at=datetime.now(timezone.utc) - timedelta(hours=5))
    assert [s.username for s in env.runner.due_sources()] == ["kunuz"]
    env.store.update_source(src.id, last_fetched_at=datetime.now(timezone.utc) - timedelta(hours=6, minutes=1))
    assert [s.username for s in env.runner.due_sources()] == ["kunuz", "uzumbank"]
    env.settings.tiers.control_interval_hours = 12
    assert [s.username for s in env.runner.due_sources()] == ["kunuz"]

    # an off source handed over explicitly still gets nothing
    env.tg.requests.clear()
    off = env.store.get_source("closedch")
    assert await env.runner.run_cycle("backfill", sources=[off]) == []
    assert env.tg.requests == []


async def test_immediate_scan_uses_all_collected_tiers_and_stores_avatar(listed):
    env = listed
    control = env.store.get_source("uzumbank")
    env.store.update_source(control.id, last_fetched_at=datetime.now(timezone.utc))
    assert [source.username for source in env.runner.due_sources()] == ["kunuz"]

    queue = ScanQueue(env.store.Session)
    scan_id, created = queue.request()
    assert created and queue.request() == (scan_id, False)

    async def runner():
        return env.runner, env.fetcher

    fake_app = type("App", (), {"store": env.store, "sync_channels": lambda self: None, "runner": staticmethod(runner)})()
    await cli.cmd_manual_scan(fake_app, scan_id)

    assert requested(env, "uzumbank") and not requested(env, "closedch")
    assert not queue.pending()
    with env.store.Session() as db:
        state = db.get(ScanCycle, scan_id)
        assert state.status == "done" and state.checked_channels == state.total_channels == 2
        assert state.active_posts == 0 and state.request_key is None
        assert state.new_posts > 0
        assert db.scalar(select(func.count()).select_from(Item).where(Item.analysis_status == "pending")) > 0
        source = env.store.get_source("kunuz")
        assert source.avatar_path and (env.settings.data_dir / source.avatar_path).is_file()


async def test_scan_publishes_active_posts_during_media_collection(listed, monkeypatch):
    env = listed
    preparing = asyncio.Event()
    resume = asyncio.Event()
    original = env.runner._store_media

    async def wait_for_media(post, videos):
        preparing.set()
        await resume.wait()
        return await original(post, videos)

    monkeypatch.setattr(env.runner, "_store_media", wait_for_media)
    task = asyncio.create_task(env.runner.run_cycle("run-once", sources=[env.store.get_source("kunuz")]))

    async def live_counts():
        while True:
            with env.store.Session() as db:
                found = db.scalar(select(ScanCycle).where(ScanCycle.active_posts > 0))
                if found:
                    return found.active_posts, found.new_posts
            await asyncio.sleep(0.05)

    try:
        await asyncio.wait_for(preparing.wait(), 3)
        active, saved = await asyncio.wait_for(live_counts(), 3)
        assert active > 0 and saved == 0
    finally:
        resume.set()
        await asyncio.wait_for(task, 5)
    with env.store.Session() as db:
        result = db.scalar(select(ScanCycle))
        assert result.status == "done" and result.active_posts == 0 and result.new_posts > 0


async def test_daemon_wakes_for_manual_scan_between_cycles(env, monkeypatch):
    loop = asyncio.get_running_loop()
    handlers = {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, callback: handlers.update({sig: callback}))
    automatic = asyncio.Event()
    manual = asyncio.Event()
    queue = ScanQueue(env.store.Session)

    async def regular(app, mode):
        automatic.set()

    async def collect(app, request_id):
        assert queue.begin(request_id, "manual", 0)
        queue.finish(request_id, "done")
        manual.set()

    monkeypatch.setattr(cli, "cmd_run_once", regular)
    monkeypatch.setattr(cli, "cmd_manual_scan", collect)
    task = asyncio.create_task(cli.cmd_daemon(env, 60))
    try:
        await asyncio.wait_for(automatic.wait(), 1)
        queue.request()
        await asyncio.wait_for(manual.wait(), 3)
    finally:
        handlers[signal.SIGTERM]()
        await asyncio.wait_for(task, 2)


async def test_control_tier_stores_images_but_never_videos(listed):
    env = listed
    await env.runner.run_cycle("run-once")
    vids = video_rows(env, "uzumbank")
    served = [v for v in vids if v.meta["downloadable"]]
    assert served and all(v.status == "skipped" and v.meta["reason"] == CONTROL_VIDEO_REASON
                          and v.local_path is None for v in served)
    assert not [u for u in env.tg.requests if u.split("?")[0].endswith(".mp4")]
    assert env.store.video_jobs(("queued", "deferred")) == []
    with env.store.Session() as s:
        covers = s.scalars(select(Media).join(Item).where(Item.external_ref.like("uzumbank/%"),
                                                          Media.meta["kind"].as_string() == "video_thumb")).all()
        photos = s.scalars(select(Media).join(Item).where(Item.external_ref.like("uzumbank/%"),
                                                          Media.meta["kind"].as_string() == "photo")).all()
        modes = [r.mode for r in s.scalars(select(FetchRun).order_by(FetchRun.id))]
    assert covers and all(c.status == "stored" for c in covers)
    assert photos and all(p.status == "stored" for p in photos)
    assert "videos" not in modes  # the queue had nothing to do


async def test_video_queue_skips_control_and_off_and_resumes_on_high(env):
    env.settings.videos.budget_minutes = 0
    serve(env.tg)
    env.store.sync_sources([ChannelCfg("uzumbank", tier="high")])
    await env.runner.run_cycle("run-once")
    queued = [v.id for v in video_rows(env, "uzumbank") if v.status == "queued"]
    assert queued

    for tier in ("control", "off"):
        env.store.sync_sources([ChannelCfg("uzumbank", tier=tier)])
        env.tg.requests.clear()
        assert await env.runner.videos.drain("c", budget_sec=None) is None
        assert await env.runner.videos.drain("c", budget_sec=None, include_deferred=True, mode="fetch-media") is None
        assert env.tg.requests == []
        assert [v.id for v in video_rows(env, "uzumbank") if v.status == "queued"] == queued

    env.store.sync_sources([ChannelCfg("uzumbank", tier="high")])
    await env.runner.videos.drain("c", budget_sec=None)
    assert all(v.status == "stored" for v in video_rows(env, "uzumbank") if v.id in queued)


async def test_backfill_of_an_off_channel_is_refused(listed, capsys):
    app = App(listed.settings)
    assert await cmd_backfill(app, "daryo", None, None) == 2
    assert "Set a tier first" in capsys.readouterr().err
    assert await cmd_backfill(app, "nosuchch", None, None) == 2
    assert "add-channel" in capsys.readouterr().err
    assert app.store.get_source("nosuchch") is None
    app.engine.dispose()


async def test_check_deleted_skips_off_channels(listed):
    env = listed
    await env.runner.run_cycle("run-once")
    with env.store.Session() as s:
        item_id = s.scalar(select(Item.id).where(Item.external_ref.like("kunuz/%")))
    set_tier(env.settings, env.store, "kunuz", "off")
    env.tg.requests.clear()
    out = await check_deleted(env.settings, env.store.Session, env.fetcher,
                              [{"item_id": item_id, "risk_level": "high"}])
    assert (out.off_tier, out.requests, out.checked) == (1, 0, 0)
    assert env.tg.requests == []


# ---- set-tier ----

def journal(env) -> list[dict]:
    return [json.loads(line) for line in env.settings.actions_log.read_text(encoding="utf-8").splitlines()]


def test_set_tier_edits_yaml_db_and_journal(listed):
    env = listed
    res = set_tier(env.settings, env.store, "@Daryo", "control", actor="cli:test")
    assert (res.username, res.old_tier, res.tier, res.changed) == ("daryo", "off", "control", True)
    res = set_tier(env.settings, env.store, "uzumbank", "high", actor="cli:test")
    assert (res.old_tier, res.changed) == ("control", True)
    res = set_tier(env.settings, env.store, "kunuz", "off", actor="cli:test")
    expected = (CHANNELS
                .replace("    category: news\n\n", "    category: news\n    tier: control\n\n")
                .replace("tier: control   # checked", "tier: high   # checked")
                .replace("    tier: high\n  - username: daryo", "    tier: off\n  - username: daryo"))
    assert env.settings.channels_path.read_text(encoding="utf-8") == expected
    got = {u: (s.tier, s.is_active) for u, s in sources(env).items()}
    assert got == {"kunuz": ("off", True), "daryo": ("control", True), "uzumbank": ("high", True),
                   "closedch": ("off", True)}

    assert set_tier(env.settings, env.store, "kunuz", "off", actor="cli:test").changed is False
    lines = journal(env)
    assert [(e["action"], e["username"], e["old_tier"], e["new_tier"], e["ok"]) for e in lines] == [
        ("set_tier", "daryo", "off", "control", True), ("set_tier", "uzumbank", "control", "high", True),
        ("set_tier", "kunuz", "high", "off", True), ("set_tier", "kunuz", "off", "off", True)]
    assert lines[0]["actor"] == "cli:test" and lines[0]["error"] is None
    assert datetime.fromisoformat(lines[0]["at"]).tzinfo is not None

    # reversible: back to where it started, byte for byte except the line daryo gained
    set_tier(env.settings, env.store, "kunuz", "high", actor="cli:test")
    set_tier(env.settings, env.store, "uzumbank", "control", actor="cli:test")
    set_tier(env.settings, env.store, "daryo", "off", actor="cli:test")
    assert env.settings.channels_path.read_text(encoding="utf-8") == CHANNELS.replace(
        "    category: news\n\n", "    category: news\n    tier: off\n\n")


def test_set_tier_errors_change_nothing_and_are_journaled(listed):
    env = listed
    before = env.settings.channels_path.read_bytes()
    with pytest.raises(ChannelConfigError, match="add-channel"):
        set_tier(env.settings, env.store, "nosuchch", "high", actor="cli:test")
    with pytest.raises(ChannelConfigError, match="unknown tier"):
        set_tier(env.settings, env.store, "kunuz", "medium", actor="cli:test")
    assert env.settings.channels_path.read_bytes() == before
    assert sources(env)["kunuz"].tier == "high"
    lines = journal(env)
    assert [(e["username"], e["ok"]) for e in lines] == [("nosuchch", False), ("kunuz", False)]
    assert all(e["error"] for e in lines)


def test_set_tier_in_file_other_forms(tmp_path):
    path = tmp_path / "channels.yaml"
    path.write_text("channels:\n  - kunuz\n  - username: daryo\n    tier: off\n    tier: high\n", encoding="utf-8")
    with pytest.raises(ChannelConfigError, match="by hand"):
        set_tier_in_file(path, "kunuz", "high")
    assert set_tier_in_file(path, "daryo", "control") == ("high", True)  # duplicate keys collapse to one
    assert path.read_text(encoding="utf-8") == "channels:\n  - kunuz\n  - username: daryo\n    tier: control\n"


def test_set_tier_cli_parser():
    args = build_parser().parse_args(["set-tier", "kunuz", "control"])
    assert (args.command, args.username, args.tier) == ("set-tier", "kunuz", "control")
    with pytest.raises(SystemExit):
        build_parser().parse_args(["set-tier", "kunuz", "medium"])


# ---- add-channel ----

def test_add_channel_cli_requires_tier(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["add-channel", "kunuz"])
    assert "--tier" in capsys.readouterr().err
    args = build_parser().parse_args(["add-channel", "kunuz", "--tier", "high"])
    assert args.tier == "high"


async def test_add_channel_writes_tier_and_off_is_not_probed(env):
    env.tg.page("/s/kunuz", load_fixture("s_kunuz.html"))
    res = await add_channel(env.settings, env.store, "kunuz", "news", "cli:test", fetcher=env.fetcher, tier="control")
    assert (res.ok, res.tier, res.probe_status) == (True, "control", "ok")
    env.tg.requests.clear()
    res = await add_channel(env.settings, env.store, "daryo", None, "cli:test", fetcher=env.fetcher, tier="off")
    assert (res.ok, res.probe_status) == (True, None)
    assert env.tg.requests == []
    assert env.settings.channels_path.read_text(encoding="utf-8") == (
        "channels:\n  - username: kunuz\n    category: news\n    tier: control\n"
        "  - username: daryo\n    tier: off\n")
    assert {u: s.tier for u, s in sources(env).items()} == {"kunuz": "control", "daryo": "off"}
    # re-adding with another tier changes the tier line only
    res = await add_channel(env.settings, env.store, "kunuz", probe=False, tier="high")
    assert (res.reason, load_channels(env.settings.channels_path)[0].tier) == ("already_listed", "high")
    bad = await add_channel(env.settings, env.store, "uzumbank", probe=False, tier="medium")
    assert (bad.ok, bad.reason) == (False, "invalid_tier")


# ---- purge-media (report only) ----

async def test_purge_media_dry_run_reports_and_never_deletes(env, capsys):
    serve(env.tg)
    env.store.sync_sources([ChannelCfg("uzumbank", tier="high"), ChannelCfg("kunuz", tier="high")])
    await env.runner.run_cycle("run-once")
    env.store.sync_sources([ChannelCfg("uzumbank", tier="off"), ChannelCfg("kunuz", tier="high")])

    with env.store.Session() as s:
        rows = s.execute(select(Media.local_path, Media.type).join(Item)
                         .where(Item.external_ref.like("uzumbank/%"), Media.local_path.is_not(None))).all()
    vids = {p for p, t in rows if t == "video"}
    everything = {p for p, _ in rows}
    size = lambda paths: sum((env.settings.data_dir / p).stat().st_size for p in paths)  # noqa: E731
    assert vids

    r = purge_media_report(env.settings, env.store, "off", videos_only=True)
    assert (r.files + r.shared_files, r.bytes + r.shared_bytes) == (len(vids), size(vids))
    assert [(u.username, u.files, u.bytes) for u in r.channels] == [("uzumbank", len(vids), size(vids))]
    r = purge_media_report(env.settings, env.store, "off")
    assert (r.files + r.shared_files, r.bytes + r.shared_bytes) == (len(everything), size(everything))
    assert purge_media_report(env.settings, env.store, "control").channels == []

    files_before = sorted(p for p in (env.settings.data_dir / "media").rglob("*") if p.is_file())
    app = App(env.settings)
    assert cmd_purge_media(app, "off", True, dry_run=True) == 0
    out = capsys.readouterr().out
    rv = purge_media_report(env.settings, env.store, "off", videos_only=True)
    assert "nothing deleted" in out and "uzumbank" in out
    assert f"would free: {rv.files} file(s)" in out and f"({rv.bytes} bytes)" in out
    assert cmd_purge_media(app, "off", True, dry_run=False) == 2
    assert "deletion is not enabled" in capsys.readouterr().err
    app.engine.dispose()
    assert sorted(p for p in (env.settings.data_dir / "media").rglob("*") if p.is_file()) == files_before
    args = build_parser().parse_args(["purge-media", "--tier", "off", "--videos-only", "--dry-run"])
    assert (args.tier, args.videos_only, args.dry_run) == ("off", True, True)


# ---- migration ----

async def test_migration_0003_up_and_down_keeps_rows(env):
    serve(env.tg)
    env.store.sync_sources([ChannelCfg("kunuz", tier="high")])
    await env.runner.run_cycle("run-once")
    db = env.settings.data_dir / "door1.db"

    def counts():
        with sqlite3.connect(db) as con:
            return {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                    for t in ("sources", "items", "media", "snapshots", "entities", "fetch_runs")}

    def columns():
        with sqlite3.connect(db) as con:
            return [r[1] for r in con.execute("PRAGMA table_info(sources)")]

    before = counts()
    assert before["items"] == 20 and "tier" in columns()
    env.engine.dispose()
    cfg = alembic_config(env.settings.db_url)
    command.downgrade(cfg, "0002")
    assert "tier" not in columns() and counts() == before
    command.upgrade(cfg, "head")
    assert "tier" in columns() and counts() == before
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT tier FROM sources").fetchall() == [(None,)]  # NULL reads as off
    with env.store.Session() as s:
        assert s.scalar(select(func.count()).select_from(Snapshot)) == 20
