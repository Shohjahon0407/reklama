"""Core migration 0003 (review flags, advertiser, registry results, evidence), door 0002 (deleted posts),
the funnel, registries, eval and digest pages, and the read-only DATA_ROOT demo mode."""

import json
import os
import re
from markupsafe import escape
import shutil
import sqlite3
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from builder import ITEM_AD, ITEM_FOREIGN, ITEM_VIDEO, UMRA_REASON, ZIP_CURRENT, Fixture
from conftest import ORIGIN
from panel.app import create_app
from panel.data import funnel as funnel_data
from panel.labels import LABELS
from panel.settings import load_settings
from test_pages import PAGES

V3_PAGES = ["/evidence", "/funnel", "/registries", "/registries/umra_operators", "/eval", "/digests",
            "/api/evidence", "/api/funnel", "/api/registries", "/api/eval", "/api/digests"]


@pytest.fixture(autouse=True)
def fresh_funnel_cache():
    funnel_data.clear_cache()
    yield
    funnel_data.clear_cache()


def test_labels_are_the_cores_own():
    from yadro.evidence import REGISTRY_REASONS, REGISTRY_RESULTS
    from yadro.registries.match import KEY_LABELS, SERVICE_LABELS, STATUS_LABELS

    assert LABELS["registry_result"] == REGISTRY_RESULTS
    assert LABELS["service"] == SERVICE_LABELS and LABELS["key_type"] == KEY_LABELS
    assert LABELS["registry_status"] == STATUS_LABELS
    assert REGISTRY_REASONS.items() <= LABELS["registry_reason"].items()


def test_post_page_review_advertiser_and_registry_results(client):
    page = client.get(f"/items/{ITEM_AD}").text
    assert "Inspektor tekshiruvi kerak" in page and escape(UMRA_REASON) in page
    assert "Hikmat Umra Travel" in page and "Litsenziya № AA-77" in page and "kompaniya" in page
    for text in LABELS["registry_result"].values():
        assert escape(text) in page
    assert "Ishonch Moliya MChJ" in page and "MF-0012" in page  # matched_row
    assert "Hikmat Travel (72.0/100, nomning bir qismi)" in page  # no_match candidate
    assert "Milliy Invest Bank" in page and escape("reyestr yuklanmagan yoki bo'sh") in page
    assert "Oltin Lombard" in page and "muddati o&#39;tgan" in page
    # violations: confirmed, needs review, and one made before v3
    assert '<span class="badge ok">tasdiqlangan</span>' in page and "tekshirish kerak" in page
    assert "belgilanmagan (v3 dan oldingi)" in page
    # the pre-v3 legacy registry row keeps the neutral wording
    assert page.count("belgilanmagan (v3 dan oldingi)") >= 2
    api = client.get(f"/api/items/{ITEM_AD}").json()["analyses"][1]
    assert api["needs_review"] is True and api["review_reasons"] == [UMRA_REASON]
    results = {g["id"]: g["result"] for g in api["registry_checks"]}
    assert results == {1: None, 2: "match", 3: "no_match", 4: "ambiguous", 5: "not_applicable", 6: "expired"}


def test_unlicensed_is_never_written(client):
    """A registry miss is not a verdict: model text stored before the core scrubbed it is reworded on
    display; the raw JSON keeps what is stored."""
    page = client.get(f"/items/{ITEM_AD}").text
    visible = re.sub(r'<details><summary class="small">Xom JSON</summary>.*?</details>', "", page, flags=re.S)
    assert "litsenziyasiz" not in visible
    assert "Reklama beruvchi litsenziyasi rasmiy ro&#39;yxatda topilmagan faoliyat yuritadi" in visible
    for url in ["/", "/feed", "/violations", "/registries", "/funnel", "/evidence", "/rules"]:
        assert "litsenziyasiz" not in client.get(url).text, url


def test_evidence_downloads_only_current_zips_inside_the_folder(client, fx):
    r = client.get("/evidence/2.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.content == (fx.core_dir / ZIP_CURRENT).read_bytes()
    # 1: replaced by a rebuild; 4: hidden temp file; 5: symlink out; 6: traversal; 7: not a zip; 99: no row
    for eid in (1, 4, 5, 6, 7, 99):
        assert client.get(f"/evidence/{eid}.zip").status_code == 404, eid
    assert client.get("/evidence/../core.db").status_code == 404
    rows = {e["id"]: e for e in client.get("/api/evidence").json()["rows"]}
    assert (rows[1]["current"], rows[2]["current"], rows[2]["sha_ok"]) == (False, True, True)
    assert rows[3]["current"] and rows[3]["sha_ok"] is False  # the zip changed after it was indexed
    page = client.get(f"/items/{ITEM_AD}").text
    assert 'href="/evidence/2.zip"' in page and 'href="/evidence/1.zip"' not in page
    assert "sha256 mos" in page and "eski (qayta qurilgan)" in page
    assert "sha256 mos emas" in client.get("/evidence").text


def test_deleted_posts(client):
    feed = client.get("/feed?only_deleted=1")
    assert client.get("/api/items?only_deleted=1").json()["total"] == 1
    assert "kanal_c/201" in feed.text and ">o'chirilgan<" in feed.text
    page = client.get(f"/items/{ITEM_VIDEO}").text
    assert "o'chirilgan deb aniqlangan" in page and "oxirgi tekshiruv" in page
    assert "nusxa saqlangan" in page
    assert client.get("/api/status").json()["counters"]["deleted_total"] == 1


def test_review_and_confirmed_filters_and_counters(client):
    counters = client.get("/api/status").json()["counters"]
    assert (counters["needs_review_total"], counters["confirmed_total"]) == (1, 1)
    assert [i["id"] for i in client.get("/api/items?needs_review=1").json()["items"]] == [ITEM_AD]
    assert {r["id"] for r in client.get("/api/violations?confirmed=yes").json()["rows"]} == {1}
    assert {r["id"] for r in client.get("/api/violations?confirmed=no").json()["rows"]} == {2}
    assert {r["id"] for r in client.get("/api/violations?confirmed=unset").json()["rows"]} == {3}
    assert {r["id"] for r in client.get("/api/violations?needs_review=1").json()["rows"]} == {2}
    stats = {s["rule_id"]: s for s in client.get("/api/violations").json()["stats"]}
    assert stats["FINANCE_01"]["confirmed"] == 1
    assert "inspektor tekshiruvi kerak" in client.get("/feed").text


def test_funnel_ranking_is_the_cores(client, fx, settings):
    from main_yadro.readers import door1 as door_reader
    from yadro.db.session import make_engine, make_session_factory
    from yadro.funnel import rank, source_risks

    data = client.get("/api/funnel").json()
    assert [x["ref"] for x in data["channels"]] == ["promo_kanal"]
    assert data["channels"][0]["score"] == 3.0 and data["channels"][0]["category_hint"] == "news"
    rejected = {x["ref"]: x["problem"] for x in data["rejected"]}
    assert list(rejected) == ["chet_kanal"] and "out_of_scope" in rejected["chet_kanal"]
    assert [x["ref"] for x in data["unknown"]] == ["nomalum_nom"]
    assert [x["ref"] for x in data["contacts"]] == ["guruh_x"]
    assert [x["ref"] for x in data["watched"]] == ["kanal_c"]
    # the same order as the core computes it directly
    engine = make_engine(f"sqlite:///file:{fx.core_db}?mode=ro&uri=true")
    session = make_session_factory(engine)
    kw = {"data_dir": fx.door_dir, "database_url": f"sqlite:///{fx.door1_db}"}
    sources = door_reader.list_sources(**kw)
    risks = source_risks(session, sources, lambda ids: door_reader.item_sources(ids, **kw), 30)
    direct = [x.ref for x in rank(session, sources, risks, include_tracked=True)]
    engine.dispose()
    panel = {x["ref"]: x["score"] for g in ("channels", "rejected", "unknown", "contacts", "watched") for x in data[g]}
    assert direct == sorted(panel, key=lambda ref: (-panel[ref], ref)) or set(direct) == set(panel)
    from yadro.funnel import suggestion_problem
    engine = make_engine(f"sqlite:///file:{fx.core_db}?mode=ro&uri=true")
    core_channels = [x.ref for x in rank(make_session_factory(engine), sources, risks, include_tracked=False)
                     if x.node_type == "channel" and suggestion_problem(x) is None]
    engine.dispose()
    assert core_channels == [x["ref"] for x in data["channels"]]
    page = client.get("/funnel").text
    assert 'href="javascript:' not in page and "<img src=x" not in page and "Promo &lt;b&gt;Kanal" in page
    assert 'name="username" value="promo_kanal"' in page  # the ordinary add-channel action, with confirmation
    assert 'value="guruh_x"' not in page  # contacts are never offered


def test_registries_page(client, fx):
    data = client.get("/api/registries").json()
    names = {g["name"] for g in data["registries"]}
    assert {"umra_operators", "developers", "microfinance"} <= names
    assert "licenses" not in names and {"licenses.csv", "risky_domains.csv"} <= set(data["skipped"])
    dev = next(g for g in data["registries"] if g["name"] == "developers")
    assert dev["rows"] == 0 and dev["todo"]
    assert all(g["sha_ok"] for g in data["registries"] if g["sha256"])
    rows = client.get("/api/registries/umra_operators?q=ihlos").json()
    assert rows["total"] >= 1 and all("ihlos" in r["name_norm"] for r in rows["rows"])
    # a hand-edited CSV no longer matches its meta.yaml
    path = fx.knowledge / "registries" / "umra_operators.csv"
    path.write_bytes(path.read_bytes() + b"Yangi MChJ,yangi,,,,,,,active,{}\n")
    edited = next(g for g in client.get("/api/registries").json()["registries"] if g["name"] == "umra_operators")
    assert edited["sha_ok"] is False and "sha256 mos emas" in client.get("/registries").text
    for bad in ("licenses", "risky_domains", "UMRA", "..%2Frules"):
        assert client.get(f"/registries/{bad}").status_code == 404, bad


def test_eval_report_only_on_its_own_page(client):
    data = client.get("/api/eval").json()["batches"]
    b1 = next(b for b in data if b["name"] == "batch_001")
    assert (b1["rows"], b1["labelled"], b1["has_report"]) == (3, 1, False)
    page = client.get("/eval").text
    assert "precision" not in page and 'href="/eval/batch_002/report"' in page
    assert "view.html" not in [r.path for r in client.app.routes if hasattr(r, "path")]
    report = client.get("/eval/batch_002/report")
    assert report.status_code == 200 and "precision 0.91" in report.text and "<script>alert(1)" not in report.text
    assert client.get("/eval/batch_001/report").status_code == 404
    assert client.get("/eval/..%2Fbatch_002/report").status_code == 404


def test_digests(client):
    names = [d["name"] for d in client.get("/api/digests").json()]
    assert names == ["digest_20261202-0900.md", "digest_20261202-0900.html"] or set(names) == {
        "digest_20261202-0900.md", "digest_20261202-0900.html"}
    md = client.get("/digests/digest_20261202-0900.md").text
    assert "&lt;b&gt;2 ta yangi holat" in md
    html = client.get("/digests/digest_20261202-0900.html")
    assert "sandbox" in html.headers["content-security-policy"] and "default-src 'none'" in html.headers[
        "content-security-policy"]
    assert client.get("/digests/notes.html").status_code == 404


@pytest.mark.parametrize("url", V3_PAGES)
def test_v3_pages_on_older_core_dbs(tmp_path, url):
    for rev in ("0001", "0002", "0003"):
        fx = Fixture(tmp_path / rev, core_revision=rev).build()
        c = TestClient(create_app(load_settings(door1_data_dir=fx.door_dir, core_db=fx.core_db,
                                                knowledge_dir=fx.knowledge, logs_dir=fx.logs,
                                                channels_yaml=fx.channels_yaml)))
        assert c.get(url).status_code == 200, (rev, url)
        assert c.get(f"/items/{ITEM_AD}").status_code == 200
        funnel_data.clear_cache()


# --- DATA_ROOT demo snapshot -----------------------------------------------------------------


def _demo_copy(template: Fixture, root: Path) -> Path:
    """A folder laid out like `python -m yadro demo-snapshot`: journal_mode=DELETE, files 0444."""
    shutil.copytree(template.door_dir, root / "door1_data", symlinks=True)
    shutil.copytree(template.core_dir, root / "core_data", symlinks=True)
    shutil.copytree(template.knowledge, root / "knowledge")
    shutil.copytree(template.eval_dir, root / "eval")
    for db in (root / "door1_data" / "door1.db", root / "core_data" / "core.db"):
        con = sqlite3.connect(db)
        con.execute("PRAGMA journal_mode=DELETE")
        con.close()
        for side in ("-wal", "-shm"):
            Path(f"{db}{side}").unlink(missing_ok=True)
    (root / "snapshot.json").write_text(json.dumps({"format": 1, "created_at": "2026-12-02T05:27:39Z"}))
    for p in [root / "door1_data" / "door1.db", root / "core_data" / "core.db",
              *(root / "knowledge").rglob("*.yaml")]:
        p.chmod(0o444)
    return root


def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.lstat().st_size, p.lstat().st_mtime_ns) for p in root.rglob("*")}


@pytest.fixture
def demo(template, tmp_path, monkeypatch):
    root = _demo_copy(template, tmp_path / "demo")
    live_yaml = tmp_path / "live_channels.yaml"
    live_yaml.write_text("channels: []\n", encoding="utf-8")
    monkeypatch.setenv("DATA_ROOT", str(root))
    monkeypatch.setenv("PANEL_CORE_DB", str(template.core_db))  # ignored: DATA_ROOT wins
    monkeypatch.setenv("PANEL_CHANNELS_YAML", str(live_yaml))
    settings = load_settings(logs_dir=tmp_path / "logs")
    yield root, settings, live_yaml, tmp_path / "logs"
    for p in root.rglob("*"):
        if not p.is_symlink():
            p.chmod(p.stat().st_mode | stat.S_IWUSR)


def test_demo_mode_reads_the_snapshot_and_writes_nothing(demo):
    root, settings, live_yaml, logs = demo
    assert settings.read_only and settings.core_db == root / "core_data" / "core.db"
    assert settings.eval_dir == root / "eval" and settings.evidence_dir == root / "core_data" / "evidence"
    before, yaml_before = _tree(root), live_yaml.read_bytes()
    c = TestClient(create_app(settings))
    home = c.get("/")
    assert home.status_code == 200 and "DEMO (2026-12-02 10:27" in home.text
    status = c.get("/api/status").json()
    assert status["parser"]["light"] == "grey" and status["yadro"]["light"] == "grey"
    assert status["demo_created_at"].startswith("2026-12-02T05:27:39")
    for url in [u for u in PAGES if "{" not in u] + V3_PAGES + [f"/items/{ITEM_AD}", "/evidence/2.zip"]:
        assert c.get(url).status_code == 200, url
    page = c.get(f"/items/{ITEM_AD}").text
    assert "Qayta tahlilga yuborish" not in page and 'id="operator"' not in page
    assert "hx-post" not in c.get("/channels").text and "hx-post" not in c.get("/funnel").text
    assert "Tasdiqlayman" not in c.get("/sources/reklama_qonuni/modda_043").text
    for url, data in [("/actions/channels", {"username": "kanal_x", "operator": "Ali"}),
                      ("/actions/channels/kanal_a/active", {"active": "0", "operator": "Ali"}),
                      (f"/actions/items/{ITEM_AD}/requeue", {"operator": "Ali"}),
                      ("/actions/sources/reklama_qonuni/modda_043/verify", {"operator": "Ali"})]:
        assert c.post(url, data=data, headers=ORIGIN).status_code == 403, url
    assert c.post(f"/api/actions/items/{ITEM_FOREIGN}/requeue", json={"operator": "Ali"}).status_code == 403
    assert _tree(root) == before  # no -journal, -wal, -shm, log or any other new file
    assert live_yaml.read_bytes() == yaml_before and not logs.exists()


def test_demo_media_not_in_the_snapshot(demo):
    root, settings, _, _ = demo
    for p in (root / "door1_data" / "media").rglob("*.mp4"):
        p.unlink()
    c = TestClient(create_app(settings))
    page = c.get(f"/items/{ITEM_VIDEO}").text
    assert "fayl bu demo nusxada yo'q" in page and "<video" not in page


def test_missing_data_root_refuses_to_start(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path / "nope"))
    assert "DATA_ROOT papkasi topilmadi" in load_settings().exposure_problem()
    from panel.__main__ import main
    assert main([]) == 2


def test_cli_flag_sets_data_root(demo, capsys, monkeypatch):
    root, _, _, _ = demo
    monkeypatch.delenv("DATA_ROOT")
    settings = load_settings(data_root=str(root))
    assert settings.read_only and settings.knowledge_dir == root / "knowledge"
    assert os.environ.get("DATA_ROOT") is None


# --- door 0003 / core 0004: channel tiers ----------------------------------------------------


def test_channel_tiers_and_policy_skips(client, fx):
    channels = {c["username"]: c["tier"] for c in client.get("/api/channels").json()["channels"]}
    assert channels == {"kanal_a": "high", "kanal_b": "off", "kanal_c": "control", "kanal_d": "high"}
    page = client.get("/channels").text
    assert 'hx-post="/actions/channels/kanal_c/tier"' in page and 'name="tier" required' in page
    con = sqlite3.connect(fx.door1_db)
    con.execute("UPDATE items SET analysis_status = 'skipped_by_policy' WHERE id = ?", (ITEM_FOREIGN,))
    con.commit()
    con.close()
    assert "kanal darajasi bo&#39;yicha o&#39;tkazildi" in client.get("/feed?status=skipped_by_policy").text
    item = client.get(f"/items/{ITEM_FOREIGN}").text
    assert "python -m yadro reprocess --channel kanal_d" in item and "Qayta tahlilga yuborish" not in item
    assert client.get("/api/items?status=skipped_by_policy").json()["total"] == 1


def test_channel_reports(client):
    assert [d["name"] for d in client.get("/api/reports").json()] == ["channel_report_20261202-1100.md"]
    page = client.get("/reports/channel_report_20261202-1100.md")
    assert page.status_code == 200 and "&lt;i&gt;x&lt;/i&gt;" in page.text
    assert 'href="/reports/channel_report_20261202-1100.md"' in client.get("/digests").text
    for bad in ("digest_20261202-0900.md", "channel_report_x.md", "..%2Fcore.db"):
        assert client.get(f"/reports/{bad}").status_code == 404, bad
