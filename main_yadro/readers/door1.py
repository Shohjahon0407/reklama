"""Reader for door 1 (Telegram): door1.db -> CoreInput.

Deliberately independent of the door's code: it only reads the shared database. Every read goes
through a read-only SQLite connection (mode=ro); the only thing the core ever writes there is
items.analysis_status (mark_status), over a separate writable connection.

door1.db is written concurrently by the parser daemon (SQLite WAL). Rules kept here:
- every status write is one short UPDATE with its own conditions (never SELECT-then-UPDATE in one
  transaction: in WAL mode the upgrade fails at once with SQLITE_BUSY_SNAPSHOT instead of waiting);
- no transaction is held open while the caller waits for anything else;
- no PRAGMAs or schema changes: the door owns the database.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from sqlalchemy import create_engine, make_url, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from main_yadro.core_contract import CoreInput, EntityRef, MediaRef, MissingMedia

GATE = "telegram"
DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "door1_data"
BUSY_TIMEOUT_SEC = 30
# Channel tiers (sources.tier, set at the door): high = analyse everything, control = a sample plus strong
# signals, off = only posts with an ad marker. NULL / an unknown value counts as off; a door database without
# the column at all (before the door's tier migration) counts every source as high, so old setups keep working.
SOURCE_TIERS = ("high", "control", "off")


@dataclass(frozen=True)
class PendingRef:
    item_id: str
    fetched_at: str  # as stored; used as the keyset cursor
    snapshot_id: str
    waiting_videos: int  # media still queued for download by the door
    source_username: str | None = None
    source_tier: str = "high"


def _data_dir(data_dir: str | os.PathLike | None) -> Path:
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve()
    env = os.environ.get("DOOR1_DATA_DIR")
    return Path(env).expanduser().resolve() if env else DEFAULT_DATA_DIR


def _tier_col(conn) -> str:
    """SQL for the source tier; the literal 'high' when the door database has no sources.tier yet."""
    cols = {r[1] for r in conn.execute(text("PRAGMA table_info(sources)"))}
    return "s.tier" if "tier" in cols else "'high'"


def normalize_tier(value) -> str:
    v = (value or "").strip().lower() if isinstance(value, str) else ""
    return v if v in SOURCE_TIERS else "off"


def has_source_tier(data_dir: str | os.PathLike | None = None, database_url: str | None = None) -> bool:
    """False for a door database from before sources.tier (every source then counts as high)."""
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        return _tier_col(conn) != "'high'"


def _url(data_dir, database_url) -> tuple[Path, str]:
    root = _data_dir(data_dir)
    url = database_url or os.environ.get("DOOR1_DATABASE_URL") or f"sqlite:///{root / 'door1.db'}"
    return root, url


@lru_cache(maxsize=16)
def _engine(url: str, readonly: bool = True) -> Engine:
    """readonly=False is for mark_status only."""
    u = make_url(url)
    if u.get_backend_name() == "sqlite":
        db = u.database
        if readonly and db and db != ":memory:" and not db.startswith("file:"):
            uri = Path(db).expanduser().resolve().as_uri() + "?mode=ro"

            def connect():
                return sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SEC, check_same_thread=False)

            return create_engine("sqlite://", poolclass=NullPool, creator=connect)
        return create_engine(url, poolclass=NullPool, connect_args={"timeout": BUSY_TIMEOUT_SEC})
    return create_engine(url, pool_pre_ping=True)


def _utc(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _json(value) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {}


def _in_params(ids: list[str]) -> tuple[str, dict]:
    params = {f"id{n}": v for n, v in enumerate(ids)}
    return ", ".join(f":id{n}" for n in range(len(ids))), params


def get_pending_items(limit: int = 50, data_dir: str | os.PathLike | None = None,
                      database_url: str | None = None) -> list[CoreInput]:
    """Items with analysis_status = 'pending', oldest first.

    Only media that was actually downloaded is in `media`; its local_path is made absolute
    against door1_data/. Read-only: claiming items is done with mark_status().
    """
    root, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        ids = [r[0] for r in conn.execute(text("""
            SELECT id FROM items WHERE analysis_status = 'pending'
            ORDER BY fetched_at, id LIMIT :limit
        """), {"limit": limit})]
    return load_items(ids, data_dir=root, database_url=database_url)


def list_pending(limit: int = 200, after: tuple[str, str] | None = None,
                 data_dir: str | os.PathLike | None = None,
                 database_url: str | None = None) -> list[PendingRef]:
    """Cheap listing of the queue (no media or entities), oldest first, keyset-paginated."""
    _, url = _url(data_dir, database_url)
    where = "i.analysis_status = 'pending'"
    params: dict = {"limit": limit}
    if after is not None:
        where += " AND (i.fetched_at > :af OR (i.fetched_at = :af AND i.id > :aid))"
        params.update(af=after[0], aid=after[1])
    with _engine(url).connect() as conn:
        rows = conn.execute(text(f"""
            SELECT i.id, CAST(i.fetched_at AS TEXT) AS fetched_at,
                   (SELECT MAX(sn.id) FROM snapshots sn WHERE sn.item_id = i.id) AS snapshot_id,
                   (SELECT COUNT(*) FROM media m WHERE m.item_id = i.id AND m.status = 'queued')
                       AS waiting_videos,
                   s.username, {_tier_col(conn)} AS tier
            FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE {where}
            ORDER BY i.fetched_at, i.id LIMIT :limit
        """), params).mappings().all()
    return [PendingRef(r["id"], r["fetched_at"], str(r["snapshot_id"]), int(r["waiting_videos"]), r["username"],
                       normalize_tier(r["tier"]))
            for r in rows if r["snapshot_id"] is not None]


def load_items(ids: list[str], data_dir: str | os.PathLike | None = None,
               database_url: str | None = None) -> list[CoreInput]:
    """Full CoreInput for the given ids, whatever their status, in the order given."""
    if not ids:
        return []
    root, url = _url(data_dir, database_url)
    in_clause, params = _in_params(list(ids))
    with _engine(url).connect() as conn:
        items = conn.execute(text(f"""
            SELECT i.id, i.gate, i.url, i.text, i.posted_at, i.fetched_at, i.raw_meta,
                   i.language_hint, i.forwarded_from, i.author_signature, {_deleted_col(conn)} AS deleted_at,
                   s.platform, s.username, s.title, s.subscribers, s.category, {_tier_col(conn)} AS tier
            FROM items i LEFT JOIN sources s ON s.id = i.source_id
            WHERE i.id IN ({in_clause})
        """), params).mappings().all()
        media_rows = conn.execute(text(f"""
            SELECT item_id, type, local_path, sha256, mime, status, position, duration_sec, meta
            FROM media WHERE item_id IN ({in_clause})
            ORDER BY item_id, position, id
        """), params).mappings().all()
        entity_rows = conn.execute(text(f"""
            SELECT item_id, type, value, context FROM entities
            WHERE item_id IN ({in_clause}) ORDER BY item_id, id
        """), params).mappings().all()
        snapshots = {
            r["item_id"]: str(r["sid"])
            for r in conn.execute(text(f"""
                SELECT item_id, MAX(id) AS sid FROM snapshots
                WHERE item_id IN ({in_clause}) GROUP BY item_id
            """), params).mappings()
        }

    media: dict[str, list[MediaRef]] = {}
    missing: dict[str, list[MissingMedia]] = {}
    for m in media_rows:
        meta = _json(m["meta"])
        if m["status"] == "stored" and m["local_path"]:
            media.setdefault(m["item_id"], []).append(MediaRef(
                type=m["type"], local_path=str((root / m["local_path"]).resolve()), sha256=m["sha256"],
                mime=m["mime"], kind=meta.get("kind"), position=m["position"],
                meta={k: v for k, v in meta.items() if k in ("thumb_of_position", "page_url", "downloaded_at")},
            ))
        else:
            missing.setdefault(m["item_id"], []).append(MissingMedia(
                type=m["type"], kind=meta.get("kind"), status=m["status"], reason=meta.get("reason"),
                downloadable=bool(meta.get("downloadable")), duration_sec=m["duration_sec"],
                position=m["position"],
            ))
    entities: dict[str, list[EntityRef]] = {}
    for e in entity_rows:
        entities.setdefault(e["item_id"], []).append(
            EntityRef(type=e["type"], value=e["value"], context=e["context"])
        )

    by_id = {}
    for r in items:
        if r["id"] not in snapshots:
            continue
        raw = _json(r["raw_meta"])
        by_id[r["id"]] = CoreInput(
            item_id=r["id"],
            gate=r["gate"],
            source={"platform": r["platform"], "username": r["username"],
                    "title": r["title"], "subscribers": r["subscribers"]},
            url=r["url"],
            text=r["text"] or "",
            media=media.get(r["id"], []),
            entities=entities.get(r["id"], []),
            posted_at=_utc(r["posted_at"]),
            fetched_at=_utc(r["fetched_at"]),
            evidence_snapshot_id=snapshots[r["id"]],
            missing_media=missing.get(r["id"], []),
            extras={
                "source_category": r["category"],
                "source_tier": normalize_tier(r["tier"]),
                "language_hint": r["language_hint"],
                "author_signature": r["author_signature"],
                "forwarded_from": r["forwarded_from"],
                "forwarded_from_url": raw.get("forwarded_from_url"),
                "buttons": raw.get("buttons") or [],
                "link_preview": raw.get("link_preview"),
                "poll": raw.get("poll"),
                "unsupported": raw.get("unsupported") or [],
                "deleted_at": _utc(r["deleted_at"]),
            },
        )
    return [by_id[i] for i in ids if i in by_id]


def mark_status(item_id: str, status: str, expect: str | tuple[str, ...] | None = None,
                snapshot_id: str | None = None, data_dir: str | os.PathLike | None = None,
                database_url: str | None = None) -> bool:
    """Sets items.analysis_status; True if the row was changed.

    expect: only change when the current status is one of these (compare-and-set).
    snapshot_id: only change when this is still the item's latest snapshot, i.e. the door has
    not recorded an edit since the caller read the item.
    """
    _, url = _url(data_dir, database_url)
    conditions = ["id = :id"]
    params: dict = {"id": item_id, "status": status}
    if expect is not None:
        expected = (expect,) if isinstance(expect, str) else tuple(expect)
        names = []
        for n, value in enumerate(expected):
            params[f"e{n}"] = value
            names.append(f":e{n}")
        conditions.append(f"analysis_status IN ({', '.join(names)})")
    if snapshot_id is not None:
        conditions.append("(SELECT MAX(s.id) FROM snapshots s WHERE s.item_id = :id) = :sid")
        params["sid"] = int(snapshot_id)
    with _engine(url, readonly=False).begin() as conn:
        res = conn.execute(text(f"UPDATE items SET analysis_status = :status WHERE {' AND '.join(conditions)}"),
                           params)
    return res.rowcount == 1


def ids_by_status(status: str, limit: int | None = None, data_dir: str | os.PathLike | None = None,
                  database_url: str | None = None) -> list[str]:
    _, url = _url(data_dir, database_url)
    sql = "SELECT id FROM items WHERE analysis_status = :s ORDER BY fetched_at, id"
    params: dict = {"s": status}
    if limit:
        sql += " LIMIT :limit"
        params["limit"] = limit
    with _engine(url).connect() as conn:
        return [r[0] for r in conn.execute(text(sql), params)]


def status_counts(data_dir: str | os.PathLike | None = None, database_url: str | None = None) -> dict[str, int]:
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        return {r[0]: r[1] for r in conn.execute(
            text("SELECT analysis_status, COUNT(*) FROM items GROUP BY analysis_status"))}


def statuses(ids: list[str], data_dir: str | os.PathLike | None = None,
             database_url: str | None = None) -> dict[str, tuple[str, str | None]]:
    """item_id -> (analysis_status, latest snapshot id)."""
    if not ids:
        return {}
    _, url = _url(data_dir, database_url)
    in_clause, params = _in_params(list(ids))
    with _engine(url).connect() as conn:
        rows = conn.execute(text(f"""
            SELECT i.id, i.analysis_status, (SELECT MAX(s.id) FROM snapshots s WHERE s.item_id = i.id)
            FROM items i WHERE i.id IN ({in_clause})
        """), params).all()
    return {r[0]: (r[1], str(r[2]) if r[2] is not None else None) for r in rows}


def media_ready(ids: list[str], data_dir: str | os.PathLike | None = None,
                database_url: str | None = None) -> dict[str, bool]:
    """item_id -> True when none of its media is still waiting (queued) at the door."""
    if not ids:
        return {}
    _, url = _url(data_dir, database_url)
    in_clause, params = _in_params(list(ids))
    with _engine(url).connect() as conn:
        waiting = {r[0] for r in conn.execute(text(f"""
            SELECT DISTINCT item_id FROM media WHERE item_id IN ({in_clause}) AND status = 'queued'
        """), params)}
    return {i: i not in waiting for i in ids}


def list_sources(data_dir: str | os.PathLike | None = None, database_url: str | None = None) -> list[dict]:
    """Every source the door knows, active or not, with its post count."""
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        rows = conn.execute(text(f"""
            SELECT s.id, s.username, s.title, s.subscribers, s.category, s.is_active, s.status,
                   (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id) AS items, {_tier_col(conn)} AS tier
            FROM sources s ORDER BY s.id
        """)).mappings().all()
    return [{**dict(r), "tier": normalize_tier(r["tier"])} for r in rows]


def source_activity(since: datetime, data_dir: str | os.PathLike | None = None,
                    database_url: str | None = None) -> dict[int, dict[str, int]]:
    """source id -> {"recent": posts since `since` (posted_at, else fetched_at), "pending": pending items}."""
    _, url = _url(data_dir, database_url)
    ts = since.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
    with _engine(url).connect() as conn:
        rows = conn.execute(text("""
            SELECT source_id,
                   SUM(CASE WHEN COALESCE(posted_at, fetched_at) >= :since THEN 1 ELSE 0 END) AS recent,
                   SUM(CASE WHEN analysis_status = 'pending' THEN 1 ELSE 0 END) AS pending
            FROM items GROUP BY source_id
        """), {"since": ts}).all()
    return {r[0]: {"recent": int(r[1] or 0), "pending": int(r[2] or 0)} for r in rows}


def source_item_ids_by_status(username: str, statuses: tuple[str, ...] | list[str],
                              data_dir: str | os.PathLike | None = None,
                              database_url: str | None = None) -> list[str]:
    """Ids of the source's items (by username, case-insensitive) with one of these statuses, oldest first."""
    if not statuses:
        return []
    _, url = _url(data_dir, database_url)
    in_clause, params = _in_params(list(statuses))
    params["u"] = username.lstrip("@").lower()
    with _engine(url).connect() as conn:
        return [r[0] for r in conn.execute(text(f"""
            SELECT i.id FROM items i JOIN sources s ON s.id = i.source_id
            WHERE lower(s.username) = :u AND i.analysis_status IN ({in_clause})
            ORDER BY i.fetched_at, i.id
        """), params)]


def entity_rows(types: tuple[str, ...] | list[str], data_dir: str | os.PathLike | None = None,
                database_url: str | None = None) -> list[dict]:
    """Entities of the given types with the source and time of their post (for the funnel graph)."""
    if not types:
        return []
    _, url = _url(data_dir, database_url)
    in_clause, params = _in_params(list(types))
    with _engine(url).connect() as conn:
        rows = conn.execute(text(f"""
            SELECT e.item_id, e.type, e.value, e.raw, e.context, i.source_id, i.url,
                   CAST(COALESCE(i.posted_at, i.fetched_at) AS TEXT) AS seen_at
            FROM entities e JOIN items i ON i.id = e.item_id
            WHERE e.type IN ({in_clause})
            ORDER BY i.source_id, e.item_id, e.id
        """), params).mappings().all()
    return [{**dict(r), "seen_at": _utc(r["seen_at"])} for r in rows]


def source_posts(source_id: int, limit: int = 200, data_dir: str | os.PathLike | None = None,
                 database_url: str | None = None) -> list[dict]:
    """The source's latest posts: text plus its phone and domain entities (for jurisdiction)."""
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        posts = conn.execute(text("""
            SELECT id, text, language_hint FROM items WHERE source_id = :sid
            ORDER BY COALESCE(posted_at, fetched_at) DESC, id DESC LIMIT :limit
        """), {"sid": source_id, "limit": limit}).mappings().all()
        ids = [p["id"] for p in posts]
        ents: dict[str, list[tuple[str, str]]] = {}
        if ids:
            in_clause, params = _in_params(ids)
            for r in conn.execute(text(f"""
                SELECT item_id, type, value FROM entities
                WHERE item_id IN ({in_clause}) AND type IN ('phone', 'domain')
            """), params):
                ents.setdefault(r[0], []).append((r[1], r[2]))
    return [{"item_id": p["id"], "text": p["text"] or "", "language_hint": p["language_hint"],
             "entities": ents.get(p["id"], [])} for p in posts]


def item_sources(ids: list[str], data_dir: str | os.PathLike | None = None,
                 database_url: str | None = None) -> dict[str, int]:
    """item_id -> source id."""
    out: dict[str, int] = {}
    _, url = _url(data_dir, database_url)
    ids = list(ids)
    with _engine(url).connect() as conn:
        for n in range(0, len(ids), 500):
            in_clause, params = _in_params(ids[n:n + 500])
            out.update({r[0]: r[1] for r in conn.execute(
                text(f"SELECT id, source_id FROM items WHERE id IN ({in_clause})"), params)})
    return out


def source_item_ids(source_id: int, limit: int = 100, data_dir: str | os.PathLike | None = None,
                    database_url: str | None = None) -> list[str]:
    """The source's latest item ids, newest first."""
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        return [r[0] for r in conn.execute(text("""
            SELECT id FROM items WHERE source_id = :sid
            ORDER BY COALESCE(posted_at, fetched_at) DESC, id DESC LIMIT :limit
        """), {"sid": source_id, "limit": limit})]


def _deleted_col(conn) -> str:
    """items.deleted_at exists from door migration 0002 on; older databases read as NULL."""
    cols = {r[1] for r in conn.execute(text("PRAGMA table_info(items)"))}
    return "i.deleted_at" if "deleted_at" in cols else "NULL"


def item_records(ids: list[str], data_dir: str | os.PathLike | None = None,
                 database_url: str | None = None) -> dict[str, dict]:
    """item_id -> the item's own fields and its source (for evidence packages and digests)."""
    if not ids:
        return {}
    _, url = _url(data_dir, database_url)
    out: dict[str, dict] = {}
    with _engine(url).connect() as conn:
        deleted = _deleted_col(conn)
        checked = deleted.replace("deleted_at", "deleted_checked_at")
        ids = list(ids)
        for n in range(0, len(ids), 500):
            in_clause, params = _in_params(ids[n:n + 500])
            for r in conn.execute(text(f"""
                SELECT i.id, i.gate, i.external_ref, i.post_id, i.url, i.text, i.text_html, i.language_hint,
                       CAST(i.posted_at AS TEXT) AS posted_at, CAST(i.fetched_at AS TEXT) AS fetched_at,
                       CAST(i.last_seen_at AS TEXT) AS last_seen_at, i.views, i.is_edited, i.content_hash,
                       i.forwarded_from, i.analysis_status, i.raw_meta,
                       CAST({deleted} AS TEXT) AS deleted_at, CAST({checked} AS TEXT) AS deleted_checked_at,
                       s.id AS source_id, s.username, s.title, s.subscribers, s.category
                FROM items i LEFT JOIN sources s ON s.id = i.source_id
                WHERE i.id IN ({in_clause})
            """), params).mappings():
                row = dict(r)
                row["raw_meta"] = _json(row["raw_meta"])
                for key in ("posted_at", "fetched_at", "last_seen_at", "deleted_at", "deleted_checked_at"):
                    row[key] = _utc(row[key])
                out[row["id"]] = row
    return out


def item_snapshots(item_id: str, data_dir: str | os.PathLike | None = None,
                   database_url: str | None = None) -> list[dict]:
    """Every recorded version of the item, oldest first: block HTML, hashes, page copy path."""
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        rows = conn.execute(text("""
            SELECT id, version, html, html_sha256, CAST(captured_at AS TEXT) AS captured_at, page_url,
                   page_path, page_sha256, content_hash, state
            FROM snapshots WHERE item_id = :id ORDER BY version, id
        """), {"id": item_id}).mappings().all()
    out = []
    for r in rows:
        row = dict(r)
        row["captured_at"] = _utc(row["captured_at"])
        row["state"] = _json(row["state"])
        out.append(row)
    return out


def item_media(item_id: str, data_dir: str | os.PathLike | None = None,
               database_url: str | None = None) -> list[dict]:
    """All media rows of the item (stored or not), in post order; local_path relative to door1_data/."""
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        rows = conn.execute(text("""
            SELECT id, type, original_url, local_path, sha256, mime, size_bytes, width, height, duration_sec,
                   position, status, meta
            FROM media WHERE item_id = :id ORDER BY position, id
        """), {"id": item_id}).mappings().all()
    return [{**dict(r), "meta": _json(r["meta"])} for r in rows]


def deleted_items(since: datetime | None = None, data_dir: str | os.PathLike | None = None,
                  database_url: str | None = None) -> list[dict]:
    """Items the door found deleted by their channel (newest first), optionally since a time."""
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        if _deleted_col(conn) == "NULL":
            return []
        where = "i.deleted_at IS NOT NULL"
        params: dict = {}
        if since is not None:
            where += " AND i.deleted_at >= :since"
            params["since"] = since.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
        rows = conn.execute(text(f"""
            SELECT i.id, i.url, CAST(i.deleted_at AS TEXT) AS deleted_at, s.username, s.title
            FROM items i LEFT JOIN sources s ON s.id = i.source_id
            WHERE {where} ORDER BY i.deleted_at DESC
        """), params).mappings().all()
    return [{**dict(r), "deleted_at": _utc(r["deleted_at"])} for r in rows]


def data_root(data_dir: str | os.PathLike | None = None) -> Path:
    """door1_data/ (media and page copies are relative to it)."""
    return _data_dir(data_dir)
