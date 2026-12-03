import shutil
from datetime import datetime, timezone

import pytest
import yaml

from yadro.knowledge import (
    KnowledgeError,
    check_knowledge,
    knowledge_version,
    load_knowledge,
    load_sources,
    mark_source_verified,
)
from yadro_testkit import write_knowledge

AT = datetime(2026, 12, 2, 10, 30, tzinfo=timezone.utc)


def errors(root, **kw):
    return [p for p in check_knowledge(root, **kw) if p.level == "error"]


def test_fixture_knowledge_is_valid(tmp_path):
    root = write_knowledge(tmp_path / "k")
    assert errors(root) == []
    k = load_knowledge(root)
    assert set(k.categories) == {"GAMBLING", "FINANCE", "LANGUAGE_CURRENCY"}
    assert k.category_codes()[-1] == "OTHER"
    assert k.rules["FINANCE_01"].category == "FINANCE"
    # unverified sources are warnings, errors only in strict mode
    assert [p for p in check_knowledge(root) if "not verified" in p.message]
    assert errors(root, strict=True)


def edit_rule(root, code, **changes):
    path = root / "rules" / f"{code}.yaml"
    data = yaml.safe_load(path.read_text())
    data["rules"][0].update(changes)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def test_broken_regex_and_unknown_source(tmp_path):
    root = write_knowledge(tmp_path / "k")
    edit_rule(root, "GAMBLING", signals=["(unclosed"], source_refs=["reklama_qonuni/modda_999"])
    msgs = " | ".join(str(p) for p in errors(root))
    assert "bad regex" in msgs and "unknown source" in msgs


def test_signal_tests_and_cyrillic_signals(tmp_path):
    root = write_knowledge(tmp_path / "k")
    edit_rule(root, "FINANCE", signals=[r"\bkredit\b", "кредит"],
              signal_tests={"positive": ["Tezkor KREDIT"], "negative": ["kredit karta yangiliklari"]})
    msgs = " | ".join(str(p) for p in errors(root))
    assert "Cyrillic" in msgs
    assert "negative signal test matches" in msgs


def test_bad_ids_and_unknown_feature(tmp_path):
    root = write_knowledge(tmp_path / "k")
    edit_rule(root, "FINANCE", id="FIN_1", features=["telepathy"], always_check_in=["NOPE"])
    msgs = " | ".join(str(p) for p in errors(root))
    assert "must look like FINANCE_01" in msgs and "unknown feature" in msgs and "unknown category" in msgs


def test_extra_fields_are_rejected(tmp_path):
    root = write_knowledge(tmp_path / "k")
    edit_rule(root, "FINANCE", sevrity="high")
    assert errors(root)


def test_text_sha_mismatch(tmp_path):
    root = write_knowledge(tmp_path / "k")
    p = root / "sources" / "reklama_qonuni" / "modda_046.yaml"
    data = yaml.safe_load(p.read_text())
    data["text_sha256"] = "0" * 64
    p.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert any("text_sha256" in p.message for p in errors(root))


def test_leakage_against_labels(tmp_path):
    root = write_knowledge(tmp_path / "k")
    edit_rule(root, "FINANCE", examples_violation=["Smartfonlar 0% ga nasiya, 12 oyga faqat bugun!"])
    labels = tmp_path / "labels.csv"
    labels.write_text("item_id,text\nx,\"Faqat bugun: smartfonlar 0% ga nasiya, 12 oyga faqat bugun! Batafsil\"\n")
    assert any("labelled evaluation item" in p.message for p in errors(root, labels_path=labels))


GOOD_PRECEDENT = {"name": "Fayz Tour Travel", "kind": "company", "platform": None, "category": "LICENSE_REGISTRY",
                  "decision_date": "2026-02-20", "source_url": "https://www.spot.uz/ru/2026/02/20/umra-fines/",
                  "active": True, "verified": False}


def write_precedents(root, text: str):
    (root / "precedents").mkdir(exist_ok=True)
    (root / "precedents" / "fines.yaml").write_text(text, encoding="utf-8")


def test_precedent_files_are_validated(tmp_path):
    root = write_knowledge(tmp_path / "k")
    bad = [
        {**GOOD_PRECEDENT, "name": 2024},
        {**GOOD_PRECEDENT, "name": "Sayohat kanali", "kind": "channel"},
        {**GOOD_PRECEDENT, "name": "Http manba", "source_url": "http://example.uz/a"},
        {**GOOD_PRECEDENT, "name": "Manbasiz", "source_url": None},
        {**GOOD_PRECEDENT, "name": "Tasdiq yo'q", "verified": "no"},
        {k: v for k, v in GOOD_PRECEDENT.items() if k != "verified"} | {"name": "Tasdiq maydonisiz"},
        {**GOOD_PRECEDENT, "name": "Faollik matn", "active": "yes"},
        "faqat matn",
    ]
    rows = [GOOD_PRECEDENT, {k: v for k, v in GOOD_PRECEDENT.items() if k != "active"} | {"decision_date": None}]
    write_precedents(root, yaml.safe_dump({"precedents": rows + bad}, allow_unicode=True, sort_keys=False)
                     + "- {name: Sanasi qo'shtirnoqsiz, kind: page, decision_date: 2025-10-16, "
                       "source_url: 'https://uz.kursiv.media/x', verified: false}\n")
    found = [(p.where, p.message) for p in errors(root) if p.where.startswith("precedents/")]
    assert all(where.startswith("precedents/fines.yaml#") for where, _ in found)
    msgs = " | ".join(f"{w}: {m}" for w, m in found)
    assert "#3: name must be a non-empty string, got 2024" in msgs
    assert "#4 (Sayohat kanali): kind must be company or page, got 'channel'" in msgs
    assert "#5 (Http manba): source_url must be an https URL" in msgs and "#6 (Manbasiz): source_url" in msgs
    assert "#7 (Tasdiq yo'q): verified must be true or false" in msgs
    assert "#8 (Tasdiq maydonisiz): verified must be true or false, got None" in msgs
    assert "#9 (Faollik matn): active must be true or false" in msgs
    assert "#10: a precedent must be a mapping" in msgs
    assert "#11 (Sanasi qo'shtirnoqsiz): decision_date must be a string (quote it) or null" in msgs
    assert not [w for w, _ in found if w.startswith(("precedents/fines.yaml#1 ", "precedents/fines.yaml#2 "))]
    assert len(found) == 9
    with pytest.raises(KnowledgeError, match="precedents/fines.yaml#4"):
        load_knowledge(root)

    for text in ("precedents: {name: x}\n", "- name: x\n", "precedents: [\n"):
        write_precedents(root, text)
        assert [p.where for p in errors(root)] == ["precedents/fines.yaml"], text
    write_precedents(root, yaml.safe_dump({"precedents": [GOOD_PRECEDENT]}))
    assert errors(root) == [] and load_knowledge(root).rules


def test_version_changes_with_content(tmp_path):
    root = write_knowledge(tmp_path / "k")
    v1 = knowledge_version(root)
    edit_rule(root, "FINANCE", question="Yangi savol?")
    assert knowledge_version(root) != v1


def test_real_knowledge_base_passes_rules_check():
    """CI guard: the shipped rules and sources must always validate (regexes, refs, signal tests)."""
    from yadro.config import YADRO_ROOT

    root = YADRO_ROOT / "knowledge"
    # every eval/batch_*/labels.csv, as `rules check` reads them: no exported post is a rule example
    assert [p for p in check_knowledge(root, labels_path=YADRO_ROOT / "eval") if p.level == "error"] == []
    k = load_knowledge(root)
    assert {"GAMBLING", "FINANCE", "LANGUAGE_CURRENCY", "PROHIBITED_GOODS", "LICENSE_REGISTRY"} <= set(k.categories)
    assert all(3 <= sum(r.category == c for r in k.rules.values()) <= 8 for c in k.categories)
    assert not [s for s in k.sources.values() if s.is_todo]


def test_verify_source_writes_only_the_three_fields(tmp_path):
    root = write_knowledge(tmp_path / "k")
    path = root / "sources" / "reklama_qonuni" / "modda_016.yaml"
    old = path.read_text().splitlines(keepends=True)
    version = knowledge_version(root)

    mark_source_verified(root, "reklama_qonuni/modda_016", "  Ali   Valiyev ", now=AT)

    new = path.read_text().splitlines(keepends=True)
    i = old.index("verified: false\n")
    assert new[:i] == old[:i]
    assert new[i:i + 3] == ["verified: true\n", "verified_at: '2026-12-02T10:30:00+00:00'\n",
                            "verified_by: Ali Valiyev\n"]
    assert new[i + 3:] == old[i + 1:]
    s = load_sources(root)["reklama_qonuni/modda_016"]
    assert (s.verified, s.verified_at, s.verified_by) == (True, "2026-12-02T10:30:00+00:00", "Ali Valiyev")
    assert knowledge_version(root) == version
    assert not [p for p in check_knowledge(root) if "modda_016" in p.where]
    with pytest.raises(KnowledgeError, match="already verified"):
        mark_source_verified(root, "reklama_qonuni/modda_016", "Boshqa odam", now=AT)


def test_version_still_follows_the_source_text(tmp_path):
    root = write_knowledge(tmp_path / "k")
    v1 = knowledge_version(root)
    path = root / "sources" / "reklama_qonuni" / "modda_046.yaml"
    data = yaml.safe_load(path.read_text())
    data["text"] += " Qo'shimcha xatboshi."
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    assert knowledge_version(root) != v1


@pytest.mark.parametrize("ref", ["reklama_qonuni/modda_999", "../rules/FINANCE", "reklama_qonuni/../../rules/FINANCE",
                                 "/etc/passwd", "manifest"])
def test_verify_refuses_anything_but_a_source_file(tmp_path, ref):
    root = write_knowledge(tmp_path / "k")
    (root / "sources" / "manifest.yaml").write_text("documents: []\n")
    with pytest.raises(KnowledgeError, match="unknown source"):
        mark_source_verified(root, ref, "Ali", now=AT)


def test_verify_needs_a_name(tmp_path):
    root = write_knowledge(tmp_path / "k")
    for name in ["", "   ", "x\x07y", "x" * 101]:
        with pytest.raises(KnowledgeError, match="name"):
            mark_source_verified(root, "reklama_qonuni/modda_016", name, now=AT)
    mark_source_verified(root, "reklama_qonuni/modda_016", "Ali\nValiyev", now=AT)
    assert load_sources(root)["reklama_qonuni/modda_016"].verified_by == "Ali Valiyev"


def test_verifying_every_shipped_source_keeps_them_byte_for_byte(tmp_path):
    """The real lex.uz files: only `verified:` becomes three lines, rules_version does not move."""
    from yadro.config import YADRO_ROOT

    root = tmp_path / "knowledge"
    shutil.copytree(YADRO_ROOT / "knowledge", root)
    version = knowledge_version(root)
    refs = sorted(load_sources(root))
    assert len(refs) == 25  # 27-modda (TV) and 32-34, 36, 37 (medicines, energy drinks) added for door 2
    for ref in refs:
        path = root / "sources" / f"{ref}.yaml"
        old = path.read_bytes()
        if yaml.safe_load(old).get("verified"):
            continue
        mark_source_verified(root, ref, "Tekshiruvchi", now=AT)
        new = path.read_bytes()
        line = b"verified: false\n"
        assert old.count(line) == 1
        assert new == old.replace(line, b"verified: true\nverified_at: '2026-12-02T10:30:00+00:00'\n"
                                        b"verified_by: Tekshiruvchi\n")
    assert knowledge_version(root) == version
    k = load_knowledge(root)
    assert all(s.verified for s in k.sources.values())
    assert k.version == version
