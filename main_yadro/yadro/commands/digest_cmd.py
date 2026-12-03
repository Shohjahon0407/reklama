"""digest: what the core found in a time window (YADRO v3, section 6), as Markdown or HTML.

Also posted to a Telegram chat when DIGEST_BOT_TOKEN and DIGEST_CHAT_ID are both set (environment or
main_yadro/.env) and --no-send is not given. On a DATA_ROOT snapshot nothing is written into the
snapshot (the digest goes to stdout unless --out points outside it) and nothing is sent.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from yadro.config import DATA_ROOT_ENV, Settings

READ_ONLY_SAFE = {"digest"}
TOKEN_ENV = "DIGEST_BOT_TOKEN"
CHAT_ENV = "DIGEST_CHAT_ID"


def register(sub) -> dict:
    p = sub.add_parser("digest", help="new high/medium cases by category, top channels, deleted posts, suggested "
                                      "channels and costs of a time window (posted to Telegram when configured)")
    p.add_argument("--since", default="24h", help="window back from now: 24h, 7d, 90m, 2w, or an ISO date/time "
                                                  "(UTC unless it has an offset); default 24h")
    p.add_argument("--format", choices=("md", "html"), default="md")
    p.add_argument("--out", help="file (or folder) to write; '-' prints to stdout "
                                 "(default core_data/digests/digest_<YYYYMMDD-HHMM>.<ext>)")
    p.add_argument("--send", action=argparse.BooleanOptionalAction, default=None,
                   help=f"post to Telegram; by default only when {TOKEN_ENV} and {CHAT_ENV} are set")
    p.add_argument("--sandbox", action="store_true", help="use core_data/sandbox copies (see `sandbox`)")
    return {"digest": cmd_digest}


def _snapshot_roots(settings: Settings) -> list[Path]:
    roots = [settings.core_data_dir, settings.knowledge_dir]
    door_dir = settings.door("telegram").data_dir
    if door_dir:
        roots.append(door_dir)
    if os.environ.get(DATA_ROOT_ENV):
        roots.append(Path(os.environ[DATA_ROOT_ENV]).expanduser())
    return [r.resolve() for r in roots]


def _inside(path: Path, roots: list[Path]) -> bool:
    p = path.expanduser().resolve()
    return any(p == r or r in p.parents for r in roots)


def _read_only_problem(args, settings: Settings) -> str | None:
    """Why the command cannot run on a read-only snapshot as asked; None when it can."""
    if args.send:
        return f"{DATA_ROOT_ENV} faqat o'qish uchun nusxa: --send ishlamaydi (tarmoqqa chiqilmaydi)"
    if args.out not in (None, "-") and _inside(Path(args.out), _snapshot_roots(settings)):
        return (f"--out {args.out}: {DATA_ROOT_ENV} nusxasi ichiga yozilmaydi; boshqa papka yoki '-' "
                "(stdout) bering")
    door_dir = settings.door("telegram").data_dir
    for db in (settings.core_data_dir / "core.db", door_dir / "door1.db" if door_dir else None):
        if db is not None and not db.exists():
            return f"{db} topilmadi"
    return None


def _output_path(args, settings: Settings, until) -> Path:
    name = f"digest_{until:%Y%m%d-%H%M}.{args.format}"
    if not args.out:
        return settings.digests_dir / name
    path = Path(args.out).expanduser()
    return path / name if path.is_dir() else path


def _send(args, settings: Settings, d, info) -> int:
    from yadro.digest import render_telegram, send_telegram

    if args.send is False:
        print("Telegram: yuborilmadi (--no-send)", file=info)
        return 0
    if settings.read_only:
        print(f"Telegram: yuborilmadi ({DATA_ROOT_ENV}: faqat o'qish, tarmoqqa chiqilmaydi)", file=info)
        return 0
    token = os.environ.get(TOKEN_ENV, "").strip()
    chat_id = os.environ.get(CHAT_ENV, "").strip()
    missing = [name for name, value in ((TOKEN_ENV, token), (CHAT_ENV, chat_id)) if not value]
    if missing:
        print(f"Telegram: yuborilmadi ({' va '.join(missing)} o'rnatilmagan: muhit yoki main_yadro/.env)",
              file=sys.stderr if args.send else info)
        return 1 if args.send else 0
    result = send_telegram(render_telegram(d), token, chat_id, timeout=settings.digest.timeout_sec)
    if result.ok:
        print(f"Telegram: {result.sent} ta xabar yuborildi", file=info)
        return 0
    print(f"Telegram: yuborilmadi — {result.error} ({result.sent}/{result.messages} ta xabar ketdi)",
          file=sys.stderr)
    return 1


def cmd_digest(args) -> int:
    from yadro import digest, funnel
    from yadro.app import App, cli_settings, setup_logging

    settings = cli_settings(args.sandbox)
    now = digest.utcnow()
    try:
        since = digest.parse_since(args.since, now)
    except ValueError as e:
        print(f"digest: {e}", file=sys.stderr)
        return 2
    if settings.read_only:
        problem = _read_only_problem(args, settings)
        if problem:
            print(f"digest: {problem}", file=sys.stderr)
            return 2
    setup_logging(settings)  # console only on a DATA_ROOT snapshot
    know = digest.knowledge_or_none(settings)
    app = App(settings, provider="mock", allow_mock=True, knowledge=know)
    try:
        q = app.queue("telegram")
        edge_sources = funnel.ranking_sources(app.Session)
        # The same source risks as `suggest-channels` (triage estimate for sources without analyses).
        risks = {} if not edge_sources else (
            funnel.ranking_risks(app.Session, q.reader, q.kw, settings.funnel.risk_window_days, lambda: know,
                                 edge_sources) if know is not None else None)
        d = digest.build_digest(settings, app.Session, q.reader, q.kw, since, now, knowledge=know, risks=risks,
                                label=digest.since_label(args.since, since, now))
    finally:
        app.close()

    text = digest.render_html(d) if args.format == "html" else digest.render_md(d)
    to_stdout = args.out == "-" or (args.out is None and settings.read_only)
    info = sys.stderr if to_stdout else sys.stdout
    if to_stdout:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
        sys.stdout.flush()
    else:
        path = _output_path(args, settings, d.until)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"digest: {path}", file=info)
    print(digest.summary_line(d), file=info)
    return _send(args, settings, d, info)
