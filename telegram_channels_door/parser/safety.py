"""What may never be written to disk.

Gambling and fraud channels hand out installers and archives (APK, EXE, ZIP ...). The collector
never stores such files: documents are recorded as metadata only, and every download is checked
against its URL, its declared type and its first bytes before anything touches the disk.
"""

from __future__ import annotations

import mimetypes
import re
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

BLOCKED_EXTENSIONS = frozenset({
    "apk", "xapk", "apks", "apkm", "aab", "exe", "msi", "bat", "cmd", "com", "scr", "pif", "js", "jse", "vbs", "vbe",
    "wsf", "ps1", "sh", "jar", "dll", "zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz", "zst", "cab", "dmg",
    "iso", "img", "deb", "rpm", "appimage", "ipa",
})
_BLOCKED_MIME = re.compile(
    r"^application/("
    r"vnd\.android\.package-archive|x-msdownload|x-msdos-program|x-dosexec|x-ms-installer|x-msi|"
    r"java-archive|x-java-archive|zip|x-zip[\w.+-]*|x-zip-compressed|x-rar[\w.+-]*|vnd\.rar|x-7z-compressed|"
    r"x-tar|gzip|x-gzip|x-bzip2|x-xz|zstd|vnd\.ms-cab-compressed|x-iso9660-image|x-apple-diskimage|"
    r"x-sh|x-shellscript|javascript|x-javascript|x-debian-package|x-rpm"
    r")$",
    re.IGNORECASE,
)
# Leading bytes of formats that must never be stored.
_DANGEROUS_MAGIC = (
    (b"PK\x03\x04", "zip/apk/jar"),
    (b"PK\x05\x06", "zip (empty)"),
    (b"PK\x07\x08", "zip (spanned)"),
    (b"MZ", "windows executable"),
    (b"Rar!\x1a\x07", "rar"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"\x1f\x8b", "gzip"),
    (b"BZh", "bzip2"),
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x7fELF", "elf executable"),
    (b"\xcf\xfa\xed\xfe", "mach-o executable"),
    (b"\xca\xfe\xba\xbe", "java class / mach-o"),
    (b"MSCF", "cab"),
)


def extension(name_or_url: str | None) -> str:
    if not name_or_url:
        return ""
    path = urlsplit(name_or_url).path if "://" in name_or_url else name_or_url
    return PurePosixPath(unquote(path).strip()).suffix.lstrip(".").lower()


def guess_mime(file_name: str | None) -> str | None:
    if not file_name:
        return None
    ext = extension(file_name)
    if ext == "apk":
        return "application/vnd.android.package-archive"
    return mimetypes.guess_type(f"x.{ext}")[0] if ext else None


def is_blocked_name(name_or_url: str | None) -> bool:
    return extension(name_or_url) in BLOCKED_EXTENSIONS


def is_blocked_mime(mime: str | None) -> bool:
    return bool(mime) and bool(_BLOCKED_MIME.match(mime.split(";")[0].strip()))


def dangerous_magic(head: bytes) -> str | None:
    for magic, label in _DANGEROUS_MAGIC:
        if head.startswith(magic):
            return label
    return None


def matches_expected(head: bytes, expect: str | None) -> bool:
    """True when the first bytes look like the kind of media we asked for."""
    if expect is None:
        return True
    if expect == "image":
        return (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n")
                or head.startswith(b"GIF87a") or head.startswith(b"GIF89a")
                or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"))
    if expect == "video":
        return head[4:8] == b"ftyp" or head.startswith(b"\x1a\x45\xdf\xa3")
    if expect == "audio":
        return head.startswith(b"OggS") or head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    return False


def check_head(head: bytes, expect: str | None) -> str | None:
    """Reason to refuse a download from its first bytes, or None when it may be stored."""
    label = dangerous_magic(head)
    if label:
        return f"refused: content is {label}"
    if not matches_expected(head, expect):
        return f"refused: content does not look like {expect}"
    return None


def parse_size(text: str | None) -> int | None:
    """'44.3 MB' -> bytes."""
    m = re.match(r"^\s*([\d.,]+)\s*(B|KB|MB|GB|TB)\s*$", text or "", re.IGNORECASE)
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    power = ["B", "KB", "MB", "GB", "TB"].index(m.group(2).upper())
    return int(round(value * 1024 ** power))
