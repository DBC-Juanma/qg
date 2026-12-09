"""What a nightly run did, at the top of its report.md, and the desktop alert it ends with."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Protocol

from qg import audit, ledger, paths, queue
from qg.queue import RunState, StageState
from qg.util import elapsed, human

SEVERITIES = ("P0", "P1", "P2", "P3")
QUEUED_SEVERITY = re.compile(r"\[(P[0-3]) ")
REASON_CHARS = 200
TOP_FINDINGS = 5
STOPPED = ("failed", "cancelled")
NOTIFY_SECONDS = 30
LOW, CRITICAL = 0, 2
STICKY, DEFAULT_TIMEOUT = 0, -1


class Graded(Protocol):
    """A run finding as the digest reads it."""

    id: str
    severity: str
    title: str


def short(text: str) -> str:
    """Returns `text` on one line, cut to REASON_CHARS characters."""
    line = " ".join(text.split())
    return line if len(line) <= REASON_CHARS else line[: REASON_CHARS - 1] + "…"


def _audit(run_id: str) -> dict[str, Any] | None:
    """Returns the run's audit/audit.json, None when the audit never wrote it."""
    said = paths.audit_dir(run_id) / "audit.json"
    return json.loads(said.read_text()) if said.is_file() else None


def _queued(audit: dict[str, Any] | None) -> list[str]:
    """Returns every item the audit queued for the operator, over all its lenses."""
    if audit is None:
        return []
    return [item for found in audit["lenses"].values() for item in found["queued"]]


def _severity(item: str) -> str:
    """Returns the P0-P3 an audit queue item names, P3 when it names none."""
    found = QUEUED_SEVERITY.search(item)
    return found.group(1) if found else "P3"


def stage_log(run_id: str, name: str) -> Path:
    """Returns the log a stage wrote: its own, its agent's, the audit's, else executor.log."""
    logs = paths.logs_dir(run_id)
    for log in (logs / f"{name}.log", logs / f"{name}-agent.log"):
        if log.is_file():
            return log
    if name == "simplify" and paths.audit_dir(run_id).is_dir():
        return paths.audit_dir(run_id)
    return paths.run_dir(run_id) / "executor.log"


def stage_reason(state: RunState, name: str, stage: StageState) -> str:
    """Returns why a stage ended as it did in one short line; the audit's deferrals included
    unless the whole simplify was deferred, whose summary names them."""
    said = short(stage.summary) or stage.status
    audit = _audit(state.id) if name == "simplify" and stage.status != "skipped" else None
    if audit is not None and audit.get("deferred"):
        said += f" ({audit['deferred']} audit part(s) deferred to the next night: time limit)"
    return said


def _cost(state: RunState, name: str, stage: StageState) -> float | None:
    """Returns a stage's cost; a simplify that failed in its audit costs what the audit spent."""
    if stage.cost_usd is not None:
        return stage.cost_usd
    audit = _audit(state.id) if name == "simplify" else None
    return audit["cost_usd"] if audit is not None else None


def stopped_at(state: RunState) -> tuple[str, str]:
    """Returns the suite stage that ended a run that did not pass and why; `run` when no stage
    did. Simplify never stops the suite: `simplified` reports it."""
    for name, stage in state.stages.items():
        if stage.status in STOPPED and name != "simplify":
            return name, stage_reason(state, name, stage)
    return "run", short(state.error or state.status)


def _counts(state: RunState, findings: list[Graded]) -> str:
    """Returns the findings of the run and of its audit queue by severity, and the failures
    (tests, rules) each stage listed."""
    graded = [f.severity for f in findings] + [_severity(i) for i in _queued(_audit(state.id))]
    counts = ", ".join(f"{level} {graded.count(level)}" for level in SEVERITIES)
    failing = [
        f"{name} {len(stage.failures)}" for name, stage in state.stages.items() if stage.failures
    ]
    return f"{counts}; stage failures: {', '.join(failing) or 'none'}"


def _top(state: RunState, findings: list[Graded]) -> list[str]:
    """Returns the most severe findings of the run and its audit queue, TOP_FINDINGS at most."""
    items = [(f.severity, f"`{f.id}` {f.title}") for f in findings]
    items += [(_severity(item), item) for item in _queued(_audit(state.id))]
    ranked = sorted(items, key=lambda pair: SEVERITIES.index(pair[0]))
    return [f"- {level}: {text}" for level, text in ranked[:TOP_FINDINGS]]


def simplified(state: RunState) -> str:
    """Returns how the nightly's simplify ended and why, `not run` when the run had none."""
    stage = state.stages.get("simplify")
    if stage is None:
        return "not run"
    return f"{stage.status}: {stage_reason(state, 'simplify', stage)}"


def changed(state: RunState) -> str:
    """Returns what the nightly's simplify committed, or `nothing`."""
    applied = paths.simplify_dir(state.id) / "applied.diff"
    if not state.simplified_ref or not applied.is_file():
        return "nothing"
    files = re.findall(r"^diff --git a/(\S+) ", applied.read_text(), re.MULTILINE)
    branch = state.simplified_ref.removeprefix("refs/heads/")
    return f"{len(files)} file(s) in `{state.sha[:12]}` on `{branch}`: {', '.join(files)}"


def unread(state: RunState) -> list[str]:
    """Returns the digest's lines on the audit parts of the run's repository still unread, from
    its ledger: one heading and one line per part; none when every part was read."""
    left = ledger.outstanding(state.repo)
    if not left:
        return []
    return [
        f"- unread: {len(left)} audit part(s), read first the next night; a security part "
        f"still unread {audit.SECURITY_UNREAD_NIGHTS} nights after it was first fails the audit:"
    ] + [
        f"  - {entry['lens']} `{entry['commit'][:9]}` part {entry['part']} of {entry['parts']}, "
        f"unread since {entry['since']}: {short(entry['unread'])}"
        for entry in left
    ]


def _unread_count(state: RunState) -> str:
    """Returns the alert's count of audit parts still unread, empty when there are none."""
    left = len(ledger.outstanding(state.repo))
    return f"; {left} audit part(s) unread" if left else ""


def _simplify_note(state: RunState) -> str:
    """Returns the alert's note on a simplify that did not pass, empty when it passed or never
    ran."""
    stage = state.stages.get("simplify")
    return "" if stage is None or stage.status == "passed" else f"; simplify {simplified(state)}"


def digest(state: RunState, verdict: str, findings: list[Graded]) -> list[str]:
    """Returns report.md's opening section on a nightly run: when, what range, each stage, what
    it found and what it changed."""
    audit = _audit(state.id)
    commits = f" ({audit['commits']} commit(s) audited)" if audit and "commits" in audit else ""
    covered = f"`{(state.base or '-')[:12]}..{(state.requested_sha or state.sha)[:12]}`"
    duration = human(elapsed(state.started, state.ended))
    lines = [
        "## What the nightly did",
        "",
        f"- outcome: **{state.status}** ({verdict})",
        f"- ran: {state.started or '-'} to {state.ended or '-'} ({duration})",
        f"- covered: {covered}{commits}",
    ]
    if state.status != "passed":
        name, why = stopped_at(state)
        log = stage_log(state.id, name) if name in state.stages else paths.run_dir(state.id)
        lines.append(f"- stopped at: {name}: {why}; log: {log}")
    lines += [
        f"- simplify: {simplified(state)}",
        f"- found: {_counts(state, findings)}",
        f"- changed: {changed(state)}",
    ]
    lines += unread(state) + [""]
    lines += ["| stage | status | duration | cost | turns | reason | log |"]
    lines += ["|---|---|---|---|---|---|---|"]
    for name, stage in state.stages.items():
        cost = _cost(state, name, stage)
        failed = stage.status in STOPPED
        lines.append(
            f"| {name} | {queue.stage_text(stage)} | {human(elapsed(stage.started, stage.ended))} "
            f"| {'-' if cost is None else f'${cost:.2f}'} "
            f"| {'-' if stage.turns is None else stage.turns} "
            f"| {stage_reason(state, name, stage).replace('|', '/') if failed else '-'} "
            f"| {stage_log(state.id, name) if failed else '-'} |"
        )
    top = _top(state, findings)
    if top:
        lines += ["", "Top findings:", ""] + top
    return lines + [""]


def _gvariant(text: str) -> str:
    """Returns `text` as a GVariant string literal for gdbus."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def notification(summary: str, body: str, urgency: int, timeout_ms: int) -> list[str]:
    """Returns the gdbus call that shows `summary` and `body` through the desktop's
    org.freedesktop.Notifications; urgency 0 low, 2 critical, timeout 0 sticky."""
    return [
        "gdbus",
        "call",
        "--session",
        "--dest",
        "org.freedesktop.Notifications",
        "--object-path",
        "/org/freedesktop/Notifications",
        "--method",
        "org.freedesktop.Notifications.Notify",
        "qg",
        "0",
        "''",
        _gvariant(summary),
        _gvariant(body),
        "[]",
        f"{{'urgency': <byte {urgency}>}}",
        f"int32 {timeout_ms}",
    ]


def alert(state: RunState, findings: list[Graded], verdict: str, tasks: Path) -> list[str]:
    """Returns the desktop notification of a finished nightly run, its verdict in the title and
    its task list's path last: critical and sticky unless it passed, low with the server's
    default timeout when it did."""
    project = Path(state.repo).name
    title = f"qg nightly {project}: {state.status}, {verdict}"
    if state.status == "passed":
        ran = human(elapsed(state.started, state.ended))
        body = (
            f"ran {ran}; found {_counts(state, findings)}; changed {changed(state)}"
            f"{_unread_count(state)}{_simplify_note(state)} — {tasks}"
        )
        return notification(title, body, LOW, DEFAULT_TIMEOUT)
    name, why = stopped_at(state)
    body = f"{name}: {why}{_unread_count(state)}{_simplify_note(state)} — {tasks}"
    return notification(title, body, CRITICAL, STICKY)


def notify(state: RunState, findings: list[Graded], verdict: str, tasks: Path) -> None:
    """Raises the desktop alert of a finished nightly run."""
    raise_alert(alert(state, findings, verdict, tasks), state.id)


def raise_alert(command: list[str], run_id: str) -> None:
    """Runs the desktop alert `command` of run `run_id`; a missing or failing gdbus is a warning
    in the run's log, never a failure of the run."""
    if shutil.which(command[0]) is None:
        print(
            f"qg: warning: {command[0]} not found, no desktop alert for {run_id}", file=sys.stderr
        )
        return
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=NOTIFY_SECONDS)
    except subprocess.TimeoutExpired:
        print(f"qg: warning: {command[0]} hung {NOTIFY_SECONDS}s, no alert", file=sys.stderr)
        return
    if done.returncode:
        print(
            f"qg: warning: {command[0]} exited {done.returncode}: {done.stderr.strip()}",
            file=sys.stderr,
        )
