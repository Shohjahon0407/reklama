"""Watch-list changes shared by the CLI and the admin panel (parser/manage.py, channels.yaml editing)."""

import pytest
from sqlalchemy import select

from tests.conftest import load_fixture
from db.models import Source
from parser.channels import ChannelConfigError, load_channels, set_active_in_file
from parser.manage import add_channel, set_channel_active

CHANNELS = """\
# Watched channels (comment kept)
channels:
  # news
  - username: kunuz
    category: news
  - username: daryo   # inline comment
    category: news

  # finance
  - username: uzumbank
    category: finance
    active: false
"""


@pytest.fixture
def listed(env):
    env.settings.channels_path.write_text(CHANNELS, encoding="utf-8")
    env.store.sync_sources(load_channels(env.settings.channels_path))
    return env


def sources(env) -> dict[str, Source]:
    with env.store.Session() as s:
        return {x.username: x for x in s.scalars(select(Source))}


async def test_add_channel_probes_then_lists_it(env):
    env.tg.page("/s/kunuz", load_fixture("s_kunuz.html"))
    res = await add_channel(env.settings, env.store, "https://t.me/Kunuz", "news", "panel:Ali",
                            fetcher=env.fetcher)
    assert (res.ok, res.reason, res.username, res.probe_status) == (True, "added", "kunuz", "ok")
    assert [(c.username, c.category, c.active) for c in load_channels(env.settings.channels_path)] == [
        ("kunuz", "news", True)]
    src = sources(env)["kunuz"]
    assert (src.id, src.added_by, src.is_active) == (res.source_id, "panel:Ali", True)


async def test_add_channel_refuses_missing_private_and_invalid(env):
    env.tg.page("/s/nosuchch", status=302, headers={"Location": "https://t.me/nosuchch"})
    env.tg.page("/nosuchch", load_fixture("info_paymeuz.html"))
    missing = await add_channel(env.settings, env.store, "nosuchch", fetcher=env.fetcher)
    private = await add_channel(env.settings, env.store, "https://t.me/+AbCdEf", fetcher=env.fetcher)
    invalid = await add_channel(env.settings, env.store, "a-b", fetcher=env.fetcher)
    bad_category = await add_channel(env.settings, env.store, "kunuz", "news\n  active: false",
                                     fetcher=env.fetcher)
    assert [r.reason for r in (missing, private, invalid, bad_category)] == [
        "not_found", "private_link", "invalid", "invalid_category"]
    assert not any(r.ok for r in (missing, private, invalid, bad_category))
    assert not env.settings.channels_path.exists()
    assert sources(env) == {}


async def test_add_channel_keeps_preview_disabled_channels(env):
    env.tg.page("/s/closedch", status=302, headers={"Location": "https://t.me/closedch"})
    env.tg.page("/closedch", load_fixture("info_kunuz.html"))
    res = await add_channel(env.settings, env.store, "closedch", fetcher=env.fetcher)
    assert (res.ok, res.probe_status) == (True, "preview_disabled")
    assert "closedch" in sources(env)


async def test_add_channel_unreachable_telegram_adds_nothing(env):
    env.tg.page("/s/kunuz", status=503)
    res = await add_channel(env.settings, env.store, "kunuz", fetcher=env.fetcher)
    assert (res.ok, res.reason) == (False, "probe_failed")
    assert sources(env) == {}


async def test_re_adding_an_inactive_channel_switches_it_on_in_the_file(listed):
    env = listed
    res = await add_channel(env.settings, env.store, "uzumbank", probe=False)
    assert (res.ok, res.reason, res.reactivated) == (True, "already_listed", True)
    cfg = {c.username: c for c in load_channels(env.settings.channels_path)}
    assert cfg["uzumbank"].active is True
    # the next daemon sync must not switch it off again
    env.store.sync_sources(load_channels(env.settings.channels_path))
    assert sources(env)["uzumbank"].is_active is True


def test_deactivate_edits_only_that_entry(listed):
    env = listed
    res = set_channel_active(env.settings, env.store, "@daryo", False)
    assert (res.username, res.active, res.changed, res.appended) == ("daryo", False, True, False)
    text = env.settings.channels_path.read_text(encoding="utf-8")
    assert text == CHANNELS.replace("    category: news\n\n", "    category: news\n    active: false\n\n")
    assert sources(env)["daryo"].is_active is False
    assert sources(env)["kunuz"].is_active is True


def test_activate_removes_the_active_line(listed):
    env = listed
    res = set_channel_active(env.settings, env.store, "uzumbank", True)
    assert res.changed
    assert env.settings.channels_path.read_text(encoding="utf-8") == CHANNELS.replace("    active: false\n", "")
    assert sources(env)["uzumbank"].is_active is True


def test_setting_the_same_state_changes_nothing(listed):
    env = listed
    before = env.settings.channels_path.read_bytes()
    assert set_channel_active(env.settings, env.store, "kunuz", True).changed is False
    assert env.settings.channels_path.read_bytes() == before


def test_channel_only_in_the_database_is_written_to_the_file(listed):
    env = listed
    env.store.add_source("spotuz", "business_news", "cli:test")  # e.g. added by `backfill`
    res = set_channel_active(env.settings, env.store, "spotuz", False)
    assert res.appended
    cfg = {c.username: c for c in load_channels(env.settings.channels_path)}
    assert (cfg["spotuz"].category, cfg["spotuz"].active) == ("business_news", False)
    assert sources(env)["spotuz"].is_active is False
    assert env.settings.channels_path.read_text(encoding="utf-8").startswith(CHANNELS)


def test_unknown_channel_is_an_error(listed):
    with pytest.raises(ChannelConfigError, match="not in the watch list"):
        set_channel_active(listed.settings, listed.store, "nosuchch", False)


def test_entries_in_other_forms_are_not_rewritten(tmp_path):
    path = tmp_path / "channels.yaml"
    path.write_text("channels:\n  - kunuz\n  - {username: daryo}\n", encoding="utf-8")
    with pytest.raises(ChannelConfigError, match="by hand"):
        set_active_in_file(path, "kunuz", False)
    assert path.read_text(encoding="utf-8") == "channels:\n  - kunuz\n  - {username: daryo}\n"


def test_quoted_and_link_usernames_are_found(tmp_path):
    path = tmp_path / "channels.yaml"
    path.write_text("channels:\n  - username: '@Kunuz'\n  - username: https://t.me/daryo\n    category: news\n",
                    encoding="utf-8")
    assert set_active_in_file(path, "daryo", False) == (True, False)
    assert set_active_in_file(path, "kunuz", False) == (True, False)
    assert path.read_text(encoding="utf-8") == ("channels:\n  - username: '@Kunuz'\n    active: false\n"
                                                 "  - username: https://t.me/daryo\n    category: news\n"
                                                 "    active: false\n")
