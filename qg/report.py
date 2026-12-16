"""Findings, verdicts, report.json and report.md of a run, and the static board of every branch."""

import html
import json
import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from qg import (
    acs,
    checkers,
    config,
    cycles,
    loop_context,
    nightly,
    paths,
    phase_scope,
    plan,
    queue,
    redact,
    release,
    results,
)
from qg.config import Policy
from qg.proc import KILL_CODES
from qg.queue import Request, RunState, StageState
from qg.util import atomic_write, die, elapsed, human, now_iso

SEVERITIES = ("P0", "P1", "P2", "P3")
FINDING_STATUSES = ("open", "fixed")
CONFIRMED = "confirmed"
REFUTED = "refuted"
UNJUDGED = "error"
VERDICTS = (CONFIRMED, REFUTED, UNJUDGED)
RED = "red"
PROBE_ERROR = "error"
NO_PROBE = "none"
PROBE_STATUSES = (RED, PROBE_ERROR, NO_PROBE)
ACCEPTED = "accepted"
REJECTED = "rejected"
REVIEWS = ("", ACCEPTED, REJECTED)
GREEN = "green"
CONTRADICTS = "contradicts"
FLIP_FAILED = "failed"
SPECIAL_CASE = "special-case"
FLIP_STATUSES = ("", GREEN, CONTRADICTS, FLIP_FAILED, SPECIAL_CASE)
VARIANT_STATUSES = ("", RED, PROBE_ERROR)
PATCHED = (GREEN, CONTRADICTS)
READY = "READY"
NOT_READY = "NOT READY"
NO_QA = "READY (no QA)"
SHOWN_BLOCKERS = 5
FAILING_SHOWN = 3
TAIL_LINES = 3
TAIL_BYTES = 65536
LINE_SHOWN = 200
REASON_SHOWN = 300
FINDINGS_RULE = (
    "P0 and P1 block: fix them and they are re-verified by the next run of the cycle "
    "(qg retest {run}). P2 and P3 never block and need no run: fix them in the working tree, "
    "commit, and close each with qg fixed {run} <finding> --commit <sha> --note <text>; "
    "no later QA pass re-checks them."
)
UNREVIEWED_SHOWN = 40


@dataclass
class Ack:
    """The operator's acknowledgement of a P1 finding: a note, it gates nothing."""

    who: str
    when: str
    note: str


@dataclass
class Verification:
    """The independent verifier's judgement of a P0: confirmed, refuted (why, and the severity it
    was given instead of `filed`) or error (the verifier could not judge it)."""

    verdict: str
    reason: str
    category: str = ""
    filed: str = "P0"
    when: str = ""


@dataclass
class Reproduction:
    """The pytest probe of a P0: a test the probe agent wrote and qg ran against the run's commit.

    `status` is red (exactly one test failed, nothing errored), error (it never failed cleanly)
    or none (no probe was made); `reason` says what happened. `run_id` is the run whose
    probes/<finding id>/ directory holds the file and its output, `path` where the file sits
    in the repository. `review` is the verifier's judgement of the probe: accepted, rejected,
    or empty while it has not judged it.

    `flip` is the minimal fix of a red probe: green (the probe and the affected tests passed with
    it), contradicts (the probe passed and only existing tests failed, which may assert the defect
    itself), failed (`flip_reason` says why) or empty when none was tried. A green or contradicts
    flip's patch is flip.patch in the probe's directory; `flip_review` is the verifier's
    judgement of it. A flip that turned the probe green but not the held-out variant, a second
    probe of the same defect the flip agent never saw, is special-case: it fixes the probe's
    data rather than the defect.

    `variant` is that held-out probe, written once a flip was green: red, error (no clean red
    variant, `variant_reason` says why) or empty when none was tried.
    """

    status: str
    reason: str
    run_id: str
    path: str = ""
    review: str = ""
    review_reason: str = ""
    when: str = ""
    flip: str = ""
    flip_reason: str = ""
    flip_review: str = ""
    flip_review_reason: str = ""
    variant: str = ""
    variant_reason: str = ""


@dataclass
class Dismissal:
    """The operator's decision that a finding of any severity is a false positive."""

    who: str
    when: str
    note: str


@dataclass
class Closure:
    """The working session's record that a P2 or P3 finding was fixed without a run: the commit
    that fixed it and a note."""

    who: str
    when: str
    commit: str
    note: str


@dataclass
class Finding:
    """A problem the QA stage found; an open P0 blocks every deploy, and so does an open P1
    until the operator acknowledges it (`qg ack`).

    A P0 the verifier refuted is re-graded (its `verification` keeps what was filed and why).
    A P2 or P3 never blocks: the session fixes it and closes it without a run (`qg fixed`),
    which sets `status` fixed and `closed`.
    """

    id: str
    severity: str
    title: str
    area: str = ""
    steps: list[str] = field(default_factory=list)
    expected: str = ""
    actual: str = ""
    evidence: list[str] = field(default_factory=list)
    status: str = "open"
    acknowledged: Ack | None = None
    dismissed: Dismissal | None = None
    flow: str = ""
    verification: Verification | None = None
    probe: Reproduction | None = None
    closed: Closure | None = None


@dataclass(frozen=True)
class Located:
    """A finding together with the run whose findings.json holds it and that run's cycle."""

    run_id: str
    cycle: str
    finding: Finding


def finding_from_dict(raw: dict[str, Any]) -> Finding:
    """Rebuilds a Finding from its JSON form, exiting on an unknown severity or status."""
    ack = raw.get("acknowledged")
    dismissal = raw.get("dismissed")
    verification = raw.get("verification")
    probe = raw.get("probe")
    closed = raw.get("closed")
    finding = Finding(
        **{
            **raw,
            "acknowledged": Ack(**ack) if ack else None,
            "dismissed": Dismissal(**dismissal) if dismissal else None,
            "verification": Verification(**verification) if verification else None,
            "probe": Reproduction(**probe) if probe else None,
            "closed": Closure(**closed) if closed else None,
        }
    )
    if finding.verification and finding.verification.verdict not in VERDICTS:
        verdict = finding.verification.verdict
        die(f"finding {finding.id}: verification {verdict!r} is not one of {VERDICTS}")
    made = finding.probe
    checks = (
        [
            ("probe", made.status, PROBE_STATUSES),
            ("probe review", made.review, REVIEWS),
            ("flip", made.flip, FLIP_STATUSES),
            ("flip review", made.flip_review, REVIEWS),
            ("variant", made.variant, VARIANT_STATUSES),
        ]
        if made
        else []
    )
    for label, value, allowed in checks:
        if value not in allowed:
            die(f"finding {finding.id}: {label} {value!r} is not one of {allowed}")
    if finding.severity not in SEVERITIES:
        die(f"finding {finding.id}: severity {finding.severity!r} is not one of {SEVERITIES}")
    if finding.status not in FINDING_STATUSES:
        die(f"finding {finding.id}: status {finding.status!r} is not one of {FINDING_STATUSES}")
    return finding


def recorded_findings(run_id: str) -> list[Finding]:
    """Reads the run's findings.json as it is written now, each severity as recorded; a run
    without the file has no findings."""
    path = paths.findings_file(run_id)
    if not path.exists():
        return []
    return [finding_from_dict(item) for item in json.loads(path.read_text())["findings"]]


def load_findings(run_id: str) -> list[Finding]:
    """Reads the run's findings.json (`recorded_findings`), each P2 or P3 raised to P1 where
    `planned_severity` says; a run without the file has no findings."""
    return raised(run_id, recorded_findings(run_id))


def raised(run_id: str, findings: list[Finding]) -> list[Finding]:
    """Returns `findings`, held by run `run_id` or carried into it, each P2 or P3 raised to P1
    where `planned_severity` says under that run's given plan."""
    if not any(f.severity in MINOR for f in findings):
        return findings
    rows, criteria = plan_ids(run_id)
    return [replace(f, severity=planned_severity(f, rows, criteria)) for f in findings]


MINOR = ("P2", "P3")
GAP_BLOCKED = "blocked or not reachable"
GAP_NO_FLOW = "no flow recorded"
UNWALKED_TITLES = (f"not walked: {GAP_BLOCKED}", f"not walked: {GAP_NO_FLOW}")
NO_REASON = "without the reason in notes"
UNWALKED_WORDS = ("stopped early", "plan topics have no flow")
CRITERION = re.compile(r"(?<![A-Za-z0-9])AC(\d{2,})(?!\d)")


def plan_ids(run_id: str) -> tuple[frozenset[str], frozenset[int]]:
    """Returns the row ids (`plan.plan_rows`) and the AC numbers (`AC03`, `F01-P1-AC03`)
    of the plan an operator gave run `run_id` (`plan.given_plan` of its plan.md); none for a run
    without one, or with a generated plan."""
    path = paths.plan_file(run_id)
    given = plan.given_plan(path.read_text()) if path.is_file() else None
    if not given:
        return frozenset(), frozenset()
    criteria = frozenset(int(number) for number in CRITERION.findall(given))
    return frozenset(plan.plan_rows(given)), criteria


def cites(text: str, rows: frozenset[str], criteria: frozenset[int]) -> bool:
    """Tells whether `text` names one of the plan's row ids as a whole word, or one of its ACs
    as `ACnn` (alone or as the end of a full id)."""
    if any(int(number) in criteria for number in CRITERION.findall(text)):
        return True
    return any(re.search(rf"(?<![\w-]){re.escape(ident)}(?![\w-])", text) for ident in rows)


def unwalked_gap(finding: Finding) -> bool:
    """Tells whether a runner gap (G-) records a plan row or topic nobody walked: blocked or not
    reachable, not reachable with `not walked` in the agent's notes (its title ends with those
    notes, kept as `actual`), stopped early, blocked without a reason, or left with no flow. A
    run before 2026-12-14 wrote these as P2; `qa.coverage_gaps` now writes them as P1."""
    title, actual = finding.title, finding.actual.strip()
    return (
        title in UNWALKED_TITLES
        or any(word in title for word in UNWALKED_WORDS)
        or (release.is_plan(finding.flow) and title.endswith(NO_REASON))
        or (release.is_plan(finding.flow) and bool(actual) and title.endswith(actual))
    )


def planned_severity(finding: Finding, rows: frozenset[str], criteria: frozenset[int]) -> str:
    """Returns the severity a finding has under its run's plan: P1 for a P2 or P3 that keeps a
    planned row from passing, its own severity otherwise.

    A runner gap does when `unwalked_gap` says so. A QA agent's finding (F-, I-) of a run whose
    given plan has rows or ACs (`plan_ids`) does when it contradicts the plan: its own title,
    steps, expected or actual cite one of the plan's row ids or ACs (`cites`); and a defect (F-)
    on a plan flow does in any case, since the row that flow walks did not pass. The notes the
    agent wrote on a flow never count: they name the row of nearly every flow. An improvement
    (I-) that cites nothing, a log finding and any finding of a run without such a plan keep
    theirs.
    """
    if finding.severity not in MINOR:
        return finding.severity
    if finding.id.startswith("G-"):
        return "P1" if unwalked_gap(finding) else finding.severity
    if finding.id.startswith(("L-", "W-")) or not (rows or criteria):
        return finding.severity
    said = " ".join([finding.title, *finding.steps, finding.expected, finding.actual])
    if cites(said, rows, criteria):
        return "P1"
    if finding.id.startswith("F-") and release.is_plan(finding.flow):
        return "P1"
    return finding.severity


def with_probe(findings: list[Finding], finding_id: str, made: Reproduction) -> list[Finding]:
    """Returns `findings` with `made` as the probe of finding `finding_id`."""
    return [replace(f, probe=made) if f.id == finding_id else f for f in findings]


def save_findings(run_id: str, findings: list[Finding]) -> None:
    """Writes the run's findings.json."""
    body = {"findings": [asdict(f) for f in findings]}
    atomic_write(paths.findings_file(run_id), json.dumps(body, indent=2) + "\n")


def blocking(finding: Finding) -> bool:
    """Tells whether a finding stops a deploy: an open, undismissed P0, or an open, undismissed P1
    the operator has not acknowledged (`qg ack`). A run with such a finding is never READY.

    A P0 the verifier refuted carries the severity the verifier gave it instead; a P0 it confirmed
    or could not judge is still a P0 and still blocks.
    """
    if finding.status != "open" or finding.dismissed is not None:
        return False
    return finding.severity == "P0" or (finding.severity == "P1" and finding.acknowledged is None)


def unverified(finding: Finding) -> bool:
    """Tells whether a finding is a blocking P0 that no verifier has confirmed yet."""
    return (
        blocking(finding)
        and finding.severity == "P0"
        and (finding.verification is None or finding.verification.verdict == UNJUDGED)
    )


def reproduced(finding: Finding) -> bool:
    """Tells whether a finding has a red probe the verifier accepted: a reproduction to rerun."""
    probe = finding.probe
    return probe is not None and probe.status == RED and probe.review == ACCEPTED


def open_findings(findings: list[Finding]) -> list[Finding]:
    """Returns the findings that block: every open, undismissed P0 and unacknowledged P1."""
    return [f for f in findings if blocking(f)]


def _live(findings: list[Located]) -> list[Located]:
    """Returns the open, undismissed findings, one record per finding, a finding being cycle and id.

    A run that carries an earlier finding forward holds a copy of it; the newest run's record
    decides, so a fix, a dismissal or a verification recorded later takes effect.
    """
    latest: dict[tuple[str, str], Located] = {}
    for item in sorted(findings, key=lambda item: item.run_id):
        latest[(item.cycle, item.finding.id)] = item
    return [
        item
        for item in latest.values()
        if item.finding.status == "open" and item.finding.dismissed is None
    ]


def _cut(text: str, limit: int) -> str:
    """Returns `text` on one line, cut to `limit` characters with an ellipsis when longer."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _named(items: list[Located]) -> str:
    """Lists up to five findings as `id (run id): title` and says how many more there are.

    A P0 no verifier confirmed reads `id (run id, unverified): title`.
    """
    shown = "; ".join(
        f"{item.finding.id} (run {item.run_id}"
        + (", unverified)" if unverified(item.finding) else ")")
        + f": {' '.join(item.finding.title.split())}"
        for item in items[:SHOWN_BLOCKERS]
    )
    extra = len(items) - SHOWN_BLOCKERS
    return shown + (f" and {extra} more" if extra > 0 else "")


ADVISORY_QA = ("failed", "skipped")


def evaluate(policy: Policy, stages: dict[str, StageState], findings: list[Located]) -> list[str]:
    """Returns why a run misses `policy`, judged on stage statuses and findings; empty is READY.

    A QA stage that ended failed or skipped is advisory, a warning (see `warnings_of`); one that
    has not finished still blocks. `findings` is the union over every trusted run of the tree,
    the newest record of each finding deciding (see `_live`); an open P0, and an open P1 the
    operator has not acknowledged, block.
    """
    reasons = []
    for name in policy.stages:
        stage = stages.get(name)
        if stage is None:
            reasons.append(f"{name}: not part of this run")
        elif stage.status != "passed" and not (name == "qa" and stage.status in ADVISORY_QA):
            detail = f" ({stage.summary})" if stage.summary else ""
            reasons.append(f"{name}: {stage.status}{detail}")
    live = [i for i in _live(findings) if blocking(i.finding)]
    p0 = [i for i in live if i.finding.severity == "P0"]
    p1 = [i for i in live if i.finding.severity == "P1"]
    if len(p0) > policy.max_p0:
        allowed = f"at most {policy.max_p0} allowed"
        reasons.append(f"{len(p0)} open P0 finding(s), {allowed}: {_named(p0)}")
    if p1:
        reasons.append(
            f"{len(p1)} open P1 finding(s) not acknowledged by the operator: {_named(p1)}"
        )
    return reasons


SHA = re.compile(r"^[0-9a-f]{40}$")


def trusted(run: RunState) -> bool:
    """Tells whether a run has the hardened runner's provenance fields; legacy runs never do."""
    return bool(
        SHA.match(run.config_sha)
        and run.config_ref
        and SHA.match(run.tree)
        and SHA.match(run.sha)
        and os.path.isabs(run.repo)
        and os.path.realpath(run.repo) == run.repo
    )


def lends_failure(held: StageState, source: RunState) -> bool:
    """Tells whether a failed stage of `source` may stand for a run of the same tree.

    Only a run that ended failed lends one, and never a stage a command of which was killed
    (exit 137, 143): in a cancelled, interrupted or preempted run, or under a kill of the
    machine, the failure may be the kill itself.
    """
    killed = any(command.code in KILL_CODES for command in held.commands)
    return source.status == "failed" and not killed


def reuse_statuses(name: str) -> tuple[str, ...]:
    """Returns the results of a source stage that may be reused: static, tests and Playwright
    lend a failure as well as a pass (same tree, same result); the audit and QA lend a pass
    only."""
    return ("passed",) if name in ("audit", "qa") else ("passed", "failed")


def _reuse_problem(state: RunState, name: str, source_id: str) -> list[str]:
    """Returns why stage `name`, reused from `source_id`, does not stand; empty when it does."""
    where = f"{name}: reused from run {source_id}"
    if source_id >= state.id or not paths.state_file(source_id).exists():
        return [f"{where}, which is not an earlier run on disk"]
    try:
        source = queue.load(source_id)
    except (ValueError, KeyError, TypeError):
        return [f"{where}, whose state cannot be read"]
    held = source.stages.get(name)
    if source.status not in queue.FINISHED or not trusted(source) or source.repo != state.repo:
        return [f"{where}, which is not a trusted finished run of this repository"]
    if held is None or held.status not in reuse_statuses(name):
        return [f"{where}, whose own {name} did not finish"]
    if held.status == "failed" and not lends_failure(held, source):
        return [f"{where}, a failure of a run that was {source.status} or killed"]
    if name == "audit":
        same = (
            source.requested_tree == state.requested_tree
            and source.tree == state.tree
            and source.sha == state.sha
            and source.simplified_ref == state.simplified_ref
        )
    else:
        same = source.tree == state.tree
    if not same and name == "qa" and state.mode == "phase":
        return [f"{where}, {why}" for why in _carried_problems(state, source)]
    if not same and (name in ("audit", "qa") or source_id not in links_of(state)):
        return [f"{where}, which verified another tree"]
    return [*reuse_problems(source), *stage_carry_problems(source, name, held)]


def blocking_open(findings: list[Finding]) -> list[Finding]:
    """Returns the open, undismissed P0 and P1 findings, acknowledged or not."""
    return [
        f
        for f in findings
        if f.status == "open" and f.dismissed is None and f.severity in ("P0", "P1")
    ]


def _carried_problems(state: RunState, source: RunState) -> list[str]:
    """Returns why the QA of an earlier commit's phase run does not stand for this phase run."""
    from qg import reuse

    try:
        request = queue.load_request(state.id)
        cfg = config.parse(request.config, f"request of run {state.id}")
    except (OSError, ValueError, TypeError, SystemExit):
        return ["its request cannot be read"]
    return reuse.qa_problems(source, request, cfg, phase_scope.explicit_plan(state.id))


def reuse_problems(state: RunState) -> list[str]:
    """Returns why the reused stages of a run do not stand: every source must be the same tree.

    A READY verdict built from reused stages needs each source to still exist, to be a trusted
    finished run of the repository, to have passed that very stage itself (or by a reuse that
    stands) and to have verified exactly the tree this run verified.
    """
    problems: list[str] = []
    for name, held in state.stages.items():
        if held.reused_from:
            problems += _reuse_problem(state, name, held.reused_from)
    return problems


def chain_links(chain_of: str) -> list[str]:
    """Returns the links of a chain from `chain_of` (a run's `Request.chain_of`) back to its
    first, newest first; empty for "". The walk ends at a link whose request is not on disk,
    which is listed."""
    links = []
    asked = chain_of
    while asked:
        links.append(asked)
        if not paths.request_file(asked).is_file():
            break
        asked = queue.load_request(asked).chain_of
    return links


def links_of(state: RunState) -> list[str]:
    """Returns the earlier links of the run's chain, newest first (see `chain_links`)."""
    return chain_links(queue.load_request(state.id).chain_of)


def chain_base(state: RunState, links: list[str]) -> tuple[str, str]:
    """Returns the base a run with the earlier chain `links` covers from and the run it comes
    from: the first link's base, the run's own for a run that chains to none; the base is empty
    when that link is not on disk."""
    if not links:
        return state.base, state.id
    first = links[-1]
    if not paths.state_file(first).is_file():
        return "", first
    return queue.load(first).base, first


def _carry_problem(
    state: RunState, name: str, source_id: str, ids: list[str], links: list[str]
) -> list[str]:
    """Returns why the items `ids` stage `name` carried from run `source_id` do not stand: the
    source must be an earlier link of the chain, a trusted finished run of the repository on disk
    whose own result for each item is `passed`."""
    where = f"{name}: {len(ids)} item(s) carried from run {source_id}"
    if source_id not in links:
        return [f"{where}, which is not an earlier link of this run's chain"]
    if not paths.state_file(source_id).is_file():
        return [f"{where}, which is not on disk"]
    source = queue.load(source_id)
    if source.status not in queue.FINISHED or not trusted(source) or source.repo != state.repo:
        return [f"{where}, which is not a trusted finished run of this repository"]
    known = results.items(source_id, name)
    if known is None:
        return [f"{where}, whose {name} results cannot be read"]
    bad = [item for item in ids if known.get(item) != "passed"]
    if not bad:
        return []
    shown = ", ".join(f"{item} ({known.get(item, 'not run')})" for item in bad[:SHOWN_BLOCKERS])
    extra = len(bad) - SHOWN_BLOCKERS
    more = f" and {extra} more" if extra > 0 else ""
    return [f"{name}: {len(bad)} carried item(s) did not pass in run {source_id}: {shown}{more}"]


def carried_by_source(stage: StageState) -> dict[str, list[str]]:
    """Returns the items a stage carried grouped by the run that executed them, in record
    order."""
    grouped: dict[str, list[str]] = {}
    for item, source_id in stage.carried.items():
        grouped.setdefault(source_id, []).append(item)
    return grouped


def stage_carry_problems(state: RunState, name: str, held: StageState) -> list[str]:
    """Returns why the items stage `name` of `state` carried do not stand: each counts only as a
    pass of an earlier link of the run's chain."""
    if not held.carried:
        return []
    links = links_of(state)
    found = []
    for source_id, ids in carried_by_source(held).items():
        found += _carry_problem(state, name, source_id, ids, links)
    return found


def carried_problems(state: RunState) -> list[str]:
    """Returns why the stages a chained run ran itself do not stand on what they carried; a
    reused stage's carried items are its source's to answer for (see `_reuse_problem`)."""
    return [
        why
        for name, held in state.stages.items()
        if not held.reused_from
        for why in stage_carry_problems(state, name, held)
    ]


def phase_problems(kid: RunState) -> list[str]:
    """Returns why a phase run's provenance fails: untrusted, or reused stages that do not stand;
    the stages grafted from its own release are the release's to judge."""
    found = [] if trusted(kid) else ["not a trusted run"]
    for name, held in kid.stages.items():
        if held.reused_from and held.reused_from != kid.release:
            found += _reuse_problem(kid, name, held.reused_from)
    return found


def judge(state: RunState, policy: Policy, findings: list[Located]) -> list[str]:
    """Returns why a run misses `policy`: its stages, its findings and the stages it reused.

    A release run is judged with the QA of all its phases and with whether its phase runs may
    stand for it (see `release.integrity`: a phase whose QA walked nothing blocks); any other run
    whose QA walked nothing is not READY either. A failed Playwright stage names who owns the
    failing tests (see `release.attribute`).
    """
    stages = release.effective_stages(state)
    reasons = release.attribute(state, stages, evaluate(policy, stages, findings))
    if state.mode == "release":
        reasons += release.integrity(state, release.children(state.id), phase_problems)
    elif "qa" in policy.stages and (why := release.unwalked(state)):
        reasons.append(f"qa: {why}")
    return [*reasons, *reuse_problems(state), *carried_problems(state)]


def warnings_of(state: RunState) -> list[str]:
    """Returns what a finished run's verdict lets through but the operator must see.

    A QA stage that walked part of its plan and then failed (for a release, each such phase) is
    `QA incomplete`; one that walked nothing blocks instead (see `judge`). A Playwright test that
    failed and then passed every rerun is `Playwright flaky`. A way the change weakens a checker
    (`checkers`) is `Checker weakened`. A verification that left out
    the QA its policy asks for says so first (`QA_LEFT_OUT`), and a phase closed with QA and no
    tagged scenario says `NO_CRITERIA`.
    """
    if state.status not in ("passed", "failed"):
        return []
    stages = release.effective_stages(state)
    found = [notice for notice in (qa_notice(state), criteria_notice(state)) if notice]
    if state.mode == "release":
        if incomplete := release.partial(state, release.children(state.id)):
            found.append(f"QA incomplete: {', '.join(incomplete)}")
    elif (qa := stages.get("qa")) is not None and qa.status in ADVISORY_QA:
        if release.walked(state):
            found.append(f"QA incomplete: {qa.summary or qa.status}")
    held = stages.get("playwright")
    flakes = held.flakes if held is not None else {}
    found += [
        f"Playwright flaky: {line.removeprefix('FAILED ')} ({label})"
        for line, label in flakes.items()
        if release.rerun_passed(label)
    ]
    weakened = checkers.read(paths.run_dir(state.id))
    found += [f"Checker weakened: {line}" for line in checkers.warnings(weakened)]
    return found


def tree_runs(repo: str, tree: str) -> list[RunState]:
    """Returns every trusted finished run of `tree`, newest first; the findings of all count."""
    found = [
        run
        for run in queue.list_runs()
        if run.repo == repo
        and run.tree == tree
        and run.mode not in queue.ON_DEMAND
        and trusted(run)
        and run.status in queue.FINISHED
    ]
    return sorted(found, key=lambda run: run.id, reverse=True)


RUNNER_PREFIXES = ("L-", "G-")


def walked_a_flow(run_id: str) -> bool:
    """Tells whether the run's QA walked at least one flow; an aborted QA observed nothing."""
    path = paths.qa_file(run_id)
    return path.is_file() and bool(json.loads(path.read_text())["flows"])


def stored_findings(run_id: str) -> list[Finding]:
    """Returns the findings of run `run_id` as its report stored them when it was last judged,
    with the severities that verdict counted; none while it has no report."""
    path = paths.report_json(run_id)
    if not path.is_file():
        return []
    return [finding_from_dict(item) for item in json.loads(path.read_text())["findings"]]


def located(
    runs: list[RunState], read: Callable[[str], list[Finding]] = load_findings
) -> list[Located]:
    """Returns the findings of `runs`, oldest run first, with their run, each run's read by `read`
    from its id: findings.json to judge (`load_findings`), the same file with no severity raised
    for the gate (`recorded_findings`), the report to show what was judged (`stored_findings`).

    A run whose QA walked no flow keeps only the runner's log and gap findings; the agent observed
    nothing.
    """
    ordered = sorted(runs, key=lambda run: run.id)
    return [
        Located(run.id, run.cycle, item)
        for run in ordered
        for item in read(run.id)
        if item.id.startswith(RUNNER_PREFIXES) or walked_a_flow(run.id)
    ]


def tree_findings(state: RunState) -> list[Located]:
    """Returns every finding of every trusted run of the state's repo and tree, its own included."""
    runs = {run.id: run for run in tree_runs(state.repo, state.tree)}
    runs[state.id] = state
    return located(list(runs.values()))


def cycle_runs(state: RunState) -> list[RunState]:
    """Returns the trusted finished runs of the state's tree that belong to its cycle."""
    return [run for run in tree_runs(state.repo, state.tree) if run.cycle == state.cycle]


def qa_left_out(state: RunState, policy: Policy) -> bool:
    """Tells whether a verification run left out the QA stage that `policy` asks for: a run
    between phase closes, or one asked with --no-qa."""
    return state.mode == "verify" and "qa" in policy.stages and "qa" not in state.stage_set


QA_LEFT_OUT = (
    "QA not run: this run checked only its other stages ({stages}); the QA pass runs only at "
    "phase close (qg verify --prd <id> --phase <id>) or at release (--release). This verdict "
    "is not a deploy verdict: qg check needs a run with QA."
)


def qa_notice(state: RunState) -> str:
    """Returns the QA_LEFT_OUT notice of a run that left out the QA its env's policy asks for,
    empty for any other run."""
    if state.mode != "verify" or "qa" in state.stage_set:
        return ""
    policy = config.stored_policy(
        queue.load_request(state.id).config, state.env, f"request of run {state.id}"
    )
    if not qa_left_out(state, policy):
        return ""
    return QA_LEFT_OUT.format(stages=", ".join(state.stage_set))


NO_CRITERIA = (
    "No acceptance criteria: no unit test, scenario under {features} or Playwright test "
    "carries a @{prd}-{phase}-ACnn tag, so this phase closes against no written criterion (the qg "
    "skill says how to write them)."
)


def criteria_notice(state: RunState) -> str:
    """Returns the NO_CRITERIA notice of a run with QA whose PRD phase has no tagged scenario,
    empty for any other run."""
    if "qa" not in state.stage_set or not cycles.exists(state.cycle):
        return ""
    cycle = cycles.load(state.cycle)
    if not cycle.prd or acs.scan(state.repo, state.sha, cycle.prd, cycle.phase):
        return ""
    return NO_CRITERIA.format(features=acs.FEATURES_DIR, prd=cycle.prd, phase=cycle.phase)


@dataclass
class Earlier:
    """A verdict of a run that a later judgement replaced: when it was stored and what it said."""

    when: str
    verdict: str
    reasons: list[str]


@dataclass
class Judgement:
    """The verdict of a run as it was last judged and stored in report.json: READY or NOT READY
    with its reasons, the warnings the run ended with, what blocks it one line each (`blocks`),
    the reader's next command (`next`), when it was judged, and the verdicts it replaced, oldest
    first."""

    verdict: str
    reasons: list[str]
    warnings: list[str]
    blocks: list[str]
    next: str
    judged: str
    history: list[Earlier] = field(default_factory=list)


def judged(
    state: RunState, request: Request, known: list[Located] | None = None
) -> tuple[str, list[str]]:
    """Judges the run now: READY or NOT READY under its own env's policy, with the reasons.

    Stages are the run's own; `known` are the findings of every trusted run of the same tree,
    read when None. A run that left QA out (`qa_left_out`) is judged on the stages it ran
    (`policy_of`): it can be READY for them, it is shown as `NO_QA` (`label_of`), and `qg check`
    still asks it for the QA its policy lists (`falls_short`).
    """
    if state.status not in ("passed", "failed"):
        return NOT_READY, [f"run {state.status}" + (f": {state.error}" if state.error else "")]
    policy = policy_of(state, request)
    reasons = judge(state, policy, tree_findings(state) if known is None else known)
    return (NOT_READY if reasons else READY), reasons


def policy_of(state: RunState, request: Request) -> Policy:
    """Returns the policy a run's verdict is judged under: its own env's in its stored request;
    for an on-demand run the stages it ran, the audit left out; without `qa` for a run that left
    QA out (`qa_left_out`)."""
    policy = config.stored_policy(request.config, state.env, f"request of run {state.id}")
    if state.mode in queue.ON_DEMAND:
        suite = tuple(name for name in state.stage_set if name != "audit")
        return Policy(suite, policy.max_p0, policy.p1_acknowledged)
    if qa_left_out(state, policy):
        kept = tuple(name for name in policy.stages if name != "qa")
        return Policy(kept, policy.max_p0, policy.p1_acknowledged)
    return policy


def stored(run_id: str) -> Judgement | None:
    """Returns the verdict report.json holds for run `run_id`, None while it has no report. A
    report written before a verdict kept its date was judged when the run ended, and its reasons
    are what blocks it."""
    path = paths.report_json(run_id)
    if not path.is_file():
        return None
    body = json.loads(path.read_text())
    return Judgement(
        body["verdict"],
        body["reasons"],
        body.get("warnings", []),
        body.get("blocks", body["reasons"]),
        body.get("next", ""),
        body.get("judged") or body["ended"] or "",
        [Earlier(**earlier) for earlier in body.get("history", [])],
    )


def verdict_of(state: RunState, request: Request) -> tuple[str, list[str]]:
    """Returns READY or NOT READY for the run with the reasons, as they were stored when it was
    last judged (`stored`): reading a verdict never judges the run again. A run that did not end
    passed or failed, or whose report is not written yet, is judged now (`judged`)."""
    held = stored(state.id) if state.status in ("passed", "failed") else None
    return judged(state, request) if held is None else (held.verdict, held.reasons)


def standing(state: RunState) -> Judgement:
    """Returns the stored verdict of a run with what blocks it and its next command; a run
    without a report is judged now, and nothing is stored."""
    return stored(state.id) or _judgement(state, queue.load_request(state.id))


def falls_short(run: RunState, policy: Policy, known: list[Located]) -> list[str]:
    """Returns why a passed or failed run does not satisfy `policy`; empty when it satisfies it.
    Its verdict is the stored one (`standing`), never judged again: a NOT READY gives its stored
    reasons. A READY must also meet what `policy` asks beyond that verdict: the stages `policy`
    lists that it was not judged on (`policy_of`), which the run must have passed, so a run that
    left QA out never satisfies a policy that lists `qa`; and the limits of `policy` (`max_p0`,
    no open P1 the operator did not acknowledge) on `known`, the findings recorded now on the
    run's tree with their severities as written (`recorded_findings`), so a stricter policy than
    the run's own, or a finding recorded after the verdict was stored, keeps the gate closed."""
    held = standing(run)
    if held.verdict != READY:
        return held.reasons
    judged_on = policy_of(run, queue.load_request(run.id)).stages
    left = tuple(name for name in policy.stages if name not in judged_on)
    asked = Policy(left, policy.max_p0, policy.p1_acknowledged)
    return evaluate(asked, release.effective_stages(run), known)


def display_verdict(state: RunState) -> str:
    """Returns the stored verdict of a finished run, or its status word when it has no verdict
    yet."""
    if state.status not in ("passed", "failed"):
        return state.status
    return verdict_of(state, queue.load_request(state.id))[0]


def label_of(state: RunState, verdict: str) -> str:
    """Returns the words a run's `verdict` is shown with: `NO_QA` for a READY run that left out the
    QA its policy asks for; `status_words` for a run that did not end passed or failed, which has
    no verdict on the code; else the verdict itself."""
    if state.status not in ("passed", "failed"):
        return status_words(state)
    return NO_QA if verdict == READY and qa_notice(state) else verdict


def status_words(state: RunState) -> str:
    """Returns a run's status, an error with the stages it stopped (`stopped_stages`): `error in
    qa`."""
    stopped = stopped_stages(state) if state.status == "error" else []
    return state.status + (f" in {', '.join(stopped)}" if stopped else "")


def stopped_stages(state: RunState) -> list[str]:
    """Returns the stages a run's error ended: the failed ones whose summary is that error, which
    the run gave them when it stopped; a stage that failed for a reason of its own is left out."""
    return [
        name
        for name, stage in state.stages.items()
        if stage.status == "failed"
        and stage.summary
        and (state.error or "").startswith(stage.summary)
    ]


def _secrets(request: Request) -> tuple[str, ...]:
    """Returns the secret values of the run's stored request, read from its QA section alone."""
    return redact.secrets_of([request.config])


def _log_tail(run_id: str, name: str, secrets: tuple[str, ...]) -> list[str]:
    """Returns the last lines of stage `name`'s log in run `run_id` that read as errors (its last
    lines when none does), at most TAIL_LINES: whole lines of its last TAIL_BYTES, each redacted
    with `secrets` and then cut to LINE_SHOWN characters; none without a log."""
    path = paths.logs_dir(run_id) / f"{name}.log"
    if not path.is_file():
        return []
    start = max(0, path.stat().st_size - TAIL_BYTES)
    with path.open("rb") as handle:
        handle.seek(start)
        text = loop_context.ANSI.sub("", handle.read().decode(errors="replace"))
    whole = text.splitlines()[1 if start else 0 :]
    lines = [line.strip() for line in whole if line.strip()]
    severe = [line for line in lines if loop_context.SEVERE.search(line)]
    return [
        _cut(redact.clean(line, secrets), LINE_SHOWN) for line in (severe or lines)[-TAIL_LINES:]
    ]


def _blocks(
    state: RunState, stages: dict[str, StageState], reasons: list[str], secrets: tuple[str, ...]
) -> list[str]:
    """Returns what blocks a NOT READY run, one line each: its reasons, the first reason of a
    failed stage followed by its first failing tests or, when it lists none, by the last error
    lines of its log. Every reason, test and log line is redacted with `secrets` whole, before it
    is cut and joined, so the lines are final: nothing redacts them again."""
    lines, told = [], set()
    for reason in reasons:
        name = reason.split(":", 1)[0]
        stage = stages.get(name)
        if stage is None or stage.status != "failed" or name in told:
            lines.append(redact.clean(reason, secrets))
            continue
        told.add(name)
        said = _cut(redact.clean(reason, secrets), REASON_SHOWN)
        extra = len(stage.failures) - FAILING_SHOWN
        if stage.failures:
            named = "; ".join(
                _cut(redact.clean(line, secrets), LINE_SHOWN)
                for line in stage.failures[:FAILING_SHOWN]
            )
            lines.append(f"{said}. Failing: {named}" + (f" and {extra} more" if extra > 0 else ""))
        elif tail := _log_tail(stage.reused_from or state.id, name, secrets):
            lines.append(f"{said}. No failing test is listed; its log ends: {' | '.join(tail)}")
        else:
            lines.append(said)
    return lines


def _next(state: RunState, stages: dict[str, StageState], blockers: list[Located]) -> str:
    """Returns the next command for the reader of a NOT READY run, as the qg and release skills
    give it for its case: a run that did not finish, a release or a batch verify of a release
    repository, a failed stage, open findings (`blockers`), anything else. Empty for a nightly or
    battery run, whose own report lines say it."""
    from qg import rc

    if state.mode in queue.ON_DEMAND:
        return ""
    if state.superseded_by:
        return f"nothing for this run: run {state.superseded_by} replaced it (`qg wait` that one)"
    if state.status == "superseded":
        return "nothing for this run: a newer request replaced it"
    if state.status not in ("passed", "failed"):
        return (
            f"`qg resume {state.id}`: the run did not finish, which says nothing about the code; "
            "the stages that passed are reused"
        )
    releases = rc.release_repo(Path(state.repo))
    if releases and state.mode in ("release", "phase"):
        return (
            "`qg rc sync` records this verdict and opens the fix round: one handoff with every "
            "blocking line above"
        )
    failed = [stage for name, stage in stages.items() if name != "qa" and stage.status == "failed"]
    unlisted = (
        f". When the lines above are not the code's doing, `qg resume {state.id}` runs the "
        "failed stages again on the same commit"
        if any(not stage.failures for stage in failed)
        else ""
    )
    if releases:
        return (
            "`qg rc handoff ITEM` to the item whose code fails, with this run id and the lines "
            "above; the fix merges into the RC branch and the runner verifies the new tip"
            + unlisted
        )
    if failed:
        return (
            "fix the code on a branch, `qg lite` until it exits 0 and merge; the next batch run "
            f"verifies the fix{unlisted}"
        )
    if blockers:
        first = next((i for i in blockers if i.finding.severity == "P1"), None)
        ack = (
            f"; the operator alone can accept an open P1 (`qg ack {first.run_id} "
            f"{first.finding.id} --note ...`)"
            if first
            else ""
        )
        return f"fix them, commit and `qg retest {state.id}` (every stage runs again){ack}"
    return f"`qg retest {state.id}` runs every stage again"


def _judgement(
    state: RunState, request: Request, known: list[Located] | None = None, ended: bool = True
) -> Judgement:
    """Judges the run now (`judged`, with `known`) and returns the verdict to store: reasons,
    warnings and what blocks with the run's secrets redacted once, here, and the next command.
    The warnings are read again (`warnings_of`) for a run that ended or changed (`ended`); a run
    judged again only because another run's findings changed keeps its stored ones. It keeps the
    stored date and history while the verdict and the reasons are the stored ones; when either
    changed it is dated now, and a stored verdict of the other word joins its history."""
    secrets = _secrets(request)
    held = stored(state.id)
    finished = state.status in ("passed", "failed")
    found = (tree_findings(state) if known is None else known) if finished else []
    verdict, raw = judged(state, request, found)
    reasons = [redact.clean(reason, secrets) for reason in raw]
    if ended or held is None:
        warnings = [redact.clean(warning, secrets) for warning in warnings_of(state)]
    else:
        warnings = held.warnings
    blocks, step = [], ""
    if verdict == NOT_READY:
        stages = release.effective_stages(state)
        blocks = _blocks(state, stages, raw, secrets)
        step = _next(state, stages, [i for i in _live(found) if blocking(i.finding)])
    if held is None:
        return Judgement(verdict, reasons, warnings, blocks, step, now_iso())
    if (held.verdict, held.reasons) == (verdict, reasons):
        return Judgement(verdict, reasons, warnings, blocks, step, held.judged, held.history)
    replaced = [] if held.verdict == verdict else [Earlier(held.judged, held.verdict, held.reasons)]
    return Judgement(
        verdict, reasons, warnings, blocks, step, now_iso(), [*held.history, *replaced]
    )


def finding_counts(state: RunState) -> tuple[int, int]:
    """Returns the open P0 count, which blocks, and the open P1 count, the to-do list, over the
    state's tree, as the reports of its runs stored them when they were last judged
    (`stored_findings`): the counts are those of the stored verdicts."""
    runs = {run.id: run for run in [*tree_runs(state.repo, state.tree), state]}
    live = _live(located(list(runs.values()), stored_findings))
    return (
        sum(1 for i in live if i.finding.severity == "P0"),
        sum(1 for i in live if i.finding.severity == "P1"),
    )


def stored_phases(run_id: str) -> list[tuple[str, list[tuple[str, Finding]]]]:
    """Returns the phases of release run `run_id` as its report stored them when it was last
    judged: each phase's label with its open findings, each with the run whose record decides
    it and the severity that verdict counted."""
    body = json.loads(paths.report_json(run_id).read_text())
    return [
        (
            phase["phase"],
            [(item["run"], finding_from_dict(item["finding"])) for item in phase["findings"]],
        )
        for phase in body["phases"]
    ]


def covering_run(repo: str, tree: str, stage_set: list[str], policy: Policy) -> RunState | None:
    """Returns the newest run of `tree` whose stored verdict is READY for every stage of
    `stage_set` within `policy`, the findings recorded now on the tree included (`falls_short`);
    no run is judged again."""
    asked = Policy(tuple(stage_set), policy.max_p0, policy.p1_acknowledged)
    runs = tree_runs(repo, tree)
    known = located(runs, recorded_findings)
    for run in runs:
        if (
            run.mode != "phase"
            and run.status in ("passed", "failed")
            and not falls_short(run, asked, known)
        ):
            return run
    return None


def deploy_notes(run: RunState) -> tuple[list[str], list[str]]:
    """Returns what a run let through when its commit was deployed: the open, undismissed
    findings of its tree (acknowledged P1s included), and its warnings; a release counts its
    phase runs too. Each finding reads `P2 F-003 title`."""
    runs = [run, *release.children(run.id)] if run.mode == "release" else [run]
    ordered = sorted((i.finding for i in _live_over(runs)), key=lambda f: (f.severity, f.id))
    return [note_of(f) for f in ordered], [w for each in runs for w in warnings_of(each)]


def _live_over(runs: list[RunState]) -> list[Located]:
    """Returns the open, undismissed findings of the trees of `runs`, `runs` included, one record
    per cycle and id, the newest deciding (see `_live`)."""
    known: dict[str, RunState] = {}
    for repo, tree in {(each.repo, each.tree) for each in runs}:
        known.update({r.id: r for r in tree_runs(repo, tree)})
    known.update({each.id: each for each in runs})
    return _live(located(list(known.values())))


@dataclass(frozen=True)
class PhaseFindings:
    """A phase run of a release with the open findings of its phase it answers for, each with
    the run whose record decides it."""

    label: str
    run: RunState
    findings: list[Located]

    def counts(self) -> dict[str, int]:
        """Returns the number of findings per severity, every severity named."""
        return {s: sum(1 for i in self.findings if i.finding.severity == s) for s in SEVERITIES}


def phase_findings(state: RunState) -> list[PhaseFindings]:
    """Returns each phase run of a release, oldest first, with the open, undismissed findings of
    its cycle, by severity and id; a finding goes to the phase run whose record decides it, or to
    the newest phase run of its cycle when that record is another run's."""
    kids = release.children(state.id)
    newest = {kid.cycle: kid.id for kid in kids}
    ids = {kid.id for kid in kids}
    held: dict[str, list[Located]] = {kid.id: [] for kid in kids}
    for item in _live_over(kids):
        if item.cycle in newest:
            owner = item.run_id if item.run_id in ids else newest[item.cycle]
            held[owner].append(item)
    return [
        PhaseFindings(
            release.phase_label(kid),
            kid,
            sorted(held[kid.id], key=lambda i: (i.finding.severity, i.finding.id)),
        )
        for kid in kids
    ]


def phase_findings_lines(phases: list[PhaseFindings]) -> list[str]:
    """Returns the report lines listing every open finding of a release's phases, one row each:
    phase, the run holding its deciding record, finding id, severity and title."""
    lines = ["", "## Findings by phase", ""]
    rows = [
        f"| {p.label} | {i.run_id} | {i.finding.id} | {i.finding.severity} | "
        f"{_cell(i.finding.title)}{acked(i.finding)} |"
        for p in phases
        for i in p.findings
    ]
    if not rows:
        return [*lines, "No open findings in its phases."]
    return [*lines, "| phase | run | finding | severity | title |", "|---|---|---|---|---|", *rows]


def note_of(finding: Finding) -> str:
    """Returns how a deploy record names a finding it let through: `P2 F-003 title`."""
    return f"{finding.severity} {finding.id} {finding.title}{acked(finding)}"


def acked(finding: Finding) -> str:
    """Returns ` (acknowledged)` for a finding the operator acknowledged, else nothing."""
    return " (acknowledged)" if finding.acknowledged is not None else ""


def best_run(
    repo: str, tree: str, policy: Policy, accept: Callable[[RunState], bool] | None = None
) -> tuple[RunState | None, list[str]]:
    """Returns a run of `tree` satisfying `policy`, or the newest run with why it falls short.

    Each run answers with its stored verdict and no run is judged again; a READY one must also
    meet `policy` on the findings recorded now on every trusted run of the tree, severities as
    written (`falls_short`). Only runs `accept` takes (all when None) can be returned.
    """
    runs = tree_runs(repo, tree)
    ended = [
        run
        for run in runs
        if run.mode != "phase"
        and run.status in ("passed", "failed")
        and (accept is None or accept(run))
    ]
    if not ended:
        kind = "verification run" if accept is None else "run this env accepts"
        return None, [f"no finished {kind} exists for tree {tree[:12]}"]
    known = located(runs, recorded_findings)
    for run in ended:
        if not falls_short(run, policy, known):
            return run, []
    return ended[0], falls_short(ended[0], policy, known)


def status_word(finding: Finding) -> str:
    """Returns open, fixed, dismissed or acknowledged: the state the operator sees."""
    if finding.status == "fixed":
        return "fixed"
    if finding.dismissed is not None:
        return "dismissed"
    return "acknowledged" if finding.acknowledged is not None else "open"


def _disposal_note(finding: Finding) -> str:
    """Returns the note on a finding closed without a run, dismissed or acknowledged, with who
    and when."""
    if finding.closed is not None:
        c = finding.closed
        return f" (closed without a run by {c.who} at {c.when}, commit {c.commit[:12]}: {c.note})"
    if finding.dismissed is not None:
        d = finding.dismissed
        return f" (dismissed by {d.who} at {d.when}: {d.note})"
    if finding.acknowledged is not None:
        a = finding.acknowledged
        return f" (acknowledged by {a.who} at {a.when}: {a.note})"
    return ""


def verification_note(finding: Finding) -> str:
    """Returns what the verifier said of a finding, empty when it never judged it."""
    check = finding.verification
    if check is None:
        return ""
    if check.verdict == CONFIRMED:
        return f"verified: {check.reason}"
    if check.verdict == REFUTED:
        return f"verifier: {check.category} — {check.reason} (was {check.filed})"
    return f"unverified (the verifier failed: {check.reason})"


def probe_notes(finding: Finding) -> list[str]:
    """Returns what the probe and the flip of a finding showed, empty when no probe was tried."""
    probe = finding.probe
    if probe is None:
        return []
    if probe.status == NO_PROBE:
        return [f"not reproduced: {probe.reason}"]
    if probe.status == PROBE_ERROR:
        return [f"not reproduced, the probe did not fail cleanly: {probe.reason}"]
    if probe.review == ACCEPTED:
        notes = [f"reproduced by {probe.path}: {probe.review_reason}"]
    elif probe.review == REJECTED:
        notes = [f"not reproduced, the reviewer rejected the probe: {probe.review_reason}"]
    else:
        notes = [f"red probe not reviewed: {probe.path}"]
    if probe.flip == FLIP_FAILED:
        notes.append(f"no flip: {probe.flip_reason}")
    if probe.flip == SPECIAL_CASE:
        notes.append(f"flip that only fixes the probe's case: {probe.flip_reason}")
    if probe.flip not in PATCHED:
        return notes
    patch = paths.flip_patch(probe.run_id, finding.id)
    clash = f" ({probe.flip_reason})" if probe.flip == CONTRADICTS else ""
    lead = {
        ACCEPTED: f"flip proposed in {patch}: {probe.flip_review_reason}",
        REJECTED: f"flip rejected by the reviewer ({patch}): {probe.flip_review_reason}",
        "": f"flip not reviewed: {patch}",
    }
    return [*notes, lead[probe.flip_review] + clash]


def _cell(text: str) -> str:
    """Makes `text` safe inside a markdown table cell."""
    return text.replace("|", "\\|").replace("\n", " ")


def _simplified(state: RunState) -> list[str]:
    """Returns report.md's lines on the audit's simplify: each change with why, the diff, what it
    left alone."""
    sdir = paths.simplify_dir(state.id)
    said = sdir / "explained.json"
    explained = json.loads(said.read_text()) if said.is_file() else {}
    applied = sdir / "applied.diff"
    lines = []
    if state.simplified_ref and applied.is_file():
        lines += ["", "## What the audit's simplify changed", ""]
        lines += [f"- {change}" for change in explained.get("changes", [])]
        lines += ["", f"Commit `{state.sha}` on top of `{state.requested_sha}`; full diff:", ""]
        lines += ["~~~~diff", applied.read_text().rstrip(), "~~~~"]
    left = explained.get("left_alone", [])
    if left:
        lines += ["", "## What the audit's simplify left alone", ""]
        lines += [f"- {item}" for item in left]
        lines += ["", f"Decide them with `qg simplify-queue --repo {state.repo}`."]
    unread = explained.get("unreviewed", [])
    if unread:
        lines += ["", f"## What the audit's simplify did not review ({len(unread)} file(s))", ""]
        lines += [f"- {name}" for name in unread[:UNREVIEWED_SHOWN]]
        if len(unread) > UNREVIEWED_SHOWN:
            lines.append(f"- … {len(unread) - UNREVIEWED_SHOWN} more in simplify/explained.json")
    return lines + _audited(state)


def _audited(state: RunState) -> list[str]:
    """Returns report.md's lines on the nightly audit: the commits of the night, then per lens the
    parts it read whole and those an earlier run had audited, what went to the queue, what the
    refuter disproved and what it did not judge."""
    said = paths.audit_dir(state.id) / "audit.json"
    if not said.is_file():
        return []
    audit = json.loads(said.read_text())
    lines = ["", "## What the nightly audit found", ""]
    lines.append(
        f"{audit['commits']} commit(s) in {audit['units']} part(s), {audit['files']} file(s), "
        f"{audit['hits']} tool hit(s) as leads, ${audit['cost_usd']:.2f}."
    )
    if audit["links"]:
        lines += ["", "Symbolic links, not followed:", ""] + [
            f"- {name}" for name in audit["links"]
        ]
    left_out = audit.get("ignored", [])
    if left_out:
        lines += ["", f"Left out by .qgignore ({len(left_out)} file(s)):", ""]
        lines += [f"- {name}" for name in left_out[:UNREVIEWED_SHOWN]]
        if len(left_out) > UNREVIEWED_SHOWN:
            lines.append(f"- … {len(left_out) - UNREVIEWED_SHOWN} more in audit/audit.json")
    if audit["no_code"]:
        lines += ["", "Commits with no reviewed file (tests, documents, tooling):", ""]
        lines += [f"- {commit}" for commit in audit["no_code"]]
    for lens, found in audit["lenses"].items():
        lines += ["", f"### {lens}", ""]
        lines += [
            f"{found['read']} part(s) read one by one to their last line, {found['earlier']} "
            "skipped: an earlier run audited them"
            + (
                f", {found['deferred']} deferred to the next night: the time limit passed."
                if found.get("deferred")
                else "."
            ),
            "",
        ]
        if found["queued"]:
            lines += [f"Queued for you ({len(found['queued'])}):", ""]
            lines += [f"- {item}" for item in found["queued"]]
            lines += [
                "",
                f"Decide them with `qg simplify-queue --repo {state.repo} --lens {lens}`.",
            ]
        else:
            lines.append("Nothing new queued.")
        if found["known"]:
            lines += ["", f"{found['known']} finding(s) already in the queue, not judged again."]
        if found["refuted"]:
            lines += ["", "Refuted, not queued:", ""] + [f"- {item}" for item in found["refuted"]]
        if found["unverified"]:
            lines += ["", "Not judged by the refuter, not queued:", ""]
            lines += [f"- {item}" for item in found["unverified"]]
    return lines


def carried_lines(state: RunState) -> list[str]:
    """Returns the report section counting the items a chained run carried, per stage and per run
    that executed them; their ids are report.json's `stages.<stage>.carried`. Empty for a run that
    carried nothing."""
    held = {name: carried_by_source(stage) for name, stage in state.stages.items() if stage.carried}
    if not held:
        return []
    lines = ["", "## Carried", ""]
    lines.append(
        "Items this run did not execute: an earlier link of its chain passed them. Their ids are "
        f"in `stages.<stage>.carried` of {paths.report_json(state.id)}."
    )
    lines += ["", "| stage | carried | from run |", "|---|---|---|"]
    lines += [
        f"| {name} | {len(ids)} | {source_id} |"
        for name, grouped in held.items()
        for source_id, ids in grouped.items()
    ]
    return lines


def verdict_lines(state: RunState, held: Judgement) -> list[str]:
    """Returns the first screen of report.md after its title: the verdict as it is shown, when it
    was judged, what blocks it, the next command, the verdicts it replaced and the warnings."""
    lines = ["## Verdict", "", f"**{label_of(state, held.verdict)}** for env `{state.env}`"]
    lines[-1] += f" (run `{state.id}`, judged {held.judged})"
    if held.blocks:
        judged_code = state.status in ("passed", "failed")
        heading = "What blocks:" if judged_code else "Why there is no verdict on the code:"
        lines += ["", heading, ""] + [f"- {line}" for line in held.blocks]
    if held.next:
        lines += ["", f"Next: {held.next}"]
    if held.history:
        lines += ["", "Earlier verdicts of this run, replaced when one of its inputs changed:", ""]
        lines += [
            f"- {earlier.when}: {earlier.verdict}"
            + (f" ({'; '.join(earlier.reasons)})" if earlier.reasons else "")
            for earlier in held.history
        ]
    if held.warnings:
        lines += ["", "## Warnings", ""] + [f"- {warning}" for warning in held.warnings]
    return lines


def log_error_lines(state: RunState, secrets: tuple[str, ...]) -> list[str]:
    """Returns the report section that lists each distinct error of the QA stack log once
    (qa.json's `log`): its first line redacted with `secrets` and then cut, how many lines of the
    run's qa-stack.log read as that line once numbers and identifiers are left out, its excerpt
    file and the findings that carry it. Empty when the QA pass listed none. The lines are final:
    nothing redacts them again."""
    from qg import qa

    held = paths.qa_file(state.id)
    listed = json.loads(held.read_text()).get("log", []) if held.is_file() else []
    if not listed:
        return []
    log = paths.logs_dir(state.id) / "qa-stack.log"
    seen: Counter[str] = Counter()
    if log.is_file():
        text = redact.redact(loop_context.ANSI.sub("", log.read_text(errors="replace")), secrets)
        seen = Counter(qa.VARIANT.sub("#", qa._normal(line)) for line in text.splitlines())
    lines = ["", "## Backend log errors", ""]
    lines.append(
        "Each distinct error of the QA stack log, once. A log error is evidence for the finding "
        "that names it: it is not a finding and blocks nothing."
    )
    lines += ["", "| error | times | excerpt | findings |", "|---|---|---|---|"]
    for error in listed:
        times = seen[qa.VARIANT.sub("#", qa._normal(error["line"]))] if log.is_file() else "-"
        first = _cell(_cut(redact.clean(error["line"], secrets), LINE_SHOWN))
        named = ", ".join(error["findings"]) or "-"
        lines.append(f"| `{first}` | {times} | {error['evidence']} | {named} |")
    return lines


def _markdown(
    state: RunState,
    links: list[str],
    held: Judgement,
    findings: list[Finding],
    phases: list[PhaseFindings],
    context: list[loop_context.Failing],
    secrets: tuple[str, ...],
) -> str:
    """Builds report.md under the verdict `held`: the verdict, what blocks it and the next command
    first, then the run and the rest; `links` are the earlier links of the run's chain, newest
    first, and `phases` a release's phase runs with their open findings. The lines of the verdict
    and the warnings were redacted when it was judged and those of the backend log errors by
    `log_error_lines`; every other line is redacted here with `secrets`."""
    name = Path(state.repo).name
    top = [f"# {label_of(state, held.verdict)}: {name} {state.branch} @ {state.sha[:8]}", ""]
    if state.status == "error" and state.error:
        top[0] += f": {_cut(redact.clean(state.error, secrets), LINE_SHOWN)}"
    if state.mode == "nightly":
        top += nightly.digest(state, label_of(state, held.verdict), findings)
    lines = [
        "",
        "## Run",
        "",
        f"- run: `{state.id}` ({state.status})",
        f"- env: {state.env}",
        f"- requested commit: `{state.requested_sha or state.sha}`",
        f"- verified commit: `{state.sha}`",
        f"- verified tree: `{state.tree}`",
        f"- feature: {state.feature}",
        f"- cycle: `{state.cycle}`",
        f"- verify.json: `{state.config_ref}` @ `{state.config_sha}` (config ref)",
    ]
    if state.config_branch_differs:
        lines.append("- verify.json changed in this branch: not used")
    if links:
        base, first = chain_base(state, links)
        shown = f"`{base}`" if base else "unknown: that run is not on disk"
        lines.append(f"- base: {shown} (the chain's first base, run {first})")
        chain = " → ".join(f"`{link}`" for link in [*reversed(links), state.id])
        lines.append(f"- chain: {chain}; this run carries what the earlier links passed")
    elif state.base:
        lines.append(f"- base: `{state.base}`")
    else:
        lines.append("- base: none, so the audit and the generated plan were skipped")
    if state.plan:
        lines.append(f"- plan: {state.plan}")
    if state.simplified_ref:
        name = state.simplified_ref.removeprefix("refs/heads/")
        lines.append(f"- simplified: `{state.requested_sha}` became `{state.sha}` on `{name}`")
        lines.append(
            f"- to take it: `git cherry-pick {state.sha}`; this run's suite ran on it"
            if state.mode == "nightly"
            else f"- **merge `{name}` into `{state.branch}` (fast-forward) before deploying**: "
            "`qg check` passes only for the verified tree or its clean merge with the branch it is "
            "merged into"
        )
    if state.retest_of:
        lines.append(f"- retest of: `{state.retest_of}`")
    duration = human(elapsed(state.started, state.ended))
    lines.append(f"- started: {state.started or '-'}, ended: {state.ended or '-'} ({duration})")
    if state.error:
        lines.append(f"- error: {state.error}")
    if state.mode == "release":
        counted = {p.run.id: p.counts() for p in phases}
        lines += release.phases_table(state, display_verdict, lambda kid: counted[kid.id])
    lines += ["", "## Stages", "", "| stage | status | duration | summary |", "|---|---|---|---|"]
    for stage_name, stage in release.effective_stages(state).items():
        seconds = human(elapsed(stage.started, stage.ended))
        status = queue.stage_text(stage) + "".join(
            f", {len(ids)} carried from {source_id}"
            for source_id, ids in carried_by_source(stage).items()
        )
        lines.append(f"| {stage_name} | {status} | {seconds} | {_cell(stage.summary)} |")
    failing = [(n, s) for n, s in state.stages.items() if s.failures]
    if failing:
        lines += ["", "## Failing tests"]
        for stage_name, stage in failing:
            shown = release.owner_lines(stage)
            lines += ["", f"### {stage_name}", ""] + [f"- {_cell(line)}" for line in shown]
    lines += loop_context.markdown(context)
    lines += carried_lines(state)
    lines += _simplified(state)
    rejected = paths.simplify_dir(state.id) / "rejected.diff"
    if rejected.is_file():
        lines += ["", "## What the audit's simplify tried and was refused", ""]
        lines += ["~~~~diff", rejected.read_text().rstrip(), "~~~~"]
    lines += ["", "## Findings", ""]
    if not findings and state.mode == "release":
        lines.append("The release run holds no findings of its own: see Findings by phase.")
    elif not findings:
        lines.append("No findings recorded.")
    else:
        lines += [FINDINGS_RULE.format(run=state.id), ""]
    for severity in SEVERITIES:
        group = [f for f in findings if f.severity == severity]
        if group:
            lines += [f"### {severity}", ""]
            for f in group:
                lines.append(f"- `{f.id}` [{status_word(f)}] {f.title}{_disposal_note(f)}")
                if note := verification_note(f):
                    lines.append(f"  - {note}")
                lines += [f"  - {note}" for note in probe_notes(f)]
            lines.append("")
    if state.mode == "release":
        lines += phase_findings_lines(phases)
    last = spec_review_lines(state.id)
    last += ["", "## Files", "", f"- state: {paths.state_file(state.id)}"]
    last.append(f"- report: {paths.report_json(state.id)}")
    last.append(f"- executor log: {paths.run_dir(state.id) / 'executor.log'}")
    for log in sorted(paths.logs_dir(state.id).glob("*.log")):
        last.append(f"- {log.stem} log: {log}")
    if (paths.run_dir(state.id) / "qa" / "charter.md").exists():
        last.append(f"- qa charter: {paths.run_dir(state.id) / 'qa' / 'charter.md'}")
        last.append(f"- qa evidence: {paths.run_dir(state.id) / 'evidence'}")
    shown = [redact.clean("\n".join(part), secrets) for part in (top, lines, last)]
    logged = log_error_lines(state, secrets)
    return "\n".join([shown[0], *verdict_lines(state, held), shown[1], *logged, shown[2]]) + "\n"


def _render(state: RunState, request: Request, held: Judgement) -> tuple[dict[str, Any], str]:
    """Builds report.json's body and report.md's text of the run under the verdict `held`, both
    with the run's secrets redacted; the reasons, warnings, blocks and history of `held` were
    redacted when it was judged and go in as they are."""
    findings = load_findings(state.id)
    phases = phase_findings(state) if state.mode == "release" else []
    context = loop_context.load(state.id) or []
    links = chain_links(request.chain_of)
    body = {
        "id": state.id,
        "repo": state.repo,
        "branch": state.branch,
        "sha": state.sha,
        "tree": state.tree,
        "requested_sha": state.requested_sha or state.sha,
        "requested_tree": state.requested_tree or state.tree,
        "verified_sha": state.sha,
        "verified_tree": state.tree,
        "base": chain_base(state, links)[0],
        "chain": [*reversed(links), state.id],
        "simplified_ref": state.simplified_ref,
        "feature": state.feature,
        "env": state.env,
        "verdict": held.verdict,
        "label": label_of(state, held.verdict),
        "reasons": [],
        "blocks": [],
        "next": held.next,
        "judged": held.judged,
        "history": [],
        "warnings": [],
        "status": state.status,
        "cycle": state.cycle,
        "config_ref": state.config_ref,
        "config_sha": state.config_sha,
        "config_branch_differs": state.config_branch_differs,
        "retest_of": state.retest_of,
        "started": state.started,
        "ended": state.ended,
        "error": state.error,
        "stages": {name: asdict(stage) for name, stage in release.effective_stages(state).items()},
        "findings": [asdict(f) for f in findings],
        "phases": [
            {
                "phase": p.label,
                "run": p.run.id,
                "counts": p.counts(),
                "findings": [{"run": i.run_id, "finding": asdict(i.finding)} for i in p.findings],
            }
            for p in phases
        ],
        "failing": [asdict(item) for item in context],
    }
    secrets = _secrets(request)
    safe = redact.scrub_tree(body, secrets)
    safe.update(
        reasons=held.reasons,
        blocks=held.blocks,
        history=[asdict(earlier) for earlier in held.history],
        warnings=held.warnings,
    )
    return safe, _markdown(state, links, held, findings, phases, context, secrets)


def _store(state: RunState, request: Request, held: Judgement) -> None:
    """Writes report.json, which holds the run's verdict `held` from then on, and report.md."""
    body, markdown = _render(state, request, held)
    atomic_write(paths.report_json(state.id), json.dumps(body, indent=2) + "\n")
    atomic_write(paths.report_md(state.id), markdown)


def _relatives(state: RunState) -> list[RunState]:
    """Returns the runs of the release `state` belongs to, other than itself: the release of a
    phase run, the phase runs of a release."""
    if state.mode == "release":
        return release.children(state.id)
    if state.mode == "phase" and state.release and paths.state_file(state.release).exists():
        return [queue.load(state.release)]
    return []


def write(state: RunState, request: Request) -> str:
    """Judges a run that ended, or one an input of which changed, stores its verdict with its
    report files and returns it. The other passed or failed runs whose verdict rests on the same
    findings (those of its tree, its release, its phase runs) are judged again, phase runs before
    their release: one whose verdict or reasons changed, and the release of a phase run, which
    lists its findings, is stored again, with the warnings it already had. The queue lock is held
    from the first read to the last store (`_write`), so two runs of one tree that end together
    judge and store one after the other, never over each other's report."""
    with queue.locked():
        return _write(state, request)


def _write(state: RunState, request: Request) -> str:
    """Does what `write` says, for a caller that holds the queue lock."""
    same = tree_runs(state.repo, state.tree)
    shared = located(same)
    counted = {run.id for run in same}
    held = _judgement(state, request, shared if state.id in counted else None)
    _store(state, request, held)
    others = {run.id: run for run in [*same, *_relatives(state)] if run.id != state.id}
    for run in sorted(others.values(), key=lambda run: (run.mode == "release", run.id)):
        was = stored(run.id) if run.status in ("passed", "failed") else None
        if was is None:
            continue
        asked = queue.load_request(run.id)
        now = _judgement(run, asked, shared if run.id in counted else None, ended=False)
        if now.judged != was.judged or run.id == state.release:
            _store(run, asked, now)
    return held.verdict


def refresh(run_id: str) -> None:
    """Judges a finished run again and regenerates its report files after one of its inputs
    changed, for example an acknowledgement (see `write`); the run is loaded, judged and stored
    under the queue lock."""
    with queue.locked():
        state = queue.load(run_id)
        if state.status in queue.FINISHED:
            write(state, queue.load_request(run_id))


BOARD_CSS = """
:root{--bg:#f2f4f7;--surface:#fff;--ink:#15202b;--ink-2:#44515e;--line:#d8dee5;--accent:#2b46c4;
--ok:#14753a;--ok-bg:#e3f3e8;--bad:#b3261e;--bad-bg:#fbe9e7;--warn:#8f5b00;--warn-bg:#fdf0d5;
--skip:#56626f;--skip-bg:#e8ecf0;color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#0f151b;--surface:#161e26;
--ink:#e6ebf0;--ink-2:#a5b1bd;--line:#26313c;--accent:#8da2ff;--ok:#5fd38a;--ok-bg:#12301f;
--bad:#ff8a80;--bad-bg:#3a1714;--warn:#ffc666;--warn-bg:#352607;--skip:#9aa7b3;--skip-bg:#212b35;
color-scheme:dark}}
:root[data-theme="dark"]{--bg:#0f151b;--surface:#161e26;--ink:#e6ebf0;--ink-2:#a5b1bd;--line:#26313c;
--accent:#8da2ff;--ok:#5fd38a;--ok-bg:#12301f;--bad:#ff8a80;--bad-bg:#3a1714;--warn:#ffc666;
--warn-bg:#352607;--skip:#9aa7b3;--skip-bg:#212b35;color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 system-ui,sans-serif}
main{max-width:80rem;margin-inline:auto;padding:1.2rem 1rem 3rem}
h1{font-size:1.3rem;margin:0 0 .3rem}
p{color:var(--ink-2);margin:0 0 1rem}
.scroll{overflow-x:auto;background:var(--surface);border:1px solid var(--line)}
table{border-collapse:collapse;width:100%;min-width:56rem}
th,td{text-align:left;padding:.5rem .7rem;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:.72rem;text-transform:uppercase;letter-spacing:.06em;color:var(--ink-2)}
td.num{font-variant-numeric:tabular-nums}
code{font:12px ui-monospace,Menlo,monospace}
a{color:var(--accent)}
.chip{display:inline-block;padding:.1rem .4rem;border:1px solid currentColor;border-radius:2px;
font:600 .72rem ui-monospace,Menlo,monospace;text-transform:uppercase;letter-spacing:.05em}
.READY{color:var(--ok);background:var(--ok-bg)}
.NOT-READY,.error,.failed{color:var(--bad);background:var(--bad-bg)}
.running,.queued{color:var(--warn);background:var(--warn-bg)}
.cancelled,.interrupted,.superseded,.passed{color:var(--skip);background:var(--skip-bg)}
"""


def _stage_times(state: RunState) -> str:
    """Formats the durations of the stages that ran, e.g. 'static 12s, backend 4m07s'."""
    parts = [
        f"{name} {human(elapsed(stage.started, stage.ended))}"
        for name, stage in state.stages.items()
        if stage.started
    ]
    return ", ".join(parts) or "-"


def spec_review_lines(run_id: str) -> list[str]:
    """Returns the report section of the run's spec review, empty when none ran (report only)."""
    file = paths.run_dir(run_id) / "spec" / "review.json"
    if not file.is_file():
        return []
    review = json.loads(file.read_text())
    lines = ["", "## Spec review (report only, never the verdict)", ""]
    if not review["findings"]:
        lines.append("Nothing missing, partial, wrong or unasked.")
    for item in review["findings"]:
        said = f" ({item['criterion']})" if item["criterion"] else ""
        lines.append(f"- {item['kind']}{said}: {item['what']}")
        lines += [f"  - spec: {item['quote']}"] if item["quote"] else []
        lines += [f"  - code: {', '.join(item['where'])}"] if item["where"] else []
    lines += [f"- problem: {note}" for note in review["problems"]]
    return lines


def render_board(runs: list[RunState]) -> str:
    """Builds the self-contained HTML board with the last run of every repo+branch."""
    rows = []
    for run in queue.latest_per_branch(runs):
        verdict = display_verdict(run)
        p0, p1 = finding_counts(run) if run.status in queue.FINISHED else (0, 0)
        cls = verdict.replace(" ", "-")
        links = [
            f'<a href="{html.escape(paths.report_md(run.id).as_uri())}">report</a>',
            f'<a href="{html.escape(paths.run_dir(run.id).as_uri())}">run</a>',
        ]
        cycle_links = ""
        if cycles.exists(run.cycle):
            cycle = cycles.load(run.cycle)
            if paths.page_file(cycle.id).exists():
                cycle_links += (
                    f'<a href="{html.escape(paths.page_file(cycle.id).as_uri())}">page</a> '
                )
            if cycle.artifact_url:
                cycle_links += f'<a href="{html.escape(cycle.artifact_url)}">artifact</a>'
        rows.append(
            "<tr>"
            f"<td>{html.escape(Path(run.repo).name)}<br><code>{html.escape(run.branch)}</code></td>"
            f"<td>{html.escape(run.feature)}</td>"
            f"<td><code>{run.sha[:8]}</code><br>{html.escape(run.env)}</td>"
            f'<td><span class="chip {html.escape(cls)}">'
            f"{html.escape(label_of(run, verdict))}</span></td>"
            f'<td class="num">{p0} / {p1}</td>'
            f"<td>{html.escape(_stage_times(run))}</td>"
            f"<td>{' '.join(links)}</td>"
            f"<td>{cycle_links}</td>"
            f"<td><code>{html.escape(run.id)}</code>"
            f"<br>{html.escape(run.ended or run.created)}</td>"
            "</tr>"
        )
    body = "".join(rows) or '<tr><td colspan="9">No runs yet.</td></tr>'
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>qg board</title><style>{BOARD_CSS}</style></head><body><main>"
        "<h1>qg board</h1>"
        f"<p>Last run of every repo and branch. Generated {html.escape(now_iso())}. "
        "P0 / P1: open P0 findings block a deploy; an open P1 blocks until the operator "
        "acknowledges it.</p>"
        '<div class="scroll"><table><thead><tr><th>repo / branch</th><th>feature</th>'
        "<th>commit / env</th><th>verdict</th><th>P0 / P1</th><th>stages</th><th>files</th>"
        "<th>cycle</th><th>run</th></tr></thead>"
        f"<tbody>{body}</tbody></table></div></main></body></html>\n"
    )
