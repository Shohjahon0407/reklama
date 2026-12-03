"""Minimal XLSX reader (zipfile + ElementTree): shared strings and one worksheet, cell values as text.

Enough for the Central Bank registers; formulas are read as their cached values, styles and merged
cells are ignored. Downloads are untrusted, so every archive member is size-checked before reading.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from xml.etree import ElementTree as ET

MAX_MEMBER_BYTES = 50 * 1024 * 1024
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


class XlsxError(ValueError):
    pass


def _read(z: zipfile.ZipFile, name: str) -> bytes:
    try:
        info = z.getinfo(name)
    except KeyError:
        raise XlsxError(f"{name} is missing") from None
    if info.file_size > MAX_MEMBER_BYTES:
        raise XlsxError(f"{name} is too large ({info.file_size} bytes)")
    return z.read(info)


def _shared_strings(z: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    root = ET.fromstring(_read(z, "xl/sharedStrings.xml"))
    out = []
    for si in root.iter(f"{_NS}si"):
        # Rich text keeps its runs in <r><t>; phonetic hints (<rPh>) are not part of the value.
        skip = _phonetic(si)
        out.append("".join(t.text or "" for t in si.iter(f"{_NS}t") if t not in skip))
    return out


def _phonetic(si) -> set:
    return {t for ph in si.iter(f"{_NS}rPh") for t in ph.iter(f"{_NS}t")}


def _sheets(z: zipfile.ZipFile) -> list[tuple[str, str]]:
    """[(sheet name, member path)] in workbook order."""
    wb = ET.fromstring(_read(z, "xl/workbook.xml"))
    rels = ET.fromstring(_read(z, "xl/_rels/workbook.xml.rels"))
    targets = {r.get("Id"): r.get("Target") for r in rels.iter(f"{_PKG_REL_NS}Relationship")}
    out = []
    for sh in wb.iter(f"{_NS}sheet"):
        target = targets.get(sh.get(f"{_REL_NS}id"))
        if not target:
            continue
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("xl", target))
        out.append((sh.get("name") or "", path))
    return out


def _col(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        return -1
    n = 0
    for ch in letters.group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data: bytes, sheet: int = 0) -> tuple[str, list[list[str]]]:
    """(sheet name, rows); rows[i] is spreadsheet row i+1, cells as stripped text ("" when empty)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise XlsxError(f"not an xlsx file: {e}") from e
    with z:
        sheets = _sheets(z)
        if len(sheets) <= sheet:
            raise XlsxError(f"workbook has {len(sheets)} sheet(s)")
        name, path = sheets[sheet]
        shared = _shared_strings(z)
        root = ET.fromstring(_read(z, path))
    rows: dict[int, dict[int, str]] = {}
    for n, row in enumerate(root.iter(f"{_NS}row"), start=1):
        r = int(row.get("r") or n)
        cells: dict[int, str] = {}
        for c in row.iter(f"{_NS}c"):
            col = _col(c.get("r") or "")
            if col < 0:
                col = len(cells)
            cells[col] = _value(c, shared)
        rows[r] = cells
    out: list[list[str]] = []
    for r in range(1, max(rows, default=0) + 1):
        cells = rows.get(r, {})
        out.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
    return name, out


def _value(c, shared: list[str]) -> str:
    t = c.get("t")
    if t == "inlineStr":
        return "".join(x.text or "" for x in c.iter(f"{_NS}t")).strip()
    v = c.find(f"{_NS}v")
    raw = (v.text or "") if v is not None else ""
    if t == "s":
        try:
            return shared[int(raw)].strip()
        except (ValueError, IndexError):
            return ""
    if t == "b":
        return "TRUE" if raw == "1" else "FALSE"
    return raw.strip()
