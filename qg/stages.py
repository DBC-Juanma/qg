"""Stages S1-S4: commands run with the run's environment, per-stage logs, timeouts, summaries."""

import fnmatch
import json
import math
import os
import re
import shlex
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from qg import affected, git, inplace, paths, proc, reports
from qg.config import HUNT_RERUN_MINUTES, HUNT_RERUNS, Battery, Config, Reader
from qg.queue import CommandRun
from qg.sandbox import Sandbox
from qg.strictyaml import load_yaml
from qg.util import die, fill, read_tail

MAX_FAILURES = 30
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
PYTEST_FINAL = re.compile(
    r"^(?:=+ )?((?:\d+ [A-Za-z]+(?:, \d+ [A-Za-z]+)*)|no tests ran) in ([0-9.]+)s"
    r"(?: \([0-9:]+\))?(?: =+)?\s*$",
    re.MULTILINE,
)
VITEST_TESTS = re.compile(r"^\s*Tests\s+(\d.*?)\s*$", re.MULTILINE)
PLAYWRIGHT_COUNT = re.compile(
    r"^\s+(\d+) (passed|failed|flaky|skipped|interrupted|did not run)\b(?: \([^)]*\))?\s*$",
    re.MULTILINE,
)
PLAYWRIGHT_NAME = re.compile(r"^\s+\[[^\]]+\] › \S.*$")
PYTEST_FAILURE = re.compile(r"^(?:FAILED|ERROR) \S.*$", re.MULTILINE)
VITEST_FAILURE = re.compile(r"^\s*FAIL\s+(\S.*)$", re.MULTILINE)
CARGO_RESULT = re.compile(
    r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored;", re.MULTILINE
)
CARGO_FAILURE = re.compile(r"^test (\S.*?) \.\.\. FAILED$", re.MULTILINE)
PLAYWRIGHT_TOOK = re.compile(
    r"^\s+[✓✘]\s+\d+ (\[[^\]]+\] › (\S+?):\d+:\d+ › .*?)(?: \(retry #\d+\))?"
    r" \((\d+(?:\.\d+)?)(ms|s|m)\)\s*$"
)
UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0}
PLAYWRIGHT_SLACK = 1.5
PLAYWRIGHT_BOOT_MINUTES = 5


@dataclass(frozen=True)
class Parsed:
    """What a test runner printed at the end of one command."""

    summary: str
    failures: list[str]
    tool: str | None
    passed: int
    failed: int
    skipped: int


@dataclass(frozen=True)
class Selection:
    """The Playwright specs to run and the flows of the surface map entries that selected them."""

    specs: list[str]
    flows: list[str]
    commands: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class StageResult:
    """Outcome of one stage: status, one-line summary, failing tests and what each command did;
    `results` holds the outcome of every item it ran (reports)."""

    status: str
    summary: str
    failures: list[str]
    commands: list[CommandRun]
    specs: list[str]
    flows: list[str]
    flakes: dict[str, str] = field(default_factory=dict)
    outcomes: dict[str, str] = field(default_factory=dict)
    results: dict[str, str] = field(default_factory=dict)


def _count(counts: str, word: str) -> int:
    """Returns the number in front of `word` inside a counts string, 0 when absent."""
    found = re.search(rf"(\d+) {word}\b", counts)
    return int(found.group(1)) if found else 0


def _playwright_failures(text: str) -> list[str]:
    """Returns the failed test names Playwright lists under its final '<n> failed' line."""
    failures = []
    collecting = False
    for line in text.splitlines():
        counts = PLAYWRIGHT_COUNT.match(line)
        if counts:
            collecting = counts.group(2) == "failed"
        elif collecting and PLAYWRIGHT_NAME.match(line):
            failures.append(f"FAILED {line.strip().rstrip('─ ')}")
    return failures


def parse_output(raw: str) -> Parsed:
    """Reads pytest, vitest, Playwright and cargo test summaries and failing tests out of command
    output. cargo prints one result per test binary: their counts are added."""
    text = ANSI.sub("", raw)
    summaries: list[str] = []
    tool: str | None = None
    passed = failed = skipped = 0
    pytest_lines = list(PYTEST_FINAL.finditer(text))
    if pytest_lines:
        counts, seconds = pytest_lines[-1].group(1), pytest_lines[-1].group(2)
        summaries.append(f"pytest {counts} in {seconds}s")
        tool = "pytest"
        passed = _count(counts, "passed")
        failed = _count(counts, "failed") + _count(counts, "errors?")
        skipped = _count(counts, "skipped")
    vitest_lines = list(VITEST_TESTS.finditer(text))
    if vitest_lines:
        counts = vitest_lines[-1].group(1)
        summaries.append(f"vitest {counts}")
        if tool is None:
            tool = "vitest"
            passed = _count(counts, "passed")
            failed = _count(counts, "failed")
            skipped = _count(counts, "skipped")
    playwright = {label: int(number) for number, label in PLAYWRIGHT_COUNT.findall(text)}
    if playwright:
        summaries.append(
            "playwright " + ", ".join(f"{n} {label}" for label, n in playwright.items())
        )
        if tool is None:
            tool = "playwright"
            passed = playwright.get("passed", 0) + playwright.get("flaky", 0)
            failed = playwright.get("failed", 0) + playwright.get("interrupted", 0)
            skipped = playwright.get("skipped", 0) + playwright.get("did not run", 0)
    cargo = [tuple(int(n) for n in m.groups()) for m in CARGO_RESULT.finditer(text)]
    if cargo:
        ran, broke, ignored = (sum(column) for column in zip(*cargo, strict=True))
        summaries.append(f"cargo test {ran} passed, {broke} failed, {ignored} ignored")
        if tool is None:
            tool = "cargo"
            passed, failed, skipped = ran, broke, ignored
    failures = [m.group(0) for m in PYTEST_FAILURE.finditer(text)]
    failures += [f"FAILED {m.group(1)}" for m in CARGO_FAILURE.finditer(text)]
    failures += [f"FAIL {m.group(1)}" for m in VITEST_FAILURE.finditer(text)]
    failures += _playwright_failures(text)
    unique = list(dict.fromkeys(failures))
    return Parsed("; ".join(summaries), unique[:MAX_FAILURES], tool, passed, failed, skipped)


@dataclass(frozen=True)
class Surface:
    """One surface-map entry: the path globs it covers, the flows it names and the specs it ties."""

    globs: tuple[str, ...]
    flows: tuple[str, ...]
    specs: tuple[str, ...]


def surfaces(cfg: Config, repo: str, sha: str) -> list[Surface]:
    """Returns the surface-map entries of commit `sha`; empty when no surface map is configured."""
    playwright = cfg.playwright
    if playwright is None or not playwright.surface_map:
        return []
    source = f"{playwright.surface_map}@{sha[:8]}"
    text = git.show(repo, sha, playwright.surface_map)
    if text is None:
        die(f"stages.playwright.surface_map {playwright.surface_map!r} is not in {sha[:8]}")
    entries = load_yaml(text, source)
    reader = Reader(source)
    if not isinstance(entries, list):
        reader.fail("<root>", "expected a list of {paths, flows, specs} entries")
    found = []
    for index, raw in enumerate(entries):
        path = f"[{index}]"
        entry = reader.mapping(raw, path, required=("paths",), optional=("flows", "specs"))
        found.append(
            Surface(
                globs=reader.texts(entry["paths"], f"{path}.paths"),
                flows=reader.texts(entry.get("flows", []), f"{path}.flows"),
                specs=reader.texts(entry.get("specs", []), f"{path}.specs"),
            )
        )
    return found


def touches(surface: Surface, changed: list[str]) -> list[str]:
    """Returns the changed files that match one of the surface's path globs."""
    return [
        name for name in changed if any(fnmatch.fnmatchcase(name, glob) for glob in surface.globs)
    ]


SPEC_SUFFIXES = (".spec.ts", ".spec.js", ".spec.mjs")


def select_specs(
    cfg: Config,
    repo: str,
    sha: str,
    changed: list[str],
    exists: Callable[[str], bool],
    everything: bool = False,
    critical: bool = True,
) -> Selection:
    """Returns the critical specs, every changed spec, and those the surface map ties to the
    `changed` paths (the run's change: base..sha and the branch diff, git.change_paths).
    `critical` False leaves out the critical specs the change does not touch: a chained run
    carries their passes from its link.

    `everything` (the nightly run) takes every entry's specs, changed or not. A critical or mapped
    spec missing from the commit is never dropped silently: it is named in the notes.
    """
    if everything:
        changed = []
    always = list(cfg.playwright.critical) if critical else []
    mapped: list[str] = []
    flows: list[str] = []
    for entry in surfaces(cfg, repo, sha):
        if everything or touches(entry, changed):
            mapped.extend(entry.specs)
            flows.extend(entry.flows)
    edited = [name for name in changed if name.endswith(SPEC_SUFFIXES)]
    named = [*always, *mapped]
    candidates = [*always, *edited, *mapped]
    specs = [spec for spec in dict.fromkeys(candidates) if exists(spec)]
    missing = [spec for spec in dict.fromkeys(named) if spec not in specs]
    notes = (
        (f"{len(missing)} mapped spec(s) not in {sha[:12]}, not run: {', '.join(missing)}",)
        if missing
        else ()
    )
    return Selection(specs, list(dict.fromkeys(flows)), notes=notes)


def select_tests(
    cfg: Config,
    name: str,
    changed: list[str],
    exists: Callable[[str], bool],
    everything: bool = False,
) -> Selection | None:
    """Returns the affected-test selection of the backend or frontend stage, None when not set.

    `changed` is `git diff --name-only base..sha`; the selection's `specs` hold the labels of
    what runs (test paths or per-package vitest modes) and its commands are added to the stage's
    own commands. A stage with no `affected` configuration runs exactly its commands.
    """
    if name == "backend":
        found = affected.backend(cfg.affected, changed, exists, everything)
    elif name == "frontend":
        found = affected.frontend(cfg.affected, changed, exists, everything)
    else:
        return None
    if found is None:
        return None
    return Selection(
        found.labels, [], tuple(found.commands), tuple(found.notes), tuple(found.problems)
    )


def spec_seconds(log: Path, longest: float) -> dict[str, float]:
    """Returns the seconds each spec's tests took in a Playwright log, by the path it printed;
    a test printed many times (retries) counts once at its longest, and a test said to take over
    `longest` seconds (its stage's timeout) is forged and left out."""
    tests: dict[str, tuple[str, float]] = {}
    if not log.is_file():
        return {}
    for line in ANSI.sub("", log.read_text(errors="replace")).splitlines():
        took = PLAYWRIGHT_TOOK.match(line)
        if took:
            seconds = float(took.group(3)) * UNIT_SECONDS[took.group(4)]
            held = tests.get(took.group(1), (took.group(2), 0.0))[1]
            if held <= seconds <= longest:
                tests[took.group(1)] = (took.group(2), seconds)
    found: dict[str, float] = {}
    for spec, seconds in tests.values():
        found[spec] = found.get(spec, 0.0) + seconds
    return found


def playwright_minutes(cfg: Config, specs: list[str], measured: dict[str, float]) -> int:
    """Returns the Playwright stage's limit: its timeout, or the slowest shard's measured minutes
    with slack and boot when more; a spec never measured counts the mean of those measured."""
    floor = cfg.timeouts["playwright"]
    own = {
        spec: next((v for k, v in measured.items() if spec == k or spec.endswith(f"/{k}")), None)
        for spec in specs
    }
    known = [seconds for seconds in own.values() if seconds is not None]
    if not known:
        return floor
    mean = sum(known) / len(known)
    slowest = max(
        sum(mean if own[spec] is None else own[spec] for spec in group)
        for group in split_specs(specs, cfg.playwright.shards)
    )
    return max(floor, math.ceil(slowest / 60 * PLAYWRIGHT_SLACK) + PLAYWRIGHT_BOOT_MINUTES)


def split_specs(specs: list[str], shards: int) -> list[list[str]]:
    """Deals `specs` round-robin into at most `shards` non-empty lists, keeping their order."""
    count = max(1, min(shards, len(specs)))
    return [specs[index::count] for index in range(count)]


def _joined(results: list[StageResult]) -> dict[str, str]:
    """Returns the items of every result merged, none when one failed with no items (killed, cut
    short): the rest would hide the tests it never reported."""
    if any(result.status == "failed" and not result.results for result in results):
        return {}
    return reports.combine(*(result.results for result in results))


def merge_shards(
    results: list[StageResult], specs: list[str], flows: list[str], shards: int
) -> StageResult:
    """Merges the shards' outcomes into the one Playwright stage result.

    The stage fails when any shard failed; failures are the union of the shards' (first seen
    first, capped), `commands` hold every shard's, and the summary adds the test counts and
    names the shards that failed for another reason than failing tests.
    """
    commands = [run for result in results for run in result.commands]
    counts = {
        label: sum(getattr(run, label) for run in commands)
        for label in ("passed", "failed", "skipped")
    }
    failures = list(dict.fromkeys(item for result in results for item in result.failures))
    totals = ", ".join(f"{number} {label}" for label, number in counts.items() if number)
    parts = [f"playwright {totals or 'no tests'} across {len(results)} of {shards} shards"]
    for index, result in enumerate(results, start=1):
        if result.status == "failed" and not any(run.failed for run in result.commands):
            parts.append(f"shard {index}/{len(results)}: {result.summary}")
    status = "failed" if any(result.status == "failed" for result in results) else "passed"
    items = _joined(results)
    return StageResult(
        status, "; ".join(parts), failures[:MAX_FAILURES], commands, specs, flows, results=items
    )


PYTEST_NODE = re.compile(r"^FAILED\s+(\S+::\S+)")
PLAYWRIGHT_SPOT = re.compile(r"›\s*(\S+?\.\w+):(\d+):\d+")
FILE_LINE = re.compile(r"^(.+):\d+$")
SERIAL_MODE = re.compile(
    r"\bdescribe\.serial\b|\bdescribe\.configure\(\s*\{[^}]*\bmode\s*:\s*['\"`]serial['\"`]"
)
ALWAYS = "always fails"
UNRUNNABLE = "not rerunnable"


def rerun_spec(failure: str) -> str | None:
    """Returns what to pass to the runner to run just this failed test, None when unknown.

    A pytest line gives its node id (`tests/x.py::test_y`), a Playwright line `file:line`.
    """
    text = ANSI.sub("", failure).strip()
    node = PYTEST_NODE.match(text)
    if node:
        return node.group(1)
    spot = PLAYWRIGHT_SPOT.search(text)
    return f"{spot.group(1)}:{spot.group(2)}" if spot else None


def serial_mode(source: str) -> bool:
    """Tells whether spec `source` has a `describe.serial` or a serial `describe.configure`."""
    return SERIAL_MODE.search(source) is not None


def serial_spec(src: Path, selected: list[str], spot: str) -> str | None:
    """Returns the `selected` spec of the serial file `spot` (file:line) names, else None."""
    named = FILE_LINE.match(spot)
    if named is None:
        return None
    file = named.group(1)
    found = [spec for spec in selected if spec == file or spec.endswith(f"/{file}")]
    if len(found) != 1:
        return None
    path = src / found[0]
    if not path.is_file() or not os.access(path, os.R_OK):
        return None
    return found[0] if serial_mode(path.read_text(errors="replace")) else None


def _cut_short(spot: str, named: set[str | None]) -> bool:
    """Tells whether a rerun of a serial file failed a test of that file before `spot` (file:line),
    so the chain stopped and `spot` never ran."""
    file, line = spot.rsplit(":", 1)
    return any(
        other is not None
        and other.rsplit(":", 1)[0] == file
        and int(other.rsplit(":", 1)[1]) < int(line)
        for other in named
    )


KNOWN_PREFIX = "known:"


def flake_label(failed: int, runs: int) -> str:
    """Returns `always fails` when every rerun failed, else `flaky N/runs`."""
    return ALWAYS if failed == runs else f"flaky {failed}/{runs}"


def tally(labels: Iterable[str]) -> str:
    """Returns how many of `labels` are each label, every `flaky k/N` counted as `flaky`."""
    counts = Counter(
        "flaky" if label.startswith(("flaky", "intermitente")) else label for label in labels
    )
    return ", ".join(f"{n} {label}" for label, n in counts.items())


def _only_tests_failed(result: StageResult) -> bool:
    """Tells whether a failed stage failed only by the tests it names: every command that exited
    non-zero reported failed tests, and they are as many as the stage lists."""
    exits = all(run.code == 0 or run.failed for run in result.commands)
    return exits and sum(run.failed for run in result.commands) == len(result.failures)


def flake_hunt(sandbox: Sandbox, cfg: Config, result: StageResult) -> StageResult:
    """Re-runs the failed tests of a failed Playwright stage and labels each one.

    The failed tests run `HUNT_RERUNS` times with the stage's own command on the sandbox's
    ports and database. A test of a serial file (serial_spec) depends on the tests before it,
    so its whole file runs instead, as the stage named it; the test is still judged by its own
    file:line, and a rerun that failed an earlier test of its file counts against it, since it
    never ran. A test that failed in every rerun is `always fails`, one that passed
    some `flaky N/3` (N reruns failed). The stage passes when it failed only by the tests
    it names and every rerun of them passed, each one `flaky 0/3`: its failures are
    cleared, the summary and `flakes` keep the labels. Otherwise the stage stays failed.
    """
    specs = {line: rerun_spec(line) for line in result.failures}
    targets = {
        spec: serial_spec(sandbox.src, result.specs, spec) or spec
        for spec in specs.values()
        if spec
    }
    runnable = list(dict.fromkeys(targets.values()))
    labels = {line: UNRUNNABLE for line, spec in specs.items() if not spec}
    clean = bool(runnable)
    hunted = [result.results]
    if runnable:
        failed_runs: dict[str, int] = dict.fromkeys(targets, 0)
        for index in range(1, HUNT_RERUNS + 1):
            log = paths.logs_dir(sandbox.run_id) / f"playwright-hunt{index}.log"
            again = run_commands(
                sandbox,
                cfg,
                "playwright",
                (cfg.playwright.run,),
                runnable,
                result.flows,
                log,
                limit=HUNT_RERUN_MINUTES,
            )
            clean = clean and again.status == "passed"
            hunted.append(again.results)
            named = {rerun_spec(line) for line in again.failures}
            crashed = again.status == "failed" and not again.failures
            for spec in failed_runs:
                stopped = targets[spec] != spec and _cut_short(spec, named)
                failed_runs[spec] += spec in named or crashed or stopped
        labels |= {
            line: flake_label(failed_runs[spec], HUNT_RERUNS)
            for line, spec in specs.items()
            if spec
        }
    summary = f"{result.summary}; flake hunt: {tally(labels.values())}"
    passing = flake_label(0, HUNT_RERUNS)
    items = reports.combine(*hunted)
    if clean and _only_tests_failed(result) and all(v == passing for v in labels.values()):
        return replace(
            result, status="passed", summary=summary, failures=[], flakes=labels, results=items
        )
    return replace(result, summary=summary, flakes=labels, results=items)


def merge_stress(results: list[StageResult], specs: list[str], flows: list[str]) -> StageResult:
    """Merges N full Playwright passes of one tree: every test that failed at least once.

    A test is the same across passes by its rerun spec (its node id or file:line), else by its
    line. Each failed test is labelled `always fails` (failed in every pass) or `flaky
    k/N` (failed in k of the N passes). The stage fails when any pass failed.
    """
    runs = len(results)
    seen: dict[str, str] = {}
    counts: Counter[str] = Counter()
    for result in results:
        for key in dict.fromkeys(rerun_spec(line) or line for line in result.failures):
            counts[key] += 1
        for line in result.failures:
            seen.setdefault(rerun_spec(line) or line, line)
    failures = list(seen.values())[:MAX_FAILURES]
    flakes = {seen[key]: flake_label(counts[key], runs) for key in seen if seen[key] in failures}
    commands = [run for result in results for run in result.commands]
    broken = any(result.status == "failed" for result in results)
    note = tally(flakes.values())
    summary = f"stress {runs} passes: {len(seen)} test(s) failed at least once" + (
        f" ({note})" if note else ""
    )
    status = "failed" if broken else "passed"
    items = _joined(results)
    return StageResult(status, summary, failures, commands, specs, flows, flakes, results=items)


def run_stress(
    sandbox: Sandbox,
    cfg: Config,
    selection: Selection | None,
    passes: int,
    limit: int | None = None,
) -> StageResult:
    """Runs the whole Playwright stage `passes` times on the sandbox and merges the passes."""
    results = [run_stage(sandbox, cfg, "playwright", selection, limit) for _ in range(passes)]
    first = results[0]
    return merge_stress(results, first.specs, first.flows)


def _run_shards(
    sandbox: Sandbox, cfg: Config, specs: list[str], flows: list[str], limit: int | None = None
) -> StageResult:
    """Runs the Playwright specs as shards at once, each on its own ports, database and log."""
    groups = split_specs(specs, cfg.playwright.shards)
    boxes = [sandbox.for_shard(index, cfg.playwright.shards) for index in range(len(groups))]
    results: list[StageResult | None] = [None] * len(groups)
    errors: list[BaseException] = []

    def work(index: int) -> None:
        """Runs one shard; what it raises is handed to the caller after every shard ended."""
        box = boxes[index]
        try:
            (box.shard_dir / "tmp").mkdir(parents=True, exist_ok=True)
            log = paths.logs_dir(box.run_id) / f"playwright-shard{index}.log"
            results[index] = run_commands(
                box,
                cfg,
                "playwright",
                (cfg.playwright.run,),
                groups[index],
                flows,
                log,
                limit=limit,
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=work, args=(i,), name=f"shard-{i}") for i in range(len(groups))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    merged_log = paths.logs_dir(sandbox.run_id) / "playwright.log"
    with merged_log.open("a") as out:
        for index in range(len(groups)):
            shard_log = paths.logs_dir(sandbox.run_id) / f"playwright-shard{index}.log"
            out.write(f"===== shard {index + 1}/{len(groups)}: {len(groups[index])} specs =====\n")
            out.write(shard_log.read_text() if shard_log.exists() else "")
    if errors:
        raise errors[0]
    done = [result for result in results if result is not None]
    return merge_shards(done, specs, flows, cfg.playwright.shards)


def run_stage(
    sandbox: Sandbox,
    cfg: Config,
    name: str,
    selection: Selection | None,
    limit: int | None = None,
) -> StageResult:
    """Runs stage `name`'s commands in the sandbox within `limit` minutes (else its timeout)."""
    specs = selection.specs if selection else []
    flows = selection.flows if selection else []
    if selection and selection.problems:
        return StageResult("failed", "; ".join(selection.problems), [], [], specs, flows)
    if name == "playwright":
        if not specs:
            return StageResult("skipped", "no specs", [], [], [], flows)
        if cfg.playwright.shards > 1:
            return _run_shards(sandbox, cfg, specs, flows, limit)
        templates: tuple[str, ...] = (cfg.playwright.run,)
    else:
        templates = (*cfg.commands(name), *(selection.commands if selection else ()))
    if not templates:
        return StageResult("passed", "no commands", [], [], [], [])
    log = paths.logs_dir(sandbox.run_id) / f"{name}.log"
    return run_commands(sandbox, cfg, name, templates, specs, flows, log, selection, limit)


def run_commands(
    sandbox: Sandbox,
    cfg: Config,
    name: str,
    templates: tuple[str, ...],
    specs: list[str],
    flows: list[str],
    log: Path,
    selection: Selection | None = None,
    limit: int | None = None,
    scope: str | None = None,
) -> StageResult:
    """Runs `templates` in order in the sandbox, logged to `log`, within the stage's time limit.

    The commands run in the systemd scope `scope` when given, else in static's for static, in
    qa_stack's on the QA lane, else in the tests lane's. Every stage but playwright runs
    expendable (proc.expendable), so memory
    pressure kills them before the browser and dev server of a Playwright stage.
    """
    values = {**sandbox.values, "specs": " ".join(shlex.quote(spec) for spec in specs)}
    limit = limit or cfg.timeouts[name]
    deadline = time.monotonic() + limit * 60
    runs: list[CommandRun] = []
    summaries: list[str] = []
    failures: list[str] = []
    items: dict[str, str] = {}
    for index, template in enumerate(templates, start=1):
        where = f"command {index}/{len(templates)}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return StageResult(
                "failed",
                f"timed out after {limit} min before {where}",
                failures,
                runs,
                specs,
                flows,
            )
        command = fill(template, values)
        with log.open("a") as handle:
            handle.write(f"$ {command}\n")
        start = log.stat().st_size
        lane = scope or (
            "qa_stack" if sandbox.lane == "qa" else "static" if name == "static" else "tests"
        )
        argv = sandbox.wrap(lane, proc.shell(command), expendable=name != "playwright")
        found = reports.files(log, index)
        for stale in found.all():
            stale.unlink(missing_ok=True)
        result = proc.run_logged(
            argv,
            cwd=sandbox.src,
            env=reports.environment(sandbox.env, found),
            log=log,
            timeout=remaining,
        )
        reported = reports.read(found, sandbox.src)
        items = reports.combine(items, reported)
        parsed = parse_output(read_tail(log, start))
        runs.append(
            CommandRun(
                command=template,
                code=result.code,
                tool=parsed.tool,
                passed=parsed.passed,
                failed=parsed.failed,
                skipped=parsed.skipped,
                summary=parsed.summary,
            )
        )
        failures = list(dict.fromkeys([*failures, *parsed.failures]))[:MAX_FAILURES]
        if parsed.summary:
            summaries.append(parsed.summary)
        if result.timed_out:
            summary = f"timed out after {limit} min in {where}"
            return StageResult("failed", summary, failures, runs, specs, flows)
        if result.code != 0 and proc.killed_by_oom(result.code, argv):
            summary = f"{where} out of memory in lane {lane} (exit {result.code})"
            return StageResult("failed", summary, failures, runs, specs, flows)
        if result.code != 0:
            summary = f"{where} exited {result.code}" + (
                f": {parsed.summary}" if parsed.summary else ""
            )
            failing = set(reported.values()) - {reports.PASSED, reports.SKIPPED}
            complete = index == len(templates) and bool(failing)
            return StageResult(
                "failed", summary, failures, runs, specs, flows, results=items if complete else {}
            )
    notes = list(selection.notes) if selection else []
    summary = "; ".join([*summaries, *notes]) or f"{len(templates)} command(s) ok"
    return StageResult("passed", summary, failures, runs, specs, flows, results=items)


BATTERY_SKIPPED = "skipped: no agent path changed"
OUTCOMES = ("PASS", "FAIL", "INFRA")
INFRA = "infra"
MISSING = "missing from the rerun's result"
PASSED = "passed"
LABELS_FILE = ".qg-battery-labels.json"


@dataclass(frozen=True)
class Outcome:
    """One scenario of a battery run: PASS, FAIL or INFRA, and why; optionally when it ran
    (ISO times) and the conversation ids it used, which tie its log lines to it."""

    status: str
    reason: str = ""
    started: str = ""
    ended: str = ""
    conversations: tuple[str, ...] = ()


UNKNOWN_DIFF = "no base to diff against"


def battery_paths(battery: Battery, changed: list[str] | None) -> list[str]:
    """Returns the changed paths that match the battery's agent globs; none means it never runs.
    `changed` None is a change whose diff is unknown (no base): it runs, as UNKNOWN_DIFF."""
    if changed is None:
        return [UNKNOWN_DIFF]
    return affected.touching(changed, battery.paths)


RELEASE_UNMAPPED = (
    "skipped: a release runs only the scenarios stages.battery.scenarios maps to the change, "
    "and this project maps none; run them on demand with qg battery <repo> <sha> --scenarios ..."
)


def mapped_scenarios(battery: Battery, changed: list[str] | None) -> list[str]:
    """Returns the scenario ids `battery.scenarios` maps to the `changed` paths, in map order,
    once each; none when nothing is mapped or the diff is unknown (`changed` None)."""
    if changed is None:
        return []
    found = [
        ident
        for glob, ids in battery.scenarios
        if affected.touching(changed, (glob,))
        for ident in ids
    ]
    return list(dict.fromkeys(found))


def release_battery_skip(battery: Battery, changed: list[str] | None) -> str:
    """Returns why a release's battery stage is skipped (its summary), empty when the change
    maps to scenarios. A skipped battery passes: a missing battery never fails a release."""
    if not battery.scenarios:
        return RELEASE_UNMAPPED
    if mapped_scenarios(battery, changed):
        return ""
    touched = battery_paths(battery, changed)
    return (
        f"skipped: no scenario of stages.battery.scenarios maps to the {len(touched)} agent "
        "path(s) changed; run them on demand with qg battery <repo> <sha> --scenarios ..."
    )


ATTEMPTS_FILE = "battery-attempts.jsonl"


def battery_attempt(
    sandbox: Sandbox,
    cfg: Config,
    log: Path,
    died: Callable[[], str],
    check: Callable[[], None] = lambda: None,
    stack_log: Path | None = None,
) -> Callable[[list[str] | None], dict[str, Outcome]]:
    """Returns the attempt run_battery calls: it runs the battery's `run`, or its `rerun` with
    `{scenarios}` the asked ids, on the sandbox in the tests lane, and reads the result file,
    removed before and after so no attempt reads another's. `died` tells why the stack is gone;
    a dead stack raises StackFailure, never a verdict. `check` probes the stack's dependencies and
    raises when one fails; it runs after an attempt that left no result, passed nothing or ran
    under half of the scenarios asked, so no label comes from an attempt on a broken dependency.
    Each attempt that read a result appends to ATTEMPTS_FILE beside `log` the ids it asked, the
    byte ranges it wrote to `log` and `stack_log`, and each scenario's times and conversations,
    which tie a scenario's log lines to it in the report (qg.loop_context)."""
    battery = cfg.battery
    assert battery is not None
    target = sandbox.src / battery.result
    inplace.own(sandbox.owner, target)

    def attempt(ids: list[str] | None) -> dict[str, Outcome]:
        """Runs the whole battery, or the scenarios `ids`, and returns their outcomes."""
        target.unlink(missing_ok=True)
        marks = [_size(log), _size(stack_log)]
        template = battery.run
        if ids is not None:
            template = fill(battery.rerun, {"scenarios": shlex.quote(",".join(ids))})
        run_commands(sandbox, cfg, "battery", (template,), [], [], log, scope="tests")
        gone = died()
        if gone:
            raise proc.StackFailure(f"the battery's stack died: {gone}")
        try:
            try:
                outcomes = read_battery(target)
            except ValueError:
                check()
                raise
        finally:
            target.unlink(missing_ok=True)
        record = {
            "ids": ids,
            "log": [marks[0], _size(log)],
            "stack": [marks[1], _size(stack_log)],
            "scenarios": {
                key: {
                    "started": o.started,
                    "ended": o.ended,
                    "conversations": list(o.conversations),
                }
                for key, o in outcomes.items()
                if o.started or o.conversations
            },
        }
        with (log.parent / ATTEMPTS_FILE).open("a") as handle:
            handle.write(json.dumps(record) + "\n")
        ran = [key for key in outcomes if ids is None or key in ids]
        if not any(o.status == "PASS" for o in outcomes.values()) or (
            ids is not None and len(ran) * 2 < len(ids)
        ):
            check()
        return outcomes

    return attempt


def _size(path: Path | None) -> int:
    """Returns the size in bytes of `path`, 0 when it is None or absent."""
    return path.stat().st_size if path is not None and path.is_file() else 0


def battery_gate(
    sandbox: Sandbox, cfg: Config, log: Path
) -> Callable[[dict[str, object]], tuple[int, list[str]]]:
    """Returns the gate run_battery calls: it writes the labels document to LABELS_FILE in the
    checkout, removed before and after, runs the battery's `gate` with `{labels}` that path on the
    sandbox in the tests lane, logs it, and returns its exit code and non-empty stdout lines."""
    battery = cfg.battery
    assert battery is not None and battery.gate
    target = sandbox.src / LABELS_FILE
    inplace.own(sandbox.owner, target)

    def gate(document: dict[str, object]) -> tuple[int, list[str]]:
        """Runs the gate on `document` and returns its exit code and stdout lines."""
        target.unlink(missing_ok=True)
        target.write_text(json.dumps(document, indent=2))
        values = {**sandbox.values, "labels": shlex.quote(LABELS_FILE)}
        command = fill(battery.gate, values)
        argv = sandbox.wrap("tests", proc.shell(command), expendable=True)
        try:
            done = proc.run(
                argv, cwd=sandbox.src, env=sandbox.env, timeout=cfg.timeouts["battery"] * 60
            )
        finally:
            target.unlink(missing_ok=True)
        with log.open("a") as handle:
            handle.write(f"$ {command}\n{done.stdout}{done.stderr}exit {done.returncode}\n")
        return done.returncode, [line for line in done.stdout.splitlines() if line.strip()]

    return gate


def read_battery(path: Path) -> dict[str, Outcome]:
    """Returns the outcome per scenario id of the result file `path`, a JSON object of
    id -> {status, reason}; raises ValueError when it is absent or malformed."""
    if not path.is_file():
        raise ValueError(f"the battery left no result at {path}")
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: expected an object of scenario id to outcome")
    found = {}
    for key, body in raw.items():
        status = body.get("status") if isinstance(body, dict) else None
        reason = body.get("reason", "") if isinstance(body, dict) else None
        if status not in OUTCOMES or not isinstance(reason, str):
            raise ValueError(f"{path}: scenario {key}: expected status in {OUTCOMES} and a reason")
        started, ended = body.get("started", ""), body.get("ended", "")
        conversations = body.get("conversations", [])
        if not (isinstance(started, str) and isinstance(ended, str)) or not (
            isinstance(conversations, list) and all(isinstance(c, str) for c in conversations)
        ):
            raise ValueError(
                f"{path}: scenario {key}: started and ended are ISO times, conversations a list"
            )
        found[key] = Outcome(status, reason, started, ended, tuple(conversations))
    return found


def battery_label(first: Outcome, reruns: list[Outcome]) -> str:
    """Returns `infra` when the scenario never failed but on infrastructure, else the flake label
    of the reruns that were not INFRA (`always fails` or `flaky k/N`)."""
    judged = [outcome for outcome in reruns if outcome.status != "INFRA"]
    failed = sum(outcome.status == "FAIL" for outcome in judged)
    if not judged or (first.status == "INFRA" and not failed):
        return INFRA
    return flake_label(failed, len(judged))


def repeat_label(outcomes: list[Outcome]) -> str:
    """Returns the label of a scenario run several times: `infra` when it never failed but on
    infrastructure, else `always fails` or `flaky k/N` over the passes that were not INFRA."""
    judged = [outcome for outcome in outcomes if outcome.status != "INFRA"]
    failed = sum(outcome.status == "FAIL" for outcome in judged)
    if not failed:
        return INFRA
    return flake_label(failed, len(judged))


def run_battery(
    battery: Battery,
    changed: list[str] | None,
    attempt: Callable[[list[str] | None], dict[str, Outcome]],
    gate: Callable[[dict[str, object]], tuple[int, list[str]]] | None = None,
    protected_tip: bool = False,
    ids: list[str] | None = None,
    repeat: int = 1,
    why: str = "",
) -> StageResult:
    """Runs the battery when `changed` touches the agent, reruns what did not pass and judges it.
    `ids` runs only those scenarios (a release's mapped ones, an on-demand run's asked ones),
    whatever `changed` touches. `repeat` > 1 runs them that many times and labels each from all
    its passes (`always fails`, `flaky k/N`, `infra`), with no further reruns. `why` says in the
    summary why those ids ran (default: mapped to the agent paths changed).

    `attempt(None)` runs the whole battery, `attempt(ids)` only those scenarios; each returns the
    outcome per scenario. Every scenario that did not pass runs `battery.reruns` more times; a
    rerun that lacks it counts as FAIL. A rerun pass where every scenario is INFRA, and none of
    them ever FAILed, means the infrastructure is down: the remaining reruns are skipped and the
    summary says so. A
    scenario is `always fails`, `flaky k/N` or `infra` (battery_label). The stage fails only by
    `always fails`, and its failures are every such scenario with its reason, the one batch a fix
    starts from; flaky and infra are in the summary.
    With `gate`, it is called with {protected_tip, scenarios: id -> {label, reason}} over every
    scenario of the first attempt (`passed` included) and its exit code is the verdict: nonzero
    fails with each stdout line, or `battery gate exited N` when it printed none. A gate may
    print `known: id1,id2` (the ids its baseline holds; never a failure line): when it exits 0
    but more than half of the scenarios always fail and none of those is among the known ids, the
    stage fails, for a baseline that no longer names the scenarios (renamed ids) judges nothing.
    """
    touched = battery_paths(battery, changed)
    if not touched and ids is None:
        return StageResult("passed", BATTERY_SKIPPED, [], [], [], [])
    first = attempt(ids)
    if not first:
        return StageResult("failed", "the battery's result holds no scenario", [], [], [], [])
    extra = [attempt(ids) for _ in range(repeat - 1)]
    seen: dict[str, list[Outcome]] = {
        key: [more.get(key, Outcome("FAIL", MISSING)) for more in extra] for key in first
    }
    again = [
        key
        for key, outcome in first.items()
        if outcome.status != "PASS" or any(o.status != "PASS" for o in seen[key])
    ]
    ran, down = 0, None
    for _ in range(battery.reruns if again and repeat == 1 else 0):
        answer = attempt(again)
        ran += 1
        for key in again:
            seen[key].append(answer.get(key, Outcome("FAIL", MISSING)))
        history = [o for key in again for o in (first[key], *seen[key])]
        if all(seen[key][-1].status == "INFRA" for key in again) and not any(
            o.status == "FAIL" for o in history
        ):
            down = seen[again[0]][-1].reason
            break
    labels = {
        key: repeat_label([first[key], *seen[key]])
        if repeat > 1
        else battery_label(first[key], seen[key])
        for key in again
    }
    reasons = {
        key: next(
            (o.reason for o in [first[key], *seen[key]] if o.status != "PASS" and o.reason),
            "",
        )
        for key in again
    }
    failures = [f"{key}: {reasons[key]}" for key, label in labels.items() if label == ALWAYS]
    flaky = [
        f"{key} ({label}): {reasons[key]}"
        for key, label in labels.items()
        if label.startswith("flaky")
    ]
    infra = [f"{key}: {reasons[key]}" for key, label in labels.items() if label == INFRA]
    passed = len(first) - len(again)
    scope = f"{len(touched)} agent path(s)"
    if ids is not None:
        scope = f"the {len(ids)} scenario(s) {why or f'mapped to {scope}'} ({', '.join(ids)})"
    parts = [
        f"battery on {scope}: {len(first)} scenario(s), {passed} passed, "
        f"{len(failures)} always fails, {len(flaky)} flaky, {len(infra)} infra "
        + (f"({repeat} passes)" if repeat > 1 else f"({battery.reruns} reruns)")
    ]
    if down is not None and ran < battery.reruns:
        parts.append(
            f"reruns stopped after {ran} of {battery.reruns}: every scenario rerun was infra "
            f"({down})"
        )
    if flaky:
        parts.append(f"flaky: {'; '.join(flaky)}")
    if infra:
        parts.append(f"infra: {'; '.join(infra)}")
    if gate is not None:
        scenarios = {
            key: {"label": labels.get(key, PASSED), "reason": reasons.get(key, "")} for key in first
        }
        code, lines = gate({"protected_tip": protected_tip, "scenarios": scenarios})
        parts.append(f"verdict from the battery gate (exit {code})")
        known = {
            item.strip()
            for line in lines
            if line.startswith(KNOWN_PREFIX)
            for item in line.removeprefix(KNOWN_PREFIX).split(",")
            if item.strip()
        }
        lines = [line for line in lines if not line.startswith(KNOWN_PREFIX)]
        failures = (lines or [f"battery gate exited {code}"])[:MAX_FAILURES] if code else []
        failing = [key for key, label in labels.items() if label == ALWAYS]
        if not code and known and len(failing) * 2 > len(first) and not known.intersection(failing):
            failures = [
                f"battery gate exited 0 but {len(failing)} of {len(first)} scenario(s) always "
                f"fail or did not run and the gate knew none of the failing ids: "
                f"{', '.join(failing)}"
            ][:MAX_FAILURES]
    status = "failed" if failures else "passed"
    outcomes = {key: labels.get(key, PASSED) + f": {reasons.get(key, '')}" for key in first}
    items = {key: reports.battery(labels.get(key, PASSED)) for key in first}
    items |= {key: reports.INFRA for key in ids or () if key not in first}
    return StageResult(status, "; ".join(parts), failures, [], [], [], labels, outcomes, items)
