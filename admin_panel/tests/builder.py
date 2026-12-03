"""A small door1.db + core.db for the panel tests.

Both are created with the parser's and the core's own Alembic migrations, so the schema is always
the real one and a schema change that breaks the panel's SQL shows up here. Then a handful of rows
with known ids and texts are written. The real databases are never touched.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image

SOLID_ADD = Path(__file__).resolve().parents[2]
KNOWLEDGE_SRC = SOLID_ADD / "main_yadro" / "knowledge"
PARSER_FIXTURES = SOLID_ADD / "telegram_channels_door" / "tests" / "fixtures"

ITEM_AD = "11111111-1111-4111-8111-111111111111"
ITEM_XSS = "22222222-2222-4222-8222-222222222222"
ITEM_VIDEO = "33333333-3333-4333-8333-333333333333"
ITEM_ERROR = "44444444-4444-4444-8444-444444444444"
ITEM_PROC = "55555555-5555-4555-8555-555555555555"
ITEM_OLD = "66666666-6666-4666-8666-666666666666"
ITEM_FOREIGN = "77777777-7777-4777-8777-777777777777"  # a channel the core judged out_of_scope

AD_TEXT_V1 = "Kredit 0% foizsiz! Narxi 120$ dan.\nReklama"
AD_TEXT = "Kredit 0% foizsiz! Narxi 100$ dan.\nBatafsil: +998 90 123 45 67\nReklama"
XSS_TEXT = "<script>alert('xss')</script> Salom DUNYO"
XSS_HTML = ('<script>alert(1)</script><b onclick="steal()">Salom</b> <a href="javascript:alert(2)">bos</a>'
            '<tg-emoji emoji-id="5">😀</tg-emoji>')
IMAGE_DESCRIPTION = "Bank logotipi va narx"
FOREIGN_TEXT = "Kredit bez spravok! Promokod BONUS100"
PRECEDENT_HIT = {"name": "Sharofiddin Travel", "kind": "company", "category": "LICENSE_REGISTRY",
                 "decision_date": "2026-02-20", "source_url": "javascript:alert(9)", "verified": False,
                 "matched_on": "post_text", "value": "sharofiddintravel", "method": "phrase"}

CHANNELS_YAML = """\
# test watch list
channels:
  - username: kanal_a
    category: news
    tier: high
  - username: kanal_b
    category: finance
    active: false
    tier: off
  - username: kanal_c
    category: retail
    tier: control
  - username: kanal_d
    category: finance
    tier: high
"""

UMRA_REASON = "umra: rasmiy ro'yxatda topilmadi"
ADVERTISER = {"name": "Hikmat Umra Travel", "type": "company", "license_claimed": True,
              "license_text": "Litsenziya № AA-77", "service": "umra"}
ZIP_CURRENT = "evidence/20261125_kanal_a_101.zip"
ZIP_BAD_SHA = "evidence/20261125_kanal_c_201.zip"

CYCLE_OLD = "aaaaaaaa-0000-4000-8000-000000000001"
CYCLE_NEW = "bbbbbbbb-0000-4000-8000-000000000002"


def jpeg(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(buf, "JPEG")
    return buf.getvalue()


IMAGE = jpeg((200, 30, 30))
THUMB = jpeg((30, 30, 200))
VIDEO = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 40


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


IMAGE_SHA, THUMB_SHA, VIDEO_SHA = sha(IMAGE), sha(THUMB), sha(VIDEO)


class Fixture:
    def __init__(self, root: Path, now: datetime | None = None, core_revision: str = "head"):
        self.root = root
        self.core_revision = core_revision  # "head" or e.g. "0001" (a core.db without the 0002 columns)
        self.now = now or datetime.now(timezone.utc)
        self.door_dir = root / "door1_data"
        self.door1_db = self.door_dir / "door1.db"
        self.core_dir = root / "core_data"
        self.core_db = self.core_dir / "core.db"
        self.knowledge = root / "knowledge"
        self.channels_yaml = root / "channels.yaml"
        self.logs = root / "logs"

    def t(self, minutes_ago: float) -> str:
        return (self.now - timedelta(minutes=minutes_ago)).replace(tzinfo=None).isoformat(sep=" ")

    def media_rel(self, data: bytes, ext: str) -> str:
        digest = sha(data)
        rel = f"media/{digest[:2]}/{digest}.{ext}"
        path = self.door_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return rel

    def build(self) -> Fixture:
        from alembic import command

        from db.session import upgrade_db as upgrade_door
        from yadro.db.session import alembic_config as core_alembic

        self.door_dir.mkdir(parents=True)
        self.core_dir.mkdir(parents=True)
        upgrade_door(f"sqlite:///{self.door1_db}")
        command.upgrade(core_alembic(f"sqlite:///{self.core_db}"), self.core_revision)
        shutil.copytree(KNOWLEDGE_SRC, self.knowledge)
        self.channels_yaml.write_text(CHANNELS_YAML, encoding="utf-8")
        (self.door_dir / "outside.jpg").write_bytes(IMAGE)  # for the symlink-escape test
        (self.door_dir / "media" / "zz").mkdir(parents=True)
        (self.door_dir / "media" / "zz" / "link.jpg").symlink_to(self.door_dir / "outside.jpg")
        self._files()
        self._door()
        self._core()
        return self

    @property
    def evidence_dir(self) -> Path:
        return self.core_dir / "evidence"

    @property
    def eval_dir(self) -> Path:
        return self.root / "eval"

    @property
    def digests_dir(self) -> Path:
        return self.core_dir / "digests"

    def zip_bytes(self, name: str, text: str) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(f"{name}/post.txt", text)
        return buf.getvalue()

    def _files(self) -> None:
        """Evidence zips (core v3), eval batches and digests: the files the core writes beside core.db."""
        ev = self.evidence_dir
        ev.mkdir()
        (ev / ZIP_CURRENT.split("/")[1]).write_bytes(self.zip_bytes("20261125_kanal_a_101", AD_TEXT))
        (ev / ZIP_BAD_SHA.split("/")[1]).write_bytes(b"changed after the index row was written")
        (ev / ".build-20261125_kanal_a_101-abcd.zip").write_bytes(b"half-written")
        (self.core_dir / "outside.zip").write_bytes(b"not evidence")
        (ev / "link.zip").symlink_to(self.core_dir / "outside.zip")
        (ev / "notes.txt").write_text("not a zip", encoding="utf-8")

        b1 = self.eval_dir / "batch_001"
        b1.mkdir(parents=True)
        (b1 / "selection.json").write_text(json.dumps({"batch": "batch_001", "created_at": "2026-12-02T05:14:24+00:00",
                                                       "method": "stratified", "n_selected": 3,
                                                       "rules_version": "e7e49dab2b24"}), encoding="utf-8")
        (b1 / "labels.csv").write_text(
            "item_id,channel,post_url,text_excerpt,gold_is_ad,gold_category,gold_violation,gold_rule_ids,labeler,notes\n"
            f"{ITEM_AD},kanal_a,https://t.me/kanal_a/101,Kredit,yes,FINANCE,yes,FINANCE_01,Ali,\n"
            f"{ITEM_XSS},kanal_a,https://t.me/kanal_a/102,Salom,,,,,,\n"
            f"{ITEM_VIDEO},kanal_c,https://t.me/kanal_c/201,Video,,,,,,\n", encoding="utf-8")
        (b1 / "view.html").write_text("<script>localStorage</script>", encoding="utf-8")
        b2 = self.eval_dir / "batch_002"
        b2.mkdir()
        (b2 / "labels.csv").write_text("item_id,gold_is_ad\nx,no\n", encoding="utf-8")
        (b2 / "report.md").write_text("# Hisobot\n\nprecision 0.91 <script>alert(1)</script>\n", encoding="utf-8")

        dg = self.digests_dir
        dg.mkdir()
        (dg / "digest_20261202-0900.md").write_text("# Digest\n\n<b>2 ta yangi holat</b>\n", encoding="utf-8")
        (dg / "digest_20261202-0900.html").write_text("<html><body><h1>Digest</h1><script>alert(1)</script>"
                                                      "</body></html>", encoding="utf-8")
        (dg / "notes.html").write_text("not a digest", encoding="utf-8")
        rp = self.core_dir / "reports"
        rp.mkdir()
        (rp / "channel_report_20261202-1100.md").write_text("# Kanal hisoboti\n\nkanal_a: high <i>x</i>\n",
                                                          encoding="utf-8")

    # --- door1.db -------------------------------------------------------------------------

    def _door(self) -> None:
        con = sqlite3.connect(self.door1_db)
        con.executemany(
            "INSERT INTO sources (id, platform, username, title, subscribers, category, is_active, status, last_error, "
            "last_fetched_at, last_post_id, added_by, added_at) VALUES (?, 'telegram', ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "'config', ?)", [
                (1, "kanal_a", "Kanal A", 1500, "news", 1, "ok", None, self.t(10), 103, self.t(5000)),
                (2, "kanal_b", "Kanal B", 900, "finance", 0, "preview_disabled",
                 "channel exists but its web preview is disabled", self.t(10), None, self.t(5000)),
                (3, "kanal_c", "Kanal C", 300, "retail", 1, "error", "page before=200: error HTTP 500",
                 self.t(10), 202, self.t(5000)),
                (4, "kanal_d", "Kanal D", 50, "finance", 1, "ok", None, self.t(10), 301, self.t(5000)),
            ])
        image, thumb, video = self.media_rel(IMAGE, "jpg"), self.media_rel(THUMB, "jpg"), self.media_rel(VIDEO, "mp4")

        def item(item_id, source_id, ref, text, *, html=None, status="pending", edited=0, posted=60, fetched=55,
                 raw_meta=None):
            channel, post_id = ref.split("/")
            con.execute(
                "INSERT INTO items (id, gate, source_id, external_ref, post_id, url, text, text_html, language_hint, "
                "posted_at, fetched_at, last_seen_at, views, author_signature, forwarded_from, is_edited, "
                "content_hash, analysis_status, raw_meta) VALUES (?, 'telegram', ?, ?, ?, ?, ?, ?, 'uz-latn', ?, ?, "
                "?, 500, NULL, NULL, ?, ?, ?, ?)",
                (item_id, source_id, ref, int(post_id), f"https://t.me/{ref}", text, html, self.t(posted),
                 self.t(fetched), self.t(fetched), edited, sha(text.encode()), status, json.dumps(raw_meta or {})))

        def snapshot(item_id, version, text, minutes_ago):
            con.execute(
                "INSERT INTO snapshots (item_id, version, html, html_sha256, captured_at, page_url, page_path, "
                "page_sha256, content_hash, state) VALUES (?, ?, ?, ?, ?, 'https://t.me/s/kanal_a', NULL, NULL, ?, ?)",
                (item_id, version, f"<div class=\"tgme_widget_message\">{text}</div>", sha(text.encode()),
                 self.t(minutes_ago), sha(text.encode()), json.dumps({"text": text, "media": []})))

        def media(item_id, type_, status, position, rel=None, digest=None, meta=None, duration=None):
            con.execute(
                "INSERT INTO media (item_id, type, original_url, local_path, sha256, mime, size_bytes, width, height, "
                "duration_sec, position, status, meta) VALUES (?, ?, 'https://cdn.example/x', ?, ?, NULL, NULL, NULL, "
                "NULL, ?, ?, ?, ?)", (item_id, type_, rel, digest, duration, position, status, json.dumps(meta or {})))

        item(ITEM_AD, 1, "kanal_a/101", AD_TEXT, html="<b>Kredit 0%</b> foizsiz!", status="done", edited=1,
             posted=180, fetched=120)
        snapshot(ITEM_AD, 1, AD_TEXT_V1, 170)
        snapshot(ITEM_AD, 2, AD_TEXT, 120)
        media(ITEM_AD, "image", "stored", 0, image, IMAGE_SHA, {"kind": "photo"})
        con.executemany("INSERT INTO entities (item_id, type, value, raw, context) VALUES (?, ?, ?, ?, ?)", [
            (ITEM_AD, "phone", "+998901234567", "+998 90 123 45 67", "Batafsil: +998 90 123 45 67"),
            (ITEM_AD, "url", "https://bank.example/kredit", "bank.example/kredit", "havola"),
        ])

        item(ITEM_XSS, 1, "kanal_a/102", XSS_TEXT, html=XSS_HTML, posted=90, fetched=85,
             raw_meta={"buttons": [{"text": "Bos", "url": "javascript:alert(4)"}]})
        snapshot(ITEM_XSS, 1, XSS_TEXT, 85)
        media(ITEM_XSS, "document", "unavailable", 0,
              meta={"kind": "document", "file_name": "narx.pdf", "reason": "documents are not served in the web preview"})

        item(ITEM_VIDEO, 3, "kanal_c/201", "Video post", status="done", posted=70, fetched=65)
        snapshot(ITEM_VIDEO, 1, "Video post", 65)
        media(ITEM_VIDEO, "video", "stored", 0, video, VIDEO_SHA, {"kind": "video", "downloadable": True}, 12)
        media(ITEM_VIDEO, "video", "deferred", 1, meta={"kind": "video", "downloadable": False,
                                                        "reason": "Media is too big", "page_url": "https://t.me/kanal_c/201"},
              duration=600)
        media(ITEM_VIDEO, "image", "stored", 2, thumb, THUMB_SHA, {"kind": "video_thumb", "thumb_of_position": 1})

        item(ITEM_ERROR, 3, "kanal_c/202", "Xato bilan tugagan post", status="error", posted=50, fetched=45)
        snapshot(ITEM_ERROR, 1, "Xato bilan tugagan post", 45)
        item(ITEM_PROC, 1, "kanal_a/103", "Hozir tahlil qilinmoqda", status="processing", posted=40, fetched=35)
        snapshot(ITEM_PROC, 1, "Hozir tahlil qilinmoqda", 35)
        item(ITEM_OLD, 2, "kanal_b/50", "Eski post", posted=4400, fetched=4400)
        snapshot(ITEM_OLD, 1, "Eski post", 4400)
        item(ITEM_FOREIGN, 4, "kanal_d/301", FOREIGN_TEXT, status="done", posted=155, fetched=150)
        snapshot(ITEM_FOREIGN, 1, FOREIGN_TEXT, 150)
        media(ITEM_FOREIGN, "document", "skipped_unsafe", 0,
              meta={"kind": "document", "file_name": "setup.apk", "reason": "installer: refused"})
        con.executemany("INSERT INTO entities (item_id, type, value, raw, context) VALUES (?, ?, ?, ?, ?)", [
            (ITEM_FOREIGN, "promo_code", "BONUS100", "BONUS100", "Promokod BONUS100"),
            (ITEM_FOREIGN, "ref_link", "https://x.example/?ref=abc", "x.example/?ref=abc", "ref"),
        ])

        if "tier" in {r[1] for r in con.execute("PRAGMA table_info(sources)")}:  # door migration 0003
            con.executemany("UPDATE sources SET tier = ? WHERE username = ?",
                            [("high", "kanal_a"), ("off", "kanal_b"), ("control", "kanal_c"), ("high", "kanal_d")])
        # door migration 0002: check-deleted found kanal_c/201 gone (snapshots and media are kept)
        con.execute("UPDATE items SET deleted_at = ?, deleted_checked_at = ? WHERE id = ?",
                    (self.t(30), self.t(10), ITEM_VIDEO))

        def run(cycle, source_id, username, mode, status, started, new=0, errors=()):
            con.execute(
                "INSERT INTO fetch_runs (cycle_id, source_id, username, mode, status, started_at, finished_at, "
                "pages_fetched, new_count, edited_count, unchanged_count, media_stored, errors) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 0, 5, 0, ?)",
                (cycle, source_id, username, mode, status, self.t(started), self.t(started - 0.5), new,
                 json.dumps(list(errors))))

        run(CYCLE_OLD, 1, "kanal_a", "daemon", "ok", 125, new=3)
        run(CYCLE_OLD, 2, "kanal_b", "daemon", "skipped", 124,
            errors=[{"error": "preview_disabled", "detail": "channel exists but its web preview is disabled"}])
        run(CYCLE_OLD, 3, "kanal_c", "daemon", "ok", 123, new=2)
        run(CYCLE_OLD, None, None, "videos", "ok", 122)
        run(CYCLE_NEW, 1, "kanal_a", "daemon", "ok", 12, new=1)
        run(CYCLE_NEW, 2, "kanal_b", "daemon", "skipped", 11,
            errors=[{"error": "preview_disabled", "detail": "channel exists but its web preview is disabled"}])
        run(CYCLE_NEW, 3, "kanal_c", "daemon", "error", 10,
            errors=[{"error": "page before=200: error HTTP 500", "before": 200}])
        con.commit()
        con.close()

    # --- core.db --------------------------------------------------------------------------

    def _core(self) -> None:
        con = sqlite3.connect(self.core_db)

        def analysis(aid, item_id, snapshot_id, status, *, trigger="queue", is_ad=None, risk=None, categories=(),
                     finished=100, error=None, cost=0.0, summary=None):
            con.execute(
                "INSERT INTO analyses (id, item_id, gate, evidence_snapshot_id, \"trigger\", started_at, finished_at, "
                "status, is_ad, ad_confidence, categories, advertiser_guess, risk_level, risk_score, summary_uz, "
                "combined_text, language_stats, media_not_analyzed, media_gaps, prefilter, candidate_rules, "
                "dropped_violations, stages, rules_version, pipeline_version, models, cost_usd, tokens_in, tokens_out, "
                "cache_read_tokens, duration_ms, error) VALUES (?, ?, 'telegram', ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, "
                "?, ?, '{}', 0, '[]', ?, ?, ?, ?, 'oldversion01', '1-test', ?, ?, 1000, 200, 0, 1500, ?)",
                (aid, item_id, snapshot_id, trigger, self.t(finished + 1), self.t(finished), status, is_ad,
                 0.9 if is_ad is not None else None, json.dumps(list(categories)), risk,
                 0.8 if risk == "high" else 0.0, summary, "[post_text]\n...",
                 json.dumps({"signal_hits": {"FINANCE_01": ["post_text: kredit"]}, "strong_hits": {},
                             "flags": {"foreign_currency": True}, "foreign_currency": ["post_text: 100$"],
                             "ad_marker": "reklama", "language": {"shares": {"uz-latn": 1.0}, "words": 9,
                                                                  "has_state_language": True}}),
                 json.dumps(["FINANCE_01", "LANGUAGE_CURRENCY_01"]),
                 json.dumps([{"rule_id": "MADE_UP_99", "reason": "unknown rule", "quote": "x"}] if aid == 2 else []),
                 json.dumps({"extract": {"status": "ok", "ms": 120, "chunks": 2}, "classify": {"status": "ok", "ms": 900}}),
                 json.dumps({"classify": "gemini-3.5-flash-lite", "legal": "gemini-4-hydrogen"}), cost, error))

        analysis(1, ITEM_AD, "1", "done", is_ad=1, risk="medium", categories=["FINANCE"], finished=160, cost=0.002)
        analysis(2, ITEM_AD, "2", "done", is_ad=1, risk="high", categories=["FINANCE"], finished=110, cost=0.014,
                 summary="Moliyaviy xizmat reklamasida asosiy shartlar ko'rsatilmagan.")
        analysis(3, ITEM_VIDEO, "4", "done", is_ad=0, risk="none", finished=60, cost=0.001,
                 summary="Material reklama deb topilmadi.")
        analysis(4, ITEM_ERROR, "5", "error", finished=40, error="TimeoutError: legal stage")
        analysis(5, ITEM_AD, "2", "done", trigger="dry", is_ad=1, risk="low", categories=["GAMBLING"], finished=20)
        analysis(6, ITEM_FOREIGN, "8", "done", is_ad=1, risk="high", categories=["FINANCE"], finished=140,
                 cost=0.0)

        image_source = f"image:{IMAGE_SHA[:12]}"
        con.executemany(
            "INSERT INTO chunks (id, analysis_id, ord, source_id, kind, media_sha256, frame_index, text, text_latin, "
            "visual_description, language, extraction_id) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, NULL)", [
                (1, 1, 0, "post_text", "post_text", None, AD_TEXT_V1, None, "uz-latn"),
                (2, 2, 0, "post_text", "post_text", None, AD_TEXT, None, "uz-latn"),
                (3, 2, 1, image_source, "image", IMAGE_SHA, "OCR: 0% KREDIT", IMAGE_DESCRIPTION, "uz-latn"),
                (4, 3, 0, "post_text", "post_text", None, "Video post", None, "uz-latn"),
                (5, 3, 1, f"video_audio:{VIDEO_SHA[:12]}", "video_audio", VIDEO_SHA, "Nutq matni", None, "uz"),
            ])

        def violation(vid, rule, category, severity, quote, source, verified, method, start, end, matched,
                      refs, confidence=0.9):
            con.execute(
                "INSERT INTO violations (id, analysis_id, rule_id, category, severity, severity_base, evidence_quote, "
                "evidence_source, matched_source, verified_evidence, match_score, match_method, match_start, match_end, "
                "matched_text, explanation, confidence, source_refs, source_verified, fine_ref, registry_check_ids) "
                "VALUES (?, 2, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'reklama_qonuni/modda_047', ?)",
                (vid, rule, category, severity, severity, quote, source, source if verified else None, verified,
                 100.0 if verified else None, method, start, end, matched, f"Izoh {rule}", confidence,
                 json.dumps(refs), json.dumps([1] if rule == "FINANCE_01" else [])))

        violation(1, "FINANCE_01", "FINANCE", "medium", "Kredit 0% foizsiz", "post_text", 1, "exact", 0, 17,
                  "Kredit 0% foizsiz", ["reklama_qonuni/modda_043", "reklama_qonuni/modda_016"])
        start = IMAGE_DESCRIPTION.index("narx")
        violation(2, "LANGUAGE_CURRENCY_01", "LANGUAGE_CURRENCY", "medium", "narx", image_source, 1, "visual",
                  start, start + 4, "narx", ["reklama_qonuni/modda_016"], confidence=0.7)
        violation(3, "GAMBLING_01", "GAMBLING", "high", "1xbet promokod bilan", "post_text", 0, "none", None, None,
                  None, ["reklama_qonuni/modda_046"], confidence=0.6)
        con.execute(
            "INSERT INTO violations (id, analysis_id, rule_id, category, severity, severity_base, evidence_quote, "
            "evidence_source, matched_source, verified_evidence, match_score, match_method, match_start, match_end, "
            "matched_text, explanation, confidence, source_refs, source_verified, fine_ref, registry_check_ids) "
            "VALUES (4, 6, 'FINANCE_02', 'FINANCE', 'high', 'high', 'Kredit bez spravok', 'post_text', 'post_text', 1, "
            "100.0, 'exact', 0, 18, 'Kredit bez spravok', 'Izoh', 0.9, '[\"reklama_qonuni/modda_042\"]', 0, NULL, '[]')")
        con.execute(
            "INSERT INTO registry_checks (id, analysis_id, entity_type, entity_value, registry, matched, match_method, "
            "score, match_details, created_at) VALUES (1, 2, 'license_no', 'MF-0012', 'licenses', 0, NULL, NULL, "
            "'{\"candidate\": \"Ishonch Moliya\"}', ?)", (self.t(110),))
        con.executemany(
            "INSERT INTO api_calls (analysis_id, stage, provider, model, request_hash, from_cache, tokens_in, "
            "tokens_out, thinking_tokens, cached_tokens, audio_seconds, cost_usd, duration_ms, status, error, "
            "response_json, created_at) VALUES (?, ?, 'gemini', ?, ?, ?, ?, ?, 0, 0, NULL, ?, 500, 'ok', NULL, NULL, ?)",
            [
                (2, "classify", "gemini-3.5-flash-lite", "h1", 0, 1000, 100, 0.001, self.t(110)),
                (2, "vision", "gemini-3.5-flash-lite", "h2", 0, 1500, 300, 0.002, self.t(110)),
                (2, "legal", "gemini-4-hydrogen", "h3", 0, 3000, 400, 0.010, self.t(110)),
                (2, "summary", "gemini-4-hydrogen", "h4", 0, 500, 80, 0.001, self.t(110)),
                (1, "classify", "gemini-3.5-flash-lite", "h1", 1, 0, 0, 0.0, self.t(160)),
                (None, "classify", "gemini-3.5-flash-lite", "ping", 0, 10, 5, 0.0001, self.t(3000)),
            ])
        con.executemany(
            "INSERT INTO queue_state (gate, item_id, snapshot_id, attempts, last_error, claimed_at, next_attempt_at, "
            "last_analysis_id) VALUES ('telegram', ?, ?, ?, ?, ?, NULL, ?)", [
                (ITEM_AD, "2", 0, None, None, 2),
                (ITEM_ERROR, "5", 3, "TimeoutError: legal stage", None, 4),
                (ITEM_PROC, "6", 0, None, self.t(45), None),
            ])
        if self.core_revision != "0001":
            self._core_v2(con)
        if self.core_revision not in ("0001", "0002"):
            self._core_v3(con)
        con.commit()
        con.close()

    def _core_v2(self, con) -> None:
        """Columns and tables of core migration 0002: triage, scope, precedents, source_scope, costs."""
        con.execute("UPDATE analyses SET triage_tier = 'full', triage_score = 85, triage_reasons = ?, "
                    "triage_control = 0, scope = 'uz', precedent_hits = ? WHERE id = 2",
                    (json.dumps(["strong: nasiya", "ad marker"]), json.dumps([PRECEDENT_HIT])))
        # kanal_c has no source_scope row, so the core leaves scope NULL: reports must keep such analyses.
        con.execute("UPDATE analyses SET triage_tier = 'cheap', triage_score = 30, triage_reasons = '[]' WHERE id = 3")
        con.execute("UPDATE analyses SET triage_tier = 'full', triage_score = 70, scope = 'out_of_scope' WHERE id = 6")
        con.executemany(
            "INSERT INTO source_scope (gate, username, scope, uz_score, foreign_score, reasons, posts_considered, "
            "computed_at) VALUES ('telegram', ?, ?, ?, ?, ?, 40, ?)", [
                ("kanal_a", "uz", 9.0, 1.0, json.dumps(["uz words 100%"]), self.t(60)),
                ("kanal_b", "unknown", 1.0, 1.0, json.dumps([]), self.t(60)),
                ("kanal_d", "out_of_scope", 0.0, 6.0, json.dumps(["ru words 95%", "foreign places: moskva"]),
                 self.t(60)),
            ])
        def bucket(calls, cost, tin, tout, hits=0):  # the shape yadro/costs.py record_run writes
            return {"calls": calls, "cache_hits": hits, "cost_usd": cost, "tokens_in": tin, "tokens_out": tout}

        con.executemany(
            "INSERT INTO costs (id, \"trigger\", started_at, finished_at, items, api_calls, tokens_in, tokens_out, "
            "cached_tokens, cost_usd, by_stage, by_model, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)", [
                (1, "run-once", self.t(112), self.t(108), 3, 5, 6000, 880, 0.014,
                 json.dumps({"classify": bucket(2, 0.001, 1000, 100, hits=1), "vision": bucket(1, 0.002, 1500, 300),
                             "legal": bucket(1, 0.01, 3000, 400), "summary": bucket(1, 0.001, 500, 80)}),
                 json.dumps({"gemini-4-hydrogen": bucket(2, 0.011, 3500, 480),
                             "gemini-3.5-flash-lite": bucket(3, 0.003, 2500, 400, hits=1)}),
                 "tiers full=2, cheap=1"),
                (2, "daemon", self.t(22), self.t(20), 1, 0, 0, 0, 0.0, "{}", "{}", "sinov"),
            ])

    def _core_v3(self, con) -> None:
        """Core migration 0003: review flags, advertiser, registry results, evidence index; plus the 0002
        funnel tables."""
        con.execute("UPDATE analyses SET needs_review = 1, review_reasons = ?, advertiser = ? WHERE id = 2",
                    (json.dumps([UMRA_REASON]), json.dumps(ADVERTISER)))
        con.execute("UPDATE analyses SET needs_review = 0, advertiser = ? WHERE id = 3",
                    (json.dumps({"name": None, "type": "unknown", "license_claimed": False, "license_text": None,
                                 "service": "none"}),))
        con.execute("UPDATE violations SET confirmed = 1, needs_review = 0 WHERE id = 1")
        # violation 2: model text written before the core scrubbed "litsenziyasiz"
        con.execute("UPDATE violations SET confirmed = 0, needs_review = 1, "
                    "explanation = 'Reklama beruvchi litsenziyasiz faoliyat yuritadi' WHERE id = 2")
        # violation 3 (and 4) stay NULL: made before v3

        def check(cid, registry, result, service, *, key_type=None, value="-", confidence=None, review=False,
                  row=None, details=None, matched=False):
            con.execute(
                "INSERT INTO registry_checks (id, analysis_id, entity_type, entity_value, registry, matched, "
                "match_method, score, match_details, created_at, result, key_type, confidence, needs_review, "
                "service, matched_row, registry_fetched_at, registry_sha256) VALUES (?, 2, ?, ?, ?, ?, NULL, NULL, ?, "
                "?, ?, ?, ?, ?, ?, ?, '2026-12-02T05:13:59+00:00', ?)",
                (cid, key_type or "service", value, registry, matched, json.dumps(details or {}), self.t(110), result,
                 key_type, confidence, review, service, json.dumps(row) if row else None, "ab" * 32))

        row = {"name_raw": "Ishonch Moliya MChJ", "name_norm": "ishonch moliya", "stir": "301234567",
               "license_no": "MF-0012", "license_valid_until": "2027-01-01", "phones": "+998901234567",
               "domains": "ishonch.uz", "region": "Toshkent", "status": "active", "extra": {}}
        check(2, "microfinance", "match", "mfo", key_type="license_no", value="MF-0012", confidence=1.0, row=row,
              matched=True)
        check(3, "umra_operators", "no_match", "umra", review=True,
              details={"reason": "not_found", "keys_tried": ["phone", "name"],
                       "key_values": {"phone": "+998901234567", "name": "hikmat umra travel"},
                       "candidate": {"name_raw": "Hikmat Travel", "score": 72.0, "partial_name": True}})
        check(4, "banks", "ambiguous", "bank", key_type="name", value="milliy", confidence=0.6, review=True,
              details={"reason": "several_rows", "candidates": [{"name_raw": "Milliy Bank"},
                                                                 {"name_raw": "Milliy Invest Bank"}]})
        check(5, "developers", "not_applicable", "developer", review=True,
              details={"reason": "registry_unavailable", "todo": "ro'yxat topilmadi"})
        check(6, "pawnshops", "expired", "lombard", key_type="stir", value="309999999", confidence=1.0, review=True,
              row={**row, "name_raw": "Oltin Lombard", "status": "expired", "license_valid_until": "2025-01-01"},
              details={"status": "expired"}, matched=True)

        current = (self.evidence_dir / ZIP_CURRENT.split("/")[1]).read_bytes()

        def evidence(eid, aid, item_id, zip_path, digest, minutes_ago, deleted=0):
            con.execute(
                "INSERT INTO evidence_index (id, analysis_id, gate, item_id, created_at, path, zip_path, zip_sha256, "
                "manifest_sha256, size_bytes, files, risk_level, post_deleted) VALUES (?, ?, 'telegram', ?, ?, ?, ?, "
                "?, ?, 4096, 6, 'high', ?)",
                (eid, aid, item_id, self.t(minutes_ago), zip_path[:-4], zip_path, digest, "cd" * 32, deleted))

        evidence(1, 1, ITEM_AD, ZIP_CURRENT, "00" * 32, 150)  # replaced by the rebuild below
        evidence(2, 2, ITEM_AD, ZIP_CURRENT, sha(current), 100)
        evidence(3, 3, ITEM_VIDEO, ZIP_BAD_SHA, "11" * 32, 50, deleted=1)
        evidence(4, 6, ITEM_FOREIGN, "evidence/.build-20261125_kanal_a_101-abcd.zip", "22" * 32, 40)
        evidence(5, 6, ITEM_FOREIGN, "evidence/link.zip", "33" * 32, 39)
        evidence(6, 6, ITEM_FOREIGN, "evidence/../outside.zip", "44" * 32, 38)
        evidence(7, 6, ITEM_FOREIGN, "evidence/notes.txt", "55" * 32, 37)

        def node(ref, node_type, *, tracked=False, scope=None, probe="ok", title=None, counter=None):
            con.execute(
                "INSERT INTO funnel_nodes (ref, display_name, node_type, probe_status, title, counter, counter_kind, "
                "description, scope, probed_at, tracked) VALUES (?, ?, ?, ?, ?, ?, 'subscribers', ?, ?, ?, ?)",
                (ref, ref, node_type, probe, title, counter, "<img src=x onerror=alert(3)>", scope, self.t(100),
                 tracked))

        node("promo_kanal", "channel", scope="uz", title="Promo <b>Kanal</b>", counter=1200)
        node("chet_kanal", "channel", scope="out_of_scope", title="Chet kanal")
        node("nomalum_nom", "unknown", probe=None)
        node("guruh_x", "group", title="Guruh X")
        node("kanal_c", "channel", tracked=True, title="Kanal C")

        def edge(src_id, src, dst, kind, count, evidence=()):
            con.execute(
                "INSERT INTO funnel_edges (src_source_id, src_username, dst_ref, kind, count, first_seen, last_seen, "
                "evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (src_id, src, dst, kind, count, self.t(200), self.t(100), json.dumps(list(evidence))))

        if "signal_posts" in {r[1] for r in con.execute("PRAGMA table_info(funnel_nodes)")}:  # core 0004
            con.execute("UPDATE funnel_nodes SET signal_posts = 2 WHERE ref = 'promo_kanal'")
        edge(1, "kanal_a", "promo_kanal", "tg_link", 3, ["https://t.me/kanal_a/101", "javascript:alert(5)"])
        edge(1, "kanal_a", "chet_kanal", "forward", 1)
        edge(1, "kanal_a", "nomalum_nom", "mention", 1)
        edge(3, "kanal_c", "guruh_x", "mention", 2)
        edge(1, "kanal_a", "kanal_c", "forward", 1)
        edge(1, "kanal_a", "kanal_d", "shared_promo", 5)


TOTAL_COST = 0.001 + 0.002 + 0.010 + 0.001 + 0.0001
