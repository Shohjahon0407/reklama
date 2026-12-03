"""Evidence packages (yadro/evidence.py, `evidence` command): layout, hashes, zip, offline HTML."""

import gzip
import hashlib
import html
import importlib.metadata
import json
import re
import socket
import sqlite3
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select, update

import yadro.evidence as evidence_mod
from main_yadro.readers import door1
from yadro.__main__ import main
from yadro.db.models import Analysis, EvidenceIndex, RegistryCheck
from yadro.evidence import (DELETED_BADGE, FOOTER, EvidenceError, build_package, html_text, offline_html,
                            package_name, select_analyses, verify_package)
from yadro.prompts import prompt_version
from yadro_testkit import jpeg, write_knowledge

MELBET = "MELBET promokod: BONUS100 — 200% bonus! Reklama"
HOSTILE = "MELBET promokod: BONUS100 <script>alert(1)</script> — 200% bonus! Reklama"
# A Telegram post block with every kind of external reference the offline copy must drop.
BLOCK = """<div class="tgme_widget_message js-widget_message" data-post="testkanal/101" onclick="steal()">
<div class="tgme_widget_message_user"><a href="https://t.me/testkanal"><i class="tgme_widget_message_user_photo">
<img src="https://cdn4.telesco.pe/file/avatar.jpg" srcset="https://cdn4.telesco.pe/a.jpg 2x"></i></a></div>
<div class="tgme_widget_message_bubble"><i class="tgme_widget_message_bubble_tail"><svg width="9"><image
href="https://evil.example/x.png"/><script>alert('svg')</script></svg></i>
<link rel="stylesheet" href="https://telegram.org/css/widget.css"><style>body{background:url(https://e.x/b.png)}</style>
<a class="tgme_widget_message_photo_wrap" href="https://t.me/testkanal/101?single"
 style="width:800px;background-image:url('https://cdn4.telesco.pe/file/photo.jpg')"></a>
<div class="tgme_widget_message_text js-message_text" dir="auto">MELBET promokod: <b>BONUS100</b><br>200% bonus!
<a href="javascript:alert(1)">bosing</a> <a href="https://melbet.example/?ref=1" onclick="return confirm(1)">sayt</a>
<i class="emoji" style="background-image:url('//telegram.org/img/emoji/40/F09F8D8F.png')"><b>🍏</b></i>
&lt;b&gt;matn&lt;/b&gt;<script>alert("x")</script><iframe src="https://evil.example/frame"></iframe></div>
<div class="tgme_widget_message_video_player"><video src="https://cdn.example/v.mp4" poster="https://cdn.example/p.jpg">
<source src="https://cdn.example/v2.mp4"></video></div><object data="https://evil.example/o.swf"></object>
<div class="tgme_widget_message_footer"><time datetime="2026-12-01T10:00:00+00:00">10:00</time></div>
</div></div>"""


# --- helpers ----------------------------------------------------------------------------------


async def analyze(app, door, item_id: str) -> int:
    item = door1.load_items([item_id], data_dir=door.root)[0]
    return (await app.pipeline.analyze(item, trigger="manual")).analysis_id


def door_sql(door, sql: str, *params) -> None:
    con = door.con()
    con.execute(sql, params)
    con.commit()
    con.close()


def snapshot_ids(door, item_id: str) -> list[int]:
    con = door.con()
    try:
        return [r[0] for r in con.execute("SELECT id FROM snapshots WHERE item_id = ? ORDER BY version", (item_id,))]
    finally:
        con.close()


def set_block(door, item_id: str, version: int, block: str) -> None:
    door_sql(door, "UPDATE snapshots SET html = ?, html_sha256 = ? WHERE item_id = ? AND version = ?",
             block, hashlib.sha256(block.encode()).hexdigest(), item_id, version)


def add_page_copy(door, item_id: str, version: int, page: bytes) -> str:
    rel = f"snapshots/pages/2026/12/01/testkanal_{version}.html.gz"
    path = door.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb") as f:
        f.write(page)
    door_sql(door, "UPDATE snapshots SET page_path = ?, page_sha256 = ? WHERE item_id = ? AND version = ?",
             rel, hashlib.sha256(page).hexdigest(), item_id, version)
    return rel


def add_media(door, item_id: str, position: int, mtype: str, data: bytes, ext: str, meta: dict,
              mime: str = "application/octet-stream") -> str:
    sha, rel = door.file(data, ext)
    door_sql(door, "INSERT INTO media (item_id, type, original_url, local_path, sha256, mime, size_bytes, position, "
             "status, meta) VALUES (?, ?, 'https://cdn/x', ?, ?, ?, ?, ?, 'stored', ?)",
             item_id, mtype, rel, sha, mime, len(data), position, json.dumps(meta))
    return sha


def hashes_ok(folder: Path) -> dict:
    """Re-checks a package folder by hand: every file except manifest.json listed with its sha256/size."""
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    listed = {f["path"]: f for f in manifest["files"]}
    on_disk = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} - {"manifest.json"}
    assert set(listed) == on_disk
    for rel, f in listed.items():
        data = (folder / rel).read_bytes()
        assert hashlib.sha256(data).hexdigest() == f["sha256"] and len(data) == f["size"], rel
    return manifest


def attr_values(doc: str, name: str) -> list[str]:
    return re.findall(rf'\b{name}\s*=\s*"([^"]*)"', doc, re.I)


def shown_post_text(doc: str) -> str:
    """The post text as xulosa.html shows it, highlighting removed."""
    div = re.search(r'<div class="post-text">(.*?)</div>', doc, re.S).group(1)
    return html.unescape(re.sub(r"</?mark>", "", div))


@pytest.fixture
async def analysed(app, door):
    """A gambling post with two images, a real-looking block and page copy for v1, then an edit (v2)."""
    item = door.add_item(MELBET, images=[jpeg(), jpeg(color=(0, 90, 200))])
    set_block(door, item, 1, BLOCK)
    add_page_copy(door, item, 1, b"<html><body>" + BLOCK.encode() + b"</body></html>")
    aid = await analyze(app, door, item)
    door.edit(item, "MELBET promokod: BONUS200 — 300% bonus! Reklama")
    return item, aid


# --- the package ------------------------------------------------------------------------------


async def test_package_layout_hashes_zip_and_index(app, door, settings, analysed, tmp_path):
    item, aid = analysed
    res = build_package(settings, app.Session, aid)
    folder, zpath = res["path"], res["zip_path"]
    assert folder == (settings.evidence_dir / folder.name).resolve() and zpath == folder.with_suffix(".zip")
    assert re.fullmatch(r"\d{8}_testkanal_101", folder.name)

    files = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    images = sorted(f for f in files if f.startswith("media/"))
    assert {"post.html", "post.txt", "xulosa.html", "manifest.json", "snapshots/v1.html", "snapshots/v1-block.txt",
            "snapshots/v1-page.html.gz", "snapshots/v2.html", "snapshots/v2-block.txt",
            "snapshots/diff_v1_v2.txt"} | set(images) == files
    assert [f.split("/")[1][:2] for f in images] == ["0_", "1_"]

    # the analysed version, not the later edit
    assert (folder / "post.txt").read_text(encoding="utf-8") == MELBET + "\n"
    assert (folder / "snapshots/v1-block.txt").read_text(encoding="utf-8") == BLOCK
    diff = (folder / "snapshots/diff_v1_v2.txt").read_text(encoding="utf-8")
    assert "-MELBET promokod: BONUS100" in diff and "+MELBET promokod: BONUS200" in diff
    with gzip.open(folder / "snapshots/v1-page.html.gz") as f:
        assert BLOCK.encode() in f.read()
    media_rows = door1.item_media(item, data_dir=door.root)
    for row, rel in zip(media_rows, images):
        assert hashlib.sha256((folder / rel).read_bytes()).hexdigest() == row["sha256"]
        assert rel == f"media/{row['position']}_{row['sha256'][:12]}.jpg"

    manifest = hashes_ok(folder)
    with app.Session() as s:
        a = s.get(Analysis, aid)
        rows = s.scalars(select(EvidenceIndex).where(EvidenceIndex.analysis_id == aid)).all()
    assert manifest["analysis_id"] == aid and manifest["item_id"] == item and manifest["gate"] == "telegram"
    assert manifest["post_url"] == "https://t.me/testkanal/101"
    assert manifest["channel"] == {"username": "testkanal", "title": "Test kanal", "subscribers": 1000,
                                   "category": "news"}
    assert manifest["posted_at"] and manifest["fetched_at"] and manifest["last_seen_at"]
    assert len(manifest["captured_at"]) == 2 and manifest["evidence_snapshot"]["version"] == 1
    v1, v2 = manifest["snapshots"]
    assert v1["analysed"] and v1["html_sha256_matches"] and v1["page_sha256_matches"]
    assert v1["page_copy"] == "snapshots/v1-page.html.gz" and v2["files"]["diff_from_previous"] == \
        "snapshots/diff_v1_v2.txt"
    assert manifest["risk_level"] == "high" == a.risk_level and manifest["categories"] == ["GAMBLING"]
    viol = manifest["violations"][0]
    assert viol["rule_id"] == "GAMBLING_01" and viol["verified_evidence"] is True
    assert viol["evidence_source"] == "post_text" and viol["source_refs"] == ["reklama_qonuni/modda_046"]
    assert manifest["versions"] == {
        "parser": importlib.metadata.version("telegram-channels-door"),
        "core": importlib.metadata.version("main-yadro"),
        "pipeline_version": a.pipeline_version, "rules_version": a.rules_version,
        "knowledge_version_at_build": a.rules_version}
    assert manifest["models"] == a.models and manifest["models"]["legal"]
    assert manifest["prompt_hash"] == prompt_version()
    assert [m["copied"] for m in manifest["media"]] == [True, True]

    zip_bytes = zpath.read_bytes()
    assert hashlib.sha256(zip_bytes).hexdigest() == res["zip_sha256"]
    assert [(r.zip_sha256, r.manifest_sha256) for r in rows] == [(res["zip_sha256"], res["manifest_sha256"])]
    row = rows[0]
    assert row.path == f"evidence/{folder.name}" and row.zip_path == f"evidence/{folder.name}.zip"
    assert (row.files, row.size_bytes, row.risk_level, row.post_deleted) == (
        len(files), sum((folder / f).stat().st_size for f in files), "high", False)
    assert hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest() == row.manifest_sha256

    # another computer: only the zip, unpacked somewhere else
    elsewhere = tmp_path / "elsewhere"
    with zipfile.ZipFile(zpath) as zf:
        assert {n.split("/")[0] for n in zf.namelist()} == {folder.name}
        zf.extractall(elsewhere)
    hashes_ok(elsewhere / folder.name)
    report = verify_package(zpath)
    assert report.ok and report.checked == len(files) - 1 and report.zip_sha256 == row.zip_sha256
    assert report.manifest_sha256 == row.manifest_sha256


async def test_xulosa_and_post_copy_open_offline(app, door, settings):
    item = door.add_item(HOSTILE, images=[jpeg()])
    set_block(door, item, 1, BLOCK)
    aid = await analyze(app, door, item)
    folder = build_package(settings, app.Session, aid)["path"]
    doc = (folder / "xulosa.html").read_text(encoding="utf-8")

    assert FOOTER in doc
    assert FOOTER == "Avtomatik dastlabki xulosa. Rasmiy hujjat emas, inspektor tekshiruvi talab qilinadi."
    assert "<script" not in doc.lower() and "&lt;script&gt;alert(1)&lt;/script&gt;" in doc
    assert "<mark>MELBET promokod: BONUS100 &lt;script&gt;" in doc  # stored offsets on the post text
    assert "Test kanal (@testkanal)" in doc and "1 000" in doc
    assert '<a href="https://t.me/testkanal/101">' in doc
    assert "Qimor reklamasi" in doc and "GAMBLING_01" in doc and "Xavf darajasi: yuqori" in doc
    law = yaml.safe_load((settings.knowledge_dir / "sources/reklama_qonuni/modda_046.yaml").read_text())
    assert html.escape(law["text"]) in doc and html.escape(law["document"]) in doc and "46-modda" in doc
    assert "manba tasdiqlanmagan (verified: false)" in doc and "manba tasdiqlangan" not in doc
    assert "Reyestr tekshiruvi" in doc and "litsenziyasiz" not in doc
    assert DELETED_BADGE not in doc
    for src in attr_values(doc, "src"):
        assert src.startswith("media/") and (folder / src).is_file()
    for href in attr_values(doc, "href"):
        assert href.startswith("https://") or (folder / href).is_file()
    assert not re.search(r"url\(|@import|<link|<iframe|<object|<embed|<video|<audio|<source", doc, re.I)

    post = (folder / "post.html").read_text(encoding="utf-8")
    assert "Content-Security-Policy" in post and "default-src 'none'" in post
    assert "MELBET promokod:" in post and "<b>BONUS100</b>" in post and "&lt;b&gt;matn&lt;/b&gt;" in post
    body = post.split("<body>", 1)[1]
    assert not re.search(r"<script|<style|<link|<iframe|<object|<svg|<img|<video|<source|\bsrc=|srcset|url\(|"
                         r"poster=|onclick|javascript:|evil\.example|telesco\.pe", body, re.I)
    assert '<a href="https://melbet.example/?ref=1">sayt</a>' in body and 'data-post="testkanal/101"' in body
    assert (folder / "snapshots/v1.html").read_text(encoding="utf-8") == post


async def test_verified_source_badge(app, door, settings):
    aid = await analyze(app, door, door.add_item(MELBET))
    write_knowledge(settings.knowledge_dir, verified=True)
    doc = (build_package(settings, app.Session, aid)["path"] / "xulosa.html").read_text(encoding="utf-8")
    assert "manba tasdiqlangan" in doc and "verified: false" not in doc


async def test_registry_results_and_review_reasons_in_xulosa(app, door, settings):
    aid = await analyze(app, door, door.add_item(MELBET))
    matched_row = {"name_raw": "\"Ishonch <script>x</script>\" MChJ", "stir": "301234560", "license_no": "MF-0012",
                   "license_valid_until": "2027-01-01", "status": "active", "phones": "", "extra": {}}
    with app.Session.begin() as s:
        a = s.get(Analysis, aid)
        a.needs_review, a.review_reasons = True, ["registry: no_match (stir 301234567)"]
        for n, result in enumerate(["match", "no_match", "ambiguous", "not_applicable", "expired", None]):
            a.registry_checks.append(RegistryCheck(
                entity_type="stir", entity_value=f"30123456{n}", registry_name="licenses", matched=result == "match",
                result=result, key_type="stir" if result else None, confidence=0.9 if result else None,
                needs_review=result in ("no_match", "ambiguous"), service="mfo" if result else None,
                matched_row=matched_row if result == "match" else None,
                registry_fetched_at="2026-12-02T05:00:00Z" if result else None,
                match_details={"reason": "registry_unavailable"} if result == "not_applicable" else {}))
    folder = build_package(settings, app.Session, aid)["path"]
    doc = (folder / "xulosa.html").read_text(encoding="utf-8")
    for text in ("rasmiy ro'yxatda topildi", "rasmiy ro'yxatda topilmadi",
                 "bir nechta mos yozuv - aniqlashtirish kerak", "tekshirilmadi / reyestr mavjud emas",
                 "litsenziya muddati o'tgan", "licenses (xizmat: mfo)", "ro'yxat holati: 2026-12-02",
                 "reyestr yuklanmagan yoki bo'sh",
                 "ro'yxatdagi yozuv: \"Ishonch <script>x</script>\" MChJ, STIR 301234560, litsenziya MF-0012, "
                 "amal qilish muddati 2027-01-01, holati: amal qiladi"):
        assert html.escape(text) in doc, text
    assert html.escape("rasmiy ro'yxatda topilmadi (eski yozuv)") in doc
    assert "litsenziyasiz" not in doc.lower() and "<script" not in doc
    assert "Inspektor e'tiboriga" in doc and "registry: no_match (stir 301234567)" in doc
    manifest = hashes_ok(folder)
    assert [r["result"] for r in manifest["registry_checks"]] == ["match", "no_match", "ambiguous",
                                                                   "not_applicable", "expired", None]
    assert manifest["registry_checks"][0]["matched_row"] == matched_row
    assert manifest["needs_review"] is True and manifest["review_reasons"] == ["registry: no_match (stir 301234567)"]


async def test_model_text_never_says_unlicensed_but_evidence_stays_verbatim(app, door, settings):
    law = settings.knowledge_dir / "sources/reklama_qonuni/modda_046.yaml"
    data = yaml.safe_load(law.read_text(encoding="utf-8"))
    data["text"] = "Litsenziyasiz faoliyat reklamasiga yo'l qo'yilmaydi (test matni)."
    law.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    post_text = MELBET + " Litsenziyasiz emasmiz!"
    aid = await analyze(app, door, door.add_item(post_text))
    with app.Session.begin() as s:  # an analysis stored before the pipeline scrubbed model text
        a = s.get(Analysis, aid)
        a.summary_uz = "Reklama beruvchi litsenziyasiz ishlaydi; ЛИЦЕНЗИЯСИЗ хизмат."
        a.violations[0].explanation = "Kompaniyaning litsenziyasizligi aniq."
        a.violations[0].confirmed = a.violations[0].needs_review = None  # columns added in v3
        a.needs_review, a.review_reasons = True, ["umra: litsenziyasiz operator"]
    folder = build_package(settings, app.Session, aid)["path"]
    doc = (folder / "xulosa.html").read_text(encoding="utf-8")
    assert "belgilanmagan (v3 dan oldingi tahlil)" in doc
    wording = html.escape("litsenziyasi rasmiy ro'yxatda topilmagan")
    assert f"Reklama beruvchi {wording} ishlaydi; {wording} хизмат." in doc
    assert f"Kompaniyaning {wording} aniq." in doc and f"umra: {wording} operator" in doc
    assert html.escape(data["text"]) in doc and shown_post_text(doc) == post_text  # law and post: verbatim
    evidence_free = re.sub(r'<div class="(?:post-text|law)">.*?</div>|(?:Iqtibos[^<]*|Materialda topilgan matn):'
                           r"</p><blockquote>.*?</blockquote>", "", doc, flags=re.S)
    assert "litsenziyasiz" not in evidence_free.lower() and "лицензиясиз" not in evidence_free.lower()
    assert (folder / "post.txt").read_text(encoding="utf-8") == post_text + "\n"


async def test_analysed_middle_version_cyrillic_and_a_missing_file(app, door, settings):
    con = door.con()
    con.execute("UPDATE sources SET title = 'Тест канал «Ўзбекистон» & Co' WHERE id = 1")
    con.commit()
    con.close()
    v1, v2, v3 = (MELBET + " Ставки на спорт", "1XBET промокод: SUPER — бонус ўзбек! Reklama", "v3: ҳаммаси ўзгарди")
    item = door.add_item(v1, images=[jpeg()])
    door.edit(item, v2)
    aid = await analyze(app, door, item)  # the second version is analysed ...
    door.edit(item, v3)  # ... and the post changes again afterwards
    for version, text in ((1, v1), (2, v2), (3, v3)):
        door_sql(door, "UPDATE snapshots SET state = ? WHERE item_id = ? AND version = ?",
                 json.dumps({"text": text}, ensure_ascii=False), item, version)
    rel = door1.item_media(item, data_dir=door.root)[0]["local_path"]
    (door.root / rel).unlink()

    res = build_package(settings, app.Session, aid)
    folder = res["path"]
    manifest = hashes_ok(folder)
    assert manifest["evidence_snapshot"]["version"] == 2
    assert [(s["version"], s["analysed"], s["text_from"]) for s in manifest["snapshots"]] == [
        (1, False, "snapshot_state"), (2, True, "snapshot_state"), (3, False, "snapshot_state")]
    assert (folder / "post.txt").read_text(encoding="utf-8") == v2 + "\n"
    assert (folder / "post.html").read_bytes() == (folder / "snapshots/v2.html").read_bytes()
    assert f"-{v1}\n+{v2}" in (folder / "snapshots/diff_v1_v2.txt").read_text(encoding="utf-8")
    assert f"-{v2}\n+{v3}" in (folder / "snapshots/diff_v2_v3.txt").read_text(encoding="utf-8")
    assert manifest["channel"]["title"] == "Тест канал «Ўзбекистон» & Co"
    assert '"Тест канал «Ўзбекистон» & Co"' in (folder / "manifest.json").read_text(encoding="utf-8")
    assert [(m["copied"], m["reason"]) for m in manifest["media"]] == [(False, "missing_file")]
    doc = (folder / "xulosa.html").read_text(encoding="utf-8")
    assert "Тест канал «Ўзбекистон» &amp; Co (@testkanal)" in doc and "fayl diskda topilmadi" in doc
    assert "3 ta; tahlil qilingan: v2" in doc and shown_post_text(doc) == v2
    assert verify_package(res["zip_path"]).ok


async def test_media_budget_keeps_the_covers_and_bad_door_rows_are_refused(app, door, settings):
    item = door.add_item(MELBET)
    aid = await analyze(app, door, item)
    video = b"\x00\x00\x00\x18ftypmp42" + b"\x01" * 4000
    add_media(door, item, 0, "video", video, "mp4", {"kind": "video"}, "video/mp4")
    cover = jpeg(color=(10, 200, 10))
    add_media(door, item, 1, "image", cover, "jpg", {"kind": "video_thumb", "thumb_of_position": 0}, "image/jpeg")
    sha, rel = door.file(b"x" * 10, "jpg")  # a stored row whose sha256 is not a sha256
    door_sql(door, "INSERT INTO media (item_id, type, local_path, sha256, mime, position, status, meta) "
             "VALUES (?, 'image', ?, '../../../../escape', 'image/jpeg', 2, 'stored', '{}')", item, rel)
    # Room for the video alone, not for video + cover: copied in post order, the cover would be left out.
    settings.evidence.max_media_mb = (len(video) + 100) / 1024 / 1024
    assert len(cover) > 100

    res = build_package(settings, app.Session, aid)
    manifest = hashes_ok(res["path"])
    by_pos = {m["position"]: m for m in manifest["media"]}
    assert [m["position"] for m in manifest["media"]] == [0, 1, 2]
    assert (by_pos[0]["copied"], by_pos[0]["reason"]) == (False, "too_large")
    assert by_pos[1]["copied"] is True and (by_pos[2]["copied"], by_pos[2]["reason"]) == (False, "bad_sha256")
    assert [p.name for p in (res["path"] / "media").iterdir()] == [Path(by_pos[1]["file"]).name]
    assert not list(settings.evidence_dir.rglob("escape*"))
    doc = (res["path"] / "xulosa.html").read_text(encoding="utf-8")
    assert f'<img src="{by_pos[1]["file"]}"' in doc and "video fayli paketda yo'q" in doc
    assert "sha256 yozuvi yaroqsiz" in doc

    door_sql(door, "UPDATE snapshots SET version = '../x' WHERE item_id = ?", item)
    with pytest.raises(EvidenceError, match="no usable version"):
        build_package(settings, app.Session, aid)
    assert not [p for p in settings.evidence_dir.iterdir() if p.name.startswith((".build", ".old"))]


def door_dump(door) -> tuple[str, dict]:
    """door1.db rows (WAL included) and every other file under door1_data/, by content."""
    con = sqlite3.connect(door.path)
    try:
        rows = "\n".join(con.iterdump())
    finally:
        con.close()
    files = {p.relative_to(door.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in door.root.rglob("*") if p.is_file() and not p.name.startswith("door1.db")}
    return rows, files


async def test_building_never_writes_the_door_data(app, door, settings):
    item = door.add_item(MELBET, images=[jpeg()])
    add_page_copy(door, item, 1, b"<html>page</html>")
    aid = await analyze(app, door, item)
    before = door_dump(door)
    status = door.status(item)
    build_package(settings, app.Session, aid)
    assert door_dump(door) == before and door.status(item) == status


async def test_index_row_is_written_while_the_package_lock_is_held(app, door, settings, monkeypatch):
    aid = await analyze(app, door, door.add_item(MELBET))
    held, seen = [], []
    real = evidence_mod._locked

    @contextmanager
    def spy(root):
        with real(root):
            held.append(True)
            try:
                yield
            finally:
                held.pop()

    class Factory:  # app.Session, noting whether a write transaction starts under the lock
        def __call__(self):
            return app.Session()

        def begin(self):
            seen.append(bool(held))
            return app.Session.begin()

    monkeypatch.setattr(evidence_mod, "_locked", spy)
    res = build_package(settings, Factory(), aid)
    assert seen == [True]
    with app.Session() as s:
        assert s.scalar(select(EvidenceIndex.zip_sha256).where(EvidenceIndex.id == res["evidence_id"])) == \
            hashlib.sha256(res["zip_path"].read_bytes()).hexdigest()


async def test_deleted_post_shows_badge_and_keeps_copy(app, door, settings):
    item = door.add_item(MELBET, images=[jpeg()])
    aid = await analyze(app, door, item)
    door_sql(door, "UPDATE items SET deleted_at = ?, deleted_checked_at = ? WHERE id = ?",
             "2026-12-02 05:00:00", "2026-12-02 05:00:00", item)
    res = build_package(settings, app.Session, aid)
    doc = (res["path"] / "xulosa.html").read_text(encoding="utf-8")
    assert html.escape(DELETED_BADGE) in doc and "2026-12-02 05:00 UTC" in doc
    assert DELETED_BADGE == "post kanal tomonidan o'chirilgan, nusxa saqlangan"
    manifest = hashes_ok(res["path"])
    assert manifest["post_deleted"] is True and manifest["deleted_at"] == "2026-12-02T05:00:00Z"
    assert (res["path"] / "post.txt").read_text(encoding="utf-8") == MELBET + "\n"
    assert any(p.name.endswith(".jpg") for p in (res["path"] / "media").iterdir())
    with app.Session() as s:
        assert s.scalar(select(EvidenceIndex.post_deleted).where(EvidenceIndex.analysis_id == aid)) is True
    assert res["post_deleted"] is True


async def test_rebuild_replaces_package_and_keeps_old_index_rows(app, door, settings):
    aid = await analyze(app, door, door.add_item(MELBET, images=[jpeg()]))
    first = build_package(settings, app.Session, aid, now=datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc))
    second = build_package(settings, app.Session, aid, now=datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc))
    assert first["path"] == second["path"] and first["zip_sha256"] != second["zip_sha256"]
    with app.Session() as s:
        rows = s.scalars(select(EvidenceIndex).order_by(EvidenceIndex.id)).all()
    assert [r.zip_sha256 for r in rows] == [first["zip_sha256"], second["zip_sha256"]]
    assert hashlib.sha256(second["zip_path"].read_bytes()).hexdigest() == rows[-1].zip_sha256
    assert sorted(p.name for p in settings.evidence_dir.iterdir() if not p.name.startswith(".lock")) == [
        second["path"].name, second["zip_path"].name]
    assert json.loads((second["path"] / "manifest.json").read_text())["generated_at"] == "2026-12-02T09:00:00Z"


async def test_media_budget_documents_video_cover_and_mismatch(app, door, settings):
    item = door.add_item(MELBET, images=[jpeg()])
    aid = await analyze(app, door, item)
    video = b"\x00\x00\x00\x18ftypmp42" + b"\x01" * 64
    add_media(door, item, 1, "video", video, "mp4", {"kind": "video"}, "video/mp4")
    add_media(door, item, 2, "image", jpeg(color=(10, 200, 10)), "jpg",
              {"kind": "video_thumb", "thumb_of_position": 1}, "image/jpeg")
    add_media(door, item, 3, "document", b"%PDF-1.4 test", "pdf", {"kind": "document"}, "application/pdf")

    res = build_package(settings, app.Session, aid)
    names = sorted(p.name for p in (res["path"] / "media").iterdir())
    assert [n.split("_")[0] for n in names] == ["0", "1", "2"] and not any(n.endswith(".pdf") for n in names)
    manifest = hashes_ok(res["path"])
    by_pos = {m["position"]: m for m in manifest["media"]}
    assert by_pos[3]["copied"] is False and by_pos[3]["reason"] == "document"
    doc = (res["path"] / "xulosa.html").read_text(encoding="utf-8")
    thumb, mp4 = by_pos[2]["file"], by_pos[1]["file"]
    assert f'<img src="{thumb}"' in doc and f'<a href="{mp4}">' in doc and "Video kadri" in doc

    settings.evidence.max_media_mb = 0.0001  # ~100 bytes: nothing but the tiny fake video fits
    res = build_package(settings, app.Session, aid)
    manifest = hashes_ok(res["path"])
    skipped = [m for m in manifest["media"] if m["reason"] == "too_large"]
    assert skipped and all(m["sha256"] and not m["copied"] and m["file"] is None for m in skipped)
    assert {p.name for p in (res["path"] / "media").iterdir()} == {Path(mp4).name}
    assert "paket chegarasidan" in (res["path"] / "xulosa.html").read_text(encoding="utf-8")

    settings.evidence.max_media_mb = 200
    rel = door1.item_media(item, data_dir=door.root)[0]["local_path"]
    (door.root / rel).write_bytes(b"tampered")
    with pytest.raises(EvidenceError, match="does not match"):
        build_package(settings, app.Session, aid)
    leftovers = [p.name for p in settings.evidence_dir.iterdir() if p.name.startswith((".build", ".old"))]
    assert leftovers == []
    with app.Session() as s:
        assert len(s.scalars(select(EvidenceIndex)).all()) == 2


async def test_symlinked_media_folder_and_bad_door_paths(app, door, settings, tmp_path):
    item = door.add_item(MELBET, images=[jpeg()])
    aid = await analyze(app, door, item)
    door_sql(door, "INSERT INTO media (item_id, type, local_path, sha256, mime, position, status, meta) "
             "VALUES (?, 'image', '../../outside.jpg', ?, 'image/jpeg', 5, 'stored', '{}')", item, "0" * 64)
    (tmp_path / "outside.jpg").write_bytes(b"not part of the door data")
    elsewhere = tmp_path / "big_disk_media"  # like `yadro sandbox`: door1_data/media is a symlink
    (door.root / "media").rename(elsewhere)
    (door.root / "media").symlink_to(elsewhere, target_is_directory=True)

    res = build_package(settings, app.Session, aid)
    manifest = hashes_ok(res["path"])
    by_pos = {m["position"]: m for m in manifest["media"]}
    assert by_pos[0]["copied"] is True and (res["path"] / by_pos[0]["file"]).is_file()
    assert (by_pos[5]["copied"], by_pos[5]["reason"]) == (False, "bad_path")
    assert not any(p.name.startswith("5_") for p in (res["path"] / "media").iterdir())


async def test_select_analyses_by_risk_and_time(app, door, settings):
    high = await analyze(app, door, door.add_item(MELBET))
    medium = await analyze(app, door, door.add_item("Smartfonlar 0% ga nasiya! Reklama"))
    await analyze(app, door, door.add_item("Bugun Toshkentda havo ochiq bo'ladi."))
    old_item = door.add_item("1XBET promokod: SUPER — bonus! Reklama")
    stale = await analyze(app, door, old_item)
    with app.Session() as s:
        levels = {a.id: a.risk_level for a in s.scalars(select(Analysis))}
    assert (levels[high], levels[medium]) == ("high", "medium")

    assert select_analyses(app.Session, ["high"]) == [stale, high]
    assert select_analyses(app.Session, ["high", "medium"], limit=3) == [stale, high, medium]
    with app.Session.begin() as s:
        s.execute(update(Analysis).where(Analysis.id == stale).values(
            finished_at=datetime.now(timezone.utc) - timedelta(days=10)))
    week = datetime.now(timezone.utc) - timedelta(days=7)
    assert select_analyses(app.Session, ["high", "medium"], since=week) == [high, medium]
    assert select_analyses(app.Session, ["high"], since=datetime.now(timezone.utc) + timedelta(minutes=1)) == []

    newer = await analyze(app, door, old_item)  # re-analysis: only the latest one is current
    assert newer in select_analyses(app.Session, ["high"]) and stale not in select_analyses(app.Session, ["high"])


# --- CLI ----------------------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path, door, settings, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "core_data_dir": str(settings.core_data_dir), "knowledge_dir": str(settings.knowledge_dir),
        "doors": {"telegram": {"data_dir": str(door.root)}},
        "llm": {"provider": "mock", "stages": {k: v.model_dump() for k, v in settings.llm.stages.items()}},
    }))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    monkeypatch.delenv("YADRO_CORE_DB_URL", raising=False)
    monkeypatch.delenv("DATA_ROOT", raising=False)
    return main


async def test_cli_build_select_and_verify(cli, app, door, settings, tmp_path, monkeypatch, capsys):
    aid = await analyze(app, door, door.add_item(MELBET, images=[jpeg()]))
    await analyze(app, door, door.add_item("Bugun Toshkentda havo ochiq bo'ladi."))

    assert cli(["evidence", str(aid)]) == 0
    out = capsys.readouterr().out
    zpath = Path(re.search(r"zip\s+(\S+\.zip)", out).group(1))
    sha = hashlib.sha256(zpath.read_bytes()).hexdigest()
    assert f"sha256  {sha}" in out and f"analysis {aid} (risk high)" in out

    assert cli(["evidence", "verify", str(zpath)]) == 0
    out = capsys.readouterr().out
    assert "OK:" in out and f"zip sha256:      {sha}" in out and f"analysis {aid}" in out

    assert cli(["evidence", "--risk", "high", "--since", "7d"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("1 current analyses with risk high") and f"analysis {aid} (risk high)" in out
    assert cli(["evidence", "--risk", "medium", "--since", "24h"]) == 0
    assert capsys.readouterr().out.startswith("0 current analyses")

    # a changed file inside the zip is caught; so is a missing one
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(zpath) as src, zipfile.ZipFile(tampered, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename.endswith("xulosa.html"):
                data = data.replace(b"Xavf darajasi", b"Xavf yo'q")
            if not info.filename.endswith("post.txt"):
                dst.writestr(info, data)
    assert cli(["evidence", "verify", str(tampered)]) == 1
    out = capsys.readouterr().out
    assert "sha256 mismatch: xulosa.html" in out and "missing: post.txt" in out and "FAIL" in out
    assert "not in evidence_index" in out

    assert cli(["evidence"]) == 2
    assert cli(["evidence", "verify"]) == 2
    assert cli(["evidence", str(aid), "--risk", "high"]) == 2
    assert cli(["evidence", "--risk", "high", "--limit", "0"]) == 2
    assert cli(["evidence", "abc"]) == 2
    assert cli(["evidence", "999"]) == 1
    capsys.readouterr()

    snapshot = tmp_path / "snapshot"  # DATA_ROOT: a read-only copy; only `verify` may run there
    (snapshot / "core_data").mkdir(parents=True)
    monkeypatch.setenv("DATA_ROOT", str(snapshot))
    assert cli(["evidence", str(aid)]) == 2
    assert cli(["evidence", "--risk", "high"]) == 2

    def offline(*args, **kwargs):
        raise OSError("network disabled in this test")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "create_connection", offline)
    assert cli(["evidence", "verify", str(zpath)]) == 0
    assert "OK:" in capsys.readouterr().out
    assert not (snapshot / "core_data" / "evidence").exists()


# --- building blocks ----------------------------------------------------------------------------


def test_offline_html_drops_everything_that_loads_or_runs():
    hostile = ('<p onclick="x()" style="background:url(https://e.x/a.png)">a &amp; b &lt;i&gt;</p>'
               '<img src=x onerror=alert(1)><a href=" JavaScript:alert(1)">j</a><a href="https://ok.uz/p?a=1&amp;b=2">ok</a>'
               '<math><mi href="https://e.x">m</mi></math><iframe srcdoc="<script>x</script>"></iframe>'
               '<form action="https://e.x"><input name=q></form><base href="https://e.x/"><meta http-equiv=refresh>'
               '<custom-tag foo="bar">kept</custom-tag><table background="https://e.x/t.png"><tr><td>c</td></tr></table>')
    out = offline_html(hostile)
    assert out == ('<p>a &amp; b &lt;i&gt;</p><a>j</a><a href="https://ok.uz/p?a=1&amp;b=2">ok</a>'
                   '<custom-tag>kept</custom-tag><table><tbody><tr><td>c</td></tr></tbody></table>')
    deep = offline_html("<div>" * 5000 + "x" + "</div>" * 5000)
    assert deep.count("<div>") == 5000 and "x" in deep


def test_version_text_from_a_block_without_text_is_empty():
    media_only = ('<div class="tgme_widget_message" data-post="k/1"><div class="tgme_widget_message_author">Kanal</div>'
                  '<a class="tgme_widget_message_photo_wrap"></a><span class="tgme_widget_message_views">1.2K</span>'
                  '<time datetime="2026-12-01T10:00:00+00:00">10:00</time></div>')
    assert html_text(media_only) == ""
    assert html_text(BLOCK).startswith("MELBET promokod: BONUS100\n200% bonus!")
    assert html_text("<p>eski yozuv</p>") == "eski yozuv"


def test_package_name_is_filesystem_safe():
    when = datetime(2026, 11, 25, 23, 30, tzinfo=timezone.utc)
    assert package_name({"username": "spotuz", "post_id": 41311, "posted_at": when}) == "20261125_spotuz_41311"
    evil = package_name({"username": "../../etc/x", "post_id": None, "external_ref": "a/../../b c",
                         "posted_at": None, "fetched_at": when, "id": "9f/../x"})
    assert re.fullmatch(r"20261125_[A-Za-z0-9_]+_[A-Za-z0-9_-]+", evil) and ".." not in evil and "/" not in evil
    assert package_name({"username": None, "post_id": None, "external_ref": "", "posted_at": None,
                         "fetched_at": when, "id": "abc-123"}) == "20261125_kanal_abc-123"


def test_verify_rejects_unsafe_zips_and_unlisted_files(tmp_path):
    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("pkg/manifest.json", json.dumps({"files": []}))
        zf.writestr("../escape.txt", "x")
    report = verify_package(evil)
    assert not report.ok and "unsafe entry" in report.problems[0]
    assert not (tmp_path.parent / "escape.txt").exists()

    folder = tmp_path / "pkg"
    folder.mkdir()
    (folder / "a.txt").write_text("a")
    (folder / "extra.txt").write_text("e")
    digest = hashlib.sha256(b"a").hexdigest()
    (folder / "manifest.json").write_text(json.dumps({"files": [{"path": "a.txt", "sha256": digest, "size": 1}]}))
    report = verify_package(folder)
    assert not report.ok and report.problems == ["not in manifest: extra.txt"]
    (folder / "extra.txt").unlink()
    assert verify_package(folder).ok
    assert not verify_package(tmp_path / "nothing.zip").ok

    (tmp_path / "secret.txt").write_text("a")  # same content, but outside the package
    (folder / "manifest.json").write_text(json.dumps({"files": [
        {"path": "a.txt", "sha256": digest, "size": 1}, {"path": "../secret.txt", "sha256": digest, "size": 1}]}))
    assert verify_package(folder).problems == ["missing: ../secret.txt"]

    twice = tmp_path / "twice.zip"  # verified copy and shown copy could differ between unzip tools
    with zipfile.ZipFile(twice, "w") as zf, pytest.warns(UserWarning, match="Duplicate name"):
        zf.writestr("pkg/manifest.json", json.dumps({"files": [{"path": "a.txt", "sha256": digest, "size": 1}]}))
        zf.writestr("pkg/a.txt", "b")
        zf.writestr("pkg/a.txt", "a")
    report = verify_package(twice)
    assert not report.ok and report.problems == ["twice.zip: duplicate entry in zip: 'pkg/a.txt'"]


def test_build_refuses_read_only_settings(settings):
    from yadro.app import ReadOnlyData

    ro = settings.model_copy(update={"read_only": True})
    with pytest.raises(ReadOnlyData):
        build_package(ro, None, 1)
