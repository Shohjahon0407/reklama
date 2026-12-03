"""Reader for door 2 (TV, itv.uz): door2.db -> CoreInput. One item = one unique ad creative (spot).

Same contract as readers/door1.py: independent of the door's code, every read over a read-only SQLite
connection (mode=ro), and the only write is items.analysis_status (mark_status). The door keeps the
core-facing tables in door 1's shape; TV context (airings, channels, programmes) is in items.raw_meta.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import text

from main_yadro.core_contract import CoreInput, EntityRef, MediaRef
from main_yadro.readers.door1 import PendingRef, _engine, _in_params, _json, _utc, normalize_tier

GATE = "tv"
DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "door2_data"


def _data_dir(data_dir: str | os.PathLike | None) -> Path:
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve()
    env = os.environ.get("DOOR2_DATA_DIR")
    return Path(env).expanduser().resolve() if env else DEFAULT_DATA_DIR


def _url(data_dir, database_url) -> tuple[Path, str]:
    root = _data_dir(data_dir)
    url = database_url or os.environ.get("DOOR2_DATABASE_URL") or f"sqlite:///{root / 'door2.db'}"
    return root, url


def exists(data_dir: str | os.PathLike | None = None, database_url: str | None = None) -> bool:
    root, url = _url(data_dir, database_url)
    return bool(database_url or os.environ.get("DOOR2_DATABASE_URL")) or (root / "door2.db").exists()


def has_source_tier(data_dir=None, database_url=None) -> bool:
    return True


def get_pending_items(limit: int = 50, data_dir=None, database_url=None) -> list[CoreInput]:
    root, url = _url(data_dir, database_url)
    if not exists(data_dir, database_url):
        return []
    with _engine(url).connect() as conn:
        ids = [r[0] for r in conn.execute(text(
            "SELECT id FROM items WHERE analysis_status = 'pending' ORDER BY fetched_at, id LIMIT :limit"),
            {"limit": limit})]
    return load_items(ids, data_dir=root, database_url=database_url)


def list_pending(limit: int = 200, after: tuple[str, str] | None = None, data_dir=None,
                 database_url=None) -> list[PendingRef]:
    if not exists(data_dir, database_url):
        return []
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
                   s.username, s.tier
            FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE {where}
            ORDER BY i.fetched_at, i.id LIMIT :limit
        """), params).mappings().all()
    # Clips are cut before an item is written, so nothing ever waits for a download (waiting_videos = 0).
    return [PendingRef(r["id"], r["fetched_at"], str(r["snapshot_id"]), 0, r["username"], normalize_tier(r["tier"]))
            for r in rows if r["snapshot_id"] is not None]


def load_items(ids: list[str], data_dir=None, database_url=None) -> list[CoreInput]:
    if not ids:
        return []
    root, url = _url(data_dir, database_url)
    in_clause, params = _in_params(list(ids))
    with _engine(url).connect() as conn:
        items = conn.execute(text(f"""
            SELECT i.id, i.gate, i.url, i.text, i.posted_at, i.fetched_at, i.raw_meta, i.language_hint,
                   s.platform, s.username, s.title, s.category, s.tier
            FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE i.id IN ({in_clause})
        """), params).mappings().all()
        media_rows = conn.execute(text(f"""
            SELECT item_id, type, local_path, sha256, mime, status, position, meta FROM media
            WHERE item_id IN ({in_clause}) ORDER BY item_id, position, id
        """), params).mappings().all()
        entity_rows_ = conn.execute(text(f"""
            SELECT item_id, type, value, context FROM entities WHERE item_id IN ({in_clause}) ORDER BY item_id, id
        """), params).mappings().all()
        snapshots = {r["item_id"]: str(r["sid"]) for r in conn.execute(text(f"""
            SELECT item_id, MAX(id) AS sid FROM snapshots WHERE item_id IN ({in_clause}) GROUP BY item_id
        """), params).mappings()}
    media: dict[str, list[MediaRef]] = {}
    for m in media_rows:
        if m["status"] == "stored" and m["local_path"]:
            meta = _json(m["meta"])
            media.setdefault(m["item_id"], []).append(MediaRef(
                type=m["type"], local_path=str((root / m["local_path"]).resolve()), sha256=m["sha256"],
                mime=m["mime"], kind=meta.get("kind"), position=m["position"]))
    entities: dict[str, list[EntityRef]] = {}
    for e in entity_rows_:
        entities.setdefault(e["item_id"], []).append(EntityRef(type=e["type"], value=e["value"], context=e["context"]))
    by_id = {}
    for r in items:
        if r["id"] not in snapshots:
            continue
        raw = _json(r["raw_meta"])
        by_id[r["id"]] = CoreInput(
            item_id=r["id"], gate=r["gate"],
            source={"platform": r["platform"], "username": r["username"], "title": r["title"], "subscribers": None},
            url=r["url"], text=r["text"] or "", media=media.get(r["id"], []), entities=entities.get(r["id"], []),
            posted_at=_utc(r["posted_at"]), fetched_at=_utc(r["fetched_at"]),
            evidence_snapshot_id=snapshots[r["id"]], missing_media=[],
            extras={
                "source_category": r["category"] or "tv",
                "source_tier": normalize_tier(r["tier"]),
                "language_hint": r["language_hint"],
                "tv": raw,
                # door 1 keys, empty for TV, so code written for posts reads them safely
                "author_signature": None, "forwarded_from": None, "forwarded_from_url": None, "buttons": [],
                "link_preview": None, "poll": None, "unsupported": [], "deleted_at": None,
            },
        )
    return [by_id[i] for i in ids if i in by_id]


def mark_status(item_id: str, status: str, expect: str | tuple[str, ...] | None = None,
                snapshot_id: str | None = None, data_dir=None, database_url=None) -> bool:
    """Compare-and-set of items.analysis_status, as in door 1. The only write the core makes here."""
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


def ids_by_status(status: str, limit: int | None = None, data_dir=None, database_url=None) -> list[str]:
    if not exists(data_dir, database_url):
        return []
    _, url = _url(data_dir, database_url)
    sql = "SELECT id FROM items WHERE analysis_status = :s ORDER BY fetched_at, id"
    params: dict = {"s": status}
    if limit:
        sql += " LIMIT :limit"
        params["limit"] = limit
    with _engine(url).connect() as conn:
        return [r[0] for r in conn.execute(text(sql), params)]


def status_counts(data_dir=None, database_url=None) -> dict[str, int]:
    if not exists(data_dir, database_url):
        return {}
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        return {r[0]: r[1] for r in conn.execute(text("SELECT analysis_status, COUNT(*) FROM items GROUP BY 1"))}


def statuses(ids: list[str], data_dir=None, database_url=None) -> dict[str, tuple[str, str | None]]:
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


def media_ready(ids: list[str], data_dir=None, database_url=None) -> dict[str, bool]:
    return {i: True for i in ids}


def list_sources(data_dir=None, database_url=None) -> list[dict]:
    if not exists(data_dir, database_url):
        return []
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        rows = conn.execute(text("""
            SELECT s.id, s.username, s.title, NULL AS subscribers, s.category, s.is_active, 'ok' AS status,
                   (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id) AS items, s.tier
            FROM sources s ORDER BY s.id
        """)).mappings().all()
    return [{**dict(r), "tier": normalize_tier(r["tier"])} for r in rows]


def source_activity(since: datetime, data_dir=None, database_url=None) -> dict[int, dict[str, int]]:
    if not exists(data_dir, database_url):
        return {}
    _, url = _url(data_dir, database_url)
    ts = since.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
    with _engine(url).connect() as conn:
        rows = conn.execute(text("""
            SELECT source_id, SUM(CASE WHEN COALESCE(posted_at, fetched_at) >= :since THEN 1 ELSE 0 END),
                   SUM(CASE WHEN analysis_status = 'pending' THEN 1 ELSE 0 END)
            FROM items GROUP BY source_id
        """), {"since": ts}).all()
    return {r[0]: {"recent": int(r[1] or 0), "pending": int(r[2] or 0)} for r in rows}


def source_item_ids_by_status(username: str, statuses: tuple[str, ...] | list[str], data_dir=None,
                              database_url=None) -> list[str]:
    if not statuses or not exists(data_dir, database_url):
        return []
    _, url = _url(data_dir, database_url)
    in_clause, params = _in_params(list(statuses))
    params["u"] = username.lstrip("@").lower()
    with _engine(url).connect() as conn:
        return [r[0] for r in conn.execute(text(f"""
            SELECT i.id FROM items i JOIN sources s ON s.id = i.source_id
            WHERE lower(s.username) = :u AND i.analysis_status IN ({in_clause}) ORDER BY i.fetched_at, i.id
        """), params)]


def entity_rows(types, data_dir=None, database_url=None) -> list[dict]:
    return []  # TV spots carry no door-side entities


def source_posts(source_id: int, limit: int = 200, data_dir=None, database_url=None) -> list[dict]:
    return []  # no post text to judge a channel's jurisdiction from; TV channels are Uzbek by selection


def item_sources(ids: list[str], data_dir=None, database_url=None) -> dict[str, int]:
    if not ids:
        return {}
    _, url = _url(data_dir, database_url)
    out: dict[str, int] = {}
    ids = list(ids)
    with _engine(url).connect() as conn:
        for n in range(0, len(ids), 500):
            in_clause, params = _in_params(ids[n:n + 500])
            out.update({r[0]: r[1] for r in conn.execute(
                text(f"SELECT id, source_id FROM items WHERE id IN ({in_clause})"), params)})
    return out


def source_item_ids(source_id: int, limit: int = 100, data_dir=None, database_url=None) -> list[str]:
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        return [r[0] for r in conn.execute(text("""
            SELECT id FROM items WHERE source_id = :sid ORDER BY COALESCE(posted_at, fetched_at) DESC, id DESC
            LIMIT :limit
        """), {"sid": source_id, "limit": limit})]


def item_records(ids: list[str], data_dir=None, database_url=None) -> dict[str, dict]:
    if not ids:
        return {}
    _, url = _url(data_dir, database_url)
    out: dict[str, dict] = {}
    ids = list(ids)
    with _engine(url).connect() as conn:
        for n in range(0, len(ids), 500):
            in_clause, params = _in_params(ids[n:n + 500])
            for r in conn.execute(text(f"""
                SELECT i.id, i.gate, i.external_ref, NULL AS post_id, i.url, i.text, NULL AS text_html,
                       i.language_hint, CAST(i.posted_at AS TEXT) AS posted_at,
                       CAST(i.fetched_at AS TEXT) AS fetched_at, NULL AS last_seen_at, NULL AS views,
                       0 AS is_edited, i.content_hash, NULL AS forwarded_from, i.analysis_status, i.raw_meta,
                       NULL AS deleted_at, NULL AS deleted_checked_at,
                       s.id AS source_id, s.username, s.title, NULL AS subscribers, s.category
                FROM items i LEFT JOIN sources s ON s.id = i.source_id WHERE i.id IN ({in_clause})
            """), params).mappings():
                row = dict(r)
                row["raw_meta"] = _json(row["raw_meta"])
                for key in ("posted_at", "fetched_at", "last_seen_at", "deleted_at", "deleted_checked_at"):
                    row[key] = _utc(row[key])
                out[row["id"]] = row
    return out


def item_snapshots(item_id: str, data_dir=None, database_url=None) -> list[dict]:
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        rows = conn.execute(text("""
            SELECT id, version, NULL AS html, NULL AS html_sha256, CAST(captured_at AS TEXT) AS captured_at,
                   NULL AS page_url, NULL AS page_path, NULL AS page_sha256, content_hash, state
            FROM snapshots WHERE item_id = :id ORDER BY version, id
        """), {"id": item_id}).mappings().all()
    return [{**dict(r), "captured_at": _utc(r["captured_at"]), "state": _json(r["state"])} for r in rows]


def item_media(item_id: str, data_dir=None, database_url=None) -> list[dict]:
    _, url = _url(data_dir, database_url)
    with _engine(url).connect() as conn:
        rows = conn.execute(text("""
            SELECT id, type, original_url, local_path, sha256, mime, size_bytes, width, height, duration_sec,
                   position, status, meta FROM media WHERE item_id = :id ORDER BY position, id
        """), {"id": item_id}).mappings().all()
    return [{**dict(r), "meta": _json(r["meta"])} for r in rows]


def deleted_items(since: datetime | None = None, data_dir=None, database_url=None) -> list[dict]:
    return []  # a broadcast is not deleted


def data_root(data_dir: str | os.PathLike | None = None) -> Path:
    return _data_dir(data_dir)
