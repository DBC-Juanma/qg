"""Hands a finished run's verdict to whoever queued it: the Claude session that queued it, over
the messaging socket and token Claude Code gives its children (CLAUDE_CODE_MESSAGING_SOCKET,
CLAUDE_CODE_MESSAGING_TOKEN); every verdict is also appended to `verdicts_file()` and raised as
a desktop alert."""

import json
import os
import socket
import sys
from pathlib import Path

from qg import nightly, paths, queue, release, report
from qg.queue import RunState
from qg.util import now_iso

SOCKET_ENV = "CLAUDE_CODE_MESSAGING_SOCKET"
TOKEN_ENV = "CLAUDE_CODE_MESSAGING_TOKEN"
REQUESTERS_FILE = "requesters.json"
DELIVERED_FILE = "delivered"
SEND_SECONDS = 5


def verdicts_file() -> Path:
    """Returns the well-known file every delivered verdict line is appended to."""
    return paths.STATE_ROOT / "verdicts.log"


def requester_from_env(env: dict[str, str]) -> dict[str, str] | None:
    """Returns the Claude session of `env` (its socket and token), None outside one."""
    where, token = env.get(SOCKET_ENV, ""), env.get(TOKEN_ENV, "")
    return {"socket": where, "token": token} if where and token else None


def remember(run_id: str, requesters: list[dict[str, str]]) -> None:
    """Keeps who to tell when run `run_id` ends (see `_keep`)."""
    _keep(paths.run_dir(run_id) / REQUESTERS_FILE, requesters)


def remember_ticket(ticket_id: str, requesters: list[dict[str, str]]) -> None:
    """Keeps who asked release request `ticket_id`, until a release carries it."""
    _keep(ticket_file(ticket_id), requesters)


def ticket_file(ticket_id: str) -> Path:
    """Returns where the requesters of release request `ticket_id` are kept."""
    return paths.PENDING_PLANS / f"{ticket_id}.{REQUESTERS_FILE}"


def held(target: Path) -> list[dict[str, str]]:
    """Returns the requesters kept in `target`, none when it is absent."""
    return json.loads(target.read_text()) if target.is_file() else []


def _keep(target: Path, requesters: list[dict[str, str]]) -> None:
    """Adds `requesters` to `target`, a file only its owner may read: a token is a secret, never
    in request.json, the state or the report."""
    if not requesters:
        return
    known = held(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(known + [r for r in requesters if r not in known]) + "\n")


def shown(state: RunState) -> str:
    """Returns the words a run is shown with: its stored verdict (`report.label_of`), or its status
    when it did not end passed or failed (`report.status_words`)."""
    if state.status not in ("passed", "failed"):
        return report.status_words(state)
    return report.label_of(state, report.standing(state).verdict)


def message(state: RunState) -> str:
    """Returns the line a requester gets: the run, its stored verdict as it is shown, for a run
    that is not READY what blocks it and the next command, and where its report is."""
    held = report.standing(state)
    where = f"{Path(state.repo).name} {state.branch} @ {state.sha[:8]}"
    said = [f"qg run {state.id} ({where}): {shown(state)}."]
    if held.blocks:
        said.append(f"Blocks: {' || '.join(held.blocks)}.")
    if held.next:
        said.append(f"Next: {held.next}.")
    return " ".join([*said, f"Report: {paths.report_md(state.id)}"])


def send(requester: dict[str, str], text: str) -> bool:
    """Writes `text` as a user message to a Claude session's messaging socket after its auth
    line; False when the session is gone or refused the connection."""
    lines = [
        {"type": "auth", "token": requester["token"]},
        {"type": "user", "message": {"role": "user", "content": text}},
    ]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(SEND_SECONDS)
            client.connect(requester["socket"])
            client.sendall("".join(json.dumps(line) + "\n" for line in lines).encode())
            client.shutdown(socket.SHUT_WR)
    except OSError as exc:
        print(f"qg: verdict not delivered to {requester['socket']}: {exc}", file=sys.stderr)
        return False
    return True


def final_run(run_id: str) -> RunState | None:
    """Returns the run whose verdict became final when run `run_id` ended: itself, or for a
    phase run its release once every phase ended; None while a release still waits."""
    state = queue.load(run_id)
    if state.mode == "phase":
        if not state.release or not paths.state_file(state.release).exists():
            return None
        state = queue.load(state.release)
    if state.status not in queue.FINISHED or release.awaiting_phases(state):
        return None
    return state


def requesters_of(state: RunState) -> list[dict[str, str]]:
    """Returns who queued run `state`: its own requesters, else those of the run it retests or
    retries (an automatic retry keeps the session that asked the first attempt)."""
    current: RunState | None = state
    while current is not None:
        found = held(paths.run_dir(current.id) / REQUESTERS_FILE)
        if found or not current.retest_of or not paths.state_file(current.retest_of).exists():
            return found
        current = queue.load(current.retest_of)
    return []


def deliver(run_id: str) -> None:
    """Tells the requesters of the run whose verdict run `run_id` made final, once: the line goes
    to the verdicts file, to each Claude session that queued it, and to the desktop (a nightly
    run raises its own alert), since an inbox accepts a line without saying it took it."""
    state = final_run(run_id)
    if state is None:
        return
    try:
        descriptor = os.open(paths.run_dir(state.id) / DELIVERED_FILE, os.O_CREAT | os.O_EXCL)
    except FileExistsError:
        return
    os.close(descriptor)
    text = message(state)
    with verdicts_file().open("a") as handle:
        handle.write(f"{now_iso()} {text}\n")
    for item in requesters_of(state):
        send(item, text)
    if state.mode != "nightly":
        title = f"qg {Path(state.repo).name}: {shown(state)}"
        command = nightly.notification(title, text, nightly.LOW, nightly.DEFAULT_TIMEOUT)
        nightly.raise_alert(command, state.id)
