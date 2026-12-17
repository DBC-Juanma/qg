"""Bare Claude worker launches."""

import os
import re
import shlex
from pathlib import Path

from guard_common import deny

SEGMENT_SPLIT = re.compile(r"\|\||&&|;|\n")



def main_checkout_name(directory: str) -> str | None:
    """Basename of the main checkout containing directory, walking up to `.git` without subprocess; None if unresolved."""
    for d in [Path(directory).resolve(), *Path(directory).resolve().parents]:
        git = d / ".git"
        if git.is_dir():
            return d.name
        if git.is_file():
            match = re.search(r"^gitdir:\s*(.+?)/\.git/worktrees/", git.read_text(), re.M)
            return Path(match.group(1)).name if match else None
    return None


def target_repo_dir(words: list[str], cwd: str) -> str | None:
    """The `path:` value of --repo, the cwd when --repo is absent, None for other selectors."""
    for a, b in zip(words, words[1:] + [""]):
        value = b if a == "--repo" else a.removeprefix("--repo=") if a.startswith("--repo=") else None
        if value is not None:
            return value.removeprefix("path:") if value.startswith("path:") else None
    return cwd


def starts_claude_session(words: list[str]) -> bool:
    """True when the words start a new claude session that runs on its own: `claude --bg` or `claude -w`, not a resume."""
    if not words or Path(words[0]).name != "claude":
        return False
    if any(w in ("--resume", "-r", "--continue", "-c") or w.startswith("--resume=") for w in words):
        return False
    return any(w in ("--bg", "-w", "--worktree") or w.startswith("--worktree=") for w in words)


def orca_launch(words: list[str]) -> bool:
    """True when the words are `orca worktree create` or `orca agent launch`."""
    plain = [w for w in words[1:] if not w.startswith("-")] if words and Path(words[0]).name == "orca" else []
    return any(pair in (("worktree", "create"), ("agent", "launch")) for pair in zip(plain, plain[1:]))


def launches_claude_worker(words: list[str], cwd: str) -> bool:
    """True when the words start a claude session on its own without --settings, or are `orca worktree create --agent
    claude`, aimed at a repo that has a lean profile."""
    by_orca = words[:3] == ["orca", "worktree", "create"] and (
        "--agent=claude" in words or any(a == "--agent" and b == "claude" for a, b in zip(words, words[1:]))
    )
    bare = starts_claude_session(words) and not any(w == "--settings" or w.startswith("--settings=") for w in words)
    if not (by_orca or bare):
        return False
    directory = target_repo_dir(words, cwd)
    name = main_checkout_name(directory) if directory else None
    return bool(name) and (Path(os.path.realpath(__file__)).parent.parent / "profiles" / f"{name}.json").is_file()


def check_bash(tool_input: dict, cwd: str) -> dict | None:
    """Deny a bare Claude worker launch."""
    command = tool_input.get("command", "")
    for segment in SEGMENT_SPLIT.split(command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        if launches_claude_worker(words, cwd):
            return deny(
                "Do not launch a Claude worker with a bare `claude --bg` or `claude -w`, or with "
                "`orca worktree create --agent claude`. Run "
                "`qg worker NAME BRIEF [--base-branch REF] [--branch NAME] [--effort LEVEL] [--model ID]` instead: it makes "
                "the worktree and starts the worker with this repository's lean profile (smaller fixed preamble on every request)."
            )
    return None
