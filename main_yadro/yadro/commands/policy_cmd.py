"""`channel-report` (read-only, free) and `policy apply [--dry-run]` (channel tier queue policy)."""

from __future__ import annotations

import sys

READ_ONLY_SAFE = {"channel-report"}


def register(sub) -> dict:
    cr = sub.add_parser("channel-report", help="per-channel ad/signal shares, pending cost and a recommended tier "
                                               "(no model call; writes core_data/reports/channel_report_*.md)")
    cr.add_argument("--posts", type=int, default=500, help="latest posts per channel the shares are computed over")
    cr.add_argument("--sandbox", action="store_true", help="use core_data/sandbox copies (see `sandbox`)")
    po = sub.add_parser("policy", help="channel tier queue policy (sources.tier: high | control | off)")
    po_sub = po.add_subparsers(dest="policy_command", required=True)
    pa = po_sub.add_parser("apply", help="pending posts the tier excludes -> skipped_by_policy (reversible)")
    pa.add_argument("--dry-run", action="store_true", help="only count, change nothing")
    pa.add_argument("--sandbox", action="store_true")
    return {"channel-report": cmd_channel_report, "policy": cmd_policy}


def _app(args):
    from yadro.app import App, cli_settings

    settings = cli_settings(args.sandbox)
    # The provider is never used here; "mock" keeps the Gemini client from being built.
    return settings, App(settings, provider="mock", allow_mock=True)


def cmd_channel_report(args) -> int:
    from yadro import channel_report, policy

    settings, app = _app(args)
    try:
        rep = channel_report.build(app, app.queue("telegram"), posts=args.posts)
    finally:
        app.close()
    print(rep.markdown)
    if settings.read_only:
        print("\n(DATA_ROOT: faqat o'qish, fayl yozilmadi)")
    else:
        settings.reports_dir.mkdir(parents=True, exist_ok=True)
        path = settings.reports_dir / f"channel_report_{rep.generated_at:%Y%m%d-%H%M}.md"
        path.write_text(rep.markdown + "\n", encoding="utf-8")
        print(f"\nhisobot: {path}")
    print("\n".join(policy.format_plan(rep.plan, dry_run=True)))
    return 0


def cmd_policy(args) -> int:
    from yadro import policy

    if args.policy_command != "apply":
        return 2
    settings, app = _app(args)
    try:
        q = app.queue("telegram")
        plan = policy.plan(q, q.policy, policy.CostEstimator(app.Session, settings, app.knowledge))
        if not args.dry_run:
            policy.apply(q, plan)
    finally:
        app.close()
    print("\n".join(policy.format_plan(plan, dry_run=args.dry_run)), file=sys.stdout)
    return 0
