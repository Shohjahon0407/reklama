"""Downloads law texts from lex.uz verbatim (knowledge/sources/manifest.yaml).

lex.uz markup (checked 2026-12-01): the document body is a sequence of <div id="-NNN"> elements whose
parent's class says what they are: CLAUSE_DEFAULT = article heading ("46-modda. Title"), ACT_TEXT =
paragraph, CHANGES_ORIGINS / COMMENT = editorial notes ("(... tahririda ...)"), TEXT_HEADER_* = chapter
heading. The left sidebar repeats the headings as links, which is why only div[id] in the body count.
Resolutions (PQ) have numbered points ("2. ...") instead of articles.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import yaml
from selectolax.lexbor import LexborHTMLParser

from yadro.config import Settings

log = logging.getLogger(__name__)
UA = "Mozilla/5.0 (X11; Linux x86_64) yadro-lexfetch/0.1"
TODO = "TODO: lex.uz dan qo'yilsin"
_ARTICLE = re.compile(r"^(\d+)-modda\.?\s*(.*)$")
_POINT = re.compile(r"^(\d+)\.\s")
_NOTE_CLASSES = {"CHANGES_ORIGINS", "COMMENT"}
_END_CLASSES_PREFIX = ("TEXT_HEADER", "SIGNATURE", "ACT_TITLE")


@dataclass
class Element:
    id: str
    kind: str  # parent class
    text: str


def elements(html: str) -> list[Element]:
    tree = LexborHTMLParser(html)
    main = tree.css_first("#doc_main") or tree.body
    out = []
    for node in main.css("div[id]"):
        el_id = node.attributes.get("id") or ""
        if not re.fullmatch(r"-?\d+", el_id):
            continue
        parent = node.parent
        kind = ((parent.attributes.get("class") or "").split() or [""])[0] if parent is not None else ""
        text = re.sub(r"[ \t ]+", " ", node.text(deep=True, separator="", strip=False)).strip()
        out.append(Element(el_id, kind, text))
    return out


@dataclass
class Section:
    number: str
    title: str
    anchor: str
    paragraphs: list[str]
    notes: list[str]


def articles(els: list[Element]) -> dict[str, Section]:
    found: dict[str, Section] = {}
    current: Section | None = None
    for el in els:
        m = _ARTICLE.match(el.text) if el.kind == "CLAUSE_DEFAULT" else None
        if m:
            current = Section(m.group(1), m.group(2).strip(), el.id, [], [])
            found.setdefault(current.number, current)  # first occurrence is the law itself
            if found[current.number] is not current:
                current = None
            continue
        if current is None:
            continue
        if el.kind.startswith(_END_CLASSES_PREFIX) or el.kind == "CLAUSE_DEFAULT":
            current = None
        elif el.kind in _NOTE_CLASSES:
            if el.text:
                current.notes.append(el.text)
        elif el.text:
            current.paragraphs.append(el.text)
    return found


def points(els: list[Element]) -> dict[str, Section]:
    """Numbered points of a resolution; only the first series (an annex restarts numbering)."""
    found: dict[str, Section] = {}
    current: Section | None = None
    last = 0
    for el in els:
        m = _POINT.match(el.text) if el.kind == "ACT_TEXT" else None
        if m and int(m.group(1)) == last + 1:
            last = int(m.group(1))
            current = Section(m.group(1), "", el.id, [el.text], [])
            found[current.number] = current
            continue
        if m and int(m.group(1)) <= last:
            break  # numbering restarted: an annex begins
        if current is None:
            continue
        if el.kind.startswith(_END_CLASSES_PREFIX):
            current = None
        elif el.kind in _NOTE_CLASSES:
            if el.text:
                current.notes.append(el.text)
        elif el.text:
            current.paragraphs.append(el.text)
    return found


def _download(url: str, cache: Path) -> str:
    cache.parent.mkdir(parents=True, exist_ok=True)
    r = httpx.get(url, headers={"User-Agent": UA, "Accept-Language": "uz,ru;q=0.5"}, timeout=60,
                  follow_redirects=True)
    r.raise_for_status()
    cache.write_bytes(r.content)
    return r.text


def fetch_all(settings: Settings, force: bool = False) -> int:
    root = settings.knowledge_dir / "sources"
    manifest = yaml.safe_load((root / "manifest.yaml").read_text(encoding="utf-8"))
    todo: list[str] = []
    today = date.today().isoformat()
    for doc in manifest["documents"]:
        key, url = doc["key"], doc["url"]
        out_dir = root / key
        out_dir.mkdir(parents=True, exist_ok=True)
        html = None
        try:
            html = _download(url, settings.lex_cache_dir / f"{key}.html")
        except httpx.HTTPError as e:
            log.error("%s: cannot download %s: %s", key, url, e)
        html_sha = hashlib.sha256(html.encode()).hexdigest() if html else None
        els = elements(html) if html else []
        if "points" in doc:
            sections, wanted, prefix = points(els), [str(p) for p in doc["points"]], "band"
        else:
            sections, wanted, prefix = articles(els), [str(a) for a in doc.get("articles", [])], "modda"
        if html:
            index = [{"number": s.number, "title": s.title, "anchor": s.anchor} for s in sections.values()]
            (out_dir / "_index.yaml").write_text(yaml.safe_dump({"document": doc["title"], "url": url,
                                                                 "checked_at": today, "sections": index},
                                                                allow_unicode=True, sort_keys=False), encoding="utf-8")
        for number in wanted:
            path = out_dir / f"{prefix}_{int(number):03d}.yaml"
            if path.exists() and not force:
                existing = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if existing.get("verified"):
                    log.info("%s: verified, kept", path.relative_to(root))
                    continue
            sec = sections.get(number)
            if sec is None or not sec.paragraphs:
                todo.append(f"{key} {prefix} {number}")
                data = {"document": doc["title"], "article": number if prefix == "modda" else f"{number}-band",
                        "title": None, "url": url, "edition_checked_at": today, "text": TODO, "verified": False}
            else:
                text = "\n".join(sec.paragraphs)
                data = {
                    "document": doc["title"],
                    "article": number if prefix == "modda" else f"{number}-band",
                    "title": sec.title or None,
                    "url": f"{url}#{sec.anchor}",
                    "edition_checked_at": today,
                    "text": text,
                    "verified": False,
                    "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "html_sha256": html_sha,
                    "fetched_from": url,
                    "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "edition_notes": sec.notes,
                }
            path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=1000), encoding="utf-8")
            print(f"{'TODO' if data['text'] == TODO else 'ok  '} {path.relative_to(root)}"
                  f"  {data.get('title') or ''}  ({len(data['text'])} chars)")
    if todo:
        print("\nNot fetched (fill in from lex.uz by hand):\n  " + "\n  ".join(todo))
    return 0
