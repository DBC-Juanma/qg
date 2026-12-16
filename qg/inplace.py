"""In-place runs: a run works directly on the clean worktree it was asked to verify."""

import fcntl
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import IO

from qg import paths, proc
from qg.util import die

CHANGED = "the worktree changed during the verification"
LOCK_NAME = "qg-inplace.lock"
LOCK_POLL_SECONDS = 1.0
_HELD: dict[str, IO[str]] = {}


class TreeChanged(Exception):
    """The worktree's HEAD or files moved while the run was working on it."""


@dataclass
class Record:
    """What an in-place run did to a worktree, kept in the run's directory for its teardown."""

    worktree: str
    sha: str
    linked: list[str] = field(default_factory=list)
    moved: dict[str, str] = field(default_factory=dict)


def _git(path: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Runs `git <args>` in `path` with hooks off."""
    return proc.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(path), *args])


def toplevel(path: str) -> str | None:
    """Returns the real top directory of the worktree or checkout containing `path`, or None."""
    done = _git(path, "rev-parse", "--show-toplevel")
    return os.path.realpath(done.stdout.strip()) if done.returncode == 0 else None


def in_place_worktree(path: str) -> str:
    """Returns the linked worktree containing `path`, the only kind a run works on in place, or
    "" for a primary checkout or a path outside git: those runs get their own detached worktree."""
    done = _git(path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    if done.returncode != 0:
        return ""
    git_dir, common_dir = done.stdout.splitlines()
    if os.path.realpath(git_dir) == os.path.realpath(common_dir):
        return ""
    return toplevel(path) or ""


def head(worktree: str) -> str:
    """Returns the commit the worktree's HEAD sits on."""
    return _git(worktree, "rev-parse", "HEAD").stdout.strip()


def dirty(worktree: str) -> list[str]:
    """Returns the tracked changes and the untracked files outside gitignored paths."""
    done = _git(worktree, "status", "--porcelain", "--untracked-files=all")
    return [line for line in done.stdout.splitlines() if line]


def refusal(worktree: str, sha: str) -> str | None:
    """Returns why `qg verify` must refuse `worktree`, or None when it may be queued.

    A worktree at the requested commit with uncommitted changes is refused. A worktree whose
    HEAD is another commit is verified in a detached worktree, like a `--ref`.
    """
    if head(worktree) != sha:
        return None
    changes = dirty(worktree)
    if not changes:
        return None
    shown = "; ".join(changes[:5]) + ("; ..." if len(changes) > 5 else "")
    return (
        f"{worktree} has uncommitted changes ({shown}): commit or stash first; "
        "qg verifies a commit and works in place on a clean worktree"
    )


def eligible(worktree: str, sha: str) -> bool:
    """Tells whether a run may work in place on `worktree`: HEAD is `sha` and the tree clean."""
    return bool(worktree) and head(worktree) == sha and not dirty(worktree)


def lock_path(worktree: str) -> Path:
    """Returns the lockfile of `worktree`, in its own git directory."""
    git_dir = _git(worktree, "rev-parse", "--path-format=absolute", "--git-dir").stdout.strip()
    return Path(git_dir) / LOCK_NAME


def acquire(run_id: str, worktree: str) -> None:
    """Takes the worktree's lock for the run, waiting while another run holds it."""
    handle = lock_path(worktree).open("a")
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(LOCK_POLL_SECONDS)
    _HELD[run_id] = handle


def release(run_id: str) -> None:
    """Gives the worktree's lock back; a no-op for a run that holds none."""
    handle = _HELD.pop(run_id, None)
    if handle is not None:
        handle.close()


def record_file(run_id: str) -> Path:
    """Returns the path of the run's in-place record."""
    return paths.run_dir(run_id) / "inplace.json"


def save(run_id: str, record: Record) -> None:
    """Writes the run's in-place record."""
    record_file(run_id).write_text(json.dumps(asdict(record), indent=2) + "\n")


def load(run_id: str) -> Record | None:
    """Returns the run's in-place record, read by the fields Record has, or None for a run on its
    own detached worktree."""
    file = record_file(run_id)
    if not file.exists():
        return None
    known = {entry.name for entry in fields(Record)}
    return Record(**{k: v for k, v in json.loads(file.read_text()).items() if k in known})


def _own_file(run_id: str) -> Path:
    """Returns the file listing the paths the run itself writes in the worktree, one per line."""
    return paths.run_dir(run_id) / "inplace-own"


def own(run_id: str, target: Path) -> None:
    """Records `target`, a file in the worktree the run is about to write itself, for the run's
    teardown; a no-op for a run on its own detached worktree."""
    if record_file(run_id).exists():
        with _own_file(run_id).open("a") as handle:
            handle.write(f"{target}\n")


def _remove_own(run_id: str) -> None:
    """Removes the files recorded by `own` and the list itself, so a later call removes nothing."""
    listed = _own_file(run_id)
    if not listed.exists():
        return
    for line in listed.read_text().splitlines():
        Path(line).unlink(missing_ok=True)
    listed.unlink()


def _set_aside(record: Record, run_id: str, target: Path, relative: str) -> None:
    """Moves `target` to the run's aside directory under `relative` and records the move."""
    aside = paths.run_dir(run_id) / "aside" / relative
    aside.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(target, aside)
    record.moved[str(target)] = str(aside)
    save(run_id, record)


def _put_back(record: Record, run_id: str, target: Path) -> None:
    """Moves `target` back from the run's aside directory and drops the move from the record."""
    shutil.move(record.moved[str(target)], target)
    del record.moved[str(target)]
    save(run_id, record)


def _ignore_refusal(worktree: str, relative: str) -> str | None:
    """Returns why the directory `relative` may not be linked into `worktree`, None when ignored."""
    done = _git(worktree, "check-ignore", "-q", f"{relative}/")
    if done.returncode == 0:
        return None
    if done.returncode == 1:
        return f"{relative} is not gitignored: qg cannot work in place on {worktree}"
    return (
        f"git check-ignore {relative}/ exited {done.returncode} in {worktree}: "
        f"{done.stderr.strip()}"
    )


def link_node_modules(record: Record, run_id: str, package_dir: Path, cached: Path) -> None:
    """Hard-links the cached node_modules into the worktree, moving the user's own aside.

    The path must be gitignored, or the tree would read as changed. The user's own entry, a
    symlink included, is moved aside before that check and put back when the check refuses.
    """
    target = package_dir / "node_modules"
    relative = os.path.relpath(target, record.worktree)
    own = target.exists() or target.is_symlink()
    if own:
        _set_aside(record, run_id, target, relative)
    refusal = _ignore_refusal(record.worktree, relative)
    if refusal is not None:
        if own:
            _put_back(record, run_id, target)
        die(refusal)
    done = proc.run(["cp", "-al", str(cached), str(target)], timeout=600)
    if done.returncode != 0:
        die(f"linking node_modules of {package_dir}: {done.stderr.strip()}")
    record.linked.append(str(target))
    save(run_id, record)


def _tracked_changes(worktree: str) -> list[str]:
    """Returns the changes to tracked files; untracked files are left out."""
    done = _git(worktree, "status", "--porcelain", "--untracked-files=no")
    return [line for line in done.stdout.splitlines() if line]


def verify_unchanged(run_id: str) -> None:
    """Raises TreeChanged when the worktree's HEAD moved or its tracked files changed during the
    run. Untracked files, such as a stage's test-results, leave the verified commit as it was."""
    record = load(run_id)
    if record is not None and (
        head(record.worktree) != record.sha or _tracked_changes(record.worktree)
    ):
        raise TreeChanged(CHANGED)


def cleanup(run_id: str) -> bool:
    """Removes what the run recorded as its own in the worktree (the node_modules it linked, the
    files given to `own`) and restores what it moved; True when done.

    Any other file is left, whoever wrote it and whenever: the run cannot tell its stages' files
    from the user's. The worktree itself is never removed.
    """
    record = load(run_id)
    if record is None:
        return True
    for link in record.linked:
        shutil.rmtree(link, ignore_errors=True)
    left = [link for link in record.linked if Path(link).exists()]
    for original, aside in record.moved.items():
        if os.path.lexists(aside) and not os.path.lexists(original):
            shutil.move(aside, original)
    _remove_own(run_id)
    if not left:
        record.linked, record.moved = [], {}
        save(run_id, record)
    release(run_id)
    return not left
