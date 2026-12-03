"""demo-snapshot: an offline, read-only copy of the data for demos (see yadro/demo.py)."""

from __future__ import annotations

import argparse
import shlex
import sys

from yadro.app import setup_logging
from yadro.config import DEMO_ROOT, load_settings
from yadro.demo import DEFAULT_MAX_SIZE_GB, DEFAULT_TOP, MB, DemoError, make_snapshot

# It writes a new folder from the live data, so it never runs on a DATA_ROOT snapshot.
READ_ONLY_SAFE: set[str] = set()


def _top(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return n


def _size_gb(value: str) -> float:
    x = float(value)
    if not x > 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return x


def register(sub) -> dict:
    p = sub.add_parser("demo-snapshot", help="read-only copy of door1.db, core.db, knowledge/ and the files of the "
                                             "most important analyses: the core and the panel run on it offline")
    p.add_argument("--top", type=_top, default=DEFAULT_TOP,
                   help=f"analyses whose files are copied: high, then medium, then samples per category "
                        f"(default {DEFAULT_TOP})")
    p.add_argument("--max-size-gb", type=_size_gb, default=DEFAULT_MAX_SIZE_GB,
                   help=f"size cap; media, page copies and evidence packages over it are left out, the databases "
                        f"and knowledge/ always go in (default {DEFAULT_MAX_SIZE_GB:g})")
    p.add_argument("--out", help=f"folder the <timestamp>/ snapshot is written into (default {DEMO_ROOT})")
    return {"demo-snapshot": cmd_demo_snapshot}


def cmd_demo_snapshot(args) -> int:
    settings = load_settings()
    setup_logging(settings)
    try:
        s = make_snapshot(settings, out_root=args.out or DEMO_ROOT, top=args.top, max_size_gb=args.max_size_gb)
    except DemoError as e:
        print(f"demo-snapshot: {e}", file=sys.stderr)
        return 1
    c, z, cap = s["counts"], s["sizes"], s["skipped"]["size_cap"]
    by = c["by_reason"]
    print(f"Demo nusxa tayyor: {s['path']}")
    print(f"  tahlillar: {c['analyses']} (high {by['high']}, medium {by['medium']}, toifa namunalari "
          f"{by['category_samples']}), postlar {c['items']}")
    print(f"  fayllar: media {c['media_files']}, sahifa nusxalari {c['page_copies']}, "
          f"dalil paketlari {c['evidence_packages']}, knowledge {c['knowledge_files']}")
    print(f"  bazalar: door1.db {z['door1_db'] / MB:.1f} MB (alembic {s['alembic']['door1'] or '-'}), "
          f"core.db {z['core_db'] / MB:.1f} MB (alembic {s['alembic']['core'] or '-'}), integrity_check ok")
    print(f"  hajm: {z['total'] / MB:.1f} MB (chegara {s['limits']['max_size_gb']:g} GB); chegara tufayli "
          f"ko'chirilmadi: {cap['files']} ta fayl ({cap['bytes'] / MB:.1f} MB)")
    if s["skipped"]["problems"]:
        print(f"  {len(s['skipped']['problems'])} ta fayl topilmadi yoki hashi mos emas "
              "(snapshot.json -> skipped.problems)")
    print(f"Ishga tushirish (README.md): DATA_ROOT={shlex.quote(s['path'])} python -m yadro stats")
    return 0
