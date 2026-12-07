"""The spec review: one confined agent reads a phase's spec and criteria against its diff and the
code at its commit, and reports what is missing, partial, wrong or unasked. Report only: it never
changes a verdict, and it is kept apart from every other finding so no axis masks another."""

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from qg import acs, config, git, jail, paths, phase_scope, queue
from qg import agent as agents
from qg.probe import scratch
from qg.sandbox import Sandbox, base_env
from qg.util import atomic_write, die, fill

PROMPT_FILE = Path(__file__).with_name("spec_prompt.md")
TOOLS = "Read,Glob,Grep,Write"
KINDS = ("missing", "partial", "wrong", "unasked")
QUOTED = ("missing", "partial", "wrong")
MAX_TURNS = 60
MAX_COST_USD = 5.0
TIME_LIMIT_SECONDS = config.SPEC_MINUTES * 60
WHERE = re.compile(r"^(?P<path>[^:]+):(?P<line>\d+)$")


@dataclass
class SpecFinding:
    """One thing the spec asks that the code does not do as asked, or one thing it was not asked."""

    kind: str
    criterion: str
    quote: str
    where: list[str]
    what: str


@dataclass
class Review:
    """What the spec review of one phase said: its findings, what it dropped and what it cost."""

    sha: str
    base: str
    findings: list[SpecFinding] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    cost_usd: float | None = None
    turns: int | None = None


def spec_text(plan: str, criteria: dict[str, list[acs.Covering]]) -> str:
    """Returns spec.md: the plan the session gave, then each criterion with its tests' files."""
    lines = [
        "# The plan given to qg",
        "",
        plan.strip() or "(none)",
        "",
        "# Acceptance criteria",
        "",
    ]
    for ident in sorted(criteria):
        for covering in criteria[ident]:
            lines.append(f"- {covering.scenario} (`{covering.file}`)")
    if not criteria:
        lines.append("(no test carries a criterion tag of this phase)")
    return "\n".join(lines) + "\n"


def names_phase(subject: str, prd: str, phase: str) -> bool:
    """Tells whether a commit subject names phase `prd`-`phase` (`ENT-P2`, `ENT P2`)."""
    tag = rf"(?<![A-Za-z0-9]){re.escape(prd)}[- ]{re.escape(phase)}(?![A-Za-z0-9]|\.\d)"
    return bool(prd and phase and re.search(tag, subject, re.IGNORECASE))


def phase_diff(repo: str, base: str, sha: str, prd: str, phase: str) -> tuple[str, set[str]]:
    """Returns the patch of the phase's own commits in `base..sha` and the files they touch.

    Its own commits are the non-merge ones whose subject names the phase, oldest first; with
    none, the whole `base..sha` diff and every file it touches.
    """
    log = git.out(repo, "log", "--no-merges", "--reverse", "--format=%H%x1f%s", f"{base}..{sha}")
    own = [
        line.partition("\x1f")[0]
        for line in log.splitlines()
        if names_phase(line.partition("\x1f")[2], prd, phase)
    ]
    if not own:
        return git.diff_between(repo, base, sha), set(git.paths_between(repo, base, sha))
    patches = [git.out(repo, "show", "--no-color", "--format=commit %H%n%s", c) for c in own]
    listed = [
        git.out(repo, "diff-tree", "-z", "--no-commit-id", "--name-only", "-r", c) for c in own
    ]
    files = {name for text in listed for name in text.split("\0") if name}
    return "\n\n".join(patches) + "\n", files


def _squash(text: str) -> str:
    """Returns `text` with every run of whitespace made one space, for comparing quotes."""
    return " ".join(text.split())


def _where_ok(entry: str, src: Path) -> bool:
    """Tells whether `entry` is `path:line` of a checkout file with at least that many lines."""
    found = WHERE.match(entry.strip())
    if found is None:
        return False
    file = (src / found["path"]).resolve()
    if not file.is_relative_to(src.resolve()) or not file.is_file():
        return False
    return 1 <= int(found["line"]) <= len(file.read_text(errors="replace").splitlines())


def validate(
    raw: Any, spec: str, src: Path, touched: set[str] | None = None
) -> tuple[list[SpecFinding], list[str]]:
    """Returns the findings of spec.json that hold, and one note per finding dropped and why.

    A finding holds when its kind is known, its quote (required but for `unasked`) is in the
    spec and it has a description; a place that is not a line of the checkout is dropped from it
    with a note, and an `unasked` finding left with no place, or with none in a file of
    `touched` (the files the phase's commits change), is dropped.
    """
    items = raw.get("findings") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return [], ["spec.json holds no `findings` list"]
    kept: list[SpecFinding] = []
    dropped: list[str] = []
    squashed = _squash(spec)
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            dropped.append(f"finding {index}: not an object")
            continue
        kind = str(item.get("kind", ""))
        quote = str(item.get("quote", "")).strip()
        listed = [str(w).strip() for w in item.get("where") or [] if str(w).strip()]
        where = [w for w in listed if _where_ok(w, src)]
        what = str(item.get("what", "")).strip()
        bad = [w for w in listed if w not in where]
        if bad and kind in KINDS:
            dropped.append(
                f"finding {index} ({kind}): place(s) dropped, no such line: {', '.join(bad)}"
            )
        why = (
            f"unknown kind {kind!r}"
            if kind not in KINDS
            else "no quote"
            if kind in QUOTED and not quote
            else "its quote is not in the spec"
            if kind in QUOTED and _squash(quote) not in squashed
            else "no place in the code"
            if kind == "unasked" and not where
            else "no place in a file the phase's commits change"
            if kind == "unasked"
            and touched is not None
            and not any(w.rpartition(":")[0] in touched for w in where)
            else "no description"
            if not what
            else ""
        )
        if why:
            dropped.append(f"finding {index} ({kind}): {why}")
            continue
        kept.append(SpecFinding(kind, str(item.get("criterion", "")).strip(), quote, where, what))
    return kept, dropped


def review(repo: str, sha: str, base: str, plan: str, prd: str, phase: str, run_id: str) -> Review:
    """Runs the spec review of `base..sha` against `plan` and the criteria of `prd`-`phase`.

    Its files go to the run's `spec` directory; the agent reads a fresh checkout of `sha`.
    """
    out = paths.run_dir(run_id) / "spec"
    out.mkdir(parents=True, exist_ok=True)
    paths.logs_dir(run_id).mkdir(exist_ok=True)
    (out / "spec.json").unlink(missing_ok=True)
    criteria = acs.scan(repo, sha, prd, phase) if prd and phase else {}
    spec = spec_text(plan, criteria)
    atomic_write(out / "spec.md", spec)
    patch, touched = phase_diff(repo, base, sha, prd, phase)
    atomic_write(out / "diff.patch", patch)
    prompt = fill(PROMPT_FILE.read_text(), {"out": str(out), "max_turns": str(MAX_TURNS)})
    needed = TIME_LIMIT_SECONDS + jail.LOGIN_MARGIN_SECONDS
    jail.ensure_login(jail.claude_binary(), base_env(), needed)
    found = Review(sha, base)
    with scratch(repo, sha, paths.run_dir(run_id) / "spec-src") as src:
        box = Sandbox(run_id, repo, sha, src, paths.run_dir(run_id), None, None, {})
        started = time.monotonic()
        agent = agents.confined(
            box,
            prompt,
            name="spec",
            stage="qa",
            tools=TOOLS,
            edits=False,
            max_turns=MAX_TURNS,
            max_cost_usd=MAX_COST_USD,
            out_dir=out,
            limit=TIME_LIMIT_SECONDS,
            needed=needed - (time.monotonic() - started),
        )
        found.problems, found.cost_usd, found.turns = agent.problems, agent.cost_usd, agent.turns
        written = out / "spec.json"
        if written.is_file():
            found.findings, found.dropped = validate(
                json.loads(written.read_text()), spec, src, touched
            )
        else:
            found.problems.append("the spec agent wrote no spec.json")
    atomic_write(out / "review.json", json.dumps(asdict(found), indent=2) + "\n")
    return found


def for_run(run_id: str) -> Review:
    """Runs the spec review of a phase run: its plan, its criteria, its base to its commit."""
    request = queue.load_request(run_id)
    if not request.base:
        die(f"run {run_id} has no base: there is no phase diff to review")
    plan = phase_scope.explicit_plan(run_id)
    if not plan and not (request.prd and request.phase):
        die(f"run {run_id} has neither a --plan nor --prd/--phase: there is no spec to review")
    return review(request.repo, request.sha, request.base, plan, request.prd, request.phase, run_id)


def render(found: Review) -> list[str]:
    """Returns the review as report lines, one block per finding."""
    lines = [
        f"Spec review of {found.base[:12]}..{found.sha[:12]}: {len(found.findings)} finding(s)"
        + (f", ${found.cost_usd:.2f}" if found.cost_usd is not None else "")
    ]
    for item in found.findings:
        said = f" ({item.criterion})" if item.criterion else ""
        lines.append(f"- {item.kind}{said}: {item.what}")
        lines += [f"  spec: {item.quote}"] if item.quote else []
        lines += [f"  code: {', '.join(item.where)}"] if item.where else []
    lines += [f"dropped: {note}" for note in found.dropped]
    lines += [f"problem: {note}" for note in found.problems]
    return lines
