"""Watch-list changes shared by the CLI and the admin panel, so both check and write the same way.

channels.yaml stays the source of truth (the daemon syncs `sources` from it at the start of every
cycle); every change here writes the file first and then brings the database in line.
"""

from __future__ import annotations

import getpass
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select

from db.models import Item, Media, Source
from parser.channels import (
    ChannelConfigError,
    PrivateLinkError,
    append_channel,
    check_category,
    check_tier,
    load_channels,
    normalize_username,
    set_active_in_file,
    set_tier_in_file,
)
from parser.fetcher import Fetcher, FetchError
from parser.settings import Settings
from parser.store import Store


@dataclass
class AddChannelResult:
    ok: bool
    # added, already_listed, invalid, invalid_category, invalid_tier, private_link, not_found, probe_failed
    reason: str
    username: str | None
    message: str
    probe_status: str | None = None  # ok, preview_disabled, not_found, error (None: no probe)
    probe_detail: str | None = None
    added_to_file: bool = False
    reactivated: bool = False
    source_id: int | None = None
    tier: str | None = None  # as written to channels.yaml; None: no tier line (the channel reads as off)


@dataclass
class ActiveResult:
    username: str
    active: bool
    changed: bool  # False when the channel already was in that state
    appended: bool  # the channel was not in channels.yaml and has been added to it


async def add_channel(settings: Settings, store: Store, username: str, category: str | None = None,
                      added_by: str | None = None, probe: bool = True,
                      fetcher: Fetcher | None = None, tier: str | None = None) -> AddChannelResult:
    """Checks the channel online (unless probe=False), lists it in channels.yaml and in `sources`.

    `tier` (high, control, off) is written with the entry; the CLI always passes one. Without it the
    entry gets no tier line and the channel is not collected until set_tier() gives it one.
    """
    try:
        name = normalize_username(username)
    except PrivateLinkError as e:
        return AddChannelResult(False, "private_link", None, str(e))
    except ChannelConfigError as e:
        return AddChannelResult(False, "invalid", None, str(e))
    try:
        category = check_category(category)
    except ChannelConfigError as e:
        return AddChannelResult(False, "invalid_category", name, str(e))
    if tier is not None:
        try:
            tier = check_tier(tier, name)
        except ChannelConfigError as e:
            return AddChannelResult(False, "invalid_tier", name, str(e))

    probe_status = probe_detail = None
    if probe and tier != "off":  # an off channel gets no request, not even this one
        own = fetcher is None
        fetcher = fetcher or Fetcher(settings)
        try:
            page = await fetcher.fetch_channel_page(name)
        except FetchError as e:
            return AddChannelResult(False, "probe_failed", name, f"cannot reach Telegram: {e}", "error", str(e))
        finally:
            if own:
                await fetcher.aclose()
        probe_status, probe_detail = page.status, page.detail
        if page.status == "not_found":
            return AddChannelResult(False, "not_found", name, "there is no public channel with this username",
                                    probe_status, probe_detail)

    listed = {c.username: c for c in load_channels(settings.channels_path)}
    reactivated = False
    if name in listed:
        added = False
        if not listed[name].active:
            # Adding means watching: an inactive entry would switch the channel off again at the next sync.
            reactivated, _ = set_active_in_file(settings.channels_path, name, True)
        if tier is not None and listed[name].tier != tier:
            set_tier_in_file(settings.channels_path, name, tier)
    else:
        added = append_channel(settings.channels_path, name, category, tier)
    src = store.add_source(name, category, added_by, tier)
    where = "added to" if added else "already in"
    return AddChannelResult(True, "added" if added else "already_listed", name,
                            f"@{name} {where} {settings.channels_path} (source id {src.id}, tier {tier or 'off'})",
                            probe_status, probe_detail, added, reactivated, src.id, tier)


def set_channel_active(settings: Settings, store: Store, username: str, active: bool) -> ActiveResult:
    """Starts or stops collecting a channel (its history stays). Raises ChannelConfigError."""
    name = normalize_username(username)
    known = store.get_source(name)
    listed = {c.username for c in load_channels(settings.channels_path)}
    if name not in listed and known is None:
        raise ChannelConfigError(f"@{name} is not in the watch list")
    changed, appended = set_active_in_file(settings.channels_path, name, active,
                                           category=known.category if known and name not in listed else None)
    store.sync_sources(load_channels(settings.channels_path))
    return ActiveResult(name, active, changed, appended)


@dataclass
class TierResult:
    username: str
    old_tier: str
    tier: str
    changed: bool  # False when channels.yaml already had exactly this tier


def set_tier(settings: Settings, store: Store, username: str, tier: str, actor: str | None = None,
             journal: bool = True) -> TierResult:
    """Sets a listed channel's tier in channels.yaml and in `sources` (the daemon picks it up at its next
    cycle). Nothing is deleted: posts, snapshots and media stay whatever the tier. Every attempt, failed
    ones too, is appended to <data_dir>/logs/actions.log unless journal=False (a caller with its own
    journal). Raises ChannelConfigError (unknown tier, channel not listed, file not editable)."""
    actor = actor or f"cli:{getpass.getuser()}"
    entry = {"username": username, "old_tier": None, "new_tier": tier}
    try:
        name = normalize_username(username)
        entry["username"] = name
        tier = check_tier(tier, name)
        entry["new_tier"] = tier
        old, changed = set_tier_in_file(settings.channels_path, name, tier)
        entry["old_tier"] = old
        store.sync_sources(load_channels(settings.channels_path))
    except Exception as e:
        if journal:
            append_action(settings, actor, "set_tier", **entry, ok=False, error=str(e))
        raise
    if journal:
        append_action(settings, actor, "set_tier", **entry, changed=changed, ok=True, error=None)
    return TierResult(name, old, tier, changed)


def append_action(settings: Settings, actor: str, action: str, **fields) -> None:
    """One JSON line per attempt in <data_dir>/logs/actions.log (field style of the admin panel's journal)."""
    line = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "actor": actor, "action": action,
            **fields}
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    with open(settings.actions_log, "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")


@dataclass
class ChannelUsage:
    username: str
    tier: str
    files: int = 0
    bytes: int = 0


@dataclass
class PurgeReport:
    tier: str
    videos_only: bool
    channels: list[ChannelUsage] = field(default_factory=list)
    files: int = 0  # distinct files only channels of this tier use: what deleting them would free
    bytes: int = 0
    shared_files: int = 0  # also used by a channel of another tier; would have to stay
    shared_bytes: int = 0
    missing_files: int = 0  # recorded as stored, but not on disk


def purge_media_report(settings: Settings, store: Store, tier: str, videos_only: bool = False) -> PurgeReport:
    """Read-only: how much space the stored media files of `tier` channels take. Deletes nothing.

    Files are content-addressed and shared between posts and channels, so the total counts each file
    once and leaves out files another tier's channel also uses.
    """
    tier = check_tier(tier)
    with store.Session() as s:
        rows = s.execute(
            select(Source.username, Source.tier, Media.local_path, Media.type)
            .join(Item, Item.source_id == Source.id).join(Media, Media.item_id == Item.id)
            .where(Media.local_path.is_not(None)).order_by(Source.id)
        ).all()
    sizes: dict[str, int | None] = {}

    def size(rel: str) -> int:
        if rel not in sizes:
            p = settings.data_dir / rel
            sizes[rel] = p.stat().st_size if p.is_file() else None
        return sizes[rel] if sizes[rel] is not None else 0

    other_tier_paths = {r.local_path for r in rows if (r.tier or "off") != tier}
    report = PurgeReport(tier, videos_only)
    per_channel: dict[str, tuple[ChannelUsage, set[str]]] = {}
    own: set[str] = set()
    for r in rows:
        if (r.tier or "off") != tier or (videos_only and r.type != "video"):
            continue
        usage, seen = per_channel.setdefault(r.username, (ChannelUsage(r.username, tier), set()))
        if r.local_path in seen:
            continue
        seen.add(r.local_path)
        usage.files += 1
        usage.bytes += size(r.local_path)
        own.add(r.local_path)
    for rel in own:
        n = size(rel)
        if sizes[rel] is None:
            report.missing_files += 1
        elif rel in other_tier_paths:
            report.shared_files += 1
            report.shared_bytes += n
        else:
            report.files += 1
            report.bytes += n
    report.channels = sorted((u for u, _ in per_channel.values()), key=lambda u: (-u.bytes, u.username))
    return report
