"""The conformance judge of a branch's review: does the code implement what its RC item asked.

The item is the one of the open RC whose `branch` names the branch, read at the rc tip. An item
with a grill is judged on every acceptance criterion and every QA row of its plan; a fix branch (a
Blocking row's `fix_branch`, or an item with `fix_of`) on the run findings it fixes. qg writes the
inputs beside the review's diff.patch (grill.md, plan.md, failing.json, targets.json), starts the
judge through the launcher it is given, and turns each asked id the judge does not cite code for
into a `conformance` finding, which blocks the merge and no one dismisses.
"""

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from qg import git, plan
from qg.util import atomic_write, die, fill

PROMPT_FILE = Path(__file__).with_name("conformance_prompt.md")
KIND = "conformance"
DONE = "done"
WORDS = {
    "missing": "is not implemented",
    "different": "is implemented differently",
    "contradicted": "is contradicted by a test",
}
LIVE = ("in", "merged")
BLOCKING_SEVERITIES = ("P0", "P1")
ID_HEAD = re.compile(r"[A-Z0-9-]*$")
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["checks"],
    "properties": {
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "verdict", "file", "line", "quote", "why"],
                "properties": {
                    "id": {"type": "string"},
                    "verdict": {"enum": [DONE, *WORDS]},
                    "file": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "quote": {"type": "string"},
                    "why": {"type": "string"},
                },
            },
        },
    },
}

Launch = Callable[[str, dict[str, Any]], tuple[dict[str, Any], float | None]]


@dataclass
class Gap:
    """One conformance finding: its id, the file and line it is about, what of the item it breaks
    (the asked id and the words it rests on) and what the code does instead."""

    id: str
    file: str
    line: int | None
    what: str
    why: str


@dataclass
class Verdict:
    """What the judge found on one sha: its findings, why it did not run (empty when it ran) and
    its cost."""

    findings: list[Gap] = field(default_factory=list)
    skipped: str = ""
    cost_usd: float | None = None


@dataclass
class Target:
    """One thing the item asked: the id the judge answers by (an AC, a plan row, or a run
    finding as `<run> · <finding>`), the line that states it, and for a run finding its record."""

    id: str
    text: str
    finding: dict[str, Any] | None = None


@dataclass
class Inputs:
    """What the judge reads: the targets, the files written beside diff.patch, and whether they
    are run findings (a fix) rather than an item's grill and plan."""

    targets: list[Target]
    files: dict[str, str]
    fix: bool


def judge(
    repo: str,
    branch: str,
    sha: str,
    base: str,
    rc_tip: str,
    inside: Path,
    src: Path,
    found: Inputs | str,
    launch: Launch,
) -> Verdict:
    """Judges commit `sha` of `branch` (diff from `base`, written by the caller as `inside`/
    diff.patch) against `found`, what its RC item at `rc_tip` asked as `inputs` returned it, with
    `launch(prompt, SCHEMA)`, which returns the structured answer and its cost; `src` is the
    read-only checkout of `sha`. Returns the conformance findings, or no call and the reason when
    `found` is why no RC item holds the branch."""
    if isinstance(found, str):
        return Verdict([], f"conformance not judged: {found}", None)
    for name, text in found.files.items():
        atomic_write(inside / name, text)
    shown = [{"id": t.id, "text": t.text} for t in found.targets]
    atomic_write(inside / "targets.json", json.dumps(shown, indent=2, ensure_ascii=False) + "\n")
    prompt = render_prompt(branch, sha, base, rc_tip, inside, src, found)
    answer, cost = launch(prompt, SCHEMA)
    return Verdict(gaps(repo, base, answer, found, sha), "", cost)


def inputs(repo: str, branch: str, rc_tip: str) -> Inputs | str:
    """Returns what the judge of `branch` reads, from the first open RC at `rc_tip`: the run
    findings a fix branch fixes (a Blocking row naming it as `fix_branch`, or a live item naming
    it with `fix_of`), else the grill and plan of the live item naming it. Returns why it does
    not run when no RC is there, no item or row names the branch, or its item has neither."""
    from qg import rc

    if not rc.has_rc_at(repo, rc_tip):
        return "no RC in releases/ at the rc tip"
    front = rc.unfinished_at(repo, rc_tip)[0]
    items = [i for i in front.items if i.status in LIVE and branch in rc.branches(i.branch)]
    if len(items) > 1:
        die(f"items {', '.join(f'#{i.id}' for i in items)} of RC {front.rc} all name {branch}")
    item = items[0] if items else None
    rows = [row.run for row in front.blocking if row.fix_branch == branch]
    if rows or (item and item.fix_of):
        return _fix(rows, item.fix_of if item else None, branch)
    if item and item.design:
        return _grill(repo, rc_tip, item.id, item.design, item.plan)
    if item:
        return f"item #{item.id} has no grill and fixes no run"
    return f"no item of RC {front.rc} names {branch}"


def _grill(repo: str, tip: str, number: int, design: str, plan_path: str | None) -> Inputs:
    """Returns the inputs of item `number`: its grill `design` and its plan at `tip`, each AC and
    each QA row of the plan a target. Exits when either file is missing or the plan asks nothing."""
    grill = git.show(repo, tip, design)
    if grill is None:
        die(f"item #{number}'s grill {design} is not on the rc tip {tip[:7]}")
    if not plan_path:
        die(f"item #{number} has a grill but no plan: its criteria cannot be judged")
    text = git.show(repo, tip, plan_path)
    if text is None:
        die(f"item #{number}'s plan {plan_path} is not on the rc tip {tip[:7]}")
    rows = [Target(ident, row) for ident, row in plan.plan_rows(text).items()]
    targets = [*criteria(text), *rows]
    if not targets:
        die(f"item #{number}'s plan {plan_path} names no acceptance criterion and no QA row")
    return Inputs(targets, {"grill.md": grill, "plan.md": text}, False)


def criteria(text: str) -> list[Target]:
    """Returns each acceptance criterion `text` names (report.CRITERION), once, by its full id
    when one is written (`F07-P1-AC03`), else `ACnn`, with the first line that names it."""
    from qg.report import CRITERION

    found: dict[int, Target] = {}
    for line in text.splitlines():
        for match in CRITERION.finditer(line):
            number = int(match.group(1))
            prefix = ID_HEAD.search(line[: match.start()])
            ident = (prefix.group(0) if prefix else "").lstrip("-") + match.group(0)
            held = found.get(number)
            if held is None or len(ident) > len(held.id):
                found[number] = Target(ident, held.text if held else line.strip())
    return list(found.values())


def _fix(pairs: list[str], fix_of: str | None, branch: str) -> Inputs:
    """Returns the inputs of a fix branch: the findings its Blocking rows name
    (`<run> · <finding>`), or when none does, the open P0/P1 findings of run `fix_of`. Exits when
    a row names no finding of its run, `fix_of` names no run, or nothing is left to fix."""
    from qg import report

    targets = []
    for pair in pairs:
        run_id, _, ident = pair.partition(" · ")
        held = next((f for f in report.load_findings(run_id) if f.id == ident), None)
        if held is None:
            die(f"the blocking row of {branch} names {pair!r}, which no run holds")
        targets.append(_target(run_id, held))
    if not pairs and fix_of:
        targets = [_target(run, f) for run, f in _blocking_of(_run_id(fix_of))]
    if not targets:
        die(f"{branch} fixes run {fix_of}, which holds no open P0 or P1 finding to judge it on")
    failing = [{"id": t.id, "finding": t.finding} for t in targets]
    return Inputs(targets, {"failing.json": json.dumps(failing, indent=2) + "\n"}, True)


def _target(run_id: str, finding: Any) -> Target:
    """Returns the target of `finding` of run `run_id`."""
    return Target(f"{run_id} · {finding.id}", finding.title, asdict(finding))


def _run_id(suffix: str) -> str:
    """Returns the id of the qg run whose id ends in `suffix`, as `--fix-of` takes it; exits when
    there is none."""
    from qg import queue

    run = next((r for r in queue.list_runs() if r.id.endswith(suffix)), None)
    if run is None:
        die(f"fix_of {suffix}: no qg run has that id")
    return run.id


def _blocking_of(run_id: str) -> list[tuple[str, Any]]:
    """Returns the open P0/P1 findings of run `run_id` nobody acknowledged, each with the run that
    holds it: those its stored report counted, for a run with a report, else its own."""
    from qg import paths, report

    if paths.report_json(run_id).is_file():
        held = [pair for _, found in report.stored_phases(run_id) for pair in found]
    else:
        held = [(run_id, f) for f in report.load_findings(run_id) if f.status == "open"]
    return [
        (run, f)
        for run, f in held
        if f.severity in BLOCKING_SEVERITIES and not f.acknowledged and f.dismissed is None
    ]


def render_prompt(
    branch: str, sha: str, base: str, rc_tip: str, inside: Path, src: Path, found: Inputs
) -> str:
    """Fills conformance_prompt.md for `branch` at `sha` with its folders and what it is judged
    against."""
    asked = "\n".join(f"- `{t.id}`: {t.text}" for t in found.targets)
    source = (
        "`failing.json`: the run findings this branch was cut to fix, each with what QA expected "
        "and what it saw"
        if found.fix
        else "`grill.md`: the operator's answers in the item's grill, and `plan.md`: the item's "
        "plan, its acceptance criteria (each citing the grill question it comes from) and its "
        "QA rows"
    )
    return fill(
        PROMPT_FILE.read_text(),
        {
            "branch": branch,
            "sha": sha,
            "base": base,
            "rc_tip": rc_tip,
            "src": str(src),
            "work": str(inside),
            "source": source,
            "count": str(len(found.targets)),
            "asked": asked,
        },
    )


def gaps(repo: str, base: str, answer: dict[str, Any], found: Inputs, sha: str) -> list[Gap]:
    """Returns one conformance finding, id `<sha7>-c<n>`, per target the judge did not answer
    `done` with a real citation: for a verdict other than `done`, what names the target and quotes
    the words it breaks (the grill's, as the judge quotes them; a run finding's title), why is what
    the code does instead; for a `done`, what names the citation and why says how it fails (no
    file or line, the file missing at `sha`, not in the diff `base`..`sha`, the line outside it).
    Exits, writing nothing, unless the answer holds exactly one check per target."""
    said = {check["id"]: check for check in answer["checks"]}
    asked = [t.id for t in found.targets]
    if len(said) != len(answer["checks"]) or set(said) != set(asked):
        missing, extra = sorted(set(asked) - set(said)), sorted(set(said) - set(asked))
        die(
            f"the conformance judge did not answer each target once (missing {missing or 'none'}, "
            f"unknown {extra or 'none'}, {len(answer['checks'])} answers): no record"
        )
    touched = set(git.paths_between(repo, base, sha))
    found_gaps = []
    for target in found.targets:
        check = said[target.id]
        if check["verdict"] == DONE:
            broken = _miscited(repo, sha, touched, check["file"].strip(), check["line"])
            if not broken:
                continue
            line = "(no line)" if check["line"] is None else check["line"]
            cited = f"{check['file'].strip() or '(no file)'}:{line}"
            what = f"{target.id} cited code that does not exist at {sha[:7]}: {cited}"
            why = broken
        else:
            words = WORDS[check["verdict"]]
            what = (
                f'{target.id} {words}: the run found "{target.text}"'
                if found.fix
                else f'{target.id} {words}: the grill says "{check["quote"]}"'
            )
            why = check["why"]
        number = len(found_gaps) + 1
        found_gaps.append(Gap(f"{sha[:7]}-c{number}", check["file"], check["line"], what, why))
    return found_gaps


def _miscited(repo: str, sha: str, touched: set[str], file: str, line: int | None) -> str:
    """Returns why `file`:`line` is not code of the branch at `sha` whose diff touches `touched`,
    or an empty string when it is."""
    if not file or line is None:
        return "the judge said done without citing a file and a line"
    text = git.show(repo, sha, file)
    if text is None:
        return f"{file} does not exist at {sha[:7]}"
    if file not in touched:
        return f"{file} is not in the branch's diff"
    count = len(text.splitlines())
    if not 1 <= line <= count:
        return f"{file} has {count} lines at {sha[:7]}"
    return ""
