"""Process and disk state, read passively.

The parser and the core each hold an flock on their lock file while they run
(door1_data/.parser.lock, core_data/.yadro.lock). The panel never tries to take those locks: a
probe that briefly held one could make a parser that is just starting exit with "already running".
Instead it looks the lock up in /proc/locks (Linux).
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

PROC_LOCKS = Path("/proc/locks")


@dataclass
class LockInfo:
    checked: bool  # False when /proc/locks cannot be read (not Linux)
    pid: int | None = None


def lock_holder(lock_path: Path, proc_locks: Path = PROC_LOCKS) -> LockInfo:
    try:
        text = proc_locks.read_text()
    except OSError:
        return LockInfo(checked=False)
    try:
        st = lock_path.stat()
    except OSError:
        return LockInfo(checked=True)
    major, minor = os.major(st.st_dev), os.minor(st.st_dev)
    same_inode: list[int] = []
    for line in text.splitlines():
        parts = line.split()
        # "26: FLOCK  ADVISORY  WRITE 1209630 103:02:1595202 0 EOF"; "->" lines are blocked waiters.
        if len(parts) < 6 or parts[1] == "->":
            continue
        try:
            pid = int(parts[4])
            maj, mnr, ino = parts[5].split(":")
            if int(ino) != st.st_ino:
                continue
            if (int(maj, 16), int(mnr, 16)) == (major, minor):
                return LockInfo(checked=True, pid=pid)
            same_inode.append(pid)
        except ValueError:
            continue
    # Some filesystems (btrfs subvolumes, overlays) report another device number in /proc/locks.
    if len(set(same_inode)) == 1:
        return LockInfo(checked=True, pid=same_inode[0])
    return LockInfo(checked=True)


def process_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]


def interval_from_cmdline(args: list[str]) -> float | None:
    """`--interval N` / `--interval=N` of `python -m parser daemon`."""
    for n, arg in enumerate(args):
        value = None
        if arg == "--interval" and n + 1 < len(args):
            value = args[n + 1]
        elif arg.startswith("--interval="):
            value = arg.split("=", 1)[1]
        if value is not None:
            try:
                return float(value)
            except ValueError:
                return None
    return None


def parser_default_interval(fallback: float = 15.0) -> float:
    try:
        from parser.settings import load_settings

        return float(load_settings().daemon.interval_minutes)
    except Exception:
        return fallback


@dataclass
class Disk:
    path: Path
    free_bytes: int
    total_bytes: int


def disk_usage(path: Path) -> Disk | None:
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    return Disk(path, u.free, u.total)
