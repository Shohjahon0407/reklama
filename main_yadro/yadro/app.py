"""Wiring: settings -> core.db, knowledge, provider, gateway, pipeline, queue."""

from __future__ import annotations

import fcntl
import logging
import logging.handlers
import time
from contextlib import contextmanager
from pathlib import Path

from main_yadro.readers import door1
from yadro.config import DoorSettings, Settings, load_settings
from yadro.db.session import make_engine, make_session_factory, upgrade_db
from yadro.knowledge import Knowledge, load_knowledge
from yadro.llm.gateway import LLMGateway
from yadro.pipeline import Pipeline
from yadro.queue import Queue, Runner
from yadro.stt import build_chain

log = logging.getLogger("yadro")


class AlreadyRunning(RuntimeError):
    pass


class MockOnRealData(RuntimeError):
    pass


class ReadOnlyData(RuntimeError):
    """The command would write, but the data root is a read-only snapshot (DATA_ROOT)."""


_OWN_HANDLER = "_yadro_handler"


def setup_logging(settings: Settings) -> None:
    """Console and (outside DATA_ROOT) core_data/logs/yadro.log on the root logger. Called again, it
    removes and closes only the handlers it added itself: handlers installed by others (pytest's log
    capture) keep working."""
    fmt = logging.Formatter("%(asctime)sZ %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S")
    fmt.converter = time.gmtime
    root = logging.getLogger()
    root.setLevel(settings.log_level.upper())
    for h in list(root.handlers):
        if getattr(h, _OWN_HANDLER, False):
            root.removeHandler(h)
            h.close()
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    setattr(console, _OWN_HANDLER, True)
    root.addHandler(console)
    for noisy in ("httpx", "httpcore", "alembic", "google_genai", "google.genai", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if settings.read_only:  # a DATA_ROOT snapshot is never written, not even a log file
        return
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(settings.logs_dir / "yadro.log", maxBytes=10 * 1024 * 1024,
                                              backupCount=10, encoding="utf-8")
    fh.setFormatter(fmt)
    setattr(fh, _OWN_HANDLER, True)
    root.addHandler(fh)


def cli_settings(sandbox: bool = False) -> Settings:
    """Settings for a CLI command; sandbox=True points door data and core.db at core_data/sandbox/."""
    settings = load_settings()
    if sandbox:
        if not (settings.core_data_dir / "sandbox" / "door1_data" / "door1.db").exists():
            raise SystemExit("no sandbox yet: run `python -m yadro sandbox` first")
        settings = sandbox_settings(settings)
    return settings


def sandbox_settings(settings: Settings) -> Settings:
    """Same settings, but door data and core.db under core_data/sandbox/ (see `yadro sandbox`)."""
    base = settings.core_data_dir / "sandbox"
    return settings.model_copy(update={
        "core_db_url": f"sqlite:///{base / 'core.db'}",
        "doors": {**settings.doors, "telegram": DoorSettings(data_dir=base / "door1_data")},
    })


def is_real_door_data(settings: Settings) -> bool:
    d = settings.door("telegram")
    if d.database_url:
        return True
    data_dir = (d.data_dir or door1._data_dir(None)).resolve()
    return not str(data_dir).startswith(str((settings.core_data_dir / "sandbox").resolve()))


@contextmanager
def single_instance(settings: Settings, gate: str = "telegram"):
    """One runner per door queue. Telegram keeps the original lock file name, so a daemon started before
    gates had their own locks still excludes a new telegram run; core.db itself is WAL with a busy timeout."""
    if settings.read_only:
        raise ReadOnlyData(f"{settings.core_data_dir} is a read-only snapshot (DATA_ROOT); nothing is analysed here")
    path = settings.core_data_dir / (".yadro.lock" if gate == "telegram" else f".yadro-{gate}.lock")
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another yadro process holds {path}") from None
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


class App:
    def __init__(self, settings: Settings, provider: str | None = None, allow_mock: bool = False,
                 knowledge: Knowledge | None = None, stt_chain: list | None = None, registries: dict | None = None):
        self.settings = settings
        settings.ensure_dirs()
        if not settings.read_only:
            upgrade_db(settings.db_url)
        self.engine = make_engine(settings.db_url)
        self.Session = make_session_factory(self.engine)
        self.provider_name = provider or settings.llm.provider
        if self.provider_name == "mock" and is_real_door_data(settings) and not allow_mock:
            raise MockOnRealData("the mock provider would write fake analyses for real items; "
                                 "use --sandbox, or --allow-mock if you really mean it")
        self._knowledge = knowledge
        self._stt_chain = stt_chain
        self._registries = registries
        self._provider = None
        self._gateway = None
        self._pipeline = None

    @property
    def knowledge(self) -> Knowledge:
        if self._knowledge is None:
            self._knowledge = load_knowledge(self.settings.knowledge_dir)
        return self._knowledge

    @property
    def provider(self):
        if self._provider is None:
            if self.provider_name == "mock":
                from yadro.llm.mock import MockProvider

                self._provider = MockProvider()
            elif self.provider_name == "gemini":
                from yadro.llm.gemini_provider import GeminiProvider

                self._provider = GeminiProvider()
            else:
                raise ValueError(f"unknown LLM provider {self.provider_name!r}")
        return self._provider

    @property
    def gateway(self) -> LLMGateway:
        if self._gateway is None:
            self._gateway = LLMGateway(self.settings, self.provider, self.Session)
        return self._gateway

    @property
    def stt_chain(self) -> list:
        if self._stt_chain is None:
            if self.provider_name == "mock":
                from yadro.stt.mock import MockSTT

                self._stt_chain = [MockSTT()]
            else:
                self._stt_chain = build_chain(self.settings, gemini_clients=self.provider.clients)
        return self._stt_chain

    @property
    def pipeline(self) -> Pipeline:
        if self._pipeline is None:
            self._pipeline = Pipeline(self.settings, self.knowledge, self.gateway, self.stt_chain, self.Session,
                                      self._registries)
        return self._pipeline

    def queue(self, gate: str = "telegram") -> Queue:
        return Queue(self.settings, self.Session, gate, knowledge=lambda: self.knowledge)

    def runner(self, gate: str = "telegram", max_cost_usd: float | None = None) -> Runner:
        return Runner(self.settings, self.queue(gate), self.pipeline, max_cost_usd=max_cost_usd)

    def close(self) -> None:
        self.engine.dispose()


def make_sandbox(settings: Settings, fresh: bool = False) -> Path:
    """Copies door1.db (sqlite backup API, safe while the parser writes) into core_data/sandbox/
    and links the media folder, so test runs never touch the real queue."""
    import sqlite3

    real = door1._data_dir(settings.door("telegram").data_dir)
    target = settings.core_data_dir / "sandbox" / "door1_data"
    target.mkdir(parents=True, exist_ok=True)
    db = target / "door1.db"
    if fresh or not db.exists():
        if db.exists():
            db.unlink()
        src = sqlite3.connect(f"file:{real / 'door1.db'}?mode=ro", uri=True)
        dst = sqlite3.connect(db)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        core = settings.core_data_dir / "sandbox" / "core.db"
        for suffix in ("", "-wal", "-shm"):
            Path(str(core) + suffix).unlink(missing_ok=True)
    link = target / "media"
    if not link.exists():
        link.symlink_to((real / "media").resolve(), target_is_directory=True)
    return target
