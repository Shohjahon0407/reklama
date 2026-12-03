from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from yadro.db.models import Extraction


class ExtractionCache:
    def __init__(self, session_factory: sessionmaker):
        self.Session = session_factory

    def get(self, sha: str, kind: str, version: str, frame_index: int = -1) -> Extraction | None:
        with self.Session() as s:
            return s.scalar(select(Extraction).where(
                Extraction.media_sha256 == sha, Extraction.kind == kind, Extraction.frame_index == frame_index,
                Extraction.extractor_version == version, Extraction.status == "ok"))

    def frames(self, sha: str, version: str) -> list[Extraction]:
        with self.Session() as s:
            return list(s.scalars(select(Extraction).where(
                Extraction.media_sha256 == sha, Extraction.kind == "video_frame",
                Extraction.extractor_version == version, Extraction.status == "ok",
            ).order_by(Extraction.frame_index)))

    def save(self, sha: str, kind: str, version: str, frame_index: int = -1, **fields) -> int:
        with self.Session.begin() as s:
            row = s.scalar(select(Extraction).where(
                Extraction.media_sha256 == sha, Extraction.kind == kind, Extraction.frame_index == frame_index,
                Extraction.extractor_version == version))
            if row is None:
                row = Extraction(media_sha256=sha, kind=kind, frame_index=frame_index, extractor_version=version)
                s.add(row)
            for k, v in fields.items():
                setattr(row, k, v)
            s.flush()
            return row.id
