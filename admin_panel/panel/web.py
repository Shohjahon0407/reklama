"""Templates: Jinja2 environment (autoescape on), filters, Uzbek labels and safe HTML helpers.

Post text and every other piece of collected content is untrusted. It is rendered through
autoescape; the only HTML built here comes from escape() of the content plus fixed markup, or from
nh3 with a small allow-list for the formatted post view.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlencode

import jinja2
import nh3
from fastapi import Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from panel import timefmt
from panel.labels import DELETED_BADGE, LABELS, LIGHT_TEXT, PRE_V3, label

TEMPLATES_DIR = Path(__file__).parent / "templates"
OPERATOR_COOKIE = "panel_operator"

_ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "s", "del", "a", "br", "blockquote", "code", "pre"}


def clean_html(html: str | None) -> Markup:
    """Telegram's text_html with only formatting kept (no scripts, handlers, styles or custom tags)."""
    if not html:
        return Markup("")
    return Markup(nh3.clean(html, tags=_ALLOWED_TAGS, attributes={"a": {"href"}},
                            url_schemes={"http", "https", "tg"}, link_rel="noopener noreferrer nofollow",
                            set_tag_attribute_values={"a": {"target": "_blank"}}))


def mark_spans(text: str, spans: list[tuple[int, int, str, str]]) -> Markup:
    """Escaped `text` with <mark> around each (start, end, anchor, title) span; overlaps are merged."""
    text = text or ""
    valid = sorted((s, e, a, t) for s, e, a, t in spans if 0 <= s < e <= len(text))
    merged: list[list] = []
    for s, e, a, t in valid:
        if merged and s < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
            merged[-1][2].append(a)
            merged[-1][3].append(t)
        else:
            merged.append([s, e, [a], [t]])
    out, pos = [], 0
    for s, e, anchors, titles in merged:
        out.append(escape(text[pos:s]))
        extra = "".join(f'<a id="{escape(a)}"></a>' for a in anchors[1:])
        out.append(Markup(f'{extra}<mark class="ev" id="{escape(anchors[0])}" title="{escape(" · ".join(titles))}">'))
        out.append(escape(text[s:e]))
        out.append(Markup("</mark>"))
        pos = e
    out.append(escape(text[pos:]))
    return Markup("").join(out)


def evidence_span(text: str, start: int | None, end: int | None, matched: str | None) -> tuple[int, int] | None:
    """The stored span when it still matches the text, otherwise the matched text found anew."""
    text = text or ""
    if start is not None and end is not None and 0 <= start < end <= len(text):
        if not matched or text[start:end] == matched:
            return start, end
    if matched:
        pos = text.find(matched)
        if pos >= 0:
            return pos, pos + len(matched)
    return None


def highlight(analysis) -> tuple[dict[int, tuple[Markup, Markup | None]], set[int]]:
    """Each chunk's text (and image description) with its verified quotes marked.

    Quote offsets belong to the chunk the core matched (chunks.text, or visual_description for
    match_method 'visual'), not to combined_text, which is a normalized rendering.
    Returns ({chunk id: (text, description)}, ids of violations that got a mark).
    """
    by_source = {c.source_id: c for c in analysis.chunks}
    text_spans: dict[str, list] = {}
    visual_spans: dict[str, list] = {}
    placed: set[int] = set()
    for v in analysis.violations:
        chunk = by_source.get(v.matched_source or "")
        if not v.verified_evidence or chunk is None:
            continue
        visual = v.match_method == "visual"
        target = (chunk.visual_description or "") if visual else chunk.text
        span = evidence_span(target, v.match_start, v.match_end, v.matched_text)
        if span:
            (visual_spans if visual else text_spans).setdefault(chunk.source_id, []).append(
                (span[0], span[1], f"v-{v.id}", f"{v.rule_id}: {v.rule_title or ''}"))
            placed.add(v.id)
    rendered = {
        c.id: (mark_spans(c.text, text_spans.get(c.source_id, [])),
               mark_spans(c.visual_description, visual_spans.get(c.source_id, [])) if c.visual_description else None)
        for c in analysis.chunks
    }
    return rendered, placed


# Model-written text of analyses stored before the core scrubbed it may call an advertiser
# "unlicensed". A registry miss is not proof of that, so the panel rewords it as the core's evidence
# summary does (yadro/registries/match.py scrub); post text, quotes and raw JSON stay verbatim.
_UNLICENSED = re.compile(r"\b(?:litsenziyasiz|лицензиясиз)\w*", re.IGNORECASE)


def scrub(text: str | None) -> str | None:
    return _UNLICENSED.sub("litsenziyasi rasmiy ro'yxatda topilmagan", text) if text else text


_SAFE_SCHEMES = {"http", "https", "tg"}


def safe_url(url: str | None) -> str:
    """Links taken from collected content: only http(s) and tg:// may become an href."""
    value = str(url or "").strip()
    scheme = value.split(":", 1)[0].lower() if ":" in value else ""
    return value if scheme in _SAFE_SCHEMES else "#"


def thumb_for(media: list, position: int):
    """The stored cover image the parser saved for the video at `position`."""
    for m in media:
        if m.type == "image" and m.thumb_of_position == position and m.url:
            return m
    return None


# --- filters --------------------------------------------------------------------------------


def num(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.2f}".replace(",", " ")
    return f"{int(value):,}".replace(",", " ")


def usd(value, digits: int = 4) -> str:
    return "—" if value is None else f"${value:,.{digits}f}"


def pct(value) -> str:
    return "—" if value is None else f"{value * 100:.0f}%"


def filesize(value) -> str:
    if value is None:
        return "—"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return str(value)


def pretty_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def query(params, **changes) -> str:
    """Current query string with some parameters replaced (None removes)."""
    items = {k: v for k, v in params.multi_items()} if hasattr(params, "multi_items") else dict(params)
    for k, v in changes.items():
        if v is None or v == "":
            items.pop(k, None)
        else:
            items[k] = v
    return "?" + urlencode(items) if items else "?"


STATIC_ASSETS = ("panel.css", "panel.js")


def asset_v() -> str:
    """Changes with panel.css/panel.js, so a browser never keeps running an old cached copy after an update."""
    static = Path(__file__).parent / "static"
    stamps = []
    for name in STATIC_ASSETS:
        try:
            stamps.append(int((static / name).stat().st_mtime))
        except OSError:
            continue
    return format(max(stamps, default=0), "x")


def make_env() -> jinja2.Environment:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES_DIR), autoescape=True,
                             trim_blocks=True, lstrip_blocks=True, undefined=jinja2.StrictUndefined)
    env.filters.update(
        tk=timefmt.fmt, tks=lambda d: timefmt.fmt(d, seconds=True), hms=timefmt.fmt_time, ago=timefmt.ago,
        dur=timefmt.duration, num=num, usd=usd, pct=pct, filesize=filesize, pretty_json=pretty_json,
        label=label, clean_html=clean_html, safe_url=safe_url, scrub=scrub,
    )
    env.globals.update(query=query, highlight=highlight, thumb_for=thumb_for, asset_v=asset_v, LIGHT_TEXT=LIGHT_TEXT,
                       LABELS=LABELS, DELETED_BADGE=DELETED_BADGE, PRE_V3=PRE_V3)
    env.tests["startswith"] = lambda value, prefix: str(value).startswith(prefix)
    return env


def _context(request: Request) -> dict:
    settings = request.app.state.settings
    return {"settings": settings, "operator": unquote(request.cookies.get(OPERATOR_COOKIE, "")),
            "now": timefmt.utcnow(), "path": request.url.path, "params": request.query_params}


templates = Jinja2Templates(env=make_env(), context_processors=[_context])


def render(request: Request, name: str, status_code: int = 200, **context):
    return templates.TemplateResponse(request, name, context, status_code=status_code)
