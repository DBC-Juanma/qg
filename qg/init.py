"""`qg init`: onboard a repository, or reform one.

It reads the git tree at the protected ref (never the working directory, so a bare clone works),
detects the toolchains (uv, cargo, go), the yarn packages, the test layout and the profile's
layers, and proposes verify.json: a whole minimal file when the ref has none, else only the
optional sections it lacks, appended so its text survives byte for byte. It counts the proposed
rules over the whole tree, writes `.qg/verify.json` into the working tree unless --dry-run
and commits nothing.
"""

import difflib
import fnmatch
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from qg import config, configfile, git, inplace, languages, paths, proc, rules
from qg.audit import IGNORE_FILE
from qg.config import VERIFY_PATH, Config, Rules
from qg.util import die

LAYERED = "python-layered"
GENERIC = "generic"
UV_LOCK = "uv.lock"
PYPROJECT = "pyproject.toml"
PACKAGE = "package.json"
YARN_LOCK = "yarn.lock"
UNIT_DIRS = ("unit",)
POSTGRES_IMAGE = "postgres:16-alpine"
NODE_INSTALL = "yarn --cwd {pkg} install --frozen-lockfile"
RUFF = ("uv run ruff check .", "uv run ruff format --check .")
DB_PLACEHOLDERS = ("{db}", "{pg_port}", "{pg_url_async}", "{pg_url_sync}")
SHELL_WORD = r"""(?:[^\s'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+"""
XDIST_VALUED = ("-n", "--numprocesses", "--dist")
XDIST_GLUED = re.compile(r"-n.+|--(?:numprocesses|dist)=.*")
NO_NEWLINE = "\\ No newline at end of file"
IGNORE_CANDIDATES = ("tasks/", "docs/", "*.md", ".claude/")


@dataclass(frozen=True)
class Toolchain:
    """A toolchain known by the file `marker` at the root: the commands proposed for setup, the
    static stage and the backend stage, the lock file those commands need committed, and whether
    one test file of it compiles and links the whole project (`whole_build`)."""

    name: str
    marker: str
    lock: str | None
    setup: tuple[str, ...]
    static: tuple[str, ...]
    tests: tuple[str, ...]
    whole_build: bool = False

    @property
    def tool(self) -> str:
        """Returns the program its commands run."""
        return self.setup[0].split()[0]


TOOLCHAINS = (
    Toolchain(
        "rust",
        "Cargo.toml",
        "Cargo.lock",
        ("cargo fetch --locked",),
        (
            "cargo fmt --all --check",
            "cargo clippy --workspace --all-targets --locked -- -D warnings",
        ),
        ("CARGO_PROFILE_DEV_DEBUG=0 cargo test --workspace --locked",),
        whole_build=True,
    ),
    Toolchain("go", "go.mod", None, ("go mod download",), ("go vet ./...",), ("go test ./...",)),
)


@dataclass(frozen=True)
class Detected:
    """What the tree at the protected ref holds: the Python project, the other toolchains, the
    yarn packages (and the node packages qg cannot install), the layers found as path globs,
    those not found, the globs of the test directories and the unit-test directories among them,
    and the lock files the toolchains lack."""

    uv_lock: bool
    ruff: bool
    node: tuple[str, ...]
    node_skipped: tuple[str, ...]
    layers: dict[str, tuple[str, ...]]
    missing: tuple[str, ...]
    tests: tuple[str, ...]
    units: tuple[str, ...]
    toolchains: tuple[Toolchain, ...] = ()
    unlocked: tuple[str, ...] = ()
    uncounted: tuple[tuple[str, int], ...] = ()
    ignore: tuple[str, ...] = ()
    source_dirs: tuple[str, ...] = ()
    root_sources: int = 0


SKILL = Path(__file__).resolve().parent.parent / "skills" / "qg"
SKILLS_DIR = Path.home() / ".claude" / "skills"
AGENT_FILES = (
    "CLAUDE.md",
    "AGENTS.md",
    "GEMINI.md",
    ".github/copilot-instructions.md",
    ".cursorrules",
    ".windsurfrules",
)
NOTE_HEADING = "## Verification (qg)"
NOTE_SECTION = re.compile(rf"^{re.escape(NOTE_HEADING)}[ \t]*\n.*?(?=^## |\Z)", re.M | re.S)
AGENT_NOTE = f"""{NOTE_HEADING}

This section is written by `qg init`: edit it there, not here.

- The verification configuration is `{VERIFY_PATH}`. qg reads it only from the protected branch
  (master or main), never from the commit being verified.
- Never run the whole test suite by hand: `qg lite` checks a commit in the foreground, `qg verify`
  queues the full run. The skill `qg` says which one to use when and how to read the outcome.
"""
BY_HAND = "- By hand, run only the test files you wrote.\n"
NEVER_BY_HAND = """- Never run `{tool}` by hand to build, test or lint, not even for one test file:
  one test of this project compiles and links all of it, and a hand build is a second copy
  outside qg's cache. `qg lite` compiles and lints the commit{lite}; `qg verify --no-qa` runs
  every test.
"""
LITE_TESTS = " and runs the test files it changes"


COMPILES = ("clippy", "check", "build")


def note_for(
    toolchains: tuple[Toolchain, ...], static: tuple[str, ...] = (), lite: bool = False
) -> str:
    """Returns the qg section of an agent-instructions file for a project with `toolchains` whose
    static stage runs the commands `static`: a tool is forbidden by hand only when that stage
    compiles the project with it, since otherwise nothing would compile the code. `lite` tells
    whether `qg lite` runs tests there."""
    built = {f"{chain.tool} {verb}" for chain in toolchains for verb in COMPILES}
    compiled = {found.split()[0] for cmd in static for found in built if found in cmd}
    whole = [chain.tool for chain in toolchains if chain.whole_build and chain.tool in compiled]
    told = LITE_TESTS if lite else ""
    return AGENT_NOTE + (
        "".join(NEVER_BY_HAND.format(tool=tool, lite=told) for tool in whole) or BY_HAND
    )


@dataclass(frozen=True)
class Proposal:
    """The proposed verify.json: its whole text, what is added to the protected one, the values the
    operator must review and its parsed configuration."""

    text: str
    added: str
    config: Config
    review: list[str] = field(default_factory=list)


def _parents(name: str) -> list[str]:
    """Returns every directory above repository path `name`, outermost first."""
    parts = PurePosixPath(name).parts[:-1]
    return ["/".join(parts[: depth + 1]) for depth in range(len(parts))]


def _outermost(found: list[str]) -> tuple[str, ...]:
    """Returns the directories of `found` that lie inside no other one of them, sorted."""
    chosen = set(found)
    return tuple(sorted(d for d in chosen if not any(p in chosen for p in _parents(d))))


def _matches(pattern: str, path: str) -> bool:
    """Tells whether .qgignore `pattern` (a `dir/` name or a file glob) matches `path` as git."""
    if pattern.endswith("/"):
        return pattern.removesuffix("/") in PurePosixPath(path).parts[:-1]
    return fnmatch.fnmatchcase(PurePosixPath(path).name, pattern)


def detect(repo: str, entries: list[tuple[str, str, str]], profile: rules.Profile) -> Detected:
    """Returns what the tree `entries` (mode, blob id, path) hold, reading blobs from git only."""
    files = {path for _, _, path in entries}
    sources = [rules.safe_path(path) for path in files if path.endswith(rules.SOURCE_SUFFIX)]
    python_dirs = {parent for name in sources for parent in _parents(name)}

    def named(candidates: tuple[str, ...]) -> list[str]:
        """Returns the directories holding Python files whose own name is one of `candidates`."""
        return [d for d in python_dirs if PurePosixPath(d).name in candidates]

    test_dirs = _outermost(named(profile.detect.get(rules.TESTS, ())))

    def outside_tests(directory: str) -> bool:
        """Tells whether `directory` lies outside every test directory."""
        return not any(directory == t or directory.startswith(f"{t}/") for t in test_dirs)

    layers: dict[str, tuple[str, ...]] = {}
    missing: list[str] = []
    for layer, candidates in profile.detect.items():
        if layer == rules.TESTS:
            continue
        found = _outermost([d for d in named(candidates) if outside_tests(d)])
        if found:
            layers[layer] = tuple(f"{d}/**" for d in found)
        elif sources:
            missing.append(layer)
    units = _outermost([d for d in named(UNIT_DIRS) if not outside_tests(d)])
    packages = sorted(
        rules.safe_path(path).removesuffix(PACKAGE).rstrip("/") or "."
        for path in files
        if PurePosixPath(path).name == PACKAGE and "node_modules" not in PurePosixPath(path).parts
    )
    locked = [p for p in packages if (YARN_LOCK if p == "." else f"{p}/{YARN_LOCK}") in files]
    pyproject = [oid for _, oid, path in entries if path == PYPROJECT]
    ruff = bool(pyproject) and b"ruff" in git.blobs(repo, pyproject)[pyproject[0]]
    toolchains = tuple(chain for chain in TOOLCHAINS if chain.marker in files)
    unread = Counter(
        suffix for path in files for suffix in languages.UNREAD if path.endswith(suffix)
    )
    ignore = tuple(p for p in IGNORE_CANDIDATES if any(_matches(p, path) for path in files))
    code = [
        PurePosixPath(path).parts
        for path in files
        if path.endswith(rules.COMMENTED_SUFFIXES)
        and "node_modules" not in PurePosixPath(path).parts
        and outside_tests(str(PurePosixPath(path).parent))
        and not any(_matches(p, path) for p in ignore)
    ]
    tops = {parts[0] for parts in code if len(parts) > 1 and not parts[0].startswith(".")}
    return Detected(
        uv_lock=UV_LOCK in files,
        ruff=ruff,
        node=tuple(locked),
        node_skipped=tuple(p for p in packages if p not in locked),
        layers=layers,
        missing=tuple(missing),
        tests=tuple(f"{d}/**" for d in test_dirs),
        units=units,
        toolchains=toolchains,
        unlocked=tuple(c.lock for c in toolchains if c.lock and c.lock not in files),
        uncounted=tuple(sorted(unread.items(), key=lambda item: (-item[1], item[0]))),
        ignore=ignore,
        source_dirs=tuple(f"{top}/" for top in sorted(tops)),
        root_sources=sum(1 for parts in code if len(parts) == 1),
    )


def _dump(data: dict[str, Any]) -> str:
    """Returns `data` as the text of a verify file, keys in the given order."""
    return configfile.encode(data)


def _rules_section(found: Detected, profile: str) -> dict[str, Any]:
    """Returns the proposed `rules:` mapping: advisory, the detected layers and tests."""
    section: dict[str, Any] = {
        "profile": profile,
        "enforce": False,
        "layers": {name: list(globs) for name, globs in found.layers.items()},
    }
    if found.tests:
        section["tests"] = list(found.tests)
    return section


def _serial(command: str) -> str:
    """Returns `command` without the pytest-xdist options after its `pytest` word, the rest
    verbatim; `command` unchanged when its shell words cannot be told apart."""
    words = list(re.finditer(SHELL_WORD, command))
    bounds = [0, *(edge for word in words for edge in (word.start(), word.end())), len(command)]
    gaps = (command[bounds[i] : bounds[i + 1]] for i in range(0, len(bounds), 2))
    if "$(" in command or "`" in command or any(gap.strip() for gap in gaps):
        return command
    names = [word.group() for word in words]
    pytest = [i for i, name in enumerate(names) if PurePosixPath(name).name == "pytest"]
    index = pytest[0] + 1 if pytest else len(names)
    dropped: set[int] = set()
    while index < len(names):
        if names[index] in XDIST_VALUED and index + 1 < len(names):
            dropped |= {index, index + 1}
            index += 2
            continue
        if XDIST_GLUED.fullmatch(names[index]):
            dropped.add(index)
        index += 1
    kept, end = [], 0
    for index, word in enumerate(words):
        if index not in dropped:
            kept.append(command[end : word.end()])
        end = word.end()
    return "".join(kept) + command[end:]


def _lite_section(command: str, found: Detected, review: list[str]) -> dict[str, Any]:
    """Returns the proposed `lite:` mapping on `command`, the backend command run in one process;
    notes what to review."""
    section: dict[str, Any] = {"command": command}
    if found.units:
        section["tests"] = [glob for d in found.units for glob in (d, f"{d}/**")]
    else:
        review.append(
            "lite.tests left out: no unit-test directory found, so lite runs every affected test; "
            "list the globs of the tests that need no database"
        )
    if any(name in command for name in DB_PLACEHOLDERS):
        review.append("lite.command uses a database placeholder, and lite has no Postgres")
    return section


def _whole(
    found: Detected, name: str, profile: str, review: list[str], wanted: bool
) -> dict[str, Any]:
    """Returns a complete minimal verify.json for a repository that has none: the commands of
    each toolchain found, and empty stages to fill in when none is."""
    deps: dict[str, Any] = {}
    static: list[str] = []
    backend: list[str] = []
    data: dict[str, Any] = {"version": 1}
    if found.uv_lock:
        deps["python_sync"] = "uv sync --frozen"
    if found.node:
        deps |= {"node_packages": list(found.node), "node_install": NODE_INSTALL}
        review.append(
            f"node packages {', '.join(found.node)}: add stages.frontend and affected.frontend"
        )
    if found.uv_lock:
        db = re.sub(r"[^a-z0-9_]", "_", name.lower().removesuffix(".git")) + "_verify"
        review.append(f"postgres: {POSTGRES_IMAGE} and database {db}; remove it when unused")
        data["postgres"] = {"image": POSTGRES_IMAGE, "db": db}
        static += RUFF if found.ruff else ()
        if not found.ruff:
            review.append("ruff is not in pyproject.toml: add the Python linters to stages.static")
        if found.tests:
            backend.append(
                f"uv run pytest -q {' '.join(t.removesuffix('/**') for t in found.tests)}"
            )
            review.append(
                f"stages.backend `{backend[0]}`: pass the run's database ({{pg_url_async}})"
            )
        else:
            review.append("no Python test directory found: add pytest to stages.backend")
    setup = [command for chain in found.toolchains for command in chain.setup]
    if setup:
        deps["setup"] = setup
    for chain in found.toolchains:
        static += chain.static
        backend += chain.tests
        review.append(
            f"{chain.name}: {paths.SERVICE_UNIT} must find `{chain.tool}` on its PATH; review "
            "its commands"
        )
    for lock in found.unlocked:
        review.append(f"{lock} is not committed: the proposed commands need it")
    if not found.uv_lock and not found.toolchains:
        known = ", ".join(("uv", *(chain.tool for chain in TOOLCHAINS)))
        review.append(
            f"no toolchain qg knows ({known}) at the root: stages.static and stages.backend are "
            "empty, so every run passes; write this project's lint and test commands there, and "
            "what they need installed in deps.setup"
        )
    review.append(
        "deploy: prod and staging gate static and backend only; add playwright and qa to prod "
        "once configured, and affected: to run only the tests a change needs (then qg init "
        "proposes lite:)"
    )
    if deps:
        data = {"version": 1, "deps": deps, **data}
    stages: dict[str, Any] = {"static": static, "backend": backend}
    if found.source_dirs:
        stages["simplify"] = {"paths": list(found.source_dirs)}
    data |= {
        "stages": stages,
        "deploy": {
            "prod": {"stages": ["static", "backend"]},
            "staging": {"stages": ["static", "backend"]},
        },
    }
    if wanted:
        data["rules"] = _rules_section(found, profile)
    review += _source_notes(found, None)
    return data


def _source_notes(found: Detected, current: tuple[str, ...] | None) -> list[str]:
    """Returns the review lines on stages.simplify.paths against `current` (None: a new file)."""
    notes = []
    uncovered = [
        d
        for d in found.source_dirs
        if current is not None
        and not d.startswith(current)
        and not any(c.startswith(d) for c in current)
    ]
    if not found.source_dirs and current is None:
        notes.append(
            "stages.simplify.paths not proposed: no directory holds source files, so the "
            "default src/ and frontend*/src/ stays"
        )
    elif current is None:
        notes.append(
            f"stages.simplify.paths {', '.join(found.source_dirs)}: the simplify agent may edit "
            "and the nightly audit reads only these; drop vendored or generated ones"
        )
    elif uncovered:
        notes.append(
            f"stages.simplify.paths is {', '.join(current)}; sources also lie in "
            f"{', '.join(uncovered)}, which neither the simplify stage nor the nightly audit reads"
        )
    if found.root_sources:
        notes.append(
            f"{found.root_sources} source file(s) at the root: stages.simplify.paths names "
            "directories only, so neither the simplify stage nor the nightly audit reads them"
        )
    return notes


def _validated(text: str, source: str) -> Config:
    """Returns the configuration `text` parses to, its rules resolved against their profile."""
    parsed = config.read(text, source)
    if parsed.rules is not None:
        rules.load_profile(parsed.rules)
    return parsed


def propose(existing: str | None, found: Detected, name: str, profile: str) -> Proposal:
    """Returns the proposal for the protected verify.json text `existing` (None: there is none)."""
    review: list[str] = []
    source = f"proposed {VERIFY_PATH}"
    layerless = not rules.load_profile(Rules(profile=profile, layers={})).layers
    wanted = bool(found.layers) or layerless
    named = ", ".join(f"{suffix} ({count})" for suffix, count in found.uncounted)
    said = f"rules: size and comments count no {named} file: qg reads no comment there"
    unread = [said] if found.uncounted else []
    if existing is None:
        text = _dump(_whole(found, name, profile, review, wanted))
        return Proposal(text, text, _validated(text, source), review + unread)
    current = _validated(existing, f"{VERIFY_PATH} at the protected ref")
    sections: dict[str, Any] = {}
    if current.rules is None and wanted:
        sections["rules"] = _rules_section(found, profile)
    elif current.rules is None:
        review.append(f"rules: not proposed: no layer of {profile} found")
    review += _source_notes(found, current.simplify.paths)
    backend = current.affected.backend
    if current.lite is None and backend is not None:
        sections["lite"] = _lite_section(_serial(backend.command), found, review)
    elif current.lite is None:
        review.append("lite: not proposed: it needs affected.backend to select the tests")
    added = _dump(sections) if sections else ""
    text = configfile.extend(existing, sections, source) if sections else existing
    parsed = _validated(text, source)
    if backend is not None and "lite" in sections:
        if parsed.lite is None or parsed.lite.command != _serial(backend.command):
            die("the proposed lite.command does not read back as it was proposed")
    return Proposal(text, added, parsed, review + unread)


def _runner_note() -> str:
    """Returns whether the runner daemon started before this qg's configuration schema changed:
    a daemon that did rejects the new keys in memory and stalls the queue."""
    shown = proc.run(
        [
            "systemctl",
            "--user",
            "show",
            paths.SERVICE_UNIT,
            "-p",
            "ActiveState",
            "-p",
            "ExecMainStartTimestamp",
            "--timestamp=unix",
        ]
    )
    values = dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)
    state, started = values.get("ActiveState", "unknown"), values.get("ExecMainStartTimestamp", "")
    if state != "active" or not started.removeprefix("@").isdigit():
        return f"runner    {paths.SERVICE_UNIT} is {state}: start it once verify.json is committed"
    began = int(started.removeprefix("@"))
    schema = Path(config.__file__)
    changed = schema.stat().st_mtime
    if changed <= began:
        return f"runner    {paths.SERVICE_UNIT} started after {schema} changed: it knows the keys"
    return (
        f"WARNING   {paths.SERVICE_UNIT} started {datetime.fromtimestamp(began):%Y-%m-%d %H:%M}, "
        f"before {schema} changed ({datetime.fromtimestamp(changed):%Y-%m-%d %H:%M}): it may "
        "reject keys it does not know and stall the queue; restart it when no run is in flight "
        "and before the commit lands"
    )


def agent_note(
    text: str,
    toolchains: tuple[Toolchain, ...] = (),
    static: tuple[str, ...] = (),
    lite: bool = False,
) -> str | None:
    """Returns the agent-instructions `text` with the qg section of a project with `toolchains`,
    the static commands `static` and tests in `qg lite` or not (`lite`) written: replaced where
    the section exists, appended where the text names no verify file; None when nothing changes."""
    note = note_for(toolchains, static, lite)
    section = NOTE_SECTION.search(text)
    if section:
        tail = text[section.end() :]
        written = text[: section.start()] + note + ("\n" if tail else "") + tail
        return None if written == text else written
    if VERIFY_PATH in text:
        return None
    gap = "" if not text else "\n" if text.endswith("\n") else "\n\n"
    return text + gap + note


def skill_line(skills: Path, write: bool) -> str:
    """Returns what happened to the qg skill under the agent's `skills` directory: linked to
    this checkout when it is missing and `write` is set, else only told."""
    target = skills / "qg"
    if not (SKILL / "SKILL.md").is_file():
        die(f"{SKILL}/SKILL.md not found: install qg editable from its repository")
    if target.is_symlink() and target.resolve() == SKILL:
        return f"skill     {target} is installed"
    if target.exists() or target.is_symlink():
        return f"skill     {target} exists and is not this qg's skill: left alone"
    if not write:
        return f"skill     {target} is not installed: dry run, not linked to {SKILL}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(SKILL, target_is_directory=True)
    return f"skill     {target} -> {SKILL}: installed"


def ignore_text(patterns: tuple[str, ...]) -> str:
    """Returns the proposed .qgignore holding `patterns`, one per line."""
    return "".join(f"{pattern}\n" for pattern in patterns)


def ignore_line(
    repo: str, ref: str, entries: list[tuple[str, str, str]], patterns: tuple[str, ...], write: bool
) -> str:
    """Returns what init did with .qgignore: left alone, proposed, or written when `write`."""
    if any(path == IGNORE_FILE for _, _, path in entries):
        return f"ignore    {IGNORE_FILE} exists at {ref}: left alone"
    if not patterns:
        listed = ", ".join(IGNORE_CANDIDATES)
        return f"ignore    {IGNORE_FILE} not proposed: no path matches {listed}"
    said = f"ignore    {IGNORE_FILE} proposed, the nightly audit leaves out {', '.join(patterns)}"
    if not write:
        return f"{said}: dry run, nothing written"
    return f"{said}: written {_write(repo, ref, None, IGNORE_FILE, ignore_text(patterns))}"


def _write(repo: str, ref: str, existing: bytes | None, name: str, text: str) -> Path:
    """Writes `text` to `name` in the working tree of `repo` when the file there is the ref's."""
    top = inplace.toplevel(repo)
    if top is None:
        die(f"{repo} has no working tree: init writes into a checkout (--dry-run only prints)")
    target = Path(top) / name
    if not target.parent.resolve().is_relative_to(Path(top)) or target.is_symlink():
        die(f"refusing to write {target}: it leaves the working tree")
    if target.exists() and target.read_bytes() != existing:
        die(f"{target} differs from {ref}: commit, stash or remove it first")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode())
    return target


def choose(
    repo: str, entries: list[tuple[str, str, str]], chosen: str | None
) -> tuple[str, rules.Profile, Detected]:
    """Returns `chosen`, else python-layered where its layers exist, else generic; and its finds."""
    name = chosen or LAYERED
    profile = rules.load_profile(Rules(profile=name, layers={}))
    found = detect(repo, entries, profile)
    if chosen is not None or found.layers:
        return name, profile, found
    profile = rules.load_profile(Rules(profile=GENERIC, layers={}))
    return GENERIC, profile, detect(repo, entries, profile)


def run(repo: str, chosen: str | None, write: bool, count: bool) -> int:
    """Detects, proposes, optionally writes and counts; prints every step; returns 0."""
    if chosen is not None and not config.PROFILE.match(chosen):
        die(f"--profile {chosen!r} is not a profile name")
    ref = config.protected_ref(repo)
    branch = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
    sha = git.resolve_commit(repo, ref)
    key = git.canonical_repo(repo)
    entries = git.tree_entries(repo, sha)
    profile_name, profile, found = choose(repo, entries, chosen)
    print(f"qg init {repo} at {branch} ({sha[:12]}), profile {profile_name}")
    if found.uv_lock:
        print(f"python    {UV_LOCK}, ruff {found.ruff}")
    for chain in found.toolchains:
        print(f"toolchain {chain.name} ({chain.marker})")
    for package in found.node:
        print(f"node      {package} (yarn)")
    for package in found.node_skipped:
        print(f"skipped   node package {package}: no {YARN_LOCK}, qg installs yarn packages only")
    for layer, globs in found.layers.items():
        print(f"layer     {layer:<13} {', '.join(globs)}")
    for layer in found.missing:
        names = ", ".join(profile.detect[layer])
        print(f"missing   {layer:<13} no directory named {names} holds Python files")
    print(f"tests     {', '.join(found.tests) or 'none found'}")
    print(f"unit      {', '.join(found.units) or 'none found'}")
    blob = [oid for _, oid, path in entries if path == VERIFY_PATH]
    existing = git.blobs(repo, blob)[blob[0]] if blob else None
    try:
        text = None if existing is None else existing.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        die(f"{VERIFY_PATH} at {branch} is not UTF-8: {exc}")
    proposal = propose(text, found, Path(key).name, profile_name)
    for item in proposal.review:
        print(f"review    {item}")
    cfg = proposal.config
    if text is not None and not proposal.added:
        done = cfg.rules is not None and (cfg.lite is not None or cfg.affected.backend is None)
        print(f"proposed  nothing{': already configured' if done else ''}")
    else:
        what = "a whole minimal file" if text is None else "the missing sections added"
        print(f"proposed  {VERIFY_PATH}, {what}:")
        before = [] if text is None else text.splitlines(keepends=True)
        diff = difflib.unified_diff(
            before,
            proposal.text.splitlines(keepends=True),
            "/dev/null" if text is None else f"a/{VERIFY_PATH}",
            f"b/{VERIFY_PATH}",
        )
        for line in diff:
            print(line if line.endswith("\n") else f"{line}\n{NO_NEWLINE}\n", end="")
        if write:
            print(f"written   {_write(repo, branch, existing, VERIFY_PATH, proposal.text)}")
        else:
            print("dry run   nothing written")
    for name, oid in sorted((path, oid) for _, oid, path in entries if path in AGENT_FILES):
        held = git.blobs(repo, [oid])[oid]
        noted = agent_note(
            held.decode("utf-8", errors="strict"),
            found.toolchains,
            cfg.commands("static"),
            cfg.lite is not None,
        )
        if noted is None:
            print(f"agents    {name} holds the qg note already")
        elif write:
            print(f"agents    {_write(repo, branch, held, name, noted)}: qg note written")
        else:
            print(f"agents    {name}: dry run, the qg note is not written")
    print(ignore_line(repo, branch, entries, found.ignore, write))
    print(skill_line(SKILLS_DIR, write))
    print(_runner_note())
    if cfg.rules is None:
        print("baseline  skipped: no rules")
    elif not count:
        print("baseline  skipped: --no-baseline")
    else:
        for line in rules.burn_down(repo, key, cfg.rules, sha):
            print(line)
    print("next steps:")
    print(
        f"  1. commit {VERIFY_PATH} (and {IGNORE_FILE} when proposed) to {branch}: qg reads them "
        "only from there, qg never commits"
    )
    print(
        f"  2. before that commit lands, {paths.SERVICE_UNIT} must run a qg that knows these keys: "
        "restart it after upgrading qg, when no run is in flight"
    )
    print("  3. `qg lite` checks a commit in the foreground: static, rules, Postgres-free tests")
    print(
        "  4. `qg rules baseline` tracks the burn-down; set rules.enforce: true on "
        f"{branch} to make a new violation fail the static stage"
    )
    return 0
