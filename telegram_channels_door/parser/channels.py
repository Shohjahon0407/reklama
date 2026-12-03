from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
# Categories are written into channels.yaml as plain scalars, so only tag-like values are allowed.
CATEGORY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

_ENTRY = re.compile(r"^(?P<indent>[ \t]*)-[ \t]+username:[ \t]*(?P<value>[^#]*?)[ \t]*(?:#.*)?$")
_KEY = re.compile(r"^(?P<indent>[ \t]+)(?P<key>[A-Za-z_]+):")
_ACTIVE = re.compile(r"^[ \t]+active:")
_TIER = re.compile(r"^(?P<indent>[ \t]+)tier:[ \t]*(?P<value>[^#\r\n]*?)(?P<comment>[ \t]*#[^\r\n]*)?(?P<eol>\r?\n)?$")

TIERS = ("high", "control", "off")
COLLECTED_TIERS = ("high", "control")


class ChannelConfigError(ValueError):
    pass


class PrivateLinkError(ChannelConfigError):
    pass


@dataclass
class ChannelCfg:
    username: str
    category: str | None = None
    active: bool = True
    tier: str = "off"  # a channel without a tier in channels.yaml is not collected


def normalize_username(value: str) -> str:
    """'@Kunuz', 'https://t.me/kunuz', 't.me/s/kunuz' -> 'kunuz'. Private invite links are refused."""
    v = value.strip()
    v = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me|telegram\.dog)/", "", v, flags=re.IGNORECASE)
    if v.startswith("+") or v.lower().startswith("joinchat"):
        raise PrivateLinkError(f"{value!r} is a private invite link; only public channels are allowed")
    v = re.sub(r"^s/", "", v).split("/")[0].split("?")[0].lstrip("@")
    if not USERNAME_RE.match(v):
        raise ChannelConfigError(f"{value!r} is not a valid public username")
    return v.lower()


def check_category(category: str | None) -> str | None:
    category = (category or "").strip() or None
    if category is not None and not CATEGORY_RE.match(category):
        raise ChannelConfigError(f"{category!r} is not a valid category (letters, digits, _ and -, up to 32)")
    return category


def check_tier(value, username: str | None = None) -> str:
    """'high', 'control' or 'off'; anything else raises ChannelConfigError naming the channel."""
    # YAML 1.1 reads a bare `off` as false (and `on`/`yes` as true): only false is accepted, as off.
    if value is False:
        return "off"
    tier = value.strip().lower() if isinstance(value, str) else None
    if tier not in TIERS:
        who = f"@{username}: " if username else ""
        raise ChannelConfigError(f"{who}unknown tier {value!r} (expected one of: {', '.join(TIERS)})")
    return tier


def parse_channels(text: str) -> list[ChannelCfg]:
    data = yaml.safe_load(text) or {}
    out: dict[str, ChannelCfg] = {}
    for entry in data.get("channels") or []:
        if isinstance(entry, str):
            entry = {"username": entry}
        username = normalize_username(str(entry["username"]))
        out[username] = ChannelCfg(
            username=username,
            category=entry.get("category"),
            active=bool(entry.get("active", True)),
            tier=check_tier(entry["tier"], username) if entry.get("tier") is not None else "off",
        )
    return list(out.values())


def load_channels(path: Path) -> list[ChannelCfg]:
    if not path.exists():
        return []
    return parse_channels(path.read_text(encoding="utf-8"))


def _write_atomic(path: Path, text: str) -> None:
    # The daemon reads this file at the start of every cycle; it must never see half a file.
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def append_channel(path: Path, username: str, category: str | None, tier: str | None = None) -> bool:
    """Appends to channels.yaml as text so the file's comments survive. False if already listed."""
    category = check_category(category)
    tier = check_tier(tier, username) if tier is not None else None
    if any(c.username == username for c in load_channels(path)):
        return False
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if not text.strip():
        text = "channels:\n"
    if not text.endswith("\n"):
        text += "\n"
    _write_atomic(path, text + _new_entry(username, category, tier))
    return True


def _new_entry(username: str, category: str | None, tier: str | None, active: bool = True) -> str:
    entry = f"  - username: {username}\n"
    if category:
        entry += f"    category: {category}\n"
    if tier:
        entry += f"    tier: {tier}\n"
    if not active:
        entry += "    active: false\n"
    return entry


def _find_entry(lines: list[str], username: str) -> int | None:
    for n, line in enumerate(lines):
        m = _ENTRY.match(line.rstrip("\r\n"))
        if not m:
            continue
        try:
            if normalize_username(m.group("value").strip().strip("'\"")) == username:
                return n
        except ChannelConfigError:
            continue
    return None


def _entry_bounds(lines: list[str], start: int) -> tuple[int, str, str]:
    """(end, key_indent, eol) of the mapping entry whose `- username:` line is lines[start]."""
    dash_indent = len(_ENTRY.match(lines[start].rstrip("\r\n")).group("indent"))
    end = start + 1
    while end < len(lines):
        stripped = lines[end].strip()
        indent = len(lines[end]) - len(lines[end].lstrip(" \t"))
        if stripped and indent <= dash_indent:
            break
        end += 1
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1  # blank lines after the entry belong to the gap before the next one
    eol = "\r\n" if lines[start].endswith("\r\n") else "\n"
    keys = [_KEY.match(lines[k]) for k in range(start + 1, end)]
    key_indent = next((m.group("indent") for m in keys if m), " " * (dash_indent + 2))
    return end, key_indent, eol


def set_active_in_file(path: Path, username: str, active: bool, category: str | None = None,
                       tier: str | None = None) -> tuple[bool, bool]:
    """Sets a channel's `active` flag in channels.yaml, editing the text so comments and layout survive.

    `active: false` is added to (or removed from) the channel's entry; a channel missing from the file
    is appended (with `category` and `tier`, if given). Returns (changed, appended).
    """
    username = normalize_username(username)
    category = check_category(category)
    tier = check_tier(tier, username) if tier is not None else None
    before = {c.username: c for c in load_channels(path)}
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines(keepends=True)

    start = _find_entry(lines, username)
    if start is None:
        if username in before:
            raise ChannelConfigError(f"@{username} is listed in {path.name} in a form that cannot be edited "
                                     "automatically; change it by hand")
        if not text.strip():
            text = "channels:\n"
        if not text.endswith("\n"):
            text += "\n"
        new_text = text + _new_entry(username, category, tier, active)
        _check_edit(before, parse_channels(new_text), username, active=active)
        _write_atomic(path, new_text)
        return True, True

    current = before.get(username)
    if current is None:
        raise ChannelConfigError(f"@{username}: {path.name} could not be read back")
    if current.active == active:
        return False, False

    end, key_indent, eol = _entry_bounds(lines, start)
    active_at = [k for k in range(start + 1, end) if _ACTIVE.match(lines[k])]

    if active:
        if not active_at:
            raise ChannelConfigError(f"@{username}: cannot find its `active:` line in {path.name}; change it by hand")
        for k in reversed(active_at):
            del lines[k]
    elif active_at:
        lines[active_at[0]] = f"{key_indent}active: false{eol}"
        for k in reversed(active_at[1:]):
            del lines[k]
    else:
        if not lines[end - 1].endswith("\n"):
            lines[end - 1] += eol
        lines.insert(end, f"{key_indent}active: false{eol}")

    new_text = "".join(lines)
    _check_edit(before, parse_channels(new_text), username, active=active)
    _write_atomic(path, new_text)
    return True, False


def set_tier_in_file(path: Path, username: str, tier: str) -> tuple[str, bool]:
    """Sets a channel's `tier:` in channels.yaml as a text edit, so comments and layout survive.

    The entry's tier line is replaced (keeping a trailing comment) or added. Returns (old tier, changed).
    A channel missing from the file is an error: new channels go through add-channel.
    """
    username = normalize_username(username)
    tier = check_tier(tier, username)
    before = {c.username: c for c in load_channels(path)}
    current = before.get(username)
    if current is None:
        raise ChannelConfigError(f"@{username} is not in the watch list ({path.name}); "
                                 f"add it with: python -m parser add-channel {username} --tier {tier}")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    start = _find_entry(lines, username)
    if start is None:
        raise ChannelConfigError(f"@{username} is listed in {path.name} in a form that cannot be edited "
                                 "automatically; change it by hand")
    end, key_indent, eol = _entry_bounds(lines, start)
    tier_at = [k for k in range(start + 1, end) if _TIER.match(lines[k])]
    if current.tier == tier and len(tier_at) == 1:
        return current.tier, False

    if tier_at:
        m = _TIER.match(lines[tier_at[0]])
        lines[tier_at[0]] = f"{m.group('indent')}tier: {tier}{m.group('comment') or ''}{m.group('eol') or ''}"
        for k in reversed(tier_at[1:]):
            del lines[k]
    else:
        if not lines[end - 1].endswith("\n"):
            lines[end - 1] += eol
        lines.insert(end, f"{key_indent}tier: {tier}{eol}")

    new_text = "".join(lines)
    _check_edit(before, parse_channels(new_text), username, tier=tier)
    _write_atomic(path, new_text)
    return current.tier, current.tier != tier


def _check_edit(before: dict[str, ChannelCfg], after_list: list[ChannelCfg], username: str, **expect) -> None:
    after = {c.username: c for c in after_list}
    others_before = {k: v for k, v in before.items() if k != username}
    others_after = {k: v for k, v in after.items() if k != username}
    target = after.get(username)
    if (target is None or any(getattr(target, k) != v for k, v in expect.items())
            or others_before != others_after):
        raise ChannelConfigError("channels.yaml edit check failed; the file was left unchanged")
    if username in before:
        unchanged = {k: v for k, v in vars(before[username]).items() if k not in expect}
        if any(getattr(target, k) != v for k, v in unchanged.items()):
            raise ChannelConfigError("channels.yaml edit check failed; the file was left unchanged")
