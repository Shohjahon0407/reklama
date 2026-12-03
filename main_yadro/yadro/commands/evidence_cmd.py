"""evidence: packages (folder + zip) an inspector can open offline (yadro/evidence.py).

  python -m yadro evidence <analysis_id>
  python -m yadro evidence --risk high [--risk medium] [--since 7d] [--limit N]
  python -m yadro evidence verify <package.zip | package folder>
"""

from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from yadro.app import App, ReadOnlyData, setup_logging
from yadro.config import load_settings
from yadro.evidence import EvidenceError, build_package, index_rows, knowledge_for, select_analyses, verify_package

# Only `evidence verify` is read-only; building refuses a DATA_ROOT snapshot itself (ReadOnlyData).
READ_ONLY_SAFE = {"evidence"}

USAGE = ("usage: python -m yadro evidence <analysis_id> | evidence --risk high|medium [--since 7d] [--limit N] | "
         "evidence verify <zip>")
_SINCE = re.compile(r"(\d+)\s*([dhm])")
_UNITS = {"d": "days", "h": "hours", "m": "minutes"}


def parse_since(value: str, now: datetime | None = None) -> datetime:
    """7d, 24h, 30d, 90m (back from now) or a date/time in UTC (2026-12-01, 2026-12-01T08:00)."""
    m = _SINCE.fullmatch(value.strip().lower())
    if m:
        return (now or datetime.now(timezone.utc)) - timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"--since: expected 7d, 24h, 30d or a date such as 2026-12-01, got {value!r}") from None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def register(sub) -> dict:
    p = sub.add_parser("evidence", help="evidence package (folder + zip) of an analysis for inspectors",
                       description=USAGE.removeprefix("usage: "))
    p.add_argument("target", nargs="?", help="analysis id, or `verify`")
    p.add_argument("path", nargs="?", help="with `verify`: the package zip (or its folder)")
    p.add_argument("--risk", action="append", choices=["high", "medium"],
                   help="current analyses with this risk level (repeatable; default: settings evidence.risk_levels)")
    p.add_argument("--since", help="analyses finished within 7d, 24h, 30d ... or since a UTC date (2026-12-01)")
    p.add_argument("--limit", type=int, help="build at most this many packages")
    return {"evidence": cmd_evidence}


def cmd_evidence(args) -> int:
    if args.target == "verify":
        return _verify(args)
    by_id = args.target is not None
    problem = None
    if args.path is not None:
        problem = "a second argument is only used with `verify`"
    elif by_id and (args.risk or args.since or args.limit is not None):
        problem = "give an analysis id or --risk/--since, not both"
    elif by_id and not args.target.isdigit():
        problem = f"{args.target!r} is not an analysis id"
    elif not by_id and not (args.risk or args.since):
        problem = "nothing selected"
    elif args.limit is not None and args.limit < 1:
        problem = "--limit must be 1 or more"
    if problem:
        print(f"evidence: {problem}\n{USAGE}", file=sys.stderr)
        return 2
    try:
        since = parse_since(args.since) if args.since else None
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    settings = load_settings()
    if settings.read_only:
        raise ReadOnlyData("evidence: DATA_ROOT is a read-only snapshot; packages are built from the live data "
                           "(`evidence verify` works here)")
    setup_logging(settings)
    app = App(settings, provider="mock", allow_mock=True)
    try:
        if by_id:
            ids = [int(args.target)]
        else:
            levels = args.risk or list(settings.evidence.risk_levels)
            ids = select_analyses(app.Session, levels, since, limit=args.limit)
            print(f"{len(ids)} current analyses with risk {'/'.join(levels)}"
                  + (f" finished since {since:%Y-%m-%d %H:%M} UTC" if since else ""))
        knowledge = knowledge_for(settings) if ids else None
        failed = 0
        for aid in ids:
            try:
                res = build_package(settings, app.Session, aid, knowledge=knowledge)
            except EvidenceError as e:
                failed += 1
                print(f"analysis {aid}: FAILED: {e}", file=sys.stderr)
                continue
            _print_package(res)
        return 1 if failed else 0
    finally:
        app.close()


def _print_package(res: dict) -> None:
    flags = [f"risk {res['risk_level']}"] + (["post deleted by the channel"] if res["post_deleted"] else [])
    print(f"analysis {res['analysis_id']} ({', '.join(flags)}): {res['path']}")
    print(f"  zip     {res['zip_path']}")
    print(f"  sha256  {res['zip_sha256']}  ({res['files']} files, {res['size_bytes'] / 1024 / 1024:.2f} MB, "
          f"evidence_index #{res['evidence_id']})")


def _verify(args) -> int:
    if not args.path or args.risk or args.since or args.limit is not None:
        print("usage: python -m yadro evidence verify <package.zip | package folder>", file=sys.stderr)
        return 2
    report = verify_package(Path(args.path))
    for p in report.problems:
        print(f"  {p}")
    print(f"{'OK' if report.ok else 'FAIL'}: {report.checked} files checked against manifest.json")
    if report.manifest_sha256:
        print(f"manifest sha256: {report.manifest_sha256}")
    if report.zip_sha256:
        print(f"zip sha256:      {report.zip_sha256}")
        rows = index_rows(load_settings(), report.zip_sha256)
        for r in rows or []:
            same = "same manifest" if r["manifest_sha256"] == report.manifest_sha256 else "DIFFERENT manifest"
            print(f"evidence_index #{r['id']}: analysis {r['analysis_id']}, built {r['created_at']} UTC ({same})")
        if rows == []:
            print("this zip is not in evidence_index of this core.db (copied elsewhere, or rebuilt since)")
    return 0 if report.ok else 1
