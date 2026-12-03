from pathlib import Path

from sqlalchemy import select, update

from db.models import Item, Snapshot
from main_yadro.core_contract import CoreInput
from main_yadro.readers.door1 import get_pending_items
from parser.channels import ChannelCfg
from tests.conftest import load_fixture


async def collect_kunuz(env, html=None):
    env.tg.page("/s/kunuz", html or load_fixture("s_kunuz.html"))
    env.tg.page("/s/kunuz?before=101740", load_fixture("s_kunuz_before_1.html"))
    env.store.sync_sources([ChannelCfg("kunuz", "news", tier="high")])
    await env.runner.run_cycle("run-once")


async def test_get_pending_items_returns_core_input(env):
    await collect_kunuz(env)
    items = get_pending_items(limit=100, data_dir=env.settings.data_dir)
    assert len(items) == 20
    assert all(isinstance(i, CoreInput) for i in items)

    by_url = {i.url: i for i in items}
    photo_post = by_url["https://t.me/kunuz/101759"]
    assert photo_post.gate == "telegram"
    assert photo_post.source == {"platform": "telegram", "username": "kunuz",
                                 "title": "Kun.uz | Rasmiy kanal", "subscribers": 71200}
    assert photo_post.text.startswith("Samarqanddagi")
    assert photo_post.posted_at.tzinfo is not None and photo_post.fetched_at.tzinfo is not None
    (m,) = photo_post.media
    assert Path(m.local_path).is_absolute() and Path(m.local_path).exists()
    assert Path(m.local_path).is_relative_to(env.settings.data_dir)
    assert m.type == "image" and len(m.sha256) == 64

    video_post = by_url["https://t.me/kunuz/101758"]
    assert [m.type for m in video_post.media] == ["image"]  # only the stored thumbnail, not the big video
    assert any(e.type == "tg_link" and e.value == "https://t.me/kunuz" for e in video_post.entities)


async def test_only_pending_and_latest_snapshot(env):
    await collect_kunuz(env)
    with env.store.Session() as s:
        s.execute(update(Item).where(Item.post_id != 101759).values(analysis_status="done"))
        s.commit()
    html = load_fixture("s_kunuz.html").replace("Samarqanddagi yasama", "Tahrirlangan yasama")
    await collect_kunuz(env, html)

    (item,) = get_pending_items(limit=10, data_dir=env.settings.data_dir)
    assert item.text.startswith("Tahrirlangan")
    with env.store.Session() as s:
        latest = s.scalar(select(Snapshot.id).where(Snapshot.item_id == item.item_id, Snapshot.version == 2))
    assert item.evidence_snapshot_id == str(latest)


async def test_limit_and_empty(env, tmp_path):
    await collect_kunuz(env)
    assert len(get_pending_items(limit=3, data_dir=env.settings.data_dir)) == 3
    with env.store.Session() as s:
        s.execute(update(Item).values(analysis_status="processing"))
        s.commit()
    assert get_pending_items(limit=10, data_dir=env.settings.data_dir) == []
