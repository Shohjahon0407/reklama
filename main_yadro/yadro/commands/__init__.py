"""v3 command groups, one module each: register(sub) adds its subparsers and returns {command: handler}.

A module may define READ_ONLY_SAFE (command names that never write) so they also run on a DATA_ROOT
snapshot; every other command is refused there.
"""

from __future__ import annotations

import importlib

COMMAND_MODULES = ("registry_cmd", "evidence_cmd", "demo_cmd", "eval_cmd", "digest_cmd", "policy_cmd", "tv_cmd")


def register_all(sub) -> tuple[dict, set]:
    handlers: dict = {}
    read_only_safe: set = set()
    for name in COMMAND_MODULES:
        mod = importlib.import_module(f"yadro.commands.{name}")
        handlers.update(mod.register(sub))
        read_only_safe |= set(getattr(mod, "READ_ONLY_SAFE", ()))
    return handlers, read_only_safe
