"""Registries: parsing the saved official pages and files, normalisation, store/load and matching.

Fixtures in tests/fixtures/registries/ are trimmed copies of the real pages and the real XLSX files
(markup unchanged); no network here."""

import csv
import hashlib
import io
import json
import zipfile
from datetime import date
from pathlib import Path

import pytest
import yaml

from yadro.config import RegistrySettings
from yadro.registries import NOT_FOUND, check_subject, load_registries, make_subject, review_reasons, scrub, umra_signal
from yadro.registries import sources as S
from yadro.registries.load import Registry, Row
from yadro.registries.match import strong_evidence
from yadro.registries.normalize import (domain_norm, iso_date, license_key, license_norm, name_norm, normalize_phone,
                                        phones_in, region_of, stir_norm)
from yadro.registries.store import COLUMNS, make_row, write_registry
from yadro.registries.xlsx import XlsxError, read_xlsx

FX = Path(__file__).parent / "fixtures" / "registries"
TODAY = date(2026, 12, 2)
CFG = RegistrySettings()
BANKS_URL = "https://cbu.uz/uz/credit-organizations/banks/head-offices/"
MFO_URL = "https://cbu.uz/uz/credit-organizations/microcredit/"
PAWN_URL = "https://cbu.uz/uz/credit-organizations/pawn-shops/"


def text(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


def extra(row) -> dict:
    return json.loads(row["extra"]) if isinstance(row, dict) else row.extra


@pytest.fixture(scope="module")
def umra_rows():
    rows, updated = S.parse_umra(text("umra_oz.html"))
    assert updated == "2026-10-29 15:17:44"
    return rows


@pytest.fixture(scope="module")
def crypto_rows():
    return S.parse_napp_erlsp(text("napp_erlsp_oz.html"), S.NAPP_URL)


def registries_from(tmp_path: Path, **lists) -> dict[str, Registry]:
    for name, rows in lists.items():
        write_registry(tmp_path, name, rows, {"title": name, "source_url": f"https://example.test/{name}",
                                              "fetched_at": "2026-12-02T08:00:00+00:00", "publisher": "example.test"})
    return load_registries(tmp_path)


def check(regs, service, **keys):
    return check_subject(regs, make_subject(service, **keys), CFG, today=TODAY)


# --- parsing: one test per registry ---------------------------------------------------------------

def test_umra_page_parses_fourteen_licensees_with_branches(umra_rows):
    assert len(umra_rows) == 14
    assert [r["name_raw"] for r in umra_rows][:2] == ["“Ihlos travel 1” MChJ", "“Yuksak travel Air” MChJ"]
    assert all(r["status"] == "active" and not r["stir"] and not r["license_no"] for r in umra_rows)
    first = umra_rows[0]
    assert (first["name_norm"], first["phones"], first["region"]) == ("ihlos travel 1", "+998979921311",
                                                                      "Andijon viloyati")
    by_name = {r["name_norm"]: r for r in umra_rows}
    hikmat = by_name["hikmat umra travel"]
    assert hikmat["phones"] == "+998555048888;+998951508788" and hikmat["region"] == "Toshkent shahri"
    assert [b["phones"] for b in extra(hikmat)["branches"]] == [["+998771098788"], ["+998771208788"],
                                                               ["+998774468788"]]
    assert len(extra(by_name["sofa marva tour"])["branches"]) == 5  # the 5th branch exists only in oz
    family = [p for b in extra(by_name["family mandarin"])["branches"] for p in b["phones"]]
    assert "+998975096666" in family  # one number is split across a <span> on the page
    safar = extra(by_name["safar time exclusive"])["branches"]  # card 12: no dash between address and phones
    assert safar[0]["phones"] == ["+998935502266", "+998502112266"] and "Uychi" in safar[0]["address"]
    centrum = extra(by_name["centrum holidays"])["branches"]
    assert centrum[-1]["phones"] == [] and "+99870066060" in centrum[-1]["raw"]  # 11-digit typo: kept raw only
    phones = {p for r in umra_rows for p in r["phones"].split(";") if p}
    phones |= {p for r in umra_rows for b in extra(r).get("branches", []) for p in b["phones"]}
    assert len(phones) == 46


def test_banks_list_detail_page_and_xlsx_join():
    cards = S.parse_cbu_bank_cards(text("cbu_banks_uz.html"), BANKS_URL)
    assert len(cards) == 35
    nbu = cards[0]
    assert nbu["href"] == BANKS_URL + "goss/nbu/" and nbu["license"] == "22, 15.02.2020" and nbu["website"] == "www.nbu.uz"
    detail = S.parse_cbu_bank_detail(text("cbu_bank_nbu.html"))
    assert detail == {"address": "100084, Toshkent shahri, Yunusobod tumani, Amir Temur ko‘chasi, 101",
                      "phone": "234-90-60", "helpline": "78-148-00-10", "license": "22, 15.02.2020",
                      "inn": "200836354", "email": "", "website": "www.nbu.uz"}
    xlsx = S.parse_cbu_banks_xlsx((FX / "cbu_banks.xlsx").read_bytes())
    assert len(xlsx) == 35 and not any(x["license"] in ("", "-") for x in xlsx)  # the Central Bank row is dropped
    details = {BANKS_URL + p: S.parse_cbu_bank_detail(text(f)) for p, f in (
        ("goss/nbu/", "cbu_bank_nbu.html"), ("ao/avobank/", "cbu_bank_avobank.html"),
        ("chb/kapital-bank/", "cbu_bank_kapital-bank.html"), ("inb/tenge/", "cbu_bank_tenge.html"))}
    rows = {r["name_norm"]: r for r in S.bank_rows(cards, details, xlsx)}
    assert len(rows) == 35 and all(r["stir"] for r in rows.values())
    n = rows["ozbekiston respublikasi tashqi iqtisodiy faoliyat milliy banki"]
    assert (n["stir"], n["license_no"], n["domains"]) == ("200836354", "22", "nbu.uz")
    assert n["phones"] == "+998781480010" and extra(n)["aliases"] == ["O‘zmilliybank"]
    assert extra(n)["phones_raw"] == ["234-90-60", "78-148-00-10"]  # no area code: kept raw, not guessed
    avo = rows["avo bank"]  # its detail page shows another bank's INN: the register file wins, the other is noted
    assert avo["stir"] == "207257279" and extra(avo)["inn_detail_page"] == "207246047"
    assert rows["kapitalbank"]["phones"] == "+998781484008"  # "1278" is a short number, not a phone
    brb = rows["biznesni rivojlantirish banki"]  # licence 77 on the page, 93 in the lagging file: joined by name
    assert brb["license_no"] == "77" and brb["stir"] == "206916313" and extra(brb)["xlsx_license"] == "93"
    assert rows["asaka"]["stir"] == "201589828"  # "Asaka" / "Asakabank": the licence join still holds


def test_microfinance_pages_and_pagination_links():
    p1 = text("cbu_microcredit_p1.html")
    cards = S.parse_cbu_departments(p1, MFO_URL)
    assert len(cards) == 15
    assert cards[0] == {"name": '"ADL MOLIYA MMT" masʼuliyati cheklangan jamiyat mikromoliya tashkiloti',
                        "href": MFO_URL + "3521973/", "address": "Toshkent shahri, Mirzo Ulugʻbek tumani, Ravnaq "
                        "koʻchasi, 21-uy", "license": "156, -", "inn": "312491104"}
    assert "utm_source" in p1  # the site's page cache adds it; it must not survive into the page URLs
    assert S.page_links(p1, MFO_URL) == {n: f"{MFO_URL}?PAGEN_1={n}" for n in (2, 3, 4, 5, 10)}
    p10 = text("cbu_microcredit_p10.html")
    assert len(S.parse_cbu_departments(p10, MFO_URL)) == 8
    assert sorted(S.page_links(p10, MFO_URL)) == [6, 7, 8, 9]
    rows = S.department_rows(cards + S.parse_cbu_departments(p10, MFO_URL) + cards)  # duplicates by card link
    assert len(rows) == 23
    kamkam = next(r for r in rows if "KAMKAM" in r["name_raw"])
    assert (kamkam["stir"], kamkam["license_no"], extra(kamkam)["license_date"]) == ("313078243", "166", "2026-07-29")
    assert kamkam["region"] == "Farg'ona viloyati"


def test_pawnshop_pages():
    p1 = S.parse_cbu_departments(text("cbu_pawnshops_p1.html"), PAWN_URL)
    p7 = S.parse_cbu_departments(text("cbu_pawnshops_p7.html"), PAWN_URL)
    assert len(p1) == 15 and len(p7) == 1
    assert sorted(S.page_links(text("cbu_pawnshops_p1.html"), PAWN_URL)) == [2, 3, 4, 5, 7]
    [billur] = S.department_rows(p7)
    assert billur["name_norm"] == "billur tong yulduzi lombard tashkiloti"
    assert (billur["stir"], billur["license_no"], billur["region"]) == ("207079849", "62", "Buxoro viloyati")


def test_payment_registers_with_the_stdlib_xlsx_reader():
    rows, sheet = S.parse_payment_orgs_xlsx((FX / "cbu_payment_orgs.xlsx").read_bytes())
    assert len(rows) == 51 and sheet == "01.04.2026"
    click = rows[0]  # "Сlick" starts with a Cyrillic С in the official file
    assert (click["name_norm"], click["license_no"], click["domains"]) == ("click", "1", "click.uz")
    assert extra(click)["license_date"] == "2020-03-28" and extra(click)["aliases"] == ["Сlick"]
    by_name = {r["name_norm"]: r for r in rows}
    assert extra(by_name["brio group"])["aliases"] == ["OSON"]
    assert by_name["raqamli hukumat loyihalarini boshqarish markazi"]["license_no"] == ""  # "-" in the file
    emoney = S.parse_e_money_xlsx((FX / "cbu_e_money.xlsx").read_bytes())
    assert len(emoney) == 12 and emoney[0]["name_norm"] == "oson" and extra(emoney[0])["start_date"] == "2022-10-11"
    operators, as_of = S.parse_payment_operators_xlsx((FX / "cbu_payment_operators.xlsx").read_bytes())
    assert as_of == "2025-10-30" and [r["license_no"] for r in operators] == ["1", "2", "4"]
    assert extra(operators[0])["aliases"] == ["UZCARD"] and operators[0]["domains"] == "uzcard.uz"


def test_crypto_register_keeps_suspended_and_terminated_licences(crypto_rows):
    assert len(crypto_rows) == 35
    counts = {}
    for r in crypto_rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    assert counts == {"active": 18, "suspended": 5, "terminated": 3, "expired": 9}
    by_license = {r["license_no"]: r for r in crypto_rows}
    express = by_license["CS0003"]
    assert express["status"] == "suspended" and extra(express)["suspended_from"] == "2026-06-01"
    assert extra(express)["suspended_until"] == "2026-12-01" and express["region"] == "Sirdaryo viloyati"
    kobea = by_license["CE0003"]
    assert kobea["status"] == "terminated" and kobea["phones"] == "+998954781010"
    assert extra(kobea)["register_table"] == "inactive"
    monetex = by_license["CS0021"]
    assert (monetex["name_norm"], monetex["domains"], extra(monetex)["license_display"]) == ("monetex", "monet-ex.com",
                                                                                            "CS #0021")
    assert extra(by_license["CS0015"])["license_pdf"].endswith("/crypto-assets/CS%200015.pdf")
    assert by_license["CS0015"]["domains"] == ""  # a gmail address is not the licensee's domain
    assert by_license["CE0005"]["status"] == "expired"  # superseded by a re-issued licence


def test_xlsx_reader_inline_strings_sparse_cells_and_errors():
    sheet = ('<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>Inline</t></is></c>'
             '</row><row r="3"><c r="B3"><v>44555</v></c></row></sheetData></worksheet>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   '<sheet name="Varaq" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
                   '2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/sharedStrings.xml", '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<si><r><t>Bo</t></r><r><t>sh</t></r><rPh><t>x</t></rPh></si></sst>')
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    name, rows = read_xlsx(buf.getvalue())
    assert name == "Varaq" and rows == [["Bosh", "", "Inline"], [], ["", "44555"]]
    assert iso_date(rows[2][1]) == "2021-12-25"
    with pytest.raises(XlsxError):
        read_xlsx(b"not a zip")


# --- normalisation --------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, norm", [
    ("“Hikmat Umra Travel” MChJ", "hikmat umra travel"),
    ("OOO «Ishonch Moliya»", "ishonch moliya"),
    ("Ишонч Молия МЧЖ", "ishonch moliya"),
    ('"Agrobank" aksiyadorlik tijorat banki', "agrobank"),
    ("“PAYME” AJ", "payme"),
    ("YaTT Karimov A.", "karimov a"),
    ("Sofa Marva tour LLC", "sofa marva tour"),
    ("“Raqamli hukumat” xususiy korxonasi", "raqamli hukumat"),
    ("Masʼuliyati cheklangan jamiyat “Real Dreams”", "real dreams"),
    ("“Сlick” AJ", "click"),  # Cyrillic С inside a Latin word
])
def test_name_norm_strips_quotes_and_legal_forms(raw, norm):
    assert name_norm(raw) == norm


def test_keys_are_normalised_like_the_door():
    assert normalize_phone("+998 97 992 13 11") == normalize_phone("97-992-13-11") == "+998979921311"
    assert normalize_phone("(71) 207-17-58") == "+998712071758"
    assert normalize_phone("+99870066060") is None and normalize_phone("1278") is None
    assert normalize_phone("12 345 67 89") is None  # no Uzbek operator or area code
    assert phones_in("Telefon: +998 90 162 11 11, +998 97 234 11 11") == ["+998901621111", "+998972341111"]
    assert domain_norm("https://www.Click.uz/ru/?x=1") == "click.uz" and domain_norm("-") is None
    assert domain_norm("support@asterium.uz") == "asterium.uz" and domain_norm("not a domain") is None
    assert stir_norm("313 029 912") == "313029912" and stir_norm("12345") is None
    assert license_norm("CS #0021") == "CS0021" and license_norm("№ 156") == "156" and license_norm("-") == ""
    assert license_key("CS #0021") == license_key("cs-21") == license_key("CS0021")
    assert iso_date("28.03.2020 y.") == "2020-03-28" and iso_date("2026-yil 14-oktabr") == "2026-10-14"
    assert iso_date("08.01.1900") is None and iso_date("-") is None and iso_date("45416") == "2024-05-04"


@pytest.mark.parametrize("address, region", [
    ("Toshkent shahar, Mirobod tumani, A.Temur shox ko‘chasi 43-uy", "Toshkent shahri"),
    ("100125, Toshkent shahri, Mirzo Ulugʻbek tumani", "Toshkent shahri"),
    ("Toshkent viloyati, Chinoz tumani, Qozi MFY", "Toshkent viloyati"),
    ("Namangan viloyati, Namangan shahar, A.Navoiy ko‘chasi 2/1-uy", "Namangan viloyati"),
    ("Farg’ona viloyati, Qo’qon shahar", "Farg'ona viloyati"),
    ("Тошкент шаҳри, Яккасарой тумани", "Toshkent shahri"),
    ("Nukus shahri, Doslik guzari", "Qoraqalpog'iston Respublikasi"),
    ("", ""),
])
def test_region_comes_from_the_address(address, region):
    assert region_of(address) == region


# --- store / load ---------------------------------------------------------------------------------

def test_store_writes_fixed_columns_and_meta_with_sha256(tmp_path, umra_rows):
    path, meta = write_registry(tmp_path, "umra_operators", umra_rows, {
        "title": "Umra", "source_url": S.UMRA_URL, "source_page": S.UMRA_URL, "fetched_at": "2026-12-02T08:00:00+00:00",
        "raw_sha256": "ab" * 32, "parser": S.PARSER_VERSION, "notes": ["x"], "verified": True})
    data = path.read_bytes()
    assert next(csv.reader(io.StringIO(data.decode()))) == list(COLUMNS)
    meta_file = yaml.safe_load((tmp_path / "registries" / "umra_operators.meta.yaml").read_text())
    assert meta_file == meta and list(meta_file)[:12] == ["name", "title", "source_url", "source_page", "fetched_at",
                                                          "row_count", "sha256", "raw_sha256", "parser", "verified",
                                                          "todo", "notes"]
    assert meta_file["row_count"] == 14 and meta_file["sha256"] == hashlib.sha256(data).hexdigest()
    assert meta_file["verified"] is False and meta_file["todo"] is None  # only a person may set verified
    reg = load_registries(tmp_path)["umra_operators"]
    assert len(reg.rows) == 14 and reg.services == ("umra",) and reg.fetched_at == "2026-12-02T08:00:00+00:00"
    hikmat = next(r for r in reg.rows if r.name_norm == "hikmat umra travel")
    assert "+998771098788" in hikmat.branch_phones and hikmat.stored()["phones"] == "+998555048888;+998951508788"


def test_load_is_cached_and_follows_rewrites(tmp_path):
    first = registries_from(tmp_path, banks=[make_row(name_raw="Alpha Bank", stir="200000001")])
    assert load_registries(tmp_path) is first
    second = registries_from(tmp_path, banks=[make_row(name_raw="Alpha Bank", stir="200000001"),
                                              make_row(name_raw="Beta Bank", stir="200000002")])
    assert second is not first and len(second["banks"].rows) == 2


def test_legacy_hand_filled_files_still_load(tmp_path):
    reg_dir = tmp_path / "registries"
    reg_dir.mkdir()
    (reg_dir / "licenses.csv").write_text(
        "company_name,stir,license_type,license_no,valid_until,source_url,aliases\n"
        "\"Ishonch Moliya\" MChJ,301234567,mikromoliya,MF-0012,2027-01-01,https://example.test,ishonchmoliya.uz\n"
        "Baraka Umra,302222222,umra,U-7,2025-01-01,https://example.test,@barakaumra|Baraka Hajj\n")
    (reg_dir / "developers.csv").write_text("company_name,stir,registry_no,projects,region,source_url,aliases\n")
    (reg_dir / "risky_domains.csv").write_text("domain,category,note,source_url,observed_at,verified\n")
    regs = load_registries(tmp_path)
    assert set(regs) == {"licenses", "developers"}  # risky_domains.csv is not a licence registry
    lic = regs["licenses"]
    assert lic.legacy and lic.services == ("mfo", "umra") and lic.publisher == "example.test"
    assert [r.name_raw for r in lic.rows_for("mfo")] == ["Ishonch Moliya MChJ"]
    assert lic.rows_for("mfo")[0].domains == ("ishonchmoliya.uz",) and lic.rows_for("mfo")[0].license_no == "MF0012"
    assert not regs["developers"].usable_for("developer")
    by_reg = {c.registry: c for c in check(regs, "umra", advertiser_name="Baraka Hajj")}
    assert by_reg["umra_operators"].details["reason"] == "registry_unavailable"  # not fetched here
    c = by_reg["licenses"]  # found by an alias; that licence ran out in 2025
    assert (c.result, c.key_type, c.details["status"]) == ("expired", "name", "expired")


# --- matching -------------------------------------------------------------------------------------

@pytest.fixture
def regs(tmp_path, umra_rows, crypto_rows):
    pay, _ = S.parse_payment_orgs_xlsx((FX / "cbu_payment_orgs.xlsx").read_bytes())
    emoney = S.parse_e_money_xlsx((FX / "cbu_e_money.xlsx").read_bytes())
    banks = S.bank_rows(S.parse_cbu_bank_cards(text("cbu_banks_uz.html"), BANKS_URL), {},
                        S.parse_cbu_banks_xlsx((FX / "cbu_banks.xlsx").read_bytes()))
    lombard = [make_row(name_raw="“Baraka Tour Andijon” MChJ", stir="300000001", license_no="1"),
               make_row(name_raw="“Baraka Tour Samarqand” MChJ", stir="300000002", license_no="2"),
               make_row(name_raw="“Oltin Garov” MChJ", stir="300000003", license_no="3",
                        license_valid_until="2025-06-30")]
    return registries_from(tmp_path, umra_operators=umra_rows, crypto_providers=crypto_rows, payment_orgs=pay,
                           e_money_systems=emoney, banks=banks, pawnshops=lombard)


def test_match_by_stir(regs):
    [c] = check(regs, "bank", stirs=["200 836 354"], advertiser_name="Milliy bank")
    assert (c.result, c.key_type, c.confidence, c.method, c.needs_review) == ("match", "stir", 1.0, "exact", False)
    assert c.row.license_no == "22" and c.fact().startswith("Reyestr tekshiruvi (banks, example.test, 2026-12-02 "
                                                            "holatiga): STIR '200836354' bo'yicha topildi")


def test_match_by_licence_number_from_the_licence_text(regs):
    [c] = check(regs, "crypto", license_text="Litsenziya CS #0021", advertiser_name="Monetex")
    assert (c.result, c.key_type, c.key_value, c.confidence) == ("match", "license_no", "CS0021", 1.0)
    assert c.row.name_norm == "monetex" and not c.needs_review
    assert make_subject("crypto", license_text="litsenziya bor 2024-yildan").license_nos == []


def test_match_by_phone_including_branch_phones(regs):
    [main] = check(regs, "umra", phones=["+998 55 504 88 88"])
    assert (main.result, main.key_type, main.method, main.confidence) == ("match", "phone", "exact", 0.9)
    [branch] = check(regs, "umra", phones=["77 446 87 88"], advertiser_name="Umra safari")
    assert (branch.result, branch.method, branch.row.name_norm) == ("match", "branch", "hikmat umra travel")
    assert branch.needs_review is False and branch.reason() is None


def test_match_by_domain_and_cover_of_the_other_payment_registers(regs):
    checks = check(regs, "payment", urls=["https://www.payme.uz/uz/pay?x=1"], domains=["t.me"])
    by_reg = {c.registry: c for c in checks}
    assert set(by_reg) == {"payment_orgs", "e_money_systems", "payment_system_operators"}
    pay = by_reg["payment_orgs"]
    assert (pay.result, pay.key_type, pay.key_value, pay.confidence) == ("match", "domain", "payme.uz", 0.9)
    # Found in one register of the service: misses in the others need no person.
    assert by_reg["e_money_systems"].result == "no_match" and not by_reg["e_money_systems"].needs_review
    assert by_reg["payment_system_operators"].details["reason"] == "registry_unavailable"
    assert not by_reg["payment_system_operators"].needs_review and review_reasons(checks) == []


def test_match_by_name_exact_fuzzy_and_candidate(regs):
    [exact] = check(regs, "umra", advertiser_name="Hikmat Umra Travel MChJ")
    assert (exact.result, exact.key_type, exact.method, exact.confidence) == ("match", "name", "exact", 1.0)
    [fuzzy] = check(regs, "umra", advertiser_name="Hikmat Umra Travell")
    assert fuzzy.result == "match" and fuzzy.method == "fuzzy" and 0.92 <= fuzzy.confidence < 1.0
    [near] = check(regs, "umra", advertiser_name="Hikmat Umrah Trevel")
    assert near.result == "no_match" and near.needs_review and near.details["candidate"]["name_raw"] == \
        "“Hikmat Umra Travel” MChJ"
    assert 80 <= near.details["candidate"]["score"] < 92 and "moslik uchun yetarli emas" in near.fact()
    [generic] = check(regs, "umra", advertiser_name="Umra Travel")  # only generic words: names nobody
    assert generic.result == "no_match" and generic.details["name_too_generic"]


def test_a_name_inside_one_registered_name_never_clears_the_advertiser(regs):
    # "Travel Air" is only part of "Yuksak travel Air": a person must look, the post is not cleared
    [c] = check(regs, "umra", advertiser_name="Travel Air")
    assert (c.result, c.needs_review) == ("no_match", True)
    assert c.details["candidate"]["name_raw"].startswith("“Yuksak travel Air”")
    assert c.details["candidate"]["partial_name"] is True
    [generic] = check(regs, "umra", advertiser_name="Umra Travel")
    assert (generic.result, generic.details.get("name_too_generic")) == ("no_match", True)
    [exact] = check(regs, "umra", advertiser_name="Yuksak Travel Air")
    assert (exact.result, exact.key_type) == ("match", "name")


def test_ambiguous_when_two_organisations_fit(regs):
    [c] = check(regs, "lombard", advertiser_name="Baraka Tour")
    assert (c.result, c.needs_review, c.row, c.confidence) == ("ambiguous", True, None, None)
    assert {x["name_raw"] for x in c.details["candidates"]} == {"“Baraka Tour Andijon” MChJ",
                                                                 "“Baraka Tour Samarqand” MChJ"}
    assert c.reason() == "lombard: reyestrda bir nechta mos yozuv" and "aniq emas" in c.fact()
    [one] = check(regs, "lombard", advertiser_name="Baraka Tour Samarqand")
    assert one.result == "match" and one.row.stir == "300000002"


def test_expired_suspended_and_terminated_licences(regs):
    [lapsed] = check(regs, "lombard", stirs=["300000003"])
    assert (lapsed.result, lapsed.matched, lapsed.needs_review, lapsed.details["status"]) == ("expired", True, True,
                                                                                               "expired")
    [suspended] = check(regs, "crypto", license_nos=["CS-0003"])
    assert suspended.result == "expired" and suspended.details["status"] == "suspended"
    assert suspended.reason() == "kripto: litsenziya amal qilmaydi (to'xtatib turilgan)"
    [revoked] = check(regs, "crypto", advertiser_name="Kobea Group")
    assert revoked.result == "expired" and revoked.details["status"] == "terminated"
    # One organisation with an active and an inactive licence: the active one decides.
    [asterium] = check(regs, "crypto", advertiser_name="ASTERIUM")
    assert asterium.result == "match" and asterium.row.status == "active"
    assert strong_evidence([lapsed]) and strong_evidence([suspended]) and not strong_evidence([revoked])


def test_not_applicable_cases(tmp_path, regs):
    [none] = check(regs, "none", advertiser_name="Hikmat Umra Travel")
    assert (none.result, none.registry, none.needs_review) == ("not_applicable", "-", False)
    [medical] = check(regs, "medical", advertiser_name="Shifo klinikasi")
    assert medical.result == "not_applicable" and medical.details["reason"] == "no_registry_for_service"
    assert not medical.needs_review
    [missing] = check(regs, "mfo", advertiser_name="Ishonch Moliya")  # microfinance.csv was never fetched
    assert missing.result == "not_applicable" and missing.details["reason"] == "registry_unavailable"
    assert missing.needs_review and missing.reason() == "mikromoliya: reyestr mavjud emas, tekshirilmadi (microfinance)"
    write_registry(tmp_path, "developers", [], {"title": "dev", "todo": "ochiq ro'yxat topilmadi"})
    [todo] = check(load_registries(tmp_path), "developer", advertiser_name="Yangi Shahar")
    assert todo.result == "not_applicable" and todo.needs_review and todo.details["todo"] == "ochiq ro'yxat topilmadi"


def test_no_match_is_a_review_signal_never_a_verdict(regs):
    checks = check(regs, "umra", advertiser_name="Barakat Safar Travel", phones=["+998 90 123 45 67"])
    [c] = checks
    assert (c.result, c.matched, c.needs_review, c.key_type, c.confidence) == ("no_match", False, True, None, None)
    assert c.details["keys_tried"] == ["phone", "name"] and c.details["key_values"]["phone"] == "+998901234567"
    assert NOT_FOUND in c.fact() and "Bu litsenziya yo'qligini anglatmaydi" in c.fact()
    assert review_reasons(checks) == ["umra: rasmiy ro'yxatda topilmadi"]
    assert umra_signal(checks) == "umra: rasmiy ro'yxatda topilmadi" and not strong_evidence(checks)
    cols = c.columns()
    assert (cols["entity_type"], cols["entity_value"], cols["matched"], cols["result"]) == (
        "company_name", "Barakat Safar Travel", False, "no_match")
    assert cols["registry_fetched_at"] == "2026-12-02T08:00:00+00:00" and len(cols["registry_sha256"]) == 64
    assert cols["match_details"]["source_url"] == "https://example.test/umra_operators"
    everything = " ".join([c.fact(), c.reason(), json.dumps(cols, ensure_ascii=False)]).lower()
    assert "litsenziyasiz" not in everything


def test_a_stir_from_the_post_that_the_list_lacks_is_strong_evidence(regs):
    [miss] = check(regs, "bank", stirs=["299999999"], advertiser_name="Noma'lum Bank Plus")
    assert miss.result == "no_match" and strong_evidence([miss])
    [mixed] = check(regs, "bank", stirs=["299999999"], advertiser_name="Kapitalbank")
    assert mixed.result == "match" and mixed.key_type == "name" and mixed.needs_review
    assert mixed.details["reason"] == "strong_key_not_found" and "STIR" in mixed.reason()


def test_scrub_rewrites_the_forbidden_wording():
    assert scrub("Kompaniya litsenziyasiz ishlaydi; Litsenziyasizligi aniq.") == (
        "Kompaniya litsenziyasi rasmiy ro'yxatda topilmagan ishlaydi; litsenziyasi rasmiy ro'yxatda topilmagan aniq.")
    assert scrub(None) is None


def test_row_activity_by_date():
    row = Row(name_raw="X", name_norm="x", status="active", license_valid_until="2026-12-01")
    assert not row.active_on(TODAY) and row.active_on(date(2026, 12, 1))
    assert not Row(name_raw="Y", name_norm="y", status="suspended").active_on(TODAY)
