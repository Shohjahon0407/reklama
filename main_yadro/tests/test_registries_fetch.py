"""registry fetch / list / check over httpx.MockTransport serving the saved official pages (no network)."""

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
import yaml

from yadro.__main__ import main
from yadro.commands import registry_cmd
from yadro.registries import load_registries
from yadro.registries import sources as S
from yadro.registries.store import COLUMNS, make_row, write_registry

FX = Path(__file__).parent / "fixtures" / "registries"
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
BANKS = "https://cbu.uz/uz/credit-organizations/banks/head-offices/"
MFO = "https://cbu.uz/uz/credit-organizations/microcredit/"
PAWN = "https://cbu.uz/uz/credit-organizations/pawn-shops/"
PAY_PAGE = "https://cbu.uz/uz/payment-systems/registers/payment-organizations/"
OPS_PAGE = "https://cbu.uz/uz/payment-systems/registers/operators-of-payment-systems/"
PAY_XLSX = "https://cbu.uz/upload/medialibrary/fff/rtamji9zen57mvmbnnsefvpyyw3iy4w9/To_lov_tashkilotlari_Reyestri.xlsx"
EMONEY_XLSX = ("https://cbu.uz/upload/medialibrary/8c1/os8dkf124k79ineg1os0n48ndl80ztqe/"
               "Elektron_pullar_tizimi_reyestri.xlsx")
OPS_XLSX = ("https://cbu.uz/upload/medialibrary/868/5qenh64xq6yxan8ql29tjbi29vfs6rjw/"
            "To_lov_tizimlari_operatorlarining_Reyestri.xlsx")
BANKS_XLSX = "https://cbu.uz/upload/iblock/cfc/po5assi1u6vshvdb8ryvwjkh78o0491g/Tijorat_banklarining_bosh_ofislari.xlsx"

ROUTES = {
    S.UMRA_URL: "umra_oz.html",
    S.CBU_HOME: "cbu_home_uz.html",
    S.NAPP_URL: "napp_erlsp_oz.html",
    BANKS: "cbu_banks_uz.html",
    BANKS + "goss/nbu/": "cbu_bank_nbu.html",
    BANKS + "ao/avobank/": "cbu_bank_avobank.html",
    BANKS + "chb/kapital-bank/": "cbu_bank_kapital-bank.html",
    BANKS + "inb/tenge/": "cbu_bank_tenge.html",
    BANKS_XLSX: "cbu_banks.xlsx",
    MFO: "cbu_microcredit_p1.html",
    **{f"{MFO}?PAGEN_1={n}": "cbu_microcredit_p1.html" for n in range(2, 6)},
    **{f"{MFO}?PAGEN_1={n}": "cbu_microcredit_p10.html" for n in range(6, 11)},
    PAWN: "cbu_pawnshops_p1.html",
    **{f"{PAWN}?PAGEN_1={n}": "cbu_pawnshops_p1.html" for n in range(2, 7)},
    f"{PAWN}?PAGEN_1=7": "cbu_pawnshops_p7.html",
    PAY_PAGE: "cbu_payment_organizations_uz.html",
    PAY_XLSX: "cbu_payment_orgs.xlsx",
    EMONEY_XLSX: "cbu_e_money.xlsx",
    OPS_PAGE: "cbu_payment_operators_uz.html",
    OPS_XLSX: "cbu_payment_operators.xlsx",
}


class Site:
    """The official sites as a MockTransport; a fake clock checks the per-host spacing of requests."""

    def __init__(self, overrides: dict | None = None):
        self.routes = {**ROUTES, **(overrides or {})}
        self.t = 0.0
        self.sleeps: list[float] = []
        self.requests: list[tuple[str, float]] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds

    def clock(self) -> float:
        return self.t

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert request.url.host in ("gov.uz", "cbu.uz", "napp.uz"), url
        assert "yadro-registry" in request.headers["user-agent"]
        self.requests.append((url, self.t))
        target = self.routes.get(url)
        if isinstance(target, httpx.Response):
            return target
        if target is None:
            return httpx.Response(404, text="not found")
        ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if target.endswith(".xlsx") \
            else "text/html; charset=UTF-8"
        return httpx.Response(200, content=(FX / target).read_bytes(), headers={"content-type": ctype})

    def fetcher(self, min_interval: float = 1.0) -> S.Fetcher:
        return S.Fetcher(5.0, min_interval, transport=httpx.MockTransport(self.handler), sleep=self.sleep,
                         clock=self.clock)

    def urls(self) -> list[str]:
        return [u for u, _ in self.requests]


def fetch(settings, site: Site, *names: str, force: bool = False):
    f = site.fetcher(settings.registries.min_interval_sec)
    try:
        return S.fetch_registries(settings, list(names), fetcher=f, now=NOW, force=force)
    finally:
        f.close()


def meta_of(settings, name: str) -> dict:
    return yaml.safe_load((settings.knowledge_dir / "registries" / f"{name}.meta.yaml").read_text())


def test_fetch_umra_writes_csv_meta_and_raw_copy(settings):
    site = Site()
    [r] = fetch(settings, site, "umra_operators")
    assert (r.status, r.rows, r.source_url, r.fetched_at) == ("ok", 14, S.UMRA_URL, "2026-12-02T08:00:00+00:00")
    csv_bytes = (settings.knowledge_dir / "registries" / "umra_operators.csv").read_bytes()
    assert csv_bytes.decode().splitlines()[0] == ",".join(COLUMNS)
    meta = meta_of(settings, "umra_operators")
    raw = (FX / "umra_oz.html").read_bytes()
    assert meta["name"] == "umra_operators" and meta["source_url"] == meta["source_page"] == S.UMRA_URL
    assert meta["fetched_at"] == "2026-12-02T08:00:00+00:00" and meta["row_count"] == 14
    assert meta["sha256"] == hashlib.sha256(csv_bytes).hexdigest()
    assert meta["raw_sha256"] == hashlib.sha256(raw).hexdigest() and meta["parser"] == S.PARSER_VERSION
    assert meta["verified"] is False and meta["todo"] is None and meta["as_of"] == "2026-10-29 15:17:44"
    cache = settings.core_data_dir / "registry_cache" / "umra_operators"
    assert (cache / "20261202T080000Z.html").read_bytes() == raw
    manifest = json.loads((cache / "20261202T080000Z.manifest.json").read_text())
    assert manifest[0]["url"] == S.UMRA_URL and manifest[0]["sha256"] == meta["raw_sha256"]
    assert meta["raw_files"][0]["file"] == "registry_cache/umra_operators/20261202T080000Z.html"
    reg = load_registries(settings.knowledge_dir)["umra_operators"]
    assert len(reg.rows) == 14 and reg.sha256 == meta["sha256"] and reg.publisher.startswith("gov.uz")


def test_fetch_follows_the_cbu_menu_and_every_page_link_politely(settings):
    site = Site()
    [r] = fetch(settings, site, "microfinance")
    assert (r.status, r.rows, r.source_url) == ("ok", 23, MFO)  # pages 2-9 repeat cards: deduplicated by link
    urls = site.urls()  # page numbers become known only from the links on pages already read
    assert urls[:2] == [S.CBU_HOME, MFO] and sorted(urls[2:]) == sorted(f"{MFO}?PAGEN_1={n}" for n in range(2, 11))
    assert meta_of(settings, "microfinance")["source_page"] == S.CBU_HOME
    times = [t for _, t in site.requests]
    assert all(b - a >= settings.registries.min_interval_sec for a, b in zip(times, times[1:]))
    [p] = fetch(settings, Site(), "pawnshops")
    assert (p.status, p.rows) == ("ok", 16)


def test_fetch_payment_registers_discovers_the_xlsx_links(settings):
    site = Site()
    reports = fetch(settings, site, "payment_orgs", "e_money_systems", "payment_system_operators")
    assert [(r.name, r.status, r.rows) for r in reports] == [("payment_orgs", "ok", 51), ("e_money_systems", "ok", 12),
                                                             ("payment_system_operators", "ok", 3)]
    assert [r.source_url for r in reports] == [PAY_XLSX, EMONEY_XLSX, OPS_XLSX]
    assert site.urls().count(S.CBU_HOME) == 1 and site.urls().count(PAY_PAGE) == 1  # pages reused within a run
    meta = meta_of(settings, "payment_system_operators")
    assert meta["source_page"] == OPS_PAGE and meta["as_of"] == "2025-10-30"
    regs = load_registries(settings.knowledge_dir)
    assert regs["payment_orgs"].services == ("payment",) and len(regs["e_money_systems"].rows) == 12


def test_fetch_banks_with_detail_pages(settings):
    [r] = fetch(settings, Site(), "banks")
    assert (r.status, r.rows, r.source_url) == ("ok", 35, BANKS)
    assert any("31 ta bank sahifasi olinmadi" in n for n in r.notes)  # only four detail pages are saved
    rows = {x.name_norm: x for x in load_registries(settings.knowledge_dir)["banks"].rows}
    assert all(x.stir for x in rows.values())
    assert rows["avo bank"].phones == ("+998788887887",) and rows["avo bank"].domains == ("avobank.uz",)


def test_fetch_crypto_register(settings):
    [r] = fetch(settings, Site(), "crypto_providers")
    assert (r.status, r.rows, r.source_url) == ("ok", 35, S.NAPP_URL)
    statuses = [x.status for x in load_registries(settings.knowledge_dir)["crypto_providers"].rows]
    assert statuses.count("suspended") == 5 and statuses.count("terminated") == 3


def test_developers_is_a_todo_with_a_header_only_csv(settings):
    site = Site()
    [r] = fetch(settings, site, "developers")
    assert (r.status, r.rows, r.message) == ("todo", 0, S.DEVELOPERS_TODO) and site.requests == []
    assert (settings.knowledge_dir / "registries" / "developers.csv").read_text() == ",".join(COLUMNS) + "\n"
    meta = meta_of(settings, "developers")
    assert meta["todo"] == S.DEVELOPERS_TODO and meta["row_count"] == 0 and meta["verified"] is False
    assert "litsenziyasiz" not in S.DEVELOPERS_TODO
    reg = load_registries(settings.knowledge_dir)["developers"]
    assert reg.todo and not reg.usable_for("developer")


def test_a_failed_fetch_keeps_the_previous_files(settings):
    fetch(settings, Site(), "umra_operators")
    reg_dir = settings.knowledge_dir / "registries"
    before = {p.name: p.read_bytes() for p in reg_dir.glob("umra_operators.*")}
    [r] = fetch(settings, Site({S.UMRA_URL: httpx.Response(503, text="busy")}), "umra_operators")
    assert r.status == "failed" and "HTTP 503" in r.message
    soft404 = httpx.Response(200, text="<html>NEXT_HTTP_ERROR_FALLBACK;404 topilmadi</html>")
    [r] = fetch(settings, Site({S.UMRA_URL: soft404}), "umra_operators")
    assert r.status == "failed" and "soft 404" in r.message
    [r] = fetch(settings, Site({S.NAPP_URL: httpx.Response(200, text="<html><body>bo'sh</body></html>")}),
                "crypto_providers")
    assert r.status == "failed" and not (reg_dir / "crypto_providers.csv").exists()
    assert {p.name: p.read_bytes() for p in reg_dir.glob("umra_operators.*")} == before


def test_a_list_that_suddenly_shrinks_is_kept_unless_forced(settings):
    write_registry(settings.knowledge_dir, "umra_operators",
                   [make_row(name_raw=f"Operator {n}") for n in range(40)], {"title": "old"})
    [r] = fetch(settings, Site(), "umra_operators")
    assert r.status == "failed" and "oldingi ro'yxatda 40" in r.message
    assert meta_of(settings, "umra_operators")["row_count"] == 40
    [r] = fetch(settings, Site(), "umra_operators", force=True)
    assert r.status == "ok" and meta_of(settings, "umra_operators")["row_count"] == 14


# --- CLI ------------------------------------------------------------------------------------------

@pytest.fixture
def cli(tmp_path, settings, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({"core_data_dir": str(settings.core_data_dir),
                                    "knowledge_dir": str(settings.knowledge_dir), "llm": {"provider": "mock"}}))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    for var in ("YADRO_CORE_DB_URL", "DATA_ROOT", "DOOR1_DATA_DIR"):
        monkeypatch.delenv(var, raising=False)

    def offline(settings_, names, force=False):
        f = Site().fetcher(0)
        try:
            return S.fetch_registries(settings_, names, fetcher=f, now=NOW, force=force)
        finally:
            f.close()

    monkeypatch.setattr(registry_cmd, "fetch_registries", offline)
    return main


def test_cli_fetch_list_and_check(cli, capsys):
    assert cli(["registry", "fetch", "umra_operators"]) == 0
    out = capsys.readouterr().out
    assert re.search(rf"^ok +umra_operators +14 qator +{re.escape(S.UMRA_URL)} +"
                     r"\(fetched_at 2026-12-02T08:00:00\+00:00\)$", out, re.M)
    assert cli(["registry", "fetch", "developers"]) == 0
    assert re.search(r"^TODO +developers +0 qator +PQ-4732", capsys.readouterr().out, re.M)
    assert cli(["registry", "fetch"]) == 2

    assert cli(["registry", "list"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"^umra_operators +14 qator +ok ", out, re.M) and re.search(r"^developers +0 qator +TODO", out, re.M)
    assert "verified=false" in out and re.search(r"^banks +- qator +yuklanmagan", out, re.M)

    assert cli(["registry", "check", "--service", "umra", "--phone", "+998 90 123 45 67", "--name", "Barakat Safar"]) == 0
    out = capsys.readouterr().out
    assert "umra_operators: no_match needs_review=true" in out and "rasmiy ro'yxatda topilmadi" in out
    assert "needs_review: true (umra: rasmiy ro'yxatda topilmadi)" in out and "xavf darajasi: kamida high" in out
    assert "litsenziyasiz" not in out.lower()

    assert cli(["registry", "check", "--service", "umra", "--phone", "77 446 87 88"]) == 0
    out = capsys.readouterr().out
    assert "umra_operators: match kalit=phone '+998774468788' ishonch=0.9 needs_review=false" in out
    assert "“Hikmat Umra Travel” MChJ" in out and "needs_review: false" in out and "kamida high" not in out

    assert cli(["registry", "check", "--service", "developer", "--name", "Yangi Shahar"]) == 0
    out = capsys.readouterr().out
    assert "developers: not_applicable needs_review=true" in out and "ro'yxat mavjud emas yoki bo'sh" in out


def test_cli_fetch_is_refused_on_a_read_only_snapshot(cli, tmp_path, monkeypatch, capsys):
    snap = tmp_path / "snapshot"
    (snap / "knowledge" / "registries").mkdir(parents=True)
    monkeypatch.setenv("DATA_ROOT", str(snap))
    assert cli(["registry", "fetch", "--all"]) == 2
    assert "faqat o'qish uchun" in capsys.readouterr().err
    assert not any((snap / "knowledge" / "registries").iterdir())
    assert cli(["registry", "list"]) == 0  # reading is fine there
    assert urlsplit(S.UMRA_URL).hostname == "gov.uz"
