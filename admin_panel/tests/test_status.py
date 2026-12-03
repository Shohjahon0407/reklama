"""Process lights and the passive lock check."""

import fcntl
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from builder import ITEM_XSS
from panel.data import system
from panel.data.status import build_status, disk_light, parser_light, yadro_light
from panel.schemas import CycleInfo

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def cycle(minutes_ago: float, running: bool = False) -> CycleInfo:
    return CycleInfo(cycle_id="c", last_activity_at=NOW - timedelta(minutes=minutes_ago), running=running)


@pytest.mark.parametrize("pid, checked, minutes, light", [
    (None, True, 1, "red"),       # stopped parser: red at once, not after 2 x interval
    (42, True, 1, "green"),
    (42, True, 20, "yellow"),     # > 1.2 x 15
    (42, True, 31, "red"),        # > 2 x 15: hung
    (None, False, 5, "green"),    # no /proc/locks: time only
    (None, False, 40, "red"),
])
def test_parser_light(pid, checked, minutes, light):
    got, message = parser_light(system.LockInfo(checked=checked, pid=pid), cycle(minutes), 15, NOW)
    assert got == light, message


def test_parser_light_without_runs():
    assert parser_light(system.LockInfo(True, 42), None, 15, NOW)[0] == "yellow"


def test_yadro_light():
    no_lock, lock = system.LockInfo(True, None), system.LockInfo(True, 7)
    assert yadro_light(no_lock, {"pending": 5}, 0)[0] == "red"
    assert yadro_light(no_lock, {"processing": 2}, 0)[0] == "red"
    assert yadro_light(no_lock, {"done": 5}, 0)[0] == "grey"
    assert yadro_light(lock, {"pending": 5}, 0)[0] == "green"
    assert yadro_light(lock, {"processing": 1}, 1)[0] == "yellow"


def test_disk_light():
    gb = 1024 ** 3
    assert [disk_light(n * gb) for n in (5, 15, 50)] == ["red", "yellow", "green"]


@pytest.mark.skipif(not Path("/proc/locks").exists(), reason="Linux only")
def test_lock_holder_sees_a_real_flock(tmp_path):
    lock = tmp_path / ".parser.lock"
    lock.write_text("")
    assert system.lock_holder(lock) == system.LockInfo(checked=True, pid=None)
    with open(lock, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert system.lock_holder(lock).pid == os.getpid()
        fcntl.flock(f, fcntl.LOCK_UN)
    assert system.lock_holder(lock).pid is None
    assert system.lock_holder(tmp_path / "missing.lock").pid is None


def test_lock_table_parsing(tmp_path):
    lock = tmp_path / "x.lock"
    lock.write_text("")
    st = lock.stat()
    dev = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}"
    table = tmp_path / "locks"
    table.write_text(f"1: POSIX  ADVISORY  WRITE 11 {dev}:{st.st_ino + 1} 0 EOF\n"
                     f"2: FLOCK  ADVISORY  WRITE 4242 {dev}:{st.st_ino} 0 EOF\n"
                     f"2: -> FLOCK  ADVISORY  WRITE 5555 {dev}:{st.st_ino} 0 EOF\n")
    assert system.lock_holder(lock, table).pid == 4242
    table.write_text(f"3: FLOCK  ADVISORY  WRITE 77 00:2d:{st.st_ino} 0 EOF\n")  # other device numbering
    assert system.lock_holder(lock, table).pid == 77
    assert system.lock_holder(lock, tmp_path / "no-such-file") == system.LockInfo(checked=False)


def test_interval_from_cmdline():
    assert system.interval_from_cmdline(["python", "-m", "parser", "daemon", "--interval", "5"]) == 5
    assert system.interval_from_cmdline(["python", "-m", "parser", "daemon", "--interval=2.5"]) == 2.5
    assert system.interval_from_cmdline(["python", "-m", "parser", "daemon"]) is None


def test_status_with_lock_held(fx, settings, monkeypatch):
    monkeypatch.setattr(system, "parser_default_interval", lambda: 15.0)  # not the live parser settings.yaml
    with open(fx.door_dir / ".parser.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        status = build_status(settings, now=fx.now)
        fcntl.flock(f, fcntl.LOCK_UN)
    assert status.parser.pid == os.getpid()
    assert status.parser.light == "green"  # last run 10 minutes ago
    assert status.yadro.light == "red" and "processing" in status.yadro.message
    assert status.last_cycle.cycle_id.startswith("bbbbbbbb")
    stopped = build_status(settings, now=fx.now)
    assert stopped.parser.light == "red" and "lock bo'sh" in stopped.parser.message


def test_status_displays_pending_gemini_review(fx, settings, client):
    retry_at = fx.now + timedelta(hours=1)
    with sqlite3.connect(fx.core_db) as con:
        con.execute("""
            INSERT INTO queue_state (gate, item_id, attempts, next_attempt_at, last_error)
            VALUES ('telegram', ?, 0, ?, 'Gemini: daily cost limit')
            ON CONFLICT (gate, item_id) DO UPDATE SET
                next_attempt_at = excluded.next_attempt_at, last_error = excluded.last_error
        """, (ITEM_XSS, retry_at.replace(tzinfo=None).isoformat(sep=" ")))
    status = build_status(settings, now=fx.now)
    assert status.yadro.details["gemini_deferred"] == 1
    assert status.yadro.details["gemini_next_at"] == retry_at
    assert "Gemini tekshiruvini kutmoqda 1 ta" in client.get("/monitoring").text
    assert "Gemini tekshiruvini kutmoqda 1 ta" in client.get("/partials/status").text
