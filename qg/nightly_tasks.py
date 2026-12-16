"""The nightly's task list for the next day: one task per distinct failure of the run, read from its
report.json, its stage logs and the repository's history."""

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from qg import git, paths, queue
from qg.util import atomic_write

ALWAYS, FLAKY, INFRA, AUDIT = "always fails", "flaky", "infra", "audit"
SECTIONS = (
    (INFRA, "Infra (the stack or the runner, not the code)"),
    (ALWAYS, "Always fails"),
    (FLAKY, "Flaky"),
    (AUDIT, "Audit"),
)
SUITE = ("static", "backend", "frontend", "playwright", "battery")
ERROR_LINES = 12
BLOCK_LINES = 400
COMMITS_SHOWN = 10
SOURCE = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.(?:py|tsx?|jsx?|mjs|cjs|rs|luau?)\b")
ERROR = re.compile(r"\w+(?:Error|Exception)\b|\bassert\b|Expected|Received|Timeout|✘")
PYTEST_ERROR = re.compile(r"^E\s|^\S+:\d+: \w")
BLOCK_END = re.compile(r"^(?:_+ \S.*\S _+|=+ .* =+)$")
LOCATION = re.compile(r"^\S+:\d+(?::\d+)? ")
TURN = re.compile(r"@\d+")
CRASHED = "stage crashed:"
INFRA_MARK = "infrastructure, not the code"
INFRA_MARKS = (INFRA_MARK, "stack not ready", "stack died")


@dataclass
class Task:
    """One distinct failure: its kind, the check that saw it, what failed and THE ERROR lines."""

    kind: str
    check: str
    names: list[str]
    error: list[str]
    sources: list[str] = field(default_factory=list)
    globs: list[str] = field(default_factory=list)


def _log(run_id: str, check: str) -> Path | None:
    """Returns the stage's own log, None when the run kept none."""
    log = paths.logs_dir(run_id) / f"{check}.log"
    return log if log.is_file() else None


def _lines(log: Path | None) -> list[str]:
    """Returns the log's lines, none when there is no log."""
    return log.read_text(errors="replace").splitlines() if log is not None else []


def _needle(failure: str) -> str:
    """Returns the part of a failure line its log names: the test id after its file."""
    node = failure.removeprefix("FAILED ").removeprefix("FAIL ").split(" - ")[0].strip()
    return re.split(r"::|›|>", node)[-1].strip() or node


def error_lines(lines: list[str], failure: str) -> list[str]:
    """Returns THE ERROR of `failure` from its stage's log `lines`: its first mention, the error
    lines of the block that follows it (up to the next test's header) and the other lines that
    name it with a message, ERROR_LINES at most; the failure itself when the log never names it."""
    needle = _needle(failure)
    hits = [index for index, line in enumerate(lines) if needle and needle in line]
    if not hits:
        return [failure]
    block = []
    for line in lines[hits[0] + 1 : hits[0] + 1 + BLOCK_LINES]:
        if BLOCK_END.match(line):
            break
        block.append(line)
    said = [line for line in block if PYTEST_ERROR.match(line) or ERROR.search(line)]
    named = [lines[index] for index in hits[1:] if " - " in lines[index]]
    picked = list(dict.fromkeys([lines[hits[0]], *said, *named]))
    return [line.rstrip() for line in picked[:ERROR_LINES]]


def _battery_error(lines: list[str], key: str, reason: str) -> list[str]:
    """Returns the battery's own lines on scenario `key`: its first FAIL line and the gate's."""
    said = [line for line in lines if line.startswith((f"FAIL {key}:", f"{key}:"))]
    return list(dict.fromkeys(said))[:ERROR_LINES] or [f"{key}: {reason}"]


def battery_signature(error: list[str]) -> str:
    """Returns what the battery scenarios sharing one error share: the checks of its first FAIL
    line, turns left out and sorted."""
    first = next((line for line in error if line.startswith("FAIL ")), error[0])
    checks = first.split(": ", 1)[-1]
    return ", ".join(sorted({TURN.sub("", item.strip()) for item in checks.split(",")}))


def _kind(label: str) -> str:
    """Returns the task kind of a flake label: `infra`, `flaky k/N` or `always fails`."""
    if label == INFRA:
        return INFRA
    return FLAKY if label.startswith("flaky") else ALWAYS


def _battery(run_id: str, stage: dict[str, Any], globs: list[str]) -> list[Task]:
    """Returns the battery's tasks: its scenarios grouped by kind and shared error."""
    lines = _lines(_log(run_id, "battery"))
    reasons = dict(item.split(": ", 1) for item in stage["failures"] if ": " in item)
    grouped: dict[tuple[str, str], Task] = {}
    for key, label in stage.get("flakes", {}).items():
        error = _battery_error(lines, key, reasons.get(key, label))
        kind = _kind(label)
        task = grouped.setdefault(
            (kind, battery_signature(error)), Task(kind, "battery", [], [], [], globs)
        )
        task.names.append(f"{key} ({label})")
        task.error = (task.error + [line for line in error if line not in task.error])[:ERROR_LINES]
    known = set(stage.get("flakes", {}))
    loose = [item for item in stage["failures"] if item.split(": ", 1)[0] not in known]
    if loose:
        grouped[(ALWAYS, "")] = Task(ALWAYS, "battery", loose, loose[:ERROR_LINES], [], globs)
    return list(grouped.values())


def _tests(run_id: str, check: str, stage: dict[str, Any]) -> list[Task]:
    """Returns a test stage's tasks: one per failing test; static, one per rule it broke."""
    lines = _lines(_log(run_id, check))
    labels = stage.get("flakes", {})
    found: dict[str, Task] = {}
    for failure in dict.fromkeys([*stage["failures"], *labels]):
        kind = _kind(labels.get(failure, ALWAYS))
        if check == "static":
            rule = LOCATION.sub("", failure)
            task = found.setdefault(rule, Task(kind, check, [], [], []))
            name = failure.split(":", 1)[0]
            task.names += [] if name in task.names else [name]
            task.error = (task.error + [failure])[:ERROR_LINES]
            task.sources = list(dict.fromkeys(task.sources + SOURCE.findall(failure)))
            continue
        error = error_lines(lines, failure)
        found[failure] = Task(kind, check, [failure], error, SOURCE.findall(failure)[:3])
    return list(found.values())


def collect(run_id: str, report: dict[str, Any], globs: list[str]) -> list[Task]:
    """Returns every task of a finished nightly: infrastructure, the suite's failures and flakes,
    a failed suite stage that listed none as one task of its own, and an audit that failed."""
    tasks = []
    error = report.get("error") or ""
    if report["status"] == "error" or INFRA_MARK in error:
        tasks.append(Task(INFRA, "run", [report["status"]], [error or "no reason"]))
    for check, stage in report["stages"].items():
        if check == "audit" and stage["status"] == "failed":
            tasks.append(Task(AUDIT, check, ["audit"], [stage["summary"]]))
        if check not in SUITE:
            continue
        found: list[Task] = []
        if stage["summary"].startswith(CRASHED):
            found.append(Task(INFRA, check, [check], [stage["summary"]]))
        elif check == "battery":
            found += _battery(run_id, stage, globs)
        elif stage["failures"] or stage.get("flakes"):
            found += _tests(run_id, check, stage)
        if stage["status"] == "failed" and not any(task.kind != FLAKY for task in found):
            kind = INFRA if any(mark in stage["summary"] for mark in INFRA_MARKS) else ALWAYS
            mine = globs if check == "battery" else []
            found.append(Task(kind, check, [check], [stage["summary"] or "failed"], [], mine))
        tasks += found
    return tasks


def last_pass(run_id: str, repo: str, branch: str, check: str) -> queue.RunState | None:
    """Returns the newest earlier run of `repo` and `branch` whose stage `check` passed."""
    passed = [
        run
        for run in queue.list_runs()
        if run.id < run_id
        and (run.repo, run.branch) == (repo, branch)
        and check in run.stages
        and run.stages[check].status == "passed"
    ]
    return passed[-1] if passed else None


def _pathspecs(task: Task) -> list[str]:
    """Returns the pathspecs of what the task's failure reads: its files anywhere, its globs."""
    return [f":(glob)**/{source}" for source in task.sources] + task.globs


def commits_since(repo: str, since: str, sha: str, task: Task) -> tuple[list[str], list[str]]:
    """Returns the commits of since..sha that touched the task's paths, newest first, and the
    files they touched there; none when the task names no path."""
    specs = _pathspecs(task)
    if not specs:
        return [], []
    commits = git.out(repo, "log", "--format=%h %s", f"{since}..{sha}", "--", *specs)
    files = git.out(repo, "log", "--format=", "--name-only", f"{since}..{sha}", "--", *specs)
    return commits.splitlines(), [name for name in files.splitlines() if name]


def owner(files: list[str], task: Task) -> str:
    """Returns the path prefix the task most likely belongs to: the directory most of the commits
    since its last pass touched, else its failing file's, else its first glob's."""
    tops = Counter("/".join(name.split("/")[:2]) for name in files)
    if tops:
        return tops.most_common(1)[0][0]
    if task.sources:
        return os.path.dirname(task.sources[0]) or task.sources[0]
    return task.globs[0].split("*")[0].rstrip("/") if task.globs else "-"


def _history(run_id: str, report: dict[str, Any], task: Task) -> list[str]:
    """Returns the task's lines on the commits since its check last passed and its owner area."""
    if task.kind in (INFRA, AUDIT):
        return []
    repo, sha = report["repo"], report["requested_sha"] or report["sha"]
    passed = last_pass(run_id, repo, report["branch"], task.check)
    if passed is None:
        return [
            f"- commits since its last pass: no earlier run passed {task.check}",
            f"- owner area: `{owner([], task)}`",
        ]
    since = passed.requested_sha or passed.sha
    if not git.is_ancestor(repo, since, sha):
        return [
            f"- commits since its last pass: `{since[:12]}` is not in this history",
            f"- owner area: `{owner([], task)}`",
        ]
    commits, files = commits_since(repo, since, sha, task)
    shown = [f"  - `{line}`" for line in commits[:COMMITS_SHOWN]]
    more = [f"  - … {len(commits) - COMMITS_SHOWN} more"] if len(commits) > COMMITS_SHOWN else []
    head = f"- commits since its last pass (`{since[:12]}`, run `{passed.id}`) on its paths:"
    return [head, *(shown + more or ["  - none"]), f"- owner area: `{owner(files, task)}`"]


def render(run_id: str, report: dict[str, Any], tasks: list[Task], day: str) -> str:
    """Returns the task list's markdown: the verdict, then each task under its kind."""
    repo = Path(report["repo"]).name
    audit = report["stages"].get("audit")
    counts = Counter(task.kind for task in tasks)
    lines = [
        f"# qg nightly {repo} {day}",
        "",
        f"- verdict: **{report['verdict']}** (run {report['status']}), run `{run_id}`",
        f"- commit: `{(report['requested_sha'] or report['sha'])[:12]}` on {report['branch']}",
        f"- report: {paths.report_md(run_id)}",
        "- audit: " + (f"{audit['status']}: {audit['summary']}" if audit else "not run"),
        "- tasks: " + ", ".join(f"{counts[kind]} {kind}" for kind, _ in SECTIONS),
    ]
    number = 0
    for kind, title in SECTIONS:
        mine = [task for task in tasks if task.kind == kind]
        if not mine:
            continue
        lines += ["", f"## {title}"]
        for task in mine:
            number += 1
            shown = ", ".join(task.names[:5]) + (
                f" and {len(task.names) - 5} more" if len(task.names) > 5 else ""
            )
            lines += ["", f"### {number}. {task.check}: {shown}", "", f"- check: {task.check}"]
            lines += ["- error:", "", "```", *task.error, "```", ""]
            lines += _history(run_id, report, task)
    return "\n".join(lines) + "\n"


def of_run(run_id: str) -> tuple[dict[str, Any], list[Task]]:
    """Returns the report.json of finished nightly `run_id` and its tasks."""
    report = json.loads(paths.report_json(run_id).read_text())
    battery = queue.load_request(run_id).config.get("stages", {}).get("battery", {})
    return report, collect(run_id, report, list(battery.get("paths", [])))


def night_of(report: dict[str, Any]) -> date:
    """Returns the local date of the night of a nightly's report: the day it ended, else today."""
    ended = report.get("ended")
    return (datetime.fromisoformat(ended) if ended else datetime.now()).astimezone().date()


def write(run_id: str) -> Path:
    """Writes the nightly's task list, nightly/<repo>/<local date>.md, points latest.md at it,
    appends its line to index.md and returns its path."""
    report, tasks = of_run(run_id)
    day = night_of(report)
    folder = paths.nightly_dir(report["repo"])
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{day.isoformat()}.md"
    atomic_write(target, render(run_id, report, tasks, day.isoformat()))
    link = folder / "latest.md"
    fresh = folder / f"latest.md.{os.getpid()}.tmp"
    fresh.unlink(missing_ok=True)
    fresh.symlink_to(target.name)
    fresh.replace(link)
    with (folder / "index.md").open("a") as index:
        index.write(summary(run_id, report, tasks, day.isoformat(), target))
    return target


def summary(run_id: str, report: dict[str, Any], tasks: list[Task], day: str, target: Path) -> str:
    """Returns the index's one line on a night: its verdict, its tasks by kind, its audit and its
    task list."""
    counts = Counter(task.kind for task in tasks)
    audit = report["stages"].get("audit")
    told = ", ".join(f"{counts[kind]} {kind}" for kind, _ in SECTIONS if counts[kind])
    return (
        f"- {day} **{report['verdict']}** run `{run_id}`: {told or 'no task'}; "
        f"audit {audit['status'] if audit else 'not run'} — {target}\n"
    )
