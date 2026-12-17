"""Command line of qg."""

import argparse
import itertools
import json
import os
import shlex
import shutil
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from qg import (
    admission,
    audit,
    audit_memory,
    backlog,
    chain,
    config,
    cycles,
    deliver,
    deployed,
    doctor,
    dream,
    escapes,
    estimate,
    executor,
    findings,
    gate,
    git,
    grill,
    init,
    inplace,
    lite,
    paths,
    pending,
    phase_scope,
    plan,
    proc,
    prune,
    qa,
    queue,
    rc,
    release,
    report,
    review,
    rules,
    runner,
    sandbox,
    settings,
    setup,
    simplify,
    spec,
    stages,
    topics,
    ui,
    verifier,
    worker,
)
from qg import agent as agents
from qg.queue import Request, RunState
from qg.reuse import phase_qa
from qg.util import ago, atomic_write, die, elapsed, fill, human, now_iso

POLL_SECONDS = 5
EXAMPLE_PORT = 21001
CANCEL_WAIT_SECONDS = 120


def _table(headers: list[str], rows: list[list[str]]) -> str:
    """Formats rows as a plain left-aligned text table."""
    widths = [max([len(h), *(len(row[i]) for row in rows)]) for i, h in enumerate(headers)]
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(lines)


def _plan_path(plan: str | None) -> str:
    """Returns the absolute path of the --plan file, exiting when it does not exist."""
    if not plan:
        return ""
    resolved = Path(plan).expanduser().resolve()
    if not resolved.is_file():
        die(f"--plan {plan!r} is not a file")
    return str(resolved)


def _plan_text(repo: str, sha: str, plan_path: str) -> str:
    """Reads the plan as QA does: the committed copy when inside the repository, else the file."""
    path = Path(plan_path)
    if path.is_relative_to(repo):
        committed = git.show(repo, sha, str(path.relative_to(repo)))
        if committed is not None:
            return committed
    return path.read_text(errors="replace")


def _refuse_unwalkable(plan_text: str, source: str, allow_manual: bool) -> None:
    """Exits when the plan has topics the QA agent cannot walk, unless `allow_manual`."""
    found = [] if allow_manual else plan.unwalkable_topics(plan_text)
    if found:
        listed = "\n".join(f"  - {title}" for title in found)
        die(
            f"{source} has topics the QA agent cannot walk (manual, operator or real account); "
            "they would end the run NOT READY. Rewrite them as walkable (a marker word in a title "
            "or a bold span counts, even in a walkable topic) or pass "
            f"--allow-manual:\n{listed}"
        )


def _eta(ahead: int, hold: int = 0) -> str:
    """Estimates the end of a run with `ahead` queued runs in front that cannot start for `hold`
    seconds, from the last five runs."""
    runs = queue.list_runs()
    finished = [r for r in runs if r.status in ("passed", "failed")][-5:]
    durations = [d for d in (elapsed(r.started, r.ended) for r in finished) if d]
    if not durations:
        return "unknown (no finished runs yet)"
    mean = sum(durations) / len(durations)
    running = [r for r in runs if r.status == "running"]
    left = sum(max(mean - (elapsed(r.started, None) or 0), 0) for r in running)
    total = human(max(left + ahead * mean, hold) + mean)
    return f"about {total} (mean of the last {len(durations)} runs: {human(mean)})"


def _example_sandbox(repo: str, sha: str, cfg: config.Config) -> sandbox.Sandbox:
    """Builds a sandbox of example values so a dry run can show filled commands."""
    example = "<run-id>"
    return sandbox.Sandbox(
        run_id=example,
        repo=repo,
        sha=sha,
        src=paths.src_dir(example),
        run_dir=paths.run_dir(example),
        venv=paths.VENVS / "<uv.lock hash>" if cfg.deps.python_sync else None,
        db=cfg.postgres.db if cfg.postgres else None,
        ports=dict(
            zip(
                sandbox.port_names(1, sandbox.container_port_keys(cfg)),
                itertools.count(EXAMPLE_PORT),
            )
        ),
    )


def _print_qa_plan(box: sandbox.Sandbox, cfg: config.Config) -> None:
    """Prints how S5 would boot the stack and run the QA agent, with example values."""
    q = cfg.qa
    assert q is not None
    limits = f"agent {q.time_limit_minutes} min, {q.max_turns} turns, ${q.max_cost_usd:g} cap"
    print(f"\nqa (stage timeout {cfg.timeouts['qa']} min, grown with the plan; {limits})")
    marker = f"{q.ready_marker} and " if q.ready_marker else ""
    print(f"  boot (ready when {marker}{fill(q.ready_url, box.values)} answers, 10 min):")
    print(f"    {fill(q.boot, box.values)}")
    keys = ", ".join(q.secrets_keys) or "none"
    print(f"  secrets read from {q.secrets_env_file or 'nothing'}: {keys}")
    print(f"  app {fill(q.app_url, box.values)}   api {fill(q.api_url, box.values)}")
    print(f"  widths {', '.join(map(str, qa.WIDTHS))}")
    qa_dir = box.run_dir / "qa"
    print("  mcp config (qa/mcp.json):")
    origins = qa.allowed_origins(q, box.values)
    mcp = qa.mcp_config(box.run_dir / "evidence", "npx", origins)
    for line in json.dumps(mcp, indent=2).splitlines():
        print(f"    {line}")
    prompt = "<qg/qa_prompt.md with app, api and turn cap filled>"
    command = qa.claude_command(
        Path("claude"), prompt, qa_dir / "mcp.json", q.max_turns, q.max_cost_usd
    )
    print(f"  agent (cwd {qa_dir}, SIGTERM then SIGKILL after 30 s):")
    print(f"    {shlex.join(command)}")
    print("  oracles: tracebacks, ERROR lines and HTTP 5xx in qa-stack.log during the agent run")


def _print_audit_plan(box: sandbox.Sandbox, cfg: config.Config) -> None:
    """Prints how the audit stage would run its /simplify agent and what it does with the
    result."""
    s = cfg.simplify
    limits = f"simplify {s.time_limit_minutes} min, {s.max_turns} turns, ${s.max_cost_usd:g} cap"
    print(f"\naudit (stage timeout {cfg.stage_minutes('audit')} min; {limits})")
    print("  runs only with a base; without one the stage is skipped and the run cannot be READY")
    print(f"  diff {box.sha[:12]} against the base is written to {box.run_dir}/simplify/diff.patch")
    prompt = "<qg/simplify_prompt.md with the base, sha, diffstat and files filled>"
    command = agents.claude_command(
        Path("claude"),
        prompt,
        s.max_turns,
        s.max_cost_usd,
        box.run_dir / "simplify",
        simplify.TOOLS,
    )
    print(f"  agent (cwd {box.src}, jailed like S5, no shell, no browser):")
    print(f"    {shlex.join(command)}")
    print("  no changes: the stage passes with 'nothing to simplify', sha and tree unchanged")
    print(
        f"  changes: one commit 'simplify: ...' on top of the sha, "
        f"created as {git.SIMPLIFIED_PREFIX}<run-id>"
    )
    print("  every later stage then runs on that commit; qg check passes only after a fast-forward")


def _print_stage_plan(
    name: str,
    box: sandbox.Sandbox,
    cfg: config.Config,
    repo: str,
    sha: str,
    changed: list[str],
    nightly: bool,
) -> None:
    """Prints the commands of one stage with example values, and the specs S4 would run."""
    if name == "qa":
        _print_qa_plan(box.for_qa(), cfg)
        return
    if name == "audit":
        _print_audit_plan(box, cfg)
        return
    print(f"\n{name} (timeout {cfg.timeouts[name]} min)")
    if name == "battery" and cfg.battery is not None:
        if nightly:
            print(f"  nightly: the whole battery, {cfg.battery.reruns} reruns of what fails")
        else:
            touched = stages.battery_paths(cfg.battery, changed)
            print(f"  agent paths changed ({len(touched)}): {' '.join(touched) or 'none, skipped'}")
        print(f"  1. {fill(cfg.battery.run, box.values)}")
        return
    specs = ""
    if name == "playwright":
        selection = stages.select_specs(
            cfg, repo, sha, changed, lambda spec: git.exists_in_tree(repo, sha, spec)
        )
        specs = " ".join(selection.specs)
        print(f"  specs ({len(selection.specs)}): {specs or 'none'}")
        for flow in selection.flows:
            print(f"  flow: {flow}")
        if not selection.specs:
            print("  no specs: the stage would be skipped")
    templates = (cfg.playwright.run,) if name == "playwright" else cfg.commands(name)
    chosen = stages.select_tests(
        cfg, name, changed, lambda path: git.exists_in_tree(repo, sha, path), nightly
    )
    if chosen is not None:
        print(f"  affected: {'; '.join(chosen.specs) or 'nothing selected'}")
        for note in chosen.notes:
            print(f"  note: {note}")
        templates = (*templates, *chosen.commands)
    for index, template in enumerate(templates, start=1):
        print(f"  {index}. {fill(template, {**box.values, 'specs': specs})}")


def _print_plan(
    *,
    repo: str,
    branch: str,
    sha: str,
    tree: str,
    feature: str,
    cycle: str,
    env: str,
    stage_set: list[str],
    cfg: config.Config,
    base: str,
    base_source: str,
    plan_text: str | None,
    changed: list[str],
    found: estimate.Estimate,
    nightly: bool,
) -> None:
    """Prints what a verification would do with example values; creates nothing."""
    box = _example_sandbox(repo, sha, cfg)
    known = cycles.load(cycle) if cycles.exists(cycle) else None
    print("dry run: nothing is queued and nothing is created")
    print(f"repo      {repo}")
    print(f"branch    {branch}")
    print(f"commit    {sha} (tree {tree})")
    print(f"env       {env}: {', '.join(stage_set)}")
    if base:
        print(f"base      {base} ({base_source})")
    else:
        print(
            "base      none: the generated plan is skipped; "
            "prod refuses to run without a base or a plan"
        )
    print(f"feature   {feature}")
    print(f"cycle     {cycle} ({f'existing, {len(known.runs)} run(s) so far' if known else 'new'})")
    for line in estimate.describe(found, stage_set):
        print(line)
    if nightly and "audit" in stage_set:
        print("audit     first; the battery runs on whatever it ends as, never skipped by it")
    print("graph     setup, then at the same time:")
    for lane, names in cfg.lane_stages(stage_set).items():
        print(f"            {lane}: {' -> '.join(names)}")
    limits = ", ".join(f"{k} {c}/{m}" for k, (c, m) in cfg.resources.lanes.items())
    executor_limit = f"{cfg.resources.cpu_quota}/{cfg.resources.memory_max}"
    print(f"limits    executor {executor_limit}; cgroups {limits}")
    print("timeouts  " + ", ".join(f"{k} {v} min" for k, v in cfg.timeouts.items()))
    if plan_text is not None:
        print("\nplan (written to runs/<run-id>/plan.md and handed to the S5 charter)")
        for line in plan_text.splitlines():
            print(f"  {line}")
    print("\nexample placeholder values")
    for name, value in box.values.items():
        print(f"  {{{name}}} = {value}")
    print("\nsetup")
    print(f"  git worktree add --detach {box.src} {sha}")
    if cfg.deps.python_sync is not None:
        print(f"  python  {fill(cfg.deps.python_sync, box.values)}")
    for package in cfg.deps.node_packages:
        copy = f"<temporary copy of {package}>"
        print(f"  node    {package}: {fill(cfg.deps.node_install, {**box.values, 'pkg': copy})}")
    for command in cfg.deps.setup:
        print(f"  setup   {fill(command, box.values)}")
    qa = box.for_qa()
    if cfg.postgres is not None:
        print(f"  {shlex.join(sandbox.postgres_argv(box, cfg))}")
        print(f"    (the QA lane starts its own, {qa.pg_container}, while tests run)")
    for container in cfg.containers:
        print(f"  {shlex.join(sandbox.container_argv(box, container))}")
        print(f"    (the QA lane starts its own, {qa.container_name(container.name)})")
    for name in stage_set:
        _print_stage_plan(name, box, cfg, repo, sha, changed, nightly)
    if cfg.teardown:
        print("\nteardown (after the stacks stop, before the Postgres container is removed)")
        for index, template in enumerate(cfg.teardown, start=1):
            print(f"  {index}. {fill(template, box.values)}")


def _qa_scale(cfg: config.Config, plan_text: str | None) -> float:
    """Returns the QA budget scale of a plan; 1 when the configuration has no QA stage."""
    return plan.scale(plan_text or "", cfg.qa.time_limit_minutes) if cfg.qa else 1.0


def _resolve_base(repo: str, env: str, base_arg: str | None, sha: str) -> tuple[str, str]:
    """Returns the base sha and its source: --base, else the last-deploy record, else none.

    A `--base` must be an ancestor of the commit and may not be newer than the last deploy to
    `env` (when that deploy is in the commit's history): a newer base shrinks the plan and the
    tests the change is judged by.
    """
    known = deployed.get(repo, env)
    if base_arg:
        base = git.resolve_commit(repo, base_arg)
        if not git.is_ancestor(repo, base, sha):
            die(f"--base {base[:12]} is not an ancestor of {sha[:12]}")
        last = git.resolve_commit(repo, known["sha"]) if known else ""
        if last and git.is_ancestor(repo, last, sha) and not git.is_ancestor(repo, base, last):
            die(f"--base {base[:12]} is newer than the last deploy to {env} ({last[:12]})")
        return base, "--base"
    if known:
        last = git.resolve_commit(repo, known["sha"])
        if not git.is_ancestor(repo, last, sha):
            return git.merge_base(
                repo, last, sha
            ), f"the merge base of the last deploy to {env} ({known['at']})"
        return last, f"the last deploy to {env} ({known['at']})"
    return "", ""


def _submit(
    *,
    repo: str,
    sha: str,
    branch: str,
    feature: str,
    plan_path: str,
    env: str,
    qa: bool,
    force: bool,
    dry_run: bool,
    retest_of: str | None,
    base_arg: str | None = None,
    reuse: bool = True,
    plan_override: str | None = None,
    audit_stage: bool = False,
    nightly: bool = False,
    reopen: str | None = None,
    prd: str = "",
    phase: str = "",
    given_cycle: str | None = None,
    run_mode: str = "",
    release: str = "",
    phases: list[str] | None = None,
    only_stages: list[str] | None = None,
    skip_stages: list[str] | None = None,
    out: list[str] | None = None,
    stress: int = 1,
    worktree: str = "",
    allow_manual: bool = False,
    scenarios: list[str] | None = None,
    repeat: int = 1,
) -> int:
    """Resolves a verification, then prints its plan, reports it already holds, or queues it.

    `nightly` queues the audit and the battery of the commit (no suite, no QA): it never counts
    for a deploy, never supersedes a verification and is cancelled when one waits. A release
    run (`run_mode` release) has the shared stages and lists its `phases`; a phase run
    (`run_mode` phase, `only_stages` ["qa"]) is the QA of one phase of release `release`. An
    on-demand battery run (`run_mode` battery) runs only the battery stage on `scenarios`,
    `repeat` times, with no base and no plan, and never counts for a deploy. The id of the
    queued run is appended to `out`.
    """
    feature = " ".join(feature.split())
    if not feature:
        die("--feature must name the feature being verified")
    tree = git.tree_of(repo, sha)
    cycle_id, prd, phase = _resolve_cycle(repo, branch, feature, prd, phase, given_cycle)
    on_demand = nightly or run_mode == "battery"
    if not on_demand:
        _guard_closed(cycle_id, feature, reopen, dry_run)
    loaded = config.load(repo, sha)
    raw, cfg = loaded.raw, loaded.config
    policy = cfg.policy(env)
    stage_set = list(cfg.nightly_stage_set() if nightly else cfg.stage_set(env, qa, audit_stage))
    if only_stages is not None:
        stage_set = [name for name in stage_set if name in only_stages]
    if skip_stages:
        unknown = sorted(set(skip_stages) - set(stage_set))
        if unknown:
            die(f"--skip {', '.join(unknown)}: not a stage of this run ({', '.join(stage_set)})")
        stage_set = [name for name in stage_set if name not in skip_stages]
        if not stage_set:
            die(f"--skip {', '.join(skip_stages)}: no stage left to run")
    if run_mode == "battery":
        stage_set = ["battery"]
    if on_demand:
        stage_set = [name for name in stage_set if name != "qa"]
        base, plan_path = base_arg or "", ""
        base_source = f"the nightly audit since {base[:12]}" if base else ""
    else:
        base, base_source = _resolve_base(repo, env, base_arg, sha)
    if not nightly and env == "prod" and not base and not plan_path and "qa" in stage_set:
        die(
            f"prod has no last-deploy record for {repo}: pass --base <sha> or --plan PATH "
            "(qg never runs prod with an empty plan)"
        )
    explicit = _plan_text(repo, sha, plan_path) if plan_path else None
    if explicit is not None:
        _refuse_unwalkable(explicit, f"plan {plan_path}", allow_manual)
    plan_text = plan_override
    if plan_text is None:
        plan_text = plan.generate(cfg, repo, base, sha, explicit, base_source) if base else explicit
    covering = None if force or on_demand else report.covering_run(repo, tree, stage_set, policy)
    chains = not (on_demand or run_mode == "phase" or force or not reuse)
    link = chain.previous_link(repo, branch, sha) if chains else None
    link_sha = chain.asked_sha(link) if link else ""
    changed = chain.delta(repo, link_sha, sha) if link else git.change_paths(repo, base, sha)
    found = estimate.estimate(cfg, stage_set, _qa_scale(cfg, plan_text), queue.list_runs())
    if dry_run:
        _print_plan(
            repo=repo,
            branch=branch,
            sha=sha,
            tree=tree,
            feature=feature,
            cycle=cycle_id,
            env=env,
            stage_set=stage_set,
            cfg=cfg,
            base=base,
            base_source=base_source,
            plan_text=plan_text,
            changed=changed,
            found=found,
            nightly=nightly,
        )
        print(f"config    {loaded.ref} @ {loaded.ref_sha[:12]} (config ref)")
        if loaded.branch_differs:
            print(f"note: {config.VERIFY_PATH} changed in this branch: not used")
        if covering:
            print(f"\nnote: run {covering.id} already passed these stages for this tree")
        if link:
            print(f"chain     after run {link.id} @ {link_sha[:12]}: runs only what is pending")
        return 0
    if covering:
        stages_text = ", ".join(stage_set)
        print(f"already verified: run {covering.id} passed {stages_text} on tree {tree[:12]}")
        print(f"report: {paths.report_md(covering.id)}")
        return 0
    if "playwright" in stage_set:
        stages.select_specs(
            cfg, repo, sha, changed, lambda spec: git.exists_in_tree(repo, sha, spec)
        )
    run_id = paths.new_run_id(release)
    request = Request(
        id=run_id,
        repo=repo,
        branch=branch,
        sha=sha,
        tree=tree,
        feature=feature,
        plan=str(paths.plan_file(run_id)) if base else plan_path,
        env=env,
        qa="qa" in stage_set,
        retest_of=retest_of,
        stage_set=stage_set,
        config=raw,
        cycle=cycle_id,
        prd=prd,
        phase=phase,
        created=now_iso(),
        config_ref=loaded.ref,
        config_sha=loaded.ref_sha,
        config_branch_differs=loaded.branch_differs,
        base=base,
        qa_scale=_qa_scale(cfg, plan_text),
        explicit_plan=plan_path,
        reuse=reuse,
        mode=run_mode or ("nightly" if nightly else "verify"),
        release=release,
        phases=list(phases or []),
        stress=stress,
        worktree=worktree,
        scenarios=list(scenarios or []),
        repeat=repeat,
        chain_of=link.id if link else "",
        chain_sha=link_sha,
    )
    with queue.locked():
        state, superseded = queue.enqueue(
            request, plan_text if base else phase_scope.snapshot(explicit) if explicit else None
        )
        carried = None
        if run_mode == "phase" and reuse and "qa" in stage_set:
            carried = phase_qa(request, cfg, (explicit or "").strip())
        if carried and executor.settle_phase(run_id, request, cfg, carried):
            print(f"run {run_id}: QA reused from run {carried[0]}; not queued")
            if out is not None:
                out.append(run_id)
            return 0
    if out is not None:
        out.append(run_id)
    if run_mode != "phase" and (asker := deliver.requester_from_env(dict(os.environ))):
        deliver.remember(run_id, [asker])
    ahead, running = queue.position(state)
    print(f"queued run {state.id}")
    print(f"  repo      {repo}")
    print(f"  branch    {branch}   commit {sha[:12]}   env {env}")
    print(f"  stages    {', '.join(stage_set)}")
    print(f"  base      {f'{base} ({base_source})' if base else 'none: no audit, no plan'}")
    if link:
        print(f"  chain     after run {link.id} @ {link_sha[:12]}: runs only what is pending")
    print(f"  config    {loaded.ref} @ {loaded.ref_sha[:12]}")
    if loaded.branch_differs:
        print(f"  note      {config.VERIFY_PATH} changed in this branch: not used")
    print(f"  cycle     {state.cycle}  (run {len(cycles.load(state.cycle).runs)} of this feature)")
    print(f"  position  {ahead + 1} in the queue ({ahead} ahead, {running} running)")
    for line in estimate.describe(found, stage_set):
        print(f"  {line}")
    print(f"  eta       {_eta(ahead)}")
    for old in superseded:
        if queue.load(old).status == "superseded":
            print(f"  superseded queued run {old}")
        else:
            print(f"  superseded run {old}, which had just started: the runner stops it")
    if not paths.is_enabled():
        print("  note      paused: the operator has not activated qg (qg enable); the run waits")
    print(f"follow it with: qg wait {state.id}")
    return 0


def _resolve_cycle(
    repo: str,
    branch: str,
    feature: str,
    prd: str,
    phase: str,
    given: str | None,
) -> tuple[str, str, str]:
    """Returns the cycle id, PRD and phase a run belongs to.

    A phase cycle is a PRD phase of a repository, never a branch or a feature text. A run
    without --prd and --phase (a run between phase closes, or the nightly) joins the cycle of its
    feature name, opening it when there is none.
    """
    if given is not None:
        held = cycles.load(given)
        return held.id, held.prd, held.phase
    if bool(prd) != bool(phase):
        die("--prd and --phase go together")
    if prd:
        return cycles.identify_phase(repo, prd, phase), prd, phase
    legacy = cycles.identify(repo, branch, feature)
    if cycles.exists(legacy):
        held = cycles.load(legacy)
        return held.id, held.prd, held.phase
    return legacy, "", ""


def _guard_closed(ident: str, feature: str, reopen: str | None, dry: bool) -> None:
    """Refuses a verification of a feature whose cycle was closed by a deploy, unless reopened.

    A closed cycle is a finished phase: more work is a new phase under a new --feature name.
    --reopen "<reason>" is only for a deploy that was rolled back, and it is recorded.
    """
    if not cycles.exists(ident):
        return
    known = cycles.load(ident)
    if known.closed_at is None:
        if reopen:
            die(f"cycle {ident} is not closed; --reopen applies only to a closed cycle")
        return
    if not reopen:
        die(
            f"cycle {ident} was closed when {known.closed_sha[:12]} was deployed to "
            f"{known.closed_env}. Open a new phase with a new --feature name "
            f'(for example "{feature.split(" · ")[0]}.1 · ..."); if the deploy was rolled back, '
            'pass --reopen "<reason>"'
        )
    if not dry:
        cycles.reopen(ident, reopen)


def _phase_plans(plan_dir: str, phases: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Returns the plan file of every phase: the file of `plan_dir` named like `F01-P1`."""
    root = Path(plan_dir).expanduser().resolve()
    if not root.is_dir():
        die(f"--plan-dir {plan_dir!r} is not a directory")
    found: dict[tuple[str, str], str] = {}
    for prd, phase in phases:
        wanted = f"{prd}-{phase}".casefold()
        matches = [f for f in sorted(root.iterdir()) if f.is_file() and f.stem.casefold() == wanted]
        if not matches:
            die(f"--plan-dir {plan_dir!r} has no plan named {prd}-{phase}, e.g. {prd}-{phase}.md")
        found[(prd, phase)] = str(matches[0])
    return found


def _stress(text: str) -> int:
    """Parses --stress: a whole number of passes from 1 to 20."""
    if not text.isdigit() or not 1 <= int(text) <= 20:
        raise argparse.ArgumentTypeError("expected a number of passes from 1 to 20")
    return int(text)


def _phase_titles(repo: str, phases: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Returns the feature title of each phase; exits when the cycle of a phase was closed."""
    titles = {}
    for prd, phase in phases:
        closed = rc.closed_cycle(repo, prd, phase)
        if closed is not None:
            die(
                f"cycle {closed} ({prd} {phase}) was closed by a deploy; a release cannot reopen it"
            )
        ident = cycles.identify_phase(repo, prd, phase)
        known = cycles.load(ident) if cycles.exists(ident) else None
        titles[(prd, phase)] = known.feature if known else f"{prd} {phase}"
    return titles


def _asked_plans(args: argparse.Namespace) -> dict[tuple[str, str], str]:
    """Returns the plan of every phase `--phases` names for a release; an empty `--phases` names
    none (an RC of only no-qa items). Exits when --phases or --plan-dir is missing, a phase is
    malformed, named twice or has no plan."""
    if args.phases is None or not args.plan_dir:
        die(
            '--release needs --phases F01:P1,F02:P1,... ("" for none) and --plan-dir '
            "<directory of plans>"
        )
    try:
        phases = [release.split_phase(text) for text in args.phases.split(",") if text]
    except ValueError as exc:
        die(str(exc))
    if len(set(phases)) != len(phases):
        die("--phases names a phase twice")
    return _phase_plans(args.plan_dir, phases)


def cmd_release(args: argparse.Namespace, out: list[str] | None = None) -> int:
    """Queues a release: one run for the shared stages and one QA run per phase, which the release
    run walks on its own QA stack; the release run's id is appended to `out` when given."""
    plans = _asked_plans(args)
    _guard_qa(args.repo, args.ref, "qg verify --release")
    return _queue_release_runs(
        repo=git.canonical_repo(args.repo),
        sha=git.resolve_commit(args.repo, args.ref),
        branch=git.branch_of(args.repo, args.ref),
        env=args.env,
        plans=plans,
        feature=args.feature,
        base=args.base,
        reuse=not args.force,
        stress=args.stress,
        dry_run=args.dry_run,
        allow_manual=args.allow_manual,
        out=out,
    )


def _queue_release_runs(
    *,
    repo: str,
    sha: str,
    branch: str,
    env: str,
    plans: dict[tuple[str, str], str],
    feature: str,
    base: str | None,
    reuse: bool,
    stress: int,
    dry_run: bool,
    allow_manual: bool,
    retest_of: str | None = None,
    shared_reuse: bool | None = None,
    cycle: str | None = None,
    out: list[str] | None = None,
) -> int:
    """Queues the release run of `sha` (shared stages) and one QA run per phase of `plans`, the
    phase -> plan path map; a phase that cannot be queued cancels them all. `shared_reuse`
    (default `reuse`) decides reuse of the shared stages; a phase run reuses with `reuse`. A
    retest or resume gives the `cycle` of the release it repeats."""
    phases = list(plans)
    for path in plans.values():
        _refuse_unwalkable(_plan_text(repo, sha, path), f"plan {path}", allow_manual)
    titles = _phase_titles(repo, phases)
    names = [f"{prd}:{phase}" for prd, phase in phases]
    common = dict(
        repo=repo,
        sha=sha,
        branch=branch,
        env=env,
        force=True,
        dry_run=dry_run,
        base_arg=base,
        allow_manual=allow_manual,
    )
    queued: list[str] = []
    _submit(
        **common,
        retest_of=retest_of,
        feature=feature or f"Release {sha[:12]}" + (f": {', '.join(names)}" if names else ""),
        plan_path="",
        qa=False,
        reuse=(reuse if shared_reuse is None else shared_reuse) and stress == 1,
        stress=stress,
        prd=cycles.RELEASE_PRD,
        phase=sha[:12],
        run_mode="release",
        phases=names,
        given_cycle=cycle,
        out=queued,
    )
    if dry_run:
        for prd, phase in phases:
            print(f"phase {prd}·{phase}: QA run with plan {plans[(prd, phase)]}")
        return 0
    kids: list[str] = []
    try:
        for prd, phase in phases:
            print(f"phase {prd}·{phase}:")
            before = len(kids)
            _submit(
                **common,
                retest_of=None,
                feature=titles[(prd, phase)],
                plan_path=plans[(prd, phase)],
                qa=True,
                reuse=reuse,
                prd=prd,
                phase=phase,
                run_mode="phase",
                release=queued[0],
                only_stages=["qa"],
                out=kids,
            )
            if len(kids) == before:
                die(f"phase {prd}·{phase} was not queued")
    except BaseException:
        print(f"a phase could not be queued: cancelling release {queued[0]}", file=sys.stderr)
        for run_id in [*kids, queued[0]]:
            _cancel(run_id)
        raise
    print(f"release run {queued[0]}: follow it with: qg wait {queued[0]}")
    if out is not None:
        out.append(queued[0])
    return 0


def release_origin(run: RunState) -> RunState | None:
    """Returns the release run `run` stands for: itself when it is one, else the release a
    retest of it once was (an older retest was queued as a plain run of the release's cycle);
    None for a run that is no release."""
    current = run
    while True:
        asked = queue.load_request(current.id)
        if asked.mode == "release":
            return current
        if asked.prd != cycles.RELEASE_PRD or not current.retest_of:
            return None
        current = queue.load(current.retest_of)


def release_plans(origin: RunState) -> dict[tuple[str, str], str]:
    """Returns the plan path of every phase of release run `origin`, from its phase runs, in the
    order the release named them; exits when a phase has no run to take its plan from."""
    asked = queue.load_request(origin.id)
    held = {
        (kid.prd, kid.phase): kid.explicit_plan
        for kid in (
            queue.load_request(run.id)
            for run in queue.list_runs()
            if run.release == origin.id and run.mode == "phase"
        )
    }
    plans: dict[tuple[str, str], str] = {}
    for text in asked.phases:
        key = release.split_phase(text)
        if not held.get(key):
            die(f"release {origin.id}: phase {text} has no phase run holding its plan")
        plans[key] = held[key]
    return plans


def _start_pending_releases() -> None:
    """Starts, for each repo and branch whose release requests wait while nothing of the repo is
    in flight, one release for all of them on the tip of the requested branch (the protected one
    or a release branch) at this moment, through `cmd_release`. A release that cannot be queued
    fails its tickets with the reason."""
    with queue.locked():
        for batch in pending.batches():
            if _in_flight(batch.repo) is not None:
                continue
            args = argparse.Namespace(
                repo=batch.repo,
                ref=batch.ref,
                phases=",".join(batch.phases),
                plan_dir=str(pending.materialise(batch)),
                env=batch.env,
                base=batch.base,
                allow_manual=batch.allow_manual,
                force=batch.force,
                stress=batch.stress,
                feature=batch.feature,
                dry_run=False,
            )
            started: list[str] = []
            try:
                cmd_release(args, started)
            except SystemExit as exc:
                pending.fail(batch, str(exc.code))
                continue
            except Exception as exc:
                pending.fail(batch, repr(exc))
                continue
            pending.claim(batch, started[0])
            deliver.remember(
                started[0],
                [r for t in batch.tickets for r in deliver.held(deliver.ticket_file(t.id))],
            )


def _rc_tip_to_verify(repo: str, runs: list[RunState]) -> tuple[str, str] | None:
    """Returns the open RC branch of `repo` and its tip when no verify or release run was asked
    for that tip or for an ancestor it changes only releases/ from (qg rc's own bookkeeping
    commits), and no run of `repo` is running; None otherwise (no checkout, no open RC). A phase
    run (`_qa_rc_phase`) runs no test stage, so it never stands for the batch verify."""
    if not (Path(repo).is_absolute() and Path(repo).is_dir()):
        return None
    branch = rc.open_branch(Path(repo))
    if branch is None:
        return None
    own = [run for run in runs if run.repo == repo and run.mode not in queue.ON_DEMAND]
    if any(run.status == "running" for run in own):
        return None
    tip = git.resolve_commit(repo, branch)
    asked = {chain.asked_sha(run) for run in own if run.branch == branch and run.mode != "phase"}
    if tip in asked or any(not rc._code_moved(repo, sha, tip) for sha in asked if sha):
        return None
    return branch, tip


def _verify_rc_tip(repo: str, runs: list[RunState], tried: dict[tuple[str, str], str]) -> None:
    """Queues the batch verify `qg verify --no-qa` of the open RC tip of `repo` would queue, when
    that tip has none (see `_rc_tip_to_verify`) and was not submitted before (`tried`)."""
    due = _rc_tip_to_verify(repo, runs)
    if due is None or tried.get((repo, due[0])) == due[1]:
        return
    branch, tip = due
    tried[(repo, branch)] = tip
    _submit(
        repo=repo,
        sha=tip,
        branch=branch,
        feature=f"auto: batch verify of {branch}",
        plan_path="",
        env="prod",
        qa=False,
        force=False,
        dry_run=False,
        retest_of=None,
        reuse=True,
        worktree="",
    )


def _qa_rc_phase(repo: str, runs: list[RunState], tried: dict[tuple[str, str], str]) -> None:
    """Queues the QA of one phase alone on the open RC tip of `repo`, once every branch of its
    item is in that tip and no run walked the phase on a commit holding them
    (`rc.phase_qa_due`, one phase run of the repo at a time): a phase run with the item's plan,
    the RC's verify base and env prod, as the release's phase run would have, so the release
    reuses the walk while the phase is untouched. `tried` holds the tip last submitted per repo,
    branch and phase: a tip refused or failed is not submitted again until it moves."""
    if not (Path(repo).is_absolute() and Path(repo).is_dir()):
        return
    branch = rc.open_branch(Path(repo))
    if branch is None:
        return
    tip = git.resolve_commit(repo, branch)
    item = rc.phase_qa_due(repo, branch, tip, runs)
    if item is None or item.phase is None:
        return
    key = (repo, f"{branch} {item.phase}")
    if tried.get(key) == tip:
        return
    tried[key] = tip
    prd, phase = release.split_phase(item.phase)
    base, plan_file = rc.phase_qa_request(repo, branch, tip, item)
    _submit(
        repo=repo,
        sha=tip,
        branch=branch,
        feature=_phase_titles(repo, [(prd, phase)])[(prd, phase)],
        plan_path=str(plan_file),
        env="prod",
        qa=True,
        force=True,
        dry_run=False,
        retest_of=None,
        base_arg=base,
        reuse=False,
        prd=prd,
        phase=phase,
        run_mode="phase",
        only_stages=["qa"],
    )


def _verify_rc_tips(tried: dict[tuple[str, str], str]) -> None:
    """Queues a batch verify of the open RC tip of every repository with past runs (see
    `_verify_rc_tip`), under one feature per RC branch so a newer tip supersedes a queued older
    one, then the QA of a phase whose item landed there and was never walked (`_qa_rc_phase`).
    `tried` holds the tip last submitted per repo and branch (and phase): a tip refused, covered
    or failed is not submitted again until it moves. A repository that fails is reported and
    the others go on."""
    with queue.locked():
        runs = queue.list_runs()
        for repo in sorted({run.repo for run in runs}):
            try:
                _verify_rc_tip(repo, runs, tried)
            except (Exception, SystemExit):
                print(f"qg runner: no batch verify of the open RC of {repo}", file=sys.stderr)
                traceback.print_exc()
            try:
                _qa_rc_phase(repo, runs, tried)
            except (Exception, SystemExit):
                print(f"qg runner: no phase QA on the open RC of {repo}", file=sys.stderr)
                traceback.print_exc()


QA_ONLY_AT_CLOSE = (
    "QA left out: the QA pass runs only when a phase is closed (--prd <id> --phase <id>) or at "
    "release (--release); this run checks the other stages"
)


def _batch_only(repo: str, ref: str) -> bool:
    """Tells whether the protected verify.json of `repo` sets `verify.batch_only`."""
    return config.load(repo, git.resolve_commit(repo, ref)).config.batch_only


def _in_flight(repo: str) -> RunState | None:
    """Returns the oldest verify, phase or release run of `repo` still queued or running."""
    return next(
        (
            run
            for run in queue.list_runs()
            if run.repo == repo
            and run.mode not in queue.ON_DEMAND
            and run.status not in queue.FINISHED
        ),
        None,
    )


def _release_branch(repo: str, ref: str, sha: str, patterns: tuple[str, ...]) -> str | None:
    """Returns the local branch `ref` names when it matches one of the `patterns` globs and
    `sha` is its tip, else None."""
    branch = git.branch_of(repo, ref)
    if branch == "detached" or not gate.matches(branch, patterns):
        return None
    return branch if git.tip_of_branch(repo, branch) == sha else None


def _guard_qa(repo: str, ref: str, command: str) -> None:
    """Refuses, when the protected verify.json names `verify.release_branches`, a run with QA (a
    release or a phase close) of `ref` unless `ref` is the tip of a matching branch; the refusal
    goes to gate.log."""
    sha = git.resolve_commit(repo, ref)
    patterns = config.load(repo, sha).config.release_branches
    if not patterns or _release_branch(repo, ref, sha, patterns) is not None:
        return
    canonical = git.canonical_repo(repo)
    open_rc = rc.open_branch(Path(canonical))
    batch_on = f"{open_rc}'s tip" if open_rc else "the protected branch"
    gate.refuse(
        canonical,
        command,
        ref,
        f"{canonical} runs QA only on the tip of a release branch "
        f"({', '.join(patterns)}): {ref} ({sha[:12]}) is not one. {gate.ASK_FOR_RC}. "
        f"A --no-qa batch run stays allowed on {batch_on}",
    )


def _guard_batch(repo: str, ref: str, dry_run: bool, release_request: bool) -> bool:
    """Refuses, when the protected verify.json sets `verify.batch_only`, a `ref` that is neither
    the tip of the protected branch nor the tip of a `verify.release_branches` branch (naming the
    open RC's `rc/vNNN` as the batch's branch in a release repo that has one), and (unless
    `dry_run`) a new run while a verify run of `repo` is queued or running. A release request in
    that case is not refused: returns True when it must wait (a run is in flight or release
    requests already wait), False when it may start now."""
    sha = git.resolve_commit(repo, ref)
    loaded = config.load(repo, sha)
    if not loaded.config.batch_only:
        return False
    repo = git.canonical_repo(repo)
    branch = loaded.ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    patterns = loaded.config.release_branches
    if sha != loaded.ref_sha and _release_branch(repo, ref, sha, patterns) is None:
        open_rc = rc.open_branch(Path(repo)) if patterns else None
        if open_rc:
            tip = git.resolve_commit(repo, open_rc)
            die(
                f"{repo} verifies only joint batches on {open_rc}: {ref} ({sha[:12]}) is not its "
                f"tip ({tip[:12]}). Run `qg lite` on the branch and merge it into {open_rc}; the "
                f"batch is verified from {open_rc}'s tip"
            )
        extra = f" or of {', '.join(patterns)}" if patterns else ""
        die(
            f"{repo} verifies only joint batches on {branch}: {ref} ({sha[:12]}) is not its tip "
            f"({loaded.ref_sha[:12]}){extra}. Run `qg lite` on the branch and merge it into "
            f"{branch}; the batch is verified from {branch}'s tip"
        )
    if dry_run:
        return False
    run = _in_flight(repo)
    if run is not None and not release_request:
        die(
            f"{repo} verifies one batch at a time: run {run.id} ({run.branch}, "
            f'"{run.feature}") is {run.status}. The next batch goes once it ends: '
            f"qg wait {run.id}"
        )
    return run is not None or bool(pending.waiting(repo))


def _queue_release(args: argparse.Namespace, out: list[str] | None = None) -> int:
    """Stores a release request of a batch-only repository as a ticket that waits for the runs in
    flight; the runner then starts one release for every waiting request (see
    `_start_pending_releases`). Prints the ticket, what it waits behind and the pending phases;
    the ticket id is appended to `out` when given."""
    plans = _asked_plans(args)
    _guard_qa(args.repo, args.ref, "qg verify --release")
    repo = git.canonical_repo(args.repo)
    sha = git.resolve_commit(repo, args.ref)
    loaded = config.load(repo, sha)
    branch = loaded.ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    ticket_ref = loaded.ref
    release_branch = _release_branch(repo, args.ref, sha, loaded.config.release_branches)
    if release_branch is not None:
        branch = release_branch
        ticket_ref = f"refs/heads/{release_branch}"
    _phase_titles(repo, list(plans))
    texts = {}
    for (prd, phase), path in plans.items():
        text = _plan_text(repo, sha, path)
        _refuse_unwalkable(text, f"plan {path}", args.allow_manual)
        texts[f"{prd}:{phase}"] = text
    with queue.locked():
        waiting = pending.waiting(repo)
        if any(t.env != args.env for t in waiting if t.branch == branch):
            die(
                f"a release for another env is already waiting on {branch}: use env "
                f"{waiting[0].env}"
            )
        ticket = pending.Ticket(
            id=pending.new_ticket_id(),
            repo=repo,
            branch=branch,
            ref=ticket_ref,
            requester=args.label or os.getcwd(),
            phases=list(texts),
            plans=texts,
            env=args.env,
            base=args.base,
            allow_manual=args.allow_manual,
            force=args.force,
            stress=args.stress,
            feature=args.feature,
            created=now_iso(),
        )
        pending.add(ticket)
        if out is not None:
            out.append(ticket.id)
        if asker := deliver.requester_from_env(dict(os.environ)):
            deliver.remember_ticket(ticket.id, [asker])
        batch = pending.batch_of(repo, branch)
        behind = _in_flight(repo)
    print(f"queued release request {ticket.id}")
    if behind is not None:
        print(
            f"  waits behind  run {behind.id} ({behind.branch}, "
            f'"{behind.feature}"): {behind.status}'
        )
    else:
        print("  waits behind  the release already pending; it starts when the runner ticks")
    print(f"  your phases   {', '.join(ticket.phases)}")
    print("  pending phases (all requesters), taken together by the next release on the tip:")
    for phase, who in pending.requesters(batch).items():
        print(f"    {phase}  {'; '.join(who)}")
    print(f"follow it with: qg wait {ticket.id}")
    return 0


def cmd_verify(args: argparse.Namespace, out: list[str] | None = None) -> int:
    """Queues a verification of one commit; its QA stage only with --prd and --phase (a phase
    close), never in a run between closes. A batch-only repository takes the queue lock around
    the guard and the enqueue, so two requests never both start or both miss. A release appends
    its run id, or the ticket id it waits as, to `out` when given."""
    if _batch_only(args.repo, args.ref):
        with queue.locked():
            return _verify(args, out)
    return _verify(args, out)


def _verify(args: argparse.Namespace, out: list[str] | None = None) -> int:
    """Guards and queues one `qg verify`; see `cmd_verify`."""
    if args.release:
        _guard_qa(args.repo, args.ref, "qg verify --release")
    must_wait = _guard_batch(args.repo, args.ref, args.dry_run, args.release)
    if args.release:
        return _queue_release(args, out) if must_wait else cmd_release(args, out)
    if args.prd and args.phase and not args.no_qa:
        _guard_qa(args.repo, args.ref, "qg verify --prd --phase")
    if not args.feature:
        die("--feature is required")
    sha = git.resolve_commit(args.repo, args.ref)
    branch = git.branch_of(args.repo, args.ref)
    repo = git.canonical_repo(args.repo)
    worktree = "" if args.audit else inplace.in_place_worktree(args.repo)
    if worktree and (why := inplace.refusal(worktree, sha)):
        die(why)
    phase_close = bool(args.prd and args.phase)
    if not args.no_qa and not phase_close:
        print(QA_ONLY_AT_CLOSE)
    return _submit(
        repo=repo,
        sha=sha,
        branch=branch,
        feature=args.feature,
        plan_path=_plan_path(args.plan),
        env=args.env,
        qa=phase_close and not args.no_qa,
        force=args.force or args.stress > 1,
        dry_run=args.dry_run,
        retest_of=None,
        base_arg=args.base,
        reuse=not args.force and args.stress == 1,
        audit_stage=args.audit,
        reopen=args.reopen,
        prd=args.prd or "",
        phase=args.phase or "",
        stress=args.stress,
        worktree=worktree,
        allow_manual=args.allow_manual,
    )


def cmd_init(args: argparse.Namespace) -> int:
    """Proposes verify.json for a repository from its protected ref; writes it, the agent notes
    and the skill unless --dry-run."""
    init.run(args.repo, args.profile, not args.dry_run, not args.no_baseline)
    return 0


def cmd_lite(args: argparse.Namespace) -> int:
    """Checks a commit in the foreground with the deterministic stages; returns 1 when a step
    failed, else 0, which its last line calls GREEN, or NO TEST RAN when no test ran."""
    return lite.run(args.repo, args.ref, args.since)


GC_DAYS = 7


def _gc_since(repo: str, ref: str) -> str:
    """Returns where the next nightly audit starts: the commit the last one of `repo` that
    passed was asked to review (never its simplified commit, which master does not hold), else
    the last commit of `ref` older than GC_DAYS days, else the root of `ref`. A failed night keeps
    the base; its audit skips the units the ledger records as finished."""
    done = [
        run
        for run in queue.list_runs()
        if run.repo == repo
        and run.mode == "nightly"
        and "audit" in run.stages
        and run.stages["audit"].status == "passed"
    ]
    if done:
        return done[-1].requested_sha or done[-1].sha
    older = git.out(repo, "rev-list", "-1", f"--before={GC_DAYS}.days.ago", ref)
    return older or git.out(repo, "rev-list", "--max-parents=0", ref).splitlines()[0]


def cmd_review(args: argparse.Namespace) -> int:
    """Reviews a branch's tip against the open RC's rc/vNNN, or prints the review it already has,
    or with `dismiss ID --why TEXT` dismisses a finding; exits 1 while the tip's review is missing
    or has a finding open that is not a suggestion."""
    if args.target == "dismiss":
        if args.id is None or args.why is None:
            die("usage: qg review dismiss ID --why TEXT")
        finding = review.dismiss(args.repo, args.id, args.why)
        print(f"dismissed {finding.id} ({finding.kind}): {finding.dismissed}")
        return 0
    if args.id is not None or args.why is not None:
        die("ID and --why go with `qg review dismiss`")
    record, _ = review.review(args.repo, args.target)
    for line in review.lines(record):
        print(line)
    return 0 if review.clean(record) else 1


def cmd_worker(args: argparse.Namespace) -> int:
    """Starts a claude worker in the background on the brief and the coder card, in a new worktree
    NAME beside the repo's main checkout cut from --base-branch on --branch (default NAME), with the
    repo's lean profile when it has one; prints `OK <name> <worktree> <session id>`."""
    text = Path(args.brief).read_text()
    root = worker.main_checkout(str(Path(args.repo).resolve(strict=True)))
    profile = Path(args.profile).resolve(strict=True) if args.profile else None
    claude, has_profile = worker.claude_command(
        root,
        worker.brief_file(root, args.name),
        args.name,
        args.model,
        args.effort,
        profile,
    )
    branch = args.branch or args.name
    if args.dry_run:
        place = worker.worktree_home(root) / args.name
        print(f"1. worktree {place} on {branch} from {args.base_branch}\n2. {shlex.join(claude)}")
        return 0
    directory = worker.add_worktree(root, args.name, args.base_branch, branch)
    worker.write_brief(root, args.name, text)
    worker.write_settings(root, args.name, profile)
    handle = worker.launch(directory, claude, args.name)
    note = "" if has_profile else f" (no lean profile for {root.name})"
    print(f"OK {args.name} {directory} {handle}{note}")
    return 0


def cmd_dream(args: argparse.Namespace) -> int:
    """Runs the weekly dream pass of a repository (see qg.dream)."""
    return dream.run(args.repo, args.digest_only)


def cmd_nightly(args: argparse.Namespace) -> int:
    """Queues the nightly of a commit (default: the default branch's tip); never a deploy gate.

    It audits what reached the commit since `--since` (default: where the previous passed
    nightly audit of the repository started), leaving the simplify agent's fixes on
    qg/simplified/<run>, then runs the full battery when verify.json configures it.
    """
    repo = git.canonical_repo(args.repo)
    ref = args.ref or config.protected_ref(repo)
    audit = "audit" not in args.skip
    if args.since and not audit:
        die("--since is where the audit starts: it cannot go with --skip audit")
    since = git.resolve_commit(repo, args.since or _gc_since(repo, ref)) if audit else None
    return _submit(
        repo=repo,
        sha=git.resolve_commit(repo, ref),
        branch=git.branch_of(repo, ref),
        feature=args.feature,
        plan_path="",
        env="staging" if "staging" in config.load(repo, ref).config.deploy else "prod",
        qa=False,
        force=True,
        dry_run=args.dry_run,
        retest_of=None,
        reuse=False,
        nightly=True,
        base_arg=since,
        skip_stages=args.skip,
    )


def cmd_battery(args: argparse.Namespace) -> int:
    """Queues an on-demand run of only the battery scenarios `args.scenarios` on commit
    `args.ref`, `args.repeat` times, through the runner's slots and locks; it never gates or
    covers a deploy and never blocks a verification."""
    ids = list(dict.fromkeys(item.strip() for item in args.scenarios.split(",") if item.strip()))
    if not ids:
        die("--scenarios names no scenario id")
    repo = git.canonical_repo(args.repo)
    sha = git.resolve_commit(repo, args.ref)
    cfg = config.load(repo, sha).config
    if cfg.battery is None:
        die(f"{repo}: {config.VERIFY_PATH} configures no stages.battery")
    env = "staging" if "staging" in cfg.deploy else "prod"
    return _submit(
        repo=repo,
        sha=sha,
        branch=git.branch_of(repo, args.ref),
        feature=f"Battery {', '.join(ids)}",
        plan_path="",
        env=env,
        qa=False,
        force=True,
        dry_run=args.dry_run,
        retest_of=None,
        reuse=False,
        run_mode="battery",
        scenarios=ids,
        repeat=args.repeat,
    )


def _repeat(text: str) -> int:
    """Parses --repeat: a whole number of passes from 1 to 10."""
    if not text.isdigit() or not 1 <= int(text) <= 10:
        raise argparse.ArgumentTypeError("expected a number of passes from 1 to 10")
    return int(text)


def _on_demand(asked: Request) -> dict:
    """Returns what a retest or resume of an on-demand battery run carries over: its mode, its
    scenarios and its passes; nothing for any other run."""
    if asked.mode != "battery":
        return {}
    return {"run_mode": "battery", "scenarios": asked.scenarios, "repeat": asked.repeat}


def _queue_again(old: RunState, command: str, start: Callable[[], int]) -> int:
    """Queues `old` again with `start` once its branch (its commit when the branch is gone) passes
    the checks `qg verify` makes of a new run: QA only on the tip of a release branch and, in a
    batch-only repository, under the queue lock, a branch it verifies and no other run in flight.
    The commit itself is not asked to be the tip: `qg rc` commits on the RC branch after a launch.
    An on-demand run has no such check. Returns what `start` returns."""
    if old.mode in queue.ON_DEMAND:
        return start()
    tip = git.tip_of_branch(old.repo, old.branch)
    ref = old.branch if tip else old.requested_sha or old.sha
    if old.qa or release_origin(old) is not None:
        _guard_qa(old.repo, ref, f"{command} {old.id}")
    if not _batch_only(old.repo, ref):
        return start()
    with queue.locked():
        _guard_batch(old.repo, ref, dry_run=False, release_request=False)
        return start()


def cmd_retest(args: argparse.Namespace) -> int:
    """Queues a new run of the same repo, branch and feature, flagged as a retest of `args.run`,
    after the checks of `_queue_again`."""
    old = queue.load(queue.resolve(args.run))
    if old.mode == "nightly":
        die("a nightly run is queued again with `qg nightly`, not retested")
    return _queue_again(old, "qg retest", lambda: _retest(args, old))


def _retest(args: argparse.Namespace, old: RunState) -> int:
    """Queues the retest of `old`; a retest of a release queues the release again, its phases' QA
    runs included."""
    asked = queue.load_request(old.id)
    tip = git.tip_of_branch(old.repo, old.branch) if old.branch != "detached" else None
    origin = release_origin(old)
    if origin is not None:
        return _queue_release_runs(
            repo=old.repo,
            sha=tip or old.requested_sha or old.sha,
            branch=old.branch,
            env=old.env,
            plans=release_plans(origin),
            feature=old.feature,
            base=asked.base or None,
            reuse=True,
            shared_reuse=False,
            stress=1,
            dry_run=False,
            allow_manual=args.allow_manual,
            retest_of=old.id,
            cycle=old.cycle,
        )
    return _submit(
        repo=old.repo,
        sha=tip or old.requested_sha or old.sha,
        branch=old.branch,
        feature=old.feature,
        plan_path=asked.explicit_plan or ("" if asked.base else old.plan),
        env=old.env,
        qa=old.qa,
        force=True,
        dry_run=False,
        retest_of=old.id,
        base_arg=asked.base or None,
        reuse=False,
        given_cycle=old.cycle,
        allow_manual=args.allow_manual,
        **_on_demand(asked),
    )


RESUMABLE = ("cancelled", "failed", "interrupted", "error")


def cmd_resume(args: argparse.Namespace) -> int:
    """Re-queues a cancelled or failed run of the same requested commit, reusing what passed, after
    the checks of `_queue_again`."""
    old = queue.load(queue.resolve(args.run))
    if old.mode == "nightly":
        die("a nightly run is queued again with `qg nightly`, not resumed")
    if old.status not in RESUMABLE:
        die(f"run {old.id} is {old.status}: only a {', '.join(RESUMABLE)} run is resumed")
    return _queue_again(old, "qg resume", lambda: _resume(args, old))


def _resume(args: argparse.Namespace, old: RunState) -> int:
    """Queues the resume of `old`; a release is queued again as a release, its phases' QA runs
    included."""
    asked = queue.load_request(old.id)
    held = paths.plan_file(old.id)
    keep = held.read_text() if asked.base and not asked.explicit_plan and held.is_file() else None
    base = asked.base
    if base and not git.is_ancestor(old.repo, base, asked.sha):
        base = git.merge_base(old.repo, base, asked.sha)
    origin = release_origin(old)
    if origin is not None:
        return _queue_release_runs(
            repo=old.repo,
            sha=asked.sha,
            branch=old.branch,
            env=old.env,
            plans=release_plans(origin),
            feature=old.feature,
            base=base or None,
            reuse=True,
            stress=1,
            dry_run=False,
            allow_manual=args.allow_manual,
            retest_of=old.id,
            cycle=old.cycle,
        )
    return _submit(
        repo=old.repo,
        sha=asked.sha,
        branch=old.branch,
        feature=old.feature,
        plan_path=asked.explicit_plan or ("" if asked.base else old.plan),
        env=old.env,
        qa=old.qa,
        force=True,
        dry_run=False,
        retest_of=old.id,
        base_arg=base or None,
        reuse=True,
        plan_override=keep,
        audit_stage="audit" in asked.stage_set,
        given_cycle=old.cycle,
        allow_manual=args.allow_manual,
        **_on_demand(asked),
    )


def _stamp() -> str:
    """Returns the local time as HH:MM:SS for progress lines."""
    return time.strftime("%H:%M:%S")


def _finish_wait(state: RunState) -> int:
    """Prints the end of a run as its report says it and returns the exit status of `qg wait`:
    the stored verdict as it is shown (`report.label_of`) and, of a NOT READY, what blocks it and
    the next command."""
    if state.status in ("passed", "failed"):
        held = report.standing(state)
        shown = report.label_of(state, held.verdict)
        print(f"{_stamp()} {shown}  report: {paths.report_md(state.id)}")
        if held.blocks:
            print("  What blocks:")
        for line in held.blocks:
            print(f"  - {line}")
        if held.next:
            print(f"  Next: {held.next}")
        _print_warnings(state)
        if state.simplified_ref:
            name = state.simplified_ref.removeprefix("refs/heads/")
            print(
                f"  simplified: to take it, git cherry-pick {state.sha}"
                if state.mode == "nightly"
                else f"  simplified: merge {name} into {state.branch} (fast-forward) "
                "before deploying"
            )
        print(f"  topic pages: qg topics {state.id}")
        return 0 if held.verdict == report.READY else 1
    detail = f" by {state.superseded_by}" if state.status == "superseded" else ""
    print(f"{_stamp()} run {state.status}{detail}" + (f": {state.error}" if state.error else ""))
    if any(stage.started for stage in state.stages.values()):
        print(f"  topic pages: qg topics {state.id}")
    return 2


def _retried_as(state: RunState) -> str | None:
    """Returns the run that queued `state` again after it ended `error` (see `executor.retry`) or
    was preempted (see `executor.requeue`)."""
    preempted = state.status == "interrupted" and executor.preempted_for(state.id)
    if state.status != "error" and not preempted:
        return None
    return next((run.id for run in queue.list_runs() if run.retest_of == state.id), None)


def _ticket_run(text: str) -> str:
    """Returns the release run that carries ticket `text`; exits when it has not started."""
    ticket = pending.resolve(text)
    if not ticket.run:
        die(f"ticket {ticket.id} is {ticket.status}{f': {ticket.error}' if ticket.error else ''}")
    return queue.resolve(ticket.run)


def _wait_ticket(text: str, deadline: float | None, timeout: int | None) -> str | int:
    """Blocks until release request `text` starts as a run and returns the run's id; returns the
    exit code of `qg wait` when it was withdrawn or failed (2), timed out (3) or qg is paused
    (4)."""
    ticket_id = pending.resolve(text).id
    announced = False
    while True:
        ticket = pending.resolve(ticket_id)
        if ticket.run:
            print(f"{_stamp()} ticket {ticket_id}: carried by release run {ticket.run}", flush=True)
            return queue.resolve(ticket.run)
        if ticket.status in ("cancelled", "failed"):
            print(f"{_stamp()} ticket {ticket_id} {ticket.status}: {ticket.error}", flush=True)
            return 2
        if not announced:
            announced = True
            print(f"{_stamp()} ticket {ticket_id}: waiting for its release to start", flush=True)
        if not paths.is_enabled():
            print(f"{_stamp()} qg is paused: the operator has not activated qg (qg enable)")
            return 4
        if deadline is not None and time.monotonic() >= deadline:
            print(f"{_stamp()} timeout after {timeout}s; ticket {ticket_id} is still waiting")
            return 3
        time.sleep(POLL_SECONDS)


def cmd_wait(args: argparse.Namespace) -> int:
    """Polls a run, or the release that carries a ticket, following its automatic retry; exit
    0 READY, 1 NOT READY, 2 aborted, 3 timeout, 4 paused."""
    deadline = time.monotonic() + args.timeout if args.timeout else None
    if pending.is_ticket(args.run):
        found = _wait_ticket(args.run, deadline, args.timeout)
        if isinstance(found, int):
            return found
        run_id = found
    else:
        run_id = queue.resolve(args.run)
    seen: dict[str, str] = {}
    last = ""
    while True:
        state = queue.load(run_id)
        if state.status != last:
            last = state.status
            print(f"{_stamp()} run {run_id}: {state.status}", flush=True)
        for name, stage in state.stages.items():
            if stage.status != "pending" and seen.get(name) != stage.status:
                seen[name] = stage.status
                tail = f" ({stage.summary})" if stage.summary and stage.status != "running" else ""
                print(f"{_stamp()} {name}: {queue.stage_text(stage)}{tail}", flush=True)
        if state.status in queue.FINISHED and not release.awaiting_phases(state):
            again = _retried_as(state)
            if again is None:
                return _finish_wait(state)
            print(f"{_stamp()} run {run_id} {state.status}: {state.error}", flush=True)
            run_id, seen, last = again, {}, ""
            continue
        if state.status == "queued" and not paths.is_enabled():
            print(
                f"{_stamp()} qg is paused: the operator has not activated qg (qg enable); "
                f"run {run_id} waits in the queue"
            )
            return 4
        if deadline is not None and time.monotonic() >= deadline:
            print(f"{_stamp()} timeout after {args.timeout}s; run {run_id} is still {state.status}")
            return 3
        time.sleep(POLL_SECONDS)


def _run_row(run: RunState) -> list[str]:
    """Returns the status-table cells of one run: its verdict as its report shows it
    (`deliver.shown`) and the open P0/P1 its stored verdict counted."""
    finished = run.status in queue.FINISHED
    p0, p1 = report.finding_counts(run) if finished else (0, 0)
    return [
        run.id,
        f"{Path(run.repo).name}/{run.branch}",
        run.sha[:8],
        run.env,
        deliver.shown(run),
        f"{p0}/{p1}" if finished else "-",
        ago(run.ended or run.started or run.created),
        run.feature,
    ]


def _print_needs(runs: list[RunState]) -> None:
    """Prints the memory each lane needs to be admitted, per repo, from measured peaks."""
    latest: dict[str, RunState] = {}
    for run in sorted(runs, key=lambda run: run.id):
        latest[run.repo] = run
    print("\nmemory admission needs")
    for repo, run in sorted(latest.items()):
        lanes = config.parse(queue.load_request(run.id).config, f"request of run {run.id}")
        for lane in ("setup", "static", "tests", "qa_stack"):
            need = admission.lane_need(repo, lane, lanes.resources.lanes[lane][1])
            print(f"  {Path(repo).name:<12} {lane:<9} needs {admission.describe(need)}")


def _print_pending_releases() -> None:
    """Prints the release requests waiting for a run in flight: phases with their requesters."""
    batches = pending.batches()
    print(f"\npending releases ({len(batches)})")
    for batch in batches:
        behind = _in_flight(batch.repo)
        where = f"waits behind run {behind.id}" if behind else "starts at the next runner tick"
        print(f"  {Path(batch.repo).name}/{batch.branch}  env {batch.env}  {where}")
        for ticket in batch.tickets:
            print(f"     {ticket.id}  {ticket.requester}  {', '.join(ticket.phases)}")
        for phase, who in pending.requesters(batch).items():
            print(f"     {phase}  asked by {'; '.join(who)}")


def cmd_status(args: argparse.Namespace) -> int:
    """Prints whether qg is enabled, what runs, what waits and the last runs of the branch of the
    current directory; with --all also the memory needs, the last deploys and the last run of
    every branch."""
    with queue.snapshot():
        return _status(args)


def _status(args: argparse.Namespace) -> int:
    """Renders `qg status` from one snapshot of the runs (it asks for them per row and per tree)."""
    runs = queue.list_runs()
    print("qg: enabled" if paths.is_enabled() else "paused: the operator has not activated qg")
    print(f"runner service: {proc.service_state()}")
    running = {run.slot: run for run in runs if run.status == "running"}
    memory = admission.gib(admission.available_memory())
    print(f"\nslots (memory available {memory}, disk free {admission.gib(admission.free_disk())})")
    for slot in queue.SLOTS:
        run = running.get(slot)
        if run is None:
            print(f"  {slot:<5} free")
        else:
            where = f"{Path(run.repo).name}/{run.branch}"
            print(
                f"  {slot:<5} {run.id}  {where}  {run.stage or 'starting'}  "
                f"{human(elapsed(run.started, None))}"
            )
            if run.mode == "release":
                print(f"        {release.progress(run, runs)}")
            if run.superseded_by:
                print(f"        superseded by run {run.superseded_by}: the runner stops it")
            for reason in run.waiting.values():
                print(f"        {reason}")
    if args.all:
        _print_needs(runs)
    waiting = [run for run in runs if run.status == "queued" and queue.runnable(run)]
    print(f"\nqueue ({len(waiting)})")
    for position, run in enumerate(waiting, start=1):
        where = f"{Path(run.repo).name}/{run.branch}"
        print(
            f"  {position}  {run.id}  {where}  {run.sha[:8]}  {run.env}  queued {ago(run.created)}"
        )
        if run.mode == "release":
            print(f"     {release.progress(run, runs)}")
        for reason in run.waiting.values():
            print(f"     {reason}")
    _print_pending_releases()
    headers = ["id", "repo/branch", "sha", "env", "verdict", "P0/P1", "when", "feature"]
    if not args.all:
        _print_own_branch(runs, headers)
        print("\nqg status --all: memory needs, last deploys, last run of every branch")
        return 0
    known = deployed.load()
    print("\nlast deployed")
    if known:
        for repo, envs in sorted(known.items()):
            for env, entry in sorted(envs.items()):
                print(
                    f"  {Path(repo).name:<12} {env:<8} {entry['sha'][:12]}  "
                    f"tree {entry['tree'][:12]}  {ago(entry['at'])}"
                )
    else:
        print("  nothing recorded (qg deployed <sha> --env <env>)")
    shown = queue.latest_per_branch(runs)
    print("\nlast run per repo and branch")
    print(_table(headers, [_run_row(run) for run in shown]) if shown else "  none yet")
    return 0


def _print_own_branch(runs: list[RunState], headers: list[str]) -> None:
    """Prints the last run of each kind of `runs` on the branch checked out in the current
    directory; nothing outside a git repository."""
    here = os.getcwd()
    if not git.ref_exists(here, "HEAD"):
        return
    repo = git.canonical_repo(here)
    branch = git.branch_of(here, "HEAD")
    print(f"\nthis branch ({Path(repo).name}/{branch})")
    if branch == "detached":
        print("  no branch is checked out here")
        return
    own = [run for run in runs if run.repo == repo and run.branch == branch]
    shown = queue.latest_per_branch(own)
    print(_table(headers, [_run_row(run) for run in shown]) if shown else "  no run yet")


def cmd_report(args: argparse.Namespace) -> int:
    """Prints the markdown report of a run, or of the release run that carries a ticket."""
    run_id = _ticket_run(args.run) if pending.is_ticket(args.run) else queue.resolve(args.run)
    path = paths.report_md(run_id)
    if not path.exists():
        die(f"run {run_id} has no report yet: it is {queue.load(run_id).status}")
    print(path.read_text(), end="")
    return 0


def _hotfix_gaps(repo: str, sha: str, env: str, guarded: bool) -> list[str]:
    """Returns what `sha` lacks to go to `env` as a hotfix: a `guarded` env, and a green `qg lite`
    and a clean `qg review` of it, each covering all it adds to the last commit deployed there
    that was not itself unverified."""
    if not guarded:
        return [f"only {gate.GUARDED_ENV} of a repository with release branches takes a hotfix"]
    before = [
        d.sha
        for d in escapes.history()
        if (d.repo, d.env) == (repo, env) and d.sha != sha and d.how != escapes.UNVERIFIED
    ]
    if not before:
        return [f"no earlier deploy to {env} to measure the hotfix from"]
    said = (lite.shortfall(repo, sha, before[-1]), review.shortfall(repo, sha, before[-1]))
    return [gap for gap in said if gap]


def _log_override(
    args: argparse.Namespace, repo: str, sha: str, tree: str, order: str, gaps: list[str]
) -> None:
    """Appends the --unverified override, with the operator's `order` and the `gaps` of its
    evidence, to overrides.log and prints a loud warning; with no gap it is a hotfix."""
    runs = [r for r in queue.list_runs() if r.repo == repo and r.tree == tree]
    last = runs[-1] if runs else None
    blocking = report.open_findings(report.load_findings(last.id)) if last else []
    entry = {
        "when": now_iso(),
        "repo": repo,
        "sha": sha,
        "tree": tree,
        "env": args.env,
        "reason": args.unverified,
        "order": order,
        "last_run_id": last.id if last else None,
        "open_findings": [{"id": f.id, "severity": f.severity, "title": f.title} for f in blocking],
        "gaps": gaps,
    }
    paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
    with paths.OVERRIDES.open("a") as log:
        log.write(json.dumps(entry) + "\n")
    if not gaps:
        print(f"HOTFIX to {args.env} of {sha[:12]}: lite green, review clean: {args.unverified}")
        return
    bar = "!" * 72
    print(bar, file=sys.stderr)
    print(f"UNVERIFIED {args.env.upper()} DEPLOY of {sha[:12]}: {args.unverified}", file=sys.stderr)
    for gap in gaps:
        print(f"  - {gap}", file=sys.stderr)
    print(f"No verification gate was honoured. Logged in {paths.OVERRIDES}", file=sys.stderr)
    print(bar, file=sys.stderr)


def _print_warnings(run: RunState) -> None:
    """Prints what the run's verdict lets through but the operator must see, one per line."""
    for warning in report.warnings_of(run):
        print(f"  warning: {warning}")


UNSEEN_SHOWN = 20


@dataclass(frozen=True)
class CleanMerge:
    """A merge commit that is git's clean automatic merge of a parent a run verified
    (`verified`, its run `run`) with the branch it was merged into (`base`)."""

    run: RunState
    verified: str
    base: str


def clean_merge(
    repo: str,
    sha: str,
    env: str,
    policy: config.Policy,
    accept: Callable[[RunState], bool] | None = None,
) -> tuple[CleanMerge | None, str]:
    """Returns the verified parent of merge commit `sha` and its run: a parent whose tree has a
    run satisfying `policy`, which the last `env` deploy does not already hold (unless that deploy
    is `sha` itself, checked again), when the tree of `sha` is git's clean automatic merge of both
    parents. The verified parent is the merged-in (second) one, or the first one only when the
    second adds nothing beyond the last `env` deploy; only runs `accept` takes (all when None)
    count. Else None and why, empty for a commit that is not a merge of exactly two parents."""
    parents = git.parents_of(repo, sha)
    if len(parents) != 2:
        return None, ""
    first, second = parents
    last = deployed.get(repo, env)
    held = last["sha"] if last is not None and last["sha"] != sha else None
    sides = [(second, first)]
    if held is not None and git.is_ancestor(repo, second, held):
        sides.append((first, second))
    for verified, base in sides:
        if held is not None and git.is_ancestor(repo, verified, held):
            continue
        run, reasons = report.best_run(repo, git.tree_of(repo, verified), policy, accept)
        if run is not None and not reasons:
            break
    else:
        return None, (
            f"merge {sha[:12]} has no verified side: its merged-in parent {second[:12]} has no "
            f"run satisfying the {env} policy that the last {env} deploy does not already hold, "
            f"and its first parent {first[:12]} counts only when the merged-in side adds nothing "
            f"beyond the last {env} deploy; run the merge tree itself"
        )
    if git.merged_tree(repo, base, verified) != git.tree_of(repo, sha):
        return None, (
            f"merge {sha[:12]} is not git's clean automatic merge of the verified parent "
            f"{verified[:12]} (run {run.id}) with {base[:12]}: a merge resolved or edited by "
            "hand needs its own run"
        )
    return CleanMerge(run, verified, base), ""


def _passed(
    args: argparse.Namespace,
    repo: str,
    sha: str,
    tree: str,
    run: RunState,
    unseen: list[str] | None = None,
) -> int:
    """Prints the run's warnings and report and, unless --dry-run, records the deploy
    (`_record_deploy`); on prod the READY sha of a ready RC is recorded by `qg rc close
    --deployed`, once deployed (`rc.awaits_close`). Returns 0."""
    _print_warnings(run)
    print(f"report: {paths.report_md(run.id)}")
    if args.dry_run:
        print("dry run: no deploy recorded")
        return 0
    waiting = rc.awaits_close(repo, run.branch, sha) if args.env == gate.GUARDED_ENV else None
    if waiting:
        print(
            f"not recorded yet: once deployed, qg rc close --deployed {sha} --env {args.env} "
            f"records it and closes {waiting}"
        )
        return 0
    _record_deploy(repo, args.env, sha, tree, run, unseen or [])
    return 0


def _record_deploy(
    repo: str, env: str, sha: str, tree: str, run: RunState, unseen: list[str]
) -> None:
    """Records the deploy of `sha` to `env`, which `run` verified (with `unseen` as warnings, see
    `escapes.verified`), as the env's last one, and closes the cycles of the run."""
    escapes.record_deploy(escapes.verified(repo, env, sha, tree, run, unseen))
    print(f"recorded {sha[:12]} as the last {env} deploy of {repo}")
    closing = [run, *release.children(run.id)] if run.mode == "release" else [run]
    for closed in closing:
        if cycles.exists(closed.cycle):
            cycles.close(closed.cycle, closed.id, sha, env)
            print(f"closed cycle {closed.cycle}")


def _forced(args: argparse.Namespace, repo: str, sha: str, tree: str, guarded: bool) -> int:
    """Records an --unverified deploy in overrides.log and the deploy history; on a guarded env
    (prod of a repository with `verify.release_branches`) it needs the operator's --order, else
    it is refused into gate.log, and goes down as a hotfix when `_hotfix_gaps` finds none. With
    --dry-run it only prints what is missing."""
    order = args.order or ""
    if guarded and not order:
        gate.refuse(
            repo,
            f"qg check --env {args.env} --unverified",
            sha,
            f"a forced {args.env} deploy of {repo} needs the operator's order: add "
            f'--order "<the operator\'s words>" to --unverified; without it, {gate.ASK_FOR_RC}',
        )
    gaps = _hotfix_gaps(repo, sha, args.env, guarded)
    if args.dry_run:
        print("\n".join(gaps) or f"{sha[:12]} would go as a hotfix: lite green, review clean")
        print("dry run: no deploy recorded")
        return 0
    _log_override(args, repo, sha, tree, order, gaps)
    escapes.record_deploy(
        escapes.Deploy(
            repo,
            args.env,
            sha,
            tree,
            now_iso(),
            escapes.UNVERIFIED if gaps else escapes.HOTFIX,
            warnings=gaps,
            reason=args.unverified,
            order=order,
        )
    )
    if guarded:
        print(
            f"forced deploy of {sha[:12]} by order of the operator: {order}\n"
            f"{sha[:12]} must join the current RC: merge it into the open rc branch so the next "
            "release verifies it, and note the deploy in the RC file",
            file=sys.stderr,
        )
    return 0


def _accepts(env: str, patterns: tuple[str, ...]) -> Callable[[RunState], bool] | None:
    """Returns the test a run must pass to count for a deploy to `env`: on prod of a repository
    with release branches `patterns`, a release run of one of them; None when any run counts."""
    if env != gate.GUARDED_ENV or not patterns:
        return None
    return lambda run: gate.accepted(run, patterns)


def _record_closed(path: str, env: str, sha: str) -> None:
    """Records the deploy of READY sha `sha`, which just closed its RC in the repository of
    `path`, unless it is already the last one to `env`; when no run satisfies the policy of `env`
    now, as `qg check` judges it, prints why and records nothing."""
    repo = git.canonical_repo(path)
    last = deployed.get(repo, env)
    if last is not None and last["sha"] == sha:
        return
    tree = git.tree_of(repo, sha)
    cfg = config.load(repo, sha).config
    accept = _accepts(env, cfg.release_branches)
    run, reasons = report.best_run(repo, tree, cfg.policy(env), accept)
    if run is None or reasons:
        print(f"{sha[:12]} is not recorded as a verified {env} deploy: {'; '.join(reasons)}")
        return
    _record_deploy(repo, env, sha, tree, run, [])


def cmd_check(args: argparse.Namespace) -> int:
    """Exits 0 only if the commit's tree, or a parent it is the clean merge of, is verified for
    the env; --unverified logs an override. On prod of a repository with
    `verify.release_branches` only a release run of a release branch counts."""
    sha = git.resolve_commit(args.repo, args.sha)
    repo = git.canonical_repo(args.repo)
    tree = git.tree_of(repo, sha)
    cfg = config.load(repo, sha).config
    patterns = cfg.release_branches
    guarded = args.env == gate.GUARDED_ENV and bool(patterns)
    if args.unverified:
        return _forced(args, repo, sha, tree, guarded)
    policy = cfg.policy(args.env)
    accept = _accepts(args.env, patterns)
    run, reasons = report.best_run(repo, tree, policy, accept)
    if run is not None and not reasons:
        print(f"OK: run {run.id} satisfies the {args.env} policy for tree {tree[:12]}")
        return _passed(args, repo, sha, tree, run)
    merge, why = clean_merge(repo, sha, args.env, policy, accept) if run is None else (None, "")
    if merge is not None:
        print(
            f"OK: run {merge.run.id} satisfies the {args.env} policy for tree "
            f"{merge.run.tree[:12]} of the verified parent {merge.verified[:12]}; "
            f"{sha[:12]} is its clean merge with the base {merge.base[:12]}"
        )
        unseen = git.out(
            repo, "log", "--oneline", "--no-decorate", f"{merge.verified}..{merge.base}"
        ).splitlines()
        print(f"commits run {merge.run.id} never saw ({len(unseen)}):")
        for line in unseen[:UNSEEN_SHOWN]:
            print(f"  {line}")
        if len(unseen) > UNSEEN_SHOWN:
            print(f"  ... and {len(unseen) - UNSEEN_SHOWN} more")
        note = (
            f"clean merge of {merge.verified[:12]} with {merge.base[:12]}: "
            f"{len(unseen)} commit(s) run {merge.run.id} never saw"
        )
        unverified = [note, *(f"not seen by run {merge.run.id}: {line}" for line in unseen)]
        return _passed(args, repo, sha, tree, merge.run, unverified)
    print(f"NOT VERIFIED for {args.env}: tree {tree[:12]} ({sha[:12]})")
    if run is not None:
        print(f"newest run: {run.id} ({run.status})")
    said = [*reasons, *([why] if why else [])]
    if guarded:
        said.append(
            f"{args.env} takes only a release run (qg verify --release) of a branch matching "
            f"{', '.join(patterns)}, or the clean merge of such a run's tip; {gate.ASK_FOR_RC}"
        )
        if not args.dry_run:
            gate.log(repo, f"qg check --env {args.env}", sha, "; ".join(said))
    for reason in said:
        print(f"  - {reason}")
    if run is not None:
        _print_warnings(run)
    simplified = [
        r
        for r in queue.list_runs()
        if r.repo == repo and r.requested_tree == tree and r.simplified_ref and report.trusted(r)
    ]
    if simplified:
        newest = simplified[-1]
        print(
            f"run {newest.id} verified a simplified tree: merge "
            f"{newest.simplified_ref.removeprefix('refs/heads/')} into {newest.branch} "
            "(fast-forward), then check the new tip"
        )
    if not guarded:
        print(f'verify it with: qg verify --repo {repo} --env {args.env} --feature "<feature>"')
    return 1


def cmd_deployed(args: argparse.Namespace) -> int:
    """Sets by hand the last-deployed record of a repo and env: the base of the next plan."""
    sha = git.resolve_commit(args.repo, args.sha)
    repo = git.canonical_repo(args.repo)
    tree = git.tree_of(repo, sha)
    escapes.record_deploy(escapes.Deploy(repo, args.env, sha, tree, now_iso(), escapes.BY_HAND))
    print(f"recorded {sha} as the last {args.env} deploy of {repo}")
    return 0


def cmd_escape(args: argparse.Namespace) -> int:
    """Records a defect found after a deploy: the commit that brought it and the one that fixed
    it."""
    escape = escapes.record_escape(args.repo, args.brought, args.fixed, args.cause, args.what)
    print(
        f"recorded the escape of {Path(escape.repo).name}: brought by {escape.brought[:12]}, "
        f"fixed by {escape.fixed[:12]} ({escape.cause})"
    )
    return 0


def cmd_escapes(args: argparse.Namespace) -> int:
    """Prints the deploys of the window per repo and env, and the share that needed a fix."""
    print(escapes.summary(args.days))
    return 0


def cmd_spec(args: argparse.Namespace) -> int:
    """Runs the spec review of a phase run, or of `--base..--sha` against `--plan`; prints it."""
    if args.sha:
        repo = git.canonical_repo(args.repo)
        found = spec.review(
            repo,
            git.resolve_commit(repo, args.sha),
            git.resolve_commit(repo, args.base),
            Path(args.plan).read_text() if args.plan else "",
            args.prd,
            args.phase,
            f"spec-{paths.new_run_id()}",
        )
    elif args.run:
        found = spec.for_run(queue.resolve(args.run))
    else:
        die("name a run, or a commit with --sha and --base")
    print("\n".join(spec.render(found)))
    return 0


def cmd_audit_memory(args: argparse.Namespace) -> int:
    """Prints a repository's audit memory, or checks a seed key against its commits or a diff."""
    repo = git.canonical_repo(args.repo)
    if not args.key:
        if args.leaks:
            die("--leaks needs the --key of the seed")
        print("\n".join(audit_memory.render(audit_memory.load(Path(repo) / audit_memory.FILE))))
        return 0
    key = json.loads(Path(args.key).read_text())
    if args.leaks:
        found = audit_memory.leaks(audit_memory.prompt_diff(args.leaks), key)
        print("\n".join(f"leak: {name}" for name in found) or "no name of the seed in the diff")
        return 1 if found else 0
    problems = audit_memory.check_key(os.path.realpath(args.repo), key)
    print("\n".join(problems) or f"key holds: {len(key.get('cases', {}))} case(s)")
    return 1 if problems else 0


def cmd_ack(args: argparse.Namespace) -> int:
    """Acknowledges a P1 finding of a finished run as the operator. In a repository that releases
    through RCs (`release_branches`) the operator's word is a grill: --design names the doc of a
    grill finished after the run was queued, and the doc cites the run and the finding."""
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    if state.status not in queue.FINISHED:
        die(f"run {run_id} is still {state.status}; findings are acknowledged once it finished")
    findings = report.load_findings(run_id)
    match = [f for f in findings if f.id == args.finding]
    if not match:
        die(f"run {run_id} has no finding {args.finding!r}")
    finding = match[0]
    if finding.severity != "P1":
        die(f"{finding.id} is {finding.severity}: only P1 is acknowledged (P0 must be fixed)")
    note = args.note
    if rc.release_repo(Path(state.repo)):
        why = _finding_grill_problem(state, run_id, finding.id, args.design)
        if why is not None:
            die(
                f"a P1 is accepted only by the operator ({why}): run /grill-with-ui on finding "
                f"{finding.id} of run {run_id}, press Finish on its page, then "
                f"`qg ack {run_id} {finding.id} --design <doc> --note ...`"
            )
        note = f"{note} (grill {args.design})"
    finding.acknowledged = report.Ack(who="operator", when=now_iso(), note=note)
    report.save_findings(run_id, findings)
    report.refresh(run_id)
    topics.refresh(run_id)
    print(f"acknowledged {finding.id} of run {run_id}: {args.note}")
    return 0


def _finding_grill_problem(
    state: RunState, run_id: str, finding: str, design: str | None
) -> str | None:
    """Returns why `design` does not carry the operator's decision on `finding` of run `run_id`
    (whose state is `state`): none given, not the doc of a grill finished after the run was
    queued, or a doc whose version first committed after that Finish does not cite the run (its
    full id or its last part) and the finding (`grill.committed_cite`); None when it does."""
    if not design:
        return "no --design"
    at = grill.finished_at(state.repo, design)
    if at is None:
        return f"{design} is not the doc of a grill the operator finished (no Finish on its page)"
    if at <= datetime.fromisoformat(state.created):
        return f"the grill of {design} was finished before run {run_id} was queued"
    return grill.committed_cite(
        state.repo, design, [[finding], [run_id, run_id.rsplit("-", 1)[-1]]], at
    )


def cmd_dismiss(args: argparse.Namespace) -> int:
    """Dismisses an open QA finding that is not a defect, with its reason. A P0 or P1 is the
    operator's: --design names the doc of his finished grill on it, as `qg ack` asks in a release
    repository. A P2 or P3 is the release manager's (`findings.dismisser`)."""
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    why = args.why
    if findings.serious(run_id, args.finding):
        problem = _finding_grill_problem(state, run_id, args.finding, args.design)
        if problem is not None:
            die(
                f"a P0 or P1 is dismissed only by the operator ({problem}): run /grill-with-ui on "
                f"finding {args.finding} of run {run_id}, press Finish on its page, then "
                f"`qg dismiss {run_id} {args.finding} --design <doc> --why ...`"
            )
        who, why = findings.OPERATOR, f"{why} (grill {args.design})"
    else:
        who = findings.dismisser(state.repo)
    findings.dismiss(run_id, args.finding, why, who)
    print(f"dismissed {args.finding} of run {run_id} as the {who}: {args.why}")
    return 0


def cmd_grill(args: argparse.Namespace) -> int:
    """Prints when the operator finished the grill whose doc is DOC in the repository; exits 1
    when no grill of it has a Finish on its page, or none after --after."""
    at = grill.finished_at(args.repo, args.doc)
    if at is None:
        die(f"{args.doc} is not the doc of a grill the operator finished (no Finish on its page)")
    if args.after and at <= datetime.fromisoformat(args.after):
        die(f"the grill of {args.doc} was finished at {at.isoformat()}, not after {args.after}")
    print(f"{args.doc}: grill finished at {at.isoformat()}")
    return 0


def cmd_fixed(args: argparse.Namespace) -> int:
    """Closes a P2 or P3 finding the session fixed, without a run: status fixed, with the commit
    and the note. Refused for a P0 or P1, which a run of its cycle re-verifies, and on any run
    but the newest finished one of the cycle that holds the finding."""
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    if state.status not in queue.FINISHED:
        die(f"run {run_id} is still {state.status}; findings are closed once it finished")
    findings = report.load_findings(run_id)
    match = [f for f in findings if f.id == args.finding]
    if not match:
        die(f"run {run_id} has no finding {args.finding!r}")
    finding = match[0]
    if finding.severity in ("P0", "P1"):
        die(
            f"{finding.id} is {finding.severity}: a P0 or P1 is closed only by a run of its cycle "
            f"that re-verifies it (qg retest {run_id})"
        )
    if finding.status != "open" or finding.dismissed is not None:
        die(f"{finding.id} of run {run_id} is {report.status_word(finding)}, not open")
    later = [
        other
        for other in cycles.load(state.cycle).runs
        if other > run_id
        and paths.state_file(other).exists()
        and queue.load(other).status in queue.FINISHED
        and any(f.id == finding.id for f in report.load_findings(other))
    ]
    if later:
        die(f"run {later[-1]} of the same cycle also holds {finding.id}: close it there")
    commit = git.resolve_commit(state.repo, args.commit)
    finding.status = "fixed"
    finding.closed = report.Closure(who="session", when=now_iso(), commit=commit, note=args.note)
    report.save_findings(run_id, findings)
    report.refresh(run_id)
    topics.refresh(run_id)
    print(f"closed {finding.id} of run {run_id} as fixed in {commit[:12]}: {args.note}")
    return 0


def cmd_probe_review(args: argparse.Namespace) -> int:
    """Records the operator's review of a P0's red probe and flip; later verifiers learn from it."""
    if not args.probe and not args.flip:
        die("give --probe, --flip or both")
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    if state.status not in queue.FINISHED:
        die(f"run {run_id} is still {state.status}; a probe is reviewed once it finished")
    match = [f for f in report.load_findings(run_id) if f.id == args.finding]
    if not match:
        die(f"run {run_id} has no finding {args.finding!r}")
    made = match[0].probe
    if made is None or made.status != report.RED:
        die(f"{args.finding} has no red probe to review")
    if args.flip and made.flip not in report.PATCHED:
        die(f"{args.finding} has no flip patch to review (flip {made.flip or 'none'})")
    kept = verifier.record_operator(run_id, match[0], args.probe, args.flip, args.why)
    report.refresh(run_id)
    topics.refresh(run_id)
    print(f"reviewed the probe of {args.finding} of run {run_id}; kept as an example in {kept}")
    return 0


def cmd_simplify_queue(args: argparse.Namespace) -> int:
    """Lists the simplify queue of a repository: what simplify passes left alone and audit lenses
    confirmed, and the operator's say; `--lens` and `--severity` narrow it."""
    repo = git.canonical_repo(args.repo)
    open_ = (backlog.PENDING, backlog.ACCEPTED)
    shown = [
        item
        for item in backlog.load(repo)
        if (args.all or item.status in open_)
        and (not args.lens or item.lens == args.lens)
        and (not args.severity or item.severity in args.severity.split(","))
    ]
    if not shown:
        print(
            f"the simplify queue of {repo} is empty" + ("" if args.all else " (--all for decided)")
        )
        return 0
    for item in shown:
        said = f" — {item.why}" if item.why else ""
        print(f"{item.id}  {item.status:<8}  run {item.run_id}  {item.text}{said}")
        if item.evidence:
            print(f"    evidence: {item.evidence}")
        if item.fix:
            print(f"    fix: {item.fix}")
    return 0


def cmd_audit_rules(args: argparse.Namespace) -> int:
    """Downloads the semgrep registry packs the nightly audit runs, replacing the ones it has."""
    for path in audit.fetch_rules():
        print(f"{path} ({path.stat().st_size} bytes)")
    return 0


def _rules_of(repo: str, path: str | None, sha: str) -> config.Rules:
    """Returns the rules of the --config file, else of the protected verify.json; exits on none."""
    if path:
        if not Path(path).is_file():
            die(f"--config {path} is not a file")
        return config.read_rules(Path(path).read_text(), path)
    found = config.load(repo, sha).config.rules
    if found is None:
        die(f"{config.VERIFY_PATH} of {repo} has no rules: section; pass --config FILE")
    return found


def cmd_rules_check(args: argparse.Namespace) -> int:
    """Prints the rule violations --head adds over --base; exit 0 when none, 1 otherwise."""
    base = git.resolve_commit(args.repo, args.base)
    head = git.resolve_commit(args.repo, args.head)
    verdict = rules.check(args.repo, _rules_of(args.repo, args.config, head), base, head)
    for hit in verdict.regressions:
        print(hit)
    print(verdict.summary)
    return 0 if verdict.passed else 1


def cmd_rules_baseline(args: argparse.Namespace) -> int:
    """Prints the violations of the whole tree at HEAD per rule, their change since the last
    snapshot and the files holding most; stores the snapshot."""
    head = git.resolve_commit(args.repo, "HEAD")
    found = _rules_of(args.repo, args.config, head)
    for line in rules.burn_down(args.repo, git.canonical_repo(args.repo), found, head):
        print(line)
    return 0


def cmd_rc_new(args: argparse.Namespace) -> int:
    """Creates the first RC from the template, or the next one when the last finished without
    `qg rc close` opening it, carrying in the previous one, and commits."""
    touched = rc.new(args.repo)
    sha = rc.write(args.repo, touched, f"rc {touched[0].front.rc}: new")
    print(f"{touched[0].path}: created ({sha})")
    return 0


def cmd_rc_adopt(args: argparse.Namespace) -> int:
    """Converts an old-format RC into the front-matter format, prints how it read it, commits."""
    adopted, said, sha = rc.adopt(args.repo, args.rc)
    for line in said:
        print(line)
    print(f"{adopted.path}: adopted ({sha})")
    return 0


def cmd_rc_show(args: argparse.Namespace) -> int:
    """Prints an RC: status, items, every pending inbox entry in full (title, date proposed, who
    asked, notes, plan, branch) and last run; its front matter as JSON with --json; with
    --open-at REF, every RC not finished on git ref REF as a JSON list (the merge gate's view);
    with --open, the same list on the ref the open RC is read from (rc.open_ref)."""
    if args.open_at or args.open:
        print(rc.open_json_at(args.repo, args.open_at or rc.open_ref(args.repo)))
        return 0
    if args.json:
        print(rc.as_json(args.repo, args.rc))
        return 0
    for line in rc.show(args.repo, args.rc):
        print(line)
    return 0


def cmd_rc_next(args: argparse.Namespace) -> int:
    """Prints the one step of the release seat's loop the open RC needs now; with --json, the
    RC, step id, text and whether the seat can do it."""
    print(rc.next_json(args.repo) if args.json else rc.next_step(args.repo).text)
    return 0


def cmd_rc_cut(args: argparse.Namespace) -> int:
    """Cuts the rc/vNNN of an open RC opened before the RC-branch model at the default branch's
    tip, moves the checkout onto it and commits the RC's branch and marker there."""
    found, sha = rc.cut(args.repo)
    print(f"{found.name}: cut {found.front.branch}, the checkout is on it ({sha})")
    return 0


def cmd_rc_add(args: argparse.Namespace) -> int:
    """Adds an item, or accepts an inbox entry, into the current RC and commits; refuses --next."""
    if args.next:
        rc.refuse_next(args.repo, args.rc, args.from_inbox is not None)
    if args.into is not None and args.from_inbox is None:
        die("--into M takes --from-inbox N: the entry whose branch item M also lands")
    if args.from_inbox is not None:
        given = (args.title, args.phase, args.plan, args.score)
        if any(value is not None for value in given) or args.no_qa is not None:
            die(
                "--from-inbox takes the item from the entry; "
                "give no title, phase, plan, no-qa or score (--design sets the grill's doc)"
            )
        if args.into is not None:
            if args.design is not None:
                die(f"--into {args.into} joins an item that keeps its own design; give no --design")
            found, item, sha = rc.accept_into(args.repo, args.from_inbox, args.into, args.rc)
            branch = ", ".join(rc.branches(item.branch))
            print(f"{found.name}: #{item.id} {item.title} now lands {branch} ({sha})")
            return 0
        found, item, sha = rc.accept(args.repo, args.from_inbox, args.rc, args.design)
    else:
        if not args.title:
            die("give the item's TITLE, or --from-inbox N")
        draft = rc.draft(
            args.title,
            args.phase,
            args.plan,
            args.no_qa,
            args.branch,
            args.asked,
            args.notes,
            args.score,
            args.design,
            fix_of=args.fix_of,
            hotfix=args.hotfix,
        )
        found, item, sha = rc.add(args.repo, draft, args.rc)
    print(f"{found.name}: added #{item.id} {item.title} ({sha})")
    return 0


def cmd_rc_rm(args: argparse.Namespace) -> int:
    """Drops an item (it stays listed) or a pending inbox entry."""
    if (args.id is None) == (args.inbox is None):
        die("give an item ID or --inbox N")
    if args.inbox is not None:
        rc.drop_entry(args.repo, args.inbox, args.reason or "dropped")
        print(f"inbox entry {args.inbox}: dropped")
        return 0
    found, sha = rc.rm(args.repo, args.id, args.reason, args.rc)
    print(f"{found.name}: dropped #{args.id} ({sha})")
    return 0


def cmd_rc_defer(args: argparse.Namespace) -> int:
    """Defers a pending inbox entry to the next RC, so `qg rc next` stops asking about it; with
    --carried, writes the carried rows those ids name into the RC's deferred table."""
    if (args.number is None) == (args.carried is None):
        die("give an inbox entry N or --carried IDS, not both")
    if args.carried is not None:
        if not args.why:
            die("--carried needs --why REASON")
        ids = [one.strip() for one in args.carried.split(",") if one.strip()]
        found, rows, sha = rc.defer_carried(args.repo, ids, args.why)
        names = ", ".join(row.ids or row.text for row in rows)
        print(f"{found.name}: deferred carried {names} to the next RC ({sha})")
        return 0
    name = rc.defer(args.repo, args.number)
    print(f"inbox entry {args.number}: deferred past {name}")
    return 0


def cmd_rc_move(args: argparse.Namespace) -> int:
    """Sends an item back to the inbox as a pending entry, recorded in the RC's deferred."""
    found, item, number, sha = rc.move(args.repo, args.id, args.reason, args.rc)
    print(f"{found.name}: #{item.id} {item.title} back in the inbox as entry {number} ({sha})")
    return 0


def cmd_rc_set(args: argparse.Namespace) -> int:
    """Sets fields of an item with the add validation, or the fix round of a blocking row, and
    commits."""
    has_id = len(args.words) % 2 == 1
    if has_id == (args.blocking is not None):
        die("give an item ID or --blocking N, then FIELD VALUE pairs")
    if args.blocking is not None:
        found, sha = rc.set_blocking(args.repo, args.blocking, args.words, args.rc)
        print(f"{found.name}: updated blocking row {args.blocking} ({sha})")
        return 0
    if not args.words[0].isdigit():
        die(f"item ID must be a number, not {args.words[0]!r}")
    item_id = int(args.words[0])
    found, sha = rc.set_fields(args.repo, item_id, args.words[1:], args.rc)
    print(f"{found.name}: updated #{item_id} ({sha})")
    return 0


def cmd_rc_open(args: argparse.Namespace) -> int:
    """Declares what item ID leaves open: one open finding on the review of each of its branches'
    tips, which keeps them out of rc/vNNN like any other until a review finds it done or the seat
    holder dismisses it."""
    front = rc.unfinished_at(args.repo, rc.open_ref(args.repo))[0]
    item = next((i for i in front.items if i.id == args.id), None)
    if item is None or item.status not in ("in", "merged"):
        die(f"RC {front.rc} has no live item #{args.id}")
    finding, on = review.declare(args.repo, item.id, rc.branches(item.branch), args.text)
    print(f"#{item.id}: {finding.id} open on {', '.join(on)}: {finding.what}")
    print(
        f"it blocks their merge into {front.branch} until `qg review` finds it done or the seat "
        f"holder runs `qg review dismiss {finding.id} --why ...`"
    )
    return 0


def cmd_rc_propose(args: argparse.Namespace) -> int:
    """Proposes an item into the inbox for the release manager; any session may run it. The
    branch defaults to the checkout's current one, except for a finding entry (--finding ID
    --source SRC), which has only an explicit --branch and sets its own no-qa reason."""
    is_finding = args.finding is not None
    if is_finding != (args.source is not None):
        die("--finding ID takes --source SRC, and --source takes --finding")
    if is_finding and (args.phase or args.plan or args.no_qa is not None):
        die("--finding sets the no-qa reason itself; give no --phase, --plan or --no-qa")
    branch = args.branch if is_finding else args.branch or git.branch_of(args.repo, "HEAD")
    if branch == "detached":
        die("HEAD is detached; give --branch")
    entry = rc.entry(
        args.title,
        args.phase,
        args.plan,
        args.no_qa,
        branch,
        args.asked,
        args.notes,
        args.score,
        args.design,
        source=args.source,
        finding=args.finding,
    )
    number, warning = rc.propose(args.repo, entry)
    print(f"inbox entry {number}: {args.title}")
    if warning:
        print(warning)
    return 0


def cmd_rc_handoff(args: argparse.Namespace) -> int:
    """Hands an item to its project session with its RC TODO section (or the --brief file's text),
    its failing evidence and the coder card: sends it to the item's running session, else starts a
    claude session in the background and stores its id (committed)."""
    brief = None if args.brief is None else Path(args.brief).resolve()
    if brief is not None and not brief.is_file():
        die(f"{args.brief}: no such file")
    found, done, sha = rc.handoff(args.repo, args.id, brief, args.rc)
    print(f"{found.name}: #{args.id} {done}" + (f" ({sha})" if sha else ""))
    return 0


def cmd_rc_review(args: argparse.Namespace) -> int:
    """Prints every problem of an RC, checked without an LLM; exits 1 when there is any."""
    found, listed = rc.review(args.repo, args.rc)
    if not listed:
        print(f"{found.name}: clean")
        return 0
    print(f"{found.name}: {len(listed)} problem{'' if len(listed) == 1 else 's'}")
    for text in listed:
        print(f"  {text}")
    return 1


def cmd_rc_launch(args: argparse.Namespace) -> int:
    """Queues the release of an RC on its rc/vNNN tip (cut when it opened; an older RC is cut
    here) or re-verifies a fixing RC's branch, records the run and commits on the branch RC files
    are written on (the RC's rc/vNNN, the default branch for an older RC). Before it queues it
    prints the pending inbox entries, which the release leaves out, as information."""

    def queue_release(ref: str, phases: str, plan_dir: Path, base: str) -> str:
        for line in rc.inbox_notice(args.repo):
            print(line)
        argv = ["verify", "--release", "--repo", args.repo, "--ref", ref, "--phases", phases]
        argv += ["--plan-dir", str(plan_dir), "--env", args.env, "--base", base]
        argv += ["--label", args.label] if args.label else []
        out: list[str] = []
        cmd_verify(build_parser().parse_args(argv), out)
        [run] = out
        return run

    found, run, sha = rc.launch(args.repo, args.rc, args.env, args.base, queue_release)
    print(f"{found.name}: launched {found.front.branch} as {run} ({sha})")
    print(f"follow it with: qg wait {run}; then qg rc sync")
    return 0


def cmd_rc_reopen(args: argparse.Namespace) -> int:
    """Takes a verifying or fixing RC back to open, its reason recorded under Decisions, and
    commits; the items it holds are not asked for their grill again."""
    found, was, sha = rc.reopen(args.repo, args.why, args.rc)
    held = sum(1 for item in found.front.items if item.launched)
    print(f"{found.name}: reopened, was {was}, now open with {held} item(s) ({sha})")
    return 0


def cmd_rc_sync(args: argparse.Namespace) -> int:
    """Records the verdict of an RC's last run: blocking findings, carried ones, the status."""
    found, verdict, sha = rc.sync(args.repo, args.rc)
    print(f"{found.name}: {verdict}, now {found.front.status} ({sha})")
    return 0


def cmd_rc_close(args: argparse.Namespace) -> int:
    """Closes an RC with its deploy (--deployed SHA --env E), which it records when it is the prod
    deploy of the READY sha (`_record_closed`; `qg check` recorded any other), abandons it
    (--abandon REASON) or closes one left deployed; an RC already closed stays so."""
    if args.abandon is not None and (args.deployed or args.env):
        die("--abandon takes no --deployed or --env")
    if bool(args.deployed) != bool(args.env):
        die("--deployed SHA and --env E go together")
    found, sha = rc.close(args.repo, args.rc, args.deployed, args.env, args.abandon)
    if args.deployed and args.env == gate.GUARDED_ENV:
        ready = rc.release_run(found.front).sha
        if git.resolve_commit(args.repo, args.deployed) == ready:
            _record_closed(args.repo, args.env, ready)
    print(f"{found.name}: {found.front.status} ({sha})" if sha else f"{found.name}: already closed")
    return 0


def cmd_rc_fold(args: argparse.Namespace) -> int:
    """Folds an open RC into the oldest unfinished one and abandons it, in one commit."""
    folded, oldest, moved, sha = rc.fold(args.repo, args.rc)
    for old_id, item in moved:
        print(f"{folded.name} #{old_id} {item.title} -> {oldest.name} #{item.id}")
    print(f"{folded.name}: folded into {oldest.name}, now abandoned ({sha})")
    return 0


def cmd_simplify_decide(args: argparse.Namespace) -> int:
    """Records the operator's decision on a simplify queue item: the next pass fixes or skips it,
    or it was fixed by hand."""
    repo = git.canonical_repo(args.repo)
    item = backlog.decide(repo, args.item, args.decision, args.why)
    then = {
        backlog.ACCEPTED: "the next simplify pass fixes it",
        backlog.REJECTED: "no pass proposes it again",
        backlog.DONE: "fixed by hand, closed",
    }[item.status]
    print(f"{item.id} {item.status}: {then}")
    return 0


def cmd_remerge(args: argparse.Namespace) -> int:
    """Recomputes a finished run's findings from its own QA output with the current merge."""
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    if state.status not in queue.FINISHED:
        die(f"run {run_id} is still {state.status}; findings are merged again once it finished")
    if "qa" not in state.stages:
        die(f"run {run_id} has no QA stage; a release run is judged on the findings of its phases")
    request = queue.load_request(run_id)
    before = report.load_findings(run_id)
    after, notes = qa.remerge(run_id, request)
    stamp = now_iso()
    run_dir = paths.run_dir(run_id)
    backup = run_dir / f"findings.before-remerge-{stamp.replace(':', '')}.json"
    shutil.copy2(paths.findings_file(run_id), backup)
    report.save_findings(run_id, after)
    changed = {
        f.id: [old.status, f.status]
        for f in after
        for old in before
        if old.id == f.id and old.status != f.status
    }
    entry = {
        "when": stamp,
        "who": os.environ.get("USER", "operator"),
        "reason": args.reason,
        "backup": backup.name,
        "changed": changed,
        "notes": notes,
    }
    with (run_dir / "remerge.log").open("a") as log:
        log.write(json.dumps(entry) + "\n")
    report.refresh(run_id)
    topics.refresh(run_id)
    print(f"remerged run {run_id}: {len(changed)} finding(s) changed status; backup {backup.name}")
    for note in notes:
        print(f"  {note}")
    return 0


def cmd_verify_p0(args: argparse.Namespace) -> int:
    """Judges a finished run's unverified open P0 findings on a checkout of its commit."""
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    if state.status not in queue.FINISHED:
        die(f"run {run_id} is still {state.status}; its P0 are verified once it finished")
    request = queue.load_request(run_id)
    plan = ""
    if request.plan and Path(request.plan).is_file():
        plan = Path(request.plan).read_text(errors="replace")
    with verifier.checkout(request.repo, state.sha, paths.run_dir(run_id) / "verify-src") as src:
        said = verifier.verify_run(run_id, src, plan, lambda argv: argv)
    report.refresh(run_id)
    topics.refresh(run_id)
    if state.release and paths.state_file(state.release).exists():
        report.refresh(state.release)
    print(said or f"run {run_id} has no unverified P0")
    return 0


def _drop_queued(reason: str) -> Callable[[RunState], None]:
    """Returns the update that cancels a run when it is still queued, recording `reason`."""

    def drop(current: RunState) -> None:
        """Cancels the run when it is still queued."""
        if current.status == "queued":
            current.status = "cancelled"
            current.ended = now_iso()
            current.error = reason or None

    return drop


def _request_cancel(current: RunState) -> None:
    """Records that the operator asked to cancel the run."""
    current.cancel_requested = True


def cmd_cancel(args: argparse.Namespace) -> int:
    """Cancels a run; a release run takes the QA runs of its phases with it: a queued one at once,
    the one its executor walks when the release ends (`executor._close_unwalked`). A phase run of
    a release has no executor of its own, so cancelling it cancels its release. A ticket still
    waiting is withdrawn: only its requester's phases leave the pending release."""
    if pending.is_ticket(args.run):
        ticket = pending.resolve(args.run)
        if ticket.status == "started":
            print(
                f"ticket {ticket.id}: release run {ticket.run} already started for every "
                f"requester; `qg cancel {ticket.run}` cancels it for all"
            )
            return 1
        pending.withdraw(ticket.id)
        print(f"withdrew ticket {ticket.id}: {', '.join(ticket.phases)}")
        return 0
    run_id = queue.resolve(args.run)
    if owner := _walking_release(run_id):
        print(f"run {run_id} is a phase of release run {owner}: cancelling the release")
        run_id = owner
    for kid in release.children(run_id):
        if kid.status == "queued":
            _cancel(kid.id, f"release {run_id} was cancelled")
        elif kid.status == "running":
            queue.update(kid.id, _request_cancel)
    return _cancel(run_id)


def _walking_release(run_id: str) -> str:
    """Returns the release run that walks unfinished phase run `run_id`; empty for any other."""
    request = queue.load_request(run_id)
    owner = request.release
    if request.mode != "phase" or not owner or not paths.state_file(owner).exists():
        return ""
    return owner if queue.load(run_id).status not in queue.FINISHED else ""


def _cancel(run_id: str, reason: str = "") -> int:
    """Cancels a queued run at once, or stops a running one and tears its sandbox down."""
    state = queue.load(run_id)
    if state.status == "queued":
        if queue.update(run_id, _drop_queued(reason)).status == "cancelled":
            print(f"cancelled queued run {run_id}")
            return 0
    elif state.status != "running":
        print(f"run {run_id} is already {state.status}")
        return 1
    queue.update(run_id, _request_cancel)
    proc.stop_scope(run_id)
    deadline = time.monotonic() + CANCEL_WAIT_SECONDS
    while queue.load(run_id).status == "running" and time.monotonic() < deadline:
        time.sleep(1)
    if queue.load(run_id).status == "running":
        executor.abandon(run_id, "cancelled; the executor did not finish by itself")
    print(f"run {run_id}: {queue.load(run_id).status}")
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Removes what finished runs no longer need (see `qg.prune`); --dry-run only prints it."""
    free = admission.free_disk()
    plan = prune.prune(dry_run=args.dry_run, pressure=prune.due(free) == "pressure")
    print(f"{'would free' if args.dry_run else 'freed'}:")
    print(prune.describe(plan))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Prints ok, warn or fail for every dependency of the runner and the commands that fix the
    failures; exits 1 when any fails."""
    return doctor.run()


def cmd_enable(args: argparse.Namespace) -> int:
    """Activates qg: the runner starts executing queued runs."""
    paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
    paths.ENABLED.touch()
    print(f"qg enabled ({paths.ENABLED}); the runner service must be running to pick up runs")
    return 0


def cmd_disable(args: argparse.Namespace) -> int:
    """Deactivates qg: the runner stops starting runs; one in flight finishes."""
    paths.ENABLED.unlink(missing_ok=True)
    print("qg disabled: the runner executes nothing new")
    return 0


def cmd_runner(args: argparse.Namespace) -> int:
    """Runs the daemon in the foreground."""
    proc.name_process("qg-runner")
    tried: dict[tuple[str, str], str] = {}
    return runner.serve(_start_pending_releases, lambda: _verify_rc_tips(tried))


def cmd_board(args: argparse.Namespace) -> int:
    """Writes the static HTML board of every branch's last verdict and prints its path."""
    paths.STATE_ROOT.mkdir(parents=True, exist_ok=True)
    atomic_write(paths.BOARD, report.render_board(queue.list_runs()))
    print(paths.BOARD)
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    """Serves the local web UI on 127.0.0.1 until interrupted."""
    ui.serve(args.port)
    return 0


def cmd_cycle_page(args: argparse.Namespace) -> int:
    """Rebuilds the page of the run's cycle and prints its path and the stored artifact URL."""
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    if state.status in ("queued", "running"):
        die(f"run {run_id} is still {state.status}; wait for it with: qg wait {run_id}")
    if state.status == "superseded" or not any(s.started for s in state.stages.values()):
        die(f"run {run_id} never executed ({state.status}); use a run that did")
    topics.refresh(run_id)
    cycle = cycles.load(state.cycle)
    print(f"cycle: {cycle.id}")
    print(f"feature: {cycle.feature}")
    print(f"page: {paths.page_file(cycle.id)}")
    print(f"artifact: {cycle.artifact_url or 'none'}")
    return 0


def cmd_cycle_artifact(args: argparse.Namespace) -> int:
    """Stores the claude.ai artifact URL of a cycle; one cycle keeps one URL."""
    cycle_id = cycles.resolve(args.cycle)
    with queue.locked():
        cycle = cycles.set_artifact(cycle_id, args.url)
    print(f"cycle {cycle.id}: artifact {cycle.artifact_url}")
    return 0


def cmd_prd_artifact(args: argparse.Namespace) -> int:
    """Stores the claude.ai artifact URL of a PRD on every phase cycle of it."""
    with queue.locked():
        found = cycles.set_prd_artifact(args.prd, args.url)
    print(f"PRD {args.prd}: artifact {args.url} on {len(found)} phase(s)")
    return 0


def cmd_cycle_assign(args: argparse.Namespace) -> int:
    """Maps an existing cycle to a PRD phase (one-off for cycles that predate --prd/--phase)."""
    ident = cycles.resolve(args.cycle)
    with queue.locked():
        cycle = cycles.assign(ident, args.prd, args.phase)
    print(f"cycle {cycle.id}: PRD {cycle.prd} phase {cycle.phase}")
    return 0


def cmd_prd(args: argparse.Namespace) -> int:
    """Prints every phase of a PRD with its state, last run, cycle artifact and deployed commit."""
    found = cycles.of_prd(args.prd)
    if not found:
        die(f"no cycle belongs to PRD {args.prd!r}")
    print(f"PRD {args.prd}  artifact: {found[0].prd_artifact_url or 'none'}")
    for cycle in found:
        last = None
        for run_id in reversed(cycle.runs):
            if paths.state_file(run_id).exists():
                last = queue.load(run_id)
                break
        state = f"Closed · deployed {cycle.closed_sha[:8]}" if cycle.closed_at else "Open"
        run = f"{last.id} ({last.status})" if last else "none"
        print(f"  {cycle.phase:<6} {state}")
        print(f"         title    {cycle.feature}")
        print(f"         last run {run}")
        print(f"         cycle    {cycle.id}  artifact: {cycle.artifact_url or 'none'}")
    return 0


def cmd_topics(args: argparse.Namespace) -> int:
    """Rebuilds the topic pages of the run's cycle and prints each topic's page and artifact URL."""
    run_id = queue.resolve(args.run)
    state = queue.load(run_id)
    if state.status in ("queued", "running"):
        die(f"run {run_id} is still {state.status}; wait for it with: qg wait {run_id}")
    topics.refresh(run_id)
    found = topics.list_topics(state.cycle)
    print(f"cycle: {state.cycle}")
    if not found:
        print("topics: none (no topic has been walked by S5 yet, so no page exists)")
    for topic in found:
        print(f"topic: {topic.slug}")
        print(f"name: {topic.name}")
        print(f"verdict: {topic.verdict}")
        print(f"page: {paths.topic_page(state.cycle, topic.slug)}")
        print(f"artifact: {topic.artifact_url or 'none'}")
    return 0


def cmd_topic_artifact(args: argparse.Namespace) -> int:
    """Stores the claude.ai artifact URL of one topic of a cycle; one topic keeps one URL."""
    cycle_id = cycles.resolve(args.cycle)
    with queue.locked():
        topic = topics.set_artifact(cycle_id, args.slug, args.url)
    print(f"cycle {cycle_id} topic {topic.slug}: artifact {topic.artifact_url}")
    return 0


def cmd_install_service(args: argparse.Namespace) -> int:
    """Copies the systemd user unit to ~/.config/systemd/user and reloads; enables nothing."""
    _install_service()
    print(f"not enabled, not started: systemctl --user enable --now {paths.SERVICE_UNIT}")
    return 0


def _install_service() -> None:
    """Copies the runner's unit to ~/.config/systemd/user, reloads systemd and records the node
    and npx of the QA browser server; exits when any of it fails."""
    source = Path(__file__).resolve().parent.parent / "systemd" / paths.SERVICE_UNIT
    if not source.exists():
        die(f"{source} not found: install qg editable from its repository")
    target_dir = Path.home() / ".config" / "systemd" / "user"
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target_dir / paths.SERVICE_UNIT)
    reload = proc.run(["systemctl", "--user", "daemon-reload"])
    if reload.returncode != 0:
        die(f"systemctl --user daemon-reload failed: {reload.stderr.strip()}")
    tools = settings.resolve(os.environ["PATH"])
    settings.save(tools)
    print(f"installed {target_dir / paths.SERVICE_UNIT} and reloaded systemd")
    print(f"QA browser server: node {tools.node}, npx {tools.npx}")


def _ensure_service() -> None:
    """Leaves an active runner service alone; else installs its unit, then enables and starts it."""
    state = proc.service_state()
    if state == "active":
        print(f"runner    {paths.SERVICE_UNIT} is active")
        return
    _install_service()
    started = proc.run(["systemctl", "--user", "enable", "--now", paths.SERVICE_UNIT])
    if started.returncode != 0:
        die(f"systemctl --user enable --now {paths.SERVICE_UNIT} failed: {started.stderr.strip()}")
    print(f"runner    {paths.SERVICE_UNIT} was {state}: enabled and started")


def cmd_setup(args: argparse.Namespace) -> int:
    """Activates qg in a repository: doctor, runner service, init, commit, enable, first lite."""
    steps = setup.Steps(
        doctor=doctor.run,
        service=_ensure_service,
        enable=lambda: cmd_enable(args),
        lite=lambda where: lite.run(where, "HEAD"),
    )
    return setup.run(args.repo, args.yes, steps)


def build_parser() -> argparse.ArgumentParser:
    """Builds the argument parser with every command."""
    parser = argparse.ArgumentParser(prog="qg", description="Feature verification runner.")
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    def command(
        name: str, handler: Callable[[argparse.Namespace], int], summary: str
    ) -> argparse.ArgumentParser:
        """Registers a command whose handler receives the parsed namespace."""
        added = sub.add_parser(name, help=summary, description=summary)
        added.set_defaults(handler=handler)
        return added

    p = command("verify", cmd_verify, "queue a verification of one commit (one run of a cycle)")
    p.add_argument(
        "--repo",
        default=".",
        help="worktree path (default: current directory); the run works in place on a linked "
        "worktree clean at --ref, and refuses one that is dirty (commit or stash first); a "
        "primary checkout always gets its own detached worktree",
    )
    p.add_argument("--ref", default="HEAD", help="commit to verify (default: HEAD)")
    p.add_argument("--feature", help="title of the cycle on its page (required, but for --release)")
    p.add_argument(
        "--release",
        action="store_true",
        help="verify a release candidate as one release: the shared stages once, one QA run per "
        "phase of --phases, one verdict; a failing test is owned by the phase whose tag it carries",
    )
    p.add_argument(
        "--phases",
        help='with --release: the phases, PRD:PHASE separated by commas ("" for none)',
    )
    p.add_argument(
        "--label",
        help="with --release on a batch_only repository: who asks, shown to the other requesters "
        "(default: the current directory)",
    )
    p.add_argument(
        "--plan-dir",
        help="with --release: a directory holding one plan per phase, named like F01-P1.md",
    )
    p.add_argument("--prd", help="PRD id, for example F01; with --phase it is the cycle's key")
    p.add_argument("--phase", help="phase of the PRD, for example P1")
    p.add_argument("--plan", help="path of the plan document of the feature")
    p.add_argument(
        "--allow-manual",
        action="store_true",
        help="queue a plan whose topics are marked manual, operator or real account anyway",
    )
    p.add_argument(
        "--base",
        help="commit the change is measured from (default: the last deploy to --env); "
        "the audit and the generated plan cover base..ref",
    )
    p.add_argument(
        "--env",
        choices=config.ENVS,
        default="prod",
        help="deploy policy to verify for (default: prod, which needs S5)",
    )
    p.add_argument("--no-qa", action="store_true", help="leave S5 (manual QA) out of the run")
    p.add_argument(
        "--audit",
        action="store_true",
        help="also run the optional audit stage first: its lenses, then /simplify (not a gate)",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="queue even when the tree is verified; every stage runs, none is reused",
    )
    p.add_argument(
        "--reopen",
        metavar="REASON",
        help="reopen a cycle closed by a deploy that was rolled back; the reason is recorded",
    )
    p.add_argument(
        "--stress",
        type=_stress,
        default=1,
        metavar="N",
        help="run the whole Playwright stage N times on this tree (no reuse) and report every test "
        "that failed at least once, labelled always fails or flaky k/N",
    )
    p.add_argument("--dry-run", action="store_true", help="print the plan; create nothing")

    p = command(
        "init",
        cmd_init,
        "onboard or reform a repository: detect its layout at the protected ref, write "
        "verify.json (a minimal file, or the optional sections it lacks), the note for coding "
        "agents and the qg skill, count the rules; it never commits",
    )
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument("--profile", help="architecture rules profile (default: by the layers found)")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print what init would write; write nothing",
    )
    p.add_argument(
        "--no-baseline", action="store_true", help="skip the whole-tree count of the rules"
    )

    p = command(
        "setup",
        cmd_setup,
        "activate qg in a repository: check the machine, start the runner, show what init "
        "detects and ask once, write and commit init's files, enable qg, run a first lite",
    )
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument(
        "--yes",
        action="store_true",
        help="write and commit without asking (also when stdin is not a terminal)",
    )

    p = command(
        "lite",
        cmd_lite,
        "check a commit now, in the foreground: static, rules, the affected tests that need no "
        "database, mutants; no Postgres, stack or agent, and no deploy verdict",
    )
    p.add_argument("--repo", default=".", help="worktree to check (default: current directory)")
    p.add_argument("--ref", default="HEAD", help="commit to check (default: HEAD)")
    p.add_argument(
        "--since",
        default="",
        help="measure the change from this ancestor of the commit (default: its merge-base with "
        "the base branch; on the base branch's own line, the commit before it)",
    )

    p = command(
        "nightly",
        cmd_nightly,
        "queue the audit and the full battery of a commit (default: the default branch); never a "
        "deploy gate",
    )
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument("--ref", help="commit to run (default: the default branch)")
    p.add_argument("--feature", default="nightly", help="name of the run's cycle")
    p.add_argument(
        "--since",
        help="where the audit starts (default: the previous passed nightly audit, or 7 days)",
    )
    p.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="STAGE",
        help="leave STAGE out of this nightly (repeatable), e.g. --skip battery",
    )
    p.add_argument("--dry-run", action="store_true", help="print the plan; create nothing")

    p = command(
        "review",
        cmd_review,
        "review a branch's tip against the open RC's rc/vNNN in a confined claude (correctness, "
        "simplify, the project's rules, twins); exit 1 while a defect is open",
    )
    p.add_argument(
        "target",
        nargs="?",
        metavar="BRANCH",
        help="the branch (default: the checkout's), or `dismiss`",
    )
    p.add_argument("id", nargs="?", metavar="ID", help="with `dismiss`: the finding's id")
    p.add_argument("--why", help="with `dismiss`: the reason, shown in the RC's TODO")
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")

    p = command(
        "worker",
        cmd_worker,
        "start a claude worker in the background on a brief, in its own worktree beside the repo",
    )
    p.add_argument("name", help="the worktree's folder name and the session's name")
    p.add_argument("brief", help="the brief file the worker reads")
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument("--base-branch", default="HEAD", help="what the worktree is cut from")
    p.add_argument("--branch", help="the worktree's branch (default: NAME)")
    p.add_argument("--model", default=worker.MODEL, help=f"model (default: {worker.MODEL})")
    p.add_argument("--effort", help="effort level")
    p.add_argument("--profile", help="settings file (default: .claude/worker-profile.json)")
    p.add_argument("--dry-run", action="store_true", help="print what it would do, do nothing")

    p = command(
        "dream",
        cmd_dream,
        "run the weekly dream pass of a repository: digest the week's commits and sessions, then "
        "claude on Fable runs /qg:dream on it in a worktree",
    )
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument(
        "--digest-only", action="store_true", help="write the evidence digest, print its path, stop"
    )

    p = command(
        "battery",
        cmd_battery,
        "queue a run of only some battery scenarios of a commit; never gates a deploy",
    )
    p.add_argument("repo", help="repository path")
    p.add_argument("ref", help="commit or ref to run the scenarios on")
    p.add_argument(
        "--scenarios", required=True, help="comma-separated scenario ids, as `rerun` takes them"
    )
    p.add_argument(
        "--repeat", type=_repeat, default=1, help="run the scenarios N times (1-10, default 1)"
    )
    p.add_argument("--dry-run", action="store_true", help="print the plan; create nothing")

    p = command(
        "wait", cmd_wait, "poll a run: exit 0 READY, 1 NOT READY, 2 aborted, 3 timeout, 4 paused"
    )
    p.add_argument("run")
    p.add_argument("--timeout", type=int, help="give up after this many seconds")

    p = command(
        "status",
        cmd_status,
        "show the slots, what waits and why, and the last run per branch. At most 4 runs run at "
        "once. Queue order is FIFO; a run (or its next stage) starts only when MemAvailable is at "
        "least its measured lane peak x1.25 + 1 GiB (with no history min(memory_max, 4 GiB) + "
        "1.5 GiB), except that a run alone on the machine always starts, the "
        "oldest running run's stages never wait, and when the head of the queue does not fit, a "
        "later run whose setup fits may start before it. Two runs never run their Playwright "
        "stage at the same time.",
    )
    p.add_argument("--all", action="store_true", help="also the last deploys and the last run of every branch")

    p = command("report", cmd_report, "print the report of a run")
    p.add_argument("run")

    p = command("retest", cmd_retest, "queue a new run of the same feature, every stage run again")
    p.add_argument("run")
    p.add_argument(
        "--allow-manual",
        action="store_true",
        help="queue a plan whose topics are marked manual, operator or real account anyway",
    )

    p = command(
        "resume",
        cmd_resume,
        "re-queue a cancelled or failed run of the same commit, reusing the stages that passed",
    )
    p.add_argument("run")
    p.add_argument(
        "--allow-manual",
        action="store_true",
        help="queue a plan whose topics are marked manual, operator or real account anyway",
    )

    p = command(
        "check",
        cmd_check,
        "exit 0 only when the commit's tree, or a parent it is the clean merge of, is verified "
        "for the env; records it as that env's last deploy (the deploy scripts' guard) unless "
        "--dry-run",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="only report the verdict; record no deploy"
    )
    p.add_argument("sha")
    p.add_argument("--env", choices=config.ENVS, required=True)
    p.add_argument("--repo", default=".")
    p.add_argument("--unverified", metavar="REASON", help="skip the check and log an override")
    p.add_argument(
        "--order",
        metavar="WORDS",
        help="with --unverified: the operator's words ordering the forced deploy; required on "
        "prod of a repository with verify.release_branches",
    )

    p = command("deployed", cmd_deployed, "set the last-deployed record of a repo and env by hand")
    p.add_argument("sha")
    p.add_argument("--env", choices=config.ENVS, required=True)
    p.add_argument("--repo", default=".")

    p = command(
        "escape",
        cmd_escape,
        "record a defect found after a deploy: the commit that brought it, the one that fixed it "
        "(default HEAD) and its cause",
    )
    p.add_argument("brought", help="the commit that brought the defect")
    p.add_argument(
        "cause",
        choices=escapes.CAUSES,
        help="requirement: it was missing or unclear; build: it was clear and built wrong; "
        "unknown: nobody can tell",
    )
    p.add_argument("what", help="the defect, as whoever found it would say it")
    p.add_argument("--fixed", default="HEAD", help="the commit that fixed it (default HEAD)")
    p.add_argument("--repo", default=".")

    p = command(
        "escapes",
        cmd_escapes,
        "per repo and env, the deploys of the window and how many needed a fix later, split by "
        "what qg had said",
    )
    p.add_argument("--days", type=int, default=escapes.WINDOW_DAYS)

    p = command(
        "spec",
        cmd_spec,
        "report only: what a phase's spec and criteria ask that its code does not do as asked, "
        "and what it adds unasked",
    )
    p.add_argument("run", nargs="?", default="")
    p.add_argument("--sha", help="review this commit instead of a run (with --base)")
    p.add_argument("--base", default="", help="the commit the phase started from")
    p.add_argument("--plan", default="", help="the phase's plan file")
    p.add_argument("--prd", default="")
    p.add_argument("--phase", default="")
    p.add_argument("--repo", default=".")

    p = command(
        "audit-memory",
        cmd_audit_memory,
        "a repository's audit memory (problems, attempts, noise floors); with --key, check a "
        "seed's answer key against its commits, or with --leaks a qg diff against the seed",
    )
    p.add_argument("--repo", default=".")
    p.add_argument("--key", default="", help="a seed's answer key (JSON)")
    p.add_argument(
        "--leaks", default="", help="a qg commit range whose prompts and skills to check"
    )

    p = command(
        "ack", cmd_ack, "acknowledge a P1 finding of a run: an open P1 blocks until acknowledged"
    )
    p.add_argument("run")
    p.add_argument("finding")
    p.add_argument("--note", required=True)
    p.add_argument(
        "--design",
        help="in a release repo: the doc of the operator's finished grill on this finding",
    )

    p = command(
        "dismiss",
        cmd_dismiss,
        "dismiss a QA finding that is not a defect: a P0 or P1 by the operator, a P2 or P3 by the "
        "release manager",
    )
    p.add_argument("run")
    p.add_argument("finding")
    p.add_argument("--why", required=True, help="why it is not a defect")
    p.add_argument(
        "--design", help="for a P0 or P1: the doc of the operator's finished grill on this finding"
    )

    p = command(
        "grill",
        cmd_grill,
        "tell when the operator finished the grill whose doc is DOC (its Finish on the page)",
    )
    p.add_argument("doc", help="the grill's doc, relative to the repository or absolute")
    p.add_argument("--repo", default=".")
    p.add_argument("--after", help="an ISO time the Finish must come after")

    p = command(
        "fixed",
        cmd_fixed,
        "close a P2 or P3 finding the session fixed, without a run (a P0 or P1 needs a run)",
    )
    p.add_argument("run")
    p.add_argument("finding")
    p.add_argument("--commit", required=True, help="the commit that fixed it")
    p.add_argument("--note", required=True, help="what was fixed")

    p = command(
        "probe-review",
        cmd_probe_review,
        "review a P0's red probe and flip as the operator: overrides the verifier, kept as example",
    )
    p.add_argument("run")
    p.add_argument("finding")
    p.add_argument("--probe", choices=report.REVIEWS[1:], default="")
    p.add_argument("--flip", choices=report.REVIEWS[1:], default="")
    p.add_argument("--why", required=True)

    p = command(
        "simplify-queue", cmd_simplify_queue, "list what simplify passes left alone, to decide"
    )
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument("--all", action="store_true", help="also the rejected and done items")
    p.add_argument("--lens", default="", help="only one lens: simplify or an audit lens")
    p.add_argument("--severity", default="", help="only these severities, e.g. P0,P1")

    command("audit-rules", cmd_audit_rules, "download the semgrep rules of the nightly audit")

    p = sub.add_parser("rules", help="architecture rules: the ratchet and the whole-repo count")
    checks = p.add_subparsers(dest="rules_command", metavar="<rules command>", required=True)
    p = checks.add_parser(
        "check", help="exit 1 when --head adds rule violations over --base, per rule and file"
    )
    p.set_defaults(handler=cmd_rules_check)
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument("--base", required=True, help="the commit the change starts from")
    p.add_argument("--head", required=True, help="the commit of the change")
    p.add_argument("--config", help="a JSON file holding only `rules`, used instead of verify.json")
    p = checks.add_parser("baseline", help="count every violation at HEAD: per rule, top files")
    p.set_defaults(handler=cmd_rules_baseline)
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")
    p.add_argument("--config", help="a JSON file holding only `rules`, used instead of verify.json")

    p = command(
        "simplify-decide",
        cmd_simplify_decide,
        "accept (the next simplify pass fixes it), reject or mark done (fixed by hand) a simplify "
        "queue item",
    )
    p.add_argument("item", help="the item id, e.g. S-1a2b3c")
    p.add_argument("decision", choices=backlog.DECISIONS)
    p.add_argument("--why", required=True)
    p.add_argument("--repo", default=".", help="repository path (default: current directory)")

    p = command("verify-p0", cmd_verify_p0, "let the verifier judge a finished run's open P0")
    p.add_argument("run", help="run id or unique prefix")
    p = command("remerge", cmd_remerge, "recompute a run's findings from its own QA output")
    p.add_argument("run")
    p.add_argument("--reason", required=True)

    p = command(
        "cancel", cmd_cancel, "cancel a queued or running run, or withdraw a release ticket"
    )
    p.add_argument("run")

    p = command(
        "prune",
        cmd_prune,
        "delete the bulk and logs of old finished runs, stale containers and caches; "
        "the runner does it daily and when the free disk is low",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="print what would be freed; delete nothing"
    )

    command(
        "doctor",
        cmd_doctor,
        "check docker, systemd, uv, git, claude, disk (runs wait below 10 GiB free), ports, images",
    )
    command("enable", cmd_enable, "activate qg: the runner starts executing runs")
    command("disable", cmd_disable, "deactivate qg: the runner executes nothing new")
    command("runner", cmd_runner, "the daemon loop (systemd runs this)")
    command("board", cmd_board, "write the static HTML board of the last verdict per branch")
    p = command("ui", cmd_ui, "serve the live web UI of projects, runs and nightlies on 127.0.0.1")
    p.add_argument("--port", type=int, default=ui.DEFAULT_PORT, help="port (default: 8765)")
    command(
        "install-service", cmd_install_service, "install the systemd user unit; enables nothing"
    )

    p = command("cycle-page", cmd_cycle_page, "rebuild a run's cycle page; print path and URL")
    p.add_argument("run")

    p = command("topics", cmd_topics, "rebuild a run's topic pages; print path and URL of each")
    p.add_argument("run")

    p = command("topic-artifact", cmd_topic_artifact, "store the artifact URL of a topic page")
    p.add_argument("cycle")
    p.add_argument("slug")
    p.add_argument("url")

    p = command("cycle-artifact", cmd_cycle_artifact, "store the artifact URL of a cycle")
    p.add_argument("cycle")
    p.add_argument("url")

    p = command("prd-artifact", cmd_prd_artifact, "store the artifact URL of a PRD")
    p.add_argument("prd")
    p.add_argument("url")

    p = command("cycle-assign", cmd_cycle_assign, "map a legacy cycle to a PRD phase (one-off)")
    p.add_argument("cycle")
    p.add_argument("prd")
    p.add_argument("phase")

    p = command("prd", cmd_prd, "print every phase of a PRD: state, last run, artifact, deploy")
    p.add_argument("prd")

    p = sub.add_parser("rc", help="release candidates: releases/rc-vNNN.md and its inbox")
    rcs = p.add_subparsers(dest="rc_command", metavar="<rc command>", required=True)

    def rc_command(name: str, handler: Callable[[argparse.Namespace], int], text: str):
        child = rcs.add_parser(name, help=text)
        child.set_defaults(handler=handler)
        child.add_argument(
            "--repo", default=".", help="repository path (default: current directory)"
        )
        return child

    def item_flags(child: argparse.ArgumentParser, branch_text: str) -> None:
        child.add_argument("--phase", help="PRD:PHASE of the work QA walks")
        child.add_argument("--plan", help="repo-relative plan path, on the RC's branch")
        child.add_argument("--no-qa", dest="no_qa", help="why the work has no user flow to walk")
        child.add_argument("--branch", help=branch_text)
        child.add_argument("--asked", default="operator", help="who asked for it")
        child.add_argument("--notes", default="", help="free notes")
        child.add_argument("--score", type=int, help="feature score")
        child.add_argument("--design", help="the feature's design doc (repo-relative or absolute)")

    rc_name = "the RC as vNNN (default: the current one)"
    rc_command("new", cmd_rc_new, "create the first RC, or the next one; refused while one is unfinished")
    p = rc_command("adopt", cmd_rc_adopt, "convert an old-format RC (no front matter) and commit")
    p.add_argument("rc", help="the old-format RC as vNNN")
    p = rc_command("show", cmd_rc_show, "print an RC: items, the inbox in full, last run")
    p.add_argument("--rc", help=rc_name)
    p.add_argument("--json", action="store_true", help="print the front matter as JSON")
    p.add_argument(
        "--open-at",
        dest="open_at",
        metavar="REF",
        help="print as a JSON list every RC not finished in releases/ of git REF",
    )
    p.add_argument(
        "--open",
        action="store_true",
        help="print --open-at's list on the ref the open RC is read from (its rc/vNNN or the "
        "default branch)",
    )
    p = rc_command("next", cmd_rc_next, "print the step of the seat's loop the open RC needs now")
    p.add_argument("--json", action="store_true", help="print rc, step, text and seat_can_do")
    rc_command(
        "cut",
        cmd_rc_cut,
        "cut rc/vNNN of an open RC opened before the RC-branch model (checkout on the default "
        "branch at its tip)",
    )
    p = rc_command("add", cmd_rc_add, "add an item, or accept an inbox entry")
    p.add_argument("title", nargs="?", help="the item's title")
    item_flags(p, "the item's branch or merge sha")
    p.add_argument(
        "--fix-of",
        dest="fix_of",
        metavar="RUN",
        help="the qg run of this RC whose failure the item fixes (needed once the RC is launched)",
    )
    p.add_argument(
        "--hotfix",
        metavar="WHY",
        help="an urgent fix that no run of this RC found, with its reason (allowed once launched)",
    )
    p.add_argument("--from-inbox", dest="from_inbox", type=int, help="accept inbox entry N")
    p.add_argument(
        "--into",
        type=int,
        metavar="M",
        help="with --from-inbox N: add entry N's branch to item M instead of a new item",
    )
    p.add_argument(
        "--next",
        action="store_true",
        help="refused: one RC at a time, later work waits in the inbox",
    )
    p.add_argument("--rc", help=rc_name)
    p = rc_command("rm", cmd_rc_rm, "drop an item (it stays listed) or an inbox entry")
    p.add_argument("id", nargs="?", type=int, help="the item's id")
    p.add_argument("--inbox", type=int, help="drop inbox entry N instead")
    p.add_argument("--reason", help="why")
    p.add_argument("--rc", help=rc_name)
    p = rc_command(
        "defer", cmd_rc_defer, "defer an inbox entry, or carried P2/P3 findings, to the next RC"
    )
    p.add_argument("number", type=int, nargs="?", help="the inbox entry's number")
    p.add_argument(
        "--carried", metavar="ID[,ID...]", help="defer the carried rows naming these ids"
    )
    p.add_argument("--why", help="with --carried: why they wait for the next RC")
    p = rc_command("move", cmd_rc_move, "send an item back to the inbox, recorded in deferred")
    p.add_argument("id", type=int, help="the item's id")
    p.add_argument("--reason", help="why it waits (default: back to the inbox)")
    p.add_argument("--rc", help=rc_name)
    p = rc_command("set", cmd_rc_set, "set FIELD VALUE pairs of an item or a blocking row")
    p.add_argument(
        "words",
        nargs="+",
        metavar="[ID] FIELD VALUE",
        help=f"item ID then {', '.join(rc.SETTABLE)}; with --blocking N: "
        f"{', '.join(rc.BLOCKING_SETTABLE)}",
    )
    p.add_argument("--blocking", type=int, metavar="N", help="set blocking row N instead")
    p.add_argument("--rc", help=rc_name)
    p = rc_command("propose", cmd_rc_propose, "propose an item into the inbox (any session)")
    p.add_argument("title", help="the item's title")
    item_flags(p, "the item's branch (default: the current branch, none with --finding)")
    p.add_argument("--finding", help="finding id(s), comma-joined: files a no-qa finding entry")
    p.add_argument("--source", help="with --finding: who found it (`nightly DATE`, `dream DATE`)")
    p = rc_command(
        "open", cmd_rc_open, "declare what an item leaves open: it blocks its merge (any session)"
    )
    p.add_argument("id", type=int, help="the item's id")
    p.add_argument("text", help="what stays open")
    p = rc_command("handoff", cmd_rc_handoff, "hand an item's TODO section to its project session")
    p.add_argument("id", type=int, help="the item's id")
    p.add_argument("--brief", help="a file whose text goes in front of the item's TODO section")
    p.add_argument("--rc", help=rc_name)
    p = rc_command("review", cmd_rc_review, "list the RC's problems without an LLM; exit 1 on any")
    p.add_argument("--rc", help=rc_name)
    p = rc_command("launch", cmd_rc_launch, "queue the RC's release on its rc/vNNN tip")
    p.add_argument("--env", choices=config.ENVS, default="prod", help="env the release judges")
    p.add_argument("--label", help="who asks, shown to other requesters of a batch_only repo")
    p.add_argument(
        "--base",
        metavar="SHA",
        help="the commit the change is measured from (default: the deploy the previous RC "
        "recorded, else qg's last deploy to --env); a fixing RC keeps the base of its launch",
    )
    p.add_argument("--rc", help=rc_name)
    p = rc_command(
        "reopen", cmd_rc_reopen, "take a verifying or fixing RC back to open, so new items enter"
    )
    p.add_argument("--why", required=True, metavar="TEXT", help="why, recorded under Decisions")
    p.add_argument("--rc", help=rc_name)
    p = rc_command("sync", cmd_rc_sync, "record the last run's verdict and triage its findings")
    p.add_argument("--rc", help=rc_name)
    p = rc_command("close", cmd_rc_close, "close the RC with its deploy, or abandon it")
    p.add_argument("--deployed", metavar="SHA", help="the deployed commit; with --env")
    p.add_argument("--env", choices=config.ENVS, help="the env it was deployed to")
    p.add_argument("--abandon", metavar="REASON", help="abandon the RC, with why")
    p.add_argument("--rc", help=rc_name)
    p = rc_command("fold", cmd_rc_fold, "fold an open RC into the oldest unfinished one")
    p.add_argument("rc", help="the open RC as vNNN")

    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point of `qg`; the runner's own `_execute <run>` call bypasses the parser."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) == 2 and arguments[0] == "_execute":
        proc.name_process("qg-executor")
        return executor.execute(queue.resolve(arguments[1]))
    args = build_parser().parse_args(arguments)
    return args.handler(args)
