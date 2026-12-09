"""Claude Code hook: keeps large payloads out of the main thread, points feature requests to the feature skill, and
reserves release work to the release manager session.

Input: the hook event JSON on stdin. Output: a deny decision (PreToolUse) or extra context (UserPromptSubmit,
PostToolUse) as JSON on stdout, or nothing. Release rules apply to every call, subagents included: in a repository
whose master (else main) `.qg/verify.json` lists `release_branches`, only the session named in RELEASE_MANAGER_FILE
runs qg verify with QA or --release, qg check --unverified, `qg rc` with any subcommand but show/review/propose
(new, add, rm, move, set, launch, sync, close; past rc's --repo/--rc options), the script named by `verify.deploy_command`
(none when the key is absent), git push other than an explicit remote and
plain non-rc/ branch refspecs, creates/moves/deletes/commits to rc/ branches (fail closed: see rc_branch_action) and
edits releases/*.md (the first three only when the line runs them, after any env/timeout/nice/xargs/eval/bash -c
wrapper or as the argument of bash/sh/source/., so reading, grepping, editing or quoting them stays allowed; the
rest matched on the command text, whatever wraps it; scope covers the cwd, every path, every bare word
naming a directory and every directory the line's cd/pushd sequence visits, simulated left to right, with each
-C/--git-dir/--work-tree target resolved against it; it fails closed when git or the JSON cannot be read or a target
holds `$`, a backtick or `~user`, or names no existing directory; a line that is exactly one `qg rc
show|review|propose`, with no shell operator outside quotes, is never matched on its text); no session runs a Bash line mentioning `release-manager` or writes that file (the operator names the release
manager with `! qg-release-manager SESSION_ID`). Other subagent calls carry `agent_id` and are never denied: isolating payloads
is their job. PostToolUse never denies: it counts lone read calls and polling per session and agent (subagents
included) and adds a nudge as context. Malformed or empty stdin exits 0 silently.
"""

import functools
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_READ_LINES = 800
MAX_DUMP_LINES = MAX_READ_LINES
MAX_SCREENSHOT_SCALE = 0.6
FEATURE_WORDS = re.compile(
    r"\b(feature|features|funcionalidad|implementa\w*|implement\w*|constru\w+|build|desarroll\w+|hazme|monta\w*|"
    r"artefacto|artifact)\b",
    re.IGNORECASE,
)
FEATURE_NUDGE = (
    "qg: if this is a feature or an artifact with several parts, load Skill(qg:feature) before planning or splitting "
    "the work."
)
SEGMENT_SPLIT = re.compile(r"\|\||&&|;|\n")
READ_PROGRAMS = {"grep", "rg", "cat", "head", "tail", "ls", "find", "wc", "peek"}
GIT_READS = {"show", "log", "diff"}
POLL_COMMANDS = (("qg", "status"), ("qg", "report"), ("orca", "terminal", "list"), ("orca", "terminal", "read"))
PARALLEL_SECONDS = 2.0
LONE_READ_FIRST = 3
LONE_READ_EVERY = 4
POLL_LIMIT = 3
POLL_WINDOW_SECONDS = 600
STATE_MAX_AGE_SECONDS = 86400
RANGE_ARGUMENT = re.compile(r".+:\d+-\d+")
LONE_READ_NUDGE = (
    "qg: every lone read re-reads the whole context. Put the next reads in one call (`peek` with several patterns and "
    "ranges, or several commands in one Bash call) or hand the wide exploration to an Explore subagent."
)
POLL_NUDGE = (
    "qg: do not poll the status, wait to be notified. Launch `qg wait <run>` (or the watch) with run_in_background and "
    "end the turn; the session wakes up when it finishes."
)
RELEASE_MANAGER_FILE = Path(os.environ.get("QG_STATE_ROOT") or Path.home() / ".local" / "state" / "qg") / "release-manager"
CLAIM_COMMAND = "qg-release-manager"
UNREADABLE_VERIFY = {"release_branches": ["unreadable"]}
COMMAND_WRAPPERS = {
    "env", "timeout", "nice", "nohup", "xargs", "eval", "exec", "command", "time", "sudo", "stdbuf", "ionice",
    "bash", "sh", "zsh", "dash", "source", ".", "setsid",
    "if", "then", "else", "elif", "while", "until", "do", "!", "{",
}
WRAPPER_VALUE_OPTIONS = {"-n", "-s", "-k", "-u", "-g", "-o", "-I", "-L", "-P", "-d", "--signal", "--kill-after",
                         "--adjustment", "--class", "--classdata"}
UV_RUN_VALUE_OPTIONS = {"--with", "--with-editable", "--with-requirements", "--project", "--directory", "--python", "-p",
                        "--package", "--extra", "--group", "--env-file", "--index", "--default-index", "--script"}
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
DIRECTORY_FLAGS = {"cd", "pushd", "-C", "--git-dir", "--work-tree"}
GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
BRANCH_LIST_OPTIONS = {
    "--list", "-l", "-a", "--all", "-r", "--remotes", "--contains", "--no-contains", "--merged", "--no-merged",
    "--points-at", "--show-current",
}
BRANCH_MODE_OPTIONS = {
    "-m", "-M", "--move", "-c", "-C", "--copy", "-d", "-D", "--delete", "-f", "--force", "--set-upstream-to", "-u",
    "--track", "-t", "--unset-upstream", "--edit-description",
}
BRANCH_READ_OPTIONS = {"--list", "-l", "-a", "--all", "-r", "--remotes", "--show-current"}
CREATE_BRANCH_OPTIONS = {"-b", "-B", "-c", "-C", "--orphan", "--create", "--force-create"}
ATTACHED_CREATE_OPTIONS = ("-b", "-B", "-c", "-C")
TRACK_OPTIONS = {"-t", "--track"}
RC_REF = re.compile(r"(^|/)rc/")
RC_LINE_GIT_WRITE = re.compile(
    r"\bgit\b.*(\b(push|branch|update-ref|config|switch|checkout|worktree|tag|symbolic-ref|fetch|pull)\b|-c\s*alias\.)",
    re.S,
)
GIT_READ_ONLY = {"log", "show", "diff", "merge-base", "rev-parse", "rev-list", "status", "ls-remote", "for-each-ref"}
GIT_NON_REF_WRITING = GIT_READ_ONLY | {
    "add", "commit", "merge", "rebase", "reset", "restore", "stash", "rm", "mv", "grep", "ls-files", "ls-tree", "blame",
    "cat-file", "describe", "shortlog", "reflog", "cherry-pick", "revert", "clean", "init", "clone", "remote",
    "submodule", "apply", "am", "format-patch", "bisect", "gc", "help", "version", "range-diff", "cherry",
}
GIT_SAFE_GLOBALS = {"-C", "--git-dir", "--work-tree", "--no-pager"}
GIT_SAFE_VALUE_GLOBALS = {"-C", "--git-dir", "--work-tree"}
GIT_CONFIG_GLOBALS = {"-c", "--config-env"}
RC_MENTION = re.compile(r"(?<!\w)rc/|\s-[bBcC]rc/")
RC_CONFIG = re.compile(
    r"(?<!\w)rc/|alias\.|include|pushurl|push\.default|remote\.\S*\.(push|mirror|fetch)\b", re.I
)
HIDDEN_ARGUMENT = re.compile(r"['\"$`\\{}*?\[~]|\bxargs\b|--stdin")
PUSH_SAFE_OPTIONS = {
    "-u", "--set-upstream", "-f", "--force", "--force-with-lease", "--force-if-includes", "-q", "--quiet", "-v",
    "--verbose", "--no-verify", "--dry-run", "-n", "--porcelain", "--progress", "--atomic", "-o", "--push-option",
}
PLAIN_BRANCH = re.compile(r"(refs/heads/)?(?!(refs|heads|tags|remotes|HEAD)(/|$))[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
RC_HEAD_WRITE = re.compile(r"\bgit\b.*\b(push|commit|reset|merge|cherry-pick|rebase|revert|am|pull)\b", re.S)
RC_REF_WRITING_SUBCOMMANDS = {
    "push", "fetch", "pull", "update-ref", "branch", "switch", "checkout", "worktree", "tag", "symbolic-ref", "config",
}
RELEASE_WRITE = re.compile(r">|\btee\b|\b(sed|perl)\b.*\s-i|\bpython3?\b|\b(cp|mv|rm|touch|truncate|ln|install|dd)\b", re.S)
RC_VALUE_OPTIONS = {"--repo", "--rc"}
RC_OPEN_SUBCOMMANDS = {"show", "review", "propose"}


def deny(reason: str) -> dict:
    """A PreToolUse deny decision with the reason shown to the model."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}


def resolve(path: str, cwd: str) -> Path:
    """A tool path made absolute against the session's cwd."""
    candidate = Path(path).expanduser()
    return candidate if candidate.is_absolute() else Path(cwd) / candidate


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


def launches_claude_worker(words: list[str], cwd: str) -> bool:
    """True when the words are `orca worktree create --agent claude` aimed at a repo that has a lean profile."""
    if words[:3] != ["orca", "worktree", "create"]:
        return False
    if not ("--agent=claude" in words or any(a == "--agent" and b == "claude" for a, b in zip(words, words[1:]))):
        return False
    directory = target_repo_dir(words, cwd)
    name = main_checkout_name(directory) if directory else None
    return bool(name) and (Path(os.path.realpath(__file__)).parent.parent / "profiles" / f"{name}.json").is_file()


def check_bash(tool_input: dict, cwd: str) -> dict | None:
    """Deny a bare sleep, or printing a long file whole when its output is not piped."""
    command = tool_input.get("command", "")
    for segment in SEGMENT_SPLIT.split(command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        if launches_claude_worker(words, cwd):
            return deny(
                "Do not launch a Claude worker with `orca worktree create --agent claude`. Run "
                "`orca-worker NAME BRIEF [--base-branch REF] [--branch NAME] [--effort LEVEL] [--model ID]` instead: it lints "
                "the brief and starts the worker with this repository's lean profile (smaller fixed preamble on every request)."
            )
        if "|" in segment or ">" in segment:
            continue
        if words and words[0] == "sleep":
            return deny("`sleep` spends a turn waiting. Use run_in_background and wait for its notice, or Monitor with a condition.")
        dumped = dumped_lines(words, cwd)
        if dumped and dumped[1] > MAX_DUMP_LINES:
            return deny(
                f"This dumps {dumped[1]} lines of {dumped[0]} into the main thread (at most {MAX_DUMP_LINES}). Use "
                f"`peek` for several ranges or patterns in one call, or hand the read to a subagent that returns the "
                f"conclusion."
            )
    return None


def check_screenshot(tool_input: dict) -> dict | None:
    """Deny a full-scale Chrome screenshot."""
    if tool_input.get("action") != "screenshot":
        return None
    scale = tool_input.get("scale")
    if scale is None or scale > MAX_SCREENSHOT_SCALE:
        return deny(
            f"Full-scale screenshot in the main thread. Pass scale ≤ {MAX_SCREENSHOT_SCALE} (coordinates do not "
            f"change), use find/read_page to locate elements, or do the visual check in a subagent."
        )
    return None


def command_segments(command: str) -> list[list[str]] | None:
    """The words of each command in a Bash line (first command of each pipeline, `cd` skipped); None when unparseable."""
    segments = []
    for segment in SEGMENT_SPLIT.split(command):
        try:
            words = shlex.split(segment.split("|")[0])
        except ValueError:
            return None
        if words and words[0] != "cd":
            segments.append(words)
    return segments


def is_read_command(words: list[str]) -> bool:
    """Whether one command only reads: grep/rg/sed -n/cat/head/tail/ls/find/wc/git show|log|diff/peek."""
    program = Path(words[0]).name
    if program == "sed":
        return "-n" in words
    if program == "git":
        return len(words) > 1 and words[1] in GIT_READS
    return program in READ_PROGRAMS


def read_targets(words: list[str]) -> int:
    """How many things a command reads: peek counts patterns and ranges, any other command counts one."""
    if Path(words[0]).name != "peek":
        return 1
    args, targets, searching = words[1:], 0, False
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
        elif arg in {"-C", "-m"}:
            skip = True
        elif arg == "--":
            searching = True
        elif arg == "-e":
            continue
        elif not searching or RANGE_ARGUMENT.fullmatch(arg):
            targets += 1
    return targets


def is_poll_command(words: list[str]) -> bool:
    """Whether a command polls state: qg status/report, orca terminal list/read."""
    return any(tuple(words[: len(poll)]) == poll for poll in POLL_COMMANDS)


def classify(tool: str, tool_input: dict) -> str:
    """'lone' for one read-type call, 'batch' for a read-type call with several reads, 'poll' for a polling command, else 'other'."""
    if tool in {"Read", "Grep", "Glob"}:
        return "lone"
    if tool != "Bash":
        return "other"
    segments = command_segments(tool_input.get("command", ""))
    if not segments:
        return "other"
    if all(is_poll_command(words) for words in segments):
        return "poll"
    if not all(is_read_command(words) for words in segments):
        return "other"
    return "lone" if sum(read_targets(words) for words in segments) == 1 else "batch"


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


def should_nudge(count: int) -> bool:
    """True at the 3rd consecutive lone read and every 4th after."""
    return count >= LONE_READ_FIRST and (count - LONE_READ_FIRST) % LONE_READ_EVERY == 0


def track(event: dict, now: float) -> dict | None:
    """Update the session/agent counters for one PostToolUse event and return the nudge context, if due."""
    session = re.sub(r"[^A-Za-z0-9_-]", "_", str(event.get("session_id") or "unknown"))
    agent = str(event.get("agent_id") or "main")
    directory = state_dir()
    if directory is None:
        return None
    path = directory / f"{session}.json"
    state = load_state(path)
    entry = state.setdefault(agent, {"lone": 0, "last": 0.0, "poll": []})
    kind = classify(event.get("tool_name", ""), event.get("tool_input") or {})
    parallel = now - entry["last"] < PARALLEL_SECONDS
    entry["last"] = now
    messages = []
    if kind == "lone" and not parallel:
        entry["lone"] += 1
        if should_nudge(entry["lone"]):
            messages.append(LONE_READ_NUDGE)
    else:
        entry["lone"] = 0
    if kind == "poll":
        entry["poll"] = [t for t in entry["poll"] if now - t < POLL_WINDOW_SECONDS] + [now]
        if len(entry["poll"]) >= POLL_LIMIT:
            messages.append(POLL_NUDGE)
            entry["poll"] = []
    elif kind == "other":
        entry["poll"] = []
    save_state(directory, path, state, now)
    if not messages:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": " ".join(messages)}}


def release_manager() -> str | None:
    """The session id named release manager in RELEASE_MANAGER_FILE, or None."""
    try:
        words = RELEASE_MANAGER_FILE.read_text().replace(",", " ").split()
    except OSError:
        return None
    return words[0] if words else None


def repo_top(path: Path) -> Path | None:
    """The nearest directory at or above path (or its nearest existing parent) holding `.git`; None outside git."""
    for candidate in [path, *path.parents]:
        if (candidate / ".git").exists():
            return candidate
    return None


def git(directory: Path, *args: str) -> subprocess.CompletedProcess:
    """Runs one git command in directory and returns it finished."""
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=False)


@functools.lru_cache(maxsize=None)
def protected_verify(top: Path) -> dict:
    """The `verify` section of master's (else main's) .qg/verify.json.

    UNREADABLE_VERIFY (release rules fail closed) when git or the JSON cannot be read; {} when neither branch holds a
    verify.json or the file has no section."""
    for branch in ("master", "main"):
        exists = git(top, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
        if exists.returncode == 1:
            continue
        listed = git(top, "ls-tree", "--name-only", branch, ".qg/verify.json")
        if exists.returncode != 0 or listed.returncode != 0:
            return UNREADABLE_VERIFY
        if not listed.stdout.strip():
            continue
        shown = git(top, "show", f"{branch}:.qg/verify.json")
        if shown.returncode != 0:
            return UNREADABLE_VERIFY
        try:
            data = json.loads(shown.stdout)
        except json.JSONDecodeError:
            return UNREADABLE_VERIFY
        if not isinstance(data, dict):
            return UNREADABLE_VERIFY
        verify = data.get("verify")
        return verify if isinstance(verify, dict) else {}
    return {}


def has_release_branches(top: Path) -> bool:
    """Whether a repository releases through RCs: its protected verify.json lists verify.release_branches.

    True (fail closed) when git or the JSON cannot be read; False when neither master nor main holds a verify.json."""
    return bool(protected_verify(top).get("release_branches"))


def deploy_action(command: str, tops: list[Path]) -> str | None:
    """`run <deploy command>` when a Bash line runs the `verify.deploy_command` of one of the repositories at tops that
    releases through RCs (matched on the program's file name, whatever wraps it); else None."""
    programs = {os.path.basename(words[0]) for words in executed_commands(command)}
    for top in dict.fromkeys(tops):
        verify = protected_verify(top)
        deploy = verify.get("deploy_command")
        words = deploy.split() if isinstance(deploy, str) else []
        if verify.get("release_branches") and words and os.path.basename(words[0]) in programs:
            return f"run `{deploy}`"
    return None


def in_release_scope(paths: list[str], cwd: str) -> bool:
    """Whether the session cwd's repository or any of the paths' repositories releases through RCs."""
    tops = {repo_top(resolve(p, cwd).resolve()) for p in [cwd, *paths]}
    return any(has_release_branches(top) for top in tops if top is not None)


def command_words(command: str) -> list[str]:
    """The words of a Bash line, split on whitespace, quotes and shell operators."""
    return re.findall(r"[^\s'\"=;&|()<>`]+", command)


def is_directory(word: str, cwd: str) -> bool:
    """Whether a word names an existing directory, absolute or relative to cwd."""
    return os.path.isdir(os.path.join(cwd, os.path.expanduser(word)))


def command_paths(command: str, cwd: str) -> list[str]:
    """Every word of a Bash line that may name a directory: a path or an existing directory."""
    return [
        w for w in command_words(command) if "/" in w or w.startswith("~") or (not w.startswith("-") and is_directory(w, cwd))
    ]


def visited_directories(command: str, cwd: str) -> list[Path] | None:
    """The directories a Bash line's cd/pushd sequence and -C/--git-dir/--work-tree targets name, simulated left to right.

    Each relative target resolves against the directory the previous cd/pushd left; None when a target holds `$`, a
    backtick or `~user`, or names no existing directory."""
    tokens = re.findall(r"&&|\|\||[;&|()\n]|[^\s'\"=;&|()<>]+", command)
    current, visited = Path(cwd), []
    for flag, target in zip(tokens, [*tokens[1:], ";"]):
        if flag not in DIRECTORY_FLAGS:
            continue
        if re.fullmatch(r"&&|\|\||[;&|()\n]", target):
            if flag not in ("cd", "pushd"):
                return None
            target = "~"
        if "$" in target or "`" in target or re.match(r"~[^/]", target):
            return None
        directory = (current / Path(target).expanduser()).resolve()
        if not directory.is_dir():
            return None
        visited.append(directory)
        if flag in ("cd", "pushd"):
            current = directory
    return visited


def on_rc_branch(directory: Path) -> bool:
    """Whether the checkout at directory is on an rc/ branch, so commit, reset, merge, rebase or push there write it."""
    return git(directory, "symbolic-ref", "--short", "-q", "HEAD").stdout.startswith("rc/")


def is_release_file(path: str) -> bool:
    """Whether a path names a release file, releases/<name>.md."""
    return bool(re.search(r"(^|/)releases/[^/]+\.md$", path))


def executed_commands(command: str) -> list[list[str]]:
    """The words of every command a Bash line runs, from its program on: wrappers (env, timeout, nice, xargs, eval,
    sudo, ...) and their options are dropped, and the argument of bash/sh/source/. counts as the program it runs.

    Splits on shell operators, parentheses, backticks and quotes, so `bash -c '...'` and `$(...)` bodies count too."""
    commands = []
    for segment in re.split(r"\|\||&&|[;&|\n()`]", command):
        words = re.findall(r"[^\s'\"<>]+", segment)
        while words:
            head = words[0]
            if re.fullmatch(r"[A-Za-z_]\w*=\S*", head):
                words = words[1:]
            elif head in COMMAND_WRAPPERS:
                words = words[1:]
                while words and (words[0].startswith("-") or (head == "env" and "=" in words[0])):
                    takes_value = words[0] in WRAPPER_VALUE_OPTIONS or (head == "ionice" and words[0] == "-c")
                    words = words[2:] if takes_value else words[1:]
                if head == "timeout" and words:
                    words = words[1:]
            else:
                break
        if words:
            commands.append(words)
    return commands


def qg_arguments(words: list[str]) -> list[str] | None:
    """The arguments a command's words pass to qg, run by any path, through `uv run [options]` or as `python -m qg`;
    None when the command does not run qg."""
    program = Path(words[0]).name
    if program == "qg":
        return words[1:]
    if program == "uv" and words[1:2] == ["run"]:
        rest = words[2:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in UV_RUN_VALUE_OPTIONS else rest[1:]
        return qg_arguments(rest) if rest else None
    if re.fullmatch(r"python[\d.]*", program) and "-m" in words:
        module = words.index("-m") + 1
        return words[module + 1:] if words[module:module + 1] == ["qg"] else None
    return None


def rc_subcommand(qg: list[str]) -> str | None:
    """The subcommand of `qg rc` arguments, past --repo/--rc with their values and -h/--help; from any other option
    on, the remaining words joined (never an open subcommand). None when the arguments do not run `qg rc` or name no
    subcommand."""
    if qg[:1] != ["rc"]:
        return None
    rest = qg[1:]
    while rest and rest[0].startswith("-"):
        if rest[0] in RC_VALUE_OPTIONS:
            rest = rest[2:]
        elif rest[0].split("=", 1)[0] in RC_VALUE_OPTIONS or rest[0] in ("-h", "--help"):
            rest = rest[1:]
        else:
            return " ".join(rest)
    return rest[0] if rest else None


def exact_qg_arguments(tokens: list[str]) -> list[str] | None:
    """The arguments shell tokens pass to qg only when they run it as `qg`, `uv run [options but --script] qg` or
    `python -m qg` with `-m qg` right after the interpreter; else None."""
    program = Path(tokens[0]).name
    if program == "qg":
        return tokens[1:]
    if program == "uv" and tokens[1:2] == ["run"]:
        rest = tokens[2:]
        while rest and rest[0].startswith("-"):
            if rest[0].split("=", 1)[0] == "--script":
                return None
            rest = rest[2:] if rest[0] in UV_RUN_VALUE_OPTIONS else rest[1:]
        return rest[1:] if rest and Path(rest[0]).name == "qg" else None
    if re.fullmatch(r"python[\d.]*", program) and tokens[1:3] == ["-m", "qg"]:
        return tokens[3:]
    return None


def open_rc_line(command: str) -> bool:
    """Whether a Bash line is exactly one `qg rc show|review|propose` command, as exact_qg_arguments reads it:
    no `$`, backtick, backslash or newline, and no shell operator or redirection outside quotes, so its quoted
    arguments may name releases/ or rc/ without writing them."""
    if re.search(r"[$`\\\n]", command):
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        tokens = list(lexer)
    except ValueError:
        return False
    if not tokens or any(set(t) <= set("();&|<>") for t in tokens):
        return False
    qg = exact_qg_arguments(tokens)
    return qg is not None and rc_subcommand(qg) in RC_OPEN_SUBCOMMANDS


def is_rc_ref(word: str) -> bool:
    """Whether a ref or refspec side names an rc/ branch in any spelling: `rc/x`, `+rc/x`, `heads/rc/x`, `refs/rc/x`,
    `refs/heads/rc/x` or `origin/rc/x`."""
    return RC_REF.search(word.lstrip("+")) is not None


def git_config_values(words: list[str]) -> list[str]:
    """The values a git command's global `-c`/`--config-env` options set, attached or separate."""
    values, rest = [], words[1:]
    while rest and rest[0].startswith("-"):
        option = rest[0].split("=", 1)[0]
        if rest[0] in GIT_CONFIG_GLOBALS:
            values.append(rest[1] if len(rest) > 1 else "")
        elif option == "--config-env" or (rest[0].startswith("-c") and not rest[0].startswith("--")):
            values.append(rest[0].removeprefix("--config-env=").removeprefix("-c"))
        rest = rest[2:] if rest[0] in GIT_VALUE_OPTIONS else rest[1:]
    return values


def git_subcommand(words: list[str]) -> list[str] | None:
    """The subcommand and its arguments of a command's words that run git, past git's global options; else None."""
    if Path(words[0]).name != "git":
        return None
    rest = words[1:]
    while rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in GIT_VALUE_OPTIONS else rest[1:]
    return rest or None


def option_values(args: list[str], options: set[str]) -> list[str]:
    """The values given to any of options in args, as `-b value`, `--create value` or `--create=value`."""
    values = [b for a, b in zip(args[:-1], args[1:], strict=True) if a in options]
    attached = [a[2:] for a in args if a[:2] in options and a[:2] in ATTACHED_CREATE_OPTIONS and len(a) > 2]
    return values + attached + [a.split("=", 1)[1] for a in args if a.split("=", 1)[0] in options and "=" in a]


def positionals(args: list[str], value_options: set[str] = frozenset()) -> list[str]:
    """The arguments that are not options nor values of value_options."""
    words, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-"):
            skip = a in value_options
        else:
            words.append(a)
    return words


def push_allowed(args: list[str]) -> bool:
    """Whether git push arguments are, positively, an explicit remote with explicit refspecs, each with a source and a
    plain non-rc/ branch name as destination, and only options from PUSH_SAFE_OPTIONS."""
    if any(a.split("=", 1)[0] not in PUSH_SAFE_OPTIONS for a in args if a.startswith("-")):
        return False
    words = positionals(args, {"-o", "--push-option"})
    if len(words) < 2:
        return False
    for refspec in words[1:]:
        source, _, destination = refspec.lstrip("+").rpartition(":")
        destination = destination or refspec.lstrip("+")
        if (":" in refspec and not source) or not PLAIN_BRANCH.fullmatch(destination) or is_rc_ref(destination):
            return False
    return True


def writes_rc_ref(sub: list[str]) -> bool:
    """Whether a git subcommand with its arguments may create, move, delete or push an rc/ branch: every push outside
    push_allowed counts."""
    name, args = sub[0], sub[1:]
    if name == "push":
        return not push_allowed(args)
    if name == "rebase":
        return any(map(is_rc_ref, positionals(args)))
    if name in ("fetch", "pull"):
        refmap = any(a.startswith("--refmap") for a in args) and any(map(is_rc_ref, args))
        return refmap or any(is_rc_ref(w.rsplit(":", 1)[-1]) for w in positionals(args) if ":" in w)
    if name in ("update-ref", "symbolic-ref", "tag"):
        return any(is_rc_ref(w) for w in positionals(args))
    if name == "config":
        return any(RC_CONFIG.search(a) for a in args)
    if name == "branch":
        options = {a.split("=", 1)[0] for a in args if a.startswith("-")}
        writes = bool(options & BRANCH_MODE_OPTIONS) or not options & BRANCH_LIST_OPTIONS
        return writes and any(map(is_rc_ref, positionals(args)))
    if name in ("switch", "checkout"):
        named = positionals(args[:args.index("--")] if "--" in args else args, CREATE_BRANCH_OPTIONS)
        tracked = bool(TRACK_OPTIONS & {a.split("=", 1)[0] for a in args})
        created = option_values(args, CREATE_BRANCH_OPTIONS)
        return any(map(is_rc_ref, created)) or ((tracked or not created) and any(map(is_rc_ref, named)))
    if name == "worktree" and args[:1] == ["add"]:
        return any(map(is_rc_ref, option_values(args, CREATE_BRANCH_OPTIONS) + positionals(args[1:])))
    return False


def read_only_git(words: list[str]) -> bool:
    """Whether shell words running git are, positively, one of the read-only forms: log, show, diff, merge-base,
    rev-parse, rev-list, status, ls-remote, for-each-ref, a branch listing, or a fetch with no refspec or refmap into
    rc/, behind no global option but -C, --git-dir, --work-tree and --no-pager."""
    rest = words[1:]
    while rest and rest[0].startswith("-"):
        if rest[0].split("=", 1)[0] not in GIT_SAFE_GLOBALS:
            return False
        rest = rest[2:] if rest[0] in GIT_SAFE_VALUE_GLOBALS else rest[1:]
    if not rest:
        return False
    name, args = rest[0], rest[1:]
    if name in GIT_READ_ONLY:
        return True
    if name == "branch":
        options = {a.split("=", 1)[0] for a in args if a.startswith("-")}
        listing = bool(options & {"--list", "-l"})
        return options <= BRANCH_READ_OPTIONS and (listing or len(options) == len(args))
    if name == "fetch":
        refmap = any(a.startswith("--refmap") for a in args)
        return not refmap and not any(is_rc_ref(w.rsplit(":", 1)[-1]) for w in positionals(args) if ":" in w)
    return False


def read_only_line(command: str) -> bool:
    """Whether every git command a Bash line runs is read_only_git, read from its real shell words: False when the
    line holds `$`, a backtick or a backslash, does not tokenize, runs no git, or names git more often than it runs
    git as a plain command (inside if/then, braces, wrappers or other programs)."""
    if re.search(r"[$`\\]", command):
        return False
    gits = []
    for line in command.split("\n"):
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split, lexer.commenters = True, ""
        try:
            tokens = list(lexer)
        except ValueError:
            return False
        words = []
        for token in [*tokens, ";"]:
            if set(token) <= set("();&|"):
                if words and Path(words[0]).name == "git":
                    gits.append(words)
                words = []
            else:
                words.append(token)
    named = len(re.findall(r"\bgit\b", re.sub(r"['\"]", "", command)))
    return bool(gits) and len(gits) == named and all(map(read_only_git, gits))


def rc_branch_action(command: str) -> bool:
    """Whether a Bash line may create, move, delete or push an rc/ branch; fails closed.

    True when a git command writes an rc/ ref (writes_rc_ref, any spelling, every push outside push_allowed), a git
    -c/--config-env or GIT_CONFIG* variable sets config (rc/, alias, include, push/mirror/fetch/pushurl of a remote,
    push.default), a line mentioning rc/ (quotes and backslashes removed) runs an unknown git subcommand, names git more
    often than it runs it, or names git with push/branch/update-ref/config/switch/checkout/worktree/tag/symbolic-ref/
    fetch/pull or `-c alias.`, and is not read_only_line, a line naming git runs a program held in `$` or backticks,
    or a ref-writing or unknown git subcommand has quotes, `$`, backticks, backslashes, globs, braces, `~`, xargs or
    --stdin in its segment and is not read_only_line."""
    plain = re.sub(r"['\"\\]", "", command)
    mentions_rc = RC_MENTION.search(plain) is not None
    names_git = len(re.findall(r"\bgit\b", plain))
    if names_git and "GIT_CONFIG" in plain:
        return True
    gits = [w for w in executed_commands(plain) if Path(w[0]).name == "git"]
    if mentions_rc and names_git > len(gits) and not read_only_line(command):
        return True
    for words in executed_commands(plain):
        if re.match(r"\$[A-Za-z_{(]", words[0]) and re.search(r"\bgit\b", plain):
            return True
        if Path(words[0]).name != "git":
            continue
        if any(RC_CONFIG.search(v) for v in git_config_values(words)):
            return True
        sub = git_subcommand(words)
        if sub is None:
            continue
        if writes_rc_ref(sub):
            return True
        if mentions_rc and sub[0] not in GIT_NON_REF_WRITING | GIT_READ_ONLY | RC_REF_WRITING_SUBCOMMANDS:
            return True
    if mentions_rc and RC_LINE_GIT_WRITE.search(plain) and not read_only_line(command):
        return True
    if re.search(r"(^|&&|\|\||[;&|(])\s*([A-Za-z_]\w*=\S*\s+)*`", command) and re.search(r"\bgit\b", plain):
        return True
    for segment in re.split(r"\|\||&&|[;&|\n]", command):
        if not HIDDEN_ARGUMENT.search(segment):
            continue
        for words in executed_commands(re.sub(r"['\"\\]", "", segment)):
            sub = git_subcommand(words)
            if sub is not None and sub[0] not in GIT_NON_REF_WRITING and not read_only_line(segment):
                return True
    return False


def bash_release_action(command: str) -> str | None:
    """What a Bash line does that only the release manager may do, read from its text whatever wraps it; else None."""
    for words in executed_commands(command):
        qg = qg_arguments(words)
        if qg is None:
            continue
        if qg[:1] == ["verify"] and (any(w.startswith("--release") for w in qg) or "--no-qa" not in qg):
            return "run `qg verify --release` or `qg verify` with QA"
        if qg[:1] == ["check"] and any(w.startswith("--unverified") for w in qg):
            return "run `qg check --unverified`"
        rc = rc_subcommand(qg)
        if rc is not None and rc not in RC_OPEN_SUBCOMMANDS:
            return f"run `qg rc {rc}`"
    if open_rc_line(command):
        return None
    if rc_branch_action(command):
        return "create, push, move or delete an `rc/` branch"
    if "releases/" in command and RELEASE_WRITE.search(command):
        return "edit `releases/*.md`"
    return None


def release_denial(what: str, session: str) -> dict:
    """The deny decision for a release-manager-only action, saying what to do instead."""
    return deny(
        f"Only the release manager session may {what} in this repository (it releases through RCs; its "
        f"`.qg/verify.json` has `release_branches`). This session ({session}) is not the release manager. Instead: "
        f"finish your work on your own branch, check it with `qg lite`, merge it into master, and hand it in with "
        f"`qg rc propose TITLE --phase PRD:PHASE --plan PATH` (or `--no-qa REASON`); `qg rc show` and `qg rc review` "
        f"read the RC. The release manager runs the other `qg rc` commands, verifies with QA, cuts `rc/` branches and "
        f"deploys. If this "
        f"session should be the release manager, ask the operator to type `! {CLAIM_COMMAND} {session}`."
    )


def claim_denial(session: str) -> dict:
    """The deny decision for touching the release-manager claim, which only the operator sets."""
    return deny(
        f"Only the operator names the release manager: no session reads, writes or runs anything that mentions "
        f"`release-manager`. Ask the operator to type `! {CLAIM_COMMAND} {session}` at the prompt (or run it in a "
        f"terminal) if this session should be the release manager."
    )


def check_release(tool: str, tool_input: dict, cwd: str, session: str) -> dict | None:
    """Deny release-manager-only actions to every other session, and the claim itself to every session."""
    if tool in WRITE_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        if os.path.realpath(resolve(path, cwd)) == os.path.realpath(RELEASE_MANAGER_FILE):
            return claim_denial(session)
        if is_release_file(str(resolve(path, cwd))) and session != release_manager() and in_release_scope([path], cwd):
            return release_denial("edit `releases/*.md`", session)
        return None
    if tool != "Bash":
        return None
    command = str(tool_input.get("command", ""))
    if "release-manager" in command:
        return claim_denial(session)
    what = bash_release_action(command)
    visited = visited_directories(command, cwd)
    repos = [top for top in (repo_top(d) for d in visited or []) if top is not None]
    if not what and not open_rc_line(command) and RC_HEAD_WRITE.search(command) and any(on_rc_branch(d) for d in [Path(cwd), *repos]):
        what = "push, commit to, reset, merge into or rebase an `rc/` branch"
    if session == release_manager():
        return None
    if not what:
        named = [resolve(p, cwd).resolve() for p in [cwd, *command_paths(command, cwd)]] + list(visited or [])
        what = deploy_action(command, [top for top in map(repo_top, named) if top is not None])
    if not what:
        return None
    if visited is None:
        return release_denial(what, session)
    if in_release_scope([*command_paths(command, cwd), *map(str, visited)], cwd):
        return release_denial(what, session)
    return None


def decide(event: dict) -> dict | None:
    """The hook's answer to one event, or None to let it through."""
    name = event.get("hook_event_name") or ("PreToolUse" if "tool_name" in event else None)
    if name == "UserPromptSubmit":
        if FEATURE_WORDS.search(event.get("prompt", "")):
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": FEATURE_NUDGE}}
        return None
    if name == "PostToolUse":
        return track(event, time.time())
    if name != "PreToolUse":
        return None
    session = str(event.get("session_id") or "unknown")
    released = check_release(event.get("tool_name", ""), event.get("tool_input") or {}, event.get("cwd", "."), session)
    if released or event.get("agent_id"):
        return released
    tool, tool_input, cwd = event.get("tool_name", ""), event.get("tool_input") or {}, event.get("cwd", ".")
    if tool == "Read":
        return check_read(tool_input, cwd)
    if tool == "Bash":
        return check_bash(tool_input, cwd)
    if tool == "mcp__claude-in-chrome__computer":
        return check_screenshot(tool_input)
    return None


def main() -> None:
    """Read the event from stdin and print the decision, if any."""
    raw = sys.stdin.read()
    if not raw.strip():
        return
    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(event, dict):
        return
    answer = decide(event)
    if answer is not None:
        print(json.dumps(answer, ensure_ascii=False))


if __name__ == "__main__":
    main()
