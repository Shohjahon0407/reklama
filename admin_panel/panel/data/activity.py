"""Current analysis counts for the two landing page cards."""

import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from panel import timefmt
from panel.data import core, door2, system
from panel.data.db import connect, ro_uri
from panel.schemas import HomeActivityOut
from panel.settings import Settings


def _count(settings: Settings, db_path: Path, gate: str, lock_name: str, now: datetime) -> int | None:
    lock = system.lock_holder(settings.core_data_dir / lock_name)
    if not lock.checked:
        return None
    try:
        with closing(connect(db_path)) as con:
            con.execute("ATTACH DATABASE ? AS core", (ro_uri(settings.core_db),))
            con.execute("PRAGMA query_only=1")
            count = core.running_analysis_count(con, now, gate)
    except sqlite3.Error:
        return None
    return count if lock.pid else 0


def get_home_activity(settings: Settings) -> HomeActivityOut:
    if settings.read_only:
        return HomeActivityOut(tv=None, telegram=None)
    now = timefmt.utcnow()
    return HomeActivityOut(
        tv=_count(settings, door2.db_path(settings), "tv", ".yadro-tv.lock", now),
        telegram=_count(settings, settings.door1_db, "telegram", ".yadro.lock", now),
    )
