"""The stage executor: builds the sandbox, walks the stages, tears down, writes the outcome."""

import fnmatch
import os
import signal
import sys
import threading
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from types import FrameType

from qg import (
    admission,
    checkers,
    config,
    cycles,
    deliver,
    dependency,
    git,
    inplace,
    loop_context,
    mutants,
    nightly,
    nightly_tasks,
    ownership,
    paths,
    peaks,
    phase_scope,
    probe,
    proc,
    qa,
    queue,
    release,
    report,
    reuse,
    rules,
    sandbox,
    simplify,
    spec,
    stack,
    stages,
    topics,
    usage,
    verifier,
)
from qg.config import Config
from qg.queue import Request, RunState, StageState
from qg.stages import StageResult
from qg.util import elapsed, fill, human, now_iso, parse_iso

Snapshot = tuple[str, dict[str, tuple[int, int]]]
DEFERRED = "deferred to the next night"
PHASES = "phases"
RELEASE_BRANCHES = ("rc/*",)


def _terminate(signum: int, frame: FrameType | None) -> None:
    """SIGTERM and SIGINT handler: later signals are ignored and the first one raises Cancelled."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise proc.Cancelled


def _begin(run_id: str, name: str) -> None:
    """Marks stage `name` running; raises Cancelled when the operator asked to cancel the run or
    a verification preempted it."""

    def apply(state: RunState) -> None:
        if state.cancel_requested or preempted_for(run_id):
            raise proc.Cancelled
        state.stages[name].status = "running"
        state.stages[name].started = now_iso()
        state.stage = ", ".join(n for n, s in state.stages.items() if s.status == "running")

    queue.update(run_id, apply)


def _spent(run_id: str, name: str, stage: StageState) -> None:
    """Sets on `stage` what the Claude runs of stage `name` spent, from its ledger; a stage with
    no ledger (no Claude run, or reused) keeps what it holds."""
    spent = usage.total(paths.usage_file(run_id, name))
    if spent is None:
        return
    stage.cost_usd = spent.cost_usd
    stage.turns = spent.turns
    stage.input_tokens = spent.tokens["input_tokens"]
    stage.output_tokens = spent.tokens["output_tokens"]
    stage.cache_creation_input_tokens = spent.tokens["cache_creation_input_tokens"]
    stage.cache_read_input_tokens = spent.tokens["cache_read_input_tokens"]
    stage.partial = spent.partial


def _end(
    run_id: str,
    name: str,
    status: str,
    summary: str,
    result: StageResult | None,
    wanted: str = "",
    ended: str | None = None,
) -> None:
    """Stores the outcome of stage `name`, with what its commands did when `result` is given.

    `wanted` is the fingerprint the stage ran with; a later run reuses a pass only on a match.
    `ended` is when the stage's own work ended, now when None.
    """

    def apply(state: RunState) -> None:
        stage = state.stages[name]
        stage.fingerprint = wanted
        stage.status = status
        stage.ended = ended or now_iso()
        stage.summary = summary
        _spent(run_id, name, stage)
        if result is not None:
            stage.failures = result.failures
            stage.commands = result.commands
            stage.specs = result.specs
            stage.flows = result.flows
            stage.flakes = result.flakes
            stage.outcomes = result.outcomes
        if state.cancel_requested and status == "failed":
            stage.status = "cancelled"
            stage.summary = "cancelled by the operator"

    queue.update(run_id, apply)


def _end_qa(run_id: str, outcome: qa.QaOutcome, wanted: str, ended: str | None = None) -> None:
    """Stores the outcome of the QA stage with its cost, turns and the flows it walked; `ended`
    is when its walk ended, now when None."""

    def apply(state: RunState) -> None:
        stage = state.stages["qa"]
        stage.fingerprint = wanted
        stage.status = outcome.status
        stage.ended = ended or now_iso()
        stage.summary = outcome.summary
        stage.cost_usd = outcome.cost_usd
        stage.turns = outcome.turns
        _spent(run_id, "qa", stage)
        stage.flows = outcome.flows

    queue.update(run_id, apply)


def _end_simplify(run_id: str, outcome: simplify.SimplifyOutcome) -> None:
    """Stores S0's outcome; a commit makes its sha and tree the ones every later stage verifies."""

    def apply(state: RunState) -> None:
        stage = state.stages["simplify"]
        stage.status = outcome.status
        stage.ended = now_iso()
        stage.summary = outcome.summary
        stage.cost_usd = outcome.cost_usd
        stage.turns = outcome.turns
        _spent(run_id, "simplify", stage)
        if outcome.sha and outcome.tree and outcome.ref:
            state.sha = outcome.sha
            state.tree = outcome.tree
            state.simplified_ref = outcome.ref

    queue.update(run_id, apply)


def _end_reused(
    run_id: str,
    name: str,
    source: str,
    held: StageState,
    wanted: str,
    simplified: reuse.Simplified | None = None,
) -> None:
    """Records stage `name` as passed by reuse of run `source`; S0 also carries its commit."""

    def apply(state: RunState) -> None:
        if state.cancel_requested or preempted_for(run_id):
            raise proc.Cancelled
        state.stages[name] = reuse.reused(held, source, wanted, now_iso())
        if simplified is not None and simplified.ref:
            state.sha = simplified.sha
            state.tree = simplified.tree
            state.simplified_ref = simplified.ref

    queue.update(run_id, apply)


def _checkout(box: sandbox.Sandbox, sha: str) -> bool:
    """Moves the sandbox's clean checkout to commit `sha`; False when git refuses."""
    done = proc.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(box.src), "checkout", "--detach", sha]
    )
    return done.returncode == 0


def _skip(run_id: str, name: str, summary: str) -> None:
    """Marks stage `name` skipped with the reason."""

    def apply(state: RunState) -> None:
        state.stages[name].status = "skipped"
        state.stages[name].summary = summary
        state.stages[name].ended = now_iso()

    queue.update(run_id, apply)


def _assert_verified_tree(run_id: str, box: sandbox.Sandbox) -> None:
    """Raises when the sandbox's HEAD tree is not the tree the run's state says it verified, or
    when a tracked file differs from HEAD; untracked files a stage leaves are not the code."""
    head = proc.run(["git", "-C", str(box.src), "rev-parse", "HEAD^{tree}"]).stdout.strip()
    verified = queue.load(run_id).tree
    if head != verified:
        raise RuntimeError(f"the stages ran on tree {head} but the run verified {verified}")
    status = ["git", "-C", str(box.src), "status", "--porcelain", "--untracked-files=no"]
    left = proc.run(status).stdout.strip()
    if left:
        raise RuntimeError(f"the stages ran on a working tree that differs from {head}: {left}")


def _restore(run_id: str, box: sandbox.Sandbox, sha: str, before: Snapshot) -> None:
    """Puts the sandbox back on commit `sha` after a simplify that left no commit: the .git file
    and the ignored files of `before`, no tracked change, no untracked file. Raises when an
    ignored file changed, for that cannot be put back."""
    gitfile, ignored = before
    (box.src / ".git").write_text(gitfile)
    for step in (("reset", "-q", "--hard", sha), ("clean", "-qfd")):
        done = proc.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(box.src), *step])
        if done.returncode:
            raise RuntimeError(f"git {step[0]} after simplify failed: {done.stderr.strip()}")
    if simplify.ignored_files(box.src) != ignored:
        raise RuntimeError("simplify changed an ignored file of the sandbox: it cannot be restored")
    _assert_verified_tree(run_id, box)
    left = simplify.porcelain(box.src)
    if left:
        raise RuntimeError(f"the sandbox still differs from {sha} after simplify: {left}")


@dataclass
class Ctx:
    """What every lane of one run shares: the request as asked, the one verified, the sandbox."""

    run_id: str
    asked: Request
    request: Request
    cfg: Config
    box: sandbox.Sandbox
    changed: list[str]
    nightly: bool


def _simplify(ctx: Ctx) -> tuple[Ctx, bool]:
    """Runs or reuses the optional S0; returns the context for the lanes and whether it failed.
    A nightly's S0 that no Claude account could run ends skipped as DEFERRED, never failed. An
    S0 that failed or was deferred leaves the sandbox as it found it (see `_restore`)."""
    run_id, cfg = ctx.run_id, ctx.cfg
    found = reuse.simplify(ctx.asked) if ctx.asked.reuse else None
    if found is not None and (not found.ref or _checkout(ctx.box, found.sha)):
        _end_reused(run_id, "simplify", found.source, found.stage, "", found)
        if not found.ref:
            return ctx, False
        request = replace(ctx.request, sha=found.sha, tree=found.tree)
        return replace(ctx, request=request, box=replace(ctx.box, sha=found.sha)), False
    _begin(run_id, "simplify")
    before = simplify.snapshot(ctx.box.src)
    try:
        outcome = simplify.run_simplify(ctx.box, cfg, ctx.request)
    except proc.AccountFailure as exc:
        if not ctx.nightly:
            raise
        outcome = simplify.SimplifyOutcome("skipped", f"{DEFERRED}: {exc}")
    _end_simplify(run_id, outcome)
    if outcome.status in ("failed", "skipped"):
        _restore(run_id, ctx.box, ctx.request.sha, before)
    if outcome.status == "failed":
        return ctx, True
    if outcome.sha and outcome.tree:
        request = replace(ctx.request, sha=outcome.sha, tree=outcome.tree)
        return replace(ctx, request=request, box=replace(ctx.box, sha=outcome.sha)), False
    return ctx, False


def _reusable(ctx: Ctx, name: str, wanted: str) -> tuple[str, StageState] | None:
    """Returns the source run and stage that pass `name` with the `wanted` fingerprint, if any."""
    if not ctx.asked.reuse:
        return None
    return reuse.stage(ctx.asked, name, ctx.request.tree, wanted)


def _carried_qa(ctx: Ctx) -> tuple[str, StageState] | None:
    """Returns the QA of this cycle that stands for a plain verification of exactly this tree."""
    asked = ctx.asked
    if not asked.reuse or asked.mode != "verify" or ctx.request.sha != asked.sha:
        return None
    found = reuse.phase_qa(asked, ctx.cfg, phase_scope.explicit_plan(ctx.run_id))
    if found is None or queue.load(found[0]).tree != ctx.request.tree:
        return None
    return found


def _limit(ctx: Ctx, name: str) -> str:
    """Returns the MemoryMax of the lane stage `name` runs in."""
    return ctx.cfg.resources.lanes[admission.STAGE_LANES[name]][1]


def _qa_stage(ctx: Ctx) -> None:
    """Runs the QA stage on its own ports and Postgres, or adopts a passed one it can prove."""
    plan = qa.plan_text(ctx.box, ctx.request.plan)
    scale = ctx.request.qa_scale
    wanted = reuse.fingerprint(ctx.cfg, "qa", ctx.request.tree, plan=plan, scale=scale)
    found = _reusable(ctx, "qa", wanted) or _carried_qa(ctx)
    if found is not None:
        try:
            reuse.adopt_qa(found[0], ctx.run_id)
        except ValueError as exc:
            print(f"qg: QA of run {found[0]} not reused: {exc}", file=sys.stderr)
            reuse.discard_qa(ctx.run_id)
        else:
            _end_reused(ctx.run_id, "qa", found[0], found[1], wanted)
            return
    admission.wait_for_memory(ctx.run_id, "qa", _limit(ctx, "qa"))
    sandbox.hold_services(ctx.run_id, ctx.cfg.services)
    _begin(ctx.run_id, "qa")
    outcome = qa.run_qa(ctx.box.for_qa(), ctx.cfg, ctx.request)
    probed = probe.probe_pass(ctx.box, ctx.cfg, plan)
    said = verifier.verify_run(
        ctx.run_id, ctx.box.src, plan, lambda argv: ctx.box.wrap("qa_agent", argv)
    )
    notes = [note for note in (probed, said, _spec_note(ctx)) if note]
    if notes:
        outcome = replace(outcome, summary="; ".join([outcome.summary, *notes]))
    _end_qa(ctx.run_id, outcome, wanted)


def _spec_note(ctx: Ctx) -> str:
    """Returns the spec review's note on a phase run with a base; empty on any other run. The
    review only informs, so a crash of it becomes the note and never the stage's verdict."""
    request = ctx.request
    if request.mode != "verify" or not request.base or not (request.prd and request.phase):
        return ""
    try:
        found = spec.for_run(ctx.run_id)
    except proc.Cancelled:
        raise
    except (Exception, SystemExit) as exc:
        return f"spec review: could not run ({type(exc).__name__}: {exc})"
    trouble = f", {'; '.join(found.problems)}" if found.problems else ""
    return f"spec review: {len(found.findings)} finding(s), report only{trouble}"


def _command_stage(ctx: Ctx, name: str) -> None:
    """Runs one of static, backend, frontend or playwright, or reuses a pass it can prove."""
    cfg, box = ctx.cfg, ctx.box
    selection = None
    if name == "playwright":
        selection = stages.select_specs(
            cfg,
            ctx.request.repo,
            ctx.request.sha,
            ctx.changed,
            lambda spec: (box.src / spec).is_file(),
            ctx.nightly,
        )
    elif name in ("backend", "frontend"):
        selection = stages.select_tests(
            cfg, name, ctx.changed, lambda path: (box.src / path).exists(), ctx.nightly
        )
    labels = tuple(selection.specs) if selection else ()
    specs = labels if name == "playwright" else ()
    selected = labels if name in ("backend", "frontend") else ()
    wanted = reuse.fingerprint(cfg, name, ctx.request.tree, specs=specs, selected=selected)
    found = _reusable(ctx, name, wanted)
    if found is not None:
        _end_reused(ctx.run_id, name, found[0], found[1], wanted)
        return
    admission.wait_for_memory(ctx.run_id, name, _limit(ctx, name))
    if name == "playwright":
        sandbox.hold_services(ctx.run_id, cfg.services)
        with admission.playwright_turn(ctx.run_id):
            _run_command_stage(ctx, name, selection, wanted)
    else:
        _run_command_stage(ctx, name, selection, wanted)


def _run_command_stage(
    ctx: Ctx, name: str, selection: stages.Selection | None, wanted: str
) -> None:
    """Marks the stage running, runs its commands and stores the outcome."""
    _begin(ctx.run_id, name)
    limit = None
    if name == "playwright" and selection is not None:
        limit = stages.playwright_minutes(ctx.cfg, selection.specs, _measured(ctx, selection.specs))
        grown = (limit - ctx.cfg.timeouts["playwright"]) * max(1, ctx.request.stress)
        if grown > 0:
            queue.update(ctx.run_id, lambda state: _extend_deadline(state, grown))
    if name == "playwright" and ctx.request.stress > 1:
        result = stages.run_stress(ctx.box, ctx.cfg, selection, ctx.request.stress, limit)
    else:
        result = stages.run_stage(ctx.box, ctx.cfg, name, selection, limit)
    if name == "static" and ctx.cfg.rules is not None:
        seconds = ctx.cfg.timeouts["static"] * 60
        result = rules.in_stage(ctx.box, ctx.cfg.rules, ctx.request.base, seconds, result)
        sizes = rules.size_report(ctx.box.repo, ctx.cfg.rules, ctx.box.sha) if ctx.nightly else None
        if sizes:
            with (paths.logs_dir(ctx.run_id) / "static.log").open("a") as log:
                log.write(f"{sizes}\n")
            result = replace(result, summary=f"{result.summary}; {sizes}")
    if name == "static":
        result = _weakened(ctx, result)
    hunt = name == "playwright" and ctx.request.mode == "release" and ctx.request.stress == 1
    if hunt and result.status == "failed" and result.failures:
        result = stages.flake_hunt(ctx.box, ctx.cfg, result)
    if name == "backend" and result.status == "passed":
        note = _mutant_note(ctx)
        result = replace(result, summary=f"{result.summary}; {note}") if note else result
    _end(ctx.run_id, name, result.status, result.summary, result, wanted)


def _counted_branch(run: RunState, cfg: Config) -> bool:
    """Tells whether a trusted finished release, release phase or nightly run, or one of the
    protected ref's tip, verified the protected branch or a release branch."""
    protected = run.config_ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    branches = (protected, protected.removeprefix("origin/"), *RELEASE_BRANCHES)
    kind = (
        run.mode in ("release", "nightly")
        or (run.mode == "phase" and bool(run.release))
        or (run.requested_sha or run.sha) == run.config_sha
    )
    return (
        run.status in ("passed", "failed")
        and report.trusted(run)
        and kind
        and any(fnmatch.fnmatchcase(run.branch, b) for b in (*branches, *cfg.release_branches))
    )


def _measured(ctx: Ctx, specs: list[str]) -> dict[str, float]:
    """Returns the largest seconds each spec took in the earlier Playwright logs of runs of the
    protected or a release branch, read newest first while a selected spec has no run that did
    not time out; a test longer than the stage's own timeout is forged and left out."""
    longest = ctx.cfg.timeouts["playwright"] * 60.0
    wanted = set(specs)
    measured: dict[str, float] = {}
    for run in sorted(queue.list_runs(), key=lambda run: run.id, reverse=True):
        if not wanted:
            break
        held = run.stages.get("playwright")
        if (
            run.repo != ctx.request.repo
            or run.id >= ctx.run_id
            or held is None
            or held.status not in ("passed", "failed")
            or held.reused_from
            or not wanted.intersection(held.specs)
            or not _counted_branch(run, ctx.cfg)
        ):
            continue
        logged = stages.spec_seconds(paths.logs_dir(run.id) / "playwright.log", longest)
        for printed, seconds in logged.items():
            measured[printed] = max(seconds, measured.get(printed, 0.0))
        if loop_context.TIMED_OUT not in held.summary:
            wanted -= set(held.specs)
    return measured


def _extend_deadline(state: RunState, minutes: int) -> None:
    """Moves a run's overall deadline `minutes` later."""
    if state.deadline:
        later = parse_iso(state.deadline) + timedelta(minutes=minutes)
        state.deadline = later.isoformat(timespec="seconds")


def _weakened(ctx: Ctx, result: StageResult) -> StageResult:
    """Lists, logs and keeps for the report how the change weakens a checker; it never fails the
    stage (tasks/todo.md 2a')."""
    base = rules.stage_base(ctx.box.repo, ctx.request.base, ctx.box.sha)
    items = checkers.listed(ctx.box.repo, base, ctx.box.sha)
    checkers.write(paths.run_dir(ctx.run_id), items)
    if not items:
        return result
    note = f"{len(items)} checker weakening(s) listed (advisory)"
    with (paths.logs_dir(ctx.run_id) / "static.log").open("a") as log:
        log.write("".join(f"{line}\n" for line in [*map(str, items), note]))
    return replace(result, summary=f"{result.summary}; {note}")


def _battery_stage(ctx: Ctx) -> None:
    """Runs the LLM battery on the tests lane's stack, booted with the qa boot, when the change
    touches the agent (an on-demand battery run always runs its asked scenarios, with no gate);
    a change that does not passes the stage unrun. A run with no base and no
    branch diff cannot tell, so the battery runs. A battery `gate` judges the labels, told
    whether the asked commit is the protected ref's tip. A nightly runs the whole battery, its
    diff ignored: the one full battery of the day."""
    cfg, box, battery = ctx.cfg, ctx.box, ctx.cfg.battery
    assert battery is not None and cfg.qa is not None
    known = (ctx.changed or ctx.request.base) and not ctx.nightly
    changed = ctx.changed if known else None
    asked = ctx.request.mode == "battery"
    if not asked and not stages.battery_paths(battery, changed):
        _end(ctx.run_id, "battery", "passed", stages.BATTERY_SKIPPED, None)
        return
    if _is_release(ctx.request) and (why := stages.release_battery_skip(battery, changed)):
        _end(ctx.run_id, "battery", "passed", why, None)
        return
    admission.wait_for_memory(ctx.run_id, "battery", _limit(ctx, "battery"))
    sandbox.hold_services(ctx.run_id, cfg.services)
    _begin(ctx.run_id, "battery")
    logs = paths.logs_dir(ctx.run_id)
    secrets = qa.read_secrets(cfg.qa.secrets_env_file, cfg.qa.secrets_keys)
    stack_log = logs / "battery-stack.log"
    passed = False
    try:
        try:
            result = _battery_round(ctx, changed, secrets, stack_log)
        except dependency.DependencyFailure as exc:
            dependency.save_logs(box, cfg, logs, "-before-restart")
            if not dependency.restart(box, exc.failed, stack_log, _limit(ctx, "battery")):
                raise
            result = _battery_round(ctx, changed, secrets, stack_log)
        passed = result.status == "passed"
    finally:
        if not passed:
            dependency.save_logs(box, cfg, logs)
    _end(ctx.run_id, "battery", result.status, result.summary, result)


def _is_release(request: queue.Request) -> bool:
    """Tells whether `request` verifies a release: a release run, or a retest of one queued
    before retests kept the release mode (a plain run of the release's cycle)."""
    return request.mode == "release" or request.prd == cycles.RELEASE_PRD


def _battery_round(
    ctx: Ctx, changed: list[str] | None, secrets: dict[str, str], stack_log: Path
) -> StageResult:
    """Boots the qa stack, probes the stack's dependencies, runs the battery and stops the stack.
    A dependency failing its probe, before the battery or after an attempt that passed nothing,
    raises DependencyFailure: infrastructure, with no scenario labelled."""
    cfg, box, battery = ctx.cfg, ctx.box, ctx.cfg.battery
    assert battery is not None and cfg.qa is not None
    logs = paths.logs_dir(ctx.run_id)
    running: stack.Stack | None = None
    try:
        with qa.boot_turn(ctx.run_id, cfg.timeouts["battery"] * 60):
            running = stack.start(
                fill(cfg.qa.boot, box.values),
                cwd=box.src,
                env={**box.env, **secrets},
                log=stack_log,
                wrap=lambda argv: box.wrap("tests", argv),
            )
            ready = stack.wait_ready(
                running, fill(cfg.qa.ready_url, box.values), qa.BOOT_SECONDS, cfg.qa.ready_marker
            )
        if not ready:
            raise proc.StackFailure(
                f"battery stack not ready or it exited ({running.died() or 'still booting'}); "
                f"see {stack_log}"
            )
        dependency.verdict(box, cfg)
        attempt = stages.battery_attempt(
            box,
            cfg,
            logs / "battery.log",
            running.died,
            lambda: dependency.verdict(box, cfg),
            stack_log,
        )
        if ctx.request.mode == "battery":
            scenarios = list(ctx.request.scenarios)
            return stages.run_battery(
                battery, changed, attempt, None, False, scenarios, ctx.request.repeat, "asked"
            )
        gate = stages.battery_gate(box, cfg, logs / "battery.log") if battery.gate else None
        tip = gate is not None and ctx.asked.sha == git.resolve_commit(
            box.repo, config.protected_ref(box.repo)
        )
        ids = stages.mapped_scenarios(battery, changed) if _is_release(ctx.request) else None
        return stages.run_battery(battery, changed, attempt, gate, tip, ids)
    finally:
        if running is not None:
            running.stop()


def _mutant_note(ctx: Ctx) -> str:
    """Returns the mutant hunt's note for a passing backend stage. The hunt only informs, so a
    crash of it becomes the note and never the stage's verdict."""
    try:
        return mutants.hunt(ctx.box, ctx.cfg)
    except proc.Cancelled:
        raise
    except (Exception, SystemExit) as exc:
        return f"mutants: could not be tried ({type(exc).__name__}: {exc})"


def _attribute(ctx: Ctx) -> None:
    """Records, on a release run's failed Playwright stage, which phase owns each failing test."""
    held = queue.load(ctx.run_id).stages["playwright"]
    if ctx.request.mode != "release" or held.status != "failed" or not held.failures:
        return
    phases = [release.split_phase(text) for text in ctx.request.phases]
    scenarios = ownership.scenario_tags(ctx.request.repo, ctx.request.sha)
    owners = ownership.assign(held.failures, scenarios, phases)
    queue.update(ctx.run_id, lambda state: setattr(state.stages["playwright"], "owners", owners))


def _await_phases(ctx: Ctx) -> None:
    """Blocks until every phase the release declared has a run: `cli._queue_release_runs` queues
    them just after the release run, which may already be walking, each one with its settling
    under the queue lock, so a phase read under it is whole. Raises Cancelled on a cancelled
    release or a stopping executor."""
    key = "phase runs"
    while True:
        with queue.locked():
            missing = release.unqueued(queue.load(ctx.run_id))
        if not missing:
            break
        if admission.STOP.is_set() or queue.load(ctx.run_id).cancel_requested:
            queue.set_waiting(ctx.run_id, key, None)
            raise proc.Cancelled
        reason = f"waiting for the runs of its phases to be queued: {', '.join(missing)}"
        queue.set_waiting(ctx.run_id, key, reason)
        admission.STOP.wait(admission.POLL_SECONDS)
    queue.set_waiting(ctx.run_id, key, None)


def _queued_phases(release_id: str, seen: set[str]) -> list[RunState]:
    """Returns the queued phase runs of a release not in `seen`, oldest first."""
    return [k for k in release.children(release_id) if k.status == "queued" and k.id not in seen]


def _settled(run_id: str, request: Request, cfg: Config) -> bool:
    """Closes a phase run whose QA on an earlier commit still stands (see `_reuse_phase`);
    returns whether it did."""
    if not _reuse_phase(run_id, request, cfg):
        return False
    queue.update(run_id, lambda state: setattr(state, "started", now_iso()))
    finalize(run_id, None, True)
    return True


def _walking(state: RunState) -> None:
    """Marks a phase run running in the executor of its release (see runner._executor_gone)."""
    state.status = "running"
    state.started = now_iso()
    state.executor_pid = os.getpid()
    state.waiting = {}


def _close_phase(run_id: str, exc: BaseException | None, again: bool = True) -> None:
    """Finalizes a walked phase run, unless it already ended (a cancel that abandoned it); its
    retry is queued only when `again` (see `finalize`)."""
    if queue.load(run_id).status not in queue.FINISHED:
        finalize(run_id, exc, True, again)


@dataclass(frozen=True)
class Walked:
    """A phase run whose QA pass walked on its release's stack, its walk ending at `ended`; its
    probe and close wait for the stack to stop (see `_probe_phase`)."""

    run_id: str
    plan: str
    wanted: str
    outcome: qa.QaOutcome
    ended: str


def _phase_pass(ctx: Ctx, held: qa.HeldStack, request: Request) -> Walked | None:
    """Walks the QA of phase run `request.id` on the release's held stack; returns the walk, or
    None when the run is already closed.

    The run is the phase's own record: its setup names the release's stack, its QA stage, probe
    pass and P0 verifier are keyed by it. A crash of the stage's machinery fails its QA, as
    `_run_stage` does, and an agent that left no result fails only this phase: both close it at
    once, its retry walked on the same stack. A stack that died closes it with no retry, and is
    raised with the Claude account or a cancellation, so no pass follows.
    """
    run_id = request.id
    queue.update(run_id, _walking)
    _end(run_id, "setup", "passed", f"QA on the stack of release run {ctx.run_id}", None)
    plan = qa.plan_text(ctx.box, request.plan)
    wanted = reuse.fingerprint(ctx.cfg, "qa", request.tree, plan=plan, scale=request.qa_scale)
    _begin(run_id, "qa")
    try:
        outcome = qa.run_pass(held, ctx.cfg, request)
    except proc.StackFailure as exc:
        assert held.running is not None
        died = bool(held.running.died())
        _close_phase(run_id, exc, not died)
        if died:
            raise
        return None
    except (proc.Cancelled, proc.Infrastructure) as exc:
        _close_phase(run_id, exc)
        raise
    except (Exception, SystemExit) as exc:
        _end(run_id, "qa", "failed", f"stage crashed: {exc or repr(exc)}", None)
        _close_phase(run_id, None)
        return None
    return Walked(run_id, plan, wanted, outcome, now_iso())


def _probe_phase(ctx: Ctx, walked: Walked, again: bool) -> None:
    """Runs the probe pass and the P0 verifier of a phase walked on its release's stack, once the
    stack stopped (the probes run backend commands on the QA lane's Postgres), then closes the
    phase, queuing its retry only when `again` (see `finalize`). The QA stage lasts the phase's
    own walk; the probe pass and the verifier's time is told apart in its summary. A crash of
    their machinery fails the phase's QA, as `_run_stage` does."""
    run_id = walked.run_id
    began = now_iso()
    try:
        probed = probe.probe_pass(ctx.box.for_run(run_id), ctx.cfg, walked.plan)
        said = verifier.verify_run(
            run_id, ctx.box.src, walked.plan, lambda argv: ctx.box.wrap("qa_agent", argv)
        )
        spent = f"probes {human(elapsed(began, now_iso()))}"
        notes = [note for note in (probed, said, spent) if note]
        outcome = replace(walked.outcome, summary="; ".join([walked.outcome.summary, *notes]))
        _end_qa(run_id, outcome, walked.wanted, walked.ended)
    except (proc.Cancelled, proc.Infrastructure) as exc:
        _close_phase(run_id, exc, False)
        raise
    except (Exception, SystemExit) as exc:
        crashed = f"stage crashed: {exc or repr(exc)}"
        _end(run_id, "qa", "failed", crashed, None, ended=walked.ended)
    _close_phase(run_id, None, again)


def _walk_phases(
    ctx: Ctx, scale: float, budgeted: set[str], walked: list[Walked], lane_up: bool
) -> None:
    """Boots the release's QA stack, with one more boot when it never gets ready, and walks every
    queued phase run on it, a retry queued meanwhile included, adding each walk to `walked`; the
    stack stops on the way out. A run not in `budgeted` grows the release's deadline by its pass,
    the second boot by a boot's minutes; `lane_up` says an earlier stack already set the lane up."""

    def reboot() -> None:
        """Grows the release's deadline by the second boot."""
        _grow(ctx.run_id, config.QA_BOOT_MINUTES_CAP)

    minutes = ctx.cfg.qa_scaled(scale).time_limit_minutes
    stage_seconds = ctx.cfg.stage_minutes("qa", scale) * 60
    seen: set[str] = set()
    box = ctx.box.for_qa()
    with qa.hold_stack(box, ctx.cfg, minutes, stage_seconds, reboot, lane_up) as held:
        while left := _queued_phases(ctx.run_id, seen):
            seen.add(left[0].id)
            request = queue.load_request(left[0].id)
            if request.id not in budgeted:
                _grow(ctx.run_id, ctx.cfg.pass_minutes(request.qa_scale))
            if (done := _phase_pass(ctx, held, request)) is not None:
                walked.append(done)


def _grow(run_id: str, minutes: int) -> None:
    """Moves run `run_id`'s deadline `minutes` later."""
    queue.update(run_id, lambda state: _extend_deadline(state, minutes))


def _walk_round(ctx: Ctx, scale: float, budgeted: set[str], lane_up: bool) -> None:
    """Walks the queued phases on one stack (`_walk_phases`), then, the stack stopped, probes and
    closes each phase it walked. Whatever ends the walk but a cancellation, those phases are still
    probed and closed, with no retry, before it is raised."""
    walked: list[Walked] = []
    ended: BaseException | None = None
    try:
        _walk_phases(ctx, scale, budgeted, walked, lane_up)
    except proc.Cancelled:
        raise
    except (Exception, SystemExit) as exc:
        ended = exc
    for each in walked:
        _probe_phase(ctx, each, ended is None)
    if ended is not None:
        raise ended


def _release_qa(ctx: Ctx) -> None:
    """Walks the QA of every phase of release run `ctx.run_id` on one QA stack, booted once on
    the release's QA lane, one phase after another (one pass per release),
    then, the stack stopped, runs each walked phase's probe and closes it (`_walk_round`).

    Each phase keeps its own run (plan, findings, cycle), never started by the runner
    (`queue.runnable`): a phase whose earlier QA still stands is closed with it, every other one
    is walked here. A phase that walked nothing gets its one retry (`release.retry`) when it
    closes: the retries walk in one more round on a stack booted again on the same lane, after
    their originals are recorded. The release's deadline grows by the lane's minutes before the
    first boot, by a boot for another round and by a pass for each retry. A stack that died
    raises StackFailure, and the phases left are failed with it when the release ends
    (`finalize`). The release's current stage reads `qa` from here on (`_walking_qa`).
    """
    queue.update(ctx.run_id, _walking_qa)
    _await_phases(ctx)
    pending = []
    for kid in _queued_phases(ctx.run_id, set()):
        request = queue.load_request(kid.id)
        if not _settled(kid.id, request, ctx.cfg):
            pending.append(request)
    if not pending:
        return
    scales = [request.qa_scale for request in pending]
    _grow(ctx.run_id, ctx.cfg.passes_minutes(scales))
    admission.wait_for_memory(ctx.run_id, "qa", _limit(ctx, "qa"))
    sandbox.hold_services(ctx.run_id, ctx.cfg.services)
    budgeted = {request.id for request in pending}
    _walk_round(ctx, max(scales), budgeted, False)
    while left := _queued_phases(ctx.run_id, set()):
        _grow(ctx.run_id, config.QA_BOOT_MINUTES_CAP)
        scale = max(queue.load_request(kid.id).qa_scale for kid in left)
        _walk_round(ctx, scale, budgeted, True)


def _walking_qa(state: RunState) -> None:
    """Names `qa` as a release's current stage, after any of its own stages still running: its
    walk of the phases is no stage of its own, so `_begin` never names it."""
    running = [n for n, s in state.stages.items() if s.status == "running"]
    state.stage = ", ".join([*running, "qa"])


def _fail_walk(release_id: str, summary: str) -> None:
    """Records a crash of a release's walk of its phases: a failed `release.QA_WALK` stage on the
    release, which keeps it from READY (`release.integrity`), and the QA of every phase run it
    left unfinished failed with it; those close at once, with no retry."""

    def apply(state: RunState) -> None:
        stamp = now_iso()
        state.stages[release.QA_WALK] = StageState(
            status="failed", started=stamp, ended=stamp, summary=summary
        )

    queue.update(release_id, apply)
    for kid in release.children(release_id):
        if kid.status not in queue.FINISHED:
            _end(kid.id, "qa", "failed", summary, None)
            finalize(kid.id, None, True, False)


def _run_stage(ctx: Ctx, name: str) -> None:
    """Runs one stage, recording a crash of the stage's own machinery as that stage failing.

    A cancellation and an infrastructure failure (qg.proc) pass through; any other error (a setup
    step that exits the process, a missing file) fails the stage with its message, so the lane's
    other stages still run. A release's QA lane walks its phases (`_release_qa`), each failing on
    its own run; a crash of the walk itself fails it on the release (`_fail_walk`).
    """
    try:
        if name == PHASES:
            _release_qa(ctx)
        elif name == "qa":
            _qa_stage(ctx)
        elif name == "battery":
            _battery_stage(ctx)
        else:
            _command_stage(ctx, name)
            if name == "playwright":
                _attribute(ctx)
    except (proc.Cancelled, proc.Infrastructure):
        raise
    except (Exception, SystemExit) as exc:
        summary = f"stage crashed: {exc or repr(exc)}"
        if name == PHASES:
            _fail_walk(ctx.run_id, summary)
        else:
            _end(ctx.run_id, name, "failed", summary, None)


def _await_lane(run_id: str, event: threading.Event) -> None:
    """Blocks until `event` is set; raises Cancelled on a cancelled run or a stopping executor."""
    key = "qa lane"
    while not event.wait(admission.POLL_SECONDS):
        if admission.STOP.is_set() or queue.load(run_id).cancel_requested:
            queue.set_waiting(run_id, key, None)
            raise proc.Cancelled
        queue.set_waiting(run_id, key, "waiting for the tests lane: one stack at a time")
    queue.set_waiting(run_id, key, None)


def _lane(
    ctx: Ctx,
    names: list[str],
    ended: list[BaseException],
    after: threading.Event | None = None,
    done: threading.Event | None = None,
) -> None:
    """Runs a lane's stages in order on its own thread; a cancellation or an infrastructure
    failure stops the lane and is handed to the caller in `ended`.

    A lane given `after` starts once that event is set; a lane given `done` sets it when it ends,
    however it ends.
    """
    try:
        if after is not None:
            _await_lane(ctx.run_id, after)
        for name in names:
            _run_stage(ctx, name)
    except (proc.Cancelled, proc.Infrastructure) as exc:
        ended.append(exc)
    finally:
        if done is not None:
            done.set()


def _run_lanes(ctx: Ctx, lanes: dict[str, list[str]]) -> None:
    """Runs the lanes, each stage in its lane's cgroup, and waits for all of them.

    Static and the tests lane start together; the tests lane runs backend, frontend and
    Playwright one after another, and the QA lane starts when the tests lane has ended, so a run
    never holds the Playwright stack and the QA stack (two app stacks, two browsers) at once. A
    failed stage never stops another lane or another stage of its lane, so one run reports
    everything that is wrong. A cancellation stops the lane scopes, waits for the threads and is
    raised again; an infrastructure failure that ended a lane is raised once every lane ended.
    """
    ended: list[BaseException] = []
    tests_done = threading.Event()
    if "tests" not in lanes:
        tests_done.set()
    threads = [
        threading.Thread(
            target=_lane,
            args=(ctx, names, ended),
            kwargs={
                **({"done": tests_done} if lane == "tests" else {}),
                **({"after": tests_done} if lane == "qa" else {}),
            },
            name=f"lane-{lane}",
        )
        for lane, names in lanes.items()
    ]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            while thread.is_alive():
                thread.join(1)
    except BaseException:
        admission.STOP.set()
        proc.stop_lanes(ctx.run_id)
        for thread in threads:
            thread.join(60)
        raise
    if ended:
        raise next((exc for exc in ended if isinstance(exc, proc.Cancelled)), ended[0])


def adopt_phase(run_id: str, request: Request, cfg: Config, found: tuple[str, StageState]) -> bool:
    """Records phase run `run_id` as passed by the QA of run `found[0]`, with no sandbox.

    Returns whether the QA was adopted; one that cannot be is discarded and nothing is recorded.
    """
    plan = Path(request.plan).read_text(errors="replace") if Path(request.plan).is_file() else ""
    wanted = reuse.fingerprint(cfg, "qa", request.tree, plan=plan, scale=request.qa_scale)
    try:
        reuse.adopt_qa(found[0], run_id)
    except ValueError as exc:
        print(f"qg: QA of run {found[0]} not reused: {exc}", file=sys.stderr)
        reuse.discard_qa(run_id)
        return False
    _end(run_id, "setup", "passed", f"no sandbox: QA reused from run {found[0]}", None)
    held = replace(found[1], summary=f"QA reused from run {found[0]}")
    _end_reused(run_id, "qa", found[0], held, wanted)
    return True


def settle_phase(run_id: str, request: Request, cfg: Config, found: tuple[str, StageState]) -> bool:
    """Finishes a freshly enqueued phase run whose QA stands, so it never waits in the queue; one
    enqueued already ended (its release had ended, see `queue.enqueue`) is left as it is."""
    if queue.load(run_id).status != "queued" or not adopt_phase(run_id, request, cfg, found):
        return False
    queue.update(run_id, lambda state: setattr(state, "started", now_iso()))
    finalize(run_id, None, True)
    return True


def _reuse_phase(run_id: str, request: Request, cfg: Config) -> bool:
    """Ends a phase run at once when its QA on an earlier commit still stands.

    Returns whether the run is complete; a QA that cannot be adopted is discarded and the run
    goes on as if nothing had been found.
    """
    if request.mode != "phase" or not request.reuse:
        return False
    found = reuse.phase_qa(request, cfg, phase_scope.explicit_plan(request.id))
    return found is not None and adopt_phase(run_id, request, cfg, found)


def _walk(run_id: str, request: Request, cfg: Config) -> None:
    """Creates the sandbox, then runs the optional S0 alone and the lanes (QA after the tests).

    A stage an earlier run of the same requested tree and base passed is reused, never run
    again, when `request.reuse` allows it and `reuse` can prove it identical (qg/reuse.py).
    """
    if _reuse_phase(run_id, request, cfg):
        return
    _begin(run_id, "setup")
    box = sandbox.create(request, cfg)
    _end(run_id, "setup", "passed", "; ".join(box.notes), None)
    ctx = Ctx(
        run_id,
        request,
        request,
        cfg,
        box,
        git.change_paths(request.repo, request.base, request.sha),
        request.mode == "nightly",
    )
    names = [name for name in request.stage_set if name != "simplify"]
    lanes = cfg.lane_stages(names)
    if request.mode == "release" and cfg.qa is not None:
        lanes["qa"] = [PHASES]
    if "simplify" in request.stage_set:
        ctx, failed = _simplify(ctx)
        if failed and not ctx.nightly:
            for name in names:
                _skip(run_id, name, "not run: simplify failed")
            lanes = {}
    _run_lanes(ctx, lanes)
    _assert_verified_tree(run_id, ctx.box)
    inplace.verify_unchanged(run_id)


def broken_stage(state: RunState) -> str | None:
    """Returns the first failed stage that fails the run; a nightly's simplify never does, its
    outcome is reported on its own line."""
    return next(
        (
            name
            for name, stage in state.stages.items()
            if stage.status == "failed" and not (state.mode == "nightly" and name == "simplify")
        ),
        None,
    )


def _outcome(state: RunState, exc: BaseException | None) -> tuple[str, str | None]:
    """Returns the final run status and error text for the exception that ended the run, if any.

    An infrastructure failure (qg.proc) ends the run `error` naming its cause, or `failed` when a
    stage had already failed on the code.
    """
    if exc is None:
        if broken_stage(state):
            return "failed", None
        if state.cancel_requested:
            return "cancelled", "cancelled by the operator"
        return "passed", None
    if isinstance(exc, proc.Cancelled):
        if state.cancel_requested:
            return "cancelled", "cancelled by the operator"
        if preempted := preempted_for(state.id):
            return "interrupted", f"preempted for run {preempted}"
        if state.deadline_exceeded:
            return "interrupted", f"run exceeded its deadline ({state.deadline})"
        return "interrupted", "terminated by a signal"
    if isinstance(exc, proc.Infrastructure):
        broken = broken_stage(state)
        return ("failed" if broken else "error"), f"infrastructure, not the code: {exc}"
    if isinstance(exc, inplace.TreeChanged):
        return "failed", str(exc)
    if isinstance(exc, proc.Interrupted):
        return "interrupted", str(exc)
    return "error", str(exc) or repr(exc)


def preempted_for(run_id: str) -> str | None:
    """Returns the verification nightly run `run_id` was stopped for (see `runner`), if any."""
    marker = paths.preempted_file(run_id)
    if not marker.is_file():
        return None
    return marker.read_text().strip() or None


def _newer_in_line(state: RunState, mode: str | None = None) -> bool:
    """Tells whether a newer run of `state`'s line (repo, branch, cycle), of `mode` when given,
    exists: queuing `state` again would supersede it."""
    return any(
        run.id > state.id
        and (run.repo, run.branch, run.cycle) == (state.repo, state.branch, state.cycle)
        and mode in (None, run.mode)
        for run in queue.list_runs()
    )


def _queue_again(state: RunState, request: Request, **changes: object) -> str:
    """Queues `request` again as a new run whose `retest_of` is `state`; returns its id."""
    run_id = paths.new_run_id(state.id)
    plan = paths.plan_file(state.id)
    own = request.plan == str(plan)
    again = replace(
        request,
        id=run_id,
        created=now_iso(),
        retest_of=state.id,
        plan=str(paths.plan_file(run_id)) if own else request.plan,
        **changes,
    )
    queue.enqueue(again, plan.read_text() if plan.is_file() else None)
    return run_id


def requeue(state: RunState, request: Request, exc: BaseException | None) -> str | None:
    """Queues again a nightly run stopped for a verification (see `runner._preempt_nightly`);
    returns its id, None when there is none.

    The new run reuses the stages this one passed and runs the rest, the stage it was stopped in
    included (see `reuse.stage`); it starts once no verification waits. A cancel by the operator
    wins, and a newer nightly run of its line is never superseded by it. Every attempt has the
    run's own deadline.
    """
    preempted = preempted_for(state.id)
    if request.mode != "nightly" or not isinstance(exc, proc.Cancelled):
        return None
    if state.cancel_requested or preempted is None:
        return None
    with queue.locked():
        if _newer_in_line(state, "nightly"):
            return None
        run_id = _queue_again(state, request, reuse=True)
        why = f"queued again: run {state.id} was preempted for run {preempted}"
        queue.set_waiting(run_id, "preempted", why)
    return run_id


def retry(state: RunState, request: Request, status: str, exc: BaseException | None) -> str | None:
    """Queues the one automatic retry of a verification a stack failure ended `error`; returns its
    id, None when there is none.

    Only a first attempt (no `retest_of`) is retried, and only while no newer run of its line
    (repo, branch, cycle) exists: enqueuing would supersede it. The retry asks the same as a
    retest of `state`, so it starts at once and reuses what passed (qg/reuse.py). A phase run
    has its own retry (`release.retry`); an account failure is never retried.
    """
    if status != "error" or not isinstance(exc, proc.StackFailure):
        return None
    if request.mode != "verify" or request.retest_of:
        return None
    with queue.locked():
        if _newer_in_line(state):
            return None
        return _queue_again(state, request)


def _close_unwalked(state: RunState, exc: BaseException | None) -> None:
    """Ends the phase runs a finished release left queued or running: no executor walks them any
    more. A cancelled release cancels them, an infrastructure failure (a stack that died) ends
    them with it, anything else interrupts them naming how the release ended."""
    for kid in release.children(state.id):
        if kid.status not in ("queued", "running"):
            continue
        why: BaseException
        if state.status == "cancelled":
            queue.update(kid.id, lambda held: setattr(held, "cancel_requested", True))
            why = proc.Cancelled()
        elif isinstance(exc, proc.Infrastructure):
            why = exc
        else:
            told = f": {state.error}" if state.error else ""
            why = proc.Interrupted(
                f"release run {state.id} ended {state.status} before walking this phase{told}"
            )
        finalize(kid.id, why, True)


def finalize(run_id: str, exc: BaseException | None, clean: bool, phase_retry: bool = True) -> None:
    """Writes the run's final status, report and cycle page, then the desktop alert of a nightly
    run that is not queued again; `exc` is what ended the run, if any.

    A verification a stack failure ended `error` is queued again once (see `retry`), and a nightly
    run stopped for a verification every time (see `requeue`); its error names the new run.
    A phase run whose QA walked nothing, unless the Claude
    account stopped it or `phase_retry` is off (its release's stack is gone), queues its one
    automatic retry (see `release.retry`) before its release is judged again, so the release
    walks it. A release ends every phase run it left unwalked (see `_close_unwalked`), then gives
    its phase runs its shared stages and rewrites its own report (`release.sync`), so its phases
    table judges each phase as final.
    """
    request = queue.load_request(run_id)
    with queue.locked():
        state = queue.load(run_id)
        status, error = _outcome(state, exc)
        again = retry(state, request, status, exc) or requeue(state, request, exc)
        if again:
            error = f"{error}; queued again as run {again}"
        now = now_iso()
        broken = broken_stage(state)
        for name, stage in state.stages.items():
            if stage.reused_from is None:
                _spent(run_id, name, stage)
            if stage.status == "running":
                stage.status = "cancelled" if status == "cancelled" else "failed"
                stage.ended = now
                stage.summary = error or status
            elif stage.status == "pending":
                stage.status = "skipped"
                stage.summary = f"not run: {broken} failed" if broken else f"not run: run {status}"
        state.status = status
        state.error = error
        state.ended = now
        state.stage = None
        state.slot = None
        state.waiting = {}
        state.torn_down = clean
        queue.save(state)
        loop_context.ensure(state, request)
        report.write(state, request)
        if (
            phase_retry
            and not isinstance(exc, proc.AccountFailure)
            and (retried := release.retry(state, request))
        ):
            print(
                f"qg: phase run {run_id} walked nothing: queued its retry {retried}",
                file=sys.stderr,
            )
    if state.mode == "release":
        _close_unwalked(state, exc)
    for other in release.sync(run_id):
        report.refresh(other)
    topics.refresh(run_id)
    deliver.deliver(run_id)
    if again:
        print(f"qg: run {run_id}: {error}", file=sys.stderr)
    if request.mode == "nightly" and not again:
        tasks = nightly_tasks.write(run_id)
        ended = queue.load(run_id)
        verdict = report.display_verdict(ended)
        nightly.notify(ended, report.load_findings(run_id), verdict, tasks)


def abandon(run_id: str, reason: str) -> None:
    """Finishes a run whose executor is gone: tears its sandbox down and writes its final state."""
    state = queue.load(run_id)
    if state.cancel_requested or preempted_for(run_id):
        exc: BaseException = proc.Cancelled()
    elif state.deadline_exceeded:
        exc = proc.Interrupted(f"run exceeded its deadline ({state.deadline})")
    else:
        exc = proc.Interrupted(reason)
    clean = sandbox.teardown(run_id, state.repo) if state.sandbox_created else True
    finalize(run_id, exc, clean)


def _record_pid(state: RunState) -> None:
    """Stores this executor's pid so the runner can tell whether it is still alive."""
    state.executor_pid = os.getpid()


def execute(run_id: str) -> int:
    """Runs the whole verification of `run_id`; the outcome lands in its state, the exit is 0."""
    queue.update(run_id, _record_pid)
    request = queue.load_request(run_id)
    cfg = config.parse(request.config, f"request of run {run_id}")
    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    stop_peaks = threading.Event()
    watcher = peaks.watch(run_id, stop_peaks)
    try:
        _walk(run_id, request, cfg)
    finally:
        exc = sys.exception()
        stop_peaks.set()
        watcher.join()
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        clean = True
        try:
            if queue.load(run_id).sandbox_created:
                clean = sandbox.teardown(run_id, request.repo)
        finally:
            finalize(run_id, exc, clean)
    return 0
