"""What reached each env and what of it had to be fixed later: the deploy history and the
escapes, a defect found after a verified deploy, with the commit that brought it and the one
that fixed it."""

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qg import cycles, deployed, git, paths, queue, report
from qg.queue import RunState
from qg.util import atomic_write, die, now_iso

VERIFIED = "verified"
UNVERIFIED = "unverified"
HOTFIX = "hotfix"
FORCED = (HOTFIX, UNVERIFIED)
BY_HAND = "by hand"
CLEAN = "clean"
MINOR = "minor"
WARNED = "warned"
UNKNOWN_VERDICT = "verdict unknown"
VERDICTS = (CLEAN, MINOR, WARNED, *FORCED, BY_HAND, UNKNOWN_VERDICT)
CAUSES = ("requirement", "build", "unknown")
WINDOW_DAYS = 60


@dataclass(frozen=True)
class Deploy:
    """One deploy of a repo to an env: what was released, how qg let it through and, for a
    verified one, what its run still said (`said_of`), the open findings (acknowledged P1s
    included) and the warnings. `backfilled` marks one read from a closed
    cycle before the history existed; its notes are those of the run when it was read. A
    forced one keeps the `reason` given and the operator's `order`: a `hotfix` had its lite green
    and its review clean, an `unverified` one lacks what its `warnings` say."""

    repo: str
    env: str
    sha: str
    tree: str
    at: str
    how: str
    run: str = ""
    said: str = ""
    open: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    backfilled: bool = False
    reason: str = ""
    order: str = ""


@dataclass(frozen=True)
class Escape:
    """A defect found after a deploy: the commit that brought it, the commit that fixed it, and
    whether the requirement was missing or unclear (`requirement`), was clear and built wrong
    (`build`), or nobody can tell (`unknown`)."""

    repo: str
    brought: str
    fixed: str
    cause: str
    what: str
    at: str


def verified(
    repo: str, env: str, sha: str, tree: str, run: RunState, unseen: Sequence[str] = ()
) -> Deploy:
    """Returns the deploy of a commit a run verified, with what that run still said. For a
    clean merge of the run's commit, `unseen` holds the merge note then the commits the run
    never saw, `<sha> <subject>` each; they are kept as warnings, so it never reads `clean`."""
    found, warnings = report.deploy_notes(run)
    warnings = [*warnings, *unseen]
    said = said_of(found, warnings)
    return Deploy(repo, env, sha, tree, now_iso(), VERIFIED, run.id, said, found, warnings)


def said_of(found: list[str], warnings: list[str]) -> str:
    """Returns what a run said of the commit it let through: `warned` for a warning or a P0 or
    P1 left open (acknowledged), `minor` for only P2 and P3 left open, else `clean`."""
    if warnings or any(note.split(" ", 1)[0] in ("P0", "P1") for note in found):
        return WARNED
    return MINOR if found else CLEAN


def _read(path: Path) -> list[dict]:
    """Returns the records of a JSON-lines file, empty when it does not exist."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _append(path: Path, record: object) -> None:
    """Appends one dataclass record to a JSON-lines file under the queue lock."""
    with queue.locked():
        paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
        with path.open("a") as log:
            log.write(json.dumps(asdict(record)) + "\n")


def _recorded_notes(run: str) -> tuple[list[str], list[str]]:
    """Returns what a finished run said at its end, as its own files keep it: its open,
    undismissed findings and the warnings of its report.json."""
    findings = [
        report.note_of(f)
        for f in sorted(report.load_findings(run), key=lambda f: (f.severity, f.id))
        if f.status == "open" and f.dismissed is None
    ]
    kept = paths.report_json(run)
    warnings = json.loads(kept.read_text()).get("warnings", []) if kept.exists() else []
    return findings, warnings


def _backfilled() -> list[Deploy]:
    """Returns the deploys known before the history existed, oldest first: every cycle still
    closed and every last-deploy record no cycle accounts for. The cycles one deploy closed (a
    release and its phases) make one deploy, named after the release run when there is one,
    with what all their runs said, read from each run's own files; a run pruned since says
    nothing. A deploy rolled back since (its cycle reopened) is not known and left out."""
    closed: dict[tuple[str, str, str], list[cycles.Cycle]] = {}
    for cycle in cycles.list_all():
        if cycle.closed_at:
            closed.setdefault((cycle.repo, cycle.closed_env, cycle.closed_sha), []).append(cycle)
    found: list[Deploy] = []
    for (repo, env, sha), group in closed.items():
        runs = [c.closed_run for c in group if paths.state_file(c.closed_run).exists()]
        states = [queue.load(run) for run in dict.fromkeys(runs)]
        named = next((s.id for s in states if s.mode == "release"), group[0].closed_run)
        notes = [_recorded_notes(state.id) for state in states]
        left = list(dict.fromkeys(note for each, _ in notes for note in each))
        warned = list(dict.fromkeys(note for _, each in notes for note in each))
        found.append(
            Deploy(
                repo,
                env,
                sha,
                states[0].tree if states else "",
                min(c.closed_at or "" for c in group),
                VERIFIED,
                named,
                said_of(left, warned) if states else "",
                left,
                warned,
                backfilled=True,
            )
        )
    known = {(d.repo, d.env, d.sha) for d in found}
    for repo, envs in deployed.load().items():
        for env, entry in envs.items():
            if (repo, env, entry["sha"]) not in known:
                found.append(
                    Deploy(
                        repo,
                        env,
                        entry["sha"],
                        entry["tree"],
                        entry["at"],
                        BY_HAND,
                        backfilled=True,
                    )
                )
    return sorted(found, key=lambda deploy: deploy.at)


def history() -> list[Deploy]:
    """Returns every deploy, oldest first; the first read writes the backfilled ones."""
    if not paths.DEPLOYS.exists():
        with queue.locked():
            if not paths.DEPLOYS.exists():
                paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
                lines = "".join(json.dumps(asdict(d)) + "\n" for d in _backfilled())
                atomic_write(paths.DEPLOYS, lines)
    return sorted((Deploy(**raw) for raw in _read(paths.DEPLOYS)), key=lambda d: d.at)


def record_deploy(deploy: Deploy) -> None:
    """Adds a deploy to the history; a verified or by-hand one also becomes the env's last
    deploy, the base of the next plan. A forced one never does: the next release verifies it."""
    history()
    _append(paths.DEPLOYS, deploy)
    if deploy.how not in FORCED:
        deployed.record(deploy.repo, deploy.env, deploy.sha, deploy.tree)


def escapes() -> list[Escape]:
    """Returns every recorded escape, oldest first."""
    return [Escape(**raw) for raw in _read(paths.ESCAPES)]


def record_escape(repo: str, brought: str, fixed: str, cause: str, what: str) -> Escape:
    """Records an escape of `repo`; exits when a commit is unknown or the fix does not come after
    the commit that brought the defect."""
    if cause not in CAUSES:
        die(f"cause {cause!r} is not one of {', '.join(CAUSES)}")
    repo = git.canonical_repo(repo)
    brought_sha = git.resolve_commit(repo, brought)
    fixed_sha = git.resolve_commit(repo, fixed)
    if brought_sha == fixed_sha or not git.is_ancestor(repo, brought_sha, fixed_sha):
        die(f"{fixed_sha[:12]} does not come after {brought_sha[:12]}: the fix follows the defect")
    escape = Escape(repo, brought_sha, fixed_sha, cause, what, now_iso())
    _append(paths.ESCAPES, escape)
    return escape


def first_shipped(escape: Escape, deploys: list[Deploy]) -> Deploy | None:
    """Returns the oldest deploy of `deploys` that shipped the defect: its commit holds the one
    that brought it and not the one that fixed it. None when none did."""
    return next(
        (
            d
            for d in deploys
            if git.is_ancestor(escape.repo, escape.brought, d.sha)
            and not git.is_ancestor(escape.repo, escape.fixed, d.sha)
        ),
        None,
    )


def _share(part: int, whole: int) -> str:
    """Returns `part of whole (p%)`."""
    return f"{part} of {whole} ({part / whole:.1%})" if whole else f"{part} of 0"


def said(deploy: Deploy) -> str:
    """Returns what qg had said of a deploy: clean or warned for a verified one, unverified or
    by hand otherwise, `verdict unknown` for a backfilled one whose run is gone."""
    if deploy.how == VERIFIED:
        return deploy.said or UNKNOWN_VERDICT
    return deploy.how


def first_of_each_commit(deploys: list[Deploy]) -> list[Deploy]:
    """Returns `deploys` with a commit deployed again (a second `qg check` of it) kept once, at
    its first deploy."""
    firsts: dict[str, Deploy] = {}
    for deploy in deploys:
        firsts.setdefault(deploy.sha, deploy)
    return list(firsts.values())


def summary(days: int = WINDOW_DAYS, now: datetime | None = None) -> str:
    """Returns, per repo and env, the deploys of the last `days` days, how many first shipped a
    defect fixed later, split by what qg had said and by the defect's cause."""
    known = history()
    found = escapes()
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    head = f"Deploys and escapes of the last {days} days (history from "
    head += known[0].at[:10] if known else "nothing yet"
    backfill = [d for d in known if d.backfilled]
    if backfill:
        head += f"; until {backfill[-1].at[:10]} read back from closed cycles"
    lines = [head + ")"]
    for repo, env in sorted({(d.repo, d.env) for d in known}):
        deploys = first_of_each_commit([d for d in known if (d.repo, d.env) == (repo, env)])
        window = [d for d in deploys if datetime.fromisoformat(d.at) >= since]
        if not window:
            continue
        caught = [
            (e, first)
            for e in found
            if e.repo == repo
            if (first := first_shipped(e, deploys)) is not None and first in window
        ]
        needing = {id(first): first for _, first in caught}
        verdicts = [v for v in VERDICTS if any(said(d) == v for d in window)]
        counts = ", ".join(f"{v} {sum(1 for d in window if said(d) == v)}" for v in verdicts)
        lines += ["", f"{Path(repo).name} {env}: {len(window)} deploys ({counts})"]
        lines.append(f"  needed a fix later: {_share(len(needing), len(window))}")
        for verdict in (CLEAN, MINOR, WARNED):
            if verdict in verdicts:
                hit = sum(1 for d in needing.values() if said(d) == verdict)
                total = sum(1 for d in window if said(d) == verdict)
                lines.append(f"  after a {verdict} verdict: {_share(hit, total)}")
        for forced in (d for d in window if d.how in FORCED and d.order):
            lines.append(
                f"  {forced.how} {forced.at[:10]} {forced.sha[:9]}: {forced.reason} "
                f"[order: {forced.order}]"
            )
        if caught:
            causes = ", ".join(f"{c} {sum(1 for e, _ in caught if e.cause == c)}" for c in CAUSES)
            lines.append(f"  causes: {causes}")
        for escape, first in caught:
            run = f", run {first.run}" if first.run else ""
            lines.append(
                f"  - {first.at[:10]} {first.sha[:9]} ({said(first)}{run}): {escape.what} "
                f"[{escape.cause}; brought {escape.brought[:9]}, fixed {escape.fixed[:9]}]"
            )
    loose = [e for e in found if first_shipped(e, [d for d in known if d.repo == e.repo]) is None]
    if loose:
        lines += ["", "Escapes no recorded deploy shipped:"]
        lines += [f"  - {Path(e.repo).name}: {e.what} [brought {e.brought[:9]}]" for e in loose]
    return "\n".join(lines)
