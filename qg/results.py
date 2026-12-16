"""The outcome of every item a finished run's stage ran, for the runs that chain onto it.

A run stores them in `StageState.results`. A run recorded before that map existed is rebuilt
from what it kept: a passed backend or frontend stage passed every test path it selected, a
Playwright stage from the ✓/✘/- lines of its logs while they exist, a battery from its outcomes.
"""

import re

from qg import loop_context, paths, queue, reports, stages
from qg.queue import StageState

LOGGED_NAME = re.compile(r"^\[[^\]]+\] › (?P<file>.+?):\d+:\d+ › (?P<title>.+)$")
MARKS = {"✓": reports.PASSED, "✘": reports.FAILED, "-": reports.SKIPPED}


def items(run_id: str, stage: str) -> dict[str, str] | None:
    """Returns {item id: outcome} of stage `stage` of run `run_id`; None when the run or stage
    does not exist, did not end passed, failed or skipped, or what it kept cannot tell every
    item: a failed stage whose map holds no failure (it failed for another reason), a failed
    backend with no map, a Playwright log pruned or with tests that did not run. A stage reused
    from another run without a map is read there."""
    if not paths.state_file(run_id).is_file():
        return None
    held = queue.load(run_id).stages.get(stage)
    if held is None or held.status not in ("passed", "failed", "skipped"):
        return None
    if held.results:
        failing = set(held.results.values()) - {reports.PASSED, reports.SKIPPED}
        return dict(held.results) if held.status != "failed" or failing else None
    if held.reused_from:
        return items(held.reused_from, stage)
    if held.status == "skipped":
        return {}
    if stage in ("backend", "frontend"):
        return dict.fromkeys(held.specs, reports.PASSED) if held.status == "passed" else None
    if stage == "playwright":
        return _logged(run_id, held)
    if stage == "battery":
        if held.outcomes:
            return {key: reports.battery(value) for key, value in held.outcomes.items()}
        return {} if held.status == "passed" else None
    return None


def _logged(run_id: str, held: StageState) -> dict[str, str] | None:
    """Returns the Playwright tests of a run's logs (the stage's, then its flake hunt's) by
    `file › title`, each merged over its lines; None when the log is gone, says tests were
    interrupted, or lists fewer tests than it said it was running (failed, or with tests that did
    not run). A log with tests that did not run reads every `-` as failed: a skip and a test that
    did not run look alike there, and neither is a pass."""
    logs = paths.logs_dir(run_id)
    main = logs / "playwright.log"
    if not main.is_file():
        return None
    texts = [
        loop_context.ANSI.sub("", log.read_text(errors="replace"))
        for log in [main, *sorted(logs.glob("playwright-hunt*.log"))]
    ]
    counted = {match.group(2) for match in stages.PLAYWRIGHT_COUNT.finditer(texts[0])}
    if "interrupted" in counted:
        return None
    unrun = "did not run" in counted
    read = {**MARKS, "-": reports.FAILED} if unrun else MARKS
    started = (loop_context.RUNNING.match(line) for line in texts[0].splitlines())
    running = sum(int(match.group(1)) for match in started if match)
    marks: dict[str, set[str]] = {}
    for line in "\n".join(texts).splitlines():
        found = loop_context.RESULT.match(line)
        named = LOGGED_NAME.match(found["name"]) if found else None
        if found and named:
            ident = f"{named['file']} › {named['title']}"
            marks.setdefault(ident, set()).add(read[found["mark"]])
    if (held.status == "failed" or unrun) and len(marks) < running:
        return None
    return {ident: reports.merged(outcomes) for ident, outcomes in marks.items()}
