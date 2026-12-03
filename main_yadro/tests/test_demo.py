"""demo-snapshot: a self-contained copy that the core (DATA_ROOT) and the admin panel open read-only and offline.

Everything runs in tmp_path: a "live" door and core are seeded there (mock provider), never the real data.
"""

import asyncio
import gzip
import hashlib
import json
import logging
import shlex
import socket
import sqlite3
import stat
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from alembic import command

from main_yadro.readers import door1
from yadro import config, demo
from yadro.__main__ import main
from yadro.app import setup_logging
from yadro.config import load_settings
from yadro.db.session import alembic_config, upgrade_db
from yadro_testkit import jpeg, write_knowledge
from tier_helpers import all_sources_high  # noqa: F401 (fixture)

# These tests predate channel tiers: every test source is high (analysed in full).
pytestmark = pytest.mark.usefixtures("all_sources_high")

NOW = datetime(2026, 12, 2, 7, 30, 15, tzinfo=timezone.utc)
STAMP = "20261202-073015Z"
# Seeded and analysed in this order, so analysis ids 1..5 follow it.
POSTS = {
    "weather": ("Toshkentda ertaga yomg'ir yog'adi, deydi o'zgidromet", [(90, 90, 90)]),
    "shop": ("Yangi do'kon ochildi, narxlar 50 000 so'mdan. Reklama", [(30, 30, 200), (120, 120, 30)]),
    "nasiya": ("Smartfonlar 0% ga nasiya! Reklama", []),
    "1xbet": ("1XBET promokod: SUPER777 — 100% bonus! Reklama", [(30, 200, 30)]),
    "melbet": ("MELBET promokod: BONUS100 — 200% bonus! Reklama", [(200, 30, 30)]),
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_state(root: Path) -> dict[str, tuple]:
    """Every file and folder under root: content hash, mode and mtime (a folder's mtime moves when an
    entry is created or removed in it, even a temporary one)."""
    out = {".": ("dir", root.stat().st_mode, root.stat().st_mtime_ns)}
    for p in sorted(root.rglob("*")):
        st = p.stat()
        out[p.relative_to(root).as_posix()] = (sha(p) if p.is_file() else "dir", st.st_mode, st.st_mtime_ns)
    return out


def ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)


def copy_kw(snap: Path) -> dict:
    return {"data_dir": snap / "door1_data", "database_url": f"sqlite:///{snap / 'door1_data' / 'door1.db'}"}


def add_page(door, item_ids: list[str], name: str) -> str:
    """A gzipped page copy as the parser stores it (page_sha256 is of the uncompressed page)."""
    html = f"<html><body>t.me/s/testkanal {name}</body></html>".encode()
    rel = f"snapshots/pages/2026/12/02/{name}.html.gz"
    path = door.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(html))
    con = door.con()
    for item_id in item_ids:
        con.execute("UPDATE snapshots SET page_path = ?, page_sha256 = ? WHERE item_id = ?",
                    (rel, hashlib.sha256(html).hexdigest(), item_id))
    con.commit()
    con.close()
    return rel


def add_evidence(core_data: Path, analysis_id: int, item_id: str) -> str:
    """An older evidence_index row whose files are gone, then the current package (folder + zip)."""
    rel = f"evidence/telegram/{item_id}/a{analysis_id}"
    folder = core_data / rel
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"analysis_id": analysis_id, "item_id": item_id}))
    (folder / "post.txt").write_text(POSTS["melbet"][0], encoding="utf-8")
    zip_path = core_data / f"{rel}.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        for f in sorted(folder.iterdir()):
            z.write(f, f.name)
    con = sqlite3.connect(core_data / "core.db")
    for path, zip_rel, digest in ((f"{rel}-old", f"{rel}-old.zip", "0" * 64), (rel, f"{rel}.zip", sha(zip_path))):
        con.execute("INSERT INTO evidence_index (analysis_id, gate, item_id, created_at, path, zip_path, zip_sha256, "
                    "manifest_sha256, size_bytes, files, risk_level, post_deleted) "
                    "VALUES (?, 'telegram', ?, '2026-12-02 07:00:00', ?, ?, ?, ?, 0, 2, 'high', 0)",
                    (analysis_id, item_id, path, zip_rel, digest, sha(folder / "manifest.json")))
    con.commit()
    con.close()
    return f"{rel}.zip"


@pytest.fixture
def live(app, door, settings):
    """A live-like door and core in tmp_path: five analysed posts (2 high, 1 medium, 2 none), page copies,
    an evidence package, eval labels, and three media rows the snapshot must refuse to copy."""
    items = {key: door.add_item(text, images=[jpeg(c) for c in colours]) for key, (text, colours) in POSTS.items()}

    async def analyse():
        for item in door1.load_items(list(items.values()), data_dir=door.root):
            await app.pipeline.analyze(item, trigger="queue")

    asyncio.run(analyse())
    with closing(sqlite3.connect(settings.core_data_dir / "core.db")) as con:
        by_item = dict(con.execute("SELECT item_id, id FROM current_analyses"))
    analyses = {key: by_item[item_id] for key, item_id in items.items()}

    media = {key: [m for m in door1.item_media(item_id, data_dir=door.root) if m["status"] == "stored"]
             for key, item_id in items.items()}
    (door.root / media["1xbet"][0]["local_path"]).write_bytes(b"not the stored image")  # hash mismatch
    (door.root / media["shop"][1]["local_path"]).unlink()  # file missing
    con = door.con()
    con.execute("INSERT INTO media (item_id, type, local_path, sha256, mime, position, status, meta) "
                "VALUES (?, 'image', '../../outside.jpg', 'x', 'image/jpeg', 9, 'stored', '{}')", (items["melbet"],))
    con.commit()
    con.close()

    shared_page = add_page(door, [items["melbet"], items["1xbet"]], "kanal-page-1")
    other_page = add_page(door, [items["weather"]], "kanal-page-2")
    evidence_zip = add_evidence(settings.core_data_dir, analyses["melbet"], items["melbet"])
    settings.eval_dir.mkdir()
    (settings.eval_dir / "labels.csv").write_text("item_id,is_ad\nx,1\n", encoding="utf-8")
    return SimpleNamespace(items=items, analyses=analyses, media=media, shared_page=shared_page,
                           other_page=other_page, evidence_zip=evidence_zip, door=door, settings=settings)


@pytest.fixture
def offline(monkeypatch) -> list:
    """No network: every connect or name lookup is recorded and refused."""
    attempts: list = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("network is disabled in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return attempts


@pytest.fixture
def root_logging():
    """setup_logging() replaces the root logger's handlers; pytest's are put back afterwards."""
    root = logging.getLogger()
    level, handlers = root.level, list(root.handlers)
    yield root
    for h in list(root.handlers):
        root.removeHandler(h)
        if h not in handlers:
            h.close()
    for h in handlers:
        root.addHandler(h)
    root.setLevel(level)


@pytest.fixture
def no_dotenv(monkeypatch, tmp_path):
    """load_settings() must not pull the real main_yadro/.env (API keys, bot token) into this process."""
    monkeypatch.setattr(config, "ENV_PATH", tmp_path / "no.env")


def own_handlers(root: logging.Logger) -> list[logging.Handler]:
    return [h for h in root.handlers if getattr(h, "_yadro_handler", False)]


def snapshot(live, tmp_path, **kw) -> Path:
    return Path(demo.make_snapshot(live.settings, out_root=tmp_path / "demo", top=4, now=NOW, **kw)["path"])


def test_selection_high_then_medium_then_categories_round_robin():
    C = demo.Candidate
    cands = [C(1, "a", "none"), C(2, "b", "high", ("GAMBLING",)), C(3, "c", "medium", ("FINANCE",), "out_of_scope"),
             C(4, "d", "medium", ("FINANCE",)), C(5, "e", "high", ("GAMBLING",), "out_of_scope"),
             C(6, "f", "high", ("GAMBLING",)), C(7, "g", "low", ("FINANCE", "GAMBLING")),
             C(8, "h", "none", ("FINANCE",)), C(9, "i", "none", ("OTHER",)), C(10, "j", None, ("OTHER",)),
             C(11, "k", "none")]
    picks = demo.select_analyses(cands, 50)
    # high, then medium: in-scope newest first, out_of_scope after; then one per category per round
    # (FINANCE, GAMBLING, OTHER, uncategorised last), low before none, each analysis once.
    assert [p.candidate.analysis_id for p in picks] == [6, 2, 5, 4, 3, 7, 9, 11, 8, 10, 1]
    assert [p.reason for p in picks[4:8]] == ["medium", "category:FINANCE", "category:OTHER", "category:-"]
    assert [p.candidate.analysis_id for p in demo.select_analyses(cands, 2)] == [6, 2]
    assert [p.candidate.analysis_id for p in demo.select_analyses(cands, 7)] == [6, 2, 5, 4, 3, 7, 9]
    assert demo.select_analyses(cands, 0) == []
    assert demo.select_analyses(cands, 50) == picks  # deterministic


def test_snapshot_layout_databases_and_material(live, tmp_path):
    src_door, src_core = live.door.path, live.settings.core_data_dir / "core.db"
    before = {src_door: sha(src_door), src_core: sha(src_core)}
    s = demo.make_snapshot(live.settings, out_root=tmp_path / "demo", top=4, now=NOW)
    snap = tmp_path / "demo" / STAMP
    assert s["path"] == str(snap) and sorted(p.name for p in snap.parent.iterdir()) == [STAMP]
    assert {p.name for p in snap.iterdir()} == {"door1_data", "core_data", "knowledge", "eval", "README.md",
                                               "snapshot.json", ".gitignore"}
    assert {src_door: sha(src_door), src_core: sha(src_core)} == before  # sources untouched

    a = live.analyses
    assert s["analysis_ids"] == [a["melbet"], a["1xbet"], a["nasiya"], a["shop"]]
    assert [x["reason"] for x in s["selected"]] == ["high", "high", "medium", "category:OTHER"]
    assert s["selected"][0]["url"].startswith("https://t.me/testkanal/")
    assert s["counts"]["by_reason"] == {"high": 2, "medium": 1, "category_samples": 1}

    head, _ = demo.core_head()
    for rel, name in (("door1_data/door1.db", "door1"), ("core_data/core.db", "core")):
        db = snap / rel
        assert stat.S_IMODE(db.stat().st_mode) == 0o444
        assert not Path(f"{db}-wal").exists() and not Path(f"{db}-shm").exists()
        with closing(ro(db)) as con:
            assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        info = s["databases"][name]
        assert info["sha256"] == sha(db) and info["integrity_check"] == "ok" and info["journal_mode"] == "delete"
    assert s["alembic"]["core"] == head and s["databases"]["core"]["upgraded_from"] is None
    assert s["databases"]["door1"]["items"] == 5 and s["databases"]["core"]["current_analyses"] == 5
    assert list(s["databases"]["core"]["risk_levels"].items()) == [("high", 2), ("medium", 1), ("none", 2)]
    with closing(ro(snap / "core_data" / "core.db")) as con:
        assert con.execute("SELECT COUNT(*) FROM analyses").fetchone()[0] == 5

    # Media: stored files of the selected items, byte for byte; nothing of unselected items or bad rows.
    kw = copy_kw(snap)
    copied = {m["local_path"]: m["sha256"] for key in ("melbet", "shop")
              for m in door1.item_media(live.items[key], **kw) if m["status"] == "stored"
              and m["local_path"] in (live.media["melbet"][0]["local_path"], live.media["shop"][0]["local_path"])}
    assert len(copied) == 2
    for rel, digest in copied.items():
        assert sha(snap / "door1_data" / rel) == digest
    media_files = {p.relative_to(snap / "door1_data").as_posix() for p in (snap / "door1_data" / "media").rglob("*")
                   if p.is_file()}
    assert media_files == set(copied)
    assert not (snap / "door1_data" / "../../outside.jpg").resolve().exists()  # where a naive copy would land
    problems = sorted((p["item_id"], p["problem"].split(" ")[0]) for p in s["skipped"]["problems"])
    assert problems == sorted([(live.items["1xbet"], "sha256"), (live.items["shop"], "file"),
                               (live.items["melbet"], "path")])
    assert s["counts"]["media_files"] == 2 and s["skipped"]["size_cap"]["files"] == 0

    # Page copies: the shared page once, verified through its gzip content; the unselected one not at all.
    page = snap / "door1_data" / live.shared_page
    with closing(ro(snap / "door1_data" / "door1.db")) as con:
        want = con.execute("SELECT DISTINCT page_sha256 FROM snapshots WHERE page_path = ?",
                           (live.shared_page,)).fetchall()
    assert [(hashlib.sha256(gzip.decompress(page.read_bytes())).hexdigest(),)] == want
    assert not (snap / "door1_data" / live.other_page).exists() and s["counts"]["page_copies"] == 1

    # Evidence: the newest package of the selected analysis (folder + zip, zip hash checked).
    assert s["evidence_zips"] == [live.evidence_zip] and s["counts"]["evidence_packages"] == 1
    zip_copy = snap / "core_data" / live.evidence_zip
    assert sha(zip_copy) == sha(live.settings.core_data_dir / live.evidence_zip)
    folder = live.evidence_zip.removesuffix(".zip")
    assert sorted(p.name for p in (snap / "core_data" / folder).iterdir()) == ["manifest.json", "post.txt"]

    # knowledge/ and eval/ whole; README and snapshot.json describe it.
    src_knowledge = {p.relative_to(live.settings.knowledge_dir).as_posix(): sha(p)
                     for p in live.settings.knowledge_dir.rglob("*") if p.is_file()}
    assert {p.relative_to(snap / "knowledge").as_posix(): sha(p)
            for p in (snap / "knowledge").rglob("*") if p.is_file()} == src_knowledge
    assert (snap / "eval" / "labels.csv").read_text(encoding="utf-8").startswith("item_id")
    assert json.loads((snap / "snapshot.json").read_text(encoding="utf-8")) == json.loads(json.dumps(s))
    assert s["created_at"] == "2026-12-02T07:30:15Z" and s["sources"]["door1_db"] == str(src_door.resolve())
    readme = (snap / "README.md").read_text(encoding="utf-8")
    for line in (f"DATA_ROOT={snap} python -m yadro stats", f"DATA_ROOT={snap} python -m yadro stats --costs",
                 f"DATA_ROOT={snap} python -m yadro suggest-channels",
                 f"DATA_ROOT={snap} python -m yadro digest --since 7d",
                 f"DATA_ROOT={snap} python -m yadro registry list",
                 f"DATA_ROOT={snap} python -m yadro evidence verify {snap}/core_data/{live.evidence_zip}",
                 f"DATA_ROOT={snap} python -m panel", "2026-12-02 07:30:15 UTC", "high 2, medium 1"):
        assert line in readme, line
    assert (snap / ".gitignore").read_text() == "*\n"


def test_size_cap_leaves_files_out_but_keeps_databases(live, tmp_path):
    first = demo.make_snapshot(live.settings, out_root=tmp_path / "a", top=4, now=NOW)
    fixed = sum(first["sizes"][k] for k in ("door1_db", "core_db", "knowledge", "eval"))
    s = demo.make_snapshot(live.settings, out_root=tmp_path / "b", top=4, now=NOW,
                           max_size_gb=(fixed + 1) / demo.GB)
    snap = Path(s["path"])
    assert s["counts"]["media_files"] == s["counts"]["page_copies"] == s["counts"]["evidence_packages"] == 0
    cap = s["skipped"]["size_cap"]
    assert cap["by_kind"]["media"] >= 2 and cap["by_kind"]["page"] == 1 and cap["by_kind"]["evidence"] == 1
    assert cap["files"] == len(cap["list"]) and cap["bytes"] > 0
    assert not (snap / "door1_data" / "media").exists() and not (snap / "core_data" / "evidence").exists()
    for db in (snap / "door1_data" / "door1.db", snap / "core_data" / "core.db"):
        with closing(ro(db)) as con:
            assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert (snap / "knowledge" / "rules").is_dir()
    assert "Hajm chegarasi tufayli" in (snap / "README.md").read_text(encoding="utf-8")


def test_core_runs_on_the_snapshot_read_only_and_offline(live, tmp_path, monkeypatch, offline, capsys, root_logging,
                                                         no_dotenv):
    snap = snapshot(live, tmp_path)
    state = tree_state(snap)
    bogus = tmp_path / "live-data-elsewhere"
    monkeypatch.setenv("DATA_ROOT", str(snap))
    monkeypatch.delenv("YADRO_SETTINGS", raising=False)
    # DATA_ROOT wins over every variable that could lead back to live data.
    monkeypatch.setenv("DOOR1_DATABASE_URL", f"sqlite:///{bogus / 'door1.db'}")
    monkeypatch.setenv("DOOR1_DATA_DIR", str(bogus))
    monkeypatch.setenv("YADRO_CORE_DB_URL", f"sqlite:///{bogus / 'core.db'}")
    capsys.readouterr()

    assert main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "door statuses: {'pending': 5}" in out and "('high', 2)" in out and "('medium', 1)" in out
    assert main(["stats", "--costs"]) == 0
    assert "Kunlik xarajat" in capsys.readouterr().out
    assert main(["suggest-channels"]) == 0
    assert "Kuzatuvga nomzod kanallar" in capsys.readouterr().out
    assert main(["costs"]) == 0
    capsys.readouterr()
    for argv in (["run-once"], ["scope"], ["demo-snapshot"], ["suggest-channels", "--probe"], ["funnel", "rebuild"],
                 ["analyze", live.items["melbet"]]):
        assert main(argv) == 2, argv
        assert "read-only snapshot" in capsys.readouterr().err
    with pytest.raises(demo.DemoError):
        demo.make_snapshot(load_settings(), out_root=tmp_path / "again")
    setup_logging(load_settings())  # what long-running commands call first: console only, no log file
    assert [type(h) for h in own_handlers(root_logging)] == [logging.StreamHandler]

    assert tree_state(snap) == state
    assert offline == [] and not bogus.exists() and not (tmp_path / "again").exists()


def test_check_stays_offline_on_a_snapshot(live, tmp_path, monkeypatch, offline, capsys, no_dotenv):
    snap = snapshot(live, tmp_path)
    state = tree_state(snap)
    monkeypatch.setenv("DATA_ROOT", str(snap))
    monkeypatch.delenv("YADRO_SETTINGS", raising=False)  # the shipped settings.yaml: provider gemini
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")  # with a key the live check lists models online
    capsys.readouterr()
    for argv in (["check"], ["check", "--ping"]):
        assert main(argv) == 0, argv
        out = capsys.readouterr().out
        assert f"core.db: sqlite:///file:{snap}/core_data/core.db?mode=ro" in out
        assert "knowledge: 3 rules" in out and "online checks skipped (model list" in out
        assert "model gemini" not in out and "ping" not in out.replace("--ping", "")
    assert "(model list, --ping)" in out
    assert tree_state(snap) == state and offline == []


def test_check_never_prints_a_database_password(tmp_path, monkeypatch, capsys, no_dotenv):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({"core_data_dir": str(tmp_path / "core_data"), "llm": {"provider": "mock"},
                                    "knowledge_dir": str(write_knowledge(tmp_path / "knowledge"))}))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    monkeypatch.delenv("DATA_ROOT", raising=False)
    monkeypatch.setenv("YADRO_CORE_DB_URL", "postgresql://yadro:s3cret-pw@db.local/core")
    assert main(["check"]) == 0
    out = capsys.readouterr().out
    assert "core.db: postgresql://yadro:***@db.local/core" in out and "s3cret" not in out
    monkeypatch.setenv("YADRO_CORE_DB_URL", "::not a url::")
    assert main(["check"]) == 1 and "core.db: not a valid database URL" in capsys.readouterr().out


def test_setup_logging_closes_its_own_handlers_and_keeps_others(settings, tmp_path, caplog, root_logging):
    setup_logging(settings)
    first = own_handlers(root_logging)
    assert sorted(type(h).__name__ for h in first) == ["RotatingFileHandler", "StreamHandler"]
    log_file = next(h for h in first if isinstance(h, logging.FileHandler))
    setup_logging(settings)
    assert log_file.stream is None and not set(first) & set(root_logging.handlers)  # closed, not leaked
    assert caplog.handler in root_logging.handlers  # pytest's capture keeps working
    logging.getLogger("yadro.test").warning("still captured")
    assert "still captured" in caplog.text
    assert "still captured" in (settings.logs_dir / "yadro.log").read_text(encoding="utf-8")

    snap = tmp_path / "snap"  # DATA_ROOT: console only, nothing written
    setup_logging(settings.model_copy(update={"read_only": True, "core_data_dir": snap / "core_data"}))
    assert [type(h) for h in own_handlers(root_logging)] == [logging.StreamHandler] and not snap.exists()


def test_panel_opens_the_snapshot_offline(live, tmp_path, monkeypatch, offline):
    try:
        from fastapi.testclient import TestClient
        from panel.app import create_app
        from panel.settings import load_settings as panel_settings
    except ImportError as e:
        pytest.skip(f"the admin panel is not importable in this environment: {e}")
    snap = snapshot(live, tmp_path)
    state = tree_state(snap)
    # The variables the panel reads today (it has no DATA_ROOT yet); its action journal goes elsewhere.
    for var in ("PANEL_CHANNELS_YAML", "PANEL_HOST", "PANEL_PORT", "PANEL_USER", "PANEL_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PANEL_DOOR1_DATA_DIR", str(snap / "door1_data"))
    monkeypatch.setenv("PANEL_CORE_DB", str(snap / "core_data" / "core.db"))
    monkeypatch.setenv("PANEL_KNOWLEDGE_DIR", str(snap / "knowledge"))
    monkeypatch.setenv("PANEL_LOGS_DIR", str(tmp_path / "panel-logs"))
    client = TestClient(create_app(panel_settings()))

    home = client.get("/")
    assert home.status_code == 200 and "Yadro" in home.text and "Telegram skani" in home.text
    status_page = client.get("/system-status")
    assert status_page.status_code == 200 and "Yadro" in status_page.text and "Parser" in status_page.text
    item = client.get(f"/items/{live.items['melbet']}")
    assert item.status_code == 200 and "MELBET promokod" in item.text
    feed = client.get("/feed?risk=high")
    assert feed.status_code == 200 and "2 ta post" in feed.text
    image = live.media["melbet"][0]["local_path"].removeprefix("media/")
    got = client.get(f"/media/{image}")
    assert got.status_code == 200 and got.content == (snap / "door1_data" / "media" / image).read_bytes()
    assert client.get(f"/media/{live.media['weather'][0]['local_path'].removeprefix('media/')}").status_code == 404

    assert tree_state(snap) == state
    assert offline == [] and not (tmp_path / "panel-logs").exists()


def test_cli_demo_snapshot(live, tmp_path, monkeypatch, capsys, root_logging, no_dotenv):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({"core_data_dir": str(live.settings.core_data_dir),
                                    "knowledge_dir": str(live.settings.knowledge_dir),
                                    "doors": {"telegram": {"data_dir": str(live.door.root)}}}))
    monkeypatch.setenv("YADRO_SETTINGS", str(path))
    monkeypatch.delenv("DATA_ROOT", raising=False)
    out = tmp_path / "demo"
    assert main(["demo-snapshot", "--top", "3", "--max-size-gb", "1", "--out", str(out)]) == 0
    text = capsys.readouterr().out
    [snap] = list(out.iterdir())
    assert f"Demo nusxa tayyor: {snap}" in text and "tahlillar: 3 (high 2, medium 1, toifa namunalari 0)" in text
    assert f"DATA_ROOT={snap} python -m yadro stats" in text and (snap / "README.md").is_file()
    assert json.loads((snap / "snapshot.json").read_text(encoding="utf-8"))["limits"] == {"top": 3, "max_size_gb": 1.0}

    for bad in (["--top", "-1"], ["--max-size-gb", "0"]):
        with pytest.raises(SystemExit) as e:
            main(["demo-snapshot", *bad])
        assert e.value.code == 2
    capsys.readouterr()
    assert main(["demo-snapshot", "--out", str(live.door.root / "demo")]) == 1
    assert "inside door1_data" in capsys.readouterr().err and not (live.door.root / "demo").exists()


def test_copy_is_consistent_while_a_writer_holds_the_database(tmp_path):
    src = tmp_path / "live.db"
    writer = sqlite3.connect(src, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")  # committed rows stay in the -wal file only
    writer.execute("CREATE TABLE t (x INTEGER)")
    writer.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(1, 101)])
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t VALUES (999)")  # not committed while the copy is made
    try:
        info = demo.copy_database(src, tmp_path / "copy.db")
    finally:
        writer.execute("ROLLBACK")
    with closing(ro(tmp_path / "copy.db")) as con:
        assert con.execute("SELECT COUNT(*), MAX(x) FROM t").fetchone() == (100, 100)
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert info["integrity_check"] == "ok" and info["alembic"] is None and info["upgraded_from"] is None
    assert not (tmp_path / "copy.db-wal").exists()
    assert writer.execute("SELECT COUNT(*) FROM t").fetchone() == (100,)
    writer.close()
    with pytest.raises(demo.DemoError):
        demo.copy_database(tmp_path / "missing.db", tmp_path / "other.db")


def test_core_copy_made_by_older_code_is_migrated_source_is_not(tmp_path):
    src = tmp_path / "core.db"
    command.upgrade(alembic_config(f"sqlite:///{src}"), "0002")
    head, known = demo.core_head()
    assert head != "0002" and "0002" in known
    info = demo.copy_database(src, tmp_path / "copy.db", upgrade_core=True)
    assert info["upgraded_from"] == "0002" and info["alembic"] == head
    with closing(ro(tmp_path / "copy.db")) as con:
        assert con.execute("SELECT name FROM sqlite_master WHERE name = 'evidence_index'").fetchone()
    with closing(ro(src)) as con:
        assert con.execute("SELECT version_num FROM alembic_version").fetchone() == ("0002",)

    current = tmp_path / "current.db"
    upgrade_db(f"sqlite:///{current}")
    again = demo.copy_database(current, tmp_path / "copy2.db", upgrade_core=True)
    assert again["upgraded_from"] is None and again["alembic"] == head


def test_readme_commands_survive_spaces_in_the_path(live, tmp_path):
    s = demo.make_snapshot(live.settings, out_root=tmp_path / "demo zal", top=1, now=NOW)
    lines = (Path(s["path"]) / "README.md").read_text(encoding="utf-8").splitlines()
    stats = shlex.split(next(x for x in lines if x.startswith("DATA_ROOT=") and x.endswith(" stats")))
    assert stats == [f"DATA_ROOT={s['path']}", "python", "-m", "yadro", "stats"]
    verify = shlex.split(next(x for x in lines if " evidence verify " in x))
    assert verify[-1] == f"{s['path']}/core_data/{live.evidence_zip}"
    panel = shlex.split(next(x for x in lines if " -m panel" in x).split("#")[0])
    assert panel == [f"DATA_ROOT={s['path']}", "python", "-m", "panel"]


def test_refuses_to_write_into_live_data_or_over_a_snapshot(live, tmp_path):
    for inside in (live.door.root / "demo", live.settings.core_data_dir / "demo", live.settings.knowledge_dir / "x"):
        with pytest.raises(demo.DemoError):
            demo.make_snapshot(live.settings, out_root=inside, now=NOW)
        assert not inside.exists()
    snapshot(live, tmp_path)
    with pytest.raises(demo.DemoError, match="already exists"):
        snapshot(live, tmp_path)
    assert sorted(p.name for p in (tmp_path / "demo").iterdir()) == [STAMP]
    with pytest.raises(ValueError):
        demo.make_snapshot(live.settings, out_root=tmp_path / "x", max_size_gb=0, now=NOW)
