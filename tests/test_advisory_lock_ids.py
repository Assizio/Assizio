"""#384: two jobs sharing one PostgreSQL advisory lock id make each skip the other's run. Every id is its own, and (#411)
every id is defined once, in app/platform/services/lock_ids.py.

Core's tests. Those that need ee/ are in ee/tests/test_advisory_lock_ids.py.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.template_files import product_code  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


LOCK = re.compile(r"^([A-Z_]*(?:LOCK_ID|LOCK_KEY|LOCK_CLASS))\s*=\s*([0-9_]{6,})\b", re.M)


def _locks() -> list[tuple[str, str, int]]:
    found = []
    for path in product_code(".py"):
        if "migrations" in path.parts:
            continue
        for name, value in LOCK.findall(path.read_text(encoding="utf-8")):
            found.append((path.relative_to(ROOT).as_posix(), name, int(value.replace("_", ""))))
    return found


def test_every_advisory_lock_id_is_used_once():
    locks = _locks()
    assert len(locks) >= 15  # the scan finds the constants it is meant to guard
    ids: dict[int, str] = {}
    for where, name, value in locks:
        assert value not in ids, f"{where}:{name} reuses the advisory lock id {value} of {ids[value]}"
        ids[value] = f"{where}:{name}"


REGISTRY = "app/platform/services/lock_ids.py"


def test_every_lock_id_is_defined_in_the_registry_and_nowhere_else():
    """#411: a lock id written into some module again could collide unseen; the registry is the one place."""
    outside = [(where, name) for where, name, _ in _locks() if where != REGISTRY]
    assert outside == [], f"define these in app/platform/services/lock_ids.py and import them: {outside}"


def test_registry_ids_fit_a_postgresql_bigint_and_the_worker_has_its_own():
    from app.platform.services import lock_ids

    values = [value for where, name, value in _locks() if where == REGISTRY]
    assert len(values) >= 20
    assert all(0 < value < 2**63 for value in values)
    assert lock_ids.JOB_HOUSEKEEPING_LOCK_ID in values
