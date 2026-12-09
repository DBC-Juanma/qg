"""The nightly audit inside S0: deterministic tools over the night's diff, then, per lens, one
confined agent per commit part not audited before, then a refuter that tries to disprove that
part's findings; what it confirms goes to the queue, what it refutes only to the report, and the
part goes to the ledger so no later night reads it again. Nothing is capped but the time a hung
agent or audit may take: reaching it fails the audit in the security lens, which runs first, and
defers the parts every other lens has left to the next night, whose audit starts from the same
base while it is at most CARRY_DAYS old. A lens reads AUDIT_WORKERS parts at once."""

import fnmatch
import json
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qg import agent as agents
from qg import backlog, config, git, jail, languages, ledger, paths, proc, queue, redact, usage
from qg.config import Config
from qg.sandbox import Sandbox, base_env
from qg.util import atomic_write, fill, now_iso

PROMPTS = Path(__file__).parent
REFUTER_PROMPT = PROMPTS / "audit_refute_prompt.md"
LENS_TOOLS = "Read,Glob,Grep,Write"
LENS_MODEL = "sonnet"
SEVERITIES = ("P0", "P1", "P2", "P3")
CONFIRMED, REFUTED = "confirmed", "refuted"
TOOL_SECONDS = 600
CHUNK_FILES = 25
CHUNK_LINES = 3000
REFUTE_BATCH = 8
AGENT_MINUTES = 30
AUDIT_WORKERS = 4
READ_ATTEMPTS = 3
RETRY_FILES = 3
SECURITY_UNREAD_NIGHTS = 2
ROTATOR_GRACE_SECONDS = 900
RESET_MARGIN_SECONDS = 120
BACKOFF_SECONDS = 300
BACKOFF_MAX_SECONDS = 1800
NUMBERED = re.compile(r"^\s*(\d+)\t(.*)$", re.MULTILINE)
READ_LINE_CHARS = 2000
FOLD_CHARS = 1000
SHOWN_WHOLE = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf")
PYTHON_SUFFIXES = (".py",)
WEB_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs")
BACKEND_SUFFIXES = (*PYTHON_SUFFIXES, *languages.SUFFIXES)
SOURCE_SUFFIXES = (*PYTHON_SUFFIXES, *WEB_SUFFIXES, *languages.SUFFIXES)
SEMGREP_PACKS = ("python", "fastapi", "typescript", "react", "sql-injection", "jwt")
SEMGREP_URL = "https://semgrep.dev/c/p/{pack}"
SEMGREP_SUFFIXES = (*PYTHON_SUFFIXES, *WEB_SUFFIXES)
RUFF_RULES = ("S", "PERF")
LOCKFILES = (
    "uv.lock",
    "poetry.lock",
    "requirements*.txt",
    "yarn.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "go.mod",
)
IGNORE_FILE = ".qgignore"
GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
TOOLS = ("ruff", "semgrep", "gitleaks", "osv-scanner")
NEW_FILE = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)
RULE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
SECURITY = "security"
DOCS_FILE = "docs.txt"
POLICIES_FILE = "policies.txt"
POLICY_NAMES = (
    "Content-Security-Policy",
    "Access-Control-Allow-Origin",
    "Strict-Transport-Security",
    "X-Frame-Options",
    "frame-ancestors",
    "CORSMiddleware",
    "allow_origins",
    "ALLOWED_HOSTS",
    "TrustedHostMiddleware",
    "CSRF_TRUSTED_ORIGINS",
    "SESSION_COOKIE_",
    "SameSite",
)
TEST_DIRS = {"tests", "test", "__tests__", "spec", "e2e"}
TEST_NAME = re.compile(r"(^test_|_test\.|\.test\.|\.spec\.)")
DEFAULT_DOC = "CLAUDE.md"
BASIS_LENSES = ("architecture", "practices")
GENERIC = "generic"
DOCUMENTED = re.compile(r"^documented: (\S+):(\d+)$")
CARRY_DAYS = 7
SHARED = threading.Lock()
LOGIN = threading.Lock()
WORKER = threading.local()
LENS_SUFFIXES = {
    "architecture": SOURCE_SUFFIXES,
    "practices": SOURCE_SUFFIXES,
    "api": BACKEND_SUFFIXES,
    "concurrency": BACKEND_SUFFIXES,
    "performance": BACKEND_SUFFIXES,
}


class AuditFailure(Exception):
    """A reason the audit cannot go on; its text becomes the simplify stage's summary."""


class UnitFailure(AuditFailure):
    """A reason one unit cannot be finished; the lens goes on with the others and fails after."""


class NoFindings(UnitFailure):
    """A lens agent ended without a valid findings file; `cost` is what its run cost."""

    def __init__(self, text: str, cost: float) -> None:
        super().__init__(text)
        self.cost = cost


class Unread(UnitFailure):
    """A lens left lines of a unit unread after READ_ATTEMPTS rounds: `left` names them per file
    (`file lines a-b; ...`), `cost` is what the rounds cost. The unit is kept in the ledger as
    unread and read first the next night; the audit does not fail on it, unless the security lens
    first left it unread SECURITY_UNREAD_NIGHTS nights or more before."""

    def __init__(self, text: str, left: str, cost: float) -> None:
        super().__init__(text)
        self.left = left
        self.cost = cost


class OutOfTime(AuditFailure):
    """The audit's time limit passed: a failure in the security lens, a deferral in the others."""


@dataclass(frozen=True)
class Hit:
    """One result of a deterministic tool, kept only on a line the night's diff adds."""

    tool: str
    file: str
    line: int
    rule: str
    message: str


@dataclass(frozen=True)
class Unit:
    """What one lens agent reviews: one commit's reviewed files, or one part of them when the
    commit holds more than CHUNK_FILES; `others` are the files it changes outside the review,
    such as a lockfile."""

    sha: str
    subject: str
    files: tuple[str, ...]
    others: tuple[str, ...]
    part: int
    parts: int


@dataclass(frozen=True)
class Audited:
    """What the audit tells S0: one note for the stage summary and what its agents cost."""

    note: str
    cost_usd: float


def fetch_rules() -> list[Path]:
    """Downloads the semgrep registry packs into STATE_ROOT/audit/semgrep; returns their files."""
    paths.AUDIT_RULES.mkdir(parents=True, exist_ok=True)
    written = []
    for pack in SEMGREP_PACKS:
        with urllib.request.urlopen(SEMGREP_URL.format(pack=pack), timeout=60) as answer:
            body = answer.read().decode()
        target = paths.AUDIT_RULES / f"{pack}.yml"
        atomic_write(target, body)
        written.append(target)
    return written


def rule_files() -> list[Path]:
    """Returns the downloaded semgrep packs; fails when one is missing."""
    found = [paths.AUDIT_RULES / f"{pack}.yml" for pack in SEMGREP_PACKS]
    missing = [path.name for path in found if not path.is_file()]
    if missing:
        raise AuditFailure(f"semgrep rules missing ({', '.join(missing)}): run `qg audit-rules`")
    return found


def added_by_file(diff: str) -> dict[str, set[int]]:
    """Returns, per file of a unified diff with no context, the new-side lines it adds."""
    heads = list(NEW_FILE.finditer(diff))
    ends = [head.start() for head in heads[1:]] + [len(diff)] * bool(heads)
    return {
        head.group(1): git.added_lines(diff[head.end() : end])
        for head, end in zip(heads, ends, strict=True)
    }


def _tool(
    command: list[str], src: Path, ok: tuple[int, ...] = (0,), env: dict[str, str] | None = None
) -> str:
    """Runs a tool in `src` with `env` added to the allowlisted environment; returns its stdout."""
    result = proc.run(command, cwd=src, env=base_env() | (env or {}), timeout=TOOL_SECONDS)
    if result.returncode not in ok:
        raise AuditFailure(
            f"{command[0]} failed ({result.returncode}): {result.stderr.strip()[:300]}"
        )
    return result.stdout


def _relative(name: str, src: Path) -> str:
    """Returns a tool's path relative to the checkout."""
    path = Path(name)
    return str(path.relative_to(src)) if path.is_absolute() else name


def ruff_hits(src: Path, files: list[str], added: dict[str, set[int]]) -> list[Hit]:
    """Returns ruff's security and performance results on added lines of the Python files."""
    python = [name for name in files if name.endswith(".py")]
    if not python:
        return []
    raw = _tool(
        [
            "ruff",
            "check",
            "--no-cache",
            "--exit-zero",
            "--extend-select",
            ",".join(RUFF_RULES),
            "--output-format",
            "json",
            *python,
        ],
        src,
    )
    hits = []
    for item in json.loads(raw or "[]"):
        name, line, code = _relative(item["filename"], src), item["location"]["row"], item["code"]
        if code and code.rstrip("0123456789") in RUFF_RULES and line in added.get(name, ()):
            hits.append(Hit("ruff", name, line, code, item["message"]))
    return hits


def semgrep_hits(src: Path, files: list[str], added: dict[str, set[int]]) -> list[Hit]:
    """Returns semgrep's results on added lines, from the downloaded registry packs."""
    targets = [name for name in files if name.endswith(SEMGREP_SUFFIXES)]
    if not targets:
        return []
    configs = [arg for path in rule_files() for arg in ("--config", str(path))]
    raw = _tool(
        [
            "semgrep",
            "scan",
            *configs,
            "--json",
            "--metrics=off",
            "--disable-version-check",
            "--quiet",
            *targets,
        ],
        src,
    )
    hits = []
    for item in json.loads(raw)["results"]:
        name, line = _relative(item["path"], src), item["start"]["line"]
        if line in added.get(name, ()):
            rule = item["check_id"].rsplit(".", 1)[-1]
            hits.append(Hit("semgrep", name, line, rule, item["extra"]["message"].strip()))
    return hits


def ignored(repo: str, sha: str) -> set[str]:
    """Returns the files of `sha` the protected ref's .qgignore matches, by git; none without it."""
    protected = git.resolve_commit(repo, config.protected_ref(repo))
    patterns = git.show(repo, protected, IGNORE_FILE)
    if patterns is None:
        return set()
    with tempfile.TemporaryDirectory(prefix="qg-qgignore-") as scratch:
        listed = Path(scratch) / "patterns"
        listed.write_text(patterns)
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        _tool([*GIT, "-C", repo, "read-tree", sha], Path(scratch), env=index)
        raw = _tool(
            [
                *GIT,
                "-C",
                repo,
                f"--work-tree={scratch}",
                "ls-files",
                "-z",
                "--cached",
                "--ignored",
                f"--exclude-from={listed}",
            ],
            Path(scratch),
            env=index,
        )
    return {name for name in raw.split("\0") if name}


def gitleaks_hits(src: Path, base: str, sha: str, out: Path) -> list[Hit]:
    """Returns the secrets gitleaks finds in the commits base..sha, redacted by gitleaks."""
    _tool(
        [
            "gitleaks",
            "git",
            f"--log-opts={base}..{sha}",
            "--redact",
            "--no-banner",
            "--exit-code",
            "0",
            "--report-format",
            "json",
            "--report-path",
            str(out),
            str(src),
        ],
        src,
    )
    return [
        Hit("gitleaks", item["File"], item["StartLine"], item["RuleID"], item["Description"])
        for item in json.loads(out.read_text() or "[]")
    ]


def lockfiles(src: Path, tracked: list[str]) -> list[str]:
    """Returns the tracked dependency lockfiles of the checkout."""
    return [
        name
        for name in tracked
        if any(fnmatch.fnmatchcase(Path(name).name, pattern) for pattern in LOCKFILES)
        and (src / name).is_file()
    ]


def osv_hits(src: Path, locks: list[str]) -> list[Hit]:
    """Returns the known vulnerabilities osv-scanner reports for the packages of the lockfiles."""
    if not locks:
        return []
    raw = _tool(
        [
            "osv-scanner",
            "scan",
            "source",
            "--format",
            "json",
            *[arg for name in locks for arg in ("--lockfile", name)],
        ],
        src,
        ok=(0, 1),
    )
    hits = []
    for result in json.loads(raw).get("results") or []:
        name = _relative(result["source"]["path"], src)
        for found in result.get("packages") or []:
            package = found["package"]
            for vuln in found.get("vulnerabilities") or []:
                summary = vuln.get("summary") or vuln.get("details", "")[:160]
                message = f"{package['name']} {package['version']}: {summary}"
                hits.append(Hit("osv-scanner", name, 0, vuln["id"], message))
    return hits


def collect(box: Sandbox, base: str, files: list[str], adir: Path) -> list[Hit]:
    """Runs every deterministic tool over the reviewed `files` and the commits base..sha; returns
    the hits they keep."""
    missing = [name for name in TOOLS if shutil.which(name, path=base_env().get("PATH")) is None]
    if missing:
        raise AuditFailure(f"audit tools not on PATH: {', '.join(missing)}")
    added = added_by_file(git.out(box.repo, "diff", "-U0", f"{base}..{box.sha}"))
    tracked = git.out(box.repo, "ls-files", "-z").split("\0")
    return [
        *ruff_hits(box.src, files, added),
        *semgrep_hits(box.src, files, added),
        *gitleaks_hits(box.src, base, box.sha, adir / "gitleaks.json"),
        *osv_hits(box.src, lockfiles(box.src, tracked)),
    ]


def _text(raw: dict[str, Any], key: str, where: str) -> str:
    """Returns a non-empty string field of an agent's JSON, one line, or fails the audit."""
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AuditFailure(f"{where}: `{key}` must be a non-empty string")
    return " ".join(value.split())


def read_findings(path: Path, src: Path, lens: str) -> list[dict]:
    """Returns a lens's findings, most severe first; a missing or malformed file fails the
    audit."""
    try:
        said = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise AuditFailure(f"the {lens} lens left no valid {path.name}: {exc}") from exc
    if not isinstance(said, dict) or not isinstance(said.get("findings"), list):
        raise AuditFailure(f"the {lens} lens's {path.name} has no `findings` list")
    findings = []
    for index, raw in enumerate(said["findings"]):
        where = f"{lens} finding {index}"
        if not isinstance(raw, dict):
            raise AuditFailure(f"{where}: expected an object")
        found = {key: _text(raw, key, where) for key in ("file", "symbol", "rule", "title")}
        found |= {key: _text(raw, key, where) for key in ("severity", "evidence", "fix")}
        line = raw.get("line")
        if isinstance(line, bool) or not isinstance(line, int) or line < 0:
            raise AuditFailure(f"{where}: `line` must be an integer >= 0")
        if found["severity"] not in SEVERITIES:
            raise AuditFailure(f"{where}: `severity` must be one of {', '.join(SEVERITIES)}")
        if not RULE.match(found["rule"]):
            raise AuditFailure(f"{where}: `rule` must be a lowercase-hyphen slug")
        if not (src / found["file"]).is_file():
            raise AuditFailure(f"{where}: {found['file']} is not a file of the checkout")
        if lens in BASIS_LENSES:
            found["basis"] = _basis(raw, where, src)
        findings.append({**found, "line": line})
    findings.sort(key=lambda found: SEVERITIES.index(found["severity"]))
    return findings


def _basis(raw: dict, where: str, src: Path) -> str:
    """Returns a finding's `basis`: `generic`, or `documented: <file>:<line>` naming a file of
    the checkout."""
    basis = _text(raw, "basis", where)
    documented = DOCUMENTED.match(basis)
    if basis != GENERIC and not documented:
        raise AuditFailure(f"{where}: `basis` must be `{GENERIC}` or `documented: <file>:<line>`")
    if documented and not (src / documented.group(1)).is_file():
        raise AuditFailure(f"{where}: `basis` names {documented.group(1)}, not a file")
    return basis


def read_verdicts(path: Path, count: int) -> dict[int, dict[str, str]]:
    """Returns the refuter's verdict per finding index; an index it left out has none. A missing
    or malformed file fails the audit."""
    try:
        said = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise AuditFailure(f"the refuter left no valid {path.name}: {exc}") from exc
    if not isinstance(said, dict) or not isinstance(said.get("verdicts"), list):
        raise AuditFailure(f"the refuter's {path.name} has no `verdicts` list")
    verdicts = {}
    for raw in said["verdicts"]:
        index = raw.get("index") if isinstance(raw, dict) else None
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < count:
            raise AuditFailure(f"the refuter's verdict {raw!r} names no finding")
        verdict = _text(raw, "verdict", f"verdict {index}")
        if verdict not in (CONFIRMED, REFUTED):
            raise AuditFailure(f"verdict {index}: `verdict` must be {CONFIRMED} or {REFUTED}")
        severity = raw.get("severity", "")
        if verdict == CONFIRMED and severity not in SEVERITIES:
            raise AuditFailure(f"verdict {index}: a confirmation gives a `severity` P0..P3")
        verdicts[index] = {
            "verdict": verdict,
            "severity": severity,
            "why": _text(raw, "why", f"verdict {index}"),
        }
    return verdicts


def finding_key(lens: str, found: dict) -> str:
    """Returns what identifies a finding in the queue: its lens, file, rule and symbol."""
    return "\0".join((lens, found["file"], found["rule"], found["symbol"]))


def queue_item(lens: str, found: dict, severity: str, secrets: tuple[str, ...]) -> backlog.Item:
    """Returns the queue item of a confirmed finding, identified by lens, file, rule and symbol."""
    title = redact.clean(found["title"], secrets)
    return backlog.Item(
        id="",
        file=found["file"],
        text=f"{found['file']}:{found['line']} [{severity} {lens}/{found['rule']}] {title}",
        run_id="",
        sha="",
        when="",
        lens=lens,
        severity=severity,
        evidence=redact.clean(
            found["evidence"] + (f" (basis: {found['basis']})" if "basis" in found else ""),
            secrets,
        ),
        fix=redact.clean(found["fix"], secrets),
        key=finding_key(lens, found),
    )


def known_block(items: list[backlog.Item], lens: str) -> str:
    """Returns what a lens's prompt says of the queue: findings it must not report again."""
    listed = [
        f"- [{item.id}] {item.text} ({item.status})"
        for item in items
        if item.lens == lens and item.status != backlog.DONE
    ]
    return "\n".join(listed) if listed else "None yet."


def line_count(repo: str, sha: str, name: str) -> int:
    """Returns how many lines `name` holds at `sha`; 0 when the commit deletes it."""
    shown = git.show(repo, sha, name)
    return 0 if shown is None else shown.count("\n") + 1


def pack(names: list[str], lines: Callable[[str], int]) -> list[list[str]]:
    """Returns `names` in order, cut into parts of at most CHUNK_FILES files and CHUNK_LINES
    lines; a file longer than CHUNK_LINES is a part of its own."""
    parts: list[list[str]] = []
    current: list[str] = []
    held = 0
    for name in names:
        size = lines(name)
        if current and (len(current) == CHUNK_FILES or held + size > CHUNK_LINES):
            parts.append(current)
            current, held = [], 0
        current.append(name)
        held += size
    if current:
        parts.append(current)
    return parts


def units(repo: str, base: str, sha: str, files: list[str]) -> tuple[list[Unit], list[str]]:
    """Returns the units of base..sha, oldest commit first, merges left out, and the commits that
    change none of the reviewed `files`."""
    reviewed = set(files)
    found: list[Unit] = []
    no_code = []
    for commit in git.out(repo, "rev-list", "--reverse", "--no-merges", f"{base}..{sha}").split():
        subject = git.out(repo, "log", "-1", "--format=%s", commit)
        listed = git.out(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", commit)
        changed = tuple(name for name in listed.split("\0") if name)
        mine = sorted(name for name in changed if name in reviewed)
        others = tuple(name for name in changed if name not in reviewed)
        if not mine:
            no_code.append(f"{commit[:9]} {subject}")
            continue
        chunks = pack(mine, lambda name, at=commit: line_count(repo, at, name))
        found += [
            Unit(commit, subject, tuple(chunk), others, number, len(chunks))
            for number, chunk in enumerate(chunks, 1)
        ]
    return found, no_code


def audited(repo: str, lens: str) -> set[tuple[str, str]]:
    """Returns the (commit, file) pairs of `repo` that the lens finished in a recorded unit; a
    unit recorded as unread finished none."""
    return {
        (entry["commit"], name)
        for entry in ledger.entries(repo)
        if entry["lens"] == lens and "unread" not in entry
        for name in entry["files"]
    }


def _entry(lens: str, unit: Unit, run_id: str) -> dict[str, Any]:
    """Returns the ledger entry of `unit` read by the lens in run `run_id`."""
    return {
        "lens": lens,
        "commit": unit.sha,
        "subject": unit.subject,
        "part": unit.part,
        "parts": unit.parts,
        "files": list(unit.files),
        "run_id": run_id,
        "when": now_iso(),
    }


def record(repo: str, lens: str, unit: Unit, run_id: str) -> None:
    """Adds to the ledger of `repo` a unit the lens finished: every line read, every finding
    judged, what the refuter confirmed queued."""
    ledger.write(repo, [*ledger.entries(repo), _entry(lens, unit, run_id)])


def _same(entry: dict[str, Any], lens: str, sha: str, part: int) -> bool:
    """Tells whether a ledger entry is about part `part` of commit `sha` read by the lens."""
    return (entry["lens"], entry["commit"], entry["part"]) == (lens, sha, part)


def record_unread(repo: str, lens: str, unit: Unit, run_id: str, left: str) -> int:
    """Keeps in the ledger of `repo` a unit the lens left unread, with the lines `left` unread:
    it replaces the unit's earlier unread entry and keeps the night it was first left unread.
    Returns how many nights ago that was, in whole days rounded."""
    entries = ledger.entries(repo)
    earlier = [e for e in entries if "unread" in e and _same(e, lens, unit.sha, unit.part)]
    entry = _entry(lens, unit, run_id)
    since = earlier[0]["since"] if earlier else entry["when"]
    kept = [e for e in entries if e not in earlier]
    ledger.write(repo, [*kept, entry | {"unread": left, "since": since}])
    elapsed = datetime.fromisoformat(entry["when"]) - datetime.fromisoformat(since)
    return round(elapsed.total_seconds() / 86400)


def carried(repo: str, lens: str, usable: Callable[[str], bool]) -> tuple[list[Unit], list[str]]:
    """Returns the units the lens left unread on earlier nights, oldest first, holding only their
    files that `usable` keeps at tonight's tip, and what it dropped: a file it does not keep
    leaves the unread entry, a part left with none leaves the ledger, each named for tonight's
    report."""
    entries = ledger.entries(repo)
    found: list[Unit] = []
    gone: list[str] = []
    for entry in ledger.outstanding(repo):
        if entry["lens"] != lens:
            continue
        files = [name for name in entry["files"] if usable(name)]
        dropped = [name for name in entry["files"] if name not in files]
        if dropped:
            gone.append(
                f"the {lens} lens's unread {entry['commit'][:9]} part {entry['part']}: "
                f"{', '.join(dropped)} no longer at the tip"
            )
            at = entries.index(entry)
            entries[at : at + 1] = [entry | {"files": files}] if files else []
        if files:
            found.append(
                Unit(
                    entry["commit"],
                    entry["subject"],
                    tuple(files),
                    (),
                    entry["part"],
                    entry["parts"],
                )
            )
    if gone:
        ledger.write(repo, entries)
    return found, gone


def pending(found: list[Unit], done: set[tuple[str, str]]) -> list[Unit]:
    """Returns the units with a file missing from `done`, the lens's finished (commit, file)
    pairs."""
    return [unit for unit in found if not all((unit.sha, name) in done for name in unit.files)]


def unit_hits(unit: Unit, hits: list[Hit]) -> list[Hit]:
    """Returns the hits on the unit's files; its first part also gets those on the files its commit
    changes outside the review, such as a lockfile."""
    files = set(unit.files) | (set(unit.others) if unit.part == 1 else set())
    return [hit for hit in hits if hit.file in files]


def _hits_text(hits: list[Hit]) -> str:
    """Returns the hits as JSON lines."""
    return "".join(json.dumps(asdict(hit), ensure_ascii=False) + "\n" for hit in hits)


def _remaining(deadline: float) -> float:
    """Returns the seconds left before the audit's deadline; fails the audit when none are."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise OutOfTime("the audit ran out of its time limit")
    return left


def _trusted(agent: "agents.AgentResult") -> None:
    """Fails the audit when an agent's run cannot be trusted."""
    if agent.problems:
        raise AuditFailure("; ".join(agent.problems))


@dataclass(frozen=True)
class Reads:
    """What an agent's successful Read calls returned: per checkout file, per line number, the
    longest text shown of that line, and the files they opened at all (an image shows no numbered
    lines)."""

    lines: dict[str, dict[int, int]]
    opened: set[str]


def lines_read(output: Path, src: Path) -> Reads:
    """Returns what the agent's successful Read calls returned, from its streamed output. A
    missing or unreadable output fails the audit."""
    events = usage.events(output)
    if not events:
        raise AuditFailure(f"{output.name} is not a readable streamed output")
    blocks = [
        block
        for event in events
        if isinstance(event, dict) and event.get("type") in ("assistant", "user")
        for block in (event.get("message") or {}).get("content") or []
        if isinstance(block, dict)
    ]
    root = src.resolve()
    asked = {}
    for block in blocks:
        if block.get("type") == "tool_use" and block.get("name") == "Read":
            target = Path(str((block.get("input") or {}).get("file_path", ""))).resolve()
            if target.is_relative_to(root):
                asked[block.get("id")] = str(target.relative_to(root))
    reads = Reads({}, set())
    for block in blocks:
        name = asked.get(block.get("tool_use_id"))
        if block.get("type") != "tool_result" or name is None or block.get("is_error"):
            continue
        reads.opened.add(name)
        content = block.get("content")
        text = (
            content
            if isinstance(content, str)
            else "\n".join(
                str(part.get("text", "")) for part in content or [] if isinstance(part, dict)
            )
        )
        shown = reads.lines.setdefault(name, {})
        for number, line in NUMBERED.findall(text):
            shown[int(number)] = max(shown.get(int(number), 0), len(line))
    return reads


def merge_reads(into: Reads, more: Reads) -> None:
    """Adds what `more` read to `into`, keeping per line the longest text shown."""
    into.opened.update(more.opened)
    for name, shown in more.lines.items():
        mine = into.lines.setdefault(name, {})
        for number, length in shown.items():
            mine[number] = max(mine.get(number, 0), length)


def file_lines(src: Path, name: str) -> list[str] | None:
    """Returns a checkout file's lines split on newlines only, as the Read tool numbers them; None
    for a format Read shows whole (SHOWN_WHOLE). Anything but a regular file inside the checkout
    fails the audit: qg reads it outside the jail."""
    path = src / name
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(src.resolve()):
        raise AuditFailure(f"{name} is not a regular file of the checkout")
    if path.suffix.lower() in SHOWN_WHOLE:
        return None
    raw = path.read_bytes()
    if not raw:
        return []
    return raw.decode(errors="replace").split("\n")[: raw.count(b"\n") + (not raw.endswith(b"\n"))]


def fold_long_lines(src: Path, files: tuple[str, ...]) -> str:
    """Returns the lines of `files` of READ_LINE_CHARS or more, each under a `file:line` heading
    and folded every FOLD_CHARS characters, for the lens to read whole; empty when there are
    none."""
    out = []
    for name in files:
        for number, line in enumerate(file_lines(src, name) or [], 1):
            if len(line) >= READ_LINE_CHARS:
                out.append(f"== {name}:{number}")
                out += [line[i : i + FOLD_CHARS] for i in range(0, len(line), FOLD_CHARS)]
    return "\n".join(out) + "\n" if out else ""


def unread_ranges(
    src: Path, files: tuple[str, ...], reads: Reads, folded: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Returns, per file not read to its last line, its unread line ranges as `a-b, c-d`: a line
    counts once a Read showed it whole, or, at READ_LINE_CHARS or more, when its file is in
    `folded` (the folded copy of its long lines was read to the end); an image or PDF counts
    once opened."""
    missing = {}
    for name in files:
        lines = file_lines(src, name)
        if lines is None:
            if name not in reads.opened:
                missing[name] = "the whole file"
            continue
        seen = reads.lines.get(name, {})
        gaps: list[list[int]] = []
        for number, line in enumerate(lines, 1):
            long = name in folded and len(line) >= READ_LINE_CHARS
            if seen.get(number, -1) >= len(line) or long:
                continue
            if gaps and gaps[-1][1] == number - 1:
                gaps[-1][1] = number
            else:
                gaps.append([number, number])
        if gaps:
            missing[name] = ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in gaps)
    return missing


def _agent(
    box: Sandbox,
    prompt: str,
    *,
    name: str,
    out_dir: Path,
    readable: tuple[Path, ...],
    deadline: float,
    model: str = "opus",
) -> "agents.AgentResult":
    """Runs one uncapped, read-only audit agent on `model` for at most AGENT_MINUTES or what the
    audit has left, with the login renewed to cover it, one renewal at a time, in the HOME of
    the worker running it; fails the audit when its run cannot be trusted."""
    limit = min(AGENT_MINUTES * 60, _remaining(deadline))
    valid = limit + jail.LOGIN_MARGIN_SECONDS
    with LOGIN:
        jail.ensure_login(jail.claude_binary(), base_env(), valid)
    slot = getattr(WORKER, "slot", None)
    result = agents.confined(
        box,
        prompt,
        name=name,
        stage="simplify",
        tools=LENS_TOOLS,
        edits=False,
        max_turns=None,
        max_cost_usd=None,
        out_dir=out_dir,
        limit=limit,
        needed=valid,
        readable=readable,
        retry_on_limit=True,
        model=model,
        home=None if slot is None else paths.simplify_home(box.run_id) / f"audit-{slot}",
    )
    if result.problems and time.monotonic() >= deadline:
        raise OutOfTime(f"the audit ran out of its time limit during {name}")
    _trusted(result)
    return result


def _set_aside(adir: Path, lens: str, index: int, retry: int) -> None:
    """Renames the agent directories a limited attempt at unit `index` of `lens` left, so the
    same unit runs again in fresh ones and the failed attempt's logs stay beside them."""
    owned = [f"{lens}-{kind}{index:02d}" for kind in ("", "claims-", "refuter-")]
    for path in sorted(adir.iterdir()):
        mine = any(path.name == p or path.name.startswith(f"{p}-") for p in owned)
        if path.is_dir() and mine and "-limit" not in path.name:
            path.rename(path.with_name(f"{path.name}-limit{retry}"))


def _own_dir(adir: Path, name: str) -> Path:
    """Creates the fresh, empty output directory of one agent; no other agent can write it."""
    target = adir / name
    target.mkdir()
    return target


def _review(
    box: Sandbox,
    adir: Path,
    lens: str,
    name: str,
    unit: Unit,
    hits: list[Hit],
    known: str,
    deadline: float,
    gaps: dict[str, str],
) -> tuple[list[dict], Reads, bool, float]:
    """Runs the lens over one unit, sent back to the `gaps` it left unread when there are some;
    returns its findings, what it read, whether it read the folded copy of the over-long lines
    to the end (true when there are none) and its cost."""
    udir = adir / "units"
    patch = udir / f"{name}.patch"
    atomic_write(
        patch,
        git.out(box.repo, "show", "--format=commit %H%n%n%B", unit.sha, "--", *unit.files) + "\n",
    )
    hits_file = udir / f"{name}.hits.jsonl"
    atomic_write(hits_file, _hits_text(unit_hits(unit, hits)))
    long = udir / f"{name}.long.txt"
    folded = fold_long_lines(box.src, unit.files)
    if folded:
        atomic_write(long, folded)
    lens_dir = _own_dir(adir, f"{lens}-{name}")
    findings_file = lens_dir / "findings.json"
    listed = (
        [f"- {file} (lines {gaps[file]} still unread)" for file in unit.files if file in gaps]
        if gaps
        else [f"- {file}" for file in unit.files]
    ) + (
        [
            f"- {long} (the lines above of {READ_LINE_CHARS} characters or more, which Read cuts,"
            f" folded every {FOLD_CHARS}: read it to its last line)"
        ]
        if folded
        else []
    )
    prompt = fill(
        (PROMPTS / f"audit_{lens}_prompt.md").read_text(),
        {
            "sha": box.sha,
            "commit": unit.sha,
            "subject": unit.subject,
            "part": str(unit.part),
            "parts": str(unit.parts),
            "diff_file": str(patch),
            "hits_file": str(hits_file),
            "findings_file": str(findings_file),
            "files": "\n".join(listed),
            "known": known,
            "docs": (adir / DOCS_FILE).read_text().rstrip("\n"),
            "policies": (adir / POLICIES_FILE).read_text().rstrip("\n"),
        },
    )
    agent = _agent(
        box,
        prompt,
        name=f"audit-{lens}-{name}",
        out_dir=lens_dir,
        readable=(udir,),
        deadline=deadline,
        model=LENS_MODEL,
    )
    try:
        findings = read_findings(findings_file, box.src, lens)
    except AuditFailure as exc:
        raise NoFindings(f"{unit.sha[:9]} part {unit.part}: {exc}", agent.cost_usd or 0.0) from exc
    read = lines_read(agent.output, box.src)
    whole = not folded or not unread_ranges(udir, (long.name,), lines_read(agent.output, udir))
    found = [{**finding, "commit": unit.sha} for finding in findings]
    return found, read, whole, agent.cost_usd or 0.0


def retry_groups(unit: Unit, gaps: dict[str, str]) -> list[Unit]:
    """Returns what one round of `unit` reads: the whole unit while nothing was read yet (no
    `gaps`), else its files still unread in its order, RETRY_FILES per group, each group with
    only its own diff and none of the commit's other files."""
    if not gaps:
        return [unit]
    left = [name for name in unit.files if name in gaps]
    return [
        replace(unit, files=tuple(left[at : at + RETRY_FILES]), others=())
        for at in range(0, len(left), RETRY_FILES)
    ]


def _read_unit(
    box: Sandbox,
    adir: Path,
    lens: str,
    index: int,
    unit: Unit,
    hits: list[Hit],
    known: str,
    deadline: float,
) -> tuple[list[dict], float]:
    """Runs the lens over one unit until qg has seen it read every line of every file, at most
    READ_ATTEMPTS rounds: the first runs one agent on the whole unit, each later one an agent
    per RETRY_FILES files still unread (`retry_groups`). Returns its findings deduplicated by
    file, rule and symbol, most severe first, and the cost. An agent that left no valid findings
    file is a run whose reads do not count; no round with a valid file fails the unit, a line
    still unread after the last round raises Unread."""
    findings: list[dict] = []
    spent = 0.0
    read = Reads({}, set())
    folded: frozenset[str] = frozenset()
    gaps: dict[str, str] = {}
    failed: NoFindings | None = None
    reviewed = False
    for attempt in range(READ_ATTEMPTS):
        groups = retry_groups(unit, gaps)
        for number, group in enumerate(groups):
            name = (
                f"{index:02d}"
                + (f"-again{attempt}" if attempt else "")
                + (f"-{number}" if len(groups) > 1 else "")
            )
            try:
                said, seen, whole, cost = _review(
                    box, adir, lens, name, group, hits, known, deadline, gaps
                )
            except NoFindings as exc:
                spent += exc.cost
                failed = exc
                continue
            reviewed = True
            folded |= set(group.files) if whole else set()
            findings += said
            spent += cost
            merge_reads(read, seen)
        if reviewed:
            gaps = unread_ranges(box.src, unit.files, read, folded)
            if not gaps:
                break
    if not reviewed:
        assert failed is not None
        raise failed
    if gaps:
        left = "; ".join(f"{file} lines {ranges}" for file, ranges in gaps.items())
        raise Unread(
            f"the {lens} lens left {unit.sha[:9]} part {unit.part} unread after "
            f"{READ_ATTEMPTS} rounds: {left}",
            left,
            spent,
        )
    findings.sort(key=lambda found: SEVERITIES.index(found["severity"]))
    kept: dict[tuple[str, str, str], dict] = {}
    for found in findings:
        kept.setdefault((found["file"], found["rule"], found["symbol"]), found)
    return list(kept.values()), spent


def _audit_lens(
    box: Sandbox,
    adir: Path,
    lens: str,
    todo: list[Unit],
    hits: list[Hit],
    deadline: float,
    secrets: tuple[str, ...],
) -> tuple[dict[str, Any], float, list[str]]:
    """Runs the lens over the units of `todo` on AUDIT_WORKERS workers at once, each taking the
    oldest unit not yet started: reads it whole, has the refuter judge its findings that are
    neither queued nor judged earlier this run, queues what it confirms and records the unit in
    the ledger once each of them has a verdict; returns the lens's part of audit.json, the cost
    and why each unit it could not finish failed, those units left out of the ledger. A unit
    left unread (Unread) is kept in the ledger as unread and named in `said["unread"]`, or among
    the units it could not finish when the security lens first left it unread
    SECURITY_UNREAD_NIGHTS nights or more before. Running
    out of time fails the security lens; any other lens stops starting units and counts every
    unit not ended as deferred, and treats any other failure of one unit, such as an untrusted
    agent run, as that unit's alone. A Claude account that cannot run the agent
    (AccountFailure) waits for the rotator to swap in another login than the one the unit
    started with, or for the limit's reset (see `account_pause`), then the same unit runs again;
    when neither comes before the deadline, the lens stops the same way and the failure is kept
    in `said["account"]`."""
    said: dict[str, Any] = {
        "queued": [],
        "known": 0,
        "refuted": [],
        "unverified": [],
        "unread": [],
        "deferred": 0,
    }
    judged: set[str] = set()
    waiting = deque(enumerate(todo))
    ended: list[float] = []
    unfinished: list[str] = []
    stop: list[str] = []
    lock = threading.Lock()

    def take() -> tuple[int, Unit] | None:
        """Returns the next unit to read, None once the lens stopped or none is left."""
        with lock:
            return None if stop or not waiting else waiting.popleft()

    def read(index: int, unit: Unit) -> None:
        """Reads one unit until it ends, failed or not, or the lens has to stop."""
        limited = 0
        while True:
            token = jail.live_token()
            try:
                cost = _audit_unit(
                    box, adir, lens, index, unit, hits, deadline, secrets, said, judged
                )
            except Unread as exc:
                with SHARED:
                    nights = record_unread(box.repo, lens, unit, box.run_id, exc.left)
                stale = lens == SECURITY and nights >= SECURITY_UNREAD_NIGHTS
                with lock:
                    if stale:
                        unfinished.append(f"{exc} (unread for {nights} nights)")
                    else:
                        said["unread"].append(str(exc))
                    ended.append(exc.cost)
                return
            except UnitFailure as exc:
                with lock:
                    unfinished.append(str(exc))
                    ended.append(0.0)
                return
            except OutOfTime:
                if lens == SECURITY:
                    raise
                with lock:
                    stop.append("")
                return
            except AuditFailure as exc:
                if lens == SECURITY:
                    raise
                with lock:
                    unfinished.append(f"the {lens} lens on {unit.sha[:9]} part {unit.part}: {exc}")
                    ended.append(0.0)
                return
            except proc.AccountFailure as exc:
                left = deadline - time.monotonic()
                pause, again = account_pause(str(exc), limited, left, datetime.now(UTC))
                if jail.wait_for_new_login(token, pause) or again:
                    limited += 1
                    _set_aside(adir, lens, index, limited)
                    continue
                with lock:
                    stop.append(str(exc))
                return
            with lock:
                ended.append(cost)
            return

    def work(slot: int) -> None:
        """Reads units in worker `slot`'s own HOME until none is left; any failure that escapes
        stops the other workers before it fails the lens."""
        WORKER.slot = slot
        try:
            while (job := take()) is not None:
                read(*job)
        except BaseException:
            with lock:
                stop.append("")
            raise

    with ThreadPoolExecutor(AUDIT_WORKERS, thread_name_prefix=f"audit-{lens}") as pool:
        workers = [pool.submit(work, slot) for slot in range(min(AUDIT_WORKERS, len(todo)))]
    for worker in workers:
        worker.result()
    said["deferred"] = len(todo) - len(ended)
    account = next((why for why in stop if why), "")
    if account:
        said["account"] = account
    return said, sum(ended), unfinished


def account_pause(said: str, attempt: int, left: float, now: datetime) -> tuple[float, bool]:
    """Returns how long a unit an account limit `said` stopped waits for the rotator, and whether
    it runs again once that wait ends with no new login: until the reset `said` names, when it
    comes within the audit's `left` seconds; ROTATOR_GRACE_SECONDS and no retry when it comes
    later; with no reset named, a backoff doubling from BACKOFF_SECONDS per `attempt`, retried
    while it fits."""
    reset = jail.reset_at(said, now)
    if reset is not None:
        until = (reset - now).total_seconds() + RESET_MARGIN_SECONDS
        if until < left:
            return until, True
        return min(ROTATOR_GRACE_SECONDS, left), False
    backoff = min(BACKOFF_SECONDS * 2**attempt, BACKOFF_MAX_SECONDS)
    return min(backoff, left), backoff < left


def _stopped(count: int, account: str) -> dict[str, Any]:
    """Returns the audit.json part of a lens never started because no account was left: its
    `count` units deferred."""
    return {
        "queued": [],
        "known": 0,
        "refuted": [],
        "unverified": [],
        "unread": [],
        "deferred": count,
        "account": account,
    }


def _audit_unit(
    box: Sandbox,
    adir: Path,
    lens: str,
    index: int,
    unit: Unit,
    hits: list[Hit],
    deadline: float,
    secrets: tuple[str, ...],
    said: dict[str, Any],
    judged: set[str],
) -> float:
    """Reads one unit, has the refuter judge its fresh findings, queues what it confirms, adds
    the outcome to `said` and the judged keys to `judged`, and records the unit in the ledger
    when every finding has a verdict; returns the cost. The queue, the ledger, `said` and
    `judged` are touched under SHARED, the agents run outside it."""
    with SHARED:
        items = backlog.load(box.repo)
    found, spent = _read_unit(
        box, adir, lens, index, unit, hits, known_block(items, lens), deadline
    )
    keys = {item.key for item in items if item.key}
    with SHARED:
        said["known"] += sum(finding_key(lens, one) in keys for one in found)
        fresh = [one for one in found if finding_key(lens, one) not in keys | judged]
    verdicts, cost = _refute(box, adir, lens, f"{index:02d}", fresh, deadline)
    spent += cost
    confirmed = [
        queue_item(lens, one, verdicts[i]["severity"], secrets)
        for i, one in enumerate(fresh)
        if verdicts.get(i, {}).get("verdict") == CONFIRMED
    ]
    refuted = [
        redact.clean(f"{one['file']}:{one['line']} {one['title']}; {verdicts[i]['why']}", secrets)
        for i, one in enumerate(fresh)
        if verdicts.get(i, {}).get("verdict") == REFUTED
    ]
    unjudged = [
        redact.clean(f"{one['file']}:{one['line']} {one['title']}", secrets)
        for i, one in enumerate(fresh)
        if i not in verdicts
    ]
    with SHARED:
        judged |= {finding_key(lens, fresh[i]) for i in verdicts}
        added = backlog.ingest_audit(box.repo, box.run_id, box.sha, confirmed)
        said["queued"] += [f"[{item.id}] {item.text}" for item in added]
        said["refuted"] += refuted
        said["unverified"] += unjudged
        if not unjudged:
            record(box.repo, lens, unit, box.run_id)
    return spent


def _refute(
    box: Sandbox, adir: Path, lens: str, unit: str, findings: list[dict], deadline: float
) -> tuple[dict[int, dict[str, str]], float]:
    """Has the refuter judge the findings of the unit named `unit` in batches of REFUTE_BATCH;
    returns the verdict per finding index and the cost. The refuter sees the claims, never a
    lens's reasoning or fix."""
    verdicts: dict[int, dict[str, str]] = {}
    spent = 0.0
    for start in range(0, len(findings), REFUTE_BATCH):
        batch = findings[start : start + REFUTE_BATCH]
        name = f"{unit}-{start // REFUTE_BATCH:02d}"
        claims = _own_dir(adir, f"{lens}-claims-{name}") / "claims.json"
        atomic_write(
            claims,
            json.dumps(
                [
                    {"index": i, **{k: v for k, v in found.items() if k != "fix"}}
                    for i, found in enumerate(batch)
                ],
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
        )
        refuter_dir = _own_dir(adir, f"{lens}-refuter-{name}")
        verdicts_file = refuter_dir / "verdicts.json"
        refuter = _agent(
            box,
            fill(
                REFUTER_PROMPT.read_text(),
                {
                    "sha": box.sha,
                    "lens": lens,
                    "claims_file": str(claims),
                    "verdicts_file": str(verdicts_file),
                    "docs": (adir / DOCS_FILE).read_text().rstrip("\n"),
                },
            ),
            name=f"audit-{lens}-refuter-{name}",
            out_dir=refuter_dir,
            readable=(claims.parent,),
            deadline=deadline,
        )
        spent += refuter.cost_usd or 0.0
        said = read_verdicts(verdicts_file, len(batch))
        verdicts |= {start + i: verdict for i, verdict in said.items()}
    return verdicts, spent


def documents(src: Path, patterns: tuple[str, ...] | None) -> list[str]:
    """Returns the repository documents every agent of the night follows, as paths of the
    checkout `src`: each of `patterns` (paths or globs, each matching at least one file; a
    directory matched stands for every file under it), or by
    default the root CLAUDE.md alone, what every agent read before `audit.docs` existed."""
    if patterns is None:
        return [DEFAULT_DOC] if _inside(src, DEFAULT_DOC) else []
    found: list[str] = []
    for pattern in patterns:
        hits = [path for path in src.glob(pattern) if ".git" not in path.relative_to(src).parts]
        within = [inner for path in hits if path.is_dir() for inner in path.rglob("*")]
        matched = sorted(
            {
                str(path.relative_to(src))
                for path in hits + within
                if _inside(src, str(path.relative_to(src)))
            }
        )
        if not matched:
            raise AuditFailure(f"audit.docs: {pattern} matches no file at the audited commit")
        found += [name for name in matched if name not in found]
    return found


def _inside(src: Path, name: str) -> bool:
    """Tells whether `name` is a regular file of the checkout, not a link."""
    path = src / name
    return path.is_file() and not path.is_symlink()


def is_test_path(name: str) -> bool:
    """Tells whether a path is a test: under a test directory or named as one."""
    parts = name.split("/")
    return bool(TEST_DIRS & set(parts[:-1])) or bool(TEST_NAME.search(parts[-1]))


def policy_files(repo: str, sha: str, left_out: set[str]) -> list[str]:
    """Returns the files of `sha` that set a runtime policy (CSP, CORS, allowed hosts, framing,
    cookies), markdown, tests and the files `left_out` excluded."""
    pattern = "|".join(re.escape(name) for name in POLICY_NAMES)
    found = git.grep_files(repo, sha, pattern, ".", ":(exclude)*.md")
    return [name for name in found if name not in left_out and not is_test_path(name)]


def policies_block(names: list[str]) -> str:
    """Returns the security prompt's list of the repository's runtime policy files."""
    if not names:
        return "   - None found: the repository sets no such policy in a tracked file."
    return "\n".join(f"   - `{name}`" for name in names)


def docs_block(names: list[str]) -> str:
    """Returns the prompts' list of the night's documents."""
    if not names:
        return "   - None: the repository documents nothing for this audit."
    return "\n".join(f"   - `{name}`" for name in names)


def lens_files(lens: str, files: list[str]) -> list[str]:
    """Returns the reviewed files the lens reads: every one for security, else those of its
    suffixes."""
    suffixes = LENS_SUFFIXES.get(lens)
    return files if suffixes is None else [name for name in files if name.endswith(suffixes)]


def audit_start(repo: str, base: str) -> str:
    """Returns where tonight's audit starts: the start of the last nightly audit of `repo` when
    it deferred parts and that start is an ancestor of `base` at most CARRY_DAYS old, else
    `base`. The simplify agent keeps reviewing from `base`."""
    said = [
        paths.audit_dir(run.id) / "audit.json"
        for run in queue.list_runs()
        if run.repo == repo and run.mode == "nightly"
    ]
    reports = [json.loads(path.read_text()) for path in said if path.is_file()]
    if not reports or not reports[-1].get("deferred"):
        return base
    start = reports[-1]["base"]
    age = time.time() - int(git.out(repo, "log", "-1", "--format=%ct", start))
    if start == base or age > CARRY_DAYS * 86400 or not git.is_ancestor(repo, start, base):
        return base
    return start


def run(
    box: Sandbox, cfg: Config, base: str, files: list[str], secrets: tuple[str, ...]
) -> Audited:
    """Runs the tools, then each lens, security first, AUDIT_WORKERS units at a time over the
    files it reads of base..sha, the units its ledger records left out; queues what the refuter
    confirms as each unit ends and writes audit/audit.json for the report, then fails naming
    every unit a lens could not finish. Each lens first reads the parts it left unread on
    earlier nights (`carried`), whatever the range; a part left unread tonight stays in the
    ledger for the next night, is listed in audit.json's `unread` with every earlier one not
    read yet, and does not fail the audit, unless it is a security part first left unread
    SECURITY_UNREAD_NIGHTS nights or more before. When no account was left before the time
    limit, the lenses after it defer all of theirs and, when nothing else failed, the audit
    raises AccountFailure: deferred to the next night, never failed."""
    assert cfg.audit is not None
    deadline = time.monotonic() + cfg.audit.time_limit_minutes * 60
    adir = paths.audit_dir(box.run_id)
    adir.mkdir()
    (adir / "units").mkdir()
    atomic_write(adir / DOCS_FILE, docs_block(documents(box.src, cfg.audit.docs)) + "\n")
    links = [name for name in files if (box.src / name).is_symlink()]
    files = [name for name in files if name not in links and name not in jail.MASKED]
    left_out = ignored(box.repo, box.sha)
    skipped = [name for name in files if name in left_out]
    files = [name for name in files if name not in left_out]
    policies = policies_block(policy_files(box.repo, box.sha, left_out))
    atomic_write(adir / POLICIES_FILE, policies + "\n")
    hits = collect(box, base, files, adir)
    atomic_write(adir / "hits.jsonl", _hits_text(hits))
    found_units, no_code = units(box.repo, base, box.sha, files)
    by_suffix: dict[tuple[str, ...] | None, list[Unit]] = {None: found_units}
    spent = 0.0
    commits = len({unit.sha for unit in found_units})
    report: dict[str, Any] = {
        "files": len(files),
        "hits": len(hits),
        "commits": commits,
        "units": len(found_units),
        "no_code": no_code,
        "links": links,
        "ignored": skipped,
        "base": base,
        "lenses": {},
    }
    notes = []
    failures: list[str] = []
    gone: list[str] = []
    account = ""

    def usable(name: str) -> bool:
        """Tells whether a file of an earlier night's unread part is still one tonight reads."""
        return _inside(box.src, name) and name not in left_out and name not in jail.MASKED

    for lens in sorted(cfg.audit.lenses, key=lambda name: name != SECURITY):
        suffixes = LENS_SUFFIXES.get(lens)
        if suffixes not in by_suffix:
            by_suffix[suffixes] = units(box.repo, base, box.sha, lens_files(lens, files))[0]
        mine = by_suffix[suffixes]
        fresh = pending(mine, audited(box.repo, lens))
        with SHARED:
            again, dropped = carried(box.repo, lens, usable)
        gone += dropped
        held = {(unit.sha, name) for unit in again for name in unit.files}
        todo = again + pending(fresh, held)
        if account:
            said, cost, unfinished = _stopped(len(todo), account), 0.0, []
        else:
            said, cost, unfinished = _audit_lens(box, adir, lens, todo, hits, deadline, secrets)
        account = said.get("account", "")
        spent += cost
        failures += unfinished
        said |= {
            "read": len(todo) - said["deferred"] - len(said["unread"]) - len(unfinished),
            "earlier": len(mine) - len(fresh),
            "carried": len(again),
        }
        report["lenses"][lens] = said
        notes.append(
            f"{lens}: {said['read']} part(s) read, {said['earlier']} audited before, "
            f"{len(said['queued'])} queued, {len(said['refuted'])} refuted"
            + (f", {len(again)} carried from earlier nights" if again else "")
            + (f", {len(said['unverified'])} unverified" if said["unverified"] else "")
            + (f", {len(said['unread'])} left unread" if said["unread"] else "")
            + (f", {said['deferred']} deferred to the next night" if said["deferred"] else "")
        )
    report["deferred"] = sum(said["deferred"] for said in report["lenses"].values())
    report["unread"] = ledger.outstanding(box.repo)
    report["gone"] = gone
    report["cost_usd"] = round(spent, 2)
    atomic_write(adir / "audit.json", json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    limited = (
        f"no Claude account could run the audit before its time limit ({account}); "
        f"{report['deferred']} part(s) deferred to the next night"
    )
    if failures:
        raise AuditFailure("; ".join([*failures, *([limited] if account else [])]))
    if account:
        raise proc.AccountFailure(limited)
    scope = f"{commits} commit(s) in {len(found_units)} part(s), {len(no_code)} without code"
    if skipped:
        scope += f", {len(skipped)} file(s) left out by {IGNORE_FILE}"
    tools = f"{len(hits)} tool hit(s) on {len(files)} file(s)"
    unread = (
        [f"{len(report['unread'])} part(s) unread, read first the next night"]
        if report["unread"]
        else []
    )
    said = "; ".join([scope, *notes, *unread, *gone, tools, f"${spent:.2f}"])
    return Audited(f"audit: {said}", spent)
