"""Release projects and their seats: which repositories list release branches, who holds each
project's seat, whether that session still runs, and the denials of a seat that cannot be read."""

import functools
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from guard_common import (
    RELEASE_MANAGER_FILE,
    SEATS_DIR,
    SEATS_NAME,
    CannotTell,
    deny,
    git,
    repo_top,
    resolve,
)
from guard_shell import writes_named

SEATS_MIGRATED = SEATS_DIR / ".migrated"
SEAT_WORD = re.compile(rf"(?<![\w.-])({re.escape(SEATS_NAME)}|(qg-)?{re.escape(RELEASE_MANAGER_FILE.name)})(?![\w.-])")
SESSIONS_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"
UNREADABLE_VERIFY = {"release_branches": ["unreadable"]}
PROTECTED_REFS = ("refs/heads/master", "refs/remotes/origin/master", "refs/heads/main", "refs/remotes/origin/main")


def session_ids(path: Path) -> list[str]:
    """The session ids a seat or legacy holder file lists (comma or space separated); [] when it is absent."""
    try:
        return path.read_text().replace(",", " ").split()
    except FileNotFoundError:
        return []


def project_of(top: Path) -> Path | None:
    """The canonical project of a repository top: its main worktree's top level; None when git cannot say."""
    listed = git(top, "worktree", "list", "--porcelain")
    first = listed.stdout.splitlines()[:1] if listed.returncode == 0 else []
    if not first or not first[0].startswith("worktree "):
        return None
    return Path(first[0].removeprefix("worktree ")).resolve()


def seat_path(project: Path) -> Path:
    """The seat file of a project: SEATS_DIR/<name>-<sha1(canonical path)[:8]>."""
    return SEATS_DIR / f"{project.name}-{hashlib.sha1(str(project).encode()).hexdigest()[:8]}"


def seat_holder(project: Path) -> str | None:
    """The session id in a project's seat file, or None when the seat is empty."""
    ids = session_ids(seat_path(project))
    return ids[0] if ids else None


def write_seat(project: Path, session: str) -> None:
    """Put one session id in a project's seat file, atomically."""
    SEATS_DIR.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=SEATS_DIR, prefix=".", suffix=".tmp")
    with os.fdopen(handle, "w") as file:
        file.write(f"{session}\n")
    os.replace(temporary, seat_path(project))


def proc_start(pid: int) -> str | None:
    """Field 22 (start time) of /proc/<pid>/stat, or None when the process does not exist."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return stat_line.rpartition(")")[2].split()[19]


def session_record(path: Path) -> dict | None:
    """One sessions-dir file as JSON, read a second time when the first read is torn; None when it is gone or not
    an object."""
    for _ in range(2):
        try:
            record = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        return record if isinstance(record, dict) else None
    return None


def live_session(session: str) -> dict | None:
    """The sessions-dir record of a running Claude Code session: its file names the id, its pid exists and that pid's
    start time equals procStart. None when the session is gone (no file, dead pid, reused pid)."""
    for path in SESSIONS_DIR.glob("*.json"):
        record = session_record(path)
        if not isinstance(record, dict) or record.get("sessionId") != session:
            continue
        pid, start = record.get("pid"), record.get("procStart")
        if isinstance(pid, int) and start is not None and proc_start(pid) == str(start):
            return record
    return None


def session_alive(session: str) -> bool:
    """Whether a Claude Code session is still running (live_session)."""
    return live_session(session) is not None


def migrate_legacy() -> None:
    """Once: every live id of the legacy global holder file seeds the empty seat of the release project its session's
    cwd belongs to. After the marker is written the legacy file is never read again (it stays on disk)."""
    if SEATS_MIGRATED.exists():
        return
    for session in session_ids(RELEASE_MANAGER_FILE):
        record = live_session(session)
        top = repo_top(Path(str(record.get("cwd") or "/")).resolve()) if record else None
        project = project_of(top) if top is not None and has_release_branches(top) else None
        if project is not None and seat_holder(project) is None:
            write_seat(project, session)
    SEATS_MIGRATED.touch()


def is_seat_file(path: str) -> bool:
    """Whether a path is the seats directory or lies inside it."""
    seats = os.path.realpath(SEATS_DIR)
    return path == seats or path.startswith(seats + os.sep)


def protected_candidates(top: Path) -> tuple[str, ...] | None:
    """The refs to read verify.json from, in order: the branch origin/HEAD points to (local, then origin's) when the
    repository has origin/HEAD, then PROTECTED_REFS; None when git cannot read origin/HEAD."""
    head = git(top, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if head.returncode not in (0, 1):
        return None
    name = head.stdout.strip()
    if head.returncode == 0 and name.startswith("refs/remotes/origin/"):
        branch = name.removeprefix("refs/remotes/origin/")
        return (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}", *PROTECTED_REFS)
    return PROTECTED_REFS


def verify_section(top: Path, ref: str) -> dict | None:
    """The `verify` section of ref's .qg/verify.json ({} when the file has none); None when ref or the file does not
    exist. Raises CannotTell when git or the JSON cannot be read."""
    exists = git(top, "rev-parse", "--verify", "-q", ref)
    if exists.returncode == 1:
        return None
    listed = git(top, "ls-tree", "--name-only", ref, ".qg/verify.json")
    if exists.returncode != 0 or listed.returncode != 0:
        raise CannotTell(f"git cannot read {ref}")
    if not listed.stdout.strip():
        return None
    shown = git(top, "show", f"{ref}:.qg/verify.json")
    if shown.returncode != 0:
        raise CannotTell(f"git cannot show {ref}:.qg/verify.json")
    try:
        data = json.loads(shown.stdout)
    except json.JSONDecodeError as error:
        raise CannotTell(f"{ref}:.qg/verify.json is not JSON") from error
    if not isinstance(data, dict):
        raise CannotTell(f"{ref}:.qg/verify.json is not an object")
    verify = data.get("verify")
    return verify if isinstance(verify, dict) else {}


@functools.lru_cache(maxsize=None)
def protected_source(top: Path) -> tuple[str | None, dict]:
    """The protected_candidates ref whose .qg/verify.json `verify` section rules the repository, and that section: the
    first that lists release_branches, else the first holding a verify.json. Every candidate is read, so moving
    origin/HEAD cannot hide another candidate's release_branches.

    (None, UNREADABLE_VERIFY) (release rules fail closed) when git or the JSON of any existing candidate cannot be read;
    (None, {}) when no candidate holds a verify.json; {} as the section when the file has none."""
    candidates = protected_candidates(top)
    if candidates is None:
        return None, UNREADABLE_VERIFY
    try:
        sections = [(ref, verify_section(top, ref)) for ref in dict.fromkeys(candidates)]
    except CannotTell:
        return None, UNREADABLE_VERIFY
    held = [(ref, verify) for ref, verify in sections if verify is not None]
    releasing = [(ref, verify) for ref, verify in held if verify.get("release_branches")]
    return (releasing or held or [(None, {})])[0]


def protected_verify(top: Path) -> dict:
    """The `verify` section of the default branch's .qg/verify.json (protected_source)."""
    return protected_source(top)[1]


def default_branch(top: Path) -> str:
    """The name of the branch protected_source reads verify.json from (`develop` for refs/heads/develop or
    refs/remotes/origin/develop); `the default branch` when it reads none."""
    ref = protected_source(top)[0]
    return ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/") if ref else "the default branch"


def has_release_branches(top: Path) -> bool:
    """Whether a repository releases through RCs: its protected verify.json lists verify.release_branches.

    True (fail closed) when git or the JSON cannot be read; False when no protected_candidates ref holds a
    verify.json."""
    return bool(protected_verify(top).get("release_branches"))


def release_projects(paths: list[str], cwd: str) -> list[Path | None]:
    """The canonical projects (project_of) of the session cwd's repository and the paths' repositories that release
    through RCs; None stands for one whose main worktree git cannot name."""
    tops = dict.fromkeys(repo_top(resolve(p, cwd).resolve()) for p in [cwd, *paths])
    return list(dict.fromkeys(project_of(top) for top in tops if top is not None and has_release_branches(top)))


def unresolved_denial(what: str) -> dict:
    """The deny decision for a holder-only action whose project the guard cannot tell, so no seat can be checked."""
    return deny(
        f"This line would {what}, but the guard cannot tell which project's release seat it needs: a directory it "
        f"changes to or passes to git holds `$`, a backtick or `~user` or does not exist yet, or a repository's main "
        f"worktree cannot be read. Run it from the project's checkout with the directories written literally."
    )


def seats_denial() -> dict:
    """The deny decision for touching the release seats, which only the guard writes."""
    return deny(
        f"Release seats are kept by the qg guard: no session writes or deletes `{SEATS_NAME}` or the legacy "
        f"`release-manager` file, or runs the operator's override `qg-release-manager`; reading them and naming them "
        f"in quoted text pass. A project's seat goes to the first session that does a release action "
        f"there while it is free, and frees when that session ends; `qg rc show` names the holder."
    )


def holds_a_seat(session: str) -> bool:
    """Whether any seat file names this session; reads no git, so sessions holding no seat pay nothing. A seats path
    that is missing or not a directory holds no seat."""
    try:
        seats = [path for path in SEATS_DIR.iterdir() if not path.name.startswith(".")]
    except (FileNotFoundError, NotADirectoryError):
        return False
    return any(session_ids(path)[:1] == [session] for path in seats)


def held_projects(paths: list[Path], session: str) -> list[Path]:
    """The release projects of the paths' repositories whose seat this session holds; raises OSError when the seats
    cannot be read and a path lies in a release project."""
    try:
        holds: bool | OSError = holds_a_seat(session)
    except OSError as error:
        holds = error
    if holds is False:
        return []
    tops = dict.fromkeys(top for top in map(repo_top, paths) if top is not None)
    projects = [project for project in dict.fromkeys(project_of(top) for top in tops if has_release_branches(top)) if project is not None]
    if isinstance(holds, OSError) and projects:
        raise holds
    return [project for project in projects if seat_holder(project) == session]


def unreadable_seats_denial(error: OSError) -> dict:
    """The deny decision for a write in a release project while the seats cannot be read."""
    return deny(f"The guard cannot tell whether this session holds a release seat: {SEATS_DIR} cannot be read ({error}).")


def names_seats(word: str) -> bool:
    """Whether a word names the release seats directory, the legacy holder file or the operator's override."""
    return SEAT_WORD.search(word) is not None


def writes_seats(command: str) -> bool:
    """Whether a Bash line may write or delete the release seats (writes_named with SEAT_WORD)."""
    return writes_named(command, SEAT_WORD)
