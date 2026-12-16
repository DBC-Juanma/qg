"""The chain of runs on the open RC's rc/vNNN: a run links to the previous finished run of that RC
whose commit is an ancestor of its own, and each stage runs only what is pending since that link
(the selection of prev_sha..sha plus what the link failed, was flaky or infra); the passes it
does not select again are carried, each with the run that executed it."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath

from qg import config, git, queue, stages
from qg.config import Battery, Config
from qg.queue import Request, RunState

LINKED_STATUSES = ("passed", "failed")
UNLINKED_MODES = (*queue.ON_DEMAND, "phase")
PENDING = ("failed", "flaky", "infra")
CHAINED = ("backend", "frontend", "playwright", "battery")
PYTHON_LOCKS = frozenset({"uv.lock"})
NODE_LOCKS = frozenset({"yarn.lock", "package-lock.json", "pnpm-lock.yaml"})
SPEC_PLACE = re.compile(r":\d+:\d+$")
UNRUN = "chained: nothing pending since run "


@dataclass(frozen=True)
class Link:
    """A chained run's link: the previous run, the paths changed since its commit (`delta`), the
    paths of the whole change from the run's base (`whole`, what a stage running its full
    selection selects from) and the stages the delta forces to that full selection."""

    run: RunState
    delta: list[str]
    whole: list[str]
    full: frozenset[str]


def recorded(run_id: str, stage: str) -> dict[str, str] | None:
    """Returns the per-item outcomes of stage `stage` of finished run `run_id` (results.items)."""
    from qg import results

    return results.items(run_id, stage)


def outcomes(run: RunState, stage: str) -> dict[str, str] | None:
    """Returns the per-item outcomes of stage `stage` of run `run`: none for a stage the chain
    passed unrun (it ran nothing and carried everything), else what `recorded` reads."""
    held = run.stages[stage]
    if held.status == "passed" and held.summary.startswith(UNRUN):
        return {}
    return recorded(run.id, stage)


def open_branch(repo: str) -> str | None:
    """Returns the rc/vNNN branch the open RC of `repo` lives on; None when there is none."""
    name = config.open_ref(repo).removeprefix("refs/heads/")
    return name if config.RC_BRANCH.fullmatch(name) else None


def asked_sha(run: RunState) -> str:
    """Returns the commit run `run` was asked to verify (an audit may have moved its sha)."""
    return run.requested_sha or run.sha


def previous_link(repo: str, branch: str, sha: str) -> RunState | None:
    """Returns the newest passed or failed run of `branch` in `repo` whose asked commit is `sha`
    or an ancestor of it, when `branch` is the open RC's; None otherwise. On-demand and phase runs
    are never links: they run no test stage on the change."""
    if branch != open_branch(repo):
        return None
    links = [
        run
        for run in queue.list_runs()
        if run.repo == repo
        and run.branch == branch
        and run.status in LINKED_STATUSES
        and run.mode not in UNLINKED_MODES
        and git.is_ancestor(repo, asked_sha(run), sha)
    ]
    return max(links, key=lambda run: run.id, default=None)


def delta(repo: str, prev_sha: str, sha: str) -> list[str]:
    """Returns the paths changed between `prev_sha` and `sha`, alone (no branch union)."""
    return git.paths_between(repo, prev_sha, sha)


def pending(prev_run_id: str, stage: str) -> set[str] | None:
    """Returns the items stage `stage` of run `prev_run_id` failed or marked flaky or infra; None
    when that is unknown (the stage did not pass or fail, its items cannot be recovered, or it
    failed with no failing item: a timeout or a crash), so the stage runs its full selection."""
    run = queue.load(prev_run_id)
    held = run.stages.get(stage)
    if held is None or held.status not in LINKED_STATUSES:
        return None
    found = outcomes(run, stage)
    if found is None:
        return None
    failing = {ident for ident, outcome in found.items() if outcome in PENDING}
    if held.status == "failed" and not failing:
        return None
    return failing


def full_stages(cfg: Config, changed: list[str]) -> frozenset[str]:
    """Returns the stages a change of their configuration or dependencies in `changed` makes run
    their full selection: verify.json every one, a Python lockfile backend, a Node lockfile
    frontend and Playwright, the surface map Playwright."""
    if config.VERIFY_PATH in changed:
        return frozenset(CHAINED)
    names = {PurePosixPath(name).name for name in changed}
    full: set[str] = set()
    if names & PYTHON_LOCKS:
        full.add("backend")
    if names & NODE_LOCKS:
        full.update(("frontend", "playwright"))
    if cfg.playwright is not None and cfg.playwright.surface_map in changed:
        full.add("playwright")
    return frozenset(full)


def link_of(request: Request, cfg: Config) -> Link | None:
    """Returns the link of a chained request; None for a run that does not chain."""
    if not request.chain_of:
        return None
    changed = delta(request.repo, request.chain_sha, request.sha)
    return Link(
        queue.load(request.chain_of),
        changed,
        git.change_paths(request.repo, request.base, request.sha),
        full_stages(cfg, changed),
    )


def stage_input(link: Link, stage: str) -> tuple[list[str], set[str] | None]:
    """Returns the paths stage `stage` selects from and its pending items; pending None means the
    stage runs its full selection on the whole change and carries nothing."""
    if stage in link.full:
        return link.whole, None
    found = pending(link.run.id, stage)
    if found is None:
        return link.whole, None
    return link.delta, found


def spec_of(ident: str) -> str:
    """Returns the spec file of a Playwright item id (`[project] › file:line:col › title`)."""
    part = next(part for part in ident.split(" › ") if not part.startswith("["))
    return SPEC_PLACE.sub("", part)


def file_of(stage: str, ident: str) -> str:
    """Returns the file an item id of `stage` lives in."""
    if stage == "backend":
        return ident.split("::")[0]
    if stage == "frontend":
        return ident.split(" > ")[0]
    return spec_of(ident)


def files(stage: str, idents: set[str], tracked: list[str]) -> list[str]:
    """Returns the repository paths of the files of the items `idents` of `stage`, sorted, once
    each: a file the runner names from its own directory (Playwright under `yarn --cwd
    frontend` says `e2e/x.spec.ts`) is the one tracked path in `tracked` that ends with it."""
    return sorted({placed(file_of(stage, ident), tracked) for ident in idents})


def placed(name: str, tracked: list[str]) -> str:
    """Returns `name` when `tracked` holds it, else the one path of `tracked` ending in
    `/name`; `name` itself when there is none or more than one."""
    if name in tracked:
        return name
    ends = [path for path in tracked if path.endswith("/" + name)]
    return ends[0] if len(ends) == 1 else name


def _spec_is(spec: str, label: str) -> bool:
    """Tells whether a spec named by Playwright from its directory is the selected `label`."""
    return label == spec or label.endswith("/" + spec)


def _under(name: str, label: str) -> bool:
    """Tells whether path `name` is `label` or lies under the directory `label`."""
    return name == label or name.startswith(label.rstrip("/") + "/")


def kept(stage: str, selection: stages.Selection | None) -> Callable[[str], bool]:
    """Returns whether an item of `stage` runs again under `selection`: a backend test under a
    selected path, a frontend test of a package that runs, a selected spec. A stage with no
    selection runs its whole commands, so every item runs again."""
    if selection is None:
        return lambda ident: True
    labels = list(selection.specs)
    if stage == "frontend":
        labels = [label.split(": ")[0] for label in labels]
    if stage == "playwright":
        return lambda ident: any(_spec_is(spec_of(ident), label) for label in labels)
    return lambda ident: any(_under(file_of(stage, ident), label) for label in labels)


def carried(prev: RunState, stage: str, runs_again: Callable[[str], bool]) -> dict[str, str]:
    """Returns the items the previous link `prev` passed or carried for `stage` that do not run
    again, each with the run that executed it."""
    found = outcomes(prev, stage) or {}
    earlier = {
        ident: run for ident, run in prev.stages[stage].carried.items() if ident not in found
    }
    own = {ident: prev.id for ident, outcome in found.items() if outcome == "passed"}
    return {ident: run for ident, run in {**earlier, **own}.items() if not runs_again(ident)}


def battery_ids(
    battery: Battery, changed: list[str], waiting: set[str], release: bool
) -> list[str] | None:
    """Returns the scenarios a chained battery runs: those mapped from `changed` and the pending
    `waiting` ones. None (the whole battery) when `changed` touches the agent but maps to no
    scenario outside a release, as an unchained verify would run it."""
    mapped = stages.mapped_scenarios(battery, changed)
    if stages.battery_paths(battery, changed) and not mapped and not release:
        return None
    return list(dict.fromkeys([*mapped, *sorted(waiting)]))
