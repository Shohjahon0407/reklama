"""Channel tier helpers for tests (sources.tier in door1.db; NULL counts as off).

DoorDB builds door1.db from the door's live schema; once that schema has sources.tier, every test source is
NULL = off. Tests written for "analyse everything" use `all_sources_high`, which makes every source (also
those added later in the test) high through a trigger in the test database only.
"""

import sqlite3

import pytest


def ensure_tier_column(path) -> None:
    """Adds sources.tier when the test door1.db was built from a schema without it."""
    con = sqlite3.connect(path)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sources)")}
        if "tier" not in cols:
            con.execute("ALTER TABLE sources ADD COLUMN tier TEXT")
            con.commit()
    finally:
        con.close()


def drop_tier_column(path) -> None:
    """An old door1.db (before the door's tier migration)."""
    con = sqlite3.connect(path)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sources)")}
        if "tier" in cols:
            con.execute("DROP TRIGGER IF EXISTS test_sources_default_high")
            con.execute("ALTER TABLE sources DROP COLUMN tier")
            con.commit()
    finally:
        con.close()


def set_tier(path, username: str, tier: str | None) -> None:
    ensure_tier_column(path)
    con = sqlite3.connect(path)
    try:
        con.execute("UPDATE sources SET tier = ? WHERE username = ?", (tier, username))
        con.commit()
    finally:
        con.close()


def make_all_high(path) -> None:
    ensure_tier_column(path)
    con = sqlite3.connect(path)
    try:
        con.execute("UPDATE sources SET tier = 'high' WHERE tier IS NULL")
        con.execute("CREATE TRIGGER IF NOT EXISTS test_sources_default_high AFTER INSERT ON sources "
                    "WHEN NEW.tier IS NULL BEGIN UPDATE sources SET tier = 'high' WHERE id = NEW.id; END")
        con.commit()
    finally:
        con.close()


@pytest.fixture
def all_sources_high(door):
    make_all_high(door.path)
    return door
