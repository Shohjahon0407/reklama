"""Read-only view of core.db for the doors (e.g. which posts the core rated high/medium).

The doors never import the core's code; they read its database through here, always with mode=ro.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_CORE_DB = Path(__file__).resolve().parent.parent / "core_data" / "core.db"


def core_db_path() -> Path:
    """core.db location: DATA_ROOT/core_data/core.db, YADRO_CORE_DB_URL (sqlite) or the default."""
    if os.environ.get("DATA_ROOT"):
        return Path(os.environ["DATA_ROOT"]).expanduser().resolve() / "core_data" / "core.db"
    url = os.environ.get("YADRO_CORE_DB_URL", "")
    if url.startswith("sqlite:///") and "mode=ro" not in url:
        return Path(url[len("sqlite:///"):]).expanduser().resolve()
    return DEFAULT_CORE_DB


def risky_items(levels: tuple[str, ...] = ("high", "medium"), gate: str = "telegram",
                db_path: str | os.PathLike | None = None) -> list[dict]:
    """item_id, risk_level and analysis id of every item whose current analysis has one of `levels`."""
    path = Path(db_path) if db_path else core_db_path()
    if not path.exists():
        return []
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        marks = ",".join("?" * len(levels))
        rows = con.execute(
            f"SELECT item_id, risk_level, id FROM current_analyses WHERE gate = ? AND risk_level IN ({marks}) "
            "ORDER BY CASE risk_level WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id DESC",
            (gate, *levels)).fetchall()
    finally:
        con.close()
    return [{"item_id": r[0], "risk_level": r[1], "analysis_id": r[2]} for r in rows]
