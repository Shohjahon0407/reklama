"""eval-export (a blind labelling batch) and eval (report.md against its labels): YADRO v3, section 5.

Both write (eval/batch_NNN/, eval_runs), so neither runs on a DATA_ROOT snapshot.
"""

from __future__ import annotations

import asyncio
import sys

from yadro.app import App, setup_logging
from yadro.config import load_settings
from yadro.evaluation import DEFAULT_N, DEFAULT_SEED, EvalError, batch_dir, export_batch, run_missing, run_report

READ_ONLY_SAFE: set[str] = set()


def register(sub) -> dict:
    ex = sub.add_parser("eval-export", help="blind labelling batch in eval/batch_NNN/ (labels.csv, view.html, media)")
    ex.add_argument("--n", type=int, default=DEFAULT_N, help=f"posts in the batch (default {DEFAULT_N})")
    ex.add_argument("--stratify", action="store_true",
                    help="cover every channel, triage tier and prefilter category, include clean-channel "
                         "negatives, fill the rest proportionally (default: simple random sample)")
    ex.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ev = sub.add_parser("eval", help="report.md for a labelled batch: precision/recall, verify share, triage "
                                     "misses, cost and latency, error examples")
    ev.add_argument("--batch", required=True, help="batch number, e.g. 001")
    ev.add_argument("--run-missing", action="store_true",
                    help="first analyse labelled posts that have no analysis yet (trigger eval, full path)")
    ev.add_argument("--max-cost", type=float, help="USD cap for --run-missing (required with it)")
    ev.add_argument("--provider", choices=["gemini", "mock"], help="override llm.provider for --run-missing")
    ev.add_argument("--allow-mock", action="store_true", help="allow the mock provider on real door data")
    return {"eval-export": cmd_eval_export, "eval": cmd_eval}


def _mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB"


def cmd_eval_export(args) -> int:
    settings = load_settings()
    setup_logging(settings)
    try:
        exp = export_batch(settings, n=args.n, seed=args.seed, stratify=args.stratify)
    except EvalError as e:
        print(e, file=sys.stderr)
        return 2
    pool = exp.pool
    how = "tabaqalashtirilgan" if exp.method == "stratified" else "oddiy tasodifiy"
    print(f"{exp.path}: {exp.selected} ta post ({how}, seed {exp.seed})")
    print(f"  door: {pool.door_items} ta post, {pool.sources} ta kanal; tanlovdan tashqari: bo'sh {pool.empty}, "
          f"qoida misoliga o'xshash {pool.overlap}; tanlov havzasi {len(pool.candidates)}")
    print(f"  media: {exp.media_files} ta fayl, {_mb(exp.media_bytes)}; katta bo'lgani uchun nusxalanmagan video: "
          f"{exp.videos_not_copied}")
    if exp.not_covered:
        print(f"  --n {args.n} yetmadi, qamrab olinmagan qatlamlar: {', '.join(exp.not_covered)}")
    print(f"  yorliq qo'yish: {exp.path / 'README.md'} (view.html yoki labels.csv)")
    print(f"  keyin: python -m yadro eval --batch {exp.batch.split('_', 1)[1]}")
    return 0


def cmd_eval(args) -> int:
    settings = load_settings()
    if args.run_missing and (args.max_cost is None or args.max_cost <= 0):
        print("--run-missing needs --max-cost USD > 0 (the spending cap of this run)", file=sys.stderr)
        return 2
    try:
        folder = batch_dir(settings, args.batch)
    except EvalError as e:
        print(e, file=sys.stderr)
        return 2
    setup_logging(settings)
    if args.run_missing:
        app = App(settings, provider=args.provider, allow_mock=args.allow_mock)
    else:
        app = App(settings, provider="mock", allow_mock=True)  # reads core.db only; no model call
    try:
        eval_run_id = None
        if args.run_missing:
            res = asyncio.run(run_missing(app, folder.name, args.max_cost))
            print(f"run-missing: {res.wanted} ta yorliqli post tahlilsiz; tahlil qilindi {res.analysed}, "
                  f"xato {res.failed}, door'da topilmadi {res.not_found}, ${res.cost_usd:.4f}"
                  + (f"; to'xtadi: {res.stopped}" if res.stopped else ""))
            eval_run_id = res.eval_run_id
        report = run_report(settings, app.Session, folder.name, knowledge=app.knowledge, eval_run_id=eval_run_id)
    except EvalError as e:
        print(e, file=sys.stderr)
        return 2
    finally:
        app.close()
    m = report.metrics
    print(f"{report.path}")
    print(f"  postlar {m.rows}, yorliqli {m.labelled}, yorliqli va tahlili yo'q {m.without_pred}")
    if m.labelled:
        c, a = m.is_ad, m.any_violation
        print(f"  is_ad: TP {c.tp} FP {c.fp} FN {c.fn} TN {c.tn}, precision {_fmt(c.precision)}, "
              f"recall {_fmt(c.recall)}")
        print(f"  buzilish (har qanday): TP {a.tp} FP {a.fp} FN {a.fn}, precision {_fmt(a.precision)}, "
              f"recall {_fmt(a.recall)}")
        print(f"  eval_runs #{report.eval_run_id}")
    else:
        print("  hali yorliq qo'yilmagan: hisobotda metrikalar yo'q")
    if report.problems:
        print(f"  yorliqlarda {len(report.problems)} ta muammo (report.md oxirida)")
    return 0


def _fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"
