"""What a nightly of a release repository found first, filed into its RC inbox as finding entries
for the release seat to decide (design D4), and the dismissal of a QA finding the tester got wrong
(`qg dismiss`)."""

import hashlib
import os

from qg import backlog, config, cycles, nightly_tasks, paths, queue, rc, report, topics
from qg.util import agent_session, die, now_iso

SERIOUS = ("P0", "P1")
MINOR = ("P2", "P3")
OPERATOR = "operator"
RELEASE_MANAGER = "release manager"


def lineage(run_id: str) -> set[str]:
    """Returns `run_id` and every run it retests, back to the first attempt of its night."""
    found = set()
    current: str | None = run_id
    while current is not None:
        found.add(current)
        current = queue.load_request(current).retest_of
    return found


def battery_id(repo: str, check: str, signature: str) -> str:
    """Returns the finding id of a battery failure group: B- and six hex digits of its repository,
    check and signature."""
    return "B-" + hashlib.sha1(f"{repo}\0{check}\0{signature}".encode()).hexdigest()[:6]


def _named(repo: str) -> set[str]:
    """Returns every finding id a line of the inbox of `repo` names: pending, taken or dropped."""
    return {
        found
        for line in rc._lines(rc.inbox_file(repo))
        if line.get("finding")
        for found in line["finding"].split(",")
    }


def _drafts(
    repo: str, run_id: str, tasks: list[nightly_tasks.Task], source: str
) -> list[tuple[str, str, str]]:
    """Returns (title, notes, finding) of each entry nightly `run_id` of `repo` has to file: its
    first-ingested P0/P1 audit findings one by one, its P2/P3 together, then its battery failure
    groups but infrastructure ones (a stage that named no scenario is keyed by its kind, not its
    counts), leaving out every id the inbox already names."""
    seen = _named(repo)

    def fresh(ids: list[str]) -> list[str]:
        kept = [found for found in ids if found not in seen]
        seen.update(kept)
        return kept

    night = lineage(run_id)
    items = [i for i in backlog.load(repo) if i.run_id in night and i.lens != backlog.SIMPLIFY]
    store = str(backlog.store(repo))
    drafts = [(i.text, store, i.id) for i in items if i.severity in SERIOUS and fresh([i.id])]
    minor = fresh([i.id for i in items if i.severity in MINOR])
    if minor:
        title = f"{len(minor)} P2/P3 audit findings from {source}"
        drafts.append((title, store, ",".join(minor)))
    for task in tasks:
        if task.check != "battery" or task.kind == nightly_tasks.INFRA:
            continue
        signature = nightly_tasks.battery_signature(task.error)
        stable = f"stage {task.kind}" if task.names == [task.check] else signature
        found = battery_id(repo, task.check, stable)
        if fresh([found]):
            drafts.append((f"battery {task.kind}: {signature}", ", ".join(task.names), found))
    return drafts


def file_night(run_id: str) -> list[int]:
    """Files into the RC inbox what finished nightly `run_id` found first; returns the numbers of
    the entries it filed. A repository without release_branches gets none and no git runs for it;
    one with no RC file on the ref the open RC is read from (rc.open_ref) gets none."""
    request = queue.load_request(run_id)
    cfg = config.parse(request.config, f"request of run {run_id}")
    if not cfg.release_branches or not rc.has_rc_at(request.repo, rc.open_ref(request.repo)):
        return []
    report, tasks = nightly_tasks.of_run(run_id)
    source = f"nightly {nightly_tasks.night_of(report).isoformat()}"
    return [
        rc.propose(
            request.repo,
            rc.entry(title, None, None, None, None, "nightly", notes, source=source, finding=found),
        )[0]
        for title, notes, found in _drafts(request.repo, run_id, tasks, source)
    ]


def dismisser(repo: str) -> str:
    """Returns who the caller dismisses a QA finding of `repo` as: OPERATOR from the operator's
    own terminal, outside any agent session; RELEASE_MANAGER for the session (util.agent_session)
    the release seat of the repository's project names, read as the guard reads it, when that is
    the Claude Code session (CLAUDE_CODE_SESSION_ID) the caller runs in. Exits for any other
    session: an Antigravity one too, even if it took the seat."""
    session = agent_session()
    if not session:
        return OPERATOR
    guard = rc._guard()
    project = guard.project_of(rc.root_of(repo))
    holder = guard.seat_holder(project) if project is not None else None
    if holder is None or holder != os.environ.get("CLAUDE_CODE_SESSION_ID"):
        die(
            f"only the Claude Code session holding the release seat of {project} dismisses a "
            f"QA finding (seat: {holder or 'free'}; this session: {session})"
        )
    return RELEASE_MANAGER


def carriers(run_id: str, finding_id: str) -> list[tuple[str, list[report.Finding]]]:
    """Returns run `run_id` and every later finished run of its cycle that hold finding
    `finding_id` open and undismissed, oldest first, each with all its findings. Exits when the
    run is not finished, has no such finding or does not hold it open, and for a coverage gap
    (G-), which closes only when its flow is walked or the operator acknowledges it."""
    if finding_id.startswith("G-"):
        die(
            f"{finding_id} is a coverage gap: it closes when its flow is walked, or as a P1 when "
            "the operator acknowledges it (qg ack)"
        )
    state = queue.load(run_id)
    if state.status not in queue.FINISHED:
        die(f"run {run_id} is still {state.status}; findings are dismissed once it finished")
    match = [f for f in report.load_findings(run_id) if f.id == finding_id]
    if not match:
        die(f"run {run_id} has no finding {finding_id!r}")
    if match[0].status != "open" or match[0].dismissed is not None:
        die(f"{finding_id} of run {run_id} is {report.status_word(match[0])}, not open")
    later = [
        other
        for other in cycles.load(state.cycle).runs
        if other > run_id
        and paths.state_file(other).exists()
        and queue.load(other).status in queue.FINISHED
    ]
    held = [(other, report.load_findings(other)) for other in [run_id, *later]]
    return [(other, found) for other, found in held if _open(found, finding_id)]


def _open(found: list[report.Finding], finding_id: str) -> list[report.Finding]:
    """Returns the records of `finding_id` in `found` that are open and undismissed."""
    return [f for f in found if f.id == finding_id and f.status == "open" and not f.dismissed]


def serious(run_id: str, finding_id: str) -> bool:
    """Tells whether `finding_id` is a P0 or P1 in run `run_id` or in a later run that carries it
    (a plan can raise it there), so only the operator dismisses it."""
    return any(
        f.severity in SERIOUS
        for _, found in carriers(run_id, finding_id)
        for f in _open(found, finding_id)
    )


def dismiss(run_id: str, finding_id: str, why: str, who: str) -> None:
    """Writes the dismissal of open finding `finding_id` by `who`, with the reason `why` and the
    date, into every run that carries it (`carriers`), and rewrites their reports and pages. The
    finding no longer blocks, the report and the cycle page show who, when and why, and no later
    QA pass of the cycle carries it. Exits when `why` is empty."""
    if not why.strip():
        die("a dismissal needs its written reason")
    decision = report.Dismissal(who=who, when=now_iso(), note=why.strip())
    for other, found in carriers(run_id, finding_id):
        for finding in _open(found, finding_id):
            finding.dismissed = decision
        report.save_findings(other, found)
        report.refresh(other)
        topics.refresh(other)
