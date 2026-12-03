"""Panel settings: where the door and core data live, network address and auth.

Environment variables override the defaults; relative paths are resolved against admin_panel/,
so the panel reads the same files whatever directory it is started from.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

PANEL_ROOT = Path(__file__).resolve().parent.parent
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_DOOR1_DATA_DIR = "../main_yadro/door1_data"
DEFAULT_CORE_DB = "../main_yadro/core_data/core.db"
DEFAULT_KNOWLEDGE_DIR = "../main_yadro/knowledge"
DEFAULT_LOGS_DIR = "logs"
# DATA_ROOT=<folder with door1_data/, core_data/, knowledge/> (a `python -m yadro demo-snapshot` copy):
# the same variable the core reads. The panel then only reads that folder and every action is off.
DATA_ROOT_ENV = "DATA_ROOT"
DATA_PATH_ENVS = ("PANEL_DOOR1_DATA_DIR", "PANEL_CORE_DB", "PANEL_KNOWLEDGE_DIR")

_PATH_FIELDS = {"door1_data_dir", "core_db", "knowledge_dir", "logs_dir", "channels_yaml"}


def resolve_path(value: str | os.PathLike, base: Path = PANEL_ROOT) -> Path:
    p = Path(value).expanduser()
    return (p if p.is_absolute() else base / p).resolve()


@dataclass(frozen=True)
class Settings:
    door1_data_dir: Path
    core_db: Path
    knowledge_dir: Path
    logs_dir: Path
    channels_yaml: Path | None = None  # None: the parser's own config/channels.yaml
    host: str = "127.0.0.1"
    port: int = 8080
    user: str | None = None
    password: str | None = None
    data_root: Path | None = None  # set: a read-only demo snapshot

    @property
    def read_only(self) -> bool:
        return self.data_root is not None

    @property
    def door1_db(self) -> Path:
        return self.door1_data_dir / "door1.db"

    @property
    def media_dir(self) -> Path:
        return self.door1_data_dir / "media"

    @property
    def core_data_dir(self) -> Path:
        return self.core_db.parent

    @property
    def evidence_dir(self) -> Path:
        return self.core_data_dir / "evidence"

    @property
    def digests_dir(self) -> Path:
        return self.core_data_dir / "digests"

    @property
    def reports_dir(self) -> Path:
        return self.core_data_dir / "reports"

    @property
    def eval_dir(self) -> Path:
        return self.knowledge_dir.parent / "eval"  # as the core's settings: main_yadro/eval or DATA_ROOT/eval

    @property
    def demo_created_at(self) -> datetime | None:
        """created_at of the snapshot (snapshot.json), None when unknown or not in DATA_ROOT mode."""
        if self.data_root is None:
            return None
        try:
            raw = json.loads((self.data_root / "snapshot.json").read_text(encoding="utf-8")).get("created_at")
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (OSError, ValueError, AttributeError, TypeError):
            return None

    @property
    def auth_enabled(self) -> bool:
        return bool(self.user) and bool(self.password)

    @property
    def is_local(self) -> bool:
        return self.host in LOCAL_HOSTS

    @property
    def sandbox(self) -> bool:
        return any("sandbox" in p.parts for p in (self.door1_data_dir, self.core_db))

    def exposure_problem(self) -> str | None:
        """Why the panel must not start, or None."""
        if self.data_root is not None and not self.data_root.is_dir():
            return f"DATA_ROOT papkasi topilmadi: {self.data_root}"
        if bool(self.user) != bool(self.password):
            return "PANEL_USER va PANEL_PASSWORD birga berilishi kerak (faqat bittasi berilgan)."
        if self.is_local or self.auth_enabled:
            return None
        return (f"Panel {self.host} manzilida tarmoqqa ochilmoqda, lekin PANEL_USER va PANEL_PASSWORD "
                "berilmagan. Parol bering yoki --host 127.0.0.1 bilan ishga tushiring.")


def load_settings(**overrides) -> Settings:
    env = os.environ
    root = overrides.pop("data_root", None) or env.get(DATA_ROOT_ENV) or None
    values: dict = {
        "door1_data_dir": resolve_path(env.get("PANEL_DOOR1_DATA_DIR") or DEFAULT_DOOR1_DATA_DIR),
        "core_db": resolve_path(env.get("PANEL_CORE_DB") or DEFAULT_CORE_DB),
        "knowledge_dir": resolve_path(env.get("PANEL_KNOWLEDGE_DIR") or DEFAULT_KNOWLEDGE_DIR),
        "logs_dir": resolve_path(env.get("PANEL_LOGS_DIR") or DEFAULT_LOGS_DIR),
        "channels_yaml": resolve_path(env["PANEL_CHANNELS_YAML"]) if env.get("PANEL_CHANNELS_YAML") else None,
        "host": env.get("PANEL_HOST") or "127.0.0.1",
        "port": int(env.get("PANEL_PORT") or 8080),
        "user": env.get("PANEL_USER") or None,
        "password": env.get("PANEL_PASSWORD") or None,
    }
    for key, value in overrides.items():
        if value is None:
            continue
        values[key] = resolve_path(value) if key in _PATH_FIELDS else value
    if root:
        # The snapshot's own layout wins over every data path: a demo must never mix with live files.
        root = Path(root).expanduser().resolve()
        values.update(data_root=root, door1_data_dir=root / "door1_data", core_db=root / "core_data" / "core.db",
                      knowledge_dir=root / "knowledge", channels_yaml=None)
    return Settings(**values)


def ignored_data_paths() -> list[str]:
    """PANEL_* data paths that DATA_ROOT overrides (for a warning at start-up)."""
    if not os.environ.get(DATA_ROOT_ENV):
        return []
    return [v for v in DATA_PATH_ENVS if os.environ.get(v)]
