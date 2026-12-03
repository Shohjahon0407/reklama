"""python -m panel [--host 127.0.0.1] [--port 8080] [--data-root <demo snapshot>]"""

from __future__ import annotations

import argparse
import sys

import uvicorn

from panel.app import create_app
from panel.settings import ignored_data_paths, load_settings


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m panel", description="Ichki monitoring paneli")
    p.add_argument("--host", help="tinglash manzili (default 127.0.0.1 yoki PANEL_HOST)")
    p.add_argument("--port", type=int, help="port (default 8080 yoki PANEL_PORT)")
    p.add_argument("--data-root", help="demo nusxa papkasi (DATA_ROOT): faqat o'qiladi, harakatlar o'chiq")
    args = p.parse_args(argv)
    settings = load_settings(host=args.host, port=args.port, data_root=args.data_root)
    problem = settings.exposure_problem()
    if problem:
        print(f"Panel ishga tushmadi: {problem}", file=sys.stderr)
        return 2
    print(f"door1: {settings.door1_db}\ncore:  {settings.core_db}\nbilim: {settings.knowledge_dir}"
          + ("\nSANDBOX rejimi" if settings.sandbox else "")
          + (f"\nDEMO rejimi (DATA_ROOT={settings.data_root}): faqat o'qish, harakatlar o'chiq"
             if settings.read_only else "")
          + (f"\nBasic auth yoqiq ({settings.user})" if settings.auth_enabled else ""))
    if settings.read_only and ignored_data_paths():
        print(f"Ogohlantirish: DATA_ROOT berilgan, {', '.join(ignored_data_paths())} hisobga olinmadi", file=sys.stderr)
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
