"""Per-item outcomes from the report files the test runners write beside a stage's log.

Each command of a stage runs with an environment that asks pytest for a junit file, Playwright
for qg's own reporter (playwright_reporter.cjs) and exports a path a vitest JSON reporter can
write to. Every file that appeared is read into {item id: outcome}; ids are pytest node ids,
`file > title` for vitest and `file › title` for Playwright, as its list reporter prints them.
"""

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

PASSED = "passed"
FAILED = "failed"
FLAKY = "flaky"
INFRA = "infra"
SKIPPED = "skipped"
REPORTER = Path(__file__).with_name("playwright_reporter.cjs")
VITEST_OUTCOMES = {"passed": PASSED, "failed": FAILED}


@dataclass(frozen=True)
class Files:
    """The report files one command of a stage may write."""

    junit: Path
    playwright: Path
    vitest: Path

    def all(self) -> tuple[Path, ...]:
        """Returns every report file."""
        return (self.junit, self.playwright, self.vitest)


def files(log: Path, index: int) -> Files:
    """Returns the report files of command `index` of the stage logged to `log`."""
    stem = log.parent / f"{log.stem}-{index}"
    return Files(
        Path(f"{stem}.junit.xml"), Path(f"{stem}.playwright.json"), Path(f"{stem}.vitest.json")
    )


def environment(env: dict[str, str], found: Files) -> dict[str, str]:
    """Returns `env` with what makes pytest, Playwright and vitest write `found`."""
    addopts = f"--junitxml={found.junit} -o junit_family=xunit1"
    return {
        **env,
        "PYTEST_ADDOPTS": f"{env['PYTEST_ADDOPTS']} {addopts}"
        if env.get("PYTEST_ADDOPTS")
        else addopts,
        "PW_TEST_REPORTER": str(REPORTER),
        "QG_PLAYWRIGHT_RESULTS": str(found.playwright),
        "QG_VITEST_RESULTS": str(found.vitest),
    }


def read(found: Files, root: Path) -> dict[str, str]:
    """Returns the outcome of every item the files that exist report; vitest paths are made
    relative to `root`, the checkout."""
    maps = []
    if found.junit.is_file():
        maps.append(junit(found.junit.read_text(errors="replace")))
    if found.playwright.is_file():
        maps.append(playwright(json.loads(found.playwright.read_text())))
    if found.vitest.is_file():
        maps.append(vitest(json.loads(found.vitest.read_text()), root))
    return combine(*maps)


def junit(text: str) -> dict[str, str]:
    """Returns the outcome of every testcase of a pytest xunit1 junit file by node id: a
    failure or error fails it, a skip (xfail included) skips it."""
    found: dict[str, list[str]] = {}
    for case in ET.fromstring(text).iter("testcase"):
        file = case.get("file", "")
        classname = case.get("classname", "")
        name = case.get("name", "")
        module = file.removesuffix(".py").replace("/", ".")
        if not classname:
            ident = file or name
        else:
            inner = classname.removeprefix(module).removeprefix(".")
            ident = "::".join([file, *(inner.split(".") if inner else []), name])
        if case.find("failure") is not None or case.find("error") is not None:
            outcome = FAILED
        elif case.find("skipped") is not None:
            outcome = SKIPPED
        else:
            outcome = PASSED
        found.setdefault(ident, []).append(outcome)
    return {ident: merged(set(outcomes)) for ident, outcomes in found.items()}


def playwright(raw: dict) -> dict[str, str]:
    """Returns the outcome of every test qg's Playwright reporter listed: a test meant to skip
    skips; otherwise every attempt as expected passes it, some flaky, none fails it, and so does
    no attempt or a `skipped` one (it did not run: a serial file stopped, the run was cut)."""
    found: dict[str, list[str]] = {}
    for test in raw["tests"]:
        statuses = test["statuses"]
        good = [status == test["expected"] for status in statuses]
        if test["expected"] == "skipped" and all(status == "skipped" for status in statuses):
            outcome = SKIPPED
        elif statuses and all(good):
            outcome = PASSED
        elif any(good):
            outcome = FLAKY
        else:
            outcome = FAILED
        found.setdefault(test["id"], []).append(outcome)
    return {ident: merged(set(outcomes)) for ident, outcomes in found.items()}


def vitest(raw: dict, root: Path) -> dict[str, str]:
    """Returns the outcome of every test of a vitest JSON report by `file > title`; a file that
    failed with no test (it did not load) fails by its path."""
    found: dict[str, str] = {}
    for suite in raw["testResults"]:
        name = Path(suite["name"])
        file = str(name.relative_to(root)) if name.is_relative_to(root) else str(name)
        tests = suite["assertionResults"]
        if not tests and suite["status"] == "failed":
            found[file] = FAILED
        for test in tests:
            title = " > ".join([*test["ancestorTitles"], test["title"]])
            found[f"{file} > {title}"] = VITEST_OUTCOMES.get(test["status"], SKIPPED)
    return found


def merged(outcomes: set[str]) -> str:
    """Returns one item's outcome from all its runs: a pass beside a failure is flaky, a
    failure beats infra, infra beats a pass; skipped only when it never ran otherwise."""
    ran = outcomes - {SKIPPED}
    if not ran:
        return SKIPPED
    if FLAKY in ran or {PASSED, FAILED} <= ran:
        return FLAKY
    for outcome in (FAILED, INFRA):
        if outcome in ran:
            return outcome
    return PASSED


def combine(*maps: dict[str, str]) -> dict[str, str]:
    """Returns the items of every map, each with its outcome merged across the maps."""
    seen: dict[str, set[str]] = {}
    for found in maps:
        for ident, outcome in found.items():
            seen.setdefault(ident, set()).add(outcome)
    return {ident: merged(outcomes) for ident, outcomes in seen.items()}


def battery(label: str) -> str:
    """Returns the outcome of a battery label (`passed`, `always fails`, `flaky k/N`, `infra`,
    and the older `intermitente k/N`); an outcome `label: reason` is read by its label."""
    head = label.split(":", 1)[0]
    if head == PASSED:
        return PASSED
    if head.startswith(("flaky", "intermitente")):
        return FLAKY
    if head == INFRA:
        return INFRA
    return FAILED
