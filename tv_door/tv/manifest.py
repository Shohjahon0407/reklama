"""Manifest inspection before anything is recorded: DRM check and the rendition choice.

Warning: any sign of content protection stops recording (ContentProtection, a license/Widevine/PlayReady/
FairPlay reference, an encrypted HLS key). Protection is never worked around; the window is marked
drm_blocked and a person decides.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

_PROTECTION_PATTERNS = [
    (re.compile(r"<(?:[\w.-]+:)?ContentProtection\b", re.I), "ContentProtection"),
    (re.compile(r"widevine|edef8ba9-79d6-4ace-a3c8-27dcd51d21ed", re.I), "widevine"),
    (re.compile(r"playready|9a04f079-9840-4286-ab92-e65be0885f95", re.I), "playready"),
    (re.compile(r"fairplay|com\.apple\.streamingkeydelivery", re.I), "fairplay"),
    (re.compile(r"cenc:default_KID|urn:mpeg:dash:mp4protection", re.I), "cenc"),
    (re.compile(r"license", re.I), "license"),
]
_HLS_KEY = re.compile(r"#EXT-X-(?:SESSION-)?KEY:([^\n]*)", re.I)


@dataclass
class Rendition:
    kind: str  # video, audio
    index: int  # order among renditions of the same kind (ffmpeg stream order: 0:v:<index>, 0:a:<index>)
    rep_id: str | None
    bandwidth: int | None
    width: int | None = None
    height: int | None = None
    lang: str | None = None
    codecs: str | None = None


@dataclass
class ManifestInfo:
    format: str  # dash, hls, unknown
    type: str | None  # static, dynamic (DASH)
    protection: list[str] = field(default_factory=list)
    videos: list[Rendition] = field(default_factory=list)
    audios: list[Rendition] = field(default_factory=list)
    duration_sec: float | None = None
    time_shift_buffer_sec: float | None = None

    @property
    def protected(self) -> bool:
        return bool(self.protection)

    def summary(self) -> dict:
        return {"format": self.format, "type": self.type, "protection": self.protection,
                "videos": [(v.width, v.height, v.bandwidth) for v in self.videos],
                "audios": [(a.lang, a.bandwidth) for a in self.audios],
                "duration_sec": self.duration_sec, "time_shift_buffer_sec": self.time_shift_buffer_sec}


def protection_markers(text: str) -> list[str]:
    found = [name for rx, name in _PROTECTION_PATTERNS if rx.search(text)]
    for m in _HLS_KEY.finditer(text):
        if not re.search(r"METHOD=NONE", m.group(1), re.I):
            found.append("hls-key")
    return sorted(set(found))


def iso_duration(value: str | None) -> float | None:
    if not value:
        return None
    m = re.fullmatch(r"P(?:(\d+(?:\.\d+)?)D)?(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?",
                     value.strip())
    if not m:
        return None
    d, h, mi, s = (float(x) if x else 0.0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def inspect(text: str) -> ManifestInfo:
    # Warning: protection is decided on the raw text first, so a manifest that fails to parse can never
    # slip past the DRM check.
    protection = protection_markers(text)
    head = text.lstrip()[:200]
    if head.startswith("#EXTM3U"):
        return _inspect_hls(text)
    if "<MPD" not in text[:2000]:
        return ManifestInfo(format="unknown", type=None, protection=protection)
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return ManifestInfo(format="dash", type=None, protection=protection)
    info = ManifestInfo(format="dash", type=root.get("type", "static"), protection=protection,
                        duration_sec=iso_duration(root.get("mediaPresentationDuration")),
                        time_shift_buffer_sec=iso_duration(root.get("timeShiftBufferDepth")))
    period = next((c for c in root if _local(c.tag) == "Period"), None)
    if period is None:
        return info
    for aset in (c for c in period if _local(c.tag) == "AdaptationSet"):
        a_mime = aset.get("mimeType") or ""
        a_type = aset.get("contentType") or a_mime.split("/")[0]
        for rep in (c for c in aset if _local(c.tag) == "Representation"):
            mime = rep.get("mimeType") or a_mime
            kind = (rep.get("contentType") or a_type or mime.split("/")[0]).lower()
            if kind not in ("video", "audio"):
                continue
            bucket = info.videos if kind == "video" else info.audios
            bucket.append(Rendition(kind=kind, index=len(bucket), rep_id=rep.get("id"),
                                    bandwidth=_int(rep.get("bandwidth")),
                                    width=_int(rep.get("width") or aset.get("width")),
                                    height=_int(rep.get("height") or aset.get("height")),
                                    lang=rep.get("lang") or aset.get("lang"),
                                    codecs=rep.get("codecs") or aset.get("codecs")))
    return info


def _inspect_hls(text: str) -> ManifestInfo:
    info = ManifestInfo(format="hls", type=None, protection=protection_markers(text))
    for m in re.finditer(r"#EXT-X-STREAM-INF:([^\n]*)", text):
        attrs = m.group(1)
        bw = re.search(r"BANDWIDTH=(\d+)", attrs)
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", attrs)
        info.videos.append(Rendition(kind="video", index=len(info.videos), rep_id=None,
                                     bandwidth=int(bw.group(1)) if bw else None,
                                     width=int(res.group(1)) if res else None,
                                     height=int(res.group(2)) if res else None))
    for m in re.finditer(r"#EXT-X-MEDIA:([^\n]*TYPE=AUDIO[^\n]*)", text):
        lang = re.search(r'LANGUAGE="([^"]+)"', m.group(1))
        info.audios.append(Rendition(kind="audio", index=len(info.audios), rep_id=None, bandwidth=None,
                                     lang=lang.group(1) if lang else None))
    return info


def choose(info: ManifestInfo, max_height: int, langs: list[str]) -> tuple[Rendition | None, Rendition | None]:
    """Lowest-bandwidth video not above max_height (the lowest overall if none fits); audio in the first
    preferred language, else the first audio."""
    video = None
    if info.videos:
        fit = [v for v in info.videos if v.height is None or v.height <= max_height] or info.videos
        video = min(fit, key=lambda v: (v.bandwidth or 0, v.height or 0))
    audio = None
    if info.audios:
        prefs = [x.lower() for x in langs]

        def rank(a: Rendition):
            lang = (a.lang or "").lower()
            return (prefs.index(lang) if lang in prefs else len(prefs), a.index)

        audio = min(info.audios, key=rank)
    return video, audio
