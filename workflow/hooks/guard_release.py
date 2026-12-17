"""The release rules of one call: seats claimed by the first release action, the holder who writes
no code, the plan an RC launched with, and every release check of a Bash line or a file write."""

import fcntl
import os
import re
import subprocess
from pathlib import Path

from guard_actions import (
    bash_release_action,
    commit_outside_releases,
    deploy_action,
    in_releases,
    is_release_file,
    on_rc_branch,
    status_paths,
    walk_landing,
)
from guard_common import (
    GIT_REMOTE_REFS,
    RC_REF,
    RC_SHOW_TIMEOUT,
    RELEASE_MANAGER_FILE,
    SEATS_DIR,
    WRITE_TOOLS,
    CannotTell,
    UnreadableRc,
    current_branch,
    deny,
    git,
    repo_top,
    resolve,
)
from guard_gate import (
    branch_nudge,
    mark_landings,
    merge_gate,
    only_aborts_a_merge,
    rc_landing_exempt,
    rc_write_checkouts,
    stopped_rc_merge,
    with_context,
    with_way_out,
)
from guard_limits import orca_launch, starts_claude_session
from guard_rc import landing_branch, open_rc_branch, propose_command, rc_fronts
from guard_seats import (
    default_branch,
    has_release_branches,
    held_projects,
    is_seat_file,
    migrate_legacy,
    project_of,
    release_projects,
    seat_holder,
    seats_denial,
    session_alive,
    unreadable_seats_denial,
    unresolved_denial,
    write_seat,
    writes_seats,
)
from guard_shell import (
    code_text,
    command_paths,
    executed_commands,
    git_subcommand,
    open_rc_line,
    visited_directories,
)

SEATS_LOCK = SEATS_DIR / ".lock"
RC_HEAD_WRITE = re.compile(r"\bgit\b.*\b(push|commit|reset|merge|cherry-pick|rebase|revert|am|pull)\b(?!-)", re.S)
GRILL_LINE = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?Grill(?::\*\*|\*\*:|:)[ \t]*`?([^\s`]+)", re.M)
CODE_LANDING_GIT = {"cherry-pick", "revert", "am", "apply"}


def session_branch(project: Path, here: Path | None) -> str:
    """The branch of the checkout at here when it belongs to project and is neither its default branch nor an `rc/`
    branch, else the `<branch>` placeholder; input the project and the session's directory, output the branch name to
    propose."""
    top = repo_top(here) if here is not None else None
    branch = current_branch(top) if top is not None and project_of(top) == project else None
    return branch if branch and branch != default_branch(project) and not RC_REF.search(branch) else "<branch>"


def instead(project: Path, here: Path | None = None) -> str:
    """What a session that does not hold the seat does instead: merge its branch into where work lands (landing_rule,
    with the branch of the session's checkout, here)."""
    return (
        f"Instead: work on your own branch and check it with `qg lite`, then "
        f"{landing_rule(project, session_branch(project, here))}. `qg rc show` and `qg rc review` read the RC. The "
        f"seat holder runs the other `qg rc` commands, verifies with QA, cuts `rc/` branches and deploys."
    )


def landing_rule(project: Path, branch: str) -> str:
    """How branch reaches the branch work lands on (landing_branch): on the open RC's `rc/vNNN` any branch merges and
    the guard records it; on a legacy default branch it is registered first with propose_command."""
    target = landing_branch(project)
    if RC_REF.search(target):
        return f"merge it into {target}: any branch lands there, and the guard records the landing for the seat holder"
    return (f"register it with {propose_command(branch)}, then merge it into {target} (the guard lets a registered "
            f"branch in), and the seat holder accepts it with `qg rc add --from-inbox N`")


def release_denial(what: str, session: str, project: Path, holder: str, here: Path | None = None) -> dict:
    """The deny decision for a holder-only action while another live session holds the project's release seat."""
    return deny(
        f"Only the session holding the release seat of {project} may {what} (the project releases through RCs; its "
        f"`.qg/verify.json` has `release_branches`). The seat is held by session {holder}, which is still running; "
        f"this session ({session}) is not it. The seat frees when that session ends, and the next session that does a "
        f"release action in {project} takes it. {instead(project, here)}"
    )


def take_seats(projects: list[Path | None], what: str, session: str, here: Path | None = None) -> dict | None:
    """Check, and claim where free, the release seat of every project a holder-only action touches.

    None when this session already holds them all; a PreToolUse context naming the seats it just took when the others
    were empty or held by a gone session; a deny when another live session holds one or a project is unknown. All
    seats are checked before any is written, under an exclusive lock on the seats directory. here, the session's
    directory, names the branch in the denial's propose command."""
    if None in projects:
        return unresolved_denial(what)
    if not projects:
        return None
    try:
        SEATS_DIR.mkdir(parents=True, exist_ok=True)
        with open(SEATS_LOCK, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            migrate_legacy()
            free = []
            for project in projects:
                holder = seat_holder(project)
                if holder == session:
                    continue
                if holder is not None and session_alive(holder):
                    return release_denial(what, session, project, holder, here)
                free.append(project)
            for project in free:
                write_seat(project, session)
    except OSError as error:
        return deny(f"This line would {what}, but the release seats in {SEATS_DIR} cannot be read or written: {error}.")
    if not free:
        return None
    lines = " ".join(f"this session now holds the release seat of {project}" for project in free)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": lines}}


def bash_code_action(command: str, cwd: Path) -> str | None:
    """What a Bash line run in cwd does that writes or lands code: launching a worker, cherry-pick/revert/am/apply, or
    a commit that lands paths outside releases/ or whose landing the guard cannot read; else None."""
    judged = False
    for words in executed_commands(command):
        if words[:2] == ["qg", "worker"] or starts_claude_session(words) or orca_launch(words):
            return "launch a worker that writes code"
        sub = git_subcommand(words) if Path(words[0]).name == "git" else None
        if sub and sub[0] in CODE_LANDING_GIT:
            return f"run `git {sub[0]}`"
        if sub and sub[0] == "commit" and not judged:
            judged = True
            reason = commit_outside_releases(command, cwd)
            if reason:
                return reason
    return None


def holder_code_denial(project: Path, what: str) -> dict:
    """The deny decision for the seat holder writing code in its own project; in a project whose open RC was cut at
    open (open_rc_branch) it names that branch as where merges go and the fast-forward to the READY sha."""
    rc = open_rc_branch(project)
    default = default_branch(project)
    merges = (
        f"merges into {rc}, the fast-forward of {default} to the READY sha" if rc else f"merges into {default} and `rc/`"
    )
    return deny(
        f"This session holds the release seat of {project}, and the holder writes no code there, neither itself nor "
        f"through its subagents or workers: this would {what}. Code goes by handoff to the project's own session, a "
        f"session that does not hold the seat, and enters the RC through `qg rc propose` or `qg rc add`; stop any "
        f"agent of yours already writing it. Hand off with `qg rc handoff ITEM`, which sends the brief to "
        f"the item's live project session or launches one in the repo and records it, or through the operator; "
        f"launching a worker or an agent of your own by hand is denied. This is the release procedure, not a choice "
        f"to offer the operator. The holder writes only under `releases/` and runs `qg rc`, qg, {merges}, and the "
        f"deploy. If this session took the seat by "
        f"accident (a bare `git push` or `qg verify` with QA claims a free seat), the operator frees it with "
        f"`qg-release-manager --clear --repo {project}`."
    )


def check_holder_write(path: Path, session: str) -> dict | None:
    """Deny the seat holder (its subagents included) a file write outside releases/ in a project whose seat it holds."""
    top = repo_top(path)
    if top is None or path.relative_to(top).parts[:1] == ("releases",):
        return None
    try:
        held = held_projects([path], session)
    except OSError as error:
        return unreadable_seats_denial(error)
    return holder_code_denial(held[0], f"edit {path}") if held else None


def launched_rc(top: Path) -> tuple[Path, dict] | None:
    """(project, front matter of its current RC) when top is a checkout of a release project whose current RC was
    launched (its status left `open`); None otherwise and when the RC cannot be read (rc_fronts)."""
    if not has_release_branches(top):
        return None
    project = project_of(top)
    if project is None:
        return None
    try:
        front = rc_fronts(project)[0]
    except UnreadableRc:
        return None
    return None if front.get("status") in (None, "open") else (project, front)


def launch_time(project: Path, front: dict) -> str | None:
    """The committer time (ISO) of the first `rc vNNN: launch` commit of an RC's file on its branch (else the default
    branch) of a release project; None when git finds none."""
    name, branch = front.get("rc"), front.get("branch")
    ref = f"refs/heads/{branch}" if isinstance(branch, str) else ""
    if not ref or git(project, "rev-parse", "--verify", "-q", ref).returncode != 0:
        ref = f"refs/heads/{default_branch(project)}"
    found = git(project, "log", "--format=%cI", "--fixed-strings", f"--grep=rc {name}: launch", ref, "--",
                f"releases/rc-{name}.md")
    times = found.stdout.split() if found.returncode == 0 else []
    return times[-1] if times else None


def grill_evidence(top: Path, text: str, since: str | None) -> str | None:
    """Why a plan's text does not carry the operator's word: no `Grill: <doc>` line, or `qg grill` finds none of the
    docs those lines name finished by the operator (a Finish on its page) after since; None when it finds one."""
    cited = GRILL_LINE.findall(text)
    if not cited:
        return "it has no `Grill: <doc>` line"
    if since is None:
        return "git shows no launch commit of the RC, so no grill can be dated after it"
    said = []
    for doc in cited:
        try:
            shown = subprocess.run(
                ["qg", "grill", "--repo", str(top), "--after", since, "--", doc],
                capture_output=True, text=True, timeout=RC_SHOW_TIMEOUT, check=False, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return f"`qg grill` did not run ({error})"
        if shown.returncode == 0 and shown.stdout.startswith(f"{doc}: grill finished at "):
            return None
        lines = (shown.stderr.strip() or shown.stdout.strip()).splitlines()
        said.append(lines[-1].removeprefix("qg: ") if lines else f"`qg grill {doc}` failed")
    return "; ".join(said)


def plan_rewrite_refusal(top: Path, rel: str, texts: list[str]) -> str | None:
    """Why a write or commit may not make rel (repo-relative in checkout top) each of texts: rel is the plan of an
    item of the release project's current RC, that RC was launched, and a text lacks a `Grill:` line naming a grill
    the operator finished after the launch (grill_evidence); None when it may."""
    found = launched_rc(top)
    if found is None:
        return None
    project, front = found
    plans = {item.get("plan") for item in front.get("items") or [] if isinstance(item, dict)}
    if rel not in plans:
        return None
    since = launch_time(project, front)
    for text in texts:
        why = grill_evidence(top, text, since)
        if why is not None:
            return (
                f"RC {front.get('rc')} was launched ({front.get('status')}): the plan of one of its items, {rel}, "
                f"changes only on the operator's word, a grill finished after the launch ({since}), and {why}. Run "
                "/grill-with-ui on this change, press Finish on its page, and put `Grill: <its doc>` in the plan."
            )
    return None


def edited_text(path: Path, tool: str, tool_input: dict) -> str:
    """The text a Write, Edit or MultiEdit call leaves in path (Edit and MultiEdit applied to its current text)."""
    if tool == "Write":
        return str(tool_input.get("content") or "")
    text = path.read_text() if path.is_file() else ""
    edits = tool_input.get("edits") if tool == "MultiEdit" else [tool_input]
    for edit in edits or []:
        old, new = str(edit.get("old_string") or ""), str(edit.get("new_string") or "")
        text = text.replace(old, new) if edit.get("replace_all") else text.replace(old, new, 1)
    return text


def plan_write_refusal(target: Path, tool: str, tool_input: dict) -> str | None:
    """plan_rewrite_refusal for a Write, Edit or MultiEdit of target, a markdown file under releases/ of a
    checkout; None for any other file."""
    top = repo_top(target)
    if top is None or tool == "NotebookEdit" or target.suffix != ".md":
        return None
    rel = str(target.relative_to(top))
    return plan_rewrite_refusal(top, rel, [edited_text(target, tool, tool_input)]) if in_releases(rel) else None


def plan_commit_refusal(command: str, cwd: Path) -> str | None:
    """plan_rewrite_refusal for a Bash line that commits: in each checkout its git commands run in (walk_landing,
    wherever the session's cwd is), each item plan the line lands, else, when the guard cannot read the line, each
    changed path of the checkouts it visits that belong to a launched RC; judged on its working tree text and its staged text. None when the line
    commits nothing. The staged text counts when the index differs from HEAD for it."""
    if not any((git_subcommand(w) or [""])[0] == "commit" for w in executed_commands(command)):
        return None
    try:
        landing = walk_landing(command, cwd)
        checked = [(top, set(landing.landed)) for top in landing.tops | set(landing.index)]
    except CannotTell:
        visited = visited_directories(command, str(cwd)) or [cwd]
        tops = {top for top in map(repo_top, [cwd, *visited]) if top is not None and launched_rc(top)}
        try:
            checked = [(top, status_paths(top, [], tracked=False)) for top in tops]
        except CannotTell as error:
            return f"commit, and the guard cannot tell what it lands to check a launched RC's plans: {error}"
    for top, landed in checked:
        for rel in sorted(path for path in landed if in_releases(path) and path.endswith(".md")):
            texts = [(top / rel).read_text() if (top / rel).is_file() else ""]
            if git(top, "diff", "--cached", "--quiet", "--", rel).returncode == 1:
                staged = git(top, "show", f":{rel}")
                texts += [staged.stdout if staged.returncode == 0 else ""]
            refused = plan_rewrite_refusal(top, rel, texts)
            if refused:
                return refused
    return None


def check_release_bash(command: str, cwd: str, session: str, tool_use_id: str = "") -> dict | None:
    """Deny every session a commit of a launched RC's item plan without the operator's grill (plan_commit_refusal),
    reserve holder-only Bash lines to the session holding each touched project's release seat (claiming free
    seats), deny the holder a line that writes or lands code in its own project, deny every session a line that puts
    code on a release project's protected branch outside the RC (merge_gate), and join the branch_nudge to the
    answer; marks the registered landings it lets through for record_landings when the call has a tool_use_id. A line
    whose `rc/` writes are all rc_landing_exempt needs no seat for them."""
    rewritten = plan_commit_refusal(command, Path(cwd).resolve())
    if rewritten:
        return deny(rewritten)
    exempt = rc_landing_exempt(command, Path(cwd).resolve())
    what = bash_release_action(command, cwd, exempt)
    visited = visited_directories(command, cwd)
    repos = [top for top in (repo_top(d) for d in visited or []) if top is not None]
    named = [resolve(p, cwd).resolve() for p in [cwd, *command_paths(command, cwd)]] + list(visited or [])
    try:
        held = held_projects(named, session)
    except OSError as error:
        return unreadable_seats_denial(error)
    code = bash_code_action(command, Path(cwd).resolve()) if held else None
    if code:
        return holder_code_denial(held[0], code)
    rc_head = not exempt and not open_rc_line(command) and RC_HEAD_WRITE.search(code_text(command))
    rc_head = rc_head and not only_aborts_a_merge(command)
    stopped = None
    if not what and rc_head and any(on_rc_branch(d) for d in rc_write_checkouts(command, Path(cwd), repos)):
        what = "push, commit to, reset, merge into or rebase an `rc/` branch"
        stopped = stopped_rc_merge([Path(cwd), *repos])
    if not what:
        what = deploy_action(command, [top for top in map(repo_top, named) if top is not None])
    decision = None
    if what:
        projects = release_projects([*command_paths(command, cwd), *map(str, visited or [])], cwd)
        unresolved = visited is None and not projects
        decision = unresolved_denial(what) if unresolved else take_seats(projects, what, session, Path(cwd).resolve())
        decision = with_way_out(decision, stopped)
    gated = not open_rc_line(command)
    if not gated or (decision and "permissionDecision" in decision["hookSpecificOutput"]):
        return decision
    gate, landings = merge_gate(command, Path(cwd).resolve(), session)
    if gate:
        return gate
    if landings and tool_use_id:
        mark_landings(tool_use_id, landings)
    return with_context(decision, branch_nudge(command, Path(cwd).resolve(), session))


def check_release(tool: str, tool_input: dict, cwd: str, session: str, tool_use_id: str = "") -> dict | None:
    """Reserve holder-only actions to the session holding each touched project's release seat (claiming free seats),
    the seats themselves to the guard, keep every session from rewriting a launched RC's item plan without the
    operator's grill (plan_write_refusal), and keep the holder from writing code in its own project."""
    if tool in WRITE_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        target = os.path.realpath(resolve(path, cwd))
        if target == os.path.realpath(RELEASE_MANAGER_FILE) or is_seat_file(target):
            return seats_denial()
        if is_release_file(str(resolve(path, cwd))) or is_release_file(target):
            return take_seats(release_projects([path], cwd), "edit `releases/rc-v*.md`", session, Path(cwd).resolve())
        rewritten = plan_write_refusal(Path(target), tool, tool_input)
        if rewritten:
            return deny(rewritten)
        if GIT_REMOTE_REFS.search(target) or GIT_REMOTE_REFS.search(str(resolve(path, cwd))):
            return take_seats(release_projects([path], cwd), "move `origin/HEAD`", session, Path(cwd).resolve())
        return check_holder_write(Path(target), session)
    if tool != "Bash":
        return None
    command = str(tool_input.get("command", ""))
    if writes_seats(command):
        return seats_denial()
    return check_release_bash(command, cwd, session, tool_use_id)
