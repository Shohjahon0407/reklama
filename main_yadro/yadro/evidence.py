"""Evidence packages for inspectors (one folder + zip per analysed post).

core_data/evidence/<YYYYMMDD>_<channel>_<post_id>/
  post.html, post.txt               the version that was analysed (analyses.evidence_snapshot_id)
  snapshots/v<N>.html               every recorded version, as an offline copy
  snapshots/v<N>-block.txt          the post block exactly as captured (sha256 = door snapshots.html_sha256)
  snapshots/v<N>-page.html.gz       the whole t.me page the version came from (the door's copy, when kept)
  snapshots/diff_v<a>_v<b>.txt      post text changes between consecutive versions
  media/<position>_<sha12>.<ext>    stored images, videos and video covers (never documents)
  xulosa.html                       one-page summary in Uzbek
  manifest.json                     post, channel, times, versions, models and the sha256 of every other file
<name>.zip next to the folder holds the same tree; its sha256 is recorded in evidence_index.

Every HTML file opens offline: no scripts, no external fonts, styles or images; media by relative path.
Everything shown comes from core.db, door1.db (read-only), door1_data files or knowledge/sources YAML.
"""

from __future__ import annotations

import difflib
import fcntl
import gzip
import hashlib
import html
import importlib.metadata
import json
import logging
import mimetypes
import re
import shutil
import sqlite3
import stat
import tempfile
import tomllib
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import case, column, select, table
from sqlalchemy.engine import make_url
from sqlalchemy.orm import selectinload, sessionmaker

from main_yadro import readers
from yadro.app import ReadOnlyData
from yadro.config import YADRO_ROOT, Settings
from yadro.db.models import Analysis, EvidenceIndex
from yadro.knowledge import KnowledgeError, knowledge_version, load_knowledge, load_sources
from yadro.prompts import prompt_version

log = logging.getLogger(__name__)

FORMAT = "yadro-evidence/1"
FOOTER = "Avtomatik dastlabki xulosa. Rasmiy hujjat emas, inspektor tekshiruvi talab qilinadi."
DELETED_BADGE = "post kanal tomonidan o'chirilgan, nusxa saqlangan"
REGISTRY_RESULTS = {
    "match": "rasmiy ro'yxatda topildi",
    "no_match": "rasmiy ro'yxatda topilmadi",
    "ambiguous": "bir nechta mos yozuv - aniqlashtirish kerak",
    "not_applicable": "tekshirilmadi / reyestr mavjud emas",
    "expired": "litsenziya muddati o'tgan",
}
# A registry miss is not proof that a licence is missing, so the summary never calls anyone
# "unlicensed". Model-written text (summary, explanations) of analyses stored before the pipeline
# scrubbed it is reworded here; the post text, quotes and law texts are evidence and stay verbatim.
_UNLICENSED = re.compile(r"(?:litsenziyasiz|лицензиясиз)\w*", re.IGNORECASE)
NOT_FOUND_WORDING = "litsenziyasi rasmiy ro'yxatda topilmagan"
# registry_checks.match_details.reason codes worth a word in the summary (others are left out).
REGISTRY_REASONS = {
    "service_none": "litsenziya talab qiladigan xizmat aniqlanmadi",
    "no_registry_for_service": "bu xizmat uchun reyestr ulanmagan",
    "registry_unavailable": "reyestr yuklanmagan yoki bo'sh",
    "strong_key_not_found": "postdagi STIR/litsenziya raqami ro'yxatdagi yozuvga mos emas",
}
REGISTRY_STATUS_UZ = {"active": "amal qiladi", "expired": "muddati o'tgan", "terminated": "bekor qilingan",
                      "suspended": "to'xtatib turilgan", "unknown": "noma'lum"}
RISK_UZ = {"high": "yuqori", "medium": "o'rta", "low": "past", "none": "aniqlanmadi"}
SEVERITY_UZ = {"high": "yuqori", "medium": "o'rta", "low": "past", "info": "ma'lumot uchun"}
RISK_ORDER = {"high": 0, "medium": 1, "low": 2}
# Door package (distribution, folder next to main_yadro/) whose parser collected each gate.
DOOR_DISTS = {"telegram": ("telegram-channels-door", "telegram_channels_door")}
# Already compressed: deflating them again only costs time.
STORED_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov", ".webm", ".gz", ".zip", ".ogg", ".mp3"}
MAX_UNPACKED_BYTES = 5 * 1024 ** 3  # `evidence verify` refuses zips that would unpack to more
_SHA256 = re.compile(r"[0-9a-f]{64}")


class EvidenceError(Exception):
    pass


# --- knowledge --------------------------------------------------------------------------------


@dataclass
class KnowledgeView:
    """What a package needs from knowledge/: rule titles and the law texts, verbatim."""

    rules: dict
    sources: dict
    categories: dict
    version: str | None
    error: str | None = None


def knowledge_for(settings: Settings) -> KnowledgeView:
    """The full knowledge base; if it does not validate, still the sources (law texts) alone."""
    try:
        k = load_knowledge(settings.knowledge_dir)
        return KnowledgeView(k.rules, k.sources, k.categories, k.version)
    except KnowledgeError as e:
        first = str(e).splitlines()[0]
        log.warning("knowledge base does not validate (%s); packages show law texts without rule titles", first)
        return KnowledgeView({}, load_sources(settings.knowledge_dir), {}, knowledge_version(settings.knowledge_dir),
                             first)


# --- selection --------------------------------------------------------------------------------


def select_analyses(session_factory: sessionmaker, risk_levels: list[str] | tuple[str, ...],
                    since: datetime | None = None, limit: int | None = None, gate: str | None = None) -> list[int]:
    """Current analyses (latest done per item, eval/dry excluded) with one of the risk levels,
    finished at or after `since`; high first, newest first."""
    current = table("current_analyses", column("id"))
    stmt = (select(Analysis.id)
            .where(Analysis.id.in_(select(current.c.id)), Analysis.risk_level.in_(list(risk_levels)))
            .order_by(case(RISK_ORDER, value=Analysis.risk_level, else_=9), Analysis.finished_at.desc(),
                      Analysis.id.desc()))
    if since is not None:
        stmt = stmt.where(Analysis.finished_at >= since)
    if gate is not None:
        stmt = stmt.where(Analysis.gate == gate)
    if limit:
        stmt = stmt.limit(limit)
    with session_factory() as s:
        return list(s.scalars(stmt))


# --- building ---------------------------------------------------------------------------------


@dataclass
class _Post:
    analysis: Analysis
    item: dict
    snapshots: list[dict]
    media: list[dict]
    data_root: Path
    evidence_snapshot: dict
    knowledge: KnowledgeView

    @property
    def deleted(self) -> bool:
        return self.item.get("deleted_at") is not None


def build_package(settings: Settings, session_factory: sessionmaker, analysis_id: int, *,
                  knowledge: KnowledgeView | None = None, now: datetime | None = None) -> dict:
    """Writes the package folder and zip for one analysis and records them in evidence_index.

    A rebuild replaces the folder and the zip and adds a new evidence_index row (older rows stay;
    the newest is current). Returns path and zip_path (absolute), zip_sha256, manifest_sha256,
    files (in the folder, manifest included), size_bytes (their total) and evidence_id.
    """
    if settings.read_only:
        raise ReadOnlyData(f"{settings.core_data_dir} is a read-only snapshot (DATA_ROOT); "
                           "evidence packages are built from the live data")
    now = now or datetime.now(timezone.utc)
    post = _load(settings, session_factory, analysis_id, knowledge or knowledge_for(settings))
    name = package_name(post.item)
    root = settings.evidence_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    final = root / name
    final_zip = root / f"{name}.zip"
    if final.parent != root or final_zip.parent != root:
        raise EvidenceError(f"bad package name {name!r}")
    token = uuid.uuid4().hex[:8]
    work = root / f".build-{name}-{token}"
    work_zip = root / f".build-{name}-{token}.zip"
    a = post.analysis
    rel = settings.evidence_dir.relative_to(settings.core_data_dir)
    try:
        work.mkdir()
        manifest_sha = _write_tree(settings, post, work, name, now)
        zip_sha = _zip(work, work_zip, name)
        files = [p for p in work.rglob("*") if p.is_file()]
        size = sum(p.stat().st_size for p in files)
        # The row goes in under the same lock: with two builds of one package at once, the newest
        # evidence_index row must describe the zip that ends up on disk.
        with _locked(root):
            _replace(work, final, work_zip, final_zip)
            with session_factory.begin() as s:
                row = EvidenceIndex(analysis_id=a.id, gate=a.gate, item_id=a.item_id, created_at=now,
                                    path=(rel / name).as_posix(), zip_path=(rel / f"{name}.zip").as_posix(),
                                    zip_sha256=zip_sha, manifest_sha256=manifest_sha, size_bytes=size,
                                    files=len(files), risk_level=a.risk_level, post_deleted=post.deleted)
                s.add(row)
                s.flush()
                evidence_id = row.id
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        work_zip.unlink(missing_ok=True)
        raise
    log.info("evidence package for analysis %s: %s (zip sha256 %s)", a.id, final, zip_sha)
    return {"evidence_id": evidence_id, "analysis_id": a.id, "item_id": a.item_id, "path": final,
            "zip_path": final_zip, "zip_sha256": zip_sha, "manifest_sha256": manifest_sha, "files": len(files),
            "size_bytes": size, "risk_level": a.risk_level, "post_deleted": post.deleted}


def _load(settings: Settings, session_factory: sessionmaker, analysis_id: int, kv: KnowledgeView) -> _Post:
    with session_factory() as s:
        a = s.scalar(select(Analysis).where(Analysis.id == analysis_id).options(
            selectinload(Analysis.chunks), selectinload(Analysis.violations), selectinload(Analysis.registry_checks)))
    if a is None:
        raise EvidenceError(f"no analysis {analysis_id}")
    if a.status != "done":
        raise EvidenceError(f"analysis {analysis_id} is {a.status}, not done")
    try:
        reader = readers.door(a.gate)
    except ValueError as e:
        raise EvidenceError(str(e)) from None
    kw = settings.door_kwargs(a.gate)
    item = reader.item_records([a.item_id], **kw).get(a.item_id)
    if item is None:
        raise EvidenceError(f"item {a.item_id} of analysis {analysis_id} is not in the {a.gate} door database")
    snapshots = reader.item_snapshots(a.item_id, **kw)
    evidence = next((x for x in snapshots if str(x["id"]) == str(a.evidence_snapshot_id)), None)
    if evidence is None:
        raise EvidenceError(f"snapshot {a.evidence_snapshot_id} (the analysed version) of item {a.item_id} "
                            "is not in the door database")
    return _Post(a, item, snapshots, reader.item_media(a.item_id, **kw), reader.data_root(kw["data_dir"]),
                 evidence, kv)


_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_]+")
_UNSAFE_ID = re.compile(r"[^A-Za-z0-9_-]+")


def package_name(item: dict) -> str:
    """<YYYYMMDD>_<channel>_<post_id>: post date (UTC; fetch date if unknown), every part filesystem-safe."""
    when = item.get("posted_at") or item.get("fetched_at")
    day = when.astimezone(timezone.utc).strftime("%Y%m%d") if when else "00000000"
    ref = item.get("external_ref") or ""
    channel = item.get("username") or (ref.split("/")[0] if "/" in ref else "")
    channel = _UNSAFE_NAME.sub("_", channel).strip("_")[:64] or "kanal"
    post_id = str(item["post_id"]) if item.get("post_id") is not None else ref.rsplit("/", 1)[-1]
    post_id = _UNSAFE_ID.sub("_", post_id).strip("_-")[:32] or _UNSAFE_ID.sub("", str(item.get("id", "")))[:8]
    return f"{day}_{channel}_{post_id or 'post'}"


def _write_tree(settings: Settings, post: _Post, work: Path, name: str, now: datetime) -> str:
    """Writes every file of the package into `work`; returns the sha256 of manifest.json."""
    snap_entries = _write_snapshots(post, work)
    ev = post.evidence_snapshot
    shutil.copyfile(work / "snapshots" / f"v{ev['version']}.html", work / "post.html")
    (work / "post.txt").write_text(_ensure_newline(_version_text(post, ev)[0]), encoding="utf-8")
    media = _copy_media(post, work, int(settings.evidence.max_media_mb * 1024 * 1024))
    (work / "xulosa.html").write_text(render_xulosa(post, media, now), encoding="utf-8")
    manifest = _manifest(post, name, snap_entries, media, now)
    manifest["files"] = [{"path": rel, "sha256": digest, "size": size}
                         for rel, digest, size in _hash_tree(work) if rel != "manifest.json"]
    data = json.dumps(manifest, ensure_ascii=False, indent=2, default=str).encode("utf-8") + b"\n"
    (work / "manifest.json").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _replace(work: Path, final: Path, work_zip: Path, final_zip: Path) -> None:
    old = None
    if final.exists():
        old_manifest = final / "manifest.json"
        try:
            prev = json.loads(old_manifest.read_text(encoding="utf-8")).get("analysis_id")
        except (OSError, ValueError):
            prev = None
        log.info("replacing %s (built for analysis %s)", final.name, prev)
        old = final.with_name(f".old-{final.name}-{uuid.uuid4().hex[:8]}")
        final.rename(old)
    try:
        work.rename(final)
    except BaseException:
        if old is not None:
            old.rename(final)
        raise
    work_zip.replace(final_zip)
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)


@contextmanager
def _locked(root: Path):
    with open(root / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# --- snapshots --------------------------------------------------------------------------------


def _write_snapshots(post: _Post, work: Path) -> list[dict]:
    out_dir = work / "snapshots"
    out_dir.mkdir()
    entries, texts = [], []
    for snap in post.snapshots:
        v = snap["version"]
        if not isinstance(v, int) or isinstance(v, bool):  # it becomes part of file names
            raise EvidenceError(f"snapshot {snap['id']} of item {post.item['id']} has no usable version ({v!r})")
        raw = snap["html"] or ""
        (out_dir / f"v{v}-block.txt").write_bytes(raw.encode("utf-8"))
        (out_dir / f"v{v}.html").write_text(snapshot_document(post, snap), encoding="utf-8")
        text, origin = _version_text(post, snap)
        texts.append((snap, text))
        entry = {
            "id": snap["id"], "version": v, "captured_at": _iso(snap["captured_at"]), "page_url": snap["page_url"],
            "html_sha256": snap["html_sha256"],
            "html_sha256_matches": hashlib.sha256(raw.encode("utf-8")).hexdigest() == snap["html_sha256"],
            "content_hash": snap["content_hash"], "text_from": origin,
            "analysed": snap is post.evidence_snapshot,
            "files": {"html": f"snapshots/v{v}.html", "block": f"snapshots/v{v}-block.txt"},
            "page_path": snap["page_path"], "page_sha256": snap["page_sha256"],
        }
        entry.update(_copy_page(post, snap, out_dir / f"v{v}-page.html.gz"))
        entries.append(entry)
    for (a, ta), (b, tb) in zip(texts, texts[1:]):
        rel = f"snapshots/diff_v{a['version']}_v{b['version']}.txt"
        (work / rel).write_text(_diff(a, ta, b, tb), encoding="utf-8")
        for e in entries:
            if e["version"] == b["version"]:
                e["files"]["diff_from_previous"] = rel
    return entries


def _copy_page(post: _Post, snap: dict, dst: Path) -> dict:
    """The door's gzipped copy of the page; its uncompressed sha256 must equal snapshots.page_sha256."""
    rel = snap.get("page_path")
    if not rel:
        return {"page_copy": None}
    src = _inside(post.data_root, rel)
    if src is None or not src.is_file():
        log.warning("page copy %s of snapshot %s is missing", rel, snap["id"])
        return {"page_copy": None, "page_copy_missing": True}
    shutil.copyfile(src, dst)
    try:
        h = hashlib.sha256()
        with gzip.open(dst, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        matches = h.hexdigest() == snap.get("page_sha256")
    except (OSError, EOFError) as e:
        log.warning("page copy %s is unreadable: %s", rel, e)
        matches = False
    return {"page_copy": f"snapshots/{dst.name}", "page_sha256_matches": matches}


def _version_text(post: _Post, snap: dict) -> tuple[str, str]:
    """(post text of this version, where it came from). The door keeps it in snapshots.state; older
    rows fall back to the item (latest version), the analysed chunk (analysed version) or the HTML."""
    state = snap.get("state") or {}
    if isinstance(state.get("text"), str):
        return state["text"], "snapshot_state"
    if snap is post.snapshots[-1]:
        return post.item.get("text") or "", "item"
    chunk = _chunk(post.analysis, "post_text")
    if snap is post.evidence_snapshot and chunk is not None:
        return chunk.text, "analysis_chunk"
    return html_text(snap.get("html") or ""), "html"


def html_text(block_html: str) -> str:
    """Post text of a Telegram block (the door's selector). A block without a text element is a
    post without text: its other text (author, views, date) is not the post."""
    tree = LexborHTMLParser(block_html or "")
    node = tree.css_first(".tgme_widget_message_text.js-message_text")
    if node is None and tree.css_first(".tgme_widget_message") is None:
        node = tree.body
    if node is None:
        return ""
    for br in node.css("br"):
        br.replace_with("\n")
    return node.text(separator="", strip=False).strip()


def _diff(a: dict, ta: str, b: dict, tb: str) -> str:
    head = f"v{a['version']} ({_fmt(a['captured_at'])}) -> v{b['version']} ({_fmt(b['captured_at'])})"
    lines = list(difflib.unified_diff(ta.splitlines(), tb.splitlines(), fromfile=f"v{a['version']}",
                                      tofile=f"v{b['version']}", lineterm=""))
    if not lines:
        return f"{head}\nPost matni o'zgarmagan (o'zgarish media yoki boshqa maydonlarda).\n"
    return head + "\n" + "\n".join(lines) + "\n"


# --- offline HTML copy of a Telegram block -----------------------------------------------------

# Dropped with their content: they load or run something, or carry nothing readable.
_DROP_TAGS = {
    "script", "style", "link", "meta", "base", "iframe", "frame", "frameset", "object", "embed", "applet",
    "noscript", "template", "svg", "math", "img", "image", "picture", "video", "audio", "source", "track",
    "canvas", "form", "input", "button", "select", "textarea", "option", "portal", "head", "title", "param",
}
_VOID_TAGS = {"br", "hr", "wbr", "col", "area"}
_KEEP_ATTRS = {"class", "dir", "lang", "title", "datetime", "colspan", "rowspan", "data-post"}
_TAG = re.compile(r"[a-z][a-z0-9-]{0,40}")
_LINK_SCHEMES = ("https://", "http://", "tg://", "mailto:")


def offline_html(block_html: str) -> str:
    """The post block with everything that could load or run removed: scripts, styles, frames,
    images, media sources, event handlers and every attribute except a small whitelist (links keep
    http(s)/tg/mailto targets). Text is kept and re-escaped."""
    tree = LexborHTMLParser(block_html or "")
    if tree.body is None:
        return ""
    out: list[str] = []
    stack: list[tuple[str, object]] = [("node", c) for c in reversed(list(tree.body.iter(include_text=True)))]
    while stack:
        kind, node = stack.pop()
        if kind == "close":
            out.append(f"</{node}>")
            continue
        if node.is_text_node:
            out.append(html.escape(node.text_content or "", quote=False))
            continue
        if not node.is_element_node:
            continue
        tag = (node.tag or "").lower()
        if tag in _DROP_TAGS:
            continue
        children = [("node", c) for c in reversed(list(node.iter(include_text=True)))]
        if not _TAG.fullmatch(tag):
            stack.extend(children)
            continue
        out.append(f"<{tag}{_attrs(tag, node.attributes)}>")
        if tag in _VOID_TAGS:
            continue
        stack.append(("close", tag))
        stack.extend(children)
    return "".join(out)


def _attrs(tag: str, attributes: dict) -> str:
    kept = []
    for k, v in attributes.items():
        k = (k or "").lower()
        if k in _KEEP_ATTRS or (k == "href" and tag == "a" and (v or "").strip().lower().startswith(_LINK_SCHEMES)):
            kept.append(f' {k}="{html.escape((v or "").strip() if k == "href" else (v or ""), quote=True)}"')
    return "".join(kept)


POST_CSS = """
body{margin:0;padding:16px;background:#e7ebf0;color:#000;font:15px/1.45 "Segoe UI",Roboto,Arial,sans-serif}
.note{max-width:640px;margin:0 auto 12px;padding:8px 12px;background:#fff8e1;border:1px solid #f0d48a;
border-radius:6px;font-size:13px;color:#4a3b00}
.tgme_widget_message{max-width:640px;margin:0 auto;background:#fff;border-radius:12px;padding:12px 16px;
box-shadow:0 1px 2px rgba(0,0,0,.15)}
.tgme_widget_message_user,.tgme_widget_message_bubble_tail,.media_not_supported_cont{display:none}
.tgme_widget_message_author{font-weight:600;color:#2481cc;margin-bottom:4px}
.tgme_widget_message_forwarded_from{color:#2481cc;font-size:13px}
.tgme_widget_message_text{word-wrap:break-word}
.tgme_widget_message_photo_wrap,.tgme_widget_message_video_player,.tgme_widget_message_roundvideo_player,
.link_preview_image,.link_preview_right_image{display:block;margin:6px 0;padding:10px;background:#eef1f4;
color:#5b6472;font-size:13px;border-radius:6px;text-decoration:none}
.tgme_widget_message_photo_wrap::after{content:"[rasm]"}
.tgme_widget_message_video_player::after,.tgme_widget_message_roundvideo_player::after{content:"[video]"}
.tgme_widget_message_link_preview{display:block;border-left:3px solid #2481cc;padding-left:8px;margin:6px 0;
color:inherit;text-decoration:none}
.tgme_widget_message_inline_button{display:inline-block;margin:4px 4px 0 0;padding:4px 10px;
border:1px solid #2481cc;border-radius:6px;color:#2481cc;text-decoration:none}
.tgme_widget_message_footer,.tgme_widget_message_info{color:#8a929c;font-size:12px;margin-top:6px}
tg-spoiler{background:#e4e7eb;border-bottom:1px dashed #8a929c}
.tgme_widget_message_reactions{color:#5b6472;font-size:12px;margin-top:4px}
"""


def snapshot_document(post: _Post, snap: dict) -> str:
    """A standalone page around the offline copy of one version's block."""
    item = post.item
    url = item.get("url") or ""
    title = f"{item.get('username') or ''}/{item.get('post_id') or ''} v{snap['version']}"
    note = (f"Telegram post nusxasi {_link(url)} · versiya {snap['version']} · olingan {_e(_fmt(snap['captured_at']))}"
            f" · sahifa {_link(snap['page_url'])}. Xavfsizlik uchun tashqi resurslar (rasm, video, uslub, skript) "
            f"olib tashlangan. Asl HTML: snapshots/v{snap['version']}-block.txt; paketga kiritilgan media fayllar "
            f"media/ papkasida, ro'yxati manifest.json va xulosa.html da.")
    return (
        "<!doctype html>\n<html lang=\"uz\"><head><meta charset=\"utf-8\">\n"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<title>{_e(title)}</title>\n<style>{POST_CSS}</style></head>\n<body>\n"
        f"<p class=\"note\">{note}</p>\n{offline_html(snap.get('html') or '')}\n</body></html>\n"
    )


# --- media ------------------------------------------------------------------------------------


def _copy_media(post: _Post, work: Path, max_bytes: int) -> list[dict]:
    """Copies stored images/videos (documents never) until the package media budget is used up;
    each copy's sha256 must equal the door's record."""
    out_dir = work / "media"
    out_dir.mkdir()
    used = 0
    entries = []
    for m in post.media:
        meta = m.get("meta") or {}
        entries.append({"position": m["position"], "type": m["type"], "kind": meta.get("kind"),
                        "status": m["status"], "sha256": m["sha256"], "size_bytes": m["size_bytes"],
                        "mime": m["mime"], "duration_sec": m.get("duration_sec"),
                        "thumb_of_position": meta.get("thumb_of_position"), "page_url": meta.get("page_url"),
                        "file": None, "copied": False, "reason": None})
    # Images (photos, video covers) first: xulosa.html shows them, and one big video must not use
    # up the budget before the covers are in. The manifest keeps the post order.
    for m, entry in sorted(zip(post.media, entries), key=lambda pair: pair[0]["type"] == "video"):
        if m["type"] == "document":
            entry["reason"] = "document"
            continue
        if m["status"] != "stored" or not m["local_path"]:
            entry["reason"] = f"not_stored:{m['status']}"
            continue
        if not _SHA256.fullmatch(str(m["sha256"] or "")):  # it is checked against and named after
            entry["reason"] = "bad_sha256"
            continue
        src = _inside(post.data_root, m["local_path"])
        if src is None or not src.is_file():
            log.warning("media %s of item %s is missing on disk", m["local_path"], post.item["id"])
            entry["reason"] = "bad_path" if src is None else "missing_file"
            continue
        size = src.stat().st_size
        entry["size_bytes"] = size
        rel = f"media/{_media_name(m)}"
        dst = work / rel
        if not dst.exists():
            if used + size > max_bytes:
                entry["reason"] = "too_large"
                continue
            digest = _copy_hashed(src, dst)
            if digest != m["sha256"]:
                raise EvidenceError(f"media {m['local_path']}: file sha256 {digest} does not match the door "
                                    f"record {m['sha256']}")
            used += size
        entry.update(file=rel, copied=True)
    return entries


def _media_name(m: dict) -> str:
    ext = Path(m["local_path"]).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        ext = mimetypes.guess_extension(m.get("mime") or "") or ".bin"
    pos = m["position"] if isinstance(m["position"], int) else "x"
    return f"{pos}_{m['sha256'][:12]}{ext}"


def _inside(root: Path, rel: str) -> Path | None:
    """root/rel for a relative path without '..' (paths come from the door database), else None.
    Symlinks under root are followed: the sandbox links door1_data/media to the real folder."""
    p = PurePosixPath(rel or "")
    if not rel or p.is_absolute() or ".." in p.parts or "\\" in rel:
        return None
    return root / p


def _package_path(folder: Path, rel: str) -> Path | None:
    """folder/rel only if it really stays inside the package (no '..', no symlink out of it)."""
    p = _inside(folder, rel)
    if p is None or p.is_symlink() or not p.resolve().is_relative_to(folder.resolve()):
        return None
    return p


def _copy_hashed(src: Path, dst: Path) -> str:
    h = hashlib.sha256()
    with open(src, "rb") as f, open(dst, "wb") as out:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            out.write(chunk)
    return h.hexdigest()


# --- manifest and zip -------------------------------------------------------------------------


def _manifest(post: _Post, name: str, snapshots: list[dict], media: list[dict], now: datetime) -> dict:
    a, item, kv = post.analysis, post.item, post.knowledge
    refs = sorted({r for v in a.violations for r in [*(v.source_refs or []), *([v.fine_ref] if v.fine_ref else [])]})
    return {
        "format": FORMAT,
        "package": name,
        "generated_at": _iso(now),
        "analysis_id": a.id,
        "item_id": a.item_id,
        "gate": a.gate,
        "post_url": item.get("url"),
        "external_ref": item.get("external_ref"),
        "channel": {"username": item.get("username"), "title": item.get("title"),
                    "subscribers": item.get("subscribers"), "category": item.get("category")},
        "posted_at": _iso(item.get("posted_at")),
        "fetched_at": _iso(item.get("fetched_at")),
        "last_seen_at": _iso(item.get("last_seen_at")),
        "captured_at": [_iso(s["captured_at"]) for s in post.snapshots],
        "deleted_at": _iso(item.get("deleted_at")),
        "deleted_checked_at": _iso(item.get("deleted_checked_at")),
        "post_deleted": post.deleted,
        "evidence_snapshot": {"id": post.evidence_snapshot["id"], "version": post.evidence_snapshot["version"]},
        "snapshots": snapshots,
        "analysis": {"trigger": a.trigger, "started_at": _iso(a.started_at), "finished_at": _iso(a.finished_at),
                     "is_ad": a.is_ad, "ad_confidence": a.ad_confidence, "summary_uz": a.summary_uz,
                     "advertiser": a.advertiser, "advertiser_guess": a.advertiser_guess},
        "risk_level": a.risk_level,
        "risk_score": a.risk_score,
        "needs_review": a.needs_review,
        "review_reasons": a.review_reasons or [],
        "categories": a.categories or [],
        "violations": [_violation_json(v) for v in a.violations],
        "registry_checks": [_registry_json(r) for r in _registry_rows(a)],
        "sources": [_source_json(ref, kv.sources.get(ref)) for ref in refs],
        "media": media,
        "versions": {"parser": _door_version(a.gate), "core": _version("main-yadro", YADRO_ROOT / "pyproject.toml"),
                     "pipeline_version": a.pipeline_version, "rules_version": a.rules_version,
                     "knowledge_version_at_build": kv.version},
        "models": a.models or {},
        "prompt_hash": prompt_version(),
        "knowledge_error": kv.error,
    }


def _violation_json(v) -> dict:
    return {"rule_id": v.rule_id, "category": v.category, "severity": v.severity, "confidence": v.confidence,
            "verified_evidence": v.verified_evidence, "confirmed": v.confirmed, "needs_review": v.needs_review,
            "evidence_quote": v.evidence_quote, "evidence_source": v.evidence_source,
            "matched_source": v.matched_source, "match_method": v.match_method, "match_score": v.match_score,
            "match_start": v.match_start, "match_end": v.match_end, "matched_text": v.matched_text,
            "explanation": v.explanation, "source_refs": v.source_refs or [], "fine_ref": v.fine_ref,
            "source_verified_at_analysis": v.source_verified}


def _registry_json(r) -> dict:
    return {"registry": r.registry_name, "result": r.result, "key_type": r.key_type, "entity_type": r.entity_type,
            "entity_value": r.entity_value, "confidence": r.confidence, "needs_review": r.needs_review,
            "matched": r.matched, "service": r.service, "match_method": r.match_method, "score": r.score,
            "matched_row": r.matched_row, "registry_fetched_at": r.registry_fetched_at,
            "registry_sha256": r.registry_sha256}


def _source_json(ref: str, src) -> dict:
    if src is None:
        return {"ref": ref, "found": False}
    return {"ref": ref, "found": True, "document": src.document, "article": src.article, "url": src.url,
            "verified": src.verified, "text_sha256": hashlib.sha256(src.text.encode("utf-8")).hexdigest()}


def _version(dist: str, pyproject: Path) -> str | None:
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        pass
    try:
        return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return None


def _door_version(gate: str) -> str | None:
    dist, folder = DOOR_DISTS.get(gate, (None, None))
    if dist is None:
        return None
    return _version(dist, YADRO_ROOT.parent / folder / "pyproject.toml")


def _hash_tree(folder: Path) -> list[tuple[str, str, int]]:
    out = []
    for p in sorted(folder.rglob("*")):
        if p.is_file():
            digest, size = sha256_file(p)
            out.append((p.relative_to(folder).as_posix(), digest, size))
    return out


def sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _zip(folder: Path, dst: Path, name: str) -> str:
    with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                compress = zipfile.ZIP_STORED if p.suffix.lower() in STORED_SUFFIXES else zipfile.ZIP_DEFLATED
                zf.write(p, f"{name}/{p.relative_to(folder).as_posix()}", compress_type=compress)
    return sha256_file(dst)[0]


# --- verification -----------------------------------------------------------------------------


@dataclass
class VerifyReport:
    ok: bool
    checked: int
    problems: list[str]
    zip_sha256: str | None = None
    manifest_sha256: str | None = None
    manifest: dict | None = None


def verify_package(path: Path) -> VerifyReport:
    """Checks a package zip (unpacked into a temporary folder) or folder against its manifest:
    every listed file present with the same sha256 and size, nothing unlisted."""
    path = Path(path)
    if path.is_dir():
        return _verify_folder(path)
    if not path.is_file():
        return VerifyReport(False, 0, [f"{path}: no such file or folder"])
    zip_sha = sha256_file(path)[0]
    with tempfile.TemporaryDirectory(prefix="evidence-verify-") as tmp:
        try:
            folder = _safe_extract(path, Path(tmp))
        except (zipfile.BadZipFile, EvidenceError, OSError) as e:
            return VerifyReport(False, 0, [f"{path.name}: {e}"], zip_sha)
        report = _verify_folder(folder)
    report.zip_sha256 = zip_sha
    return report


def _safe_extract(zip_path: Path, dest: Path) -> Path:
    with zipfile.ZipFile(zip_path) as zf:
        tops, seen = set(), set()
        for info in zf.infolist():
            n = info.filename
            parts = PurePosixPath(n).parts
            if (not parts or n.startswith("/") or "\\" in n or ".." in parts or ":" in parts[0]
                    or stat.S_ISLNK(info.external_attr >> 16)):
                raise EvidenceError(f"unsafe entry in zip: {n!r}")
            # Two entries with one name: other unzip tools may show the one that was not checked.
            if parts in seen:
                raise EvidenceError(f"duplicate entry in zip: {n!r}")
            seen.add(parts)
            tops.add(parts[0])
        if len(tops) != 1:
            raise EvidenceError("a package zip holds exactly one folder")
        if sum(i.file_size for i in zf.infolist()) > MAX_UNPACKED_BYTES:
            raise EvidenceError("the zip unpacks to more than a package can hold")
        zf.extractall(dest)
    return dest / tops.pop()


def _verify_folder(folder: Path) -> VerifyReport:
    mpath = folder / "manifest.json"
    if not mpath.is_file():
        return VerifyReport(False, 0, ["manifest.json is missing"])
    raw = mpath.read_bytes()
    try:
        manifest = json.loads(raw.decode("utf-8"))
        listed = {f["path"]: f for f in manifest["files"]}
    except (ValueError, KeyError, TypeError) as e:
        return VerifyReport(False, 0, [f"manifest.json is not a package manifest: {e}"])
    problems = []
    for rel, entry in sorted(listed.items()):
        p = _package_path(folder, rel)
        if p is None or not p.is_file():
            problems.append(f"missing: {rel}")
            continue
        digest, size = sha256_file(p)
        if digest != entry.get("sha256"):
            problems.append(f"sha256 mismatch: {rel}")
        elif size != entry.get("size"):
            problems.append(f"size mismatch: {rel}")
    present = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file() or p.is_symlink()}
    problems += [f"not in manifest: {rel}" for rel in sorted(present - set(listed) - {"manifest.json"})]
    if not listed:
        problems.append("manifest lists no files")
    return VerifyReport(not problems, len(listed), problems, manifest_sha256=hashlib.sha256(raw).hexdigest(),
                        manifest=manifest)


def index_rows(settings: Settings, zip_sha256: str) -> list[dict] | None:
    """evidence_index rows with this zip hash, read-only; None when core.db is not reachable."""
    if settings.core_db_url:
        u = make_url(settings.core_db_url)
        if u.get_backend_name() != "sqlite" or not u.database or u.database.startswith("file:"):
            return None
        db = Path(u.database)
    else:
        db = settings.core_data_dir / "core.db"
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            rows = con.execute("SELECT id, analysis_id, CAST(created_at AS TEXT), manifest_sha256 FROM evidence_index "
                               "WHERE zip_sha256 = ? ORDER BY id DESC", (zip_sha256,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return [{"id": r[0], "analysis_id": r[1], "created_at": r[2], "manifest_sha256": r[3]} for r in rows]


# --- xulosa.html ------------------------------------------------------------------------------

XULOSA_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#eef0f3;color:#1d2330;font:14px/1.5 "Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
.page{max-width:920px;margin:0 auto;padding:24px 28px;background:#fff}
h1{font-size:20px;margin:0 0 4px}
h2{font-size:15px;margin:22px 0 8px;padding-bottom:4px;border-bottom:1px solid #d9dde3}
h3{font-size:14px;margin:0 0 6px}
.muted{color:#5b6472;font-size:12px}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;font-weight:600;border:1px solid}
.ok{color:#11632f;background:#e6f4ea;border-color:#9fd3ae}
.warn{color:#7a4b00;background:#fff4e0;border-color:#f0c77a}
.bad{color:#8a1c1c;background:#fde8e8;border-color:#f1a7a7}
.risk{font-size:15px;font-weight:700;padding:8px 12px;border-radius:6px;margin:12px 0 4px}
.risk-high{background:#fde8e8;color:#8a1c1c}.risk-medium{background:#fff4e0;color:#7a4b00}
.risk-low{background:#eef4ff;color:#1f4b99}.risk-none{background:#eef0f3;color:#3c4452}
.deleted{background:#2b2f36;color:#fff;padding:8px 12px;border-radius:6px;font-weight:600;margin:10px 0}
table{border-collapse:collapse;width:100%}
.kv th{text-align:left;width:200px;color:#5b6472;font-weight:500;vertical-align:top;padding:3px 10px 3px 0}
.kv td{padding:3px 0;word-break:break-word}
.grid th,.grid td{border:1px solid #d9dde3;padding:4px 8px;text-align:left;vertical-align:top;font-size:13px}
.grid th{background:#f4f5f7;font-weight:600}
.post-text{white-space:pre-wrap;word-wrap:break-word;background:#fafbfc;border:1px solid #e3e6ea;border-radius:6px;
padding:10px 12px}
mark{background:#ffe066;padding:0 1px}
blockquote{margin:6px 0;padding:6px 12px;border-left:3px solid #c3c9d2;background:#f7f8fa;white-space:pre-wrap;
word-wrap:break-word}
.law{white-space:pre-wrap;font:12.5px/1.45 Georgia,"Times New Roman",serif;background:#fbfbf8;
border:1px solid #e6e4da;padding:8px 12px;border-radius:4px;margin:4px 0 8px}
.card{border:1px solid #d9dde3;border-radius:8px;padding:10px 14px;margin:10px 0}
.media{display:flex;flex-wrap:wrap;gap:12px}
figure{margin:0;max-width:280px}
figure img{max-width:280px;max-height:220px;border:1px solid #d9dde3;border-radius:4px;display:block}
figcaption{font-size:11px;color:#5b6472;word-break:break-all}
ul{margin:4px 0;padding-left:20px}
footer{margin-top:26px;padding-top:10px;border-top:2px solid #1d2330}
.disclaimer{font-weight:700;font-size:14px;margin:0 0 6px}
@media print{body{background:#fff}.page{padding:0}}
"""

_SOURCE_LABELS = (("post_text", "post matni"), ("post_meta", "tugma / havola ko'rinishi"),
                  ("image:", "rasmdagi matn (OCR)"), ("video_audio:", "video nutqi (transkript)"),
                  ("video_frame:", "video kadridagi matn"))


def render_xulosa(post: _Post, media: list[dict], now: datetime) -> str:
    a, item = post.analysis, post.item
    channel = item.get("username") or "-"
    title = f"Dastlabki xulosa: @{channel}/{item.get('post_id') or ''}"
    parts = [
        "<!doctype html>\n<html lang=\"uz\"><head><meta charset=\"utf-8\">\n",
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n",
        f"<title>{_e(title)}</title>\n<style>{XULOSA_CSS}</style></head>\n<body><main class=\"page\">\n",
        _header(post, now),
        _channel_section(post),
        _media_section(media),
        _text_section(a),
        _violations_section(post),
        _registry_section(a),
        _review_section(a),
        _summary_section(post),
        "<footer>\n",
        f"<p class=\"disclaimer\">{_e(FOOTER)}</p>\n",
        "<p class=\"muted\">Paket tarkibi va har bir faylning sha256 qiymati: manifest.json. Aniqlangan paytdagi "
        "post nusxasi: post.html, post.txt; barcha versiyalar: snapshots/.</p>\n",
        "</footer>\n</main></body></html>\n",
    ]
    return "".join(parts)


def _header(post: _Post, now: datetime) -> str:
    a = post.analysis
    level = a.risk_level or "none"
    score = f" (ball {a.risk_score:.2f})" if a.risk_score is not None else ""
    out = ["<header>\n<h1>Reklama qoidabuzarligi belgilari: dastlabki xulosa</h1>\n",
           f"<p class=\"muted\">Tahlil #{a.id} · {_e(_fmt(a.finished_at))} · paket tuzilgan: {_e(_fmt(now))}</p>\n"]
    if post.deleted:
        out.append(f"<div class=\"deleted\">{_e(DELETED_BADGE)} (aniqlangan: "
                   f"{_e(_fmt(post.item.get('deleted_at')))})</div>\n")
    out.append(f"<div class=\"risk risk-{_e(level if level in RISK_UZ else 'none')}\">Xavf darajasi: "
               f"{_e(RISK_UZ.get(level, level))}{_e(score)}</div>\n</header>\n")
    return "".join(out)


def _channel_section(post: _Post) -> str:
    item, a = post.item, post.analysis
    subs = item.get("subscribers")
    rows = [
        ("Kanal", f"{_e(item.get('title') or '-')} (@{_e(item.get('username') or '-')})"),
        ("Obunachilar", _e(f"{subs:,}".replace(",", " ")) if isinstance(subs, int) else "-"),
        ("Post havolasi", _link(item.get("url"))),
        ("Post sanasi", _e(_fmt(item.get("posted_at")))),
        ("Joriy versiya olingan", _e(_fmt(item.get("fetched_at")))),
        ("Oxirgi marta ko'rilgan", _e(_fmt(item.get("last_seen_at")))),
        ("Versiyalar", _e(f"{len(post.snapshots)} ta; tahlil qilingan: v{post.evidence_snapshot['version']} "
                          f"({_fmt(post.evidence_snapshot['captured_at'])})"
                          + ("; post tahrirlangan, farqlar snapshots/ papkasida" if len(post.snapshots) > 1 else ""))),
    ]
    if a.is_ad is not None:
        conf = f" (ishonch {a.ad_confidence:.2f})" if a.ad_confidence is not None else ""
        rows.append(("Reklama", _e(("ha" if a.is_ad else "yo'q") + conf)))
    cats = [post.knowledge.categories[c].title + f" ({c})" if c in post.knowledge.categories else c
            for c in a.categories or []]
    if cats:
        rows.append(("Toifalar", _e(", ".join(cats))))
    advertiser = (a.advertiser or {}).get("name") if isinstance(a.advertiser, dict) else None
    if advertiser or a.advertiser_guess:
        rows.append(("Reklama beruvchi (taxmin)", _e(advertiser or a.advertiser_guess)))
    return "<section>\n<h2>Kanal va post</h2>\n" + _kv(rows) + "</section>\n"


def _media_section(media: list[dict]) -> str:
    thumbs = {m["thumb_of_position"]: m for m in media if m["kind"] == "video_thumb" and m["copied"]}
    figures, missing, others = [], [], []
    for m in media:
        if m["kind"] == "video_thumb":
            continue
        if m["type"] == "video":
            thumb = thumbs.get(m["position"])
            if m["copied"]:
                video = f"video fayli: <a href=\"{_e(m['file'])}\">{_e(m['file'])}</a>"
            else:
                video = f"video fayli paketda yo'q: {_e(_media_reason(m))}"
            if thumb:
                figures.append(f"<figure><img src=\"{_e(thumb['file'])}\" alt=\"video kadri\"><figcaption>Video kadri "
                               f"(muqova) {_e(thumb['file'])}; {video}</figcaption></figure>")
            elif m["copied"]:
                figures.append(f"<figure><figcaption>Video (muqovasi paketda yo'q); {video}</figcaption></figure>")
            else:
                missing.append(f"video #{_e(m['position'])}: {_e(_media_reason(m))}")
            continue
        if m["copied"] and m["type"] == "image":
            figures.append(f"<figure><img src=\"{_e(m['file'])}\" alt=\"rasm\"><figcaption>{_e(m['file'])} · sha256 "
                           f"{_e(m['sha256'][:16])}…</figcaption></figure>")
        elif m["copied"]:
            others.append(f"{_e(m['type'])} #{_e(m['position'])}: <a href=\"{_e(m['file'])}\">{_e(m['file'])}</a>")
        else:
            missing.append(f"{_e(m['type'])} #{_e(m['position'])}: {_e(_media_reason(m))}")
    for m in media:
        if m["kind"] == "video_thumb" and m["copied"] and not any(
                x["type"] == "video" and x["position"] == m["thumb_of_position"] for x in media):
            figures.append(f"<figure><img src=\"{_e(m['file'])}\" alt=\"video kadri\"><figcaption>Video kadri "
                           f"{_e(m['file'])}</figcaption></figure>")
    if not figures and not missing and not others:
        return "<section>\n<h2>Rasm / video</h2>\n<p class=\"muted\">Postda media yo'q.</p>\n</section>\n"
    out = ["<section>\n<h2>Rasm / video</h2>\n"]
    if figures:
        out.append("<div class=\"media\">" + "".join(figures) + "</div>\n")
    if others:
        out.append("<p class=\"muted\">Boshqa fayllar:</p><ul>" + "".join(f"<li>{x}</li>" for x in others)
                   + "</ul>\n")
    if missing:
        out.append("<p class=\"muted\">Paketga kiritilmagan media:</p><ul>"
                   + "".join(f"<li>{x}</li>" for x in missing) + "</ul>\n")
    return "".join(out) + "</section>\n"


def _media_reason(m: dict) -> str:
    reason = m.get("reason") or ""
    if reason == "document":
        return "hujjat (paketga kiritilmaydi)"
    if reason == "too_large":
        mb = (m.get("size_bytes") or 0) / 1024 / 1024
        return f"hajmi {mb:.1f} MB, paket chegarasidan (evidence.max_media_mb) oshadi; sha256 manifest.json da"
    if reason == "missing_file":
        return "fayl diskda topilmadi"
    if reason == "bad_path":
        return "eshik bazasidagi fayl yo'li yaroqsiz"
    if reason == "bad_sha256":
        return "eshik bazasidagi sha256 yozuvi yaroqsiz"
    if reason.startswith("not_stored:"):
        return f"eshik yuklamagan (holati: {reason.split(':', 1)[1]})"
    return reason or "-"


def _highlight_spans(a: Analysis, chunk) -> list[tuple[int, int]]:
    spans = []
    for v in a.violations:
        if _highlightable(v, chunk):
            spans.append((v.match_start, v.match_end))
    merged: list[list[int]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


def _highlightable(v, chunk) -> bool:
    """The stored offsets point into the analysed post text and still fit it."""
    if chunk is None or not v.verified_evidence or v.match_method == "visual":
        return False
    if (v.matched_source or v.evidence_source) != "post_text":
        return False
    s, e = v.match_start, v.match_end
    if not isinstance(s, int) or not isinstance(e, int) or not 0 <= s < e <= len(chunk.text):
        return False
    return v.matched_text is None or chunk.text[s:e] == v.matched_text


def _text_section(a: Analysis) -> str:
    chunk = _chunk(a, "post_text")
    out = ["<section>\n<h2>Post matni (tahlil qilingan nusxa)</h2>\n"]
    if chunk is None or not chunk.text.strip():
        out.append("<p class=\"muted\">Postda matn yo'q.</p>\n")
    else:
        text, pos, html_parts = chunk.text, 0, []
        for s, e in _highlight_spans(a, chunk):
            html_parts.append(_e(text[pos:s]))
            html_parts.append(f"<mark>{_e(text[s:e])}</mark>")
            pos = e
        html_parts.append(_e(text[pos:]))
        out.append(f"<div class=\"post-text\">{''.join(html_parts)}</div>\n")
    meta = _chunk(a, "post_meta")
    if meta is not None and meta.text.strip():
        out.append(f"<p class=\"muted\">Tugmalar, havola ko'rinishi, forward manbasi:</p>"
                   f"<blockquote>{_e(meta.text)}</blockquote>\n")
    return "".join(out) + "</section>\n"


def _violations_section(post: _Post) -> str:
    a, kv = post.analysis, post.knowledge
    out = ["<section>\n<h2>Qoidabuzarlik belgilari</h2>\n"]
    if not a.violations:
        out.append("<p>Tahlilda qoidabuzarlik belgisi qayd etilmagan.</p>\n")
        return "".join(out) + "</section>\n"
    if kv.version and a.rules_version and kv.version != a.rules_version:
        out.append(f"<p class=\"muted\">Eslatma: bilim bazasi tahlildan keyin o'zgargan (rules_version "
                   f"{_e(a.rules_version)} → {_e(kv.version)}); modda matnlari hozirgi nusxadan olingan.</p>\n")
    chunk = _chunk(a, "post_text")
    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    for v in sorted(a.violations, key=lambda v: (not v.verified_evidence, order.get(v.severity, 9), -v.confidence)):
        out.append(_violation_card(v, kv, _highlightable(v, chunk)))
    return "".join(out) + "</section>\n"


def _violation_card(v, kv: KnowledgeView, highlighted: bool) -> str:
    rule = kv.rules.get(v.rule_id)
    title = rule.title if rule is not None else "(qoida hozirgi bilim bazasida yo'q)"
    quote_ok = ("<span class=\"badge ok\">ha</span>" if v.verified_evidence
                else "<span class=\"badge bad\">yo'q - hisobga olinmagan</span>")
    if v.confirmed:
        state = "<span class=\"badge ok\">tasdiqlangan</span>"
    elif v.needs_review:
        state = "<span class=\"badge warn\">inspektor ko'rib chiqishi kerak</span>"
    elif v.confirmed is None and v.needs_review is None:
        state = "belgilanmagan (v3 dan oldingi tahlil)"
    else:
        state = "-"
    src = _source_label(v.matched_source or v.evidence_source)
    rows = [("Daraja", _e(SEVERITY_UZ.get(v.severity, v.severity))), ("Ishonch", _e(f"{v.confidence:.2f}")),
            ("Iqtibos materialda tasdiqlangan", quote_ok), ("Holati", state), ("Iqtibos manbasi", _e(src))]
    out = [f"<div class=\"card\">\n<h3>{_e(title)} <span class=\"muted\">{_e(v.rule_id)}</span></h3>\n", _kv(rows)]
    note = " (post matnida sariq rang bilan belgilangan)" if highlighted else ""
    out.append(f"<p class=\"muted\">Iqtibos{_e(note)}:</p><blockquote>{_e(v.evidence_quote)}</blockquote>\n")
    if v.verified_evidence and v.matched_text and v.match_method == "fuzzy":
        out.append(f"<p class=\"muted\">Materialda topilgan matn:</p><blockquote>{_e(v.matched_text)}</blockquote>\n")
    if v.explanation:
        out.append(f"<p class=\"muted\">Model izohi:</p><blockquote>{_e(no_verdict(v.explanation))}</blockquote>\n")
    for ref in v.source_refs or []:
        out.append(_law_block(ref, kv.sources.get(ref), "Buzilgan modda"))
    if v.fine_ref:
        out.append(_law_block(v.fine_ref, kv.sources.get(v.fine_ref), "Javobgarlik moddasi"))
    return "".join(out) + "</div>\n"


def _law_block(ref: str, src, label: str) -> str:
    if src is None:
        return f"<p><b>{_e(label)}:</b> {_e(ref)} - <span class=\"badge bad\">manba fayli topilmadi</span></p>\n"
    badge = ("<span class=\"badge ok\">manba tasdiqlangan</span>" if src.verified
             else "<span class=\"badge warn\">manba tasdiqlanmagan (verified: false)</span>")
    head = f"{src.document}, {src.article}-modda" + (f" ({src.title})" if src.title else "")
    return (f"<p><b>{_e(label)}:</b> {_e(head)} {badge}<br><span class=\"muted\">{_link(src.url)} · "
            f"knowledge/sources/{_e(ref)}.yaml</span></p>\n<div class=\"law\">{_e(src.text)}</div>\n")


def _registry_section(a: Analysis) -> str:
    out = ["<section>\n<h2>Reyestr tekshiruvi</h2>\n"]
    if not a.registry_checks:
        out.append("<p class=\"muted\">Bu tahlilda reyestr tekshiruvi yozuvi yo'q.</p>\n")
        return "".join(out) + "</section>\n"
    out.append("<table class=\"grid\"><tr><th>Reyestr</th><th>Tekshirilgan qiymat</th><th>Natija</th>"
               "<th>Ishonch</th><th>Izoh</th></tr>")
    for r in _registry_rows(a):
        if r.result:
            result = REGISTRY_RESULTS.get(r.result, r.result)
        else:
            result = REGISTRY_RESULTS["match" if r.matched else "no_match"] + " (eski yozuv)"
        conf = f"{r.confidence:.2f}" if r.confidence is not None else "-"
        registry = r.registry_name + (f" (xizmat: {r.service})" if r.service else "")
        details = r.match_details if isinstance(r.match_details, dict) else {}
        notes = []
        if r.registry_fetched_at:
            notes.append(f"ro'yxat holati: {str(r.registry_fetched_at)[:10]}")
        if r.key_type:
            notes.append(f"kalit: {r.key_type}")
        if details.get("reason") in REGISTRY_REASONS:
            notes.append(REGISTRY_REASONS[details["reason"]])
        if row := _matched_row_text(r.matched_row):
            notes.append(f"ro'yxatdagi yozuv: {row}")
        if r.needs_review:
            notes.append("inspektor ko'rib chiqishi kerak")
        out.append(f"<tr><td>{_e(registry)}</td><td>{_e(r.entity_type)}: {_e(r.entity_value)}</td>"
                   f"<td>{_e(result)}</td><td>{_e(conf)}</td><td>{_e('; '.join(notes) or '-')}</td></tr>")
    return "".join(out) + "</table>\n</section>\n"


def _registry_rows(a: Analysis) -> list:
    return sorted(a.registry_checks, key=lambda r: r.id or 0)


def _matched_row_text(row) -> str:
    """The registry row a check matched, as stored (name, STIR, licence, validity, status)."""
    if not isinstance(row, dict):
        return ""
    parts = [str(row["name_raw"])] if row.get("name_raw") else []
    for key, label in (("stir", "STIR"), ("license_no", "litsenziya"), ("license_valid_until", "amal qilish muddati")):
        if row.get(key):
            parts.append(f"{label} {row[key]}")
    if row.get("status"):
        parts.append(f"holati: {REGISTRY_STATUS_UZ.get(row['status'], row['status'])}")
    return ", ".join(parts)


def _review_section(a: Analysis) -> str:
    reasons = [no_verdict(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False, default=str))
               for r in a.review_reasons or []]
    if not a.needs_review and not reasons:
        return ""
    items = "".join(f"<li>{_e(r)}</li>" for r in reasons) or "<li>sabab ko'rsatilmagan</li>"
    return f"<section>\n<h2>Inspektor e'tiboriga</h2>\n<ul>{items}</ul>\n</section>\n"


def _summary_section(post: _Post) -> str:
    a = post.analysis
    if not a.summary_uz:
        return ""
    return ("<section>\n<h2>Avtomatik tahlil xulosasi</h2>\n"
            f"<blockquote>{_e(no_verdict(a.summary_uz))}</blockquote>\n</section>\n")


# --- small helpers ----------------------------------------------------------------------------


def no_verdict(text: str | None) -> str | None:
    """Model-written text with "unlicensed" replaced by what a registry check can actually say."""
    return _UNLICENSED.sub(NOT_FOUND_WORDING, text) if text else text


def _chunk(a: Analysis, source_id: str):
    return next((c for c in a.chunks if c.source_id == source_id), None)


def _source_label(source_id: str | None) -> str:
    for prefix, label in _SOURCE_LABELS:
        if source_id and source_id.startswith(prefix):
            return label
    return source_id or "-"


def _kv(rows: list[tuple[str, str]]) -> str:
    """rows: (label, already-escaped HTML value)."""
    return "<table class=\"kv\">" + "".join(f"<tr><th>{_e(k)}</th><td>{v}</td></tr>" for k, v in rows) + "</table>\n"


def _link(url: str | None) -> str:
    """A link only for https URLs; anything else is shown as text."""
    if not url:
        return "-"
    if url.lower().startswith("https://"):
        return f"<a href=\"{_e(url)}\">{_e(url)}</a>"
    return _e(url)


def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _fmt(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if dt else "-"


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if dt else None


def _ensure_newline(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"
