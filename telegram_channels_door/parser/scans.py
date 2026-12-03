"""Durable on-demand scan requests and progress written by the collector."""

from dataclasses import dataclass, field

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from db.models import ScanCycle, utcnow


class ScanQueue:
    def __init__(self, session_factory):
        self.Session = session_factory

    def request(self) -> tuple[str, bool]:
        # If a concurrent request wins, return its ID. It may also finish before the lookup.
        while True:
            try:
                with self.Session.begin() as db:
                    cycle = ScanCycle(mode="manual", status="queued", request_key="manual")
                    db.add(cycle)
                    db.flush()
                    scan_id = cycle.id
                return scan_id, True
            except IntegrityError:
                with self.Session() as db:
                    scan_id = db.scalar(select(ScanCycle.id).where(ScanCycle.request_key == "manual"))
                if scan_id:
                    return scan_id, False

    def pending(self) -> str | None:
        with self.Session() as db:
            return db.scalar(select(ScanCycle.id).where(
                ScanCycle.request_key == "manual", ScanCycle.status == "queued",
            ))

    def begin(self, scan_id: str, mode: str, total: int) -> bool:
        with self.Session.begin() as db:
            if mode == "manual":
                return bool(db.execute(update(ScanCycle).where(
                    ScanCycle.id == scan_id, ScanCycle.status == "queued",
                ).values(status="running", started_at=utcnow(), total_channels=total)).rowcount)
            db.add(ScanCycle(id=scan_id, mode=mode, status="running", started_at=utcnow(), total_channels=total))
            return True

    def progress(self, scan_id: str, **values) -> None:
        self._update(scan_id, "running", **values)

    def finish(self, scan_id: str, status: str, **values) -> None:
        self._update(scan_id, "running", **values, status=status, request_key=None, active_posts=0,
                     finished_at=utcnow())

    def fail_pending(self, scan_id: str) -> None:
        self._update(scan_id, "queued", status="failed", request_key=None, finished_at=utcnow())

    def _update(self, scan_id: str, expected: str, **values) -> None:
        with self.Session.begin() as db:
            db.execute(update(ScanCycle).where(ScanCycle.id == scan_id, ScanCycle.status == expected).values(**values))

    def interrupt_running(self) -> None:
        """Call only while holding the collector lock, before executing a new cycle."""
        with self.Session.begin() as db:
            db.execute(update(ScanCycle).where(ScanCycle.status == "running").values(
                status="interrupted", request_key=None, active_posts=0, finished_at=utcnow(),
            ))


@dataclass
class ScanProgress:
    queue: ScanQueue
    scan_id: str
    channel: str | None = None
    checked_channels: int = 0
    failed_channels: int = 0
    new_posts: int = 0
    active: set[int] = field(default_factory=set)
    _published: dict = field(default_factory=dict, init=False)

    def values(self) -> dict:
        return {
            "channel": self.channel, "checked_channels": self.checked_channels,
            "failed_channels": self.failed_channels, "new_posts": self.new_posts,
        }

    def publish(self) -> None:
        values = {**self.values(), "active_posts": len(self.active)}
        if self._published != values:
            self.queue.progress(self.scan_id, **values)
            self._published = values
