"""What a fixer needs per failing test or scenario, so no log or conversation must be read: the
check and the turn, the error lines its own log holds, the commits since its last pass (with the
RC rows that name them) and caveats. Built once when a run ends and kept beside its report."""

import fnmatch
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from qg import config, deployed, git, paths, queue, stages
from qg.queue import Request, RunState, StageState
from qg.util import atomic_write

CONTEXT_FILE = "failures.json"
LAST_PASS = "its last pass"
BASE = "the run's base or the last deploy"
SHOWN_ERRORS = 6
SHOWN_COMMITS = 8
SAMPLE_CHARS = 240
SLACK_SECONDS = 2
BACKGROUND_WARNINGS = 10
STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)")
SECONDS_TAKEN = re.compile(r"\((\d+(?:\.\d+)?)s\b")
SEVERE = re.compile(r"\b(?:ERROR|CRITICAL|FATAL)\b|^\s*[\w.]*(?:Error|Exception)(?::|$)")
CODED = re.compile(r"=\w*(?:error|failed|unknown\w*)\b|\b[A-Z]+_ERROR\b|\bUNKNOWN_[A-Z_]+\b")
WARNED = re.compile(r"\b(?:WARNING|WARN)\b")
ID_SHAPE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|\b[0-9a-f]{12,}\b|\d+")
CHECK_TURN = re.compile(r"^(?P<check>[^\s@,]+)@(?P<turn>\d+)$")
SPEC_SPOT = re.compile(r"›\s*(\S+?\.\w+):\d+:\d+")
BLOCK_HEAD = re.compile(r"^\s+\d+\) ")
RC_BRANCH = re.compile(r"^rc/v(\d+)$")
HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
RC_ROW_STARTS = ("|", "## ", "- ")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
RESULT = re.compile(
    r"^\s+(?P<mark>[✓✘-])\s+\d+ (?P<name>\[[^\]]+\] › .+?)(?: \(retry #\d+\))?"
    r"(?: \(\d+(?:\.\d+)?(?:ms|s|m)\))?\s*$"
)
RUNNING = re.compile(r"^Running (\d+) tests? using")
SERVER = "[WebServer] "
TIMED_OUT = "timed out"


@dataclass(frozen=True)
class ErrorLine:
    """One shape of error line a failing item logged: a sample and how many times it appeared."""

    text: str
    count: int


@dataclass(frozen=True)
class LoggedRun:
    """Failed tests (✘, no later pass) of a Playwright log with their error lines, and counts."""

    failed: dict[str, list[ErrorLine]]
    selected: int
    reported: int


@dataclass(frozen=True)
class Failing:
    """One failing test or scenario with what a fixer needs to start."""

    stage: str
    name: str
    label: str
    checks: list[str]
    errors: list[ErrorLine]
    since: str
    since_from: str
    commits: list[str]
    rc_rows: list[str]
    caveats: list[str] = field(default_factory=list)


def load(run_id: str) -> list[Failing] | None:
    """Returns the failing items kept for run `run_id`, None when none were built yet."""
    path = paths.run_dir(run_id) / CONTEXT_FILE
    if not path.is_file():
        return None
    return items(json.loads(path.read_text()))


def items(raw: list[dict]) -> list[Failing]:
    """Returns the failing items of `raw`, as failures.json or report.json's `failing` hold them."""
    return [Failing(**{**item, "errors": [ErrorLine(**e) for e in item["errors"]]}) for item in raw]


def ensure(state: RunState, request: Request) -> list[Failing]:
    """Returns the failing items of finished run `state`, building and keeping them once."""
    found = load(state.id)
    if found is None:
        found = build(state, request)
        atomic_write(
            paths.run_dir(state.id) / CONTEXT_FILE,
            json.dumps([asdict(item) for item in found], indent=2) + "\n",
        )
    return found


def build(state: RunState, request: Request) -> list[Failing]:
    """Returns one item per failing battery scenario and per failing test of the run's stages."""
    cfg = config.parse(request.config, f"request of run {state.id}")
    history = sorted(
        (run for run in queue.list_runs() if run.repo == state.repo and run.id < state.id),
        key=lambda run: run.id,
        reverse=True,
    )
    shipped = deployed.get(state.repo, state.env)
    items: list[Failing] = []
    for name, stage in state.stages.items():
        if name == "battery":
            items += [
                _battery_item(state, cfg, stage, key, label, history, shipped)
                for key, label in stage.flakes.items()
            ]
        elif stage.status == "failed" and name == "playwright":
            logged = logged_run(paths.logs_dir(stage.reused_from or state.id) / "playwright.log")
            if stage.summary.startswith(TIMED_OUT):
                items.append(_timeout_item(stage, logged))
            named = [*stage.failures, *(f"FAILED {test}" for test in logged.failed)]
            items += [
                _test_item(state, cfg, name, failure, history, shipped, logged.failed)
                for failure in dict.fromkeys(named)
            ]
        elif stage.status == "failed" and name in ("backend", "frontend"):
            items += [
                _test_item(state, cfg, name, failure, history, shipped)
                for failure in stage.failures
            ]
    return items


def _timeout_item(stage: StageState, logged: LoggedRun) -> Failing:
    """Builds the item that says a Playwright stage timed out and how many tests had not run."""
    missing = max(0, logged.selected - logged.reported)
    name = f"{missing} of {logged.selected} tests not run" if logged.selected else "no test started"
    return Failing(
        stage="playwright",
        name=name,
        label=TIMED_OUT,
        checks=[stage.summary],
        errors=[],
        since="",
        since_from="",
        commits=[],
        rc_rows=[],
    )


def _battery_item(
    state: RunState,
    cfg: config.Config,
    stage: StageState,
    key: str,
    label: str,
    history: list[RunState],
    shipped: dict | None,
) -> Failing:
    """Builds the item of battery scenario `key`."""
    battery = cfg.battery
    reason = stage.outcomes.get(key, "").partition(": ")[2] or _reason_of(stage, key)
    globs = [glob for glob, ids in battery.scenarios if key in ids] if battery else []
    globs = globs or list(battery.paths if battery else ())
    passed = next(
        (
            run
            for run in history
            if (held := run.stages.get("battery")) is not None
            and held.outcomes.get(key, "").startswith(stages.PASSED)
        ),
        None,
    )
    caveats = []
    if passed is None:
        caveats.append("no earlier run records a pass of it")
    failing_there = _deployed_run(
        history, shipped, lambda run: key in run.stages.get("battery", StageState()).flakes
    )
    if failing_there:
        caveats.append(failing_there)
    since, commits, rows = _commits(state, globs, passed, _base(state, shipped))
    return Failing(
        stage="battery",
        name=key,
        label=label,
        checks=_checks(reason),
        errors=battery_errors(paths.logs_dir(state.id), key),
        since=since,
        since_from=LAST_PASS if passed else BASE,
        commits=commits,
        rc_rows=rows,
        caveats=caveats,
    )


def _reason_of(stage: StageState, key: str) -> str:
    """Returns what the stage's failure line naming `key` says after the last `: `, empty when
    no line names it (a run that kept no outcomes)."""
    named = [line for line in stage.failures if line.startswith(f"{key}: ")]
    return named[0].rpartition(": ")[2] if named else ""


def _checks(reason: str) -> list[str]:
    """Returns the failed checks of a reason, `check (turns 1, 2)` for each `check@turn` item."""
    turns: dict[str, list[str]] = {}
    other = []
    for item in (part.strip() for part in reason.split(",")):
        found = CHECK_TURN.match(item)
        if found:
            turns.setdefault(found["check"], []).append(found["turn"])
        elif item:
            other.append(item)
    shown = [
        f"{check} (turn{'s' if len(nums) > 1 else ''} {', '.join(dict.fromkeys(nums))})"
        for check, nums in turns.items()
    ]
    return shown + other


def _test_item(
    state: RunState,
    cfg: config.Config,
    stage_name: str,
    failure: str,
    history: list[RunState],
    shipped: dict | None,
    logged: dict[str, list[ErrorLine]] | None = None,
) -> Failing:
    """Builds the item of one failing test; `logged` gives error lines when no error block does."""
    spot = SPEC_SPOT.search(failure)
    spec = spot.group(1) if spot else ""
    stage = state.stages[stage_name]
    full = next((name for name in stage.specs if spec and name.endswith(spec)), spec)
    globs = [full] if full else []
    if stage_name == "playwright" and full:
        globs += [
            glob
            for entry in stages.surfaces(cfg, state.repo, state.sha)
            if full in entry.specs
            for glob in entry.globs
        ]
    if stage_name != "playwright":
        path = failure.removeprefix("FAILED ").removeprefix("FAIL ").split("::")[0].split(" ")[0]
        globs = [path] if path else []
    passed = None
    if stage_name != "playwright":
        passed = next(
            (
                run
                for run in history
                if (held := run.stages.get(stage_name)) is not None and held.status == "passed"
            ),
            None,
        )
    elif full:
        passed = next(
            (
                run
                for run in history
                if (held := run.stages.get(stage_name)) is not None
                and (held.status == "passed" or held.failures)
                and TIMED_OUT not in held.summary
                and full in held.specs
                and not any(spec in line for line in held.failures)
            ),
            None,
        )
    caveats = []
    if globs and passed is None:
        caveats.append("no earlier run records a pass of it")
    failing_there = _deployed_run(
        history,
        shipped,
        lambda run: failure in run.stages.get(stage_name, StageState()).failures,
    )
    if failing_there:
        caveats.append(failing_there)
    since, commits, rows = _commits(state, globs, passed, _base(state, shipped))
    errors = []
    if stage_name == "playwright" and spot:
        log = paths.logs_dir(stage.reused_from or state.id) / "playwright.log"
        errors = playwright_errors(log, spot.group(0))
        errors = errors or (logged or {}).get(failure.removeprefix("FAILED "), [])
    head, _, message = failure.partition(" - ")
    return Failing(
        stage=stage_name,
        name=head,
        label="failed",
        checks=[message] if message else [],
        errors=errors,
        since=since,
        since_from=LAST_PASS if passed else BASE,
        commits=commits,
        rc_rows=rows,
        caveats=caveats,
    )


def _deployed_run(
    history: list[RunState], shipped: dict | None, failed: Callable[[RunState], bool]
) -> str:
    """Returns the caveat naming the run of the deployed tree where the item already failed."""
    if not shipped:
        return ""
    for run in history:
        if run.tree == shipped.get("tree") and failed(run):
            return f"already failing on the deployed {shipped['sha'][:12]} (run {run.id})"
    return ""


def _base(state: RunState, shipped: dict | None) -> str:
    """Returns where an item with no recorded pass counts its commits from: the run's base,
    else the last deploy of its env."""
    return state.base or (shipped or {}).get("sha", "")


def _commits(
    state: RunState, globs: list[str], passed: RunState | None, base: str
) -> tuple[str, list[str], list[str]]:
    """Returns where the commits start (the last pass, else `base`), the commits since
    then that touch `globs` (newest first, `<sha> <subject>`, at most SHOWN_COMMITS and a count
    of the rest) and the rows of the RC file that name any of them (`_rc_rows`)."""
    since = passed.sha if passed else base
    if not since or not globs or not git.ref_exists(state.repo, since):
        return since, [], []
    picked = [
        head
        for head, names in git.commit_files(state.repo, since, state.sha)
        if any(fnmatch.fnmatchcase(name, glob) for name in names for glob in globs)
    ]
    extra = len(picked) - SHOWN_COMMITS
    shown = picked[:SHOWN_COMMITS] + ([f"and {extra} more"] if extra > 0 else [])
    return since, shown, _rc_rows(state, [head.split(" ", 1)[0] for head in picked])


def _rc_rows(state: RunState, shas: list[str]) -> list[str]:
    """Returns the rows of the branch's releases/rc-vNNN.md (branch rc/vNNN) that name one of
    the commits `shas`, at most SHOWN_COMMITS: table rows of an old body, item headings and list
    lines of its TODO; empty on any other branch."""
    found = RC_BRANCH.match(state.branch)
    if not found or not shas:
        return []
    text = git.show(state.repo, state.sha, f"releases/rc-v{found.group(1)}.md") or ""
    rows = [
        row.strip()
        for row in text.splitlines()
        if row.startswith(RC_ROW_STARTS)
        and any(
            sha.startswith(token) or token.startswith(sha)
            for token in HEX.findall(row)
            for sha in shas
        )
    ]
    return rows[:SHOWN_COMMITS]


def _stamp(line: str) -> datetime | None:
    """Returns the time a log line starts with, None when it starts with none."""
    found = STAMP.match(line)
    if not found:
        return None
    try:
        moment = datetime.fromisoformat(found.group(1).replace(",", "."))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.astimezone()


def _slice(path: Path, span: list[int]) -> list[str]:
    """Returns the lines of `path` between the byte offsets `span`."""
    if not path.is_file():
        return []
    with path.open("rb") as handle:
        handle.seek(span[0])
        data = handle.read(max(0, span[1] - span[0]))
    return ANSI.sub("", data.decode(errors="replace")).splitlines()


def _windows(lines: list[str], key: str) -> list[tuple[datetime, datetime]]:
    """Returns when scenario `key` ran in one attempt's battery log: each line naming it with a
    `(<N>s` duration ends a window of N seconds at the last time logged before it."""
    found = []
    last: datetime | None = None
    for line in lines:
        last = _stamp(line) or last
        took = SECONDS_TAKEN.search(line)
        if key in line and took and last is not None:
            found.append((last - timedelta(seconds=float(took.group(1))), last))
    return found


def _rank(line: str) -> int:
    """Returns how bad an error line is: 0 an error, or the exception line that ends a
    traceback (its header and frames are not kept), 1 a coded failure, 2 a warning, 3 none."""
    if SEVERE.search(line):
        return 0
    if CODED.search(line):
        return 1
    return 2 if WARNED.search(line) else 3


def _shape(line: str) -> str:
    """Returns a line without its leading time and with ids and numbers blanked."""
    return ID_SHAPE.sub("#", STAMP.sub("", line).strip())


def battery_errors(logs: Path, key: str) -> list[ErrorLine]:
    """Returns the error shapes scenario `key` logged in battery.log and battery-stack.log.

    A line is its own when it names `key` or one of its conversation ids, or falls in one of its
    windows: the start and end times its result gave, else the duration its progress line in
    battery.log gives. Shapes the stack logged before the first attempt (boot) are left out, and
    so is a warning the whole stack log repeats over BACKGROUND_WARNINGS times; the rest are
    ranked errors first, then the rarest in the whole log, at most SHOWN_ERRORS.
    """
    attempts_file = logs / stages.ATTEMPTS_FILE
    if not attempts_file.is_file():
        return []
    attempts = [json.loads(line) for line in attempts_file.read_text().splitlines() if line]
    stack_path, log_path = logs / "battery-stack.log", logs / "battery.log"
    boot = {_shape(line) for line in _slice(stack_path, [0, attempts[0]["stack"][0]])}
    picked: dict[str, list[str]] = {}
    for attempt in attempts:
        battery_lines = _slice(log_path, attempt["log"])
        own = attempt.get("scenarios", {}).get(key, {})
        conversations = own.get("conversations", [])
        windows = _windows(battery_lines, key)
        if own.get("started") and own.get("ended"):
            windows = [(_stamp(own["started"]), _stamp(own["ended"]))]
        for lines in (battery_lines, _slice(stack_path, attempt["stack"])):
            last: datetime | None = None
            for line in lines:
                last = _stamp(line) or last
                inside = last is not None and any(
                    start
                    and end
                    and start - timedelta(seconds=SLACK_SECONDS) <= last
                    and last <= end + timedelta(seconds=SLACK_SECONDS)
                    for start, end in windows
                )
                named = key in line or any(c in line for c in conversations)
                if (inside or named) and _rank(line) < 3 and _shape(line) not in boot:
                    picked.setdefault(_shape(line), []).append(line)
    everywhere: dict[str, int] = {}
    for line in _slice(stack_path, [0, stack_path.stat().st_size if stack_path.is_file() else 0]):
        if _rank(line) < 3:
            everywhere[_shape(line)] = everywhere.get(_shape(line), 0) + 1
    order = sorted(
        (
            shape
            for shape in picked
            if _rank(picked[shape][0]) < 2 or everywhere.get(shape, 0) <= BACKGROUND_WARNINGS
        ),
        key=lambda shape: (_rank(picked[shape][0]), everywhere.get(shape, 0)),
    )
    return [
        ErrorLine(STAMP.sub("", picked[shape][0]).strip()[:SAMPLE_CHARS], len(picked[shape]))
        for shape in order[:SHOWN_ERRORS]
    ]


def playwright_errors(log: Path, spot: str) -> list[ErrorLine]:
    """Returns the error lines of the first failure block of playwright.log whose header names
    `spot` (`› file:line:col`): the lines before its call log that say what was expected."""
    if not log.is_file():
        return []
    lines = ANSI.sub("", log.read_text(errors="replace")).splitlines()
    start = next(
        (i for i, line in enumerate(lines) if BLOCK_HEAD.match(line) and spot in line), None
    )
    if start is None:
        return []
    found: list[str] = []
    for line in lines[start + 1 :]:
        text = line.strip()
        if BLOCK_HEAD.match(line) or text.startswith(("Call log:", "attachment #")):
            break
        if text and not text[0].isdigit() and not text.startswith(("|", ">")):
            found.append(text[:SAMPLE_CHARS])
    return [ErrorLine(text, 1) for text in list(dict.fromkeys(found))[:SHOWN_ERRORS]]


def logged_run(log: Path) -> LoggedRun:
    """Returns the failed tests of playwright.log, each with the error lines logged while it ran."""
    if not log.is_file():
        return LoggedRun({}, 0, 0)
    lines = [
        line.removeprefix(SERVER)
        for line in ANSI.sub("", log.read_text(errors="replace")).splitlines()
    ]
    everywhere: dict[str, int] = {}
    for line in lines:
        if _rank(line) < 3:
            everywhere[_shape(line)] = everywhere.get(_shape(line), 0) + 1
    selected = 0
    reported: set[str] = set()
    passed: set[str] = set()
    windows: dict[str, list[str]] = {}
    window: list[str] = []
    for line in lines:
        running = RUNNING.match(line)
        result = RESULT.match(line)
        if running:
            selected += int(running.group(1))
            window = []
        elif result:
            name = result["name"]
            reported.add(name)
            if result["mark"] == "✓":
                passed.add(name)
            elif result["mark"] == "✘":
                windows.setdefault(name, []).extend(window)
            window = []
        else:
            window.append(line)
    failed = {
        name: _window_errors(window, everywhere)
        for name, window in windows.items()
        if name not in passed
    }
    return LoggedRun(failed, selected, len(reported))


def _window_errors(window: list[str], everywhere: dict[str, int]) -> list[ErrorLine]:
    """Returns the ranked error shapes of one test's window of log lines."""
    picked: dict[str, list[str]] = {}
    for line in window:
        rank = _rank(line)
        if rank < 2 or (rank == 2 and everywhere.get(_shape(line), 0) <= BACKGROUND_WARNINGS):
            picked.setdefault(_shape(line), []).append(line)
    order = sorted(picked, key=lambda shape: (_rank(picked[shape][0]), everywhere.get(shape, 0)))
    return [
        ErrorLine(STAMP.sub("", picked[shape][0]).strip()[:SAMPLE_CHARS], len(picked[shape]))
        for shape in order[:SHOWN_ERRORS]
    ]


def markdown(items: list[Failing]) -> list[str]:
    """Returns the report section that lists each failing item with its context; commits and
    RC rows an earlier item already listed are named by that item, not repeated."""
    if not items:
        return []
    lines = ["", "## What fails and why", ""]
    listed: dict[tuple[str, ...], str] = {}
    for item in items:
        lines.append(f"### {item.stage}: {item.name} ({item.label})")
        lines.append("")
        if item.label == TIMED_OUT:
            lines += [f"- {check}" for check in item.checks] + [""]
            continue
        if item.checks:
            lines.append(f"- fails: {'; '.join(item.checks)}")
        if item.errors:
            lines.append("- error lines it logged:")
            lines += [
                f"  - `{e.text}`" + (f" (x{e.count})" if e.count > 1 else "") for e in item.errors
            ]
        else:
            lines.append("- error lines it logged: none found in its log")
        same = listed.get((item.since, *item.commits)) if item.commits else None
        if not item.since:
            lines.append("- changed: unknown, no earlier pass and no base")
        elif same:
            lines.append(f"- changed since {item.since[:12]} ({item.since_from}): as for {same}")
        else:
            touched = "" if item.commits else " none touch its paths"
            lines.append(f"- changed since {item.since[:12]} ({item.since_from}):{touched}")
            lines += [f"  - {commit}" for commit in item.commits]
            if item.rc_rows:
                lines.append("- RC rows naming those commits:")
                lines += [f"  - {row}" for row in item.rc_rows]
            listed.setdefault((item.since, *item.commits), item.name)
        lines += [f"- caveat: {caveat}" for caveat in item.caveats]
        lines.append("")
    return lines
