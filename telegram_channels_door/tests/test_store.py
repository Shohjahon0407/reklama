from sqlalchemy import func, select

from db.models import Entity, FetchRun, Item, Media, Snapshot, Source
from parser.channels import ChannelCfg
from tests.conftest import load_fixture

KUNUZ_EDITED_POST = 101759
KUNUZ_ORIGINAL = "Samarqanddagi yasama jinoyat işi"


def serve_kunuz(tg, html=None):
    tg.page("/s/kunuz", html or load_fixture("s_kunuz.html"))
    tg.page("/s/kunuz?before=101740", load_fixture("s_kunuz_before_1.html"))


def count(env, model, *where):
    with env.store.Session() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


async def run(env, mode="run-once"):
    env.store.sync_sources([ChannelCfg("kunuz", "news", tier="high")])
    results = await env.runner.run_cycle(mode)
    return results[0]


async def test_first_run_stores_everything(env):
    serve_kunuz(env.tg)
    username, status, stats = await run(env)
    assert (username, status) == ("kunuz", "ok")
    assert stats.new_count == 20 and stats.pages_fetched == 2

    with env.store.Session() as s:
        src = s.scalar(select(Source))
        assert (src.status, src.title, src.subscribers, src.last_post_id) == ("ok", "Kun.uz | Rasmiy kanal", 71200, 101759)
        items = s.scalars(select(Item)).all()
        assert len(items) == 20
        for it in items:
            assert it.gate == "telegram" and it.analysis_status == "pending"
            assert it.url == f"https://t.me/kunuz/{it.post_id}" and it.external_ref == f"kunuz/{it.post_id}"
            assert it.posted_at.tzinfo is not None and it.fetched_at.tzinfo is not None
            assert it.content_hash and len(it.snapshots) == 1
            snap = it.snapshots[0]
            assert snap.version == 1 and snap.html.startswith("<div class=\"tgme_widget_message")
            assert snap.page_url == "https://t.me/s/kunuz" and snap.page_sha256
            assert (env.settings.data_dir / snap.page_path).exists()
            for m in it.media:
                if m.status == "stored":
                    assert not m.local_path.startswith("/")
                    assert (env.settings.data_dir / m.local_path).exists() and len(m.sha256) == 64
        video = s.scalar(select(Media).where(Media.type == "video"))
        assert video.status == "deferred" and video.local_path is None and video.duration_sec
        assert video.meta["downloadable"] is False and video.meta["reason"] == "Media is too big"
        thumbs = s.scalars(select(Media).where(Media.type == "image")).all()
        assert all(m.status == "stored" for m in thumbs)
        assert s.scalar(select(func.count()).select_from(Entity).where(Entity.type == "tg_username")) > 0

        run_row = s.scalar(select(FetchRun))
        assert (run_row.status, run_row.new_count, run_row.username) == ("ok", 20, "kunuz")
        assert run_row.finished_at >= run_row.started_at


async def test_second_run_creates_no_duplicates(env):
    serve_kunuz(env.tg)
    await run(env)
    files_before = sorted(p.name for p in (env.settings.data_dir / "media").rglob("*.*"))
    _, status, stats = await run(env)
    assert status == "ok" and stats.new_count == 0 and stats.edited_count == 0
    assert stats.unchanged_count == 20
    assert count(env, Item) == 20
    assert count(env, Snapshot) == 20
    assert count(env, FetchRun) == 2
    assert sorted(p.name for p in (env.settings.data_dir / "media").rglob("*.*")) == files_before
    # incremental run stops at the cursor: only the newest page was fetched
    assert stats.pages_fetched == 1


async def test_edit_adds_snapshot_and_keeps_history(env):
    serve_kunuz(env.tg)
    await run(env)
    with env.store.Session() as s:
        item = s.scalar(select(Item).where(Item.post_id == KUNUZ_EDITED_POST))
        item.analysis_status = "done"
        s.commit()

    html = load_fixture("s_kunuz.html").replace(KUNUZ_ORIGINAL, "TAHRIR QILINGAN MATN")
    serve_kunuz(env.tg, html)
    _, _, stats = await run(env)
    assert stats.edited_count == 1 and stats.unchanged_count == 19

    with env.store.Session() as s:
        item = s.scalar(select(Item).where(Item.post_id == KUNUZ_EDITED_POST))
        assert item.is_edited is True
        assert item.analysis_status == "pending"
        assert item.text.startswith("TAHRIR QILINGAN MATN")
        v1, v2 = item.snapshots
        assert (v1.version, v2.version) == (1, 2)
        assert KUNUZ_ORIGINAL in v1.html and KUNUZ_ORIGINAL in v1.state["text"]
        assert "TAHRIR QILINGAN MATN" in v2.html
        assert v1.content_hash != v2.content_hash == item.content_hash
        others = s.scalars(select(Item).where(Item.post_id != KUNUZ_EDITED_POST)).all()
        assert not any(i.is_edited for i in others)
    assert count(env, Item) == 20


async def test_new_cdn_links_to_same_files_are_not_edits(env):
    serve_kunuz(env.tg)
    await run(env)
    html = load_fixture("s_kunuz.html").replace("https://cdn4.telesco.pe/file/", "https://cdn5.telesco.pe/file/v2")
    serve_kunuz(env.tg, html)
    env.tg.cdn_override = {}
    # The same bytes must come back for the renamed paths.
    original = env.tg.cdn_bytes
    env.tg.cdn_bytes = lambda url: original(url.copy_with(path=url.path.replace("/file/v2", "/file/")))
    _, _, stats = await run(env)
    assert stats.edited_count == 0 and stats.unchanged_count == 20
    assert count(env, Snapshot) == 20


async def test_views_are_updated(env):
    serve_kunuz(env.tg)
    await run(env)
    html = load_fixture("s_kunuz.html").replace(
        '<span class="tgme_widget_message_views">2.16K</span>', '<span class="tgme_widget_message_views">9.99K</span>'
    )
    serve_kunuz(env.tg, html)
    await run(env)
    with env.store.Session() as s:
        assert s.scalar(select(Item.views).where(Item.post_id == KUNUZ_EDITED_POST)) == 9990


async def test_preview_disabled_and_missing_channels_are_logged_not_fatal(env):
    env.tg.page("/s/closedch", status=302, headers={"Location": "https://t.me/closedch"})
    env.tg.page("/closedch", load_fixture("info_kunuz.html"))
    env.tg.page("/s/nosuchch", status=302, headers={"Location": "https://t.me/nosuchch"})
    env.tg.page("/nosuchch", load_fixture("info_paymeuz.html"))
    serve_kunuz(env.tg)
    env.store.sync_sources([ChannelCfg("closedch", tier="high"), ChannelCfg("nosuchch", tier="high"),
                            ChannelCfg("kunuz", tier="high")])
    results = await env.runner.run_cycle("run-once")
    assert [(u, st) for u, st, _ in results] == [("closedch", "skipped"), ("nosuchch", "skipped"), ("kunuz", "ok")]
    with env.store.Session() as s:
        statuses = dict(s.execute(select(Source.username, Source.status)).all())
    assert statuses == {"closedch": "preview_disabled", "nosuchch": "not_found", "kunuz": "ok"}
    assert count(env, Item) == 20


async def test_broken_channel_does_not_stop_cycle(env):
    env.tg.page("/s/brokench", status=500)
    serve_kunuz(env.tg)
    env.store.sync_sources([ChannelCfg("brokench", tier="high"), ChannelCfg("kunuz", tier="high")])
    results = await env.runner.run_cycle("run-once")
    assert [(u, st) for u, st, _ in results] == [("brokench", "error"), ("kunuz", "ok")]
    with env.store.Session() as s:
        broken = s.scalar(select(Source).where(Source.username == "brokench"))
        assert broken.status == "error" and broken.last_post_id is None and "HTTP 500" in broken.last_error
        run_row = s.scalar(select(FetchRun).where(FetchRun.username == "brokench"))
        assert run_row.status == "error" and run_row.finished_at is not None


async def test_failed_post_keeps_cursor_below_it(env, monkeypatch):
    serve_kunuz(env.tg)
    original = env.store.insert_new

    def flaky(source_id, post, *a, **kw):
        if post.post_id == 101750:
            raise RuntimeError("disk full")
        return original(source_id, post, *a, **kw)

    monkeypatch.setattr(env.store, "insert_new", flaky)
    _, status, stats = await run(env)
    assert status == "partial" and stats.new_count == 19
    with env.store.Session() as s:
        assert s.scalar(select(Source.last_post_id)) == 101749

    monkeypatch.setattr(env.store, "insert_new", original)
    _, status, stats = await run(env)
    assert status == "ok" and stats.new_count == 1
    assert count(env, Item) == 20


async def test_first_run_respects_max_posts(env):
    env.settings.backfill.max_posts = 5
    serve_kunuz(env.tg)
    _, _, stats = await run(env)
    assert stats.new_count == 5
    with env.store.Session() as s:
        assert sorted(s.scalars(select(Item.post_id))) == list(range(101755, 101760))


async def test_album_ids_move_the_cursor(env):
    env.tg.page("/s/spotuz", load_fixture("s_spotuz.html"))
    env.tg.page("/s/spotuz?before=41412", load_fixture("s_kunuz_before_1.html"))
    env.store.sync_sources([ChannelCfg("spotuz", tier="high")])
    await env.runner.run_cycle("run-once")
    with env.store.Session() as s:
        album = s.scalar(select(Item).where(Item.post_id == 41412))
        assert album.raw_meta["group_ids"] == [41412, 41413, 41414, 41415, 41416, 41417]
        assert len(album.media) == 6
        assert s.scalar(select(Source.last_post_id)) == 41431


async def test_incremental_run_does_not_pull_in_posts_outside_first_window(env):
    env.settings.backfill.max_posts = 5
    serve_kunuz(env.tg)
    await run(env)
    _, _, stats = await run(env)
    assert stats.new_count == 0 and stats.unchanged_count == 5
    assert count(env, Item) == 5
