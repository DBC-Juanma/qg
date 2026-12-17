"""Read and dump limits and bare worker launches."""

import os
import re
import shlex
from pathlib import Path

from guard_common import deny, resolve

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_READ_LINES = 800
MAX_DUMP_LINES = MAX_READ_LINES
SEGMENT_SPLIT = re.compile(r"\|\||&&|;|\n")



def line_count(path: Path) -> int:
    """Lines in a text file; 0 when it cannot be read."""
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return 0


def check_read(tool_input: dict, cwd: str) -> dict | None:
    """Deny a long text file read without a range; images cost by pixels (≤ ~1.6k tokens) and go through."""
    path = resolve(tool_input.get("file_path", ""), cwd)
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return None
    if tool_input.get("limit") is None and path.is_file():
        lines = line_count(path)
        if lines > MAX_READ_LINES:
            return deny(
                f"{path.name} has {lines} lines. In the main thread read only the range you need "
                f"(offset/limit, or grep to find it), or hand the read to a subagent that returns the conclusion."
            )
    return None


def dumped_lines(words: list[str], cwd: str) -> tuple[str, int] | None:
    """The file and line count a cat/sed/head command would print in full, or None."""
    if not words:
        return None
    program = Path(words[0]).name
    args = [w for w in words[1:] if not w.startswith("-")]
    if program == "cat" and len(args) == 1:
        path = resolve(args[0], cwd)
        return (path.name, line_count(path)) if path.is_file() else None
    if program == "sed" and "-n" in words:
        match = next((re.fullmatch(r"'?(\d+),(\d+)p'?", w) for w in words if re.fullmatch(r"'?\d+,\d+p'?", w)), None)
        if match:
            return (words[-1], int(match.group(2)) - int(match.group(1)) + 1)
    if program in {"head", "tail"}:
        for index, word in enumerate(words):
            number = re.fullmatch(r"-n?(\d+)", word)
            if number:
                return (words[-1], int(number.group(1)))
            if word == "-n" and index + 1 < len(words) and words[index + 1].isdigit():
                return (words[-1], int(words[index + 1]))
    return None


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
    """Deny a bare Claude worker launch, or printing a long file whole when its output is not piped."""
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
        if "|" in segment or ">" in segment:
            continue
        dumped = dumped_lines(words, cwd)
        if dumped and dumped[1] > MAX_DUMP_LINES:
            return deny(
                f"This dumps {dumped[1]} lines of {dumped[0]} into the main thread (at most {MAX_DUMP_LINES}). Use "
                f"`peek` for several ranges or patterns in one call, or hand the read to a subagent that returns the "
                f"conclusion."
            )
    return None
