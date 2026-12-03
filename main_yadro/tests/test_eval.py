"""eval-export (a blind labelling batch) and eval (report.md) on a temporary door and core.db: mock
provider, no network, nothing under main_yadro/door1_data or core_data."""

import csv
import hashlib
import json
import logging
import re
from datetime import datetime, timezone

import pytest
import yaml
from sqlalchemy import select

from yadro import config
from yadro.__main__ import main
from yadro.db.models import Analysis, Cost, EvalRun, Violation
from yadro.evaluation import (
    COLUMNS,
    Candidate,
    EvalError,
    export_batch,
    labelled_texts,
    largest_remainder,
    run_missing,
    run_report,
    stratified_sample,
)
from yadro.knowledge import check_knowledge
from yadro_testkit import jpeg
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")

NEWS = ("Toshkent shahrida yangi bog' ochildi. Bog'da yuzlab daraxtlar ekildi, sayr yo'laklari va bolalar "
        "maydonchalari qurildi. Hokimlik ma'lumotiga ko'ra, loyiha ikki yil davom etdi va unda shahar aholisi "
        "ham ishtirok etdi. Mutaxassislar bog' shaharning ekologik holatini yaxshilashini ta'kidlamoqda. "
        "Ochilish marosimida shahar faollari, talabalar va maktab o'quvchilari qatnashdi. Kelgusi yilda "
        "shaharning boshqa tumanlarida ham shunday bog'lar barpo etilishi rejalashtirilgan.")
XSS = '<script>alert("x")</script> & "qo\'shtirnoq" <img src=x onerror=alert(2)>'
# Strings only a model run leaves behind (mock provider and pipeline wording).
MODEL_TRACES = ["Mock xulosa", "MOCK OCR", "MOCK FRAME", "mock classification", "Mock: shubhali", "mock image",
                "triage: o'tkazildi", "reklama deb topilmadi", "ad_confidence", "risk_level", "risk_score",
                "summary_uz", "advertiser_guess", "triage", "prefilter", "verified_evidence", "candidate_rules"]


def seed_channels(door, video: bytes | None = None) -> dict[str, str]:
    kunuz = door.add_source("kunuz", "news", "Kun.uz")
    asaxiy = door.add_source("asaxiyuz", "retail_control", "Asaxiy")
    kupon = door.add_source("uzb_tekin_kupon", "gambling", "Tekin kupon")
    pick = door.add_source("picksaytpulishlash", "fraud_invest", "PICK")
    bank = door.add_source("anorbank", "finance", "Anorbank")
    ids = {
        "news_long": door.add_item(NEWS, source_id=kunuz),
        "news_short": door.add_item("Ob-havo: ertaga yomg'ir yog'adi", source_id=kunuz),
        "news_photo": door.add_item(NEWS + " Surat: Kun.uz", source_id=kunuz, images=[jpeg((10, 120, 200))]),
        "nasiya": door.add_item("Smartfonlar 0% ga nasiya, 12 oy davomida! Batafsil do'konlarda", source_id=asaxiy),
        "banner": door.add_item("Yangi kolleksiya", source_id=asaxiy, images=[jpeg((250, 200, 10))]),
        "melbet": door.add_item("MELBET promokod: BONUS100 — 200% bonus! Ro'yxatdan o'ting", source_id=kupon),
        "bet": door.add_item("1xbet da stavka qo'ying, tez yutuq", source_id=kupon),
        "income": door.add_item("Bu saytda oyiga 1000$ daromad qilasiz, @pickuz_bot", source_id=pick,
                                entities=[{"type": "tg_username", "value": "@pickuz_bot"}]),
        "card": door.add_item("Anorbank kartasi bilan to'lovlar endi tezroq", source_id=bank),
        "xss": door.add_item(XSS, raw_meta={
            "buttons": [{"text": "<b>Olish</b>", "url": "javascript:alert(1)"}],
            "link_preview": {"site_name": "<i>Sayt</i>", "title": "Sarlavha & co", "url": "https://example.test/a?b=1&c=2"},
        }),
        "empty": door.add_item("   "),
        "deferred": door.add_item("Video yangilik", source_id=kunuz,
                                  missing=[{"type": "video", "status": "deferred", "reason": "Media is too big"}]),
    }
    if video is not None:
        ids["video"] = door.add_item("Qisqa video sharh", source_id=bank, videos=[video])
    return ids


def rows(path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def header(path) -> list[str]:
    with path.open(encoding="utf-8", newline="") as f:
        return next(csv.reader(f))


def fill_labels(path, gold: dict[str, dict]) -> None:
    data = rows(path)
    for row in data:
        row.update(gold.get(row["item_id"], {}))
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(data)


def add_analysis(app, item_id: str, *, trigger: str = "queue", is_ad=None, conf=None, tier: str = "full",
                 control: bool = False, cost: float = 0.0, ms: int | None = None, scope: str | None = None,
                 risk: str = "none", violations=()) -> int:
    now = datetime.now(timezone.utc)
    with app.Session.begin() as s:
        a = Analysis(item_id=item_id, gate="telegram", trigger=trigger, status="done", started_at=now,
                     finished_at=now, is_ad=is_ad, ad_confidence=conf, risk_level=risk, triage_tier=tier,
                     triage_control=control, cost_usd=cost, duration_ms=ms, scope=scope, rules_version="test-v1")
        for rule_id, category, severity, verified in violations:
            a.violations.append(Violation(rule_id=rule_id, category=category, severity=severity,
                                          evidence_quote=f"iqtibos {rule_id}", verified_evidence=verified,
                                          confidence=0.8))
        s.add(a)
        s.flush()
        return a.id


# --- sampling -------------------------------------------------------------------------------------

def test_largest_remainder_is_proportional_and_bounded():
    assert largest_remainder(5, {"a": 10, "b": 3, "c": 1}) == {"a": 4, "b": 1, "c": 0}
    assert largest_remainder(20, {"a": 2, "b": 3}) == {"a": 2, "b": 3}
    assert largest_remainder(0, {"a": 2}) == {}
    assert sum(largest_remainder(7, {"x": 5, "y": 5, "z": 5}).values()) == 7


def test_stratified_sample_covers_every_stratum_then_fills_proportionally():
    cands = [Candidate(f"news-{n:03d}", "kunuz", True, "skip" if n % 3 == 0 else "cheap", frozenset())
             for n in range(60)]
    cands += [Candidate(f"bet-{n:03d}", "kupon", False, "full", frozenset({"GAMBLING"})) for n in range(30)]
    cands += [Candidate(f"fin-{n:03d}", "bank", False, "full", frozenset({"FINANCE", "LANGUAGE_CURRENCY"}))
              for n in range(3)]
    cands.append(Candidate("shop-1", "asaxiyuz", True, "cheap", frozenset({"FINANCE"})))

    sel = stratified_sample(cands, 20, seed=5)
    assert len(sel.ids) == 20 == len(set(sel.ids)) and not sel.not_covered
    chosen = [c for c in cands if c.item_id in sel.ids]
    assert {c.channel for c in chosen} == {"kunuz", "kupon", "bank", "asaxiyuz"}
    assert {c.tier for c in chosen} == {"skip", "cheap", "full"}
    per = 20 // 7  # 3 categories + 3 tiers + 1
    for cat in ("GAMBLING", "FINANCE", "LANGUAGE_CURRENCY"):
        assert sum(cat in c.categories for c in chosen) >= per
    assert sum(c.clean for c in chosen) >= 2
    # the remainder follows the pool: the biggest channel gives the most posts
    assert max({c.channel for c in chosen}, key=lambda ch: sum(c.channel == ch for c in chosen)) == "kunuz"
    # seeded and independent of the input order; the final order does not group strata
    assert stratified_sample(list(reversed(cands)), 20, seed=5).ids == sel.ids
    assert stratified_sample(cands, 20, seed=6).ids != sel.ids

    small = stratified_sample(cands, 3, seed=5)
    assert len(small.ids) == 3 and small.not_covered  # too small to cover every channel: reported


# --- export ---------------------------------------------------------------------------------------

async def test_export_is_blind_stratified_and_escaped(app, door, settings):
    ids = seed_channels(door)
    report = await app.runner().run_batch(50)  # the model has seen every item before the export
    assert report.done == len(ids)
    with app.Session() as s:
        assert s.scalar(select(Violation.id).limit(1)) is not None  # there are predictions that could leak

    exp = export_batch(settings, n=9, seed=7, stratify=True)
    folder = settings.eval_dir / "batch_001"
    assert exp.path == folder and exp.selected == 9
    assert {p.name for p in folder.iterdir()} >= {"labels.csv", "view.html", "README.md", "selection.json",
                                                   ".gitignore", "media"}

    labels = folder / "labels.csv"
    assert header(labels) == COLUMNS
    data = rows(labels)
    assert len(data) == 9 and len({r["item_id"] for r in data}) == 9
    assert all(r[c] == "" for r in data for c in COLUMNS[4:])
    assert ids["empty"] not in {r["item_id"] for r in data}
    by_id = {r["item_id"]: r for r in data}
    channels = {"testkanal", "kunuz", "asaxiyuz", "uzb_tekin_kupon", "picksaytpulishlash", "anorbank"}
    assert {r["channel"] for r in data} == channels
    for r in data:
        assert r["post_url"].startswith("https://t.me/") and "\n" not in r["text_excerpt"]

    selection = json.loads((folder / "selection.json").read_text())
    assert selection["method"] == "stratified" and selection["n_selected"] == 9 and not selection["not_covered"]
    assert selection["excluded"]["empty"] == 1
    strata = selection["strata"]
    assert set(strata["channel"]) == channels and all(v["selected"] >= 1 for v in strata["channel"].values())
    assert set(strata["tier"]) == {"skip", "cheap", "full"}
    assert all(v["selected"] >= 1 for v in strata["tier"].values())
    assert {"GAMBLING", "FINANCE", "LANGUAGE_CURRENCY"} <= set(strata["category"])
    assert all(v["selected"] >= 1 for k, v in strata["category"].items() if k != "NONE")
    assert strata["clean_channels"]["selected"] >= 1

    page = (folder / "view.html").read_text()
    texts = {"labels.csv": labels.read_text(), "view.html": page,
             "selection.json": (folder / "selection.json").read_text()}
    with app.Session() as s:
        summaries = [x for x in s.scalars(select(Analysis.summary_uz)) if x]
    assert summaries
    for name, text in texts.items():
        for trace in MODEL_TRACES + summaries:
            assert trace not in text, (name, trace)
        assert not re.search(r"(?<!gold_)is_ad", text), name
    for name in ("labels.csv", "view.html"):
        assert not re.search(r"\b(skip|cheap)\b", texts[name]), name
    for item_id in by_id:
        assert item_id not in texts["selection.json"]  # strata counts only, never per item

    assert ids["xss"] in by_id  # the only post of testkanal: channel coverage takes it
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in page
    assert "&lt;b&gt;Olish&lt;/b&gt;" in page and "&lt;i&gt;Sayt&lt;/i&gt;" in page
    assert "<script>alert" not in page and "<img src=x" not in page and 'href="javascript' not in page
    assert page.count("<script>") == 1 and "http://" not in page
    assert str(door.root) not in page
    for code in ("GAMBLING", "GAMBLING_01", "Qimor reklamasi", "OTHER", "NONE"):
        assert code in page  # legend from the knowledge base
    readme = (folder / "README.md").read_text()
    assert "gold_violation" in readme and "FINANCE_01" in readme and "eval --batch 001" in readme


def test_export_copies_media_with_relative_paths(door, settings, video_bytes):
    ids = seed_channels(door, video=video_bytes)
    export_batch(settings, n=100, seed=1)  # every item
    folder = settings.eval_dir / "batch_001"
    assert json.loads((folder / "selection.json").read_text())["method"] == "random"
    page = (folder / "view.html").read_text()
    srcs = re.findall(r'<(?:img|video) src="([^"]+)"', page)
    assert len(srcs) == 3  # two photos and the small video
    for src in srcs:
        assert re.fullmatch(r"media/[0-9a-f]{64}\.(jpg|mp4)", src)
        assert (folder / src).is_file()
    assert any(s.endswith(".mp4") for s in srcs)
    con = door.con()
    sha, local = con.execute("SELECT sha256, local_path FROM media WHERE item_id = ? AND type = 'image'",
                             (ids["banner"],)).fetchone()
    con.close()
    assert (folder / "media" / f"{sha}.jpg").read_bytes() == (door.root / local).read_bytes()
    assert "yuklanmagan (Media is too big)" in page  # the deferred video is a note, not a broken link
    assert (folder / ".gitignore").read_text().strip().endswith("media/")

    export_batch(settings, n=100, seed=1, video_max_mb=0.000001)
    page2 = (settings.eval_dir / "batch_002" / "view.html").read_text()
    assert "<video" not in page2 and "nusxalanmadi" in page2


def test_export_names_media_by_their_bytes_not_the_door_row(door, settings):
    item = door.add_item("Rasmli post", images=[jpeg((1, 2, 3)), jpeg((40, 50, 60))])
    con = door.con()
    local = [r[0] for r in con.execute("SELECT local_path FROM media WHERE item_id = ? ORDER BY position", (item,))]
    con.execute("UPDATE media SET sha256 = '../../../escaped' WHERE item_id = ? AND position = 0", (item,))
    con.execute("UPDATE media SET sha256 = ? WHERE item_id = ? AND position = 1", ("0" * 64, item))
    con.commit()
    con.close()
    exp = export_batch(settings, n=10, seed=1)
    srcs = re.findall(r'<img src="([^"]+)"', (exp.path / "view.html").read_text())
    want = [f"media/{hashlib.sha256((door.root / p).read_bytes()).hexdigest()}.jpg" for p in local]
    assert srcs == want and all((exp.path / s).is_file() for s in srcs)
    assert sorted(p.name for p in settings.eval_dir.parent.rglob("escaped*")) == []


def test_export_never_overwrites_a_batch(door, settings):
    seed_channels(door)
    first = export_batch(settings, n=4, seed=3, stratify=True)
    labels = first.path / "labels.csv"
    before = labels.read_bytes()
    with pytest.raises(EvalError, match="never overwritten"):
        export_batch(settings, n=4, seed=3, batch="001")
    assert labels.read_bytes() == before
    second = export_batch(settings, n=4, seed=3, stratify=True)
    assert second.batch == "batch_002"
    assert [r["item_id"] for r in rows(second.path / "labels.csv")] == [r["item_id"] for r in rows(labels)]
    with pytest.raises(EvalError):
        export_batch(settings, n=0)
    assert sorted(p.name for p in settings.eval_dir.iterdir()) == ["batch_001", "batch_002"]


def test_export_leaves_out_posts_that_look_like_rule_examples(door, settings):
    ids = seed_channels(door)
    path = settings.knowledge_dir / "rules" / "FINANCE.yaml"
    data = yaml.safe_load(path.read_text())
    data["rules"][0]["examples_violation"] = ["Smartfonlar 0% ga nasiya, 12 oy davomida!"]
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    exp = export_batch(settings, n=100, seed=1)
    assert exp.pool.overlap == 1
    assert ids["nasiya"] not in {r["item_id"] for r in rows(exp.path / "labels.csv")}
    assert not [p for p in check_knowledge(settings.knowledge_dir, labels_path=settings.eval_dir)
                if "evaluation item" in p.message]


# --- leakage guard --------------------------------------------------------------------------------

def test_labelled_texts_reads_every_batch_and_the_legacy_file(door, settings):
    ids = seed_channels(door)
    export_batch(settings, n=100, seed=1)
    (settings.eval_dir / "labels.csv").write_text("item_id,text\nx,\"Eski yorliq matni\"\n")
    texts = labelled_texts(settings.eval_dir)
    assert "Eski yorliq matni" in texts
    assert any(t.startswith("MELBET promokod") for t in texts)
    assert len(texts) == len(ids) - 1 + 1  # every exported post (not the empty one) + the legacy row

    path = settings.knowledge_dir / "rules" / "GAMBLING.yaml"
    data = yaml.safe_load(path.read_text())
    data["rules"][0]["examples_ok"] = ["Ob-havo: ertaga yomg'ir yog'adi"]
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    problems = [p for p in check_knowledge(settings.knowledge_dir, labels_path=settings.eval_dir)
                if p.level == "error"]
    assert any("labelled evaluation item" in p.message for p in problems)

    (settings.eval_dir / "batch_001" / "labels.csv").write_bytes("item_id,text_excerpt\nx,\xff\n".encode("latin-1"))
    problems = check_knowledge(settings.knowledge_dir, labels_path=settings.eval_dir)
    assert any("unreadable" in p.message for p in problems)


# --- report ---------------------------------------------------------------------------------------

def report_door(door) -> dict[str, str]:
    ids = {k: door.add_item(f"Post {k}: {text}") for k, text in {
        "A": "MELBET bonus", "B": "Kredit 0% ga", "C": "Yangiliklar: dollar kursi", "D": "Ob-havo",
        "E": "Kazino reklamasi", "F": "Narxi 10$ MELBET", "G": "Aksiya", "H": "Belgilanmagan reklama",
        "I": "Tahlil qilinmagan post", "K": "Nazorat namunasi", "M": "Eval tahlili",
    }.items()}
    return ids


def report_analyses(app, ids: dict[str, str]) -> None:
    add_analysis(app, ids["A"], is_ad=False, conf=0.2, cost=0.5, ms=99999)  # older: not the current one
    add_analysis(app, ids["A"], is_ad=True, conf=0.9, cost=0.010, ms=2000, risk="high",
                 violations=[("GAMBLING_01", "GAMBLING", "high", True)])
    add_analysis(app, ids["B"], is_ad=True, conf=0.8, cost=0.020, ms=4000,
                 violations=[("FINANCE_01", "FINANCE", "medium", False)])  # unverified: does not count
    add_analysis(app, ids["C"], is_ad=True, conf=0.7, tier="cheap", cost=0.001, ms=500, risk="medium",
                 violations=[("LANGUAGE_CURRENCY_01", "LANGUAGE_CURRENCY", "medium", True)])
    add_analysis(app, ids["D"], is_ad=False, conf=0.1, tier="cheap", cost=0.001, ms=700)
    add_analysis(app, ids["D"], trigger="dry", is_ad=True, conf=0.9)  # dry runs are never predictions
    add_analysis(app, ids["E"], is_ad=False, conf=0.2, tier="skip", control=True, cost=0.0, ms=10)
    add_analysis(app, ids["F"], is_ad=True, conf=0.95, cost=0.030, ms=6000, risk="high",
                 violations=[("GAMBLING_01", "GAMBLING", "high", True),
                             ("LANGUAGE_CURRENCY_01", "LANGUAGE_CURRENCY", "medium", True)])
    add_analysis(app, ids["G"], is_ad=True, conf=0.6, cost=0.010, ms=3000)
    add_analysis(app, ids["H"], is_ad=True, conf=0.9, cost=0.010, ms=1000,
                 violations=[("FINANCE_01", "FINANCE", "medium", False)])
    add_analysis(app, ids["K"], is_ad=True, conf=0.9, tier="skip", control=True, cost=0.0, ms=20, risk="medium")
    add_analysis(app, ids["M"], trigger="eval", is_ad=True, conf=0.8, cost=0.012, ms=2500)
    # a post of an out_of_scope source outside the batch: left out of the "all current analyses" numbers
    add_analysis(app, "india-post", is_ad=True, conf=0.9, tier="skip", control=True, scope="out_of_scope",
                 violations=[("GAMBLING_01", "GAMBLING", "high", True)])


GOLD = {
    "A": {"gold_is_ad": "yes", "gold_category": "GAMBLING", "gold_violation": "yes", "gold_rule_ids": "GAMBLING_01"},
    "B": {"gold_is_ad": "yes", "gold_category": "FINANCE", "gold_violation": "yes", "gold_rule_ids": "finance_01"},
    "C": {"gold_is_ad": "no", "gold_category": "NONE", "gold_violation": "no", "notes": "kurs yangiligi"},
    "D": {"gold_is_ad": "Yo'q", "gold_category": "FOO", "gold_violation": "no"},
    "E": {"gold_is_ad": "yes", "gold_category": "GAMBLING", "gold_violation": "yes"},
    "F": {"gold_is_ad": "yes", "gold_category": "GAMBLING", "gold_violation": "yes",
          "gold_rule_ids": "LANGUAGE_CURRENCY_01"},
    "G": {"gold_is_ad": "ha", "gold_category": "OTHER", "gold_violation": "unsure"},
    "I": {"gold_is_ad": "no", "gold_violation": "no"},
    "M": {"gold_is_ad": "yes", "gold_category": "OTHER", "gold_violation": "no"},
}


def section(text: str, title_start: str) -> str:
    part = text.split(f"### {title_start}", 1)[1]
    return part.split("\n### ", 1)[0].split("\n## ", 1)[0]


def test_report_matches_hand_computed_metrics(app, door, settings):
    ids = report_door(door)
    report_analyses(app, ids)
    exp = export_batch(settings, n=100, seed=1)
    labels = exp.path / "labels.csv"
    fill_labels(labels, {ids[k]: {**v, "labeler": "Ali"} for k, v in GOLD.items()})

    rep = run_report(settings, app.Session, "001")
    m = rep.metrics
    assert (m.rows, m.labelled, m.without_pred) == (11, 9, 1)
    assert m.with_pred == {"current": 7, "eval": 1}
    assert m.violation_answers == {"yes": 4, "no": 4, "unsure": 1}
    # is_ad: TP A,B,F,G,M  FP C  FN E  TN D
    assert (m.is_ad.tp, m.is_ad.fp, m.is_ad.fn, m.is_ad.tn, m.is_ad_n) == (5, 1, 1, 1, 8)
    # any violation: TP A,F  FP C  FN B,E  TN D,M  (G unsure is left out)
    a = m.any_violation
    assert (a.tp, a.fp, a.fn, a.tn, m.violations_n) == (2, 1, 2, 2, 7)
    g, f, lc = m.per_category["GAMBLING"], m.per_category["FINANCE"], m.per_category["LANGUAGE_CURRENCY"]
    assert (g.tp, g.fp, g.fn) == (1, 1, 1)  # A right, F extra, E (gold_category only) missed
    assert (f.tp, f.fp, f.fn) == (0, 0, 1)  # B's quote was not verified
    assert (lc.tp, lc.fp, lc.fn) == (1, 1, 0)
    assert m.quotes_batch == (4, 6) and m.quotes_all == (4, 6)  # india-post is out_of_scope
    assert m.control_all == (1, 2)  # K was an ad, E was not; india-post is out_of_scope
    assert (m.skip_labelled, m.skip_gold_ad, m.skip_gold_violation) == (1, 1, 1)
    batch_cost = m.costs[0]
    assert batch_cost.n == 10 and batch_cost.avg_cost == pytest.approx(0.0094)
    assert batch_cost.avg_ms == pytest.approx(1973) and (batch_cost.p50_ms, batch_cost.p90_ms) == (1000, 4000)
    assert any("gold_category 'FOO'" in p for p in rep.problems)

    text = rep.path.read_text()
    assert "| 5 | 1 | 1 | 1 | 0.83 (5/6) | 0.83 (5/6) | 0.83 |" in text
    assert "| **Har qanday buzilish (post bo'yicha)** | 4 | 3 | 2 | 1 | 2 | 0.67 (2/3) | 0.50 (2/4) |" in text
    assert "| `GAMBLING` Qimor | 2 | 2 | 1 | 1 | 1 | 0.50 (1/2) | 0.50 (1/2) |" in text
    assert "| `FINANCE` Moliya | 1 | 0 | 0 | 0 | 1 | — | 0.00 (0/1) |" in text
    assert "4/6 (67%)" in text and "1/2 (50%)" in text and "1/1 (100%)" in text and "$0.00940" in text
    url = {k: f"https://t.me/testkanal/{n}" for k, n in zip(ids, range(101, 112))}
    assert url["C"] in section(text, "Reklama: false positive")
    assert url["E"] in section(text, "Reklama: false negative")
    fp = section(text, "Buzilish: false positive")
    assert url["C"] in fp and url["F"] in fp and "kurs yangiligi" in fp
    fn = section(text, "Buzilish: false negative")
    assert url["B"] in fn and url["E"] in fn
    assert url["E"] in section(text, "Triage")
    assert "FOO" in text.split("## Yorliqlardagi muammolar", 1)[1]

    with app.Session() as s:
        run = s.scalars(select(EvalRun)).one()
    assert run.split == "batch_001" and run.n_items == 9 and run.report_path == "batch_001/report.md"
    assert run.metrics["is_ad"]["tp"] == 5 and run.metrics["violation_any"]["fn"] == 2
    assert f"eval_runs #{run.id}" in text


def test_report_without_labels_only_counts(app, door, settings):
    seed_channels(door)
    exp = export_batch(settings, n=5, seed=2, stratify=True)
    rep = run_report(settings, app.Session, 1)
    text = rep.path.read_text()
    assert rep.metrics.labelled == 0 and rep.eval_run_id is None
    assert "Hali yorliq qo'yilmagan" in text and "| Partiyadagi postlar | 5 |" in text and "| Yorliqsiz | 5 |" in text
    assert "precision" not in text and "recall" not in text and "$" not in text
    with app.Session() as s:
        assert s.scalars(select(EvalRun)).all() == []
    assert (exp.path / "report.md") == rep.path
    with pytest.raises(EvalError):
        run_report(settings, app.Session, "009")


async def test_run_missing_stops_at_the_cost_cap(app, door, settings):
    texts = ["MELBET promokod BONUS1 bilan tikish", "Smartfonlar 0% ga nasiya", "Narxi 100$ chegirma",
             "1xbet aksiya va bonus"]
    ids = [door.add_item(t) for t in texts]
    exp = export_batch(settings, n=10, seed=1)
    fill_labels(exp.path / "labels.csv", {i: {"gold_is_ad": "yes", "gold_violation": "no"} for i in ids})
    res = await run_missing(app, "001", max_cost_usd=1e-9)
    # items already started finish; none starts after the first paid call
    assert res.wanted == 4 and 1 <= res.analysed < 4 and "run cost limit" in res.stopped
    with app.Session() as s:
        evals = s.scalars(select(Analysis).where(Analysis.trigger == "eval")).all()
        assert len(evals) == res.analysed and {a.eval_run_id for a in evals} == {res.eval_run_id}
        assert s.scalars(select(Cost).where(Cost.trigger == "eval")).one().items == res.analysed
    assert all(door.status(i) == "pending" for i in ids)  # the door queue is not touched


# --- CLI ------------------------------------------------------------------------------------------

@pytest.fixture
def cli(tmp_path, door, settings, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({
        "core_data_dir": str(settings.core_data_dir), "knowledge_dir": str(settings.knowledge_dir),
        "doors": {"telegram": {"data_dir": str(door.root)}},
        "llm": {"provider": "mock", "max_retries": 1, "backoff_base_sec": 0, "backoff_max_sec": 0,
                "stages": {k: v.model_dump() for k, v in settings.llm.stages.items()}},
        "prices": {k: v.model_dump() for k, v in settings.prices.items()},
        "queue": {"concurrency": 2},
    }))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    monkeypatch.delenv("YADRO_CORE_DB_URL", raising=False)
    monkeypatch.delenv("DATA_ROOT", raising=False)
    monkeypatch.setattr(config, "ENV_PATH", tmp_path / "no.env")  # a real main_yadro/.env must not leak in
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield main
    for h in root.handlers[:]:  # setup_logging() added a console and a log-file handler
        if h not in handlers:
            root.removeHandler(h)
            h.close()
    root.setLevel(level)


def test_cli_export_report_and_run_missing(cli, door, settings, capsys, monkeypatch):
    ids = seed_channels(door)
    assert cli(["eval-export", "--n", "6", "--stratify", "--seed", "3"]) == 0
    out = capsys.readouterr().out
    assert "batch_001: 6 ta post (tabaqalashtirilgan, seed 3)" in out and "eval --batch 001" in out
    labels = settings.eval_dir / "batch_001" / "labels.csv"

    assert cli(["eval", "--batch", "001"]) == 0
    assert "hali yorliq qo'yilmagan" in capsys.readouterr().out

    picked = [r["item_id"] for r in rows(labels)][:2]
    fill_labels(labels, {picked[0]: {"gold_is_ad": "yes", "gold_violation": "no"},
                         picked[1]: {"gold_is_ad": "no", "gold_violation": "no"}})
    assert cli(["eval", "--batch", "001", "--run-missing"]) == 2  # a spending cap is required
    assert "--max-cost" in capsys.readouterr().err
    assert cli(["eval", "--batch", "1", "--run-missing", "--max-cost", "1"]) == 2  # mock on real door data
    capsys.readouterr()
    assert cli(["eval", "--batch", "1", "--run-missing", "--max-cost", "1", "--allow-mock"]) == 0
    out = capsys.readouterr().out
    assert "tahlil qilindi 2" in out and "is_ad: TP" in out
    text = (settings.eval_dir / "batch_001" / "report.md").read_text()
    assert "| Yorliqli, eval tahlili bor | 2 |" in text
    assert all(door.status(i) == "pending" for i in ids.values())

    assert cli(["eval", "--batch", "007"]) == 2
    assert cli(["eval-export", "--n", "0"]) == 2
    capsys.readouterr()

    # `rules check` looks at every batch: a rule example copied from an exported post is an error
    path = settings.knowledge_dir / "rules" / "FINANCE.yaml"
    data = yaml.safe_load(path.read_text())
    excerpt = next(r["text_excerpt"] for r in rows(labels) if len(r["text_excerpt"]) >= 25)
    data["rules"][0]["examples_violation"] = [excerpt]
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    assert cli(["rules", "check"]) == 1
    assert "labelled evaluation item" in capsys.readouterr().out

    monkeypatch.setenv("DATA_ROOT", str(settings.core_data_dir.parent))
    assert cli(["eval-export"]) == 2 and cli(["eval", "--batch", "001"]) == 2
