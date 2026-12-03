from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from selectolax.lexbor import LexborHTMLParser, LexborNode

from parser import selectors as S
from parser.safety import guess_mime, parse_size
from parser.textutil import (
    clean_inline,
    html_to_text,
    parse_count,
    parse_duration,
    style_px,
    style_url,
)

_SINGLE_ID_RE = re.compile(r"/(\d+)\?single")


@dataclass
class ParsedMedia:
    type: str  # image, video, document
    kind: str  # photo, video, round_video, video_thumb, link_preview_image, sticker, document, voice
    position: int
    url: str | None  # downloadable URL, None when Telegram does not serve the file in the preview
    page_url: str | None = None
    width: int | None = None
    height: int | None = None
    duration_sec: int | None = None
    unavailable_reason: str | None = None  # e.g. "Media is too big"
    meta: dict = field(default_factory=dict)

    def fingerprint_hint(self) -> str:
        """Stable description for media we could not download (the CDN URL carries a token)."""
        return f"{self.type}:{self.kind}:{self.duration_sec or ''}:{self.width or ''}x{self.height or ''}"


@dataclass
class ParsedPost:
    channel: str  # lowercase username
    data_post: str  # as Telegram wrote it, e.g. "Daryo/139745"
    post_id: int
    url: str
    text: str
    text_html: str | None
    posted_at: datetime | None
    views: int | None
    views_raw: str | None
    author_signature: str | None
    forwarded_from: str | None
    forwarded_from_url: str | None
    tg_edited: bool
    group_ids: list[int]
    media: list[ParsedMedia]
    link_preview: dict | None
    buttons: list[dict]
    reply_to: dict | None
    poll: dict | None
    unsupported: list[str]
    block_html: str

    @property
    def external_ref(self) -> str:
        return f"{self.channel}/{self.post_id}"

    @property
    def max_id(self) -> int:
        return max([self.post_id, *self.group_ids])


@dataclass
class ParsedChannel:
    username: str | None
    title: str | None
    subscribers: int | None
    subscribers_raw: str | None
    description: str | None
    counters: dict[str, str]
    avatar_url: str | None = None


@dataclass
class ParsedPage:
    channel: ParsedChannel
    posts: list[ParsedPost]
    before: int | None  # value for the next ?before=, None when there is nothing older

    @property
    def min_id(self) -> int | None:
        return min((p.post_id for p in self.posts), default=None)


def parse_channel_page(html: str) -> ParsedPage:
    tree = LexborHTMLParser(html)
    channel = _parse_channel_info(tree)
    posts: list[ParsedPost] = []
    for node in tree.css(S.MESSAGE):
        if S.SERVICE_MESSAGE_CLASS in (node.attributes.get("class") or ""):
            continue
        posts.append(parse_message(node))
    more = tree.css_first(S.MORE_BEFORE)
    before = _int(more.attributes.get("data-before")) if more is not None else None
    return ParsedPage(channel=channel, posts=posts, before=before)


def _parse_channel_info(tree: LexborHTMLParser) -> ParsedChannel:
    counters: dict[str, str] = {}
    for c in tree.css(S.CHANNEL_COUNTER):
        value, ctype = c.css_first(S.COUNTER_VALUE), c.css_first(S.COUNTER_TYPE)
        if value is not None and ctype is not None:
            counters[ctype.text(strip=True)] = value.text(strip=True)
    subs_raw = counters.get("subscribers") or counters.get("subscriber")
    username = clean_inline(tree.css_first(S.CHANNEL_USERNAME))
    avatar = tree.css_first(".tgme_page_photo_image img")
    return ParsedChannel(
        username=username.lstrip("@").lower() if username else None,
        title=clean_inline(tree.css_first(S.CHANNEL_TITLE)),
        subscribers=parse_count(subs_raw),
        subscribers_raw=subs_raw,
        description=html_to_text(tree.css_first(S.CHANNEL_DESCRIPTION)) or None,
        counters=counters,
        avatar_url=avatar.attributes.get("src") if avatar is not None else None,
    )


def parse_message(msg: LexborNode) -> ParsedPost:
    data_post = msg.attributes["data-post"]
    channel_raw, _, id_raw = data_post.rpartition("/")
    post_id = int(id_raw)

    text_node = _own_first(msg, S.TEXT)
    text_html = text_node.inner_html if text_node is not None else None

    time_node = msg.css_first(S.DATE_TIME)
    posted_at = _parse_dt(time_node.attributes.get("datetime")) if time_node is not None else None

    views_node = msg.css_first(S.VIEWS)
    views_raw = views_node.text(strip=True) if views_node is not None else None

    signature = clean_inline(msg.css_first(S.AUTHOR_SIGNATURE))
    meta_node = msg.css_first(S.META)
    meta_text = html_to_text(meta_node) if meta_node is not None else ""
    if signature:
        meta_text = meta_text.replace(signature, "", 1)
    tg_edited = "edited" in meta_text.lower()

    fwd_node = _own_first(msg, S.FORWARDED_FROM_NAME)
    forwarded_from = clean_inline(fwd_node)
    forwarded_from_url = fwd_node.attributes.get("href") if fwd_node is not None else None

    media = _parse_media(msg)
    group_ids = sorted(
        {int(m.group(1)) for md in media if md.page_url and (m := _SINGLE_ID_RE.search(md.page_url))}
    )
    link_preview = _parse_link_preview(msg, start_position=len(media), media=media)

    return ParsedPost(
        channel=channel_raw.lower(),
        data_post=data_post,
        post_id=post_id,
        url=f"https://t.me/{data_post}",
        text=html_to_text(text_node),
        text_html=text_html,
        posted_at=posted_at,
        views=parse_count(views_raw),
        views_raw=views_raw,
        author_signature=signature,
        forwarded_from=forwarded_from,
        forwarded_from_url=forwarded_from_url,
        tg_edited=tg_edited,
        group_ids=group_ids,
        media=media,
        link_preview=link_preview,
        buttons=_parse_buttons(msg),
        reply_to=_parse_reply(msg),
        poll=_parse_poll(msg),
        unsupported=_unsupported_labels(msg),
        block_html=msg.html or "",
    )


def _parse_media(msg: LexborNode) -> list[ParsedMedia]:
    out: list[ParsedMedia] = []
    for node in msg.css(S.MEDIA_ANY):
        if _is_foreign(node, msg):
            continue
        classes = set((node.attributes.get("class") or "").split())
        href = node.attributes.get("href")
        pos = len(out)
        if S.PHOTO in classes:
            url = style_url(node.attributes.get("style"))
            out.append(ParsedMedia("image", "photo", pos, url, page_url=href,
                                   unavailable_reason=None if url else "no image url"))
        elif S.VIDEO in classes or S.ROUND_VIDEO in classes:
            out.extend(_parse_video(node, pos, round_video=S.ROUND_VIDEO in classes))
        elif S.DOCUMENT in classes:
            title = node.css_first(S.DOCUMENT_TITLE)
            # Kept exactly as shown ("KUPON100.   .apk"): the file name itself is evidence.
            file_name = (title.text() or "").strip() if title is not None else None
            size_text = clean_inline(node.css_first(S.DOCUMENT_EXTRA))
            out.append(ParsedMedia(
                "document", "document", pos, None, page_url=href,
                unavailable_reason="documents are never downloaded",
                meta={"file_name": file_name or None, "size_text": size_text,
                      "size_bytes": parse_size(size_text), "mime": guess_mime(file_name)},
            ))
        elif S.VOICE in classes:
            src = node.attributes.get("src")
            dur = msg.css_first(S.VOICE_DURATION)
            out.append(ParsedMedia(
                "document", "voice", pos, src,
                duration_sec=parse_duration(dur.text(strip=True)) if dur is not None else None,
                unavailable_reason=None if src else "no voice url",
            ))
        elif S.STICKER in classes:
            # The style holds an inline SVG placeholder; the real sticker image is in data-webp.
            url = node.attributes.get("data-webp") or style_url(node.attributes.get("style"))
            out.append(ParsedMedia("image", "sticker", pos, url,
                                   unavailable_reason=None if url else "no sticker url"))
    return out


def _parse_video(node: LexborNode, pos: int, round_video: bool) -> list[ParsedMedia]:
    kind = "round_video" if round_video else "video"
    video = node.css_first(S.VIDEO_SRC)
    src = video.attributes.get("src") if video is not None else None
    dur = node.css_first(S.VIDEO_DURATION)
    wrap = node.css_first(S.VIDEO_WRAP)
    width = height = None
    if wrap is not None:
        style = wrap.attributes.get("style")
        w, pt = style_px(style, "width"), style_px(style, "padding-top")
        if w:
            width = int(w)
            if pt:
                height = int(round(w * pt / 100))
    label = node.css_first(S.NOT_SUPPORTED_LABEL)
    item = ParsedMedia(
        "video", kind, pos, src,
        page_url=node.attributes.get("href"),
        width=width, height=height,
        duration_sec=parse_duration(dur.text(strip=True)) if dur is not None else None,
        unavailable_reason=None if src else (label.text(strip=True) if label is not None else "no video url"),
    )
    thumb = node.css_first(S.VIDEO_THUMB)
    thumb_url = style_url(thumb.attributes.get("style")) if thumb is not None else None
    if not thumb_url:
        return [item]
    # The cover is stored right away for every video: videos are downloaded later (or never, when
    # Telegram does not serve them), and the cover is the visual evidence until then.
    return [item, ParsedMedia("image", "video_thumb", pos + 1, thumb_url, page_url=item.page_url,
                              meta={"thumb_of_position": pos})]


def _parse_link_preview(msg: LexborNode, start_position: int, media: list[ParsedMedia]) -> dict | None:
    lp = msg.css_first(S.LINK_PREVIEW)
    if lp is None:
        return None
    img = lp.css_first(S.LINK_PREVIEW_IMAGE)
    img_url = style_url(img.attributes.get("style")) if img is not None else None
    if img_url:
        media.append(ParsedMedia("image", "link_preview_image", start_position, img_url,
                                 page_url=lp.attributes.get("href")))
    return {
        "url": lp.attributes.get("href"),
        "site_name": clean_inline(lp.css_first(S.LINK_PREVIEW_SITE)),
        "title": clean_inline(lp.css_first(S.LINK_PREVIEW_TITLE)),
        "description": html_to_text(lp.css_first(S.LINK_PREVIEW_DESCRIPTION)) or None,
    }


def _parse_buttons(msg: LexborNode) -> list[dict]:
    buttons = []
    for b in msg.css(S.INLINE_BUTTON):
        text_node = b.css_first(S.INLINE_BUTTON_TEXT)
        buttons.append({
            "text": clean_inline(text_node if text_node is not None else b),
            "url": b.attributes.get("href"),
        })
    return buttons


def _parse_reply(msg: LexborNode) -> dict | None:
    r = msg.css_first(S.REPLY)
    if r is None:
        return None
    text = r.css_first(S.REPLY_TEXT)
    return {
        "url": r.attributes.get("href"),
        "author": clean_inline(r.css_first(S.REPLY_AUTHOR)),
        "text": html_to_text(text) or None,
    }


def _parse_poll(msg: LexborNode) -> dict | None:
    p = msg.css_first(S.POLL)
    if p is None:
        return None
    options = []
    for o in p.css(S.POLL_OPTION):
        options.append({
            "text": clean_inline(o.css_first(S.POLL_OPTION_TEXT)),
            "percent": clean_inline(o.css_first(S.POLL_OPTION_PERCENT)),
        })
    return {
        "question": clean_inline(p.css_first(S.POLL_QUESTION)),
        "type": clean_inline(p.css_first(S.POLL_TYPE)),
        "options": options,
    }


def _unsupported_labels(msg: LexborNode) -> list[str]:
    """Labels of content the web preview cannot show at all (e.g. a post made only of a story).

    Fallback labels Telegram renders for old browsers next to content it did serve are skipped;
    media-level reasons are kept on the media item instead.
    """
    labels = []
    for n in msg.css(S.NOT_SUPPORTED_LABEL):
        if _is_foreign(n, msg) or _has_ancestor(n, msg, S.NOT_SUPPORTED_SKIP_CONTAINERS):
            continue
        t = n.text(strip=True)
        if t and t not in labels:
            labels.append(t)
    return labels


def _own_first(msg: LexborNode, selector: str) -> LexborNode | None:
    for n in msg.css(selector):
        if not _is_foreign(n, msg):
            return n
    return None


def _is_foreign(node: LexborNode, stop: LexborNode) -> bool:
    return _has_ancestor(node, stop, S.FOREIGN_CONTAINERS)


def _has_ancestor(node: LexborNode, stop: LexborNode, class_names: tuple[str, ...]) -> bool:
    cur = node
    while cur is not None and cur.mem_id != stop.mem_id:
        classes = (cur.attributes.get("class") or "").split() if cur.tag != "-text" else []
        if any(c in classes for c in class_names):
            return True
        cur = cur.parent
    return False


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


@dataclass
class ChannelLanding:
    kind: str  # channel, group, user, missing
    title: str | None
    extra: str | None
    subscribers: int | None


def parse_landing_page(html: str) -> ChannelLanding:
    """t.me/<username>: tells a channel with the web preview turned off apart from a missing name."""
    tree = LexborHTMLParser(html)
    title = clean_inline(tree.css_first(S.INFO_TITLE))
    extra = clean_inline(tree.css_first(S.INFO_EXTRA))
    action = clean_inline(tree.css_first(S.INFO_ACTION)) or ""
    if not title:
        return ChannelLanding("missing", None, extra, None)
    extra_l = (extra or "").lower()
    if "subscriber" in extra_l:
        return ChannelLanding("channel", title, extra, parse_count(extra))
    if "member" in extra_l or "group" in action.lower():
        return ChannelLanding("group", title, extra, None)
    return ChannelLanding("user", title, extra, None)
