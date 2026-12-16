"""The keys a release adds to the production environment, and those its prod env file lacks.

A key is added when an env example file (`EXAMPLE_GLOBS`) gains a `KEY=` line left blank to
fill in (a line with a value documents a default), or when a
pydantic-settings field appears with no default or an empty one (`""`, `None`, `SecretStr("")`, an
empty collection): a setting the code reads from the environment and that is off until set.
Values of the prod env file are never returned, only key names.
"""

import ast
import fnmatch
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from qg import git, phase_scope, redact
from qg.util import die

EXAMPLE_GLOBS = ("*.env*.example", "env.*.example")
SETTINGS_BASE = "BaseSettings"
MODEL_MARKERS = (b"BaseSettings", b"BaseModel")
EMPTY_CALLS = frozenset({"SecretStr", "SecretBytes", "list", "dict", "set", "frozenset", "tuple"})


@dataclass
class _Class:
    """A class of the repository as the settings scan reads it: bases, prefix and fields."""

    bases: list[str]
    prefix: str | None = None
    fields: dict[str, bool] = field(default_factory=dict)


def _tracked(repo: str, sha: str) -> list[tuple[str, str]]:
    """Returns (path, blob id) of every file of commit `sha`."""
    found = []
    for line in git.out(repo, "ls-tree", "-r", sha).splitlines():
        meta, _, path = line.partition("\t")
        kind, oid = meta.split()[1:3]
        if kind == "blob":
            found.append((path, oid))
    return found


def example_files(repo: str, sha: str) -> list[str]:
    """Returns the env example files of commit `sha` (`EXAMPLE_GLOBS` on the file name)."""
    return [
        path
        for path, _ in _tracked(repo, sha)
        if any(fnmatch.fnmatchcase(PurePosixPath(path).name, glob) for glob in EXAMPLE_GLOBS)
    ]


def example_keys(repo: str, sha: str) -> set[str]:
    """Returns the keys the env example files of commit `sha` leave blank to fill in (`KEY=`);
    commented lines and keys given a value are left out."""
    found: set[str] = set()
    for path in example_files(repo, sha):
        parsed = redact.parse_env(git.show(repo, sha, path) or "")
        found |= {key for key, value in parsed.items() if not value}
    return found


def _name(node: ast.expr) -> str:
    """Returns the last name of a base or callee expression (`pydantic.BaseModel` gives
    BaseModel), empty for any other expression."""
    if isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _empty(node: ast.expr | None) -> bool:
    """Tells whether a field's default leaves the setting off: no default, `...`, `None`, `""`,
    an empty collection or an empty SecretStr; a `Field(...)` is read by its default."""
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        return node.value in (None, "", Ellipsis, b"")
    if isinstance(node, ast.List | ast.Tuple | ast.Set | ast.Dict):
        return not (node.elts if not isinstance(node, ast.Dict) else node.keys)
    if not isinstance(node, ast.Call):
        return False
    callee = _name(node.func)
    if callee == "Field":
        given = {k.arg: k.value for k in node.keywords if k.arg}
        if "default_factory" in given:
            return _name(given["default_factory"]) in EMPTY_CALLS
        return _empty(given.get("default", node.args[0] if node.args else None))
    return callee in EMPTY_CALLS and all(_empty(arg) for arg in node.args) and not node.keywords


def _prefix(node: ast.expr) -> str | None:
    """Returns the `env_prefix` a `model_config = SettingsConfigDict(...)` (or a dict) sets."""
    if isinstance(node, ast.Call):
        pairs = [(k.arg, k.value) for k in node.keywords]
    elif isinstance(node, ast.Dict):
        keys = [k.value if isinstance(k, ast.Constant) else None for k in node.keys]
        pairs = list(zip(keys, node.values, strict=True))
    else:
        return None
    for key, value in pairs:
        if key == "env_prefix" and isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
    return None


def _classes(repo: str, sha: str) -> dict[str, list[_Class]]:
    """Returns every class of the Python files of commit `sha` that mention a pydantic model,
    tests and tooling left out (`phase_scope.unseen`), by name."""
    files = [
        (path, oid)
        for path, oid in _tracked(repo, sha)
        if path.endswith(".py") and not phase_scope.unseen(path)
    ]
    data = git.blobs(repo, [oid for _, oid in files])
    found: dict[str, list[_Class]] = {}
    for path, oid in files:
        body = data[oid]
        if not any(marker in body for marker in MODEL_MARKERS):
            continue
        try:
            tree = ast.parse(body, path)
        except SyntaxError:
            die(f"{path} at {sha[:12]} does not parse: the settings scan cannot read it")
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                found.setdefault(node.name, []).append(_read(node))
    return found


def _read(node: ast.ClassDef) -> _Class:
    """Reads one class body: its bases, its env_prefix and each annotated field with whether
    its default leaves the setting off."""
    held = _Class([_name(base) for base in node.bases])
    for item in node.body:
        if isinstance(item, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "model_config" for t in item.targets
        ):
            held.prefix = _prefix(item.value)
        if not isinstance(item, ast.AnnAssign) or not isinstance(item.target, ast.Name):
            continue
        name = item.target.id
        if name == "model_config":
            held.prefix = _prefix(item.value) if item.value is not None else None
            continue
        if name.startswith("_") or _name(item.annotation) == "ClassVar":
            continue
        held.fields[name] = _empty(item.value)
    return held


def _ancestors(name: str, classes: dict[str, list[_Class]], seen: set[str]) -> list[_Class]:
    """Returns the classes named `name` and every class of the repository they derive from,
    nearest first; each name once."""
    if name in seen or name not in classes:
        return []
    seen.add(name)
    own = classes[name]
    return [*own, *(a for c in own for base in c.bases for a in _ancestors(base, classes, seen))]


def _is_settings(name: str, classes: dict[str, list[_Class]], seen: set[str]) -> bool:
    """Tells whether class `name` derives from BaseSettings, directly or through the repository."""
    if name in seen:
        return False
    seen.add(name)
    bases = [base for c in classes.get(name, []) for base in c.bases]
    return SETTINGS_BASE in bases or any(_is_settings(b, classes, seen) for b in bases)


def settings_keys(repo: str, sha: str) -> set[str]:
    """Returns the environment keys of the settings fields of commit `sha` that are off until set
    (`_empty`): each field of a BaseSettings class or of a model it derives from, named by the
    nearest env_prefix, upper-cased."""
    classes = _classes(repo, sha)
    found: set[str] = set()
    for name in classes:
        if not _is_settings(name, classes, set()):
            continue
        chain = _ancestors(name, classes, set())
        prefix = next((c.prefix for c in chain if c.prefix is not None), "")
        for held in chain:
            found |= {f"{prefix}{key}".upper() for key, off in held.fields.items() if off}
    return found


def added_keys(repo: str, base: str, sha: str) -> list[str]:
    """Returns the keys `base..sha` adds: new blank `KEY=` lines of the env example files and new
    settings fields that are off until set, sorted."""
    examples = example_keys(repo, sha) - example_keys(repo, base)
    settings = settings_keys(repo, sha) - settings_keys(repo, base)
    return sorted(examples | settings)


def missing(root: str, prod_env: str, base: str, sha: str) -> list[str]:
    """Returns the keys `base..sha` adds (`added_keys`) that the prod env file `prod_env`
    (relative to the checkout `root`) does not assign: a blank `KEY=` line counts, as the record
    that prod runs with that setting off on purpose; exits when the file does not exist."""
    file = Path(root) / prod_env
    if not file.is_file():
        die(f"verify.prod_env names {prod_env}, which does not exist in {root}")
    held = set(redact.parse_env(file.read_text()))
    return [key for key in added_keys(root, base, sha) if key not in held]
