"""Readers for every door. The core reads only through here and writes nothing but
analysis_status (mark_status). Adding a door = adding a module with the same functions."""

from types import ModuleType

from main_yadro.readers import door1, door2

DOORS: dict[str, ModuleType] = {door1.GATE: door1, door2.GATE: door2}


def door(gate: str) -> ModuleType:
    try:
        return DOORS[gate]
    except KeyError:
        raise ValueError(f"no reader for gate {gate!r}; known: {sorted(DOORS)}") from None


def get_pending_items(limit: int = 50) -> list:
    """Pending items from every door, oldest first within each door."""
    items = []
    for module in DOORS.values():
        items.extend(module.get_pending_items(limit=limit - len(items)))
        if len(items) >= limit:
            break
    return items
