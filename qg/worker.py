"""Workers: claude sessions qg starts in the background (`claude --bg`), each in a plain git worktree
beside the main checkout (`<repo>-worktrees/<name>`). `claude agents` lists them, `claude attach`
opens one."""

import json
import re
import shlex
import subprocess
import time
from pathlib import Path

from qg import git, paths, proc
from qg.util import die

MODEL = "claude-opus-5-5"
CONTEXT_CAP = 200000
WORKER_ENV = {
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(CONTEXT_CAP),
    "CLAUDE_CODE_DISABLE_BG_SHELL_PRESSURE_REAP": "1",
}
STOP_SECONDS = 60
WORKFLOW = Path(__file__).resolve().parent.parent / "workflow"
CARD = WORKFLOW / "templates" / "coder.md"
CRITERIA = WORKFLOW / "skills" / "qg" / "acceptance-criteria.md"
LEAVE = "3. Merge nothing: the session that gave you this brief checks your branch and merges it.\n"
BACKGROUNDED = re.compile(r"backgrounded · ([0-9a-f]+)")


def main_checkout(directory: str) -> Path:
    """Returns the main checkout of the repository holding `directory`."""
    listed = git.out(directory, "worktree", "list", "--porcelain").splitlines()
    return Path(listed[0].removeprefix("worktree ")).resolve()


def worktree_home(root: Path) -> Path:
    """Returns the folder the worktrees of main checkout `root` are made in."""
    return root.parent / f"{root.name}-worktrees"


def worktrees(root: Path) -> dict[str, tuple[Path, str | None]]:
    """Returns every linked worktree git lists for `root`, by folder name: its path and branch
    (None when detached)."""
    found: dict[str, tuple[Path, str | None]] = {}
    path: Path | None = None
    for line in git.out(str(root), "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = Path(line.removeprefix("worktree "))
            if path.resolve() != root.resolve() and path.is_dir():
                found[path.name] = (path, None)
        elif line.startswith("branch ") and path is not None and path.name in found:
            found[path.name] = (path, line.removeprefix("branch refs/heads/"))
    return found


def add_worktree(root: Path, name: str, base: str, branch: str) -> Path:
    """Makes the worktree `name` of `root` in `worktree_home` on `branch`: checked out when the
    branch exists, else cut from `base`; returns its path."""
    path = worktree_home(root) / name
    if git.ref_exists(str(root), f"refs/heads/{branch}"):
        git.out(str(root), "worktree", "add", str(path), branch)
    else:
        git.out(str(root), "worktree", "add", "-b", branch, str(path), base)
    return path


def profile_file(root: Path, profile: Path | None = None) -> Path:
    """Returns the lean profile of a worker of main checkout `root`: `profile`, by default `root`'s
    .claude/worker-profile.json (it may not exist)."""
    return profile or root / ".claude" / "worker-profile.json"


def settings_file(root: Path, name: str) -> Path:
    """Returns where the settings of worker `name` of main checkout `root` are written, beside the
    briefs under qg's state."""
    return paths.WORKERS / paths.repo_key(str(root)) / f"{name}.settings.json"


def write_settings(root: Path, name: str, profile: Path | None = None) -> None:
    """Writes the `settings_file` of worker `name`: its `profile_file` when that is a file, with
    WORKER_ENV added to its env. A background session keeps the daemon's environment, never the
    launcher's, and `--resume` wakes it with the settings it started with."""
    source = profile_file(root, profile)
    settings = json.loads(source.read_text()) if source.is_file() else {}
    settings["env"] = {**settings.get("env", {}), **WORKER_ENV}
    written = settings_file(root, name)
    written.parent.mkdir(parents=True, exist_ok=True)
    written.write_text(json.dumps(settings, indent=1) + "\n")


def claude_command(
    root: Path,
    brief: Path,
    name: str,
    model: str = MODEL,
    effort: str | None = None,
    profile: Path | None = None,
) -> tuple[list[str], bool]:
    """Returns the argv that starts a worker named `name` in the background on `brief` with its
    `settings_file` (written by `write_settings` before the launch), and whether its
    `profile_file` is a file."""
    argv = ["claude", "--bg", "--name", name, "--settings", str(settings_file(root, name))]
    argv += ["--permission-mode", "auto", "--model", model]
    if effort:
        argv += ["--effort", effort]
    argv += ["--", prompt(brief)]
    return argv, profile_file(root, profile).is_file()


def card(landing: str) -> str:
    """Returns the rules every coder works by (CARD), with `landing` as its last numbered steps:
    where the finished branch goes."""
    return CARD.read_text().format(criteria=CRITERIA, landing=landing.rstrip("\n"))


def brief_file(root: Path, name: str) -> Path:
    """Returns where the brief of worker `name` of main checkout `root` is written: under qg's
    state, outside every checkout."""
    return paths.WORKERS / paths.repo_key(str(root)) / f"{name}.md"


def write_brief(root: Path, name: str, text: str) -> None:
    """Writes `text` and the coder card to the `brief_file` of worker `name`."""
    written = brief_file(root, name)
    written.parent.mkdir(parents=True, exist_ok=True)
    written.write_text(f"{text.rstrip()}\n\n{card(LEAVE)}")


def prompt(brief: Path) -> str:
    """Returns the message that hands `brief` to a session."""
    return f"Your brief: {brief}. Read it and do it."


def sessions() -> list[dict]:
    """Returns the claude sessions running on this machine (`claude agents --json`): interactive
    and background, each with its working directory; one with a pid, or a background one still
    starting (working, its pid not given yet)."""
    done = proc.run(["claude", "agents", "--json"])
    if done.returncode:
        die(f"claude agents --json failed: {(done.stdout + done.stderr).strip()}")
    listed = json.loads(done.stdout)
    return [entry for entry in listed if entry.get("pid") or entry.get("state") == "working"]


def _started(done: subprocess.CompletedProcess[str]) -> str | None:
    """Returns the session id `claude --bg` printed (`backgrounded · <id>`), None when it printed
    none."""
    found = BACKGROUNDED.search(done.stdout)
    return found.group(1) if found and done.returncode == 0 else None


def working(running: list[dict], handle: str | None, directory: Path | None) -> dict | None:
    """Returns the session of `running` stored as `handle` (its id) or working in `directory`;
    None when there is none."""
    where = None if directory is None else str(directory.resolve())
    for entry in running:
        if handle and handle in (entry.get("id"), entry.get("sessionId")):
            return entry
        if where and entry.get("cwd") == where:
            return entry
    return None


def launch(directory: Path, argv: list[str], name: str) -> str:
    """Starts `argv` (a `claude_command`) in `directory`; returns the id of the background session
    it started. Exits with claude's words when none started."""
    done = proc.run(argv, cwd=directory)
    started = _started(done)
    if started is None:
        die(
            f"claude did not start the session {name} in {directory}: "
            f"{(done.stdout + done.stderr).strip()}\n  command: {shlex.join(argv)}"
        )
    return started


def send(entry: dict, brief: Path) -> str:
    """Hands `brief` to the live session `entry`: a background one is stopped and woken on its own
    conversation with the brief as the next message (`claude --bg --resume` wakes the same session
    only when it is stopped and given no other flag); returns its id. Exits for a session qg did
    not start in the background: there is no way to message it."""
    if entry.get("kind") != "background":
        die(
            f"the session in {entry.get('cwd')} (pid {entry.get('pid')}) runs in a terminal, not "
            f"in the background: qg can only message sessions it started. Its brief is {brief}."
        )
    stop(entry)
    argv = ["claude", "--bg", "--resume", entry["sessionId"], "--", prompt(brief)]
    done = proc.run(argv, cwd=entry["cwd"])
    started = _started(done)
    if started is not None and started != entry["id"]:
        proc.run(["claude", "stop", started])
        proc.run(["claude", "rm", started])
    if started != entry["id"]:
        die(
            f"claude did not wake session {entry['id']}: {(done.stdout + done.stderr).strip()}\n"
            f"  command: {shlex.join(argv)}"
        )
    return entry["id"]


def stop(entry: dict) -> None:
    """Stops the background session `entry` and returns once its process has exited (`claude stop`
    returns before that, and a resume before it starts a copy); exits with claude's words when it
    cannot, when the session has no process yet, or when it still runs after STOP_SECONDS."""
    if not entry.get("pid"):
        die(f"session {entry['id']} is still starting (no process yet): run the command again")
    done = proc.run(["claude", "stop", entry["id"]])
    if done.returncode:
        die(f"claude stop {entry['id']} failed: {(done.stdout + done.stderr).strip()}")
    deadline = time.monotonic() + STOP_SECONDS
    while Path(f"/proc/{entry['pid']}").exists():
        if time.monotonic() > deadline:
            die(f"session {entry['id']} still runs {STOP_SECONDS}s after `claude stop`")
        time.sleep(0.2)


def retire(entry: dict) -> None:
    """Stops the background session `entry` and takes it off `claude agents`; its conversation
    stays resumable."""
    stop(entry)
    done = proc.run(["claude", "rm", entry["id"]])
    if done.returncode:
        die(f"claude rm {entry['id']} failed: {(done.stdout + done.stderr).strip()}")
