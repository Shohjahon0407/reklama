from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from yadro import funnel
from yadro.config import YADRO_ROOT
from yadro.db.models import Analysis, FunnelEdge, FunnelNode
from yadro.knowledge import load_knowledge
from yadro.precedents import Precedents

FIX = Path(__file__).parent / "fixtures" / "funnel"


def page(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


@pytest.fixture
def graph(door):
    """algotredinguzb forwards TRONPICK UZB (PICKSAYTPULISHLASH) and links a group, a user and bots."""
    algo = door.add_source("algotredinguzb", "fraud_invest", "UZB ALGOTREDING", 525)
    tekin = door.add_source("uzb_tekin_kupon", "gambling", "TEKIN KUPON", 30000)
    kunuz = door.add_source("kunuz", "news", "Kun.uz", 71155)
    fwd = [{"type": "forward_source", "value": "PICKSAYTPULISHLASH", "raw": "TRONPICK UZB",
            "context": "forwarded from TRONPICK UZB"},
           {"type": "tg_username", "value": "@picksaytpulishlash", "raw": "TRONPICK UZB",
            "context": "forwarded from TRONPICK UZB"}]
    door.add_item("1000-2000$ daromat, 1 marta depozit", source_id=algo, forwarded_from="TRONPICK UZB",
                  entities=fwd + [{"type": "affiliate_id", "value": "bchpick:feruz77"}])
    door.add_item("Yana pul tushdi", source_id=algo, forwarded_from="TRONPICK UZB", entities=fwd)
    door.add_item("Reaksiya uchun @ReaksiyalarBot ni admin qiling", source_id=algo,
                  entities=[{"type": "tg_username", "value": "@reaksiyalarbot", "raw": "@ReaksiyalarBot"},
                            {"type": "tg_username", "value": "@algotredinguzb", "raw": "@algotredinguzb"}])
    door.add_item("Ozish guruhimiz", source_id=algo,
                  entities=[{"type": "tg_username", "value": "@ozish_ginekolog",
                             "raw": "https://t.me/ozish_ginekolog"}])
    door.add_item("KUPON100 bilan bonus", source_id=tekin,
                  entities=[{"type": "promo_code", "value": "KUPON100"},
                            {"type": "button_url", "value": "https://t.me/aviakassa721", "raw": "Yozish"},
                            {"type": "tg_username", "value": "@aviakassa721", "raw": "Yozish", "context": "Yozish"}])
    door.add_item("Promokod KUPON100 haqida maqola, @uzumbank_bot", source_id=kunuz,
                  entities=[{"type": "promo_code", "value": "KUPON100"},
                            {"type": "tg_username", "value": "@uzumbank_bot", "raw": "@uzumbank_bot"}])
    return {"algo": algo, "tekin": tekin, "kunuz": kunuz}


def edges(app) -> list[tuple]:
    with app.Session() as s:
        return sorted((e.src_username, e.dst_ref, e.kind, e.count)
                      for e in s.scalars(select(FunnelEdge)))


def test_rebuild_builds_typed_edges_idempotently(app, door, graph):
    q = app.queue()
    stats = funnel.rebuild(app.Session, q.reader, q.kw)
    first = edges(app)
    assert ("algotredinguzb", "picksaytpulishlash", "forward", 2) in first
    assert ("algotredinguzb", "reaksiyalarbot", "mention", 1) in first
    assert ("algotredinguzb", "ozish_ginekolog", "tg_link", 1) in first
    assert ("uzb_tekin_kupon", "aviakassa721", "button", 1) in first
    assert ("kunuz", "uzb_tekin_kupon", "shared_promo", 1) in first
    assert ("uzb_tekin_kupon", "kunuz", "shared_promo", 1) in first
    assert not any(dst == "algotredinguzb" and src == "algotredinguzb" for src, dst, _, _ in first)
    assert not any(dst == "picksaytpulishlash" and kind != "forward" for _, dst, kind, _ in first)
    assert stats["by_kind"]["forward"] == 1
    funnel.rebuild(app.Session, q.reader, q.kw)
    assert edges(app) == first
    with app.Session() as s:
        nodes = {n.ref: n for n in s.scalars(select(FunnelNode))}
    assert nodes["picksaytpulishlash"].display_name == "TRONPICK UZB" and not nodes["picksaytpulishlash"].tracked
    assert nodes["reaksiyalarbot"].node_type == "bot" and nodes["algotredinguzb"].tracked
    assert nodes["kunuz"].counter == 71155


class FakeTelegram:
    def __init__(self):
        self.pages = {
            "/s/picksaytpulishlash": (200, page("s_picksaytpulishlash.html")),
            "/ozish_ginekolog": (200, page("l_ozish_ginekolog.html")),
            "/aviakassa721": (200, page("l_aviakassa721.html")),
            "/reaksiyalarbot": (200, page("l_botfather.html")),
            "/uzumbank_bot": (200, page("l_uzumbank_bot.html")),
        }
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        status, body = self.pages.get(request.url.path, (302, ""))
        if status == 302:
            return httpx.Response(302, headers={"Location": "https://t.me/" + request.url.path.split("/")[-1]})
        return httpx.Response(status, text=body)


async def test_probe_suggest_puts_tronpick_first_and_keeps_contacts_apart(app, door, graph, settings):
    q = app.queue()
    funnel.rebuild(app.Session, q.reader, q.kw)
    tg = FakeTelegram()
    sleeps = []

    async def sleep(sec):
        sleeps.append(sec)

    prober = funnel.Prober(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(tg)), sleep=sleep)
    risks = {graph["algo"]: (0.8, False), graph["tekin"]: (0.9, False), graph["kunuz"]: (0.0, False)}
    refs = funnel.probe_queue(app.Session, 30, 7, risks={k: v[0] for k, v in risks.items()})
    assert refs[0] == "picksaytpulishlash" and set(refs) == {
        "picksaytpulishlash", "reaksiyalarbot", "ozish_ginekolog", "aviakassa721", "uzumbank_bot"}
    know = load_knowledge(YADRO_ROOT / "knowledge")
    results = dict(await funnel.probe_many(app.Session, prober, refs, knowledge=know))
    await prober.aclose()
    tron = results["picksaytpulishlash"]
    assert tron == {"node_type": "channel", "probe_status": "ok", "title": "TRONPICK UZB",
                    "counter": 1020, "counter_kind": "subscribers", "description": tron["description"],
                    "posts": tron["posts"]}
    assert len(tron["posts"]) == 21 and any("PROMO kod" in t for t in tron["posts"])
    assert results["ozish_ginekolog"]["node_type"] == "group" and results["ozish_ginekolog"]["counter"] == 18984
    assert results["aviakassa721"]["node_type"] == "user"
    assert results["reaksiyalarbot"]["node_type"] == "bot"
    assert results["uzumbank_bot"]["probe_status"] == "not_found"
    assert tg.requests[0] == "/s/picksaytpulishlash" and "/picksaytpulishlash" not in tg.requests
    assert sleeps and set(sleeps) == {settings.funnel.probe_interval_sec} and len(sleeps) == len(tg.requests) - 1
    assert funnel.probe_queue(app.Session, 30, 7) == []  # all cached for 7 days

    ranked = funnel.rank(app.Session, q.reader.list_sources(**q.kw), risks, Precedents.load(YADRO_ROOT / "knowledge"))
    channels = [x for x in ranked if x.node_type == "channel"]
    assert [x.ref for x in channels] == ["picksaytpulishlash"]
    top = channels[0]
    assert top.title == "TRONPICK UZB" and top.counter == 1020 and top.score == pytest.approx(1.6)
    assert top.sources == ["algotredinguzb"] and top.kinds == ["forward"] and top.category_hint == "fraud_invest"
    assert top.scope == "uz" and top.signal_posts == 3 and funnel.suggestion_problem(top) is None
    contacts = {x.ref: x for x in ranked if x.node_type in ("group", "user", "bot")}
    assert set(contacts) == {"ozish_ginekolog", "aviakassa721", "reaksiyalarbot"}
    assert contacts["aviakassa721"].precedent["name"] == "Aviakassa721"

    funnel.rebuild(app.Session, q.reader, q.kw)  # probe results survive a rebuild
    with app.Session() as s:
        assert s.get(FunnelNode, "ozish_ginekolog").node_type == "group"
        assert s.get(FunnelNode, "picksaytpulishlash").signal_posts == 3
        assert s.get(FunnelNode, "ozish_ginekolog").signal_posts is None


def test_suggestion_condition_channel_uz_and_signal():
    def sug(**kw):
        base = dict(ref="x", title=None, node_type="channel", probe_status="ok", counter=None, counter_kind=None,
                    scope="uz", score=1.0, edges=1, sources=[], kinds=[], estimated=False, category_hint=None,
                    signal_posts=2)
        return funnel.Suggestion(**{**base, **kw})

    assert funnel.suggestion_problem(sug()) is None
    assert "uz emas" in funnel.suggestion_problem(sug(scope="out_of_scope"))
    assert "uz emas" in funnel.suggestion_problem(sug(scope=None))
    assert "signali yo'q" in funnel.suggestion_problem(sug(signal_posts=0))
    assert "o'qilmagan" in funnel.suggestion_problem(sug(signal_posts=None))
    assert funnel.suggestion_problem(sug(node_type="group")) == "turi group"


def test_landing_and_counter_parsing():
    assert funnel.parse_count("1.02K") == 1020 and funnel.parse_count("50 777 subscribers") == 50777
    assert funnel.parse_count("18 984 members, 342 online") == 18984 and funnel.parse_count("1.2M") == 1200000
    aviator = funnel.parse_landing(page("l_aviator_signal.html"), "aviator_signal")
    assert aviator["node_type"] == "channel" and aviator["probe_status"] == "preview_disabled"
    assert aviator["counter"] == 50777 and "Idia time" in aviator["description"]
    assert funnel.parse_landing(page("l_uzmobile_aviakassa.html"), "uzmobile_aviakassa")["counter"] == 1062


def test_source_risk_uses_current_analyses_then_estimates(app, door, graph):
    q = app.queue()
    algo_items = q.reader.source_item_ids(graph["algo"], **q.kw)
    now = datetime.now(timezone.utc)
    with app.Session.begin() as s:
        for n, item_id in enumerate(algo_items):
            s.add(Analysis(item_id=item_id, gate="telegram", trigger="queue", status="done", started_at=now,
                           finished_at=now, risk_level="high" if n % 2 == 0 else "none"))
        s.add(Analysis(item_id=algo_items[0], gate="telegram", trigger="eval", status="done", started_at=now,
                       finished_at=now, risk_level="none"))
    sources = q.reader.list_sources(**q.kw)
    risks = funnel.source_risks(app.Session, sources, lambda ids: q.reader.item_sources(ids, **q.kw), 30,
                                estimate=lambda sid: 0.25)
    assert risks[graph["algo"]] == (0.5, False)
    assert risks[graph["tekin"]] == (0.25, True)
