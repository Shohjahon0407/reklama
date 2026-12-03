"""Word-level diff between two versions of a post text."""

from __future__ import annotations

import difflib
import re

from panel.schemas import DiffPart

_TOKEN = re.compile(r"\s+|[^\s]+")
MAX_TOKENS = 20000


def word_diff(old: str, new: str) -> list[DiffPart]:
    a, b = _TOKEN.findall(old or ""), _TOKEN.findall(new or "")
    if len(a) + len(b) > MAX_TOKENS:  # very long texts: compare line by line instead
        a, b = (old or "").splitlines(keepends=True), (new or "").splitlines(keepends=True)
    parts: list[DiffPart] = []

    def add(op: str, tokens: list[str]) -> None:
        text = "".join(tokens)
        if not text:
            return
        if parts and parts[-1].op == op:
            parts[-1] = DiffPart(op=op, text=parts[-1].text + text)
        else:
            parts.append(DiffPart(op=op, text=text))

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            add("equal", a[i1:i2])
        else:
            add("delete", a[i1:i2])
            add("insert", b[j1:j2])
    return parts
