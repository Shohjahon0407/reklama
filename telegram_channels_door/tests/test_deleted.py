"""check-deleted (parser/deleted.py): real embed pages saved from t.me as fixtures, FakeTelegram, no network."""

import sqlite3
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from db.models import Entity, Item, Media, Snapshot, utcnow
from parser.__main__ import App, build_parser, cmd_check_deleted
from parser.channels import ChannelCfg
from parser.deleted import check_deleted, classify_embed
from tests.conftest import load_fixture

EXISTS = load_fixture("embed_exists.html")  # t.me/kunuz/101775?embed=1, 2026-12-02
MISSING = load_fixture("embed_missing.html")  # t.me/kunuz/5101775?embed=1: "Post not found"
NO_CHANNEL = load_fixture("embed_no_channel.html")  # a username nobody has


class Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
async def kunuz(env):
    """The 20 posts of the kunuz fixture pages, collected the normal way; [(item_id, post_id)], newest first."""
    env.tg.page("/s/kunuz", load_fixture("s_kunuz.html"))
    env.tg.page("/s/kunuz?before=101740", load_fixture("s_kunuz_before_1.html"))
    env.store.sync_sources([ChannelCfg("kunuz", "news", tier="high")])
    await env.runner.run_cycle("run-once")
    with env.store.Session() as s:
        items = [tuple(r) for r in s.execute(select(Item.id, Item.post_id).order_by(Item.post_id.desc()))]
    env.tg.requests.clear()
    return items


def risky(items, level="high") -> list[dict]:
    return [{"item_id": i, "risk_level": level, "analysis_id": n} for n, (i, _) in enumerate(items, 1)]


def serve(env, post_id: int, html: str = "", status: int = 200) -> None:
    env.tg.page(f"/kunuz/{post_id}?embed=1", html, status)


def marks(env, item_id: str):
    with env.store.Session() as s:
        return s.execute(select(Item.deleted_at, Item.deleted_checked_at).where(Item.id == item_id)).one()


def set_marks(env, item_id: str, **values) -> None:
    with env.store.Session.begin() as s:
        s.execute(update(Item).where(Item.id == item_id).values(**values))


def evidence(env, item_id: str) -> dict:
    with env.store.Session() as s:
        snaps = s.scalars(select(Snapshot).where(Snapshot.item_id == item_id)).all()
        media = s.scalars(select(Media).where(Media.item_id == item_id, Media.status == "stored")).all()
        return {
            "snapshots": [(x.version, x.html_sha256) for x in snaps],
            "media": [(m.sha256, (env.settings.data_dir / m.local_path).read_bytes()) for m in media],
            "pages": [(env.settings.data_dir / x.page_path).exists() for x in snaps],
            "entities": s.scalar(select(func.count()).select_from(Entity).where(Entity.item_id == item_id)),
        }


async def run(env, items, **kw):
    sleeps = kw.pop("sleep", Sleeps())
    return await check_deleted(env.settings, env.store.Session, env.fetcher, risky(items), sleep=sleeps, **kw)


def test_live_embed_pages_decide_the_outcome():
    assert classify_embed(EXISTS) == ("exists", "kunuz/101775")
    assert classify_embed(MISSING) == ("deleted", "Post not found")
    assert classify_embed(NO_CHANNEL) == (
        "channel_missing", "Channel with username @zzqx_no_such_channel_8812 not found")
    assert classify_embed("<html><body>Too Many Requests</body></html>")[0] == "unknown"
    assert classify_embed(MISSING.replace("Post not found", "Something went wrong"))[0] == "unknown"
    assert classify_embed("")[0] == "unknown"


async def test_existing_post_is_only_stamped(env, kunuz):
    item, post_id = kunuz[0]
    serve(env, post_id, EXISTS)
    out = await run(env, [kunuz[0]])
    assert (out.checked, out.exists, out.deleted, out.unknown) == (1, 1, 0, 0)
    assert env.tg.requests == [f"https://t.me/kunuz/{post_id}?embed=1"]
    deleted_at, checked_at = marks(env, item)
    assert deleted_at is None and checked_at is not None and utcnow() - checked_at < timedelta(minutes=1)


async def test_deleted_post_is_marked_and_its_evidence_kept(env, kunuz):
    with env.store.Session() as s:
        item = s.scalar(select(Media.item_id).where(Media.status == "stored").limit(1))
    post_id = dict(kunuz)[item]
    before = evidence(env, item)
    assert before["media"] and before["snapshots"] and all(before["pages"])
    serve(env, post_id, MISSING)

    out = await run(env, [(item, post_id)])
    assert (out.checked, out.deleted, out.newly_deleted, out.exists) == (1, 1, 1, 0)
    deleted_at, checked_at = marks(env, item)
    assert deleted_at is not None and checked_at == deleted_at
    assert evidence(env, item) == before
    with env.store.Session() as s:
        assert s.get(Item, item).analysis_status == "pending"  # the core's queue is not touched

    out = await run(env, [(item, post_id)], force=True)  # still gone: the first time is kept
    assert (out.deleted, out.newly_deleted) == (1, 0)
    again_deleted, again_checked = marks(env, item)
    assert again_deleted == deleted_at and again_checked > checked_at
    assert evidence(env, item) == before


async def test_errors_and_unclear_pages_change_nothing(env, kunuz):
    (a, pa), (b, pb), (c, pc), (d, pd) = kunuz[:4]
    serve(env, pa, status=500)  # retried, then given up
    serve(env, pb, "<html><body>maintenance</body></html>")
    # pd is not served at all: FakeTelegram answers 404
    serve(env, pc, NO_CHANNEL)
    out = await run(env, [(a, pa), (b, pb), (d, pd), (c, pc)])
    assert (out.checked, out.unknown, out.channel_missing, out.deleted, out.exists) == (4, 3, 1, 0, 0)
    assert [st for _, st, _ in out.results] == ["unknown", "unknown", "unknown", "channel_missing"]
    assert out.stopped is None and out.requests == 4  # an unclear page is an answer: no 3 failures in a row
    for item in (a, b, c, d):
        assert marks(env, item) == (None, None)
    assert env.tg.requests.count(f"https://t.me/kunuz/{pa}?embed=1") == env.settings.http.max_retries + 1


async def test_a_missing_channel_is_asked_about_once_per_run(env, kunuz):
    posts = kunuz[:4]
    serve(env, posts[0][1], NO_CHANNEL)
    for _, post_id in posts[1:]:
        serve(env, post_id, EXISTS)
    sleeps = Sleeps()
    out = await run(env, posts, limit=1, sleep=sleeps)  # the other three need no look-up of their own
    assert (out.checked, out.channel_missing, out.requests, out.left_for_next_run) == (4, 4, 1, 0)
    assert env.tg.requests == [f"https://t.me/kunuz/{posts[0][1]}?embed=1"] and sleeps.calls == []
    assert {d for _, _, d in out.results} == {"Channel with username @zzqx_no_such_channel_8812 not found"}
    for item, _ in posts:
        assert marks(env, item) == (None, None)


async def test_the_run_stops_after_three_failures_in_a_row(env, kunuz):
    posts = kunuz[:5]
    for _, post_id in posts:
        serve(env, post_id, status=503)
    out = await run(env, posts)
    assert (out.checked, out.unknown, out.requests, out.left_for_next_run) == (3, 3, 3, 2)
    assert out.stopped == "3 HTTP/network failures in a row" and env.settings.deleted.max_consecutive_errors == 3
    assert {r.split("?")[0] for r in env.tg.requests} == {f"https://t.me/kunuz/{p}" for _, p in posts[:3]}
    for item, _ in posts:
        assert marks(env, item) == (None, None)

    serve(env, posts[1][1], EXISTS)  # one good answer resets the count
    out = await run(env, posts)
    assert (out.checked, out.unknown, out.exists, out.stopped) == (5, 4, 1, None)


async def test_the_limit_never_goes_above_the_cap(env, kunuz):
    for _, post_id in kunuz[:5]:
        serve(env, post_id, EXISTS)
    env.settings.deleted.max_per_run = 2
    out = await run(env, kunuz[:5], limit=-3)
    assert (out.checked, out.requests, out.left_for_next_run) == (0, 0, 5)
    out = await run(env, kunuz[:5])
    assert (out.checked, out.requests, out.left_for_next_run) == (2, 2, 3)
    for bad in ("0", "-3"):
        with pytest.raises(SystemExit) as e:
            build_parser().parse_args(["check-deleted", "--limit", bad])
        assert e.value.code == 2


async def test_recent_checks_are_skipped_unless_forced(env, kunuz):
    (a, pa), (b, pb) = kunuz[:2]
    now = utcnow()
    set_marks(env, a, deleted_checked_at=now - timedelta(hours=1))
    set_marks(env, b, deleted_checked_at=now - timedelta(hours=25))
    serve(env, pa, EXISTS)
    serve(env, pb, EXISTS)
    out = await run(env, [(a, pa), (b, pb)])
    assert (out.checked, out.skipped) == (1, 1)
    assert env.tg.requests == [f"https://t.me/kunuz/{pb}?embed=1"]
    out = await run(env, [(a, pa), (b, pb)], force=True)
    assert (out.checked, out.skipped) == (2, 0)


async def test_limit_order_and_three_seconds_between_requests(env, kunuz):
    for _, post_id in kunuz[:5]:
        serve(env, post_id, EXISTS)
    now = utcnow()
    set_marks(env, kunuz[0][0], deleted_checked_at=now - timedelta(hours=30))
    set_marks(env, kunuz[1][0], deleted_checked_at=now - timedelta(hours=50))
    items = [{"item_id": i, "risk_level": lvl, "analysis_id": n}
             for n, ((i, _), lvl) in enumerate(zip(kunuz[:5], ["high", "high", "medium", "medium", "high"]))]
    sleeps = Sleeps()
    out = await check_deleted(env.settings, env.store.Session, env.fetcher, items, limit=4, sleep=sleeps)
    assert sleeps.calls == [3, 3, 3] and env.settings.deleted.interval_sec == 3
    assert (out.checked, out.left_for_next_run) == (4, 1)
    # never checked first (high before medium), then the longest ago
    assert [c.item_id for c, _, _ in out.results] == [kunuz[4][0], kunuz[2][0], kunuz[3][0], kunuz[1][0]]

    env.settings.deleted.max_per_run = 2
    out = await run(env, kunuz[:5], limit=50, force=True)
    assert (out.checked, out.left_for_next_run) == (2, 3)


def test_shipped_settings_keep_the_etiquette():
    from parser.settings import DeletedSettings, load_settings

    assert load_settings().deleted == DeletedSettings(interval_sec=3, max_per_run=100, recheck_hours=24)


async def test_post_back_on_the_channel_keeps_deleted_at(env, kunuz, caplog):
    item, post_id = kunuz[0]
    gone = utcnow() - timedelta(days=3)
    set_marks(env, item, deleted_at=gone, deleted_checked_at=gone)
    serve(env, post_id, EXISTS)
    out = await run(env, [kunuz[0]])
    assert (out.exists, out.back) == (1, 1)
    deleted_at, checked_at = marks(env, item)
    assert deleted_at == gone and checked_at > gone
    assert "there again" in caplog.text


async def test_cli_reads_the_core_and_prints_a_summary(env, kunuz, tmp_path, monkeypatch, capsys):
    core = tmp_path / "core.db"
    con = sqlite3.connect(core)
    con.execute("CREATE TABLE current_analyses (id INTEGER, gate TEXT, item_id TEXT, risk_level TEXT)")
    rows = [(1, "telegram", kunuz[0][0], "high"), (2, "telegram", kunuz[1][0], "medium"),
            (3, "telegram", kunuz[2][0], "low"), (4, "telegram", "not-in-this-door", "high")]
    con.executemany("INSERT INTO current_analyses VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    monkeypatch.delenv("DATA_ROOT", raising=False)
    monkeypatch.setenv("YADRO_CORE_DB_URL", f"sqlite:///{core}")
    serve(env, kunuz[0][1], MISSING)
    serve(env, kunuz[1][1], EXISTS)
    app = App(env.settings)

    sleeps = Sleeps()
    assert await cmd_check_deleted(app, ["high", "medium"], None, False, fetcher=env.fetcher, sleep=sleeps) == 0
    out = capsys.readouterr().out
    assert "checked=2 deleted=1 (newly marked 1) exists=1 unknown=0" in out and "not_in_door=1" in out
    assert "requests=2" in out and "stopped early" not in out
    assert f"deleted         kunuz/{kunuz[0][1]}" in out
    assert sleeps.calls == [3]
    assert marks(env, kunuz[0][0])[0] is not None and marks(env, kunuz[2][0]) == (None, None)

    assert await cmd_check_deleted(app, ["high", "medium"], None, False, fetcher=env.fetcher, sleep=sleeps) == 0
    out = capsys.readouterr().out
    assert "checked=0" in out and "skipped=2 (checked within 24 h)" in out

    serve(env, kunuz[0][1], status=503)
    assert await cmd_check_deleted(app, ["high"], 500, True, fetcher=env.fetcher, sleep=sleeps) == 1
    out = capsys.readouterr().out
    assert "capped at deleted.max_per_run = 100" in out and "unknown=1" in out

    monkeypatch.setenv("YADRO_CORE_DB_URL", f"sqlite:///{tmp_path / 'none.db'}")
    assert await cmd_check_deleted(app, ["high"], None, False, fetcher=env.fetcher) == 0
    assert "no posts rated high" in capsys.readouterr().out

    other = tmp_path / "other.db"  # a database that is not core.db: a message, not a traceback
    con = sqlite3.connect(other)
    con.execute("CREATE TABLE something (x)")
    con.close()
    monkeypatch.setenv("YADRO_CORE_DB_URL", f"sqlite:///{other}")
    assert await cmd_check_deleted(app, ["high"], None, False, fetcher=env.fetcher) == 1
    assert "cannot read" in capsys.readouterr().err

    for _, post_id in kunuz[:5]:  # Telegram does not answer: the run stops, the CLI says so, exit 1
        serve(env, post_id, status=503)
    con = sqlite3.connect(core)
    con.executemany("INSERT INTO current_analyses VALUES (?, 'telegram', ?, 'high')",
                    [(10 + n, i) for n, (i, _) in enumerate(kunuz[2:5])])
    con.commit()
    con.close()
    monkeypatch.setenv("YADRO_CORE_DB_URL", f"sqlite:///{core}")
    assert await cmd_check_deleted(app, ["high"], None, True, fetcher=env.fetcher, sleep=sleeps) == 1
    out = capsys.readouterr().out
    assert "stopped early: 3 HTTP/network failures in a row" in out and "left_for_next_run=1" in out
    app.engine.dispose()

    args = build_parser().parse_args(["check-deleted", "--risk", "high", "--risk", "medium", "--limit", "5",
                                      "--force"])
    assert (args.risk, args.limit, args.force) == (["high", "medium"], 5, True)
    args = build_parser().parse_args(["check-deleted"])
    assert (args.risk, args.limit, args.force) == (None, None, False)
