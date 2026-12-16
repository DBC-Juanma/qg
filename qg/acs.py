"""Acceptance criteria of a PRD phase: the `@<prd>-<phase>-ACnn` tags of the repo's feature
scenarios, Playwright tests, unit tests (pytest and vitest) and LLM battery scenarios."""

import ast
import fnmatch
import re
import unicodedata
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import NamedTuple

from qg import chain, config, git
from qg.affected import TEST_FILE_GLOBS
from qg.config import Battery
from qg.configfile import VERIFY_PATH, decode
from qg.queue import StageState
from qg.stages import MAX_FAILURES

FEATURES_DIR = "tests/e2e/features"
SPEC_FILE = re.compile(r"\.(?:spec|test)\.[cm]?[jt]sx?$")
STRING = r"""(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
SPEC_CALL = re.compile(
    rf"(?<![\w.$])(?:test|it|describe)(?:\.(?:describe|only|fail|slow|serial|parallel))*"
    rf"\s*\(\s*({STRING})(?:\s*,\s*(\{{[^{{}}]*\}}))?"
)
TAG_OPTION = re.compile(rf"\btag\s*:\s*(\[[^\]]*\]|{STRING})")
TITLE_TAG = re.compile(r"@[\w-]+")
AC_TAG_GREP = "@[A-Za-z0-9_-]+-AC[0-9]+"
TAGS_FIELD = re.compile(r"\btags\s*[=:]\s*\[([^\]]*)\]")
SCENARIOS_SLOT = "{scenarios}"
VITEST_IMPORT = re.compile(r"""(?:\bfrom|\bimport|\brequire\()\s*["']vitest["']""")
AC_TAG = re.compile(AC_TAG_GREP, re.IGNORECASE)
PLAYWRIGHT = "playwright"
BATTERY = "battery"
BACKEND = "backend"
FRONTEND = "frontend"
UNIT_STAGES = (BACKEND, FRONTEND)
WHOLE_SUITE = "whole suite"
RELATED = "related to "
OK = "ok"
FAILED = "failed"
UNTESTED = "untested"
UNKNOWN = "unknown"
NOT_RUN = "not_run"
BATTERY_VERDICTS = {"passed": OK, "always fails": FAILED}
LANGUAGE = re.compile(r"^\s*#\s*language\s*:\s*([A-Za-z-]+)", re.IGNORECASE)
FEATURE_WORDS = {
    "en": ("Feature", "Business Need", "Ability"),
    "es": ("Característica", "Funcionalidad", "Necesidad del negocio", "Habilidad"),
}
SCENARIO_WORDS = {
    "en": ("Scenario Outline", "Scenario Template", "Scenario", "Example"),
    "es": ("Esquema del escenario", "Plantilla del escenario", "Escenario", "Ejemplo"),
}


@dataclass(frozen=True)
class Covering:
    """One scenario that carries an AC tag: its file, its name (a battery scenario's id) and the
    stage whose result judges it."""

    file: str
    scenario: str
    stage: str = PLAYWRIGHT


class Scenario(NamedTuple):
    """One tagged scenario of the repo: its file, its name, its tags and the stage that runs it."""

    file: str
    name: str
    tags: tuple[str, ...]
    stage: str = PLAYWRIGHT


@dataclass(frozen=True)
class Criterion:
    """One AC of the phase: its id, the scenarios that cover it and the result they earned."""

    id: str
    tests: tuple[Covering, ...]
    status: str


def tag_pattern(prd: str, phase: str) -> re.Pattern[str]:
    """Returns the pattern of the AC tags of one PRD phase, capturing the AC id."""
    return re.compile(rf"@({re.escape(prd)}-{re.escape(phase)}-AC\d+)\b", re.IGNORECASE)


def fold(text: str) -> str:
    """Returns `text` lower-cased with its accents removed, so `Característica` matches any case."""
    plain = unicodedata.normalize("NFD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).casefold()


def keyword_pattern(words: dict[str, tuple[str, ...]], language: str) -> re.Pattern[str]:
    """Returns the pattern of a line that opens with one of the keywords and a colon.

    English keywords always count; the declared language's are added when qg knows them.
    """
    chosen = [*words["en"], *words.get(language, ())]
    alternatives = "|".join(re.escape(fold(word)) for word in chosen)
    return re.compile(rf"(?:{alternatives}):")


def walk(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Returns every scenario of one feature file as (name, tags), in file order.

    The tags are every `@tag` of the lines above the feature line (they apply to every scenario
    of the file) followed by those above the scenario or outline itself. The keywords are those
    of the file's `# language:` header (English and Spanish are known), English by default.
    """
    language = next((m.group(1).lower() for m in map(LANGUAGE.match, text.splitlines()) if m), "en")
    feature_line = keyword_pattern(FEATURE_WORDS, language.split("-")[0])
    scenario_line = keyword_pattern(SCENARIO_WORDS, language.split("-")[0])
    found: list[tuple[str, tuple[str, ...]]] = []
    pending: list[str] = []
    inherited: list[str] = []
    in_feature = False
    for raw in text.splitlines():
        line = raw.strip()
        folded = fold(line)
        if line.startswith("@"):
            pending += re.findall(r"@[^\s@]+", line)
        elif feature_line.match(folded):
            inherited, pending, in_feature = pending, [], True
        elif scenario_line.match(folded):
            name = line.split(":", 1)[1].strip()
            found.append((name, tuple(dict.fromkeys([*inherited, *pending]))))
            pending = []
        elif line and not line.startswith("#") and in_feature:
            pending = []
    return found


def spec_tests(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Returns every test and describe block of one Playwright spec file as (title, tags), in
    file order.

    The tags are the `@tag` words of the title (`test("@F01-P1-AC01 the owner ...")`) followed by
    those of the call's `tag` option (`{ tag: ["@F01-P1-AC01"] }`). A describe block is listed
    with its own title: Playwright prints it in every failure line of the tests inside it. A
    `test.skip` or `test.fixme` never runs and covers nothing, so it is not listed.
    """
    found: list[tuple[str, tuple[str, ...]]] = []
    for match in SPEC_CALL.finditer(text):
        title = re.sub(r"\\(.)", r"\1", match.group(1)[1:-1])
        option = TAG_OPTION.search(match.group(2) or "")
        tags = TITLE_TAG.findall(title) + (TITLE_TAG.findall(option.group(1)) if option else [])
        found.append((title, tuple(dict.fromkeys(tags))))
    return found


def pytest_file(path: str) -> bool:
    """Tells whether pytest collects `path` as a test module (`test_*.py`, `*_test.py`)."""
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(name, glob) for glob in TEST_FILE_GLOBS)


def pytest_tests(text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Returns every tagged test of one pytest module as (node id tail, tags), in file order.

    A test is a function named `test*` at module level or in a class pytest collects
    (`_test_class`, named `TestClass::test_x`), sync or async, that `@pytest.mark.skip` does not
    always skip. Its tags are the `@tag` words of the first line of its
    docstring, which opens with them (`@F12-P1-AC01 changing the price ...`); a comment, a later
    docstring line or any other function carries nothing. A module Python cannot parse holds no test
    pytest could run, so it carries nothing.
    """
    try:
        with warnings.catch_warnings(action="ignore", category=SyntaxWarning):
            module = ast.parse(text)
    except SyntaxError:
        return []
    found: list[tuple[str, tuple[str, ...]]] = []
    for node in module.body:
        if isinstance(node, ast.ClassDef) and _test_class(node) and not _skipped(node):
            found += [(f"{node.name}::{n}", tags) for n, tags in _tagged_tests(node.body)]
        else:
            found += _tagged_tests([node])
    return found


def _test_class(node: ast.ClassDef) -> bool:
    """Tells whether pytest collects the class: named `Test*`, or a `unittest.TestCase`
    subclass (a base whose name ends in `TestCase`)."""
    bases = [b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "") for b in node.bases]
    return node.name.startswith("Test") or any(base.endswith("TestCase") for base in bases)


def _skipped(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Tells whether a `@pytest.mark.skip` (called or bare) always skips the test or class; a
    `skipif` runs somewhere and does not count."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if (
            isinstance(target, ast.Attribute)
            and target.attr == "skip"
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "mark"
        ):
            return True
    return False


def _tagged_tests(body: list[ast.stmt]) -> list[tuple[str, tuple[str, ...]]]:
    """Returns (name, tags) of every `test*` function of `body` whose docstring's first line
    holds a `@tag`."""
    found: list[tuple[str, tuple[str, ...]]] = []
    for node in body:
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test")
            and not _skipped(node)
        ):
            first = (ast.get_docstring(node) or "").split("\n", 1)[0]
            tags = tuple(dict.fromkeys(TITLE_TAG.findall(first)))
            if tags:
                found.append((node.name, tags))
    return found


def end_to_end(path: str) -> bool:
    """Tells whether `path` is read as an end-to-end test: a feature file under FEATURES_DIR or a
    Playwright spec file (`*.spec.ts`, `*.test.js` and the like)."""
    return (path.startswith(f"{FEATURES_DIR}/") and path.endswith(".feature")) or bool(
        SPEC_FILE.search(path)
    )


def scenarios(repo: str, sha: str) -> list[Scenario]:
    """Returns every tagged scenario the repo holds at `sha`: the scenarios of the feature files
    under FEATURES_DIR, the tagged tests of every spec file (a file that imports `vitest` is the
    frontend stage's, any other Playwright's), the tagged tests of the pytest modules that hold
    an AC tag (the backend stage's), and the tagged battery scenarios (`battery_scenarios`); an
    untagged test names no criterion and no owner, and is left out."""
    listed = git.out(repo, "ls-tree", "-r", sha).splitlines()
    files = {
        path: entry.split()[2]
        for entry, path in (line.split("\t", 1) for line in listed)
        if entry.split()[1] == "blob" and (end_to_end(path) or pytest_file(path))
    }
    texts = git.blobs(repo, list(dict.fromkeys(files.values())))
    found: list[Scenario] = []
    for path, oid in files.items():
        text = texts[oid].decode(errors="replace")
        if path.endswith(".feature"):
            found += [Scenario(path, name, tags) for name, tags in walk(text)]
        elif path.endswith(".py"):
            if AC_TAG.search(text):
                found += [Scenario(path, n, tags, BACKEND) for n, tags in pytest_tests(text)]
        else:
            stage = FRONTEND if VITEST_IMPORT.search(text) else PLAYWRIGHT
            found += [Scenario(path, n, tags, stage) for n, tags in spec_tests(text) if tags]
    return found + battery_scenarios(repo, sha)


def battery_ids(battery: Battery) -> list[str]:
    """Returns every scenario id the battery stage names, once each: the comma list its `run`
    holds where `rerun` holds `{scenarios}` (none when the two commands differ elsewhere), then
    the ids of its `scenarios` mapping."""
    run, rerun = battery.run.split(), battery.rerun.split()
    named: list[str] = []
    if len(run) == len(rerun):
        for given, slot in zip(run, rerun, strict=True):
            before, _, after = slot.partition(SCENARIOS_SLOT)
            if SCENARIOS_SLOT in slot and given.startswith(before) and given.endswith(after):
                named += given[len(before) : len(given) - len(after)].split(",")
    named += [ident for _, ids in battery.scenarios for ident in ids]
    return [ident for ident in dict.fromkeys(named) if ident]


def battery_blocks(text: str, ids: list[str]) -> list[tuple[str, tuple[str, ...]]]:
    """Returns (id, tags) of every id of `ids` that `text` holds as the quoted value of an `id`
    field (`id="x"`, `id: "x"`, `"id": "x"`), in file order, with the `@tag` words of the first
    `tags=[...]` (or `tags: [...]`) field between the id's first such field and the next listed
    id's; an id with no tag there is left out. A mention elsewhere (a docstring) starts nothing."""
    starts = sorted(
        (found.start(), ident)
        for ident in ids
        if (found := re.search(rf"\bid[\"']?\s*[=:]\s*([\"'`]){re.escape(ident)}\1", text))
    )
    blocks: list[tuple[str, tuple[str, ...]]] = []
    ends = [start for start, _ in starts[1:]] + [len(text)]
    for (start, ident), end in zip(starts, ends, strict=False):
        field = TAGS_FIELD.search(text, start, end)
        tags = tuple(dict.fromkeys(TITLE_TAG.findall(field.group(1)))) if field else ()
        if tags:
            blocks.append((ident, tags))
    return blocks


def battery_scenarios(repo: str, sha: str) -> list[Scenario]:
    """Returns the tagged battery scenarios of the repo at `sha`: in every file that holds an AC
    tag and is not an end-to-end test, each id the config ref's verify.json (config.open_ref) lists
    for the battery stage (`battery_ids`) with its tags (`battery_blocks`). None without a protected
    branch, a verify.json on it or a battery stage; the whole file is validated only when it has
    one, for a release-only verify.json (no stages) carries no battery."""
    ref = config.open_ref(repo) if config.find_protected_ref(repo) else None
    text = git.show(repo, git.resolve_commit(repo, ref), VERIFY_PATH) if ref else None
    source = f"{VERIFY_PATH}@{ref}"
    raw = decode(text, source) if text is not None else {}
    if "battery" not in raw.get("stages", {}):
        return []
    battery = config.parse(raw, source).battery
    assert battery is not None
    ids = battery_ids(battery)
    found: list[Scenario] = []
    for path in git.grep_files(repo, sha, AC_TAG_GREP):
        if end_to_end(path) or path.endswith(".feature"):
            continue
        held = git.show(repo, sha, path) or ""
        found += [Scenario(path, i, tags, BATTERY) for i, tags in battery_blocks(held, ids)]
    return found


def scan(repo: str, sha: str, prd: str, phase: str) -> dict[str, list[Covering]]:
    """Returns, per AC id of the phase, the scenarios of the repo at `sha` tagged with it."""
    return tagged(scenarios(repo, sha), prd, phase)


def tagged(listed: list[Scenario], prd: str, phase: str) -> dict[str, list[Covering]]:
    """Returns, per AC id of the phase, the scenarios of `listed` (as `scenarios` returns them)
    tagged with it."""
    pattern = tag_pattern(prd, phase)
    found: dict[str, list[Covering]] = {}
    for item in listed:
        for ident in dict.fromkeys(m.upper() for m in pattern.findall(" ".join(item.tags))):
            found.setdefault(ident, []).append(Covering(item.file, item.name, item.stage))
    return found


def slug(text: str) -> str:
    """Returns `text` folded into words joined by `_`, the way a test function is named."""
    return re.sub(r"\W+", "_", fold(text)).strip("_")


def fixed_part(name: str) -> str:
    """Returns the part of a test title known before it runs: all of it, or what comes before
    its first `${...}` when it is a template literal filled per case."""
    return name.split("${", 1)[0]


def spec_texts(repo: str, sha: str, specs: list[str]) -> dict[str, str]:
    """Returns the content at `sha` of the selected spec files that exist there."""
    texts = {spec: git.show(repo, sha, spec) for spec in specs}
    return {spec: text for spec, text in texts.items() if text is not None}


def running_specs(feature: str, texts: dict[str, str], specs: list[str]) -> list[str] | None:
    """Returns the selected spec files that run `feature`, None when the selection leaves it out.

    A spec runs a feature when it is the feature file itself or its text names the feature file
    (`scenarios("features/x.feature")`). No selected specs at all means every spec was selected,
    so every feature counts as run, with no spec to name.
    """
    if not specs:
        return []
    name = feature.rsplit("/", 1)[-1]
    found = [spec for spec in specs if spec == feature or name in texts.get(spec, "")]
    return found or None


def _scenario_status(test: Covering, failures: list[str], specs: list[str]) -> str:
    """Returns OK or FAILED for a scenario of a run feature, from the stage's failure lines.

    A failure names the scenario when its line holds the scenario's name or its test-function
    slug; it names the whole feature when it holds the feature file, or a spec that runs it
    with no test name after `::`. A Playwright spec test is named only by its title: the spec's
    own path is in the failure line of every test it holds.
    """
    folded = [fold(line) for line in failures]
    slugs = [slug(line) for line in failures]
    known = fixed_part(test.scenario)
    wanted = slug(known)
    named = bool(wanted) and (
        any(wanted in text for text in slugs) or any(fold(known) in text for text in folded)
    )
    if not test.file.endswith(".feature"):
        return FAILED if named else OK
    whole_file = fold(test.file.rsplit("/", 1)[-1])
    whole = any(whole_file in text for text in folded) or any(
        spec in line and "::" not in line for line in failures for spec in specs
    )
    return FAILED if named or whole else OK


def _playwright_status(
    test: Covering,
    stage_status: str | None,
    failures: list[str],
    selection: Callable[[str], list[str] | None],
) -> str:
    """Returns a Playwright scenario's result: not run when the stage did not run or the selection
    left its file out, unknown when the stage failed with no failure line, else _scenario_status."""
    if stage_status not in ("passed", "failed"):
        return NOT_RUN
    if stage_status == "failed" and not failures:
        return UNKNOWN
    specs = selection(test.file)
    return NOT_RUN if specs is None else _scenario_status(test, failures, specs)


def _battery_status(test: Covering, outcomes: dict[str, str]) -> str:
    """Returns a battery scenario's result from the battery stage's `outcomes` (id -> `label:
    reason`): ok when it passed, failed when it always fails, unknown when it was flaky or failed
    on infrastructure, not run when the stage holds no outcome for its id."""
    label = outcomes.get(test.scenario)
    if label is None:
        return NOT_RUN
    verdict = label.split(":", 1)[0]
    return BATTERY_VERDICTS.get(verdict, UNKNOWN)


def same_file(path: str, printed: str) -> bool:
    """Tells whether a runner that printed `printed` meant the repo file `path`: the same path, or
    its tail after a `/` (the runner ran from a subdirectory such as `backend/`)."""
    return bool(printed) and (path == printed or path.endswith(f"/{printed}"))


def _pytest_failed(test: Covering, line: str) -> bool:
    """Tells whether a pytest failure line names `test`: `FAILED <file>::<name> - ...` (or
    `<name>[<case>]`, or `ERROR` in its setup) names that test only; `ERROR <file> - ...`, a module
    pytest could not collect, names every test of the file."""
    word, _, rest = line.partition(" ")
    if word not in ("FAILED", "ERROR"):
        return False
    printed, held, name = rest.split(" - ", 1)[0].strip().partition("::")
    if not same_file(test.file, printed):
        return False
    return not held or name == test.scenario or name.startswith(f"{test.scenario}[")


def _vitest_failed(test: Covering, line: str) -> bool:
    """Tells whether a vitest failure line names `test`: `FAIL <file> > <describe> > <title>` with
    its title as one of the ` > ` parts (its fixed part when it is a template literal), or
    `FAIL <file> ...` with no title, a file vitest could not run, which names every test of it."""
    word, _, rest = line.partition(" ")
    if word != "FAIL":
        return False
    head, held, titles = rest.partition(" > ")
    if not any(same_file(test.file, token) for token in head.split()):
        return False
    known = fixed_part(test.scenario)
    return not held or any(
        part == test.scenario or (known != test.scenario and part.startswith(known))
        for part in titles.split(" > ")
    )


def judge(
    covered: dict[str, list[Covering]],
    expected: list[str],
    stages: Mapping[str, StageState],
    texts: dict[str, str],
) -> list[Criterion]:
    """Returns `criteria` of the `covered` ACs and the `expected` ids judged by one run's
    `stages`: its Playwright stage with the selection it ran (`texts`, the selected spec files'
    content, see `spec_texts`), its battery once it passed or failed, its unit-test stages."""
    playwright = stages.get(PLAYWRIGHT)
    specs = playwright.specs if playwright else []
    battery = stages.get(BATTERY)
    return criteria(
        covered,
        playwright.status if playwright else None,
        playwright.failures if playwright else [],
        expected,
        lambda feature: running_specs(feature, texts, specs),
        battery.outcomes if battery and battery.status in ("passed", "failed") else None,
        stages,
    )


def holds(test: Covering, ident: str) -> bool:
    """Tells whether the item id `ident` of a stage's results or carried passes is `test`: a
    battery scenario id, a pytest node id, a vitest `file > title` or a Playwright
    `[project] › file:line:col › title` naming its file and its test."""
    if test.stage == BATTERY:
        return ident == test.scenario
    if not same_file(test.file, chain.file_of(test.stage, ident)):
        return False
    known = fixed_part(test.scenario)
    if test.stage == BACKEND:
        name = ident.partition("::")[2]
        return name == test.scenario or name.startswith(f"{test.scenario}[")
    titles = ident.split(" > ")[1:] if test.stage == FRONTEND else ident.split(" › ")[-1:]
    return any(
        title == test.scenario or (known != test.scenario and title.startswith(known))
        for title in titles
    )


def names(test: Covering, stage: str, line: str) -> bool:
    """Tells whether the failing item `line` of stage `stage` (a failure line, or a battery
    scenario id) is the test `test`, as the stage's own judge reads its failure lines."""
    if stage != test.stage:
        return False
    if stage == BATTERY:
        return line == test.scenario
    if stage == BACKEND:
        return _pytest_failed(test, line)
    if stage == FRONTEND:
        return _vitest_failed(test, line)
    return _scenario_status(test, [line], []) == FAILED


def unit_ran(test: Covering, selected: list[str]) -> bool:
    """Tells whether a unit-test stage that ran the affected selection `selected` (its labels,
    none when it ran all its tests) ran the file of `test`. A backend label is a test path, or a
    directory, that holds it. A frontend label `<package>: whole suite` runs every test of the
    package; `<package>: related to <files>` runs the file only when it is one of the files named,
    for which test files import a changed file is not recorded."""
    if not selected:
        return True
    for label in selected:
        if test.stage == BACKEND:
            path = label.split("::", 1)[0].rstrip("/")
            if test.file == path or test.file.startswith(f"{path}/"):
                return True
            continue
        package, _, rest = label.partition(": ")
        prefix = f"{package.rstrip('/')}/"
        if not test.file.startswith(prefix):
            continue
        own = test.file[len(prefix) :]
        if rest == WHOLE_SUITE or (
            rest.startswith(RELATED) and own in rest[len(RELATED) :].split(", ")
        ):
            return True
    return False


def _unit_status(test: Covering, stage: StageState | None) -> str:
    """Returns a unit test's result from the stage that runs it (backend for pytest, frontend for
    vitest): failed when a failure line names it, not run when the stage did not run or its
    selection left the file out, unknown when the stage failed with no failure line or with a
    full list (MAX_FAILURES, so the line of this test may have been cut), else ok."""
    if stage is None or stage.status not in ("passed", "failed"):
        return NOT_RUN
    failed = _pytest_failed if test.stage == BACKEND else _vitest_failed
    if any(failed(test, line) for line in stage.failures):
        return FAILED
    if not unit_ran(test, stage.specs):
        return NOT_RUN
    if stage.status == "failed" and len(stage.failures) in (0, MAX_FAILURES):
        return UNKNOWN
    return OK


def _test_status(
    test: Covering,
    stage_status: str | None,
    failures: list[str],
    selection: Callable[[str], list[str] | None],
    battery: dict[str, str],
    units: Mapping[str, StageState],
) -> str:
    """Returns one covering's result, judged by the stage that runs it: a test the stage did not
    run is ok when the stage carries its pass from an earlier link of the chain; a unit test
    the stage judged ok is not run when the stage's results map lists every item it ran and
    not this one (the test came after the run)."""
    if test.stage == BATTERY:
        status = _battery_status(test, battery)
    elif test.stage in UNIT_STAGES:
        status = _unit_status(test, units.get(test.stage))
    else:
        status = _playwright_status(test, stage_status, failures, selection)
    stage = units.get(test.stage)
    if stage is None:
        return status
    if status == NOT_RUN and any(holds(test, ident) for ident in stage.carried):
        return OK
    if (
        status == OK
        and test.stage in UNIT_STAGES
        and stage.results
        and not any(holds(test, ident) for ident in stage.results)
    ):
        return NOT_RUN
    return status


def status_of(
    tests: list[Covering],
    stage_status: str | None,
    failures: list[str],
    selection: Callable[[str], list[str] | None] = lambda feature: [],
    battery: dict[str, str] | None = None,
    units: Mapping[str, StageState] | None = None,
) -> str:
    """Returns an AC's result from the Playwright stage and the selection it ran with, the
    battery stage's outcomes per scenario id (`battery`, None when it did not run) and the run's
    stages by name (`units`), of which the backend and frontend ones judge unit tests.

    `selection` maps a feature file to the selected specs that run it (see `running_specs`).
    Without a scenario the AC is untested. A Playwright scenario is judged by _playwright_status,
    a battery scenario by _battery_status, a unit test by _unit_status. Over several scenarios a
    failure wins, then unknown, then not run.
    """
    if not tests:
        return UNTESTED
    results = [
        _test_status(test, stage_status, failures, selection, battery or {}, units or {})
        for test in tests
    ]
    for state in (FAILED, UNKNOWN, NOT_RUN):
        if state in results:
            return state
    return OK


def criteria(
    covered: dict[str, list[Covering]],
    stage_status: str | None,
    failures: list[str],
    expected: list[str],
    selection: Callable[[str], list[str] | None] = lambda feature: [],
    battery: dict[str, str] | None = None,
    units: Mapping[str, StageState] | None = None,
) -> list[Criterion]:
    """Returns every AC of the phase, in id order: the tagged ones plus the `expected` ids, each
    judged by status_of."""
    ids = sorted({*covered, *(e.upper() for e in expected)})
    return [
        Criterion(
            i,
            tuple(covered.get(i, ())),
            status_of(covered.get(i, []), stage_status, failures, selection, battery, units),
        )
        for i in ids
    ]
