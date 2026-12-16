"""The release-candidate gates of a repository whose protected verify.json names
`verify.release_branches`: QA and prod deploys only from a release branch, and the log of every
refusal (gate.log) the monitor shows."""

import fnmatch
import json
from datetime import datetime, timedelta
from typing import NoReturn

from qg import paths, queue
from qg.queue import RunState
from qg.util import die, now_iso, parse_iso

ASK_FOR_RC = (
    "create an rc branch (or ask the release manager for one), put the work on it and verify "
    "its tip: qg verify --release --ref rc/vNNN ..."
)
GUARDED_ENV = "prod"


def matches(branch: str, patterns: tuple[str, ...]) -> bool:
    """Tells whether `branch` matches one of the `patterns` globs."""
    return any(fnmatch.fnmatchcase(branch, glob) for glob in patterns)


def accepted(run: RunState, patterns: tuple[str, ...]) -> bool:
    """Tells whether `run` is a release run of a branch matching `patterns`."""
    return run.mode == "release" and matches(run.branch, patterns)


def refuse(repo: str, command: str, ref: str, reason: str) -> NoReturn:
    """Appends the refusal (time, repo, command, ref, reason) to gate.log and exits with
    `reason`."""
    log(repo, command, ref, reason)
    die(reason)


def log(repo: str, command: str, ref: str, reason: str) -> None:
    """Appends one refusal to gate.log: time, repo, command, ref and reason."""
    entry = {"time": now_iso(), "repo": repo, "command": command, "ref": ref, "reason": reason}
    with queue.locked():
        paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
        with paths.GATE_LOG.open("a") as out:
            out.write(json.dumps(entry) + "\n")


def recent(now: datetime, days: int) -> list[dict]:
    """Returns the gate.log refusals of the last `days` days before `now`, newest first."""
    if not paths.GATE_LOG.exists():
        return []
    since = now - timedelta(days=days)
    entries = [json.loads(line) for line in paths.GATE_LOG.read_text().splitlines() if line]
    return [entry for entry in reversed(entries) if parse_iso(entry["time"]) >= since]
