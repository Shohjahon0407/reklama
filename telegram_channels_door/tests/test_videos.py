import logging
from collections import namedtuple

from sqlalchemy import select

from db.models import FetchRun, Item, Media, Snapshot
from parser.channels import ChannelCfg
from parser.parse import parse_channel_page
from tests.conftest import load_fixture

VIDEO_POST = 1637  # small video the preview serves in s_uzumbank.html


def serve_uzumbank(tg):
    tg.page("/s/uzumbank", load_fixture("s_uzumbank.html"))
    tg.page("/s/uzumbank?before=1634", load_fixture("s_kunuz_before_1.html"))


async def run(env):
    env.store.sync_sources([ChannelCfg("uzumbank", "finance", tier="high")])
    return await env.runner.run_cycle("run-once")


def videos(env, *where):
    with env.store.Session() as s:
        return s.scalars(select(Media).where(Media.type == "video", *where).order_by(Media.id)).all()


def video_path(env, post_id=VIDEO_POST):
    with env.store.Session() as s:
        return s.scalar(
            select(Media.original_url).join(Item).where(Item.post_id == post_id, Media.type == "video")
        ).split("?")[0].replace("https://cdn4.telesco.pe", "")


async def test_videos_are_downloaded_after_posts(env):
    serve_uzumbank(env.tg)
    await run(env)
    vids = videos(env)
    assert vids and all(v.status == "stored" for v in vids if v.meta["downloadable"])
    for v in vids:
        if v.status == "stored":
            assert (env.settings.data_dir / v.local_path).exists() and v.local_path.endswith(".mp4")
            assert v.meta["downloaded_at"] and v.meta["attempts"] == 1
    # every video has its cover stored right away
    with env.store.Session() as s:
        covers = s.scalars(select(Media).where(Media.meta["kind"].as_string() == "video_thumb")).all()
        assert len(covers) == len(vids) and all(c.status == "stored" for c in covers)
        run_modes = [r.mode for r in s.scalars(select(FetchRun).order_by(FetchRun.id))]
    assert run_modes == ["run-once", "videos"]
    # downloading the video later is not an edit
    await run(env)
    with env.store.Session() as s:
        assert s.scalar(select(Snapshot).where(Snapshot.version > 1)) is None


async def test_video_over_limit_is_deferred_with_cover(env):
    env.settings.videos.max_mb = 0.00001  # ~10 bytes
    serve_uzumbank(env.tg)
    await run(env)
    vids = videos(env, Media.meta["downloadable"].as_boolean())
    assert vids and all(v.status == "deferred" and v.local_path is None for v in vids)
    assert all(v.meta["reason"].startswith("over") for v in vids)


async def test_slow_queue_does_not_hold_up_posts(env):
    env.settings.videos.budget_minutes = 0  # no time for videos in this cycle
    serve_uzumbank(env.tg)
    (_, status, stats), = await run(env)
    assert status == "ok" and stats.new_count == 20
    assert all(v.status == "queued" for v in videos(env, Media.meta["downloadable"].as_boolean()))
    with env.store.Session() as s:
        assert len(s.scalars(select(Snapshot)).all()) == 20
    assert not [u for u in env.tg.requests if u.split("?")[0].endswith(".mp4")]

    env.settings.videos.budget_minutes = 10
    await run(env)
    assert all(v.status == "stored" for v in videos(env, Media.meta["downloadable"].as_boolean()))


async def test_video_timeout_then_deferred(env):
    env.settings.videos.timeout_sec = 0.05
    env.settings.videos.max_attempts = 2
    serve_uzumbank(env.tg)
    env.tg.cdn_delay[".mp4"] = 1.0
    await run(env)
    vids = videos(env, Media.meta["downloadable"].as_boolean())
    assert all(v.status == "queued" and v.meta["attempts"] == 1 for v in vids)
    assert "timeout" in vids[0].meta["reason"]
    await run(env)
    vids = videos(env, Media.meta["downloadable"].as_boolean())
    assert all(v.status == "deferred" and v.meta["attempts"] == 2 for v in vids)


async def test_image_download_timeout(env):
    env.settings.media.timeout_sec = 0.05
    env.tg.cdn_delay[".jpg"] = 1.0
    serve_uzumbank(env.tg)
    (_, status, stats), = await run(env)
    assert stats.new_count == 20  # posts are stored even though their images timed out
    with env.store.Session() as s:
        photos = s.scalars(select(Media).where(Media.meta["kind"].as_string() == "photo")).all()
    assert photos and all(m.status == "failed" and "timeout" in m.meta["reason"] for m in photos)


async def test_expired_video_link_is_refreshed_from_embed(env):
    env.settings.videos.budget_minutes = 0
    serve_uzumbank(env.tg)
    await run(env)
    old_path = video_path(env)
    env.tg.cdn_status[old_path] = 403

    page = parse_channel_page(load_fixture("s_uzumbank.html"))
    block = next(p for p in page.posts if p.post_id == VIDEO_POST).block_html
    fresh_block = block.replace(old_path, "/file/fresh-link.mp4")
    env.tg.page(f"/uzumbank/{VIDEO_POST}?embed=1&mode=tme", f"<html><body>{fresh_block}</body></html>")

    env.settings.videos.budget_minutes = 10
    await env.runner.videos.drain("c1", budget_sec=None)
    with env.store.Session() as s:
        v = s.scalar(select(Media).join(Item).where(Item.post_id == VIDEO_POST, Media.type == "video"))
    assert v.status == "stored"
    assert v.original_url.startswith("https://cdn4.telesco.pe/file/fresh-link.mp4")


DiskUsage = namedtuple("DiskUsage", "total used free")


async def test_low_disk_stops_media_but_not_posts(env, monkeypatch, caplog):
    monkeypatch.setattr("parser.media.shutil.disk_usage", lambda _p: DiskUsage(100 * 2**30, 99 * 2**30, 2**30))
    serve_uzumbank(env.tg)
    with caplog.at_level(logging.WARNING):
        (_, status, stats), = await run(env)
    assert status == "ok" and stats.new_count == 20
    with env.store.Session() as s:
        assert len(s.scalars(select(Snapshot)).all()) == 20
        imgs = s.scalars(select(Media).where(Media.type == "image")).all()
    assert imgs and all(m.status == "skipped" and m.meta["reason"] == "low disk space" for m in imgs)
    assert all(v.status == "queued" for v in videos(env, Media.meta["downloadable"].as_boolean()))
    assert not [u for u in env.tg.requests if "telesco.pe" in u]
    warnings = [r.getMessage() for r in caplog.records if "media downloads are paused" in r.getMessage()]
    assert len(warnings) == 1  # logged once, not for every file
    assert not list((env.settings.data_dir / "media").rglob("*.jpg"))


async def test_fetch_deferred_on_request(env):
    env.settings.videos.max_mb = 0.00001
    serve_uzumbank(env.tg)
    await run(env)
    assert all(v.status == "deferred" for v in videos(env, Media.meta["downloadable"].as_boolean()))
    await env.runner.videos.drain("c2", include_deferred=True, mode="fetch-media")
    assert all(v.status == "stored" for v in videos(env, Media.meta["downloadable"].as_boolean()))
