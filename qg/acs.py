"""Acceptance criteria of a PRD phase: the `@<prd>-<phase>-ACnn` tags of the repo's feature
scenarios and Playwright tests."""

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from qg import git

FEATURES_DIR = "tests/e2e/features"
SPEC_FILE = re.compile(r"\.(?:spec|test)\.[cm]?[jt]sx?$")
STRING = r"""(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
SPEC_CALL = re.compile(
    rf"(?<![\w.$])(?:test|it|describe)(?:\.(?:describe|only|fail|slow|serial|parallel))*"
    rf"\s*\(\s*({STRING})(?:\s*,\s*(\{{[^{{}}]*\}}))?"
)
TAG_OPTION = re.compile(rf"\btag\s*:\s*(\[[^\]]*\]|{STRING})")
TITLE_TAG = re.compile(r"@[\w-]+")
OK = "ok"
FAILED = "failed"
UNTESTED = "untested"
UNKNOWN = "unknown"
NOT_RUN = "not_run"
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
    """One scenario that carries an AC tag: its feature file and its name."""

    file: str
    scenario: str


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


def scenarios(repo: str, sha: str) -> list[tuple[str, str, tuple[str, ...]]]:
    """Returns (file, name, tags) of every scenario the repo's end-to-end tests hold at `sha`.

    These are the scenarios of the feature files under FEATURES_DIR and the tagged tests of every
    Playwright spec file (`*.spec.ts`, `*.test.js` and the like); an untagged spec test names no
    criterion and no owner, and is left out.
    """
    listed = git.out(repo, "ls-tree", "-r", sha).splitlines()
    files = {
        path: entry.split()[2]
        for entry, path in (line.split("\t", 1) for line in listed)
        if entry.split()[1] == "blob"
        and (
            (path.startswith(f"{FEATURES_DIR}/") and path.endswith(".feature"))
            or SPEC_FILE.search(path)
        )
    }
    texts = git.blobs(repo, list(dict.fromkeys(files.values())))
    found: list[tuple[str, str, tuple[str, ...]]] = []
    for path, oid in files.items():
        text = texts[oid].decode(errors="replace")
        if path.endswith(".feature"):
            found += [(path, name, tags) for name, tags in walk(text)]
        else:
            found += [(path, name, tags) for name, tags in spec_tests(text) if tags]
    return found


def scan(repo: str, sha: str, prd: str, phase: str) -> dict[str, list[Covering]]:
    """Returns, per AC id of the phase, the scenarios of the repo at `sha` tagged with it."""
    pattern = tag_pattern(prd, phase)
    found: dict[str, list[Covering]] = {}
    for file, name, tags in scenarios(repo, sha):
        for ident in dict.fromkeys(m.upper() for m in pattern.findall(" ".join(tags))):
            found.setdefault(ident, []).append(Covering(file, name))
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


def status_of(
    tests: list[Covering],
    stage_status: str | None,
    failures: list[str],
    selection: Callable[[str], list[str] | None] = lambda feature: [],
) -> str:
    """Returns an AC's result from the Playwright stage and the selection it ran with.

    `selection` maps a feature file to the selected specs that run it (see `running_specs`).
    Without a scenario the AC is untested. When the stage did not run, or the scenario's file was
    outside the selection, it is not run. A stage that ran proves a scenario passed unless a failure
    line names it; a stage that failed with no failure line at all (a crash, a timeout) proves
    nothing. Over several scenarios a failure wins, then unknown, then not run.
    """
    if not tests:
        return UNTESTED
    if stage_status not in ("passed", "failed"):
        return NOT_RUN
    if stage_status == "failed" and not failures:
        return UNKNOWN
    results = []
    for test in tests:
        specs = selection(test.file)
        results.append(NOT_RUN if specs is None else _scenario_status(test, failures, specs))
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
) -> list[Criterion]:
    """Returns every AC of the phase, in id order: the tagged ones plus the `expected` ids."""
    ids = sorted({*covered, *(e.upper() for e in expected)})
    return [
        Criterion(
            i,
            tuple(covered.get(i, ())),
            status_of(covered.get(i, []), stage_status, failures, selection),
        )
        for i in ids
    ]
