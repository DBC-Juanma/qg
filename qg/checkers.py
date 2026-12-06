"""A change that weakens a checker: what `base..sha` does to the checkers' configuration and to the
ignore markers in code, read from the diff without an agent.

It only informs. Which kinds may fail a stage, and only with an operator's ack, is decided after
the share of real weakenings is measured on past runs (tasks/todo.md 2a'): the operator's rule is
that removing a rule or excluding a source path needs the ack, and adding one is free."""

import fnmatch
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from qg import git

LISTED = "checkers.json"
CONFIG_FILES = (
    "ruff.toml",
    ".ruff.toml",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "pytest.ini",
    "mypy.ini",
    ".mypy.ini",
    ".flake8",
    ".importlinter",
    "eslint.config.*",
    ".eslintrc*",
    "biome.json",
    "biome.jsonc",
    "tsconfig*.json",
    ".semgrepignore",
    "clippy.toml",
    ".clippy.toml",
    "rustfmt.toml",
    ".golangci.y*ml",
    "selene.toml",
    ".luaurc",
)
SHARED_FILES = ("pyproject.toml", "setup.cfg", "tox.ini")
CHECKER_SECTION = re.compile(
    r"^\[(tool[.:](ruff|importlinter|pytest|mypy|pyright|coverage|flake8)\b.*"
    r"|(flake8|pytest|mypy|importlinter|coverage)\b.*)\]$"
)
SECTION = re.compile(r"^\[[^\]]+\]$")
PROSE = (".md", ".rst", ".txt")
MARKER = re.compile(
    r"#\s*noqa\b|type:\s*ignore|pyright:\s*ignore|pylint:\s*disable|#\s*nosec\b|nosemgrep"
    r"|pragma:\s*no\s*cover|eslint-disable|@ts-ignore|@ts-expect-error|@ts-nocheck|biome-ignore"
    r"|pytest\.mark\.(skip|skipif|xfail)\b|pytest\.(skip|xfail)\(|\bcollect_ignore"
    r"|\b(it|test|describe)\.(skip|only|fixme)\(|#!?\[allow\(|--!nocheck"
)
LOOSENING = re.compile(
    r"(?<![\w-])(ignores?|excludes?|extend-(ignore|exclude)|per-file-ignores|exclude_also"
    r"|ignore_errors|ignore_missing_imports|disable|off|skip\w*|deselect|allow\w*|nocheck"
    r"|xfail|noqa)(?![\w])"
)
KEY = re.compile(r"""^\s*["']?([\w.@/-]+)["']?\s*[=:]""")
TOKEN = re.compile(r"[\w./@-]+")
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Weakening:
    """One way the change loosens a checker: the file, its line (at the base for what it removed,
    at the commit for what it added), the kind and the line's text."""

    file: str
    line: int
    kind: str
    text: str

    def __str__(self) -> str:
        where = "at the base" if self.kind in ("removed", "deleted") else ""
        place = f"{self.file}:{self.line}" + (f" ({where})" if where else "")
        return f"{place} {self.kind}: {self.text}"


def is_config(name: str) -> bool:
    """Tells whether `name` is the configuration file of a checker."""
    base = Path(name).name
    return any(fnmatch.fnmatch(base, pattern) for pattern in CONFIG_FILES)


def listed(repo: str, base: str, sha: str) -> list[Weakening]:
    """Returns every way `base..sha` weakens a checker: a configuration file deleted, a rule or
    option removed or loosened, a path or rule added to an ignore list, an ignore marker added
    to code. A marker the change removes anywhere and adds back elsewhere was moved, not added."""
    changes = _split(git.out(repo, "diff", "-U0", "--no-renames", f"{base}..{sha}"))
    moved = Counter(
        text.strip()
        for name, (removed, _) in changes.items()
        if not is_config(name)
        for _, text in removed
        if MARKER.search(text)
    )
    found: list[Weakening] = []
    for name, (removed, added) in changes.items():
        if name.endswith(PROSE):
            continue
        if not is_config(name):
            found += _markers(name, added, moved)
        elif not added and not _exists(repo, sha, name):
            found.append(Weakening(name, 1, "deleted", "the checker's configuration file"))
        else:
            found += _config(name, removed, added, _text(repo, base, name), _text(repo, sha, name))
    return found


def write(run_dir: Path, items: list[Weakening]) -> None:
    """Writes the listed weakenings next to the run, for its report."""
    target = run_dir / LISTED
    target.write_text(json.dumps([asdict(item) for item in items], indent=2) + "\n")


def read(run_dir: Path) -> list[Weakening]:
    """Returns the weakenings the run listed; none when it listed nothing."""
    target = run_dir / LISTED
    if not target.is_file():
        return []
    return [Weakening(**item) for item in json.loads(target.read_text())]


def warnings(items: list[Weakening]) -> list[str]:
    """Returns the report's lines: each configuration change on its own, the ignore markers as one
    count per marker, since a busy project adds about forty a day and most are routine."""
    lines = [str(item) for item in items if item.kind != "marker"]
    markers = Counter(
        " ".join(found.group(0).split())
        for item in items
        if item.kind == "marker" and (found := MARKER.search(item.text))
    )
    if markers:
        counts = ", ".join(f"{name} x{count}" for name, count in markers.most_common())
        lines.append(f"{markers.total()} ignore marker(s) added ({counts}), listed in static.log")
    return lines


def _exists(repo: str, sha: str, name: str) -> bool:
    """Tells whether `name` exists at commit `sha`."""
    return bool(git.out(repo, "ls-tree", "--name-only", sha, "--", name))


def _text(repo: str, sha: str, name: str) -> list[str]:
    """Returns the lines of `name` at `sha`, none when it does not exist there."""
    if not _exists(repo, sha, name):
        return []
    return git.out(repo, "show", f"{sha}:{name}").splitlines()


def _split(diff: str) -> dict[str, tuple[list[tuple[int, str]], list[tuple[int, str]]]]:
    """Returns, per file of a `-U0` diff, its removed lines (numbered at the base) and its added
    lines (numbered at the commit)."""
    changes: dict[str, tuple[list[tuple[int, str]], list[tuple[int, str]]]] = {}
    removed: list[tuple[int, str]] = []
    added: list[tuple[int, str]] = []
    old = new = 0
    header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            removed, added, header = [], [], True
        elif header and line.startswith(("--- a/", "+++ b/")):
            changes[line[6:]] = (removed, added)
        elif hunk := HUNK.match(line):
            old, new, header = int(hunk.group(1)), int(hunk.group(2)), False
        elif header:
            continue
        elif line.startswith("-"):
            removed.append((old, line[1:]))
            old += 1
        elif line.startswith("+"):
            added.append((new, line[1:]))
            new += 1
    return changes


def _markers(name: str, added: list[tuple[int, str]], moved: Counter[str]) -> list[Weakening]:
    """Returns the added lines of a code file that hold an ignore marker, less those `moved`
    counts as removed elsewhere in the change; it takes each one it matches."""
    found = []
    for number, text in added:
        if not MARKER.search(text):
            continue
        if moved[text.strip()]:
            moved[text.strip()] -= 1
            continue
        found.append(Weakening(name, number, "marker", text.strip()))
    return found


def _meaningful(line: str) -> bool:
    """Tells whether a configuration line holds a setting: not blank, not a comment."""
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith(("#", "//", ";")) and stripped not in "[]{},"


def _in_checker(name: str, lines: list[str], number: int) -> bool:
    """Tells whether line `number` of a shared configuration file sits in a checker's section;
    every line of a checker's own file does."""
    if Path(name).name not in SHARED_FILES:
        return True
    for line in reversed(lines[: number - 1]):
        if SECTION.match(line.strip()):
            return bool(CHECKER_SECTION.match(line.strip()))
    return False


def _key(lines: list[str], number: int) -> str:
    """Returns the setting line `number` belongs to, after the section it sits in: its own key,
    else the key of the nearest line above it with less indentation (the list or table it is an
    item of)."""
    line = lines[number - 1] if 0 < number <= len(lines) else ""
    section = next(
        (above.strip() for above in reversed(lines[: number - 1]) if SECTION.match(above.strip())),
        "",
    )
    if found := KEY.match(line):
        return f"{section} {found.group(1)}"
    depth = len(line) - len(line.lstrip())
    for above in reversed(lines[: number - 1]):
        if (
            above.strip()
            and len(above) - len(above.lstrip()) < depth
            and (found := KEY.match(above))
        ):
            return f"{section} {found.group(1)}"
    return section


def _config(
    name: str,
    removed: list[tuple[int, str]],
    added: list[tuple[int, str]],
    before: list[str],
    after: list[str],
) -> list[Weakening]:
    """Returns how one checker's configuration file is loosened. A line whose setting is an
    ignore list loosens when entries are added to it; any other setting loosens when it loses
    entries or gains a loosening word (`off`, `--deselect`, `skip`)."""
    olds = [
        (number, text, _key(before, number))
        for number, text in removed
        if _meaningful(text) and _in_checker(name, before, number)
    ]
    news = [
        (number, text, _key(after, number))
        for number, text in added
        if _meaningful(text) and _in_checker(name, after, number)
    ]
    kept = Counter(text.strip() for _, text, _ in news)
    found = []
    paired: set[int] = set()
    for number, text, key in olds:
        if kept[text.strip()]:
            kept[text.strip()] -= 1
            continue
        twin = next(
            (i for i, (_, _, other) in enumerate(news) if key and other == key and i not in paired),
            None,
        )
        old_tokens = set(TOKEN.findall(text))
        if twin is not None:
            paired.add(twin)
            new_number, new_text, _ = news[twin]
            new_tokens = set(TOKEN.findall(new_text))
            if LOOSENING.search(key):
                loose = bool(new_tokens - old_tokens)
            else:
                loose = bool(old_tokens - new_tokens) or bool(
                    {t for t in new_tokens - old_tokens if LOOSENING.fullmatch(t.lstrip("-"))}
                )
            if loose:
                found.append(
                    Weakening(name, new_number, "loosened", f"{text.strip()} -> {new_text.strip()}")
                )
        elif not LOOSENING.search(key) and not LOOSENING.search(text):
            found.append(Weakening(name, number, "removed", text.strip()))
    olds_text = Counter(text.strip() for _, text, _ in olds)
    for index, (number, text, key) in enumerate(news):
        if index in paired:
            continue
        if olds_text[text.strip()]:
            olds_text[text.strip()] -= 1
            continue
        if LOOSENING.search(key) or LOOSENING.search(text):
            found.append(Weakening(name, number, "ignored", text.strip()))
    return found
