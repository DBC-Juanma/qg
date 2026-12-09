"""The audit memory of one repository: each root-cause problem of its audit and every attempt to
fix it, the seed and the noise floor they were judged on, so the planning session sees what was
tried before it plans the next change. No lens or refuter reads it: the jail masks the file.

`.qg/audit-memory.json` holds the memory and the seeds' answer keys live apart (2d of the plan);
qg holds the format and the checks: a key against its commits (graders checked before anything is
billed), a prompt diff against a key (no leak of the seed into the audit), the noise floor and
the paired decision."""

import copy
import json
import math
import re
from dataclasses import MISSING, asdict, dataclass, field
from pathlib import Path
from typing import Any

from qg import git
from qg.util import atomic_write, die

FILE = ".qg/audit-memory.json"
VERSION = 1
KINDS = ("planted", "lookalike", "control")
QG_ROOT = str(Path(__file__).resolve().parents[1])
LEAK_PATHS = (":(glob)qg/audit_*_prompt.md", ":(glob)qg/profiles/*.json", ":(glob)workflow/skills/qg/**")
NOISE_RUNS = 3
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class Attempt:
    """One change tried against a problem: what it changed, predicted first, then what it did."""

    id: str
    qg: str
    changed: str
    files: list[str]
    seed: str
    lens_model: str
    refuter_model: str
    hypothesis: str
    primary: str
    sample: str
    predicted: list[str]
    fixed: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    planted_queued: str = ""
    lookalikes_queued: int | None = None
    lines_unread: int | None = None
    cost_usd: float | None = None
    runs: list[str] = field(default_factory=list)
    accepted: bool | None = None
    backfilled: bool = False


@dataclass
class Problem:
    """One root-cause problem of the audit and the attempts made on it, oldest first."""

    id: str
    name: str
    opened: str
    attempts: list[Attempt] = field(default_factory=list)


@dataclass
class Noise:
    """The unchanged audit run NOISE_RUNS times on a seed: per case, how many runs passed it."""

    seed: str
    qg: str
    runs: list[str]
    passes: dict[str, int]
    cost_usd: list[float]
    written: str


@dataclass
class Memory:
    """A repository's audit memory."""

    version: int = VERSION
    problems: list[Problem] = field(default_factory=list)
    noise: list[Noise] = field(default_factory=list)


def _fields(cls: type, raw: Any, where: str) -> dict[str, Any]:
    """Returns `raw` as the keyword arguments of `cls`; exits on an unknown or missing key."""
    if not isinstance(raw, dict):
        die(f"{where}: an object is expected")
    specs = cls.__dataclass_fields__
    unknown = sorted(set(raw) - set(specs))
    if unknown:
        die(f"{where}: unknown key(s) {', '.join(unknown)}")
    missing = sorted(
        name
        for name, spec in specs.items()
        if spec.default is MISSING and spec.default_factory is MISSING and name not in raw
    )
    if missing:
        die(f"{where}: missing key(s) {', '.join(missing)}")
    return raw


def parse(raw: Any, where: str) -> Memory:
    """Returns the memory `raw` holds; exits naming the first thing that is not the format."""
    top = _fields(Memory, raw, where)
    if top.get("version") != VERSION:
        die(f"{where}: version must be {VERSION}")
    problems = []
    for index, item in enumerate(top.get("problems", [])):
        here = f"{where}: problems[{index}]"
        body = dict(_fields(Problem, item, here))
        attempts = [
            Attempt(**_fields(Attempt, one, f"{here}.attempts[{n}]"))
            for n, one in enumerate(body.pop("attempts", []))
        ]
        if not DATE.match(str(body.get("opened", ""))):
            die(f"{here}: opened must be a YYYY-MM-DD date")
        problems.append(Problem(**body, attempts=attempts))
    noise = [Noise(**_fields(Noise, item, f"{where}: noise")) for item in top.get("noise", [])]
    ids = [problem.id for problem in problems]
    if len(set(ids)) != len(ids):
        die(f"{where}: a problem id is repeated")
    return Memory(VERSION, problems, noise)


def load(path: Path) -> Memory:
    """Returns the memory at `path`, an empty one when there is no file."""
    if not path.is_file():
        return Memory()
    return parse(json.loads(path.read_text()), str(path))


def save(path: Path, memory: Memory) -> None:
    """Writes `memory` to `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(asdict(memory), indent=2, ensure_ascii=False) + "\n")


def problem(memory: Memory, ident: str) -> Problem:
    """Returns problem `ident`; exits when there is none."""
    for item in memory.problems:
        if item.id == ident:
            return item
    die(f"no problem {ident!r} in the audit memory")


def predict(memory: Memory, ident: str, attempt: Attempt) -> None:
    """Adds `attempt` to problem `ident` before its run: its prediction, no result yet."""
    if not attempt.backfilled and not (
        attempt.hypothesis and attempt.primary and attempt.sample and attempt.predicted
    ):
        die("an attempt is written with its hypothesis, primary outcome, sample and prediction")
    if attempt.runs or attempt.fixed or attempt.missed or attempt.accepted is not None:
        die("an attempt is predicted before its runs: it carries no result yet")
    held = problem(memory, ident)
    if any(item.id == attempt.id for item in held.attempts):
        die(f"attempt {attempt.id!r} is already written")
    held.attempts.append(copy.deepcopy(attempt))


def record(memory: Memory, ident: str, attempt_id: str, result: dict[str, Any]) -> None:
    """Writes the result of a predicted attempt; its prediction is never changed."""
    fixed_keys = set(Attempt.__dataclass_fields__) - {
        "fixed",
        "missed",
        "planted_queued",
        "lookalikes_queued",
        "lines_unread",
        "cost_usd",
        "runs",
        "accepted",
    }
    touched = sorted(set(result) & fixed_keys)
    if touched:
        die(f"a result cannot change {', '.join(touched)}: the prediction stands as written")
    for item in problem(memory, ident).attempts:
        if item.id == attempt_id:
            if item.runs:
                die(f"attempt {attempt_id!r} already has its result")
            for name, value in result.items():
                setattr(item, name, value)
            return
    die(f"no attempt {attempt_id!r} under problem {ident!r}")


def noise_floor(
    seed: str, qg: str, runs: dict[str, dict[str, bool]], cost: list[float], written: str
) -> Noise:
    """Returns the noise floor of `runs` (run id -> case -> passed) of the unchanged audit."""
    if len(runs) < NOISE_RUNS:
        die(f"a noise floor takes {NOISE_RUNS} runs of the unchanged audit, not {len(runs)}")
    cases = sorted({case for said in runs.values() for case in said})
    passes = {case: sum(said.get(case, False) for said in runs.values()) for case in cases}
    return Noise(seed, qg, sorted(runs), passes, cost, written)


def unstable(noise: Noise) -> list[str]:
    """Returns the cases the unchanged audit passed in some runs and failed in others."""
    return [case for case, n in noise.passes.items() if 0 < n < len(noise.runs)]


def exact_p(old_only: int, new_only: int) -> float:
    """Returns the exact two-sided McNemar p of the discordant pairs."""
    n = old_only + new_only
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(old_only, new_only) + 1)) / 2**n
    return min(1.0, 2 * tail)


@dataclass(frozen=True)
class Decision:
    """Whether a change is kept, from its paired runs against the old audit and the noise."""

    kept: bool
    why: str
    old_only: int
    new_only: int
    p: float


def decide(
    old: dict[str, list[bool]],
    new: dict[str, list[bool]],
    noise: Noise,
    old_cost: float,
    new_cost: float,
) -> Decision:
    """Returns the decision on a change: per case, the old and new arms' pass in run order.

    Kept only when the new arm passes more paired (case, run) than the old one does by more
    than the noise (a case the unchanged audit moves on counts for nothing); inside the noise,
    only when it costs less. A near miss is never rerun.
    """
    old_only = new_only = 0
    shaky = set(unstable(noise))
    for case in sorted(set(old) | set(new)):
        if case in shaky:
            continue
        for was, now in zip(old.get(case, []), new.get(case, []), strict=True):
            old_only += was and not now
            new_only += now and not was
    p = exact_p(old_only, new_only)
    if new_only > old_only:
        return Decision(
            True, f"gains {new_only - old_only} stable pair(s), p = {p:.3f}", old_only, new_only, p
        )
    if new_only == old_only and new_cost < old_cost:
        return Decision(True, "inside the noise and cheaper", old_only, new_only, p)
    why = "loses stable pairs" if old_only > new_only else "inside the noise and not cheaper"
    return Decision(False, why, old_only, new_only, p)


def check_key(repo: str, key: dict[str, Any]) -> list[str]:
    """Returns what is wrong with a seed's answer key against its commits; empty when it holds.

    Each case's commit descends from the key's base; a planted or look-alike case's file is
    changed by `base..sha` and names its symbol at `sha`; a control's file exists at `sha`.
    """
    problems = []
    base = str(key.get("base", ""))
    if not base or not git.ref_exists(repo, base):
        return [f"base {base!r} is not a commit of {repo}"]
    for case, spec in sorted(key.get("cases", {}).items()):
        sha, kind, file, symbol = (str(spec.get(k, "")) for k in ("sha", "kind", "file", "symbol"))
        if kind not in KINDS:
            problems.append(f"{case}: kind {kind!r} is none of {', '.join(KINDS)}")
            continue
        if not sha or not git.is_ancestor(repo, base, sha):
            problems.append(f"{case}: {sha or 'no sha'} does not descend from the base")
            continue
        text = git.show(repo, sha, file)
        if text is None:
            problems.append(f"{case}: {file} is not in {sha[:12]}")
            continue
        if kind != "control" and file not in git.paths_between(repo, base, sha):
            problems.append(f"{case}: {base[:12]}..{sha[:12]} does not change {file}")
        if symbol and symbol not in text:
            problems.append(f"{case}: {file} at {sha[:12]} does not name {symbol}")
    return problems


def prompt_diff(span: str) -> str:
    """Returns qg's diff over `span` of what audit agents are told: prompts, profiles, skills."""
    return git.out(QG_ROOT, "diff", span, "--", *LEAK_PATHS)


def leaks(diff: str, key: dict[str, Any]) -> list[str]:
    """Returns the names of the seed that the lines a prompt or skill diff adds hold.

    A name is a case's file path and file name, its symbol and its rule slugs; a bare stem
    (`router`, `service`) is a word of every prompt and is not one.
    """
    names: set[str] = set()
    for spec in key.get("cases", {}).values():
        file = Path(str(spec.get("file", "")))
        names |= {str(file), file.name} if file.stem not in ("", "__init__") else set()
        names |= {str(spec.get("symbol", ""))} - {""}
        names |= {str(rule) for rule in spec.get("rules", [])}
    added = "\n".join(
        line[1:]
        for line in diff.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )
    return sorted(
        name
        for name in names
        if len(name) > 3
        and re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", added)
    )


def render(memory: Memory) -> list[str]:
    """Returns the memory as lines: each problem, each attempt with its outcome, each floor."""
    lines = []
    for item in memory.problems:
        lines.append(f"{item.id} {item.name} (opened {item.opened})")
        for one in item.attempts:
            outcome = (
                "backfilled"
                if one.backfilled
                else "predicted, not run"
                if not one.runs
                else "kept"
                if one.accepted
                else "refused"
            )
            lines.append(f"  {one.id} qg {one.qg[:12]} seed {one.seed}: {one.changed} ({outcome})")
            lines += [f"    predicted {', '.join(one.predicted)}"] if one.predicted else []
            if one.runs:
                lines.append(
                    f"    fixed {', '.join(one.fixed) or '-'};"
                    f" missed {', '.join(one.missed) or '-'};"
                    f" planted queued {one.planted_queued or '-'}; look-alikes queued"
                    f" {one.lookalikes_queued}; ${one.cost_usd}"
                )
    for floor in memory.noise:
        shaky = unstable(floor)
        lines.append(
            f"noise {floor.seed} qg {floor.qg[:12]} ({len(floor.runs)} runs, {floor.written}):"
            f" unstable {', '.join(shaky) or 'none'}"
        )
    return lines or ["(no audit memory)"]
