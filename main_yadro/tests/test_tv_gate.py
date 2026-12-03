"""The TV gate end to end through the real queue and pipeline (mock LLM): door2.db -> analysis."""

from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from main_yadro.readers import door2
from yadro.app import App
from yadro.config import load_settings
from yadro.db.models import Analysis
from yadro.pipeline import post_meta_text
from yadro_testkit import write_knowledge

tvdb_models = pytest.importorskip("tvdb.models")
tvdb_session = pytest.importorskip("tvdb.session")

AIRED = datetime(2026, 12, 2, 16, 14, tzinfo=timezone.utc)
META = {"creative_id": 7, "duration_sec": 3.0, "seen_once": False, "airings_count": 5, "channels_count": 2,
        "channels": [{"slug": "zortv", "title": "ZO'R TV HD", "airings": 3},
                     {"slug": "sevimli", "title": "Sevimli TV HD", "airings": 2}],
        "airings": [{"channel": "zortv", "start_local": "2026-12-02 21:14:00", "programme": "Kinofilm:"},
                    {"channel": "sevimli", "start_local": "2026-12-02 22:01:10", "programme": "Serial"}]}


def make_door2(root: Path, clip: bytes) -> str:
    m = tvdb_models
    url = f"sqlite:///{root / 'door2.db'}"
    root.mkdir(parents=True, exist_ok=True)
    tvdb_session.upgrade_db(url)
    Session = tvdb_session.make_session_factory(tvdb_session.make_engine(url))
    (root / "clips").mkdir()
    (root / "clips" / "7.mp4").write_bytes(clip)
    with Session.begin() as s:
        src = m.Source(platform="itv", username="zortv", title="ZO'R TV HD", external_id=74, tier="high")
        s.add(src)
        s.flush()
        item = m.Item(gate="tv", source_id=src.id, external_ref="creative:7", text="", posted_at=AIRED,
                      content_hash="h", raw_meta=META)
        s.add(item)
        s.flush()
        s.add(m.Media(item_id=item.id, type="video", local_path="clips/7.mp4", sha256="s" * 64, mime="video/mp4",
                      duration_sec=3, status="stored", meta={"kind": "tv_spot"}))
        s.add(m.Snapshot(item_id=item.id, version=1, content_hash="h", state={}))
        return item.id


@pytest.fixture
def tv_app(tmp_path, monkeypatch, video_bytes, mock_provider, mock_stt):
    monkeypatch.delenv("DOOR2_DATA_DIR", raising=False)
    root = tmp_path / "door2_data"
    item_id = make_door2(root, video_bytes)
    s = load_settings(core_data_dir=tmp_path / "core_data", knowledge_dir=write_knowledge(tmp_path / "knowledge"),
                      doors={"telegram": {"data_dir": tmp_path / "door1_data"}, "tv": {"data_dir": root}})
    s.llm.provider = "mock"
    s.analysis.mode = "full"
    s.llm.rpm = {}
    s.llm.max_retries = 1
    s.llm.backoff_base_sec = s.llm.backoff_max_sec = 0
    a = App(s, provider="mock", allow_mock=True, stt_chain=[mock_stt])
    a._provider = mock_provider
    yield a, item_id, root
    a.close()


def test_reader_builds_a_tv_core_input(tv_app):
    app, item_id, root = tv_app
    kw = app.settings.door_kwargs("tv")
    [ref] = door2.list_pending(**kw)
    assert ref.item_id == item_id and ref.source_username == "zortv" and ref.source_tier == "high"
    [item] = door2.load_items([item_id], **kw)
    assert item.gate == "tv" and item.text == "" and item.source["title"] == "ZO'R TV HD"
    assert [m.type for m in item.media] == ["video"] and Path(item.media[0].local_path).exists()
    assert item.extras["tv"]["airings_count"] == 5 and item.extras["buttons"] == []
    meta = post_meta_text(item.extras)
    assert "TV rolik: 3.0 s; efirga chiqishi: 5 marta, 2 kanalda" in meta
    assert "ZO'R TV HD (3 marta)" in meta and "Kinofilm:; Serial" in meta


async def test_tv_spot_is_analysed_in_full_and_marked_done(tv_app):
    app, item_id, _ = tv_app
    report = await app.runner("tv").run_batch(10)
    assert report.claimed == 1 and report.done == 1
    assert door2.statuses([item_id], **app.settings.door_kwargs("tv"))[item_id][0] == "done"
    with app.Session() as s:
        a = s.scalars(select(Analysis).where(Analysis.item_id == item_id)).one()
    assert a.gate == "tv" and a.status == "done" and a.triage_tier == "full"
    assert "tv spot" in " ".join(a.triage_reasons or [])


def _add_breaks(root: Path, item_id: str, pct: float) -> None:
    m = tvdb_models
    Session = tvdb_session.make_session_factory(tvdb_session.make_engine(f"sqlite:///{root / 'door2.db'}"))
    hour = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)  # 21:00 Tashkent
    with Session.begin() as s:
        src = s.query(m.Source).one()
        w = m.AdWindow(source_id=src.id, start_at=hour, end_at=hour.replace(hour=17), kind="full_hour",
                       status="captured")
        s.add(w)
        s.flush()
        cap = m.Capture(window_id=w.id, source_id=src.id, start_at=hour, end_at=hour.replace(hour=17), status="ok",
                        duration_sec=3600, raw_deleted_at=hour)
        s.add(cap)
        s.flush()
        blk = m.Block(capture_id=cap.id, source_id=src.id, start_at=hour.replace(minute=14),
                      end_at=hour.replace(minute=14, second=30), pieces=2, repeated_pieces=1, method="repeat",
                      clip_path="blocks/zortv/x.mp4")
        s.add(blk)
        s.flush()
        cr = m.Creative(id=7, fingerprint=b"\0" * 8, duration_sec=3.0, airings_count=5, channels_count=2,
                        item_id=item_id, clip_path="clips/7.mp4")
        s.add(cr)
        s.flush()
        s.add(m.Airing(creative_id=7, source_id=src.id, capture_id=cap.id, block_id=blk.id,
                       start_at=hour.replace(minute=14), end_at=hour.replace(minute=14, second=3)))
        s.add(m.HourLoad(source_id=src.id, hour_start=hour, ad_seconds=pct * 36, covered_seconds=3600, pct=pct,
                         blocks=1))
        s.add(m.Programme(source_id=src.id, guide_id=1, title="Kinofilm", start_at=hour.replace(minute=5),
                          end_at=hour.replace(hour=17)))


class _Src:
    def __init__(self, text):
        self.text, self.url, self.verified, self.is_todo = text, "https://lex.uz/x", False, False


class _Know:
    def __init__(self, text):
        self.sources = {"reklama_qonuni/modda_027": _Src(text)}


ART27 = ("Telekanallar efirida ... reklamaning umumiy davomiyligi koʻrsatuv vaqtining bir soati davomida yigirma "
         "foizdan, biroq bir sutkada koʻrsatuv vaqtining oʻn besh foizidan oshishi mumkin emas.\nIkkinchi qism.")


def test_article_27_limits_come_from_the_law_text_only():
    from yadro.tv_report import art27_limits

    law = art27_limits(_Know(ART27))
    assert (law.hour_pct, law.day_pct, law.problem) == (20.0, 15.0, None) and law.quote.endswith("emas.")
    changed = art27_limits(_Know("Boshqa tahrir: o'ttiz foiz."))
    assert changed.hour_pct is None and changed.problem
    assert art27_limits(_Know("TODO")).problem


@pytest.mark.parametrize("pct,flagged", [(23.5, True), (12.0, False)])
def test_tv_report_flags_an_hour_over_the_limit_as_a_check_not_a_verdict(tv_app, pct, flagged):
    from yadro import tv_report

    app, item_id, root = tv_app
    _add_breaks(root, item_id, pct)
    app.knowledge.sources["reklama_qonuni/modda_027"] = _Src(ART27)
    rep = tv_report.build(app)
    assert rep.day.isoformat() == "2026-12-02"
    assert bool(rep.hours_flagged) is flagged and ("tekshiruv kerak" in rep.markdown) is flagged
    md = rep.markdown
    assert "21:00–22:00" in md and f"{pct:.1f}%" in md and "Bu hukm emas" in md
    assert "21:14:00" in md and "Kinofilm" in md and "2 kanalda 5 marta" in md
    assert "1 ta rolik hali tahlil qilinmagan" in md


async def test_tv_report_concludes_on_an_analysed_spot(tv_app):
    from yadro import tv_report

    app, item_id, root = tv_app
    _add_breaks(root, item_id, 12.0)
    report = await app.runner("tv").run_batch(10)
    assert report.done == 1
    rep = tv_report.build(app)
    md = rep.markdown
    assert rep.counts["analysed"] == 1 and "## Xulosa" in md and "#### Rolik #7" in md
    assert "Tahlil qilingan noyob roliklar: 1" in md and "hali tahlil qilinmagan" not in md


def test_tv_gate_runs_full_even_when_the_core_runs_minimal():
    from yadro.config import AnalysisSettings

    a = AnalysisSettings(mode="minimal")
    assert a.mode_for("tv") == "full" and a.mode_for("telegram") == "minimal"
