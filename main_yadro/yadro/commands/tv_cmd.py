"""`tv-report [--date YYYY-MM-DD]`: TV ad breaks, spots and article 27 hourly shares (no model call)."""

from __future__ import annotations

import sys
from datetime import date

READ_ONLY_SAFE: set[str] = set()


def register(sub) -> dict:
    p = sub.add_parser("tv-report", help="TV ad breaks, spots (N channels, M airings), analyses and the hourly ad "
                                         "share vs article 27 (no model call; writes core_data/reports/tv_*.md)")
    p.add_argument("--date", type=date.fromisoformat, help="local broadcast day (default: the latest recorded)")
    p.add_argument("--quiet", action="store_true", help="do not print the report, only its path")
    return {"tv-report": cmd_tv_report}


def cmd_tv_report(args) -> int:
    from yadro import tv_report
    from yadro.app import App, cli_settings

    settings = cli_settings(False)
    # The provider is never used here; "mock" keeps the Gemini client from being built.
    app = App(settings, provider="mock", allow_mock=True)
    try:
        rep = tv_report.build(app, args.date)
    finally:
        app.close()
    if rep is None:
        print("tv-report: door2.db topilmadi yoki unda yozuv yo'q", file=sys.stderr)
        return 1
    if not args.quiet:
        print(rep.markdown)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    path = settings.reports_dir / f"tv_{rep.day:%Y%m%d}_{tv_report._local(rep.generated_at):%Y%m%d-%H%M}.md"
    path.write_text(rep.markdown, encoding="utf-8")
    c = rep.counts
    print(f"hisobot: {path}\n{c['blocks']} blok, {c['creatives']} rolik ({c['analysed']} tahlil qilingan), "
          f"{c['airings']} efir; to'liq soatlar {c['hours']}, shundan tekshiruv kerak: {c['hours_flagged']}")
    return 0
