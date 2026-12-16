"""`qg lite`: the cheap inner loop. A foreground check of one commit with the deterministic stages
only (static commands, the rules ratchet, the affected tests that need no database), in a detached
worktree with the cached dependencies and no Postgres, stack or agent. Its last line is GREEN only
when a test ran and nothing failed; the mutant hunt is off unless the caller asks for it.

It never enters the queue and writes nothing under runs/, so no `qg check`, reuse or report can
ever read it: it gives no deploy verdict. At most SLOTS run at once machine-wide, with the lanes
exactly as verify.json configures them.
"""

import fcntl
import fnmatch
import json
import os
import shutil
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import FrameType

from qg import (
    admission,
    affected,
    checkers,
    config,
    git,
    inplace,
    mutants,
    paths,
    proc,
    rc,
    rules,
    stages,
)
from qg.config import Config
from qg.probe import scratch
from qg.sandbox import Sandbox, install_deps, venv_for
from qg.util import human, now_iso, read_tail

SLOTS = 2
PREFIX = "lite-"
KEEP_SECONDS = 86400
MUTANT_MINUTES = 2
TAIL_LINES = 20
PASSED, FAILED, SKIPPED, INFO = "passed", "failed", "skipped", "info"
PROVING = ("static", "rules")


@dataclass(frozen=True)
class Step:
    """One line of the outcome: the step, its status, a summary, what to fix, its time and,
    for the rules step, each violation as `path:line rule-id`."""

    name: str
    status: str
    summary: str
    lines: tuple[str, ...] = ()
    seconds: float = 0.0
    hits: tuple[str, ...] = ()


@dataclass(frozen=True)
class LedgerStep:
    """One step of a lite as its ledger line keeps it: its name, status and seconds, and the
    rules step's violations as `path:line rule-id`."""

    name: str
    status: str
    seconds: float
    hits: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LedgerRecord:
    """One lite as the durable ledger keeps it: what it checked, when and for how long, its
    verdict (green, red or interrupted), why no test ran when none did (a green one then
    printed NO TEST RAN), its steps, and the agent it ran with that agent's cost (none: lite
    runs no agent)."""

    id: str
    repo: str
    ref: str
    sha: str
    base: str
    started: str
    seconds: float
    verdict: str
    failed: list[str]
    steps: list[LedgerStep] = field(default_factory=list)
    no_test: str = ""
    agent: str = "none"
    agent_cost_usd: float = 0.0


def _record(entry: LedgerRecord) -> None:
    """Appends `entry` to paths.LITE_LEDGER as one JSON line, in one O_APPEND write."""
    line = (json.dumps(asdict(entry)) + "\n").encode()
    fd = os.open(paths.LITE_LEDGER, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def shortfall(repo: str, sha: str, shipped: str) -> str:
    """Returns why the newest finished lite of commit `sha` of canonical repository `repo` does
    not prove what `sha` adds to the deployed `shipped`: none ran, it was red, no test ran, or it
    measured from a commit `shipped` does not hold; empty when it does."""
    lines = paths.LITE_LEDGER.read_text().splitlines() if paths.LITE_LEDGER.exists() else []
    mine = [r for r in map(json.loads, lines) if (r["repo"], r["sha"]) == (repo, sha)]
    ended = [r for r in mine if r["verdict"] != "interrupted"]
    if not ended:
        return f"no `qg lite` of {sha[:12]}"
    last = ended[-1]
    if last["verdict"] != "green":
        return f"`qg lite` of {sha[:12]} is RED: {', '.join(last['failed'])}"
    if last.get("no_test"):
        return f"`qg lite` of {sha[:12]} ran no test: {last['no_test']}"
    if not git.is_ancestor(repo, last["base"], shipped):
        return f"`qg lite` measured from {last['base'][:12]}, past the last deploy {shipped[:12]}"
    return ""


def _cancel(signum: int, frame: FrameType | None) -> None:
    """SIGTERM and SIGINT handler: later signals are ignored and the first raises Cancelled."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise proc.Cancelled


@contextmanager
def _slot() -> Iterator[int]:
    """Holds one of the SLOTS machine-wide lite locks, waiting while all are taken; yields it."""
    paths.LITE.mkdir(parents=True, exist_ok=True)
    began, told = time.monotonic(), False
    while True:
        for index in range(SLOTS):
            handle = (paths.LITE / f"slot-{index}.lock").open("a")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                continue
            waited = time.monotonic() - began
            print(f"slot      {index + 1} of {SLOTS} (waited {human(waited)})", flush=True)
            try:
                yield index
            finally:
                handle.close()
            return
        if not told:
            print(f"waiting for a lite slot: {SLOTS} lite checks run at once", flush=True)
            told = True
        time.sleep(admission.POLL_SECONDS)


def _sweep() -> None:
    """Removes what lite checks older than a day left under the lite directory."""
    for entry in paths.LITE.iterdir():
        if entry.name.startswith(PREFIX) and time.time() - entry.stat().st_mtime > KEEP_SECONDS:
            shutil.rmtree(entry)


def keeps(cfg: Config, name: str) -> bool:
    """Tells whether test path `name` is one `lite.tests` lists as needing no database."""
    assert cfg.lite is not None
    return not cfg.lite.tests or any(fnmatch.fnmatchcase(name, g) for g in cfg.lite.tests)


def view(cfg: Config) -> Config:
    """Returns `cfg` whose affected.backend runs `lite.command` on the tests lite may run only."""
    backend, lite = cfg.affected.backend, cfg.lite
    assert backend is not None and lite is not None

    def kept(tests: tuple[str, ...]) -> tuple[str, ...]:
        """Returns the tests of `tests` that need no database."""
        return tuple(name for name in tests if keeps(cfg, name))

    narrowed = replace(
        backend,
        command=lite.command,
        always=kept(backend.always),
        all_tests=kept(backend.all_tests),
        map=tuple(replace(entry, tests=kept(entry.tests)) for entry in backend.map),
    )
    return replace(cfg, affected=replace(cfg.affected, backend=narrowed))


def _tail(log: Path, start: int) -> tuple[str, ...]:
    """Returns the last lines `log` got after offset `start`, without terminal colours."""
    text = stages.ANSI.sub("", read_tail(log, start))
    return tuple(line for line in text.splitlines() if line.strip())[-TAIL_LINES:]


def static_step(box: Sandbox, cfg: Config) -> Step:
    """Runs stages.static one command at a time, stopping at the first that fails."""
    templates = cfg.command_stages.get("static", ())
    if not templates:
        return Step("static", SKIPPED, "verify.json has no stages.static")
    log = box.run_dir / "logs" / "static.log"
    for template in templates:
        start = log.stat().st_size if log.exists() else 0
        result = stages.run_commands(box, cfg, "static", (template,), [], [], log)
        if result.status == FAILED:
            summary = f"`{template}`: {result.summary}"
            return Step("static", FAILED, summary, tuple(result.failures) or _tail(log, start))
    return Step("static", PASSED, f"{len(templates)} command(s) ok")


def rules_step(box: Sandbox, cfg: Config, base: str) -> Step:
    """Runs the architecture rules ratchet of `base..sha` in the static lane's scope and logs
    each violation to logs/rules.log; with `rules.enforce` off they are shown but never fail."""
    if cfg.rules is None:
        return Step("rules", SKIPPED, "verify.json has no rules: section")
    verdict = rules.check(
        box.repo,
        cfg.rules,
        base,
        box.sha,
        lambda argv: box.wrap("static", argv),
        cfg.timeouts["static"] * 60,
        box.run_dir,
    )
    lines = tuple(str(hit) for hit in verdict.regressions)
    hits = tuple(f"{hit.path}:{hit.line} {hit.rule}" for hit in verdict.regressions)
    log = box.run_dir / "logs" / "rules.log"
    log.write_text("".join(f"{line}\n" for line in (*lines, verdict.summary)))
    if verdict.passed:
        return Step("rules", PASSED, verdict.summary)
    if not cfg.rules.enforce:
        return Step("rules", INFO, f"{verdict.summary} (advisory)", lines, hits=hits)
    return Step("rules", FAILED, verdict.summary, lines, hits=hits)


def checkers_step(box: Sandbox, base: str) -> Step:
    """Lists how `base..sha` weakens a checker; it only informs."""
    items = checkers.listed(box.repo, base, box.sha)
    if not items:
        return Step("checkers", PASSED, "no checker weakened")
    return Step("checkers", INFO, f"{len(items)} weakening(s) (advisory)", tuple(map(str, items)))


def tests_step(box: Sandbox, cfg: Config, changed: list[str]) -> Step:
    """Runs the affected tests of `changed` that need no database, with `lite.command`; a
    changed test module counts wherever `affected.backend.all` keeps the tests."""
    if cfg.lite is None:
        return Step("tests", SKIPPED, "not configured for lite: add `lite:` to verify.json")
    if cfg.affected.backend is None:
        return changed_tests_step(box, cfg, changed)
    narrowed = view(cfg)
    assert narrowed.affected.backend is not None
    found = affected.backend(
        narrowed.affected,
        changed,
        lambda name: keeps(cfg, name) and (box.src / name).exists(),
        roots=cfg.affected.backend.all_tests,
    )
    problems = [problem for problem in found.problems if problem != affected.NONE_SELECTED]
    if problems:
        return Step("tests", FAILED, "; ".join(problems))
    if not found.labels:
        return Step("tests", SKIPPED, "no affected test that needs no database")
    log = box.run_dir / "logs" / "tests.log"
    result = stages.run_commands(box, narrowed, "backend", tuple(found.commands), [], [], log)
    lines = tuple(result.failures) or (_tail(log, 0) if result.status == FAILED else ())
    notes = "".join(f"; {note}" for note in found.notes)
    summary = f"{len(found.labels)} test path(s): {result.summary}{notes}"
    return Step("tests", result.status, summary, lines)


def changed_tests_step(box: Sandbox, cfg: Config, changed: list[str]) -> Step:
    """Runs the test files of `lite.test_files` that the commit changes, with `lite.command`."""
    assert cfg.lite is not None
    tests = [
        name
        for name in affected.changed_tests(changed, cfg.lite.test_files)
        if keeps(cfg, name) and (box.src / name).exists()
    ]
    if not tests:
        return Step("tests", SKIPPED, "the commit changes no test file")
    log = box.run_dir / "logs" / "tests.log"
    command = affected.render(cfg.lite.command, tests, cfg.lite.each)
    result = stages.run_commands(box, cfg, "backend", (command,), [], [], log)
    lines = tuple(result.failures) or (_tail(log, 0) if result.status == FAILED else ())
    return Step("tests", result.status, f"{len(tests)} test file(s): {result.summary}", lines)


def mutants_step(box: Sandbox, cfg: Config, tests: Step) -> Step:
    """Runs the mutant hunt on the added lines, bounded to MUTANT_MINUTES; it only informs."""
    if cfg.mutants is None:
        return Step("mutants", SKIPPED, "verify.json has no mutants: section")
    if cfg.lite is None:
        return Step("mutants", SKIPPED, "needs lite: to pick the tests each mutant runs")
    if tests.status != PASSED:
        return Step("mutants", SKIPPED, "only after the tests passed")
    minutes = min(MUTANT_MINUTES, cfg.mutants.time_limit_minutes)
    bounded = replace(view(cfg), mutants=replace(cfg.mutants, time_limit_minutes=minutes))
    note = mutants.hunt(box, bounded)
    return Step("mutants", INFO, note or "no added line to mutate")


def _show(step: Step) -> Step:
    """Prints one step: status, summary and time, then what to fix, indented; returns it."""
    print(f"{step.name:<9} {step.status:<8} {step.summary}  ({human(step.seconds)})", flush=True)
    for line in step.lines:
        print(f"    {line}", flush=True)
    return step


def _step(name: str, action: Callable[[], Step]) -> Step:
    """Runs, times and prints one step; a crash of its machinery is that step failing, so the
    other steps still run."""
    began = time.monotonic()
    try:
        step = action()
    except proc.Cancelled:
        raise
    except (Exception, SystemExit) as exc:
        step = Step(name, FAILED, f"could not run: {exc or repr(exc)}")
    return _show(replace(step, seconds=time.monotonic() - began))


def _header(where: str, ref: str, sha: str, base: tuple[str, str], changed: list[str]) -> None:
    """Prints what is checked: the commit, the range from its base and why, the changed file
    count, and a dirty worktree's changes left out."""
    print(
        f"qg lite {sha[:12]} ({git.branch_of(where, ref)}) checks {base[0][:12]}..{sha[:12]}, "
        f"{base[1]}: {len(changed)} changed file(s)"
    )
    top = inplace.toplevel(where)
    if top and inplace.head(top) == sha and inplace.dirty(top):
        print("note      the worktree has uncommitted changes: lite checks only the commit")


def _check(
    box: Sandbox, cfg: Config, base: str, changed: list[str], done: list[Step], hunt: bool
) -> None:
    """Installs the cached dependencies, then runs the steps one after the other, appending
    each to `done` as it ends, the mutant hunt only with `hunt`; a failed install is a failed
    setup step and nothing else runs."""
    began = time.monotonic()
    try:
        install_deps(box, cfg, box.run_dir / "logs" / "setup.log", cfg.timeouts["setup"] * 60)
    except proc.Cancelled:
        raise
    except (Exception, SystemExit) as exc:
        done.append(_show(Step("setup", FAILED, str(exc), seconds=time.monotonic() - began)))
        return
    notes = "; ".join(box.notes) or "no dependencies"
    done.append(_show(Step("setup", PASSED, notes, seconds=time.monotonic() - began)))
    done.append(_step("static", lambda: static_step(box, cfg)))
    done.append(_step("rules", lambda: rules_step(box, cfg, base)))
    done.append(_step("checkers", lambda: checkers_step(box, base)))
    tests = _step("tests", lambda: tests_step(box, cfg, changed))
    done.append(tests)
    if hunt:
        done.append(_step("mutants", lambda: mutants_step(box, cfg, tests)))


def untested(steps: list[Step]) -> str:
    """Returns why no test ran in `steps`, empty when one did or when a step failed."""
    tests = [step for step in steps if step.name == "tests"]
    if any(step.status == FAILED for step in steps) or not tests or tests[0].status == PASSED:
        return ""
    return tests[0].summary


def verdict_line(steps: list[Step]) -> str:
    """Returns the verdict the last line prints for `steps`: RED with the failed steps, GREEN
    when a test ran and nothing failed, else NO TEST RAN with the reason and what did pass."""
    failed = [step.name for step in steps if step.status == FAILED]
    if failed:
        return f"RED: {', '.join(failed)} failed"
    reason = untested(steps)
    if not reason:
        return "GREEN"
    proved = [step.name for step in steps if step.status == PASSED and step.name in PROVING]
    return f"NO TEST RAN: {reason}; only {' and '.join(proved) or 'nothing'} passed"


def measured(repo: str, sha: str, since: str) -> tuple[tuple[str, str], list[str]]:
    """Returns the commit `qg lite` measures `sha` of canonical repository `repo` from with how
    it was chosen (git.lite_base), and the paths the change touches (git.change_paths); in a
    release repo both take the open RC's `rc/vNNN` as the branch the change lands on."""
    open_rc = rc.open_branch(Path(repo))
    base = git.lite_base(repo, sha, since, open_rc)
    return base, git.change_paths(repo, base[0], sha, open_rc)


def run(where: str, ref: str, since: str = "", hunt: bool = False) -> int:
    """Checks commit `ref` of the repository at `where` from `since` (default: see
    measured), with the mutant hunt only when `hunt`; returns 1 when a step failed, else 0,
    its last line saying GREEN only when a test ran. Once its checks began, it appends its
    record to paths.LITE_LEDGER however it ends."""
    began, started = time.monotonic(), now_iso()
    signal.signal(signal.SIGTERM, _cancel)
    signal.signal(signal.SIGINT, _cancel)
    proc.lower_priority()
    sha = git.resolve_commit(where, ref)
    repo = git.canonical_repo(where)
    loaded = config.load(repo, sha)
    cfg = loaded.config
    base, changed = measured(repo, sha, since)
    _header(where, ref, sha, base, changed)
    print(f"config    {loaded.ref} @ {loaded.ref_sha[:12]}")
    if loaded.branch_differs:
        print(f"note      {config.VERIFY_PATH} changed in this branch: not used")
    lite_id = f"{PREFIX}{paths.new_run_id()}"
    home = paths.LITE / lite_id
    with _slot():
        _sweep()
        (home / "logs").mkdir(parents=True)
        steps: list[Step] = []
        verdict = "red"
        try:
            with scratch(repo, sha, home / "src") as src:
                box = Sandbox(
                    run_id=lite_id,
                    repo=repo,
                    sha=sha,
                    src=src,
                    run_dir=home,
                    venv=venv_for(src, cfg),
                    db=cfg.postgres.db if cfg.postgres else None,
                    ports={},
                    limits=cfg.resources.lanes,
                    base=base[0],
                )
                _check(box, cfg, base[0], changed, steps, hunt)
            verdict = "red" if any(step.status == FAILED for step in steps) else "green"
        except proc.Cancelled:
            verdict = "interrupted"
            raise
        finally:
            proc.stop_lanes(lite_id)
            failed = [step.name for step in steps if step.status == FAILED]
            _record(
                LedgerRecord(
                    id=lite_id,
                    repo=repo,
                    ref=ref,
                    sha=sha,
                    base=base[0],
                    started=started,
                    seconds=round(time.monotonic() - began, 2),
                    verdict=verdict,
                    failed=failed,
                    steps=[
                        LedgerStep(s.name, s.status, round(s.seconds, 2), list(s.hits))
                        for s in steps
                    ],
                    no_test=untested(steps) if verdict == "green" else "",
                )
            )
    took = human(time.monotonic() - began)
    said = verdict_line(steps)
    print(f"{said} ({took}; lite gives no deploy verdict: `qg verify` runs the gate)")
    print(f"logs      {home / 'logs'}")
    return 1 if failed else 0
