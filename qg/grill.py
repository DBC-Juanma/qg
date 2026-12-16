"""Evidence of a finished grill: the operator's Finish on a /grill-with-ui page.

A grill is a session folder `~/.grill-with-ui/sessions/<key>/<id>/` (grill-with-ui's server.mjs).
Its `events.jsonl` is written only by the page, one `send` line per press of the operator; its
`state.json` is written by the agent. A grill is finished when `events.jsonl` holds a `send` with
a `finish` action and `state.json` `finished.doc` names the doc. The project is the repository
the grill ran in: the real path of the owner of its git common directory, as server.mjs keys it.
The folder is always the user's ~/.grill-with-ui, from the password database: neither GRILL_HOME
nor HOME, which the checked session can set, moves the evidence.
"""

import json
import os
import pwd
import re
from datetime import datetime
from pathlib import Path

from qg import git

LINE = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?Grill(?::\*\*|\*\*:|:)[ \t]*`?([^\s`]+)", re.M)


def home() -> Path:
    """Returns grill-with-ui's folder, ~/.grill-with-ui of the user running qg (its home from the
    password database, not from the environment)."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".grill-with-ui"


def _key(project: str) -> str:
    """Returns server.mjs's session key of `project`: its path without the leading slash, with
    every run of slashes and colons as one dash."""
    return re.sub(r"[\\/:]+", "-", re.sub(r"^[\\/]+", "", project))


def _relative(base: str, doc: str) -> str:
    """Returns `doc` (relative to `base` or absolute, a `#anchor` dropped) as a path relative to
    `base` when it lies inside it, else as its real absolute path."""
    real = os.path.realpath(os.path.join(base, doc.split("#", 1)[0]))
    inside = os.path.relpath(real, os.path.realpath(base))
    return real if inside == ".." or inside.startswith("../") else inside


def relative(repo: str, doc: str) -> str | None:
    """Returns `doc` relative to the checkout `repo`, None when it lies outside it."""
    found = _relative(repo, doc)
    return None if os.path.isabs(found) else found


def _finishes(session: Path, project: str, wanted: str) -> list[datetime]:
    """Returns the time of every `send` line of `session`'s event log that holds a `finish`
    action for doc `wanted` (relative to `project`): the page sends the doc it shows with Finish,
    so such a Finish backs that doc alone; a Finish from before the page sent it backs whatever doc
    the session records."""
    times = []
    for line in (session / "events.jsonl").read_text().splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        actions = event.get("actions") if event.get("type") == "send" else None
        if isinstance(actions, list) and any(
            isinstance(a, dict)
            and a.get("type") == "finish"
            and ("doc" not in a or _relative(project, str(a["doc"])) == wanted)
            for a in actions
        ):
            times.append(datetime.fromisoformat(event["at"]))
    return times


def finished_at(repo: str, doc: str) -> datetime | None:
    """Returns when the operator last pressed Finish on a grill of the repository of checkout
    `repo` whose `finished.doc` is `doc` (relative to `repo` or absolute); None when no such grill
    has a Finish in its events.jsonl."""
    project = git.own_repo(repo)
    wanted = _relative(repo, doc)
    found = []
    sessions = home() / "sessions"
    for state_file in sorted((sessions / _key(project)).glob("*/state.json")):
        if _moved(sessions, state_file.parent):
            continue
        state = json.loads(state_file.read_text())
        done = state.get("finished")
        if not isinstance(done, dict) or not isinstance(done.get("doc"), str):
            continue
        if os.path.realpath(str(state.get("project") or "")) != project:
            continue
        if _relative(project, done["doc"]) != wanted:
            continue
        found += _finishes(state_file.parent, project, wanted)
    return max(found, default=None)


def _moved(sessions: Path, session: Path) -> bool:
    """Tells whether a grill session folder, or its event log, is a symlink or resolves outside the grill home's
    sessions: such a session was put there by hand, not by the page."""
    log = session / "events.jsonl"
    root = os.path.realpath(sessions)
    return (
        session.is_symlink()
        or log.is_symlink()
        or (log.exists() and log.stat().st_nlink > 1)
        or not os.path.realpath(session).startswith(root + "/")
        or not os.path.realpath(log).startswith(root + "/")
    )


def cited(text: str) -> list[str]:
    """Returns the docs the `Grill: <doc>` lines of a plan name, in order."""
    return LINE.findall(text)


def _holds(text: str, word: str) -> bool:
    """Tells whether `text` holds `word` as a whole word."""
    return re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text) is not None


def committed_cite(repo: str, doc: str, words: list[list[str]], after: datetime) -> str | None:
    """Returns why the doc `doc` of a grill finished at `after` does not cite every group of
    `words` (one word of each group, whole) as first committed: the version a commit of `repo`
    on any branch first added after `after` is read, so a later edit, an uncommitted file or a
    doc committed before the Finish does not count; None when it cites them."""
    root = git.own_repo(repo)
    rel = relative(root, doc)
    if rel is None:
        return f"{doc} lies outside {root}, so it is not committed"
    log = git.out(root, "log", "--all", "--diff-filter=A", "--format=%H %cI", "--", rel)
    added = [line.split() for line in log.splitlines() if line.strip()]
    later = [sha for sha, at in reversed(added) if datetime.fromisoformat(at) >= after]
    if not later:
        return f"{rel} is not committed after the grill's Finish ({after.isoformat()})"
    text = git.show(root, later[0], rel) or ""
    if not all(any(_holds(text, word) for word in group) for group in words):
        return f"{rel} as first committed ({later[0][:9]}) does not cite " + " and ".join(
            " or ".join(group) for group in words
        )
    return None
