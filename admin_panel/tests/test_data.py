"""Data layer: read-only access, the core attached or missing, and the queries behind the pages."""

import sqlite3

import pytest

from builder import ITEM_AD, ITEM_ERROR, ITEM_PROC, ITEM_VIDEO, ITEM_XSS
from panel.data import core, door1
from panel.data.db import DataUnavailable, Reader, connect
from panel.data.knowledge import load_view
from panel.schemas import ItemFilters, ViolationFilters


def test_databases_are_opened_read_only(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        assert r.core.available
        for sql in ("UPDATE items SET text = 'x'", "DELETE FROM sources", "INSERT INTO core.queue_state "
                    "(gate, item_id, attempts) VALUES ('telegram', 'x', 0)", "CREATE TABLE t (x)"):
            with pytest.raises(sqlite3.OperationalError, match="readonly|read-only|query_only"):
                r.con.execute(sql)
    # mode=ro alone (without query_only) refuses writes too
    con = connect(fx.door1_db)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        con.execute("UPDATE items SET text = 'x'")
    con.close()
    assert sqlite3.connect(fx.door1_db).execute("SELECT COUNT(*) FROM items WHERE text = 'x'").fetchone()[0] == 0


def test_missing_door_db(fx):
    fx.door1_db.unlink()
    with pytest.raises(DataUnavailable, match="door1.db topilmadi"):
        Reader(fx.door1_db, fx.core_db).__enter__()


def test_missing_core_db_is_reported_not_raised(fx):
    fx.core_db.unlink()
    with Reader(fx.door1_db, fx.core_db) as r:
        assert not r.core.available
        assert "Yadro hali natija yozmagan" in r.core.message
        page = door1.items_page(r, ItemFilters(risk="high", only_ads=True))
    assert page.total == 7
    assert set(page.ignored_filters) == {"risk", "only_ads"}
    assert all(i.analysis is None for i in page.items)


def test_changed_core_schema_is_reported(fx):
    fx.core_db.unlink()
    con = sqlite3.connect(fx.core_db)
    con.execute("CREATE TABLE analyses (id INTEGER PRIMARY KEY, item_id TEXT)")
    con.commit()
    con.close()
    with Reader(fx.door1_db, fx.core_db) as r:
        assert not r.core.available
        assert "sxemasi kutilganidan farq qiladi" in r.core.message
        assert "analyses:" in r.core.message


def test_channels_with_core_stats(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        rows = {c.username: c for c in door1.channels(r)}
    a = rows["kanal_a"]
    assert (a.total_posts, a.analysed, a.ads, a.violation_signals) == (3, 1, 1, 3)
    assert a.ad_share == 1.0
    assert (rows["kanal_b"].is_active, rows["kanal_b"].status) == (False, "preview_disabled")
    assert rows["kanal_b"].posts_24h == 0


@pytest.mark.parametrize("filters, refs", [
    (ItemFilters(), ["kanal_a/101", "kanal_a/102", "kanal_c/201", "kanal_c/202", "kanal_a/103", "kanal_b/50",
                     "kanal_d/301"]),
    (ItemFilters(risk="high"), ["kanal_a/101"]),  # kanal_d's high-risk analysis is out_of_scope
    (ItemFilters(risk="high", all_scopes=True), ["kanal_a/101", "kanal_d/301"]),
    (ItemFilters(q="kredit"), ["kanal_a/101", "kanal_d/301"]),  # text search is not an analysis filter
    (ItemFilters(category="FINANCE", only_violations=True), ["kanal_a/101"]),
    (ItemFilters(only_ads=True), ["kanal_a/101"]),
    (ItemFilters(risk="low"), []),  # only the dry run said "low"; it is never the current analysis
    (ItemFilters(only_edited=True), ["kanal_a/101"]),
    (ItemFilters(q="dunyo"), ["kanal_a/102"]),
    (ItemFilters(q="SALOM"), ["kanal_a/102"]),
    (ItemFilters(q="kredit 0%"), ["kanal_a/101"]),
    (ItemFilters(channel="@Kanal_C"), ["kanal_c/201", "kanal_c/202"]),
    (ItemFilters(status="error"), ["kanal_c/202"]),
])
def test_feed_filters(fx, filters, refs):
    with Reader(fx.door1_db, fx.core_db) as r:
        page = door1.items_page(r, filters)
    assert sorted(i.external_ref for i in page.items) == sorted(refs)
    assert page.total == len(refs)


def test_feed_sort_and_brief(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        fetched = door1.items_page(r, ItemFilters())
        posted = door1.items_page(r, ItemFilters(sort="posted"))
    assert [i.external_ref for i in fetched.items] == [  # newest capture first
        "kanal_a/103", "kanal_c/202", "kanal_c/201", "kanal_a/102", "kanal_a/101", "kanal_d/301", "kanal_b/50"]
    assert posted.items[0].external_ref == "kanal_a/103"
    ad = next(i for i in fetched.items if i.id == ITEM_AD)
    assert (ad.analysis.id, ad.analysis.risk_level, ad.analysis.violations, ad.analysis.verified_violations) == (
        2, "high", 3, 2)
    assert ad.analysis.stale is False
    assert (ad.analysis.scope, ad.analysis.triage_tier, ad.analysis.precedents) == ("uz", "full", 1)
    assert ad.is_edited and [m.url for m in ad.media][0].startswith("/media/")


def test_feed_auto_refresh_cursor(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        page = door1.items_page(r, ItemFilters())
        rows, cursor = door1.items_after(r, ItemFilters(), page.cursor)
        assert rows == [] and cursor == page.cursor
        older = door1.items_page(r, ItemFilters()).items[-1]
        rows, _ = door1.items_after(r, ItemFilters(), f"{fx.t(5000)}|")
    assert len(rows) == 7 and older.external_ref == "kanal_b/50"


def test_item_detail_and_analyses(fx):
    view = load_view(fx.knowledge)
    with Reader(fx.door1_db, fx.core_db) as r:
        item = door1.item_detail(r, ITEM_AD)
        analyses, queue = core.analyses_for_item(r, ITEM_AD, item.latest_snapshot_id, view)
    assert [s.version for s in item.snapshots] == [1, 2]
    diff = item.snapshots[1].diff
    assert {p.op for p in diff} == {"equal", "delete", "insert"}
    assert any(p.op == "delete" and "120$" in p.text for p in diff)
    assert [a.id for a in analyses] == [5, 2, 1]
    current = next(a for a in analyses if a.id == 2)
    assert [c.kind for c in current.chunks] == ["post_text", "image"]
    assert current.chunks[1].media_url.startswith("/media/")
    v1 = current.violations[0]
    assert (v1.rule_id, v1.verified_evidence, v1.rule_title is not None) == ("FINANCE_01", True, True)
    assert [ref.ref for ref in v1.source_refs] == ["reklama_qonuni/modda_043", "reklama_qonuni/modda_016"]
    assert v1.source_refs[0].verified_now is False and "43" in v1.source_refs[0].label
    old = next(a for a in analyses if a.id == 1)
    assert old.stale is True and current.stale is False
    assert queue.last_analysis_id == 2
    assert (current.triage_tier, current.triage_score, current.scope) == ("full", 85, "uz")
    assert current.triage_reasons == ["strong: nasiya", "ad marker"]
    assert current.precedent_hits[0]["name"] == "Sharofiddin Travel"


def test_violations_and_rule_stats(fx):
    view = load_view(fx.knowledge)
    with Reader(fx.door1_db, fx.core_db) as r:
        page = core.violation_page(r, ViolationFilters(), view)
        unverified = core.violation_page(r, ViolationFilters(verified="no"), view)
        by_channel = core.violation_page(r, ViolationFilters(channel="kanal_c"), view)
    assert page.total == 3 and by_channel.total == 0
    assert [v.rule_id for v in unverified.rows] == ["GAMBLING_01"]
    stats = {s.rule_id: s for s in page.stats}
    assert (stats["GAMBLING_01"].total, stats["GAMBLING_01"].unverified_share) == (1, 1.0)
    assert stats["FINANCE_01"].unverified == 0


def test_runs_errors_and_queue(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        cycles = door1.cycles(r)
        errors = door1.channel_errors(r)
        videos = door1.video_queue(r)
        failed = core.core_errors(r)
        processing = core.processing_items(r)
        activity = core.yadro_activity(r, fx.now)
    assert [c.cycle_id[:8] for c in cycles] == ["bbbbbbbb", "aaaaaaaa"]
    assert (cycles[1].channels, cycles[1].new_count, cycles[0].error_runs) == (3, 5, 1)
    assert any(e.username == "kanal_c" and "HTTP 500" in e.message for e in errors)
    assert [(v.external_ref, v.status, v.reason) for v in videos] == [("kanal_c/201", "deferred", "Media is too big")]
    assert [(e.item_id, e.attempts, e.last_error) for e in failed] == [(ITEM_ERROR, 3, "TimeoutError: legal stage")]
    assert [e.item_id for e in processing] == [ITEM_PROC]
    assert activity["stale_processing"] == 1
    assert activity["last_error"] == "TimeoutError: legal stage"


def test_costs(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        costs = core.costs(r)
    assert round(costs.total_usd, 6) == 0.0141
    stages = {row.key: row for row in costs.by_stage}
    assert set(stages) == {"classify", "vision", "legal", "summary"}
    assert stages["classify"].cache_hits == 1
    assert {row.key for row in costs.by_trigger} == {"queue", "tahlilsiz"}
    # current: #2, #3 and #6 (spend is not a report: out_of_scope counts); #1 older, #4 failed, #5 dry run
    assert costs.analyses == 3 and costs.ads == 2
    assert round(costs.cost_per_found_ad_usd, 6) == 0.00705
    assert [(run.id, run.trigger) for run in costs.runs] == [(2, "daemon"), (1, "run-once")]
    assert costs.runs[1].by_stage["legal"]["cost_usd"] == 0.01


def test_post_counts_use_first_snapshots(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        counts = door1.post_counts(r, fx.now.replace(year=2000))
    assert counts == {"total": 7, "new_today": 7, "edits_total": 1, "edits_today": 1}


def test_other_items_render_through_the_data_layer(fx):
    with Reader(fx.door1_db, fx.core_db) as r:
        video = door1.item_detail(r, ITEM_VIDEO)
        xss = door1.item_detail(r, ITEM_XSS)
    assert [(m.type, m.status) for m in video.media] == [("video", "stored"), ("video", "deferred"),
                                                         ("image", "stored")]
    assert video.media[2].thumb_of_position == 1
    assert xss.raw_meta["buttons"][0]["url"] == "javascript:alert(4)"  # kept as data; escaped/neutralized on render
