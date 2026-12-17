"""What every part of the guard shares: the state root and its paths, a deny decision, git and
paths, per-session state files and the exceptions for what cannot be read."""

import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

STATE_MAX_AGE_SECONDS = 86400
STATE_ROOT = Path(os.environ.get("QG_STATE_ROOT") or Path.home() / ".local" / "state" / "qg")
RELEASE_MANAGER_FILE = STATE_ROOT / "release-manager"
REVIEWS_DIR = STATE_ROOT / "reviews"
REVIEW_KEY = STATE_ROOT / "review.key"
SEATS_NAME = "release-seats"
SEATS_DIR = STATE_ROOT / SEATS_NAME
GIT_REMOTE_REFS = re.compile(r"\.git/(refs/remotes|packed-refs)")
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
BRANCH_LIST_OPTIONS = {
    "--list", "-l", "-a", "--all", "-r", "--remotes", "--contains", "--no-contains", "--merged", "--no-merged",
    "--points-at", "--show-current",
}
TRACK_OPTIONS = {"-t", "--track"}
RC_REF = re.compile(r"(^|/)rc/")
GIT_READ_ONLY = {"log", "show", "diff", "merge-base", "rev-parse", "rev-list", "status", "ls-remote", "for-each-ref"}
GIT_NON_REF_WRITING = GIT_READ_ONLY | {
    "add", "commit", "merge", "rebase", "reset", "restore", "stash", "rm", "mv", "grep", "ls-files", "ls-tree", "blame",
    "cat-file", "describe", "shortlog", "reflog", "cherry-pick", "revert", "clean", "init", "clone", "remote",
    "submodule", "apply", "am", "format-patch", "bisect", "gc", "help", "version", "range-diff", "cherry",
}
GIT_CONFIG_GLOBALS = {"-c", "--config-env"}
RC_MENTION = re.compile(r"(?<!\w)rc/|\s-[bBcC]rc/")
HIDDEN_WORD = re.compile(r"[$`\\{}*?\[~]|^--stdin$")
PLAIN_BRANCH = re.compile(r"(refs/heads/)?(?!(refs|heads|tags|remotes|HEAD)(/|$))[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
NOT_LITERAL = re.compile(r"[$`*?\[{]")
DYNAMIC = re.compile(r"[$`{]")
RC_OPEN_SUBCOMMANDS = {"show", "review", "propose", "next", "open"}
BODY_SHELLS = {"bash", "sh", "zsh", "dash", "eval"}
INTERPRETER = re.compile(r"python[\d.]*|node(js)?|deno|bun|perl|ruby|php|lua|Rscript|osascript|tclsh")
LANDING_GIT = {"commit", "merge", "pull", "rebase", "reset", "cherry-pick", "revert", "am", "push"}
RC_SHOW_TIMEOUT = 30


def deny(reason: str) -> dict:
    """A PreToolUse deny decision with the reason shown to the model."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def resolve(path: str, cwd: str) -> Path:
    """A tool path made absolute against the session's cwd."""
    candidate = Path(path).expanduser()
    return candidate if candidate.is_absolute() else Path(cwd) / candidate


def state_dir() -> Path | None:
    """The private per-user state directory (created 0o700), or None when it is not a safe real directory owned by us."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    directory = (Path(runtime) if runtime else Path.home() / ".cache") / "qg-guard"
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        return None
    return directory


def load_state(path: Path) -> dict:
    """A session's saved counters, empty when there is none or it is corrupt."""
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(directory: Path, path: Path, state: dict, now: float) -> None:
    """Write a session's counters and delete state files older than a day."""
    for old in directory.glob("*.json"):
        try:
            if now - old.stat().st_mtime > STATE_MAX_AGE_SECONDS:
                old.unlink()
        except FileNotFoundError:
            continue
    handle, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    with os.fdopen(handle, "w") as file:
        file.write(json.dumps(state))
    os.replace(temporary, path)


def repo_top(path: Path) -> Path | None:
    """The nearest directory at or above path (or its nearest existing parent) holding `.git`; None outside git."""
    for candidate in [path, *path.parents]:
        if (candidate / ".git").exists():
            return candidate
    return None


def git(directory: Path, *args: str) -> subprocess.CompletedProcess:
    """Runs one git command in directory and returns it finished."""
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=False)


def under(path: Path, root: Path) -> bool:
    """Whether path, links resolved, is root or lies inside it."""
    real, top = os.path.realpath(path), os.path.realpath(root)
    return real == top or real.startswith(top + os.sep)


class CannotTell(Exception):
    """A Bash line whose commits the guard cannot read: what they land is unknown, so the holder's commit is denied."""


class UnreadableRc(Exception):
    """A release project whose open RC `qg rc show --json` cannot read: no landing passes (D8)."""


def current_branch(directory: Path) -> str | None:
    """The branch the checkout at directory is on, read like on_rc_branch; None when detached or not a checkout."""
    return git(directory, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() or None


def safe_name(text: str) -> str:
    """text with every character but letters, digits, `_` and `-` replaced by `_`, for a state file name."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", text)
