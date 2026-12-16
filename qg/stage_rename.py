"""The one-time rename of the stored stage "simplify" to "audit", run when the runner starts."""

import copy
import json
from pathlib import Path
from typing import Any

from qg import paths, queue
from qg.util import atomic_write

OLD, NEW = "simplify", "audit"
FILES = ("state", "request", "report")


class Conflict(Exception):
    """A stored run holds both the old and the new name in one place."""


def _renamed(mapping: dict[str, Any], old: str, new: str, where: str) -> dict[str, Any]:
    """Returns `mapping` with key `old` renamed `new` in place, order kept; raises Conflict when
    both are there."""
    if old not in mapping:
        return mapping
    if new in mapping:
        raise Conflict(f"{where}: holds both {old!r} and {new!r}")
    return {new if key == old else key: value for key, value in mapping.items()}


def _stage_set(data: dict[str, Any], where: str) -> None:
    """Renames the old stage in `data`'s stage_set and its stages."""
    if OLD in data.get("stage_set", []):
        if NEW in data["stage_set"]:
            raise Conflict(f"{where}: stage_set holds both {OLD!r} and {NEW!r}")
        data["stage_set"] = [NEW if name == OLD else name for name in data["stage_set"]]
    if isinstance(data.get("stages"), dict):
        data["stages"] = _renamed(data["stages"], OLD, NEW, f"{where}: stages")


def _config(config: dict[str, Any], where: str) -> None:
    """Moves stages.simplify to audit.simplify and timeouts_minutes.simplify to
    timeouts_minutes.audit in a stored verify.json."""
    stages = config.get("stages")
    if isinstance(stages, dict) and OLD in stages:
        audit = config.setdefault("audit", {})
        if OLD in audit:
            raise Conflict(f"{where}: config holds both stages.{OLD} and audit.{OLD}")
        audit[OLD] = stages.pop(OLD)
    timeouts = config.get("timeouts_minutes")
    if isinstance(timeouts, dict):
        config["timeouts_minutes"] = _renamed(
            timeouts, OLD, NEW, f"{where}: config timeouts_minutes"
        )


def _migrate_file(path: Path, run_id: str) -> bool:
    """Rewrites one stored file of a run; True when it changed."""
    before = json.loads(path.read_text())
    data = copy.deepcopy(before)
    where = f"{run_id}/{path.name}"
    _stage_set(data, where)
    if path.name == "request.json" and isinstance(data.get("config"), dict):
        _config(data["config"], where)
    if data == before:
        return False
    atomic_write(path, json.dumps(data, indent=2) + "\n")
    return True


def migrate() -> list[str]:
    """Renames the stage in every stored run's state, request and report under the queue lock;
    returns the ids of the runs it rewrote, in order. A second pass rewrites nothing."""
    changed = []
    with queue.locked():
        for run_dir in sorted(p for p in paths.RUNS.iterdir() if p.is_dir()):
            files = [run_dir / f"{name}.json" for name in FILES]
            rewrote = [_migrate_file(path, run_dir.name) for path in files if path.is_file()]
            if any(rewrote):
                changed.append(run_dir.name)
    return changed
