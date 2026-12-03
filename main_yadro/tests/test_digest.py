"""Daily digest (YADRO v3, section 6): content, escaping, Telegram sending and the CLI, on a temporary door
and core (mock provider, no network)."""

import json
import logging
import re
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from sqlalchemy import select, update

from main_yadro.readers import door1
from yadro import config, digest, funnel
from yadro.__main__ import main
from yadro.costs import record_run
from yadro.db.models import Analysis, ApiCall, Cost, EvidenceIndex, SourceScope, Violation
from yadro_testkit import utc
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")

TOKEN = "123456789:AAHsecret-token_value_0123456789"
CHAT = "-1001234567890"
HOSTILE_TITLE = '<script>alert("x")</script> & *bold* | [x](javascript:alert(1))'
HOSTILE_MODEL = "<b>m|x</b>"
EVIL_URL = 'https://t.me/testkanal/7?q=")<img/src=x/onerror=alert(1)>'
DAY = 24 * 60


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def mark_deleted(door, item_id: str, minutes_ago: float) -> None:
    con = door.con()
    con.execute("UPDATE items SET deleted_at = ?, deleted_checked_at = ? WHERE id = ?",
                (utc(minutes_ago), utc(minutes_ago), item_id))
    con.commit()
    con.close()


def set_url(door, item_id: str, url: str) -> None:
    con = door.con()
    con.execute("UPDATE items SET url = ? WHERE id = ?", (url, item_id))
    con.commit()
    con.close()


def done(app, item_id: str, risk: str, finished: datetime, trigger: str = "queue") -> int:
    with app.Session.begin() as s:
        a = Analysis(item_id=item_id, gate="telegram", trigger=trigger, status="done", started_at=finished,
                     finished_at=finished, risk_level=risk, categories=[])
        s.add(a)
        s.flush()
        return a.id


async def seed(app, door) -> dict:
    """testkanal (uz) and betkanal post high/medium cases; aviator_signal is out_of_scope. Some posts are
    deleted, one link target is new in the window, the costs table and api_calls have rows in and out."""
    bet = door.add_source("betkanal", "gambling", HOSTILE_TITLE, 5000)
    foreign = door.add_source("aviator_signal", "gambling", "AVIATOR VIP SIGNAL", 900)
    with app.Session.begin() as s:
        s.add(SourceScope(gate="telegram", username="aviator_signal", scope="out_of_scope", reasons=["+91"],
                          posts_considered=10))
    ids = {
        "high": door.add_item("MELBET promokod: BONUS100 — 200% bonus! Reklama", source_id=bet),
        "medium": door.add_item("Smartfonlar 0% ga nasiya! Reklama"),
        "foreign": door.add_item("MELBET promokod: INDIA500 — deposit ₹500! Reklama", source_id=foreign),
        "news": door.add_item("Toshkentda ertaga yomg'ir yog'adi, deydi o'zgidromet"),
    }
    started = now_utc() - timedelta(seconds=1)
    for key in ("high", "medium", "foreign", "news"):
        item = door1.load_items([ids[key]], data_dir=door.root)[0]
        await app.pipeline.analyze(item, trigger="queue")
        door.set_status(ids[key], "done")
    record_run(app.Session, "run-once", started, "queue")

    now = now_utc()
    ids["old"] = door.add_item("Eski MELBET posti", source_id=bet, fetched_minutes_ago=3 * DAY)
    done(app, ids["old"], "high", now - timedelta(days=3))  # finished before the window
    done(app, ids["news"], "high", now, trigger="eval")  # eval never counts as current
    ids["again"] = door.add_item("Qayta tahlil qilingan post")
    done(app, ids["again"], "high", now - timedelta(minutes=30))
    done(app, ids["again"], "low", now - timedelta(minutes=10))  # the latest one is current
    with app.Session.begin() as s:
        s.execute(update(Analysis).values(needs_review=False))
        s.execute(update(Violation).values(needs_review=False))
        s.execute(update(Analysis).where(Analysis.item_id == ids["medium"]).values(needs_review=True))
        high = s.scalar(select(Analysis.id).where(Analysis.item_id == ids["high"], Analysis.trigger == "queue"))
        s.add(EvidenceIndex(analysis_id=high, gate="telegram", item_id=ids["high"], path="evidence/x",
                            zip_path="evidence/x.zip", zip_sha256="0" * 64, manifest_sha256="0" * 64,
                            risk_level="high", post_deleted=True))
        s.add(Cost(trigger="daemon", started_at=now - timedelta(days=3), items=9, api_calls=30, cost_usd=7.5))
        s.add(ApiCall(stage="legal", provider="mock", model="gemini-4-hydrogen", request_hash="old", cost_usd=5.0,
                      status="ok", created_at=now - timedelta(days=3)))
        s.add(ApiCall(stage="legal", provider="mock", model=HOSTILE_MODEL, request_hash="evil", cost_usd=0.001,
                      status="error", created_at=now))

    set_url(door, ids["medium"], "javascript:alert(1)")
    ids["gone"] = door.add_item("O'chirilgan e'lon")
    set_url(door, ids["gone"], EVIL_URL)
    mark_deleted(door, ids["high"], 30)
    mark_deleted(door, ids["gone"], 120)
    mark_deleted(door, ids["foreign"], 10)
    mark_deleted(door, ids["old"], 3 * DAY)

    door.add_item("Bonuslar shu kanalda", source_id=bet, fetched_minutes_ago=30,
                  entities=[{"type": "forward_source", "value": "FreeBetsUZ", "raw": "Free Bets"}])
    for n in range(2):
        door.add_item(f"Eski reklama {n}: @oldchannel", source_id=bet, fetched_minutes_ago=3 * DAY + n,
                      entities=[{"type": "tg_username", "value": "@oldchannel", "raw": "@oldchannel"}])
    door.add_item("Bonus: @indiabets", source_id=bet, fetched_minutes_ago=20,
                  entities=[{"type": "tg_username", "value": "@indiabets", "raw": "@indiabets"}])
    q = app.queue()
    funnel.rebuild(app.Session, q.reader, q.kw)
    for ref, title in (("freebetsuz", "Free <Bets> UZ"), ("oldchannel", "Old channel"),
                       ("indiabets", "India Bets ₹500 bonus")):  # the last one is out_of_scope
        funnel.save_probe(app.Session, ref, {"node_type": "channel", "probe_status": "ok", "title": title,
                                             "counter": 1200, "counter_kind": "subscribers"})
    return ids


def build(app, settings, **kw) -> digest.Digest:
    now = now_utc()
    return digest.build_digest(settings, app.Session, door1, settings.door_kwargs("telegram"),
                               now - timedelta(hours=24), now, **kw)


def unescaped_pipes(row: str) -> int:
    return len(re.findall(r"(?<!\\)\|", row))


# --- content ---------------------------------------------------------------------------------------

async def test_digest_counts_current_in_scope_cases_of_the_window(app, door, settings):
    ids = await seed(app, door)
    with app.Session() as s:
        levels = dict(s.execute(select(Analysis.item_id, Analysis.risk_level)
                                .where(Analysis.trigger == "queue", Analysis.item_id.in_(
                                    [ids["high"], ids["medium"], ids["foreign"]]))).all())
    assert levels == {ids["high"]: "high", ids["medium"]: "medium", ids["foreign"]: "high"}  # mock pipeline

    d = build(app, settings)
    assert d.levels == {"high": 1, "medium": 1, "low": 1, "none": 1} and d.analysed == 4
    assert d.out_of_scope == 1 and d.needs_review == 1
    assert [(g.code, g.title, g.high, g.medium) for g in d.categories] == [
        ("GAMBLING", "Qimor", 1, 0), ("FINANCE", "Moliya", 0, 1)]
    gamble, finance = (g.examples[0] for g in d.categories)
    assert (gamble.item_id, gamble.rule_id, gamble.rule_title) == (ids["high"], "GAMBLING_01", "Qimor reklamasi")
    assert gamble.channel == "betkanal" and gamble.url.startswith("https://t.me/betkanal/") and gamble.deleted
    assert not gamble.needs_review
    assert (finance.rule_id, finance.rule_title, finance.channel) == ("FINANCE_01", "Shartlarsiz nasiya", "testkanal")
    assert finance.needs_review and not finance.deleted

    assert [(c.username, c.high, c.medium, c.analysed) for c in d.channels] == [
        ("betkanal", 1, 0, 1), ("testkanal", 0, 1, 3)]

    assert [(p.item_id, p.risk_level, p.evidence) for p in d.deleted] == [
        (ids["high"], "high", True), (ids["gone"], None, False)]
    assert d.deleted_total == 2 and d.deleted_out_of_scope == 1

    assert d.suggestions_total == 2 and d.suggestions_new == 1
    first, second = d.suggestions
    assert (first.ref, first.new, first.title, first.subscribers) == ("freebetsuz", True, "Free <Bets> UZ", 1200)
    assert (second.ref, second.new) == ("oldchannel", False) and second.score > first.score  # new ones first
    assert first.sources == ["betkanal"] and first.kinds == ["forward"] and first.category_hint == "gambling"

    since = d.since
    with app.Session() as s:
        calls = s.scalars(select(ApiCall).where(ApiCall.created_at >= since)).all()
    assert d.costs.calls == len(calls) and d.costs.cost_usd == pytest.approx(sum(c.cost_usd for c in calls))
    assert d.costs.cost_usd < 5.0  # the 3-day-old call is outside the window
    models = {m.model: m for m in d.costs.by_model}
    assert models[HOSTILE_MODEL].errors == 1 and models["gemini-4-hydrogen"].calls >= 2
    assert d.costs.run_count == 1 and d.costs.runs[0].trigger == "run-once" and d.costs.runs[0].items == 4
    assert d.queue == door1.status_counts(data_dir=door.root) and d.queue["done"] == 4


async def test_a_source_found_out_of_scope_after_its_analysis_is_left_out_too(app, door, settings):
    ids = await seed(app, door)
    with app.Session.begin() as s:
        s.execute(update(Analysis).where(Analysis.item_id == ids["foreign"]).values(scope=None))
    d = build(app, settings)
    assert d.out_of_scope == 1 and d.high == 1 and d.deleted_out_of_scope == 1
    assert "aviator_signal" not in [c.username for c in d.channels]


async def test_a_wider_window_reaches_older_cases(app, door, settings):
    await seed(app, door)
    d = digest.build_digest(settings, app.Session, door1, settings.door_kwargs("telegram"),
                            now_utc() - timedelta(days=7))
    assert d.high == 2 and d.label == "7d"
    assert d.costs.run_count == 2 and d.costs.cost_usd > 5.0
    assert d.deleted_total == 3 and d.suggestions_new == 2


async def test_markdown_shows_the_sections_and_escapes_hostile_text(app, door, settings):
    ids = await seed(app, door)
    text = digest.render_md(build(app, settings, label="24h"))
    for heading in ("# Kundalik digest:", "## Yangi high/medium holatlar (kategoriya bo'yicha)",
                    "### GAMBLING — Qimor: 1 (high 1, medium 0)", "### FINANCE — Moliya: 1 (high 0, medium 1)",
                    "## Eng ko'p buzgan kanallar", "## O'chirilgan postlar: 2",
                    "## Yangi taklif qilingan kanallar — taklif (odam tasdiqlaydi)", "## Xarajat",
                    "## Navbat (telegram)"):
        assert heading in text
    assert "(24h)" in text and "out\\_of\\_scope manbalar hisobga olinmadi: 1 ta tahlil" in text
    assert re.search(r"\*\*high\*\* · \[betkanal/\d+\]\(https://t\.me/betkanal/\d+\) · "
                     r"\[@betkanal\]\(https://t\.me/betkanal\) · GAMBLING\\_01 — Qimor reklamasi · post o'chirilgan",
                     text)
    assert f"**medium** · {ids['medium']} · [@testkanal](https://t.me/testkanal) · FINANCE\\_01" in text
    assert "⚑ ko'rib chiqish kerak" in text
    assert "aviator" not in text.lower()

    assert "<script" not in text and "<img" not in text and "<b>" not in text
    targets = re.findall(r"(?<!\\)\]\(([^)]*)\)", text)  # every real link, escaped brackets excluded
    assert len(targets) > 10 and all(t.startswith("https://") for t in targets)
    row = next(line for line in text.splitlines() if "@betkanal" in line and line.startswith("| 1 |"))
    assert "&lt;script&gt;" in row and "\\*bold\\*" in row and unescaped_pipes(row) == 8
    assert "(https://t.me/testkanal/7?q=%22%29%3Cimg/src=x/onerror=alert%281%29%3E)" in text
    assert "xavf: high · dalil paketi bor" in text and "tahlil yo'q" in text
    model_row = next(line for line in text.splitlines() if "&lt;b&gt;m" in line)
    assert "&lt;b&gt;m\\|x&lt;/b&gt;" in model_row and unescaped_pipes(model_row) == 6
    assert "1. [@freebetsuz](https://t.me/freebetsuz) · Free &lt;Bets&gt; UZ · yangi · 1 200 obunachi" in text


async def test_html_is_standalone_and_escaped(app, door, settings):
    await seed(app, door)
    page = digest.render_html(build(app, settings))
    assert page.startswith("<!doctype html>") and "<style>" in page and page.rstrip().endswith("</html>")
    assert not re.search(r"<(script|link|img|iframe)\b", page)
    assert page.count("href=") == page.count('href="https://') > 10  # every link is an https URL
    assert "<td>&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; *bold* | [x](javascript:" in page
    assert 'href="https://t.me/testkanal/7?q=%22%29%3Cimg/src=x/onerror=alert%281%29%3E"' in page
    assert "&lt;b&gt;m|x&lt;/b&gt;" in page and "Free &lt;Bets&gt; UZ" in page
    assert "<code>GAMBLING_01</code> Qimor reklamasi" in page and '<span class="lvl-high">high</span>' in page
    assert "taklif (odam tasdiqlaydi)" in page and "aviator" not in page.lower()


async def test_telegram_text_uses_only_the_bot_api_subset(app, door, settings):
    await seed(app, door)
    text = digest.render_telegram(build(app, settings))
    assert set(re.findall(r"</?([a-zA-Z]+)", text)) <= {"b", "i", "a", "code"}
    assert "&#x27;" not in text and "ko'rib chiqish kerak" in text  # apostrophes stay plain text
    assert "Free &lt;Bets&gt; UZ" in text and "&lt;b&gt;m|x&lt;/b&gt;" in text
    for line in text.splitlines():
        for tag in ("b", "i", "a", "code"):
            assert line.count(f"<{tag}>") + line.count(f"<{tag} ") == line.count(f"</{tag}>")


async def test_without_the_knowledge_base_codes_are_shown_without_titles(app, door, settings, caplog):
    await seed(app, door)
    d = build(app, settings, knowledge=None)
    assert [(g.code, g.title) for g in d.categories] == [("GAMBLING", None), ("FINANCE", None)]
    assert all(c.rule_id and c.rule_title is None for g in d.categories for c in g.examples)
    assert "### GAMBLING: 1 (high 1, medium 0)" in digest.render_md(d)

    (settings.knowledge_dir / "rules" / "BROKEN.yaml").write_text("category: {code: X}\nrules: 5\n")
    assert digest.knowledge_or_none(settings) is None and "knowledge base not loaded" in caplog.text
    assert build(app, settings).categories[0].title is None


def test_empty_core_still_renders(app, door, settings):
    d = build(app, settings)
    assert (d.analysed, d.categories, d.channels, d.deleted, d.suggestions) == (0, [], [], [], [])
    assert "Oynada yangi high/medium holat yo'q." in digest.render_md(d)
    assert "Taklif yo'q" in digest.render_html(d)
    assert digest.split_message(digest.render_telegram(d)) and "high 0, medium 0" in digest.summary_line(d)


def test_ranking_risks_use_analyses_then_a_lazy_triage_estimate(app, door, settings):
    """The helpers `suggest-channels`, `funnel probe` and the digest share (yadro.funnel)."""
    mention = [{"type": "tg_username", "value": "@freebets", "raw": "@freebets"}]
    kupon = door.add_source("kuponlar", "gambling", "Kuponlar")
    analysed = door.add_item("Bonuslar: @freebets", entities=mention)  # testkanal, source 1
    door.add_item("MELBET promokod: BONUS100 — 200% bonus! @freebets", source_id=kupon, entities=mention)
    door.add_item("Yangi kolleksiya. Reklama", source_id=kupon)  # a bare ad marker is no strong signal
    door.add_item("Toshkentda yomg'ir yog'adi", source_id=kupon)
    for name in ("promo_bir", "promo_ikki"):  # only a shared promo code: no edge that counts in the ranking
        door.add_item("Promokod BONUS777", source_id=door.add_source(name, "gambling"),
                      entities=[{"type": "promo_code", "value": "BONUS777", "raw": "BONUS777"}])
    done(app, analysed, "high", now_utc())
    q = app.queue()
    funnel.rebuild(app.Session, q.reader, q.kw)
    assert funnel.ranking_sources(app.Session) == {1, kupon}

    loads = []

    def knowledge():
        loads.append(1)
        return app.knowledge

    risks = funnel.ranking_risks(app.Session, q.reader, q.kw, 30, knowledge, {1, kupon})
    assert risks[1] == (1.0, False) and risks[kupon][1] is True and risks[kupon][0] == pytest.approx(1 / 3)
    assert loads == [1]
    loads.clear()
    assert funnel.ranking_risks(app.Session, q.reader, q.kw, 30, knowledge, {1}) == {1: (1.0, False)}
    assert loads == []  # no estimate needed, the knowledge base is not loaded


def test_top_violation_prefers_the_boost_rule_then_weight_times_confidence():
    def v(id_, rule, severity, conf, verified=True):
        return SimpleNamespace(id=id_, rule_id=rule, severity=severity, confidence=conf, verified_evidence=verified)

    weights = {"high": 3, "medium": 2, "low": 1, "info": 0}
    vs = [v(1, "FINANCE_01", "medium", 0.9), v(2, "GAMBLING_01", "high", 0.95, verified=False),
          v(3, "FRAUD_INVEST_03", "medium", 0.5)]
    assert digest.top_violation(vs, {}, weights).rule_id == "FINANCE_01"
    boosted = {"scoring": {"boosted_to": "high", "reason": "FRAUD_INVEST_03 + ref_link + income_promise"}}
    assert digest.top_violation(vs, boosted, weights).rule_id == "FRAUD_INVEST_03"
    assert digest.top_violation([vs[1]], {}, weights) is None


def test_since_parsing_and_labels():
    now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    assert digest.parse_since("24h", now) == now - timedelta(hours=24)
    assert digest.parse_since(" 7D ", now) == now - timedelta(days=7)
    assert digest.parse_since("90m", now) == now - timedelta(minutes=90)
    assert digest.parse_since("2w", now) == now - timedelta(weeks=2)
    assert digest.parse_since("2026-12-01", now) == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert digest.parse_since("2026-12-01T10:00+05:00", now) == datetime(2026, 12, 1, 5, tzinfo=timezone.utc)
    for bad in ("yesterday", "0h", "-3d", "2026-12-03", ""):
        with pytest.raises(ValueError):
            digest.parse_since(bad, now)
    assert digest.since_label("24h", now - timedelta(hours=24), now) == "24h"
    assert digest.since_label("2026-12-01", datetime(2026, 12, 1, tzinfo=timezone.utc), now) == "36h"
    assert digest.window_label(now - timedelta(days=2), now) == "2d"


def test_safe_url_only_lets_http_links_through():
    assert digest.safe_url("javascript:alert(1)") is None and digest.safe_url("data:text/html,x") is None
    assert digest.safe_url("https://t.me/x y") is None and digest.safe_url("//t.me/x") is None
    assert digest.safe_url("https://t.me/a_b/1?x=(1)") == "https://t.me/a_b/1?x=%281%29"


# --- Telegram ----------------------------------------------------------------------------------------

class FakeBotApi:
    def __init__(self, responses=None):
        self.requests: list[httpx.Request] = []
        self.responses = list(responses or [])

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.responses:
            return self.responses.pop(0)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.requests)}})

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def test_send_splits_at_lines_and_never_logs_the_token(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")  # setup_logging() in other tests leaves it at WARNING
    lines = [f"<b>{n:03d}</b> " + "ж" * 90 + f" <a href=\"https://t.me/k/{n}\">k/{n}</a>" for n in range(150)]
    text = "\n".join(lines)
    api, pauses = FakeBotApi(), []
    result = digest.send_telegram(text, TOKEN, CHAT, client=api.client(), sleep=pauses.append)
    assert result.ok and result.sent == result.messages == len(api.requests) >= 4 and result.error is None
    for r, body in zip(api.requests, api.bodies):
        assert r.method == "POST" and r.url.host == "api.telegram.org"
        assert r.url.path == f"/bot{TOKEN}/sendMessage"
        assert body["chat_id"] == CHAT and body["parse_mode"] == "HTML" and body["disable_web_page_preview"] is True
        assert len(body["text"].encode("utf-16-le")) // 2 <= digest.TELEGRAM_LIMIT
        assert set(body["text"].split("\n")) <= set(lines)  # whole lines only
    assert "\n".join(b["text"] for b in api.bodies) == text
    assert pauses == [digest.CHUNK_PAUSE_SEC] * (len(api.requests) - 1)
    assert "bot***/sendMessage" in caplog.text and TOKEN not in caplog.text
    assert TOKEN.split(":")[1] not in caplog.text


def test_send_reports_refusals_and_network_errors_with_the_token_masked(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="httpx")
    api = FakeBotApi([httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})])
    result = digest.send_telegram("salom\ndunyo", TOKEN, CHAT, client=api.client(), sleep=lambda s: None)
    assert not result.ok and (result.sent, result.messages) == (0, 1) and "HTTP 401: Unauthorized" in result.error

    def broken(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    result = digest.send_telegram("salom", TOKEN, CHAT, client=httpx.Client(transport=httpx.MockTransport(broken)))
    assert not result.ok and "ConnectError" in result.error and "bot***" in result.error
    assert TOKEN not in result.error and TOKEN not in caplog.text

    api = FakeBotApi()
    for token, chat in (("not-a-token", CHAT), (TOKEN, " ")):
        result = digest.send_telegram("salom", token, chat, client=api.client())
        assert not result.ok and result.error and "not-a-token" not in result.error
    assert api.requests == []


def test_send_waits_once_when_telegram_asks_to_slow_down():
    api = FakeBotApi([httpx.Response(429, json={"ok": False, "description": "Too Many Requests: retry after 3",
                                                "parameters": {"retry_after": 3}})])
    waits = []
    result = digest.send_telegram("bir\nikki", TOKEN, CHAT, client=api.client(), sleep=waits.append)
    assert result.ok and result.sent == 1 and len(api.requests) == 2 and waits == [3.0]


def test_a_line_longer_than_a_message_is_cut_without_tags_or_broken_entities():
    line = "<b>" + "a &lt;&amp;&gt; " * 900 + "</b>"
    chunks = digest.split_message(line + "\nkeyingi qator", limit=1000)
    assert len(chunks) >= 12 and chunks[-1].endswith("keyingi qator")
    for chunk in chunks:
        assert len(chunk) <= 1000 and "<b>" not in chunk and "</b>" not in chunk
        assert "&" not in re.sub(r"&(lt|gt|amp);", "", chunk)


def test_secret_masking():
    assert digest.mask_secret(f"POST https://api.telegram.org/bot{TOKEN}/sendMessage", TOKEN) == \
        "POST https://api.telegram.org/bot***/sendMessage"
    assert TOKEN.split(":")[1] not in digest.mask_secret(f"key={TOKEN.split(':')[1]}", TOKEN)
    assert digest.mask_secret("nothing here", None) == "nothing here"


# --- CLI ---------------------------------------------------------------------------------------------

@pytest.fixture
def cli(tmp_path, door, settings, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "core_data_dir": str(settings.core_data_dir), "knowledge_dir": str(settings.knowledge_dir),
        "doors": {"telegram": {"data_dir": str(door.root)}},
        "llm": {"provider": "mock", "stages": {k: v.model_dump() for k, v in settings.llm.stages.items()}},
        "prices": {k: v.model_dump() for k, v in settings.prices.items()},
    }))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    for name in ("YADRO_CORE_DB_URL", "DATA_ROOT", "DIGEST_BOT_TOKEN", "DIGEST_CHAT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "ENV_PATH", tmp_path / "no.env")  # a real main_yadro/.env must not leak in
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    httpx_level = logging.getLogger("httpx").level
    yield main
    for h in root.handlers[:]:
        if h not in handlers:
            root.removeHandler(h)
            h.close()
    for h in handlers:
        if h not in root.handlers:
            root.addHandler(h)
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(httpx_level)


@pytest.fixture
def bot_api(monkeypatch) -> FakeBotApi:
    """Every httpx.Client the digest creates talks to a fake Bot API."""
    api = FakeBotApi()
    real = httpx.Client
    monkeypatch.setattr(digest.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(api), **kw))
    return api


async def test_cli_writes_files_and_stdout(cli, app, door, settings, tmp_path, capsys, bot_api):
    await seed(app, door)
    assert cli(["digest", "--since", "24h"]) == 0
    out = capsys.readouterr().out
    written = sorted((settings.core_data_dir / "digests").glob("digest_*.md"))
    assert len(written) == 1 and f"digest: {written[0]}" in out
    assert re.fullmatch(r"digest_\d{8}-\d{4}\.md", written[0].name)
    md_text = written[0].read_text(encoding="utf-8")
    assert md_text.startswith("# Kundalik digest:") and "### GAMBLING — Qimor: 1" in md_text
    assert "high 1, medium 1;" in out and "Telegram: yuborilmadi (DIGEST_BOT_TOKEN va DIGEST_CHAT_ID" in out
    assert bot_api.requests == []

    target = tmp_path / "reports" / "kun.html"
    assert cli(["digest", "--format", "html", "--out", str(target), "--no-send"]) == 0
    assert f"digest: {target}" in capsys.readouterr().out
    assert target.read_text(encoding="utf-8").startswith("<!doctype html>")

    assert cli(["digest", "--out", str(tmp_path / "reports"), "--since", "7d", "--no-send"]) == 0
    assert len(list((tmp_path / "reports").glob("digest_*.md"))) == 1 and "high 2," in capsys.readouterr().out

    assert cli(["digest", "--out", "-", "--no-send"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("# Kundalik digest:") and "## Navbat (telegram)" in captured.out
    assert "high 1, medium 1;" in captured.err and "Telegram: yuborilmadi (--no-send)" in captured.err

    assert cli(["digest", "--since", "kecha"]) == 2
    assert "--since 'kecha'" in capsys.readouterr().err


async def test_cli_sends_only_with_both_env_vars_and_never_shows_the_token(cli, app, door, settings, capsys,
                                                                            monkeypatch, bot_api):
    await seed(app, door)
    monkeypatch.setenv("DIGEST_BOT_TOKEN", TOKEN)
    assert cli(["digest"]) == 0
    out = capsys.readouterr().out
    assert "DIGEST_CHAT_ID o'rnatilmagan" in out and bot_api.requests == []
    assert cli(["digest", "--send"]) == 1  # asked for, but not configured
    assert "DIGEST_CHAT_ID o'rnatilmagan" in capsys.readouterr().err and bot_api.requests == []

    monkeypatch.setenv("DIGEST_CHAT_ID", CHAT)
    assert cli(["digest", "--no-send"]) == 0
    assert bot_api.requests == []
    assert cli(["digest", "--format", "html"]) == 0
    captured = capsys.readouterr()
    assert "Telegram: 1 ta xabar yuborildi" in captured.out
    assert len(bot_api.requests) == 1 and bot_api.requests[0].url.path == f"/bot{TOKEN}/sendMessage"
    body = bot_api.bodies[0]
    assert body["chat_id"] == CHAT and body["parse_mode"] == "HTML" and body["disable_web_page_preview"] is True
    assert body["text"].startswith("<b>Kundalik digest</b>") and "<b>GAMBLING</b> — Qimor: 1" in body["text"]
    assert "<!doctype" not in body["text"]  # the Telegram rendering, whatever --format says

    bot_api.responses.append(httpx.Response(403, json={"ok": False, "description": "Forbidden: bot was kicked"}))
    assert cli(["digest"]) == 1
    err = capsys.readouterr().err
    assert "Forbidden: bot was kicked" in err
    log_file = (settings.core_data_dir / "logs" / "yadro.log").read_text(encoding="utf-8")
    for text in (captured.out, captured.err, err, log_file):
        assert TOKEN not in text and TOKEN.split(":")[1] not in text


def snapshot(door, settings, tmp_path: Path) -> Path:
    """A DATA_ROOT folder as `demo-snapshot` makes it: SQLite backups in journal_mode=DELETE, read-only files."""
    root = tmp_path / "snap"
    for name, db in (("door1_data", door.path), ("core_data", settings.core_data_dir / "core.db")):
        (root / name).mkdir(parents=True)
        target = root / name / db.name
        source, copy = sqlite3.connect(db), sqlite3.connect(target)
        source.backup(copy)
        assert copy.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        copy.close()
        source.close()
        target.chmod(0o444)
    shutil.copytree(settings.knowledge_dir, root / "knowledge")
    return root


def listing(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")}


async def test_cli_on_a_read_only_data_root_writes_nothing_and_sends_nothing(cli, app, door, settings, tmp_path,
                                                                             capsys, monkeypatch, bot_api):
    await seed(app, door)
    root = snapshot(door, settings, tmp_path)
    before = listing(root)
    monkeypatch.setenv("DATA_ROOT", str(root))
    monkeypatch.setenv("DIGEST_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DIGEST_CHAT_ID", CHAT)

    assert cli(["digest", "--since", "24h"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("# Kundalik digest:") and "### GAMBLING — Qimor: 1" in captured.out
    assert "taklif (odam tasdiqlaydi)" in captured.out and "Telegram: yuborilmadi (DATA_ROOT" in captured.err

    assert cli(["digest", "--send"]) == 2
    assert "--send ishlamaydi" in capsys.readouterr().err
    inside = root / "core_data" / "digest.md"
    assert cli(["digest", "--out", str(inside)]) == 2
    assert "nusxasi ichiga yozilmaydi" in capsys.readouterr().err and not inside.exists()

    outside = tmp_path / "out" / "digest.html"
    assert cli(["digest", "--format", "html", "--out", str(outside)]) == 0
    assert outside.read_text(encoding="utf-8").startswith("<!doctype html>")
    assert bot_api.requests == [] and listing(root) == before
    assert not (settings.core_data_dir / "digests").exists()

    monkeypatch.setenv("DATA_ROOT", str(tmp_path / "missing"))
    assert cli(["digest"]) == 2
    assert "topilmadi" in capsys.readouterr().err
