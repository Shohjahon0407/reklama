from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=None)
def prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8").strip()


def prompt_version(*names: str) -> str:
    h = hashlib.sha256()
    for n in names or sorted(p.stem for p in PROMPTS_DIR.glob("*.md")):
        h.update(n.encode())
        h.update(prompt(n).encode())
    return h.hexdigest()[:12]
