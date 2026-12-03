import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from PIL import Image

from yadro.app import App
from yadro.config import load_settings
from yadro.llm.mock import MockProvider
from yadro.stt.mock import MockSTT

FIXTURES = Path(__file__).parent / "fixtures"


def utc(minutes_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).replace(tzinfo=None).isoformat(sep=" ")


class DoorDB:
    """A door1.db built from the live schema, with helpers to seed items and simulate the parser."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "door1.db"
        con = sqlite3.connect(self.path)
        con.executescript((FIXTURES / "door1_schema.sql").read_text())
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("INSERT INTO sources (platform, username, title, subscribers, category, is_active, status, "
                    "added_at) VALUES ('telegram', 'testkanal', 'Test kanal', 1000, 'news', 1, 'ok', ?)", (utc(),))
        con.commit()
        con.close()
        self._post = 100

    def con(self):
        return sqlite3.connect(self.path)

    def file(self, data: bytes, ext: str) -> tuple[str, str]:
        sha = hashlib.sha256(data).hexdigest()
        rel = f"media/{sha[:2]}/{sha}.{ext}"
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return sha, rel

    def add_source(self, username: str, category: str | None = None, title: str | None = None,
                   subscribers: int | None = None) -> int:
        con = self.con()
        cur = con.execute("INSERT INTO sources (platform, username, title, subscribers, category, is_active, status, "
                          "added_at) VALUES ('telegram', ?, ?, ?, ?, 1, 'ok', ?)",
                          (username, title or username, subscribers, category, utc()))
        con.commit()
        con.close()
        return cur.lastrowid

    def add_item(self, text: str, *, images: list[bytes] = (), videos: list[bytes] = (), missing: list[dict] = (),
                 entities: list[dict] = (), status: str = "pending", fetched_minutes_ago: float = 60,
                 raw_meta: dict | None = None, language_hint: str | None = "uz-latn", source_id: int = 1,
                 forwarded_from: str | None = None) -> str:
        self._post += 1
        item_id = str(uuid.uuid4())
        con = self.con()
        username = con.execute("SELECT username FROM sources WHERE id = ?", (source_id,)).fetchone()[0]
        con.execute(
            "INSERT INTO items (id, gate, source_id, external_ref, post_id, url, text, text_html, language_hint, "
            "posted_at, fetched_at, last_seen_at, views, is_edited, content_hash, analysis_status, raw_meta, "
            "forwarded_from) "
            "VALUES (?, 'telegram', ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 10, 0, ?, ?, ?, ?)",
            (item_id, source_id, f"{username}/{self._post}", self._post, f"https://t.me/{username}/{self._post}", text,
             language_hint, utc(fetched_minutes_ago + 5), utc(fetched_minutes_ago), utc(fetched_minutes_ago),
             hashlib.sha256(text.encode()).hexdigest(), status, json.dumps(raw_meta or {}), forwarded_from))
        pos = 0
        for data in images:
            sha, rel = self.file(data, "jpg")
            con.execute("INSERT INTO media (item_id, type, original_url, local_path, sha256, mime, position, status, "
                        "meta) VALUES (?, 'image', 'https://cdn/x.jpg', ?, ?, 'image/jpeg', ?, 'stored', ?)",
                        (item_id, rel, sha, pos, json.dumps({"kind": "photo"})))
            pos += 1
        for data in videos:
            sha, rel = self.file(data, "mp4")
            con.execute("INSERT INTO media (item_id, type, original_url, local_path, sha256, mime, position, status, "
                        "duration_sec, meta) VALUES (?, 'video', 'https://cdn/x.mp4', ?, ?, 'video/mp4', ?, 'stored', "
                        "3, ?)", (item_id, rel, sha, pos, json.dumps({"kind": "video", "downloadable": True})))
            pos += 1
        for m in missing:
            con.execute("INSERT INTO media (item_id, type, original_url, position, status, duration_sec, meta) "
                        "VALUES (?, ?, 'https://t.me/x', ?, ?, 30, ?)",
                        (item_id, m.get("type", "video"), pos, m["status"],
                         json.dumps({"kind": m.get("kind", "video"), "downloadable": m.get("downloadable", False),
                                     "reason": m.get("reason")})))
            pos += 1
        for e in entities:
            con.execute("INSERT INTO entities (item_id, type, value, raw, context) VALUES (?, ?, ?, ?, ?)",
                        (item_id, e["type"], e["value"], e.get("raw", e["value"]), e.get("context")))
        self._snapshot(con, item_id, text)
        con.commit()
        con.close()
        return item_id

    def _snapshot(self, con, item_id: str, text: str) -> None:
        version = con.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM snapshots WHERE item_id = ?",
                              (item_id,)).fetchone()[0]
        con.execute("INSERT INTO snapshots (item_id, version, html, html_sha256, captured_at, page_url, "
                    "content_hash, state) VALUES (?, ?, '<div/>', 'x', ?, 'https://t.me/s/testkanal', ?, '{}')",
                    (item_id, version, utc(), hashlib.sha256(text.encode()).hexdigest()))

    def edit(self, item_id: str, new_text: str) -> None:
        """What the parser's record_edit does: new snapshot, new text, back to pending."""
        con = self.con()
        con.execute("UPDATE items SET text = ?, is_edited = 1, analysis_status = 'pending' WHERE id = ?",
                    (new_text, item_id))
        self._snapshot(con, item_id, new_text)
        con.commit()
        con.close()

    def set_media(self, item_id: str, position: int, **fields) -> None:
        con = self.con()
        sets = ", ".join(f"{k} = ?" for k in fields)
        con.execute(f"UPDATE media SET {sets} WHERE item_id = ? AND position = ?", (*fields.values(), item_id, position))
        con.commit()
        con.close()

    def status(self, item_id: str) -> str:
        con = self.con()
        try:
            return con.execute("SELECT analysis_status FROM items WHERE id = ?", (item_id,)).fetchone()[0]
        finally:
            con.close()

    def set_status(self, item_id: str, status: str) -> None:
        con = self.con()
        con.execute("UPDATE items SET analysis_status = ? WHERE id = ?", (status, item_id))
        con.commit()
        con.close()


def jpeg(color=(200, 30, 30), size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture(scope="session")
def video_bytes(tmp_path_factory) -> bytes:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    out = tmp_path_factory.mktemp("vid") / "t.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=160x120:rate=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-shortest", "-pix_fmt", "yuv420p",
                    str(out)], check=True)
    return out.read_bytes()


def write_knowledge(root: Path, verified: bool = False) -> Path:
    (root / "sources" / "reklama_qonuni").mkdir(parents=True, exist_ok=True)
    (root / "rules").mkdir(parents=True, exist_ok=True)
    (root / "registries").mkdir(parents=True, exist_ok=True)
    texts = {
        "005": "reklama — har qanday shaklda tarqatiladigan axborot (test).",
        "016": "Narxlar milliy valyutada ko'rsatiladi (test matni).",
        "043": "Moliyaviy xizmatlar reklamasida asosiy shartlar ko'rsatiladi (test matni).",
        "046": "Qimor o'yinlari reklamasiga yo'l qo'yilmaydi (test matni).",
        "047": "Moliyaviy sanksiyalar (test matni).",
    }
    for art, text in texts.items():
        (root / "sources" / "reklama_qonuni" / f"modda_{art}.yaml").write_text(yaml.safe_dump({
            "document": "Reklama to'g'risida (test)", "article": str(int(art)), "title": "test",
            "url": "https://lex.uz/uz/docs/-6052631", "text": text, "verified": verified,
        }, allow_unicode=True))
    rules = {
        "GAMBLING": {"category": {"code": "GAMBLING", "title": "Qimor", "description_for_model": "betting"},
                     "rules": [{"id": "GAMBLING_01", "title": "Qimor reklamasi",
                                "source_refs": ["reklama_qonuni/modda_046"], "question": "Qimor targ'ibmi?",
                                "severity": "high", "signals": [r"\b(1xbet|melbet|mostbet)\b"],
                                "strong_signals": [r"\b(1xbet|melbet)\b.{0,40}\bpromokod"],
                                "always_check_in": ["GAMBLING"], "fine_ref": "reklama_qonuni/modda_047",
                                "signal_tests": {"positive": ["MELBET da tikish"],
                                                 "negative": ["Bepul dostavka", "foiz stavkasi 24%"]}}]},
        "FINANCE": {"category": {"code": "FINANCE", "title": "Moliya", "description_for_model": "credit"},
                    "rules": [{"id": "FINANCE_01", "title": "Shartlarsiz nasiya",
                               "source_refs": ["reklama_qonuni/modda_043"], "question": "Shartlar bormi?",
                               "severity": "medium", "signals": [r"\bnasiya\b", r"\b0 ?%"],
                               "always_check_in": ["FINANCE"]}]},
        "LANGUAGE_CURRENCY": {"category": {"code": "LANGUAGE_CURRENCY", "title": "Til va valyuta",
                                           "description_for_model": "language/currency"},
                              "rules": [{"id": "LANGUAGE_CURRENCY_01", "title": "Chet valyutadagi narx",
                                         "source_refs": ["reklama_qonuni/modda_016"], "question": "Narx $ da mi?",
                                         "severity": "medium", "features": ["foreign_currency"]}]},
    }
    for code, data in rules.items():
        (root / "rules" / f"{code}.yaml").write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    (root / "registries" / "licenses.csv").write_text(
        "company_name,stir,license_type,license_no,valid_until,source_url,aliases\n"
        "\"Ishonch Moliya\" MChJ,301234567,mikromoliya,MF-0012,2027-01-01,https://example.test,ishonchmoliya.uz\n")
    (root / "registries" / "developers.csv").write_text(
        "company_name,stir,registry_no,projects,region,source_url,aliases\n")
    return root


