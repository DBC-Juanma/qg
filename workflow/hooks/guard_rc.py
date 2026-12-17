"""The open RC as git and the inbox hold it: its branch and front matter, the landing branch,
registered branches, READY shas and the inbox records."""

import fcntl
import functools
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from guard_common import RC_SHOW_TIMEOUT, STATE_ROOT, UnreadableRc, git
from guard_seats import default_branch

RC_BRANCH = re.compile(r"rc/v\d+")
RC_NUMBERED = re.compile(r"rc/v(\d+)")
CUT_AT_OPEN = re.compile(r"^cut_at_open: true$", re.M)
OPEN_ITEM_STATUSES = ("in", "merged")
MAX_ORIGIN_DEPTH = 3


def canonical_repo(directory: str, depth: int = 0) -> str:
    """The canonical repository path qg keys its RC inbox by (qg.git.canonical_repo): the real path above the common
    git dir, followed through a local-path `origin` up to MAX_ORIGIN_DEPTH clones; raises UnreadableRc outside git."""
    common = git(Path(directory), "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode != 0:
        raise UnreadableRc(f"{directory} is not inside a git repository")
    own = os.path.dirname(os.path.realpath(common.stdout.strip()))
    origin = git(Path(own), "config", "--get", "remote.origin.url").stdout.strip()
    local = origin.removeprefix("file://") if origin.startswith(("/", "file://")) else ""
    if local and depth < MAX_ORIGIN_DEPTH and os.path.isdir(local):
        if git(Path(local), "rev-parse", "--git-dir").returncode == 0:
            return canonical_repo(local, depth + 1)
    return own


def inbox_path(project: Path) -> Path:
    """A project's RC inbox, STATE_ROOT/rc-inbox/<repo_key>.jsonl as qg names it (qg.rc.inbox_file)."""
    repo = canonical_repo(str(project))
    return STATE_ROOT / "rc-inbox" / f"{Path(repo).name}-{hashlib.sha1(repo.encode()).hexdigest()[:8]}.jsonl"


def inbox_lines(project: Path) -> list[dict | None]:
    """Every line of a project's RC inbox, None for a line that is not a JSON object; [] when there is none."""
    try:
        text = inbox_path(project).read_text()
    except FileNotFoundError:
        return []
    lines = []
    for line in text.splitlines():
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            parsed = None
        lines.append(parsed if isinstance(parsed, dict) else None)
    return lines


def pending_entries(lines: list[dict | None]) -> dict[int, dict]:
    """The pending entries of inbox lines by number (N counts every line from 1): lines with a title that no later
    `{"drop": N}` line took; drop lines and `merged` records are not entries."""
    dropped = {line["drop"] for line in lines if line and "drop" in line}
    return {n: line for n, line in enumerate(lines, start=1) if line and "title" in line and n not in dropped}


def append_inbox(project: Path, record: dict) -> None:
    """Append one record to a project's RC inbox under the exclusive lock qg's rc._append takes."""
    path = inbox_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        os.write(handle, (json.dumps(record) + "\n").encode())
    finally:
        os.close(handle)


def marked(text: str) -> bool:
    """Whether an RC file's text opens with front matter that carries `cut_at_open: true` (an RC cut at open)."""
    if not text.startswith("---\n"):
        return False
    end = text.find("\n---\n", 3)
    return end != -1 and CUT_AT_OPEN.search(text[:end]) is not None


def open_rc_branch(project: Path) -> str | None:
    """The `rc/vNNN` a release project's open RC is read from, as qg's rc.open_ref picks it: the highest-numbered
    local `rc/vNNN` whose tip contains the default branch's local tip and whose releases/rc-vNNN.md there is marked;
    None when there is none (a legacy RC, read from the default branch) or git cannot read the default tip."""
    tip = git(project, "rev-parse", "--verify", "-q", f"refs/heads/{default_branch(project)}^{{commit}}")
    if tip.returncode != 0:
        return None
    listed = git(project, "for-each-ref", "--format=%(refname:short)", "refs/heads/rc/").stdout.split()
    numbered = sorted((int(m.group(1)), name) for name in listed if (m := RC_NUMBERED.fullmatch(name)))
    for number, name in reversed(numbered):
        ref = f"refs/heads/{name}"
        if git(project, "merge-base", "--is-ancestor", tip.stdout.strip(), ref).returncode != 0:
            continue
        shown = git(project, "show", f"{ref}:releases/rc-v{number:03d}.md")
        if shown.returncode == 0 and marked(shown.stdout):
            return name
    return None


def landing_branch(project: Path) -> str:
    """The branch registered work lands on in a release project: its open RC's branch (open_rc_branch), else the
    default branch."""
    return open_rc_branch(project) or default_branch(project)


@functools.cache
def rc_fronts(project: Path) -> tuple[dict, ...]:
    """The front matter of every RC of a release project that is not finished (the current one and the next), read
    with `qg rc show --open-at <ref> --repo <project>` from the local tip of its open RC's branch (open_rc_branch),
    else of its default branch, so the branch the primary checkout has checked out does not matter. Raises
    UnreadableRc when qg cannot run or exits non-zero (no open RC, an old-format one), prints no RC front matter, or
    reads the default branch and finds an RC cut at open there (its rc/vNNN is gone or lacks the default tip)."""
    branch = open_rc_branch(project)
    ref = f"refs/heads/{branch or default_branch(project)}"
    try:
        shown = subprocess.run(
            ["qg", "rc", "show", "--open-at", ref, "--repo", str(project)],
            capture_output=True, text=True, timeout=RC_SHOW_TIMEOUT, check=False, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise UnreadableRc(f"`qg rc show --open-at` did not run ({error})") from error
    if shown.returncode != 0:
        said = (shown.stderr.strip() or shown.stdout.strip()).splitlines()
        raise UnreadableRc(said[-1] if said else f"`qg rc show --open-at` exited {shown.returncode}")
    try:
        fronts = json.loads(shown.stdout)
    except json.JSONDecodeError as error:
        raise UnreadableRc(f"`qg rc show --open-at` printed no JSON ({error})") from error
    if not isinstance(fronts, list) or not fronts or not all(isinstance(f, dict) for f in fronts):
        raise UnreadableRc("`qg rc show --open-at` printed no RC front matter")
    items = [f.get("items") for f in fronts]
    if not all(isinstance(i, list) and all(isinstance(item, dict) for item in i) for i in items):
        raise UnreadableRc("`qg rc show --open-at` printed no RC items")
    if branch is None and any(f.get("cut_at_open") is True for f in fronts):
        marked_rc = next(f.get("rc") for f in fronts if f.get("cut_at_open") is True)
        raise UnreadableRc(f"RC {marked_rc} was cut at open, and no local rc/vNNN holding it contains {ref}'s tip")
    return tuple(fronts)


def branches_of(record: dict) -> list[str]:
    """The branches an RC item or inbox entry names in `branch`: one string or a list of strings; anything else
    names none."""
    branch = record.get("branch")
    if isinstance(branch, str):
        return [branch]
    if isinstance(branch, list):
        return [name for name in branch if isinstance(name, str)]
    return []


def entry_registrations(project: Path) -> dict[str, tuple[str, int]]:
    """The branches of a project's pending inbox entries, each with ("entry", its number)."""
    return {
        name: ("entry", number)
        for number, line in pending_entries(inbox_lines(project)).items()
        for name in branches_of(line)
    }


def closed_rc_refusal(project: Path, name: str) -> str | None:
    """Why branch `name` may not land on the open RC's branch: once the RC was launched (its status left `open`) only
    the branch of an item that fixes one of its runs (`fix_of`) or is a hotfix (`hotfix`), or a blocking row's
    `fix_branch`, lands; None when it may. Raises UnreadableRc when the RC cannot be read (rc_fronts)."""
    front = rc_fronts(project)[0]
    status = front.get("status")
    if status in (None, "open"):
        return None
    allowed = {
        branch
        for item in front.get("items") or []
        if isinstance(item, dict) and (item.get("fix_of") or item.get("hotfix"))
        for branch in branches_of(item)
    }
    allowed |= {row.get("fix_branch") for row in front.get("blocking") or [] if isinstance(row, dict)}
    if name in allowed:
        return None
    return (
        f"RC {front.get('rc')} is closed ({status}): since its launch it takes only fixes of its runs and hotfixes. "
        f"If `{name}` is one, register it first: `qg rc add TITLE --no-qa WHY --branch {name} --fix-of RUN` or "
        f"`--hotfix WHY`, or name it as a blocking row's fix: `qg rc set --blocking N fix_branch {name}`. New work "
        "goes to the inbox (`qg rc propose`) and merges once the next RC opens."
    )


def registered_branches(project: Path) -> dict[str, tuple[str, int]]:
    """The registered branches of a release project, each with what registers it: ("item", id) for every branch in
    the `branch` (one or a list) of an open (in or merged) item of any RC that is not finished (rc_fronts: the
    current one and the next), ("entry", N) for a pending inbox entry's. Raises UnreadableRc when the RCs cannot be
    read (rc_fronts)."""
    items = {
        name: ("item", item["id"])
        for front in rc_fronts(project)
        for item in front["items"]
        if item.get("status") in OPEN_ITEM_STATUSES
        for name in branches_of(item)
    }
    return entry_registrations(project) | items


def ready_shas(project: Path) -> set[str]:
    """The full READY sha of every marked RC of a release project whose status is `ready`: the sha of its last
    `runs` row, resolved with git. Raises UnreadableRc when the RCs cannot be read."""
    found = set()
    for front in rc_fronts(project):
        runs = front.get("runs") or []
        sha = runs[-1].get("sha") if runs and isinstance(runs[-1], dict) else None
        if front.get("cut_at_open") is not True or front.get("status") != "ready" or not isinstance(sha, str):
            continue
        if not re.fullmatch(r"[0-9a-f]{4,40}", sha):
            continue
        resolved = git(project, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
        if resolved.returncode == 0:
            found.add(resolved.stdout.strip())
    return found


def rc_branches(project: Path) -> set[str]:
    """The `rc/vNNN` branches the RCs of a release project that are not finished name (rc_fronts). Raises
    UnreadableRc when the RCs cannot be read."""
    named = (front.get("branch") for front in rc_fronts(project))
    return {name for name in named if isinstance(name, str) and RC_BRANCH.fullmatch(name)}


def propose_command(branch: str) -> str:
    """The exact command that registers branch."""
    return f"`qg rc propose TITLE --phase PRD:PHASE --plan PATH --branch {branch}` (or `--no-qa REASON` for the phase)"


def uncut_rc(project: Path) -> tuple[str, str] | None:
    """The (vNNN, rc/vNNN) of a release project's open RC opened before the RC-branch model: no open_rc_branch, and
    the current RC read from the default branch (rc_fronts) is `open` without `cut_at_open`; None otherwise and when
    the RCs cannot be read."""
    if open_rc_branch(project) is not None:
        return None
    try:
        current = rc_fronts(project)[0]
    except UnreadableRc:
        return None
    name = current.get("rc")
    if current.get("status") != "open" or current.get("cut_at_open") is True or not isinstance(name, str):
        return None
    branch = current.get("branch")
    return name, branch if isinstance(branch, str) and RC_BRANCH.fullmatch(branch) else f"rc/{name}"
