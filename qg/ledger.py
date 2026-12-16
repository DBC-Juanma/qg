"""The nightly audit's ledger of a repository: the units each lens finished, and those it left
unread, which every nightly reads first and lists until they are read."""

import json
from pathlib import Path
from typing import Any

from qg import paths
from qg.util import atomic_write


def ledger_file(repo: str) -> Path:
    """Returns the ledger of the canonical repository path `repo`."""
    return paths.AUDIT_LEDGER / f"{paths.repo_key(repo)}.json"


def entries(repo: str) -> list[dict[str, Any]]:
    """Returns every entry of the ledger of `repo`, finished and unread units alike."""
    target = ledger_file(repo)
    return json.loads(target.read_text()) if target.is_file() else []


def write(repo: str, kept: list[dict[str, Any]]) -> None:
    """Replaces the ledger of `repo` with the entries `kept`."""
    target = ledger_file(repo)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, json.dumps(kept, indent=2, ensure_ascii=False) + "\n")


def outstanding(repo: str) -> list[dict[str, Any]]:
    """Returns the unread entries of the ledger of `repo` that no later finished unit covers,
    oldest first: the parts every nightly lists and reads first until they are read."""
    found = entries(repo)
    done: dict[str, set[tuple[str, str]]] = {}
    for entry in found:
        if "unread" not in entry:
            done.setdefault(entry["lens"], set()).update(
                (entry["commit"], name) for name in entry["files"]
            )
    return [
        entry
        for entry in found
        if "unread" in entry
        and not all(
            (entry["commit"], name) in done.get(entry["lens"], set()) for name in entry["files"]
        )
    ]
