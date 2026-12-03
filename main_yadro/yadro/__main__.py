"""CLI: python -m yadro {run-once,daemon,analyze,reprocess,rules,sources,stats,costs,check,sandbox,scope,funnel,
probe,suggest-channels} + the groups in yadro/commands/ (registry, evidence, demo-snapshot, eval-export, eval,
digest, channel-report, policy)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from yadro.app import (AlreadyRunning, App, MockOnRealData, ReadOnlyData, cli_settings, make_sandbox, setup_logging,
                       single_instance)
from yadro.config import DATA_ROOT_ENV, load_settings
from yadro.costs import day_start, record_run, spent_since, utcnow
from yadro.db.models import Analysis, ApiCall, Cost, Violation
from yadro.knowledge import KnowledgeError, check_knowledge

log = logging.getLogger("yadro")


def _settings(args):
    return cli_settings(getattr(args, "sandbox", False))


def _app(args, settings) -> App:
    return App(settings, provider=getattr(args, "provider", None), allow_mock=getattr(args, "allow_mock", False))


def _print_report(report) -> None:
    print(f"claimed={report.claimed} done={report.done} superseded={report.superseded} failed={report.failed} "
          f"(final errors {report.errored}) released={report.released} deferred={report.deferred} cost=${report.cost_usd:.4f}"
          + (f" skipped_by_policy={report.skipped_by_policy}" if report.skipped_by_policy else "")
          + (f" stopped: {report.stopped}" if report.stopped else ""))
    for o in report.outcomes:
        print(f"  analysis {o.analysis_id}: {o.tier:5} ad={o.is_ad} risk={o.risk_level} violations={o.violations} "
              f"(verified {o.verified}) ${o.cost_usd:.4f} {o.duration_ms}ms")


def _print_cost(row) -> None:
    if row is None:
        return
    print(f"costs #{row.id}: {row.items} analyses, {row.api_calls} calls, in={row.tokens_in} out={row.tokens_out} "
          f"cached={row.cached_tokens} ${row.cost_usd:.4f} ({row.note})")


def cmd_run_once(args) -> int:
    settings = _settings(args)
    limit = args.limit or settings.queue.batch_size
    if limit > settings.budget.backlog_threshold and not args.dry_run and (args.max_cost is None or not args.yes):
        print(f"--limit {limit} is a backlog run (> budget.backlog_threshold {settings.budget.backlog_threshold}): "
              "give a spending cap with --max-cost USD and confirm with --yes", file=sys.stderr)
        return 2
    setup_logging(settings)
    app = _app(args, settings)
    with single_instance(settings, args.gate):
        runner = app.runner(args.gate, max_cost_usd=args.max_cost)
        if not args.dry_run:
            runner.queue.recover()
        ids, note = None, None
        if args.stratified:
            from yadro.sampling import load_pending, stratified

            refs = runner.queue.pending_refs()
            sample = stratified(load_pending(runner.queue, refs), app.knowledge, limit, args.per_category,
                                seed=args.seed)
            ids = sample.ids
            print(f"stratified sample of {len(ids)} from {sample.pending} pending "
                  f"(random fill {sample.random_fill}):")
            for cat, n in sample.per_category.items():
                short = "" if n >= args.per_category else f"  <- only {sample.available.get(cat, 0)} available"
                print(f"  {cat:20} {n}{short}")
            note = "stratified " + ", ".join(f"{c}={n}" for c, n in sample.per_category.items())
        started = utcnow()
        report = asyncio.run(runner.run_batch(limit, dry_run=args.dry_run, ids=ids))
        trigger = "dry" if args.dry_run else ("stratified" if args.stratified else "run-once")
        cost = record_run(app.Session, trigger, started, "dry" if args.dry_run else "queue", note=note)
    _print_report(report)
    _print_cost(cost)
    return 0 if not report.stopped else 1


def cmd_daemon(args) -> int:
    settings = _settings(args)
    setup_logging(settings)
    app = _app(args, settings)

    async def loop():
        stop = asyncio.Event()
        lp = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            lp.add_signal_handler(sig, stop.set)
        runner = app.runner(args.gate, max_cost_usd=args.max_cost)
        log.info("yadro daemon started (gate %s, analysis mode %s, idle interval %ss)", args.gate,
                 settings.analysis.mode_for(args.gate), args.interval)
        while not stop.is_set():
            runner.queue.recover()
            started = utcnow()
            batch = asyncio.create_task(runner.run_batch(settings.queue.batch_size))
            waiter = asyncio.create_task(stop.wait())
            await asyncio.wait({batch, waiter}, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if not batch.done():
                log.info("stop requested, cancelling the running batch")
                batch.cancel()
                await asyncio.gather(batch, return_exceptions=True)
                break
            try:
                report = batch.result()
            except Exception:
                log.exception("batch failed; the daemon keeps running")
                report = None
            if report is not None and report.skipped_by_policy:
                log.info("channel tier policy: %d pending items -> skipped_by_policy", report.skipped_by_policy)
            if report is not None and report.claimed:
                log.info("batch: claimed=%d done=%d superseded=%d failed=%d released=%d deferred=%d cost=$%.4f%s",
                         report.claimed, report.done, report.superseded, report.failed, report.released,
                         report.deferred, report.cost_usd, f" stopped: {report.stopped}" if report.stopped else "")
                try:
                    record_run(app.Session, "daemon", started, "queue")
                except Exception:
                    log.exception("could not record the batch cost")
            idle = report is None or not report.claimed or bool(report.stopped)
            if idle:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=args.interval)
                except TimeoutError:
                    pass
        log.info("yadro daemon stopped")

    with single_instance(settings, args.gate):
        asyncio.run(loop())
    return 0


def cmd_analyze(args) -> int:
    settings = _settings(args)
    setup_logging(settings)
    app = _app(args, settings)
    q = app.queue(args.gate)
    items = q.reader.load_items([args.item_id], **q.kw)
    if not items:
        print(f"no item {args.item_id} in gate {args.gate}", file=sys.stderr)
        return 2
    out = asyncio.run(app.pipeline.analyze(items[0], trigger="manual"))
    show_analysis(app, out.analysis_id, verbose=args.show)
    return 0


def show_analysis(app: App, analysis_id: int, verbose: bool = True) -> None:
    with app.Session() as s:
        a = s.get(Analysis, analysis_id)
        print(f"analysis {a.id}  item {a.item_id}  status {a.status}  risk {a.risk_level} ({a.risk_score})")
        print(f"is_ad={a.is_ad} conf={a.ad_confidence} categories={a.categories} advertiser={a.advertiser_guess!r}")
        print(f"cost ${a.cost_usd:.4f}  tokens in/out {a.tokens_in}/{a.tokens_out}  {a.duration_ms} ms  "
              f"media_not_analyzed={a.media_not_analyzed}")
        if verbose:
            print(f"candidates: {a.candidate_rules}")
            print("stages: " + json.dumps(a.stages, ensure_ascii=False))
            print("--- material ---")
            print((a.combined_text or "")[:3000])
        for v in a.violations:
            mark = "✔" if v.verified_evidence else "✘"
            print(f"{mark} {v.rule_id} [{v.severity}] conf {v.confidence:.2f} src {v.evidence_source}"
                  f"{'' if v.matched_source in (None, v.evidence_source) else ' -> ' + v.matched_source} "
                  f"({v.match_method} {v.match_score})")
            print(f"    \"{v.evidence_quote}\"")
            print(f"    {v.explanation}")
        if a.dropped_violations:
            print(f"dropped: {a.dropped_violations}")
        print(f"summary: {a.summary_uz}")


def cmd_reprocess(args) -> int:
    settings = _settings(args)
    setup_logging(settings)
    app = _app(args, settings)
    q = app.queue(args.gate)
    if args.channel:
        return _reprocess_channel(args, settings, app, q)
    with app.Session() as s:
        base = select(Analysis).where(Analysis.gate == args.gate, Analysis.status == "done",
                                      Analysis.trigger.in_(["queue", "manual"]))
        if args.since:
            since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
            rows = s.scalars(base.where(Analysis.finished_at >= since)).all()
        else:
            latest = (select(func.max(Analysis.id)).where(Analysis.gate == args.gate, Analysis.status == "done",
                                                          Analysis.trigger.in_(["queue", "manual"]))
                      .group_by(Analysis.item_id))
            rows = s.scalars(select(Analysis).where(Analysis.id.in_(latest))).all()
            if args.rules_changed:
                rows = [a for a in rows if a.rules_version != app.knowledge.version]
            elif args.media_arrived:
                rows = [a for a in rows if a.media_not_analyzed]
                for a in rows:
                    _ = a.chunks  # load while the session is open
        avg = s.scalar(select(func.avg(Analysis.cost_usd)).where(Analysis.status == "done")) or 0.0
    ids = sorted({a.item_id for a in rows})
    if args.media_arrived:
        # Media "arrived" = the item now has a stored file the analysis did not see.
        seen = {a.item_id: {c.media_sha256 for c in a.chunks if c.media_sha256} for a in rows}
        ids = [i.item_id for i in q.reader.load_items(ids, **q.kw)
               if {m.sha256 for m in i.media if m.type in ("image", "video")} - seen.get(i.item_id, set())]
    estimate = len(ids) * avg
    print(f"{len(ids)} item(s) to re-queue, estimated cost ${estimate:.2f}")
    if not ids:
        return 0
    if estimate > settings.budget.reprocess_confirm_usd and not args.yes:
        print("re-run with --yes to confirm")
        return 1
    n = sum(q.reader.mark_status(i, "pending", expect=("done", "error"), **q.kw) for i in ids)
    print(f"re-queued {n}")
    return 0


def cmd_rules(args) -> int:
    settings = load_settings()
    # every eval/batch_*/labels.csv (and a legacy eval/labels.csv): eval items must not be rule examples
    problems = check_knowledge(settings.knowledge_dir, labels_path=settings.eval_dir, strict=args.strict)
    for p in problems:
        print(p)
    errors = [p for p in problems if p.level == "error"]
    if not errors:
        from yadro.knowledge import load_knowledge

        k = load_knowledge(settings.knowledge_dir)
        print(f"ok: {len(k.categories)} categories, {len(k.rules)} rules, {len(k.sources)} sources, "
              f"rules_version {k.version}; warnings: {len(problems)}")
    return 1 if errors else 0


def cmd_sources(args) -> int:
    from yadro.lexfetch import fetch_all

    settings = load_settings()
    setup_logging(settings)
    return fetch_all(settings, force=args.force)


def _reprocess_channel(args, settings, app, q) -> int:
    """The channel's skipped_by_policy items (and with --include-done its done/error ones) back to pending, with
    a policy override so the tier policy does not skip them again."""
    from yadro.policy import SKIPPED, CostEstimator

    username = args.channel.strip().lstrip("@").lower()
    if not any(s["username"].lower() == username for s in q.reader.list_sources(**q.kw)):
        print(f"kanal topilmadi: @{username}", file=sys.stderr)
        return 2
    by_status = {st: q.reader.source_item_ids_by_status(username, [st], **q.kw)
                 for st in (SKIPPED, *(("done", "error") if args.include_done else ()))}
    ids = [i for st_ids in by_status.values() for i in st_ids]
    est = CostEstimator(app.Session, settings, app.knowledge)
    estimate = 0.0
    for n in range(0, len(ids), 400):
        estimate += sum(est.estimate(i) for i in q.reader.load_items(ids[n:n + 400], **q.kw))
    counts = ", ".join(f"{st}={len(v)}" for st, v in by_status.items())
    print(f"@{username}: {len(ids)} ta element navbatga qaytadi ({counts}), taxminiy narx ${estimate:.4f}")
    if not ids:
        return 0
    if estimate > settings.budget.reprocess_confirm_usd and not args.yes:
        print("tasdiqlash uchun --yes bilan qayta ishga tushiring")
        return 1
    q.set_override(ids)  # before the status flips, so a running daemon never re-skips them
    restored = {st: sum(q.reader.mark_status(i, "pending", expect=st, **q.kw) for i in st_ids)
                for st, st_ids in by_status.items()}
    print(f"navbatga qaytarildi: {sum(restored.values())} ("
          + ", ".join(f"{st}={n}" for st, n in restored.items()) + "); policy_override yozildi")
    return 0


def _cost_stats(app, settings, days: int = 14) -> None:
    from sqlalchemy import case

    with app.Session() as s:
        day = func.date(ApiCall.created_at)
        print(f"Kunlik xarajat, model bo'yicha (oxirgi {days} kun, UTC; ro'yxat narxida):")
        since = day_start() - timedelta(days=days - 1)
        rows = s.execute(select(day, ApiCall.model, func.count(), func.sum(case((ApiCall.status == "ok", 1), else_=0)),
                                func.coalesce(func.sum(ApiCall.cost_usd), 0.0))
                         .where(ApiCall.created_at >= since).group_by(day, ApiCall.model).order_by(day, ApiCall.model)
                         ).all()
        for d, model, n, ok, cost in rows:
            print(f"  {d}  {model:24} calls={n:5} ok={ok:5}  ${cost:.4f}")
        if not rows:
            print("  -")
        month = func.strftime("%Y-%m", ApiCall.created_at)
        print("Oylik xarajat, model bo'yicha:")
        for m, model, n, cost in s.execute(select(month, ApiCall.model, func.count(),
                                                  func.coalesce(func.sum(ApiCall.cost_usd), 0.0))
                                           .group_by(month, ApiCall.model).order_by(month, ApiCall.model)):
            print(f"  {m}  {model:24} calls={n:5}  ${cost:.4f}")
        done = (select(Analysis.triage_tier, func.count(), func.avg(Analysis.cost_usd), func.sum(Analysis.cost_usd))
                .where(Analysis.status == "done", Analysis.trigger.in_(["queue", "manual"]))
                .group_by(Analysis.triage_tier))
        rows = s.execute(done).all()
        total_n = sum(r[1] for r in rows)
        total_cost = sum(r[3] or 0 for r in rows)
        print(f"Bitta post (tugallangan tahlil) o'rtacha narxi: "
              f"${(total_cost / total_n) if total_n else 0:.5f} ({total_n} ta tahlil)")
        for tier, n, avg, _ in rows:
            print(f"  {tier or '-':6} {n:5} ta, o'rtacha ${avg or 0:.5f}")
    today = spent_since(app.Session, day_start())
    print(f"Bugun (UTC): ${today:.4f} / kunlik limit ${settings.budget.max_cost_usd_per_day:.2f}; "
          f"bitta ishga tushirish limiti ${settings.budget.max_cost_usd_per_run:.2f}")


def cmd_stats(args) -> int:
    settings = _settings(args)
    app = App(settings, provider="mock" if args.sandbox else None, allow_mock=True)
    if args.costs:
        _cost_stats(app, settings, days=args.days)
        return 0
    q = app.queue("telegram")
    counts = q.reader.status_counts(**q.kw)
    print(f"door statuses: {counts}")
    print(f"skipped_by_policy (kanal darajasi bo'yicha o'tkazilgan): {counts.get('skipped_by_policy', 0)}"
          + ("" if q.reader.has_source_tier(**q.kw) else " (sources.tier ustuni yo'q: barcha kanallar high)"))
    with app.Session() as s:
        print("analyses by status/trigger:",
              s.execute(select(Analysis.status, Analysis.trigger, func.count()).group_by(Analysis.status,
                                                                                        Analysis.trigger)).all())
        cur = select(Analysis.id).where(Analysis.status == "done", Analysis.trigger.in_(["queue", "manual"]))
        out_of_scope = s.scalar(select(func.count()).where(Analysis.id.in_(cur), Analysis.scope == "out_of_scope"))
        if not args.include_out_of_scope:
            cur = cur.where(func.coalesce(Analysis.scope, "") != "out_of_scope")
            if out_of_scope:
                print(f"left out: {out_of_scope} analyses of out_of_scope sources (--include-out-of-scope)")
        _triage_stats(s, cur)
        print("risk levels:", s.execute(select(Analysis.risk_level, func.count()).where(Analysis.id.in_(cur))
                                        .group_by(Analysis.risk_level)).all())
        print("is_ad:", s.execute(select(Analysis.is_ad, func.count()).where(Analysis.id.in_(cur))
                                  .group_by(Analysis.is_ad)).all())
        cats: dict[str, int] = {}
        for (c,) in s.execute(select(Analysis.categories).where(Analysis.id.in_(cur))):
            for code in c or []:
                cats[code] = cats.get(code, 0) + 1
        print("categories:", dict(sorted(cats.items(), key=lambda x: -x[1])))
        print("violations by rule (verified, unverified):")
        for rule, ver, n in s.execute(select(Violation.rule_id, Violation.verified_evidence, func.count())
                                      .join(Analysis).where(Analysis.id.in_(cur))
                                      .group_by(Violation.rule_id, Violation.verified_evidence)
                                      .order_by(Violation.rule_id)):
            print(f"  {rule:28} {'verified' if ver else 'unverified':10} {n}")
        print("cost by stage/model:")
        for stage, model, n, cost, tin, tout, cached, hits in s.execute(
                select(ApiCall.stage, ApiCall.model, func.count(), func.sum(ApiCall.cost_usd),
                       func.sum(ApiCall.tokens_in), func.sum(ApiCall.tokens_out + ApiCall.thinking_tokens),
                       func.sum(ApiCall.cached_tokens), func.sum(ApiCall.from_cache))
                .group_by(ApiCall.stage, ApiCall.model)):
            print(f"  {stage:9} {model:24} calls={n:5} cache_hits={hits or 0:4} in={tin or 0:8} out={tout or 0:7} "
                  f"cached={cached or 0:7} ${cost or 0:.4f}")
        avg = s.execute(select(func.count(), func.avg(Analysis.cost_usd), func.avg(Analysis.duration_ms),
                               func.sum(Analysis.cost_usd)).where(Analysis.status == "done")).one()
        print(f"done analyses: {avg[0]}, avg cost ${avg[1] or 0:.5f}, avg time {(avg[2] or 0) / 1000:.1f}s, "
              f"total ${avg[3] or 0:.4f}")
    return 0


def _triage_stats(s, cur) -> None:
    tiers = s.execute(select(Analysis.triage_tier, Analysis.triage_control, func.count())
                      .where(Analysis.id.in_(cur)).group_by(Analysis.triage_tier, Analysis.triage_control)).all()
    if not tiers:
        return
    print("triage (tier, control):", [(t or "-", bool(c), n) for t, c, n in tiers])
    rows = s.execute(select(Analysis.stages).where(Analysis.id.in_(cur), Analysis.triage_tier == "cheap")).all()
    escalated = sum(1 for (st,) in rows if (st or {}).get("cheap", {}).get("escalated"))
    if rows:
        print(f"cheap: {len(rows)} analysed, {escalated} escalated to full")
    ctrl = s.execute(select(Analysis.is_ad, Analysis.ad_confidence, Analysis.risk_level)
                     .where(Analysis.id.in_(cur), Analysis.triage_control.is_(True))).all()
    if ctrl:
        missed = [r for r in ctrl if (r[0] and (r[1] or 0) >= 0.5) or (r[2] or "none") != "none"]
        print(f"triage control sample: {len(ctrl)} skipped items run in full, {len(missed)} were ads or risky "
              f"(triage error {len(missed) / len(ctrl):.0%})")


def cmd_costs(args) -> int:
    settings = _settings(args)
    app = App(settings, provider="mock" if args.sandbox else None, allow_mock=True)
    with app.Session() as s:
        rows = s.scalars(select(Cost).order_by(Cost.id.desc()).limit(args.last)).all()
        total = s.execute(select(func.count(), func.sum(Cost.items), func.sum(Cost.api_calls),
                                 func.sum(Cost.cost_usd))).one()
    if not rows:
        print("no runs recorded yet")
        return 0
    print(f"{'id':>4} {'trigger':10} {'started (UTC)':19} {'items':>5} {'calls':>5} {'tok_in':>8} {'tok_out':>7} "
          f"{'cost $':>8}  by stage")
    for r in reversed(rows):
        stages = ", ".join(f"{k} {v['calls']}/${v['cost_usd']:.4f}" for k, v in sorted(r.by_stage.items()))
        print(f"{r.id:>4} {r.trigger:10} {r.started_at:%Y-%m-%d %H:%M:%S} {r.items:>5} {r.api_calls:>5} "
              f"{r.tokens_in:>8} {r.tokens_out:>7} {r.cost_usd:>8.4f}  {stages}")
        if args.verbose:
            print(f"       models: {r.by_model}\n       note: {r.note}")
    print(f"total: {total[0]} runs, {total[1] or 0} analyses, {total[2] or 0} calls, ${total[3] or 0:.4f}")
    return 0


def cmd_scope(args) -> int:
    from yadro.scope import compute_all

    settings = _settings(args)
    app = App(settings, provider="mock" if args.sandbox else None, allow_mock=True)
    q = app.queue("telegram")
    rows = compute_all(app.Session, q.reader, q.kw, posts=args.posts)
    order = {"out_of_scope": 0, "unknown": 1, "uz": 2}
    print(f"{'source':24} {'scope':13} {'uz':>4} {'foreign':>7} {'posts':>5}  reasons")
    for src, res in sorted(rows, key=lambda x: (order[x[1].scope], x[0]["username"])):
        print(f"{src['username']:24} {res.scope:13} {res.uz_score:>4.0f} {res.foreign_score:>7.0f} "
              f"{res.posts_considered:>5}  {'; '.join(res.reasons[:4])}")
    counts = {k: sum(1 for _, r in rows if r.scope == k) for k in order}
    print(f"sources: {counts}")
    return 0


def _funnel_ctx(args):
    settings = _settings(args)
    app = App(settings, provider="mock" if args.sandbox else None, allow_mock=True)
    return settings, app, app.queue("telegram")


def _risks(app, q, settings) -> dict[int, tuple[float, bool]]:
    from yadro.funnel import ranking_risks, ranking_sources

    return ranking_risks(app.Session, q.reader, q.kw, settings.funnel.risk_window_days, lambda: app.knowledge,
                         ranking_sources(app.Session))


async def _probe(settings, app, refs: list[str]):
    from yadro.funnel import Prober, probe_many

    prober = Prober(settings)
    try:
        return await probe_many(app.Session, prober, refs, knowledge=app.knowledge)
    finally:
        await prober.aclose()


def _print_probe(results) -> None:
    for ref, r in results:
        counter = f"{r.get('counter'):,} {r.get('counter_kind')}".replace(",", " ") if r.get("counter") else ""
        posts = f"{len(r['posts'])} post" if r.get("posts") is not None else ""
        print(f"  {ref:28} {r.get('node_type', '-'):8} {r.get('probe_status', '-'):17} {counter:22} {posts:8} "
              f"{(r.get('title') or r.get('error') or '')[:50]}")


def cmd_funnel(args) -> int:
    from yadro import funnel

    settings, app, q = _funnel_ctx(args)
    if args.funnel_command == "rebuild":
        stats = funnel.rebuild(app.Session, q.reader, q.kw)
        print(f"funnel rebuilt: {stats['edges']} edges, {stats['nodes']} nodes ({stats['tracked']} watched); "
              f"by kind {stats['by_kind']}")
        return 0
    if args.funnel_command == "probe":
        limit = min(args.limit or settings.funnel.probe_limit, settings.funnel.probe_limit)
        risks = {k: v[0] for k, v in _risks(app, q, settings).items()}
        refs = funnel.probe_queue(app.Session, limit, settings.funnel.probe_cache_days, force=args.force,
                                  risks=risks)
        if not refs:
            print("nothing to probe (all nodes probed within the cache window; --force to redo)")
            return 0
        print(f"probing {len(refs)} names ({settings.funnel.probe_interval_sec:.0f}s apart):")
        _print_probe(asyncio.run(_probe(settings, app, refs)))
        return 0
    return 2


def cmd_probe(args) -> int:
    from yadro.db.models import FunnelNode
    from yadro.funnel import USERNAME

    settings, app, q = _funnel_ctx(args)
    ref = args.username.strip().lstrip("@").removeprefix("https://t.me/").split("/")[0]
    if not USERNAME.fullmatch(ref):
        print(f"not a public username: {args.username!r}", file=sys.stderr)
        return 2
    ref = ref.lower()
    with app.Session() as s:
        node = s.get(FunnelNode, ref)
        fresh = node is not None and node.probed_at is not None and \
            (utcnow() - node.probed_at.replace(tzinfo=timezone.utc)).days < settings.funnel.probe_cache_days
    if fresh and not args.force:
        print(f"cached ({node.probed_at:%Y-%m-%d %H:%M} UTC; --force to fetch again):")
        _print_probe([(ref, {"node_type": node.node_type, "probe_status": node.probe_status, "title": node.title,
                             "counter": node.counter, "counter_kind": node.counter_kind})])
        return 0
    _print_probe(asyncio.run(_probe(settings, app, [ref])))
    return 0


def cmd_suggest(args) -> int:
    from yadro import funnel
    from yadro.precedents import Precedents

    settings, app, q = _funnel_ctx(args)
    sources = q.reader.list_sources(**q.kw)
    risks = _risks(app, q, settings)
    if args.probe:
        refs = funnel.probe_queue(app.Session, min(args.limit, settings.funnel.probe_limit),
                                  settings.funnel.probe_cache_days, risks={k: v[0] for k, v in risks.items()})
        if refs:
            print(f"probing {len(refs)} unchecked names first ({settings.funnel.probe_interval_sec:.0f}s apart)...")
            _print_probe(asyncio.run(_probe(settings, app, refs)))
    ranked = funnel.rank(app.Session, sources, risks, Precedents.load(settings.knowledge_dir), include_tracked=True)
    watched = [x for x in ranked if x.tracked]
    ranked = [x for x in ranked if not x.tracked]
    channels = [x for x in ranked if x.node_type == "channel" and funnel.suggestion_problem(x) is None]
    rejected = [x for x in ranked if x.node_type == "channel" and funnel.suggestion_problem(x) is not None]
    contacts = [x for x in ranked if x.node_type in ("group", "user", "bot")]
    unknown = [x for x in ranked if x.node_type == "unknown" and x.probe_status is None]

    def counter(x):
        return f"{x.counter:,}".replace(",", " ") if x.counter is not None else "-"

    print("Kuzatuvga nomzod kanallar (score = sum(edge.count x manba xavfi); '≈' = manbada hali tahlil yo'q, "
          "triage signallari bo'yicha taxmin). Shart: probe — kanal, scope uz, preview'da >= 1 signalli post:")
    print(f"{'#':>3} {'username':26} {'nom':28} {'obunachi':>9} {'ball':>7} {'edge':>4} {'signal':>6}  {'turi':22} "
          "manbalar")
    for n, x in enumerate(channels[:args.limit], 1):
        flag = " ⚑ jarimaga tortilgan" if x.precedent else ""
        print(f"{n:>3} {x.ref:26} {' '.join((x.title or '-').split())[:28]:28} {counter(x):>9} "
              f"{('≈' if x.estimated else '') + f'{x.score:.2f}':>7} {x.edges:>4} {x.signal_posts:>6}  "
              f"{','.join(x.kinds)[:22]:22} {', '.join(x.sources)[:60]}{flag}")
    if not channels:
        print("  -")
    if channels:
        print("\nQo'shish (odam tasdiqlagach, avtomatik qo'shilmaydi):")
        for x in channels[:min(args.limit, 10)]:
            cat = f" --category {x.category_hint}" if x.category_hint else ""
            print(f"  cd telegram_channels_door && python -m parser add-channel {x.ref}{cat}")
    if rejected:
        print("\nShartlarga mos emas (ro'yxatga kirmadi):")
        for x in rejected[:args.limit]:
            flag = " ⚑ jarimaga tortilgan" if x.precedent else ""
            print(f"  {x.ref:26} {' '.join((x.title or '-').split())[:28]:28} {counter(x):>9} ball "
                  f"{('≈' if x.estimated else '')}{x.score:.2f}  <- {funnel.suggestion_problem(x)}{flag}")
    if unknown:
        print(f"\nHali tekshirilmagan {len(unknown)} ta nom (turi noma'lum): "
              f"{', '.join(x.ref for x in unknown[:12])}{' ...' if len(unknown) > 12 else ''}"
              f"\n  -> python -m yadro suggest-channels --probe  (yoki funnel probe)")
    if watched:
        print("\nAllaqachon kuzatuvda, boshqa kuzatilayotgan kanallar olib boradi:")
        for x in watched[:10]:
            print(f"  {x.ref:26} {(x.title or '-')[:28]:28} <- {', '.join(x.sources)[:50]} "
                  f"({','.join(x.kinds)}, {x.edges} ta post, ball {('≈' if x.estimated else '')}{x.score:.2f})")
    print("\nKontaktlar xaritasi (guruh / shaxs / bot; parse qilinmaydi, faqat dalil):")
    if not contacts:
        print("  -")
    for x in contacts[:args.limit]:
        flag = f"  ⚑ jarimaga tortilgan ({x.precedent['source_url']})" if x.precedent else ""
        kind = x.counter_kind or ""
        print(f"  {x.node_type:5} {x.ref:26} {' '.join((x.title or '-').split())[:30]:30} {counter(x):>8} {kind:11} "
              f"<- {', '.join(x.sources)[:50]} ({','.join(x.kinds)}){flag}")
    return 0


def cmd_check(args) -> int:
    from sqlalchemy import make_url
    from sqlalchemy.exc import ArgumentError

    settings = load_settings()
    ok = True
    try:
        url = make_url(settings.db_url)
        shown = url.render_as_string(hide_password=True) if url.password else settings.db_url
    except ArgumentError:
        ok, shown = False, "not a valid database URL (YADRO_CORE_DB_URL / core_db_url)"
    print(f"core.db: {shown}")
    try:
        from yadro.knowledge import load_knowledge

        k = load_knowledge(settings.knowledge_dir)
        print(f"knowledge: {len(k.rules)} rules, {len(k.sources)} sources, version {k.version}")
    except KnowledgeError as e:
        ok = False
        print(f"knowledge: {e}")
    from yadro.llm.gemini_provider import GeminiProvider, api_key
    from yadro.stt import build_chain

    print(f"STT chain: {[p.name for p in build_chain(settings)] or 'none (audio will be skipped)'}")
    if settings.read_only:
        print(f"{DATA_ROOT_ENV}: read-only snapshot, offline; online checks skipped (model list"
              + (", --ping" if args.ping else "") + ")")
        return 0 if ok else 1
    if settings.llm.provider != "gemini":
        print(f"provider {settings.llm.provider}: nothing to check online")
        return 0 if ok else 1
    if not api_key():
        print("GEMINI_API_KEY: missing (main_yadro/.env)")
        return 1
    provider = GeminiProvider()
    names = set(asyncio.run(provider.model_names()))
    wanted = {cfg.model for cfg in settings.llm.stages.values()} | {settings.stt.gemini.model}
    wanted.update(cfg.fallback_model for cfg in settings.llm.stages.values() if cfg.fallback_model)
    for m in sorted(wanted):
        print(f"model {m}: {'available' if m in names else 'NOT FOUND'}")
        ok &= m in names
    if args.ping:
        from yadro.llm.base import TextPart
        from yadro.llm.gateway import LLMGateway
        from yadro.db.session import make_engine, make_session_factory, upgrade_db
        from yadro.schemas import SummaryOut

        settings.ensure_dirs()
        upgrade_db(settings.db_url)
        gw = LLMGateway(settings, provider, make_session_factory(make_engine(settings.db_url)))
        for stage in ("classify", "legal"):
            t = time.monotonic()
            res = asyncio.run(gw.complete_json(stage, "Answer in Uzbek (Latin).",
                                               [TextPart("Bir jumlada: reklama nima?")], SummaryOut, use_cache=False))
            print(f"ping {stage} ({res.model}): {res.data.summary_uz[:80]!r} tokens {res.usage} "
                  f"${res.cost_usd:.6f} {time.monotonic() - t:.1f}s")
    return 0 if ok else 1


def cmd_sandbox(args) -> int:
    settings = load_settings()
    path = make_sandbox(settings, fresh=args.fresh)
    print(f"sandbox door data: {path}\nuse: python -m yadro run-once --sandbox --provider mock")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m yadro", description="Analysis core of the ad compliance scanner")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp, provider=True):
        sp.add_argument("--sandbox", action="store_true", help="use core_data/sandbox copies (see `sandbox`)")
        if provider:
            sp.add_argument("--provider", choices=["gemini", "mock"], help="override llm.provider")
            sp.add_argument("--allow-mock", action="store_true", help="allow the mock provider on real door data")

    r = sub.add_parser("run-once", help="analyse the next batch of pending items")
    r.add_argument("--limit", type=int)
    r.add_argument("--gate", default="telegram", choices=["telegram", "tv"], help="which door's queue")
    r.add_argument("--dry-run", action="store_true", help="analyse without claiming (door status untouched)")
    r.add_argument("--max-cost", type=float, help="USD cap for this run (default budget.max_cost_usd_per_run)")
    r.add_argument("--yes", action="store_true", help="confirm a backlog run above budget.backlog_threshold")
    r.add_argument("--stratified", action="store_true",
                   help="pick at least --per-category items per category (by prefilter signals), rest at random")
    r.add_argument("--per-category", type=int, default=5)
    r.add_argument("--seed", type=int, default=20261202)
    common(r)
    d = sub.add_parser("daemon", help="keep analysing; sleep --interval seconds when the queue is empty")
    d.add_argument("--interval", type=float, default=60)
    d.add_argument("--gate", default="telegram", choices=["telegram", "tv"], help="which door's queue")
    d.add_argument("--max-cost", type=float, help="USD cap per batch (default budget.max_cost_usd_per_run)")
    common(d)
    a = sub.add_parser("analyze", help="analyse one item (any status; door status untouched)")
    a.add_argument("item_id")
    a.add_argument("--gate", default="telegram")
    a.add_argument("--show", action="store_true")
    common(a)
    rp = sub.add_parser("reprocess", help="put analysed items back into the queue")
    g = rp.add_mutually_exclusive_group(required=True)
    g.add_argument("--since", help="items analysed since this date (YYYY-MM-DD)")
    g.add_argument("--rules-changed", action="store_true", help="items analysed with older rules/sources")
    g.add_argument("--media-arrived", action="store_true", help="items whose missing media is now downloaded")
    g.add_argument("--channel", help="the channel's skipped_by_policy items back to pending, with a policy override")
    rp.add_argument("--include-done", action="store_true", help="with --channel: also its done and error items")
    rp.add_argument("--gate", default="telegram")
    rp.add_argument("--yes", action="store_true")
    common(rp)
    ru = sub.add_parser("rules", help="knowledge base tools")
    ru_sub = ru.add_subparsers(dest="rules_command", required=True)
    rc = ru_sub.add_parser("check")
    rc.add_argument("--strict", action="store_true", help="treat unverified/TODO sources as errors")
    so = sub.add_parser("sources", help="law texts")
    so_sub = so.add_subparsers(dest="sources_command", required=True)
    sf = so_sub.add_parser("fetch", help="download article texts from lex.uz (knowledge/sources/manifest.yaml)")
    sf.add_argument("--force", action="store_true", help="also overwrite files marked verified: true")
    st = sub.add_parser("stats", help="counts, risk levels, triage, costs")
    st.add_argument("--sandbox", action="store_true")
    st.add_argument("--include-out-of-scope", action="store_true", help="also count out_of_scope sources")
    st.add_argument("--costs", action="store_true", help="daily and monthly cost per model, average per post")
    st.add_argument("--days", type=int, default=14)
    co = sub.add_parser("costs", help="cost of every analysis run (costs table)")
    co.add_argument("--last", type=int, default=20)
    co.add_argument("--verbose", "-v", action="store_true")
    co.add_argument("--sandbox", action="store_true")
    sc = sub.add_parser("scope", help="recompute the jurisdiction (uz / out_of_scope / unknown) of every source")
    sc.add_argument("--posts", type=int, default=200, help="latest posts per source to look at")
    sc.add_argument("--sandbox", action="store_true")
    fu = sub.add_parser("funnel", help="channel graph built from the door's entities")
    fu_sub = fu.add_subparsers(dest="funnel_command", required=True)
    fr = fu_sub.add_parser("rebuild", help="rebuild funnel_edges / funnel_nodes from scratch (no network)")
    fr.add_argument("--sandbox", action="store_true")
    fp = fu_sub.add_parser("probe", help="find out what the unchecked names are (t.me pages, rate-limited)")
    fp.add_argument("--limit", type=int)
    fp.add_argument("--force", action="store_true", help="ignore the probe cache")
    fp.add_argument("--sandbox", action="store_true")
    pr = sub.add_parser("probe", help="what is t.me/<username>: channel, group, user, bot or not_found")
    pr.add_argument("username")
    pr.add_argument("--force", action="store_true")
    pr.add_argument("--sandbox", action="store_true")
    sg = sub.add_parser("suggest-channels", help="unwatched channels the watched ones lead to (nothing is added)")
    sg.add_argument("--limit", type=int, default=30)
    sg.add_argument("--probe", action="store_true", help="probe unchecked names first (<= funnel.probe_limit)")
    sg.add_argument("--sandbox", action="store_true")
    ck = sub.add_parser("check", help="settings, keys, model names")
    ck.add_argument("--ping", action="store_true", help="also make two tiny paid calls (~$0.0001)")
    sb = sub.add_parser("sandbox", help="copy door1.db into core_data/sandbox for safe test runs")
    sb.add_argument("--fresh", action="store_true")
    from yadro.commands import register_all

    handlers, read_only_safe = register_all(sub)
    COMMANDS.update(handlers)
    READ_ONLY_SAFE.update(read_only_safe)
    return p


COMMANDS = {
    "run-once": cmd_run_once, "daemon": cmd_daemon, "analyze": cmd_analyze, "reprocess": cmd_reprocess,
    "rules": cmd_rules, "sources": cmd_sources,
    "stats": cmd_stats, "check": cmd_check, "sandbox": cmd_sandbox, "costs": cmd_costs, "scope": cmd_scope,
    "funnel": cmd_funnel, "probe": cmd_probe, "suggest-channels": cmd_suggest,
}
# Commands that only read: allowed on a DATA_ROOT snapshot (v3 modules add theirs).
READ_ONLY_SAFE = {"stats", "costs", "rules", "check", "suggest-channels"}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if os.environ.get(DATA_ROOT_ENV) and (args.command not in READ_ONLY_SAFE or getattr(args, "probe", False)):
        print(f"{args.command}: {DATA_ROOT_ENV} points at a read-only snapshot; this command would write "
              f"or go online", file=sys.stderr)
        return 2
    try:
        return COMMANDS[args.command](args)
    except AlreadyRunning as e:
        print(e, file=sys.stderr)
        return 3
    except (MockOnRealData, KnowledgeError, ReadOnlyData) as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
