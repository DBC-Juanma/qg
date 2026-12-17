"""What the seat holder is told: the holder line on each prompt, the seat loop's next step and the
Stop gate that keeps the loop going."""

import json
import re
import subprocess
import time
from pathlib import Path

from guard_common import (
    PLAIN_BRANCH,
    RC_REF,
    RC_SHOW_TIMEOUT,
    STATE_ROOT,
    UnreadableRc,
    git,
    load_state,
    repo_top,
    safe_name,
    save_state,
)
from guard_rc import (
    branches_of,
    canonical_repo,
    entry_registrations,
    inbox_lines,
    landing_branch,
    pending_entries,
    rc_fronts,
    registered_branches,
)
from guard_seats import default_branch, has_release_branches, holds_a_seat, project_of, seat_holder

LOOP_QUESTION = re.compile(
    r"(?<!\w)(?:si quieres|¿quieres que|quieres que|te parece|want me to|shall i|should i|do you want|do you approve|"
    r"let me know if)(?!\w)"
    r"|¿\s*(?:doy|lanzo|relanzo|sigo|hago|paro|paras|cierro|aplico|reinicio|arranco|fusiono|empiezo|continúo|lo hago)"
    r"(?!\w)",
    re.IGNORECASE,
)
WAITING = re.compile(r"(?<!\w)(?:waiting (?:on|for) (?:you|your)|need your|necesito tu|depende de ti)(?!\w)", re.IGNORECASE)
BRIEF_PROMPT = "Your brief: "
PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
STOP_REASON = (
    "qg seat loop: the next step is {}. If your question was about that step, the loop decides it: do it, without "
    "asking. If it was about anything else (another action, an operator-only ask such as consents, passwords, which "
    "RC is the one), end the turn again unchanged: the second stop passes."
)
WORKER_STOP_REASON = (
    "qg worker: a session on a brief never stops for approval. If your question was about a step the card or your "
    "brief already orders (starting a stopped check again, qg lite, qg review, the merge Done asks for), do it now, without "
    "asking. If it was a product call nobody has made or an operator-only ask (consents, passwords, anything sent in "
    "his name), end the turn again unchanged: the second stop passes."
)
HOLDER_STOP_REASON = (
    "qg seat: you hold a release seat. A loop step (a stopped check or a dead worker started again, a merge after a "
    "clean review) is yours: do it. An ask that carries your recommendation is decided by the recommendation: take "
    "it, go on, and name it in your next message so the operator can reverse it. Only consents, passwords, secrets "
    "and anything sent or paid in his name keep waiting: if that is all you asked, end the turn again unchanged: the "
    "second stop passes."
)
HOLDER_LINES_DIR = STATE_ROOT / "holder-lines"
RUNS_DIR = STATE_ROOT / "runs"
RUN_FINISHED = ("passed", "failed", "cancelled", "interrupted", "superseded", "error")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
QUOTED_LIMIT = 60


def git_text(directory: Path, *args: str) -> str:
    """The stdout of a git command that must succeed; raises RuntimeError with git's message when it fails."""
    done = git(directory, *args)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {directory}: {done.stderr.strip()}")
    return done.stdout


def worktree_branches(top: Path) -> dict[str, str]:
    """The branch checked out in each worktree of a repository, by worktree path; detached worktrees are left out."""
    found, path = {}, None
    for line in git_text(top, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line.startswith("branch refs/heads/") and path:
            found[path] = line.removeprefix("branch refs/heads/")
    return found


def one_line(text: object) -> str:
    """Text as one line: whitespace and control characters collapsed to single spaces, trimmed."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text)).split())


def quoted(text: object) -> str:
    """Free text others wrote (an inbox title, a commit subject) as data for the holder line: whitespace and control
    characters collapsed to single spaces, cut to QUOTED_LIMIT characters, in double quotes."""
    plain = one_line(text)
    return json.dumps(plain if len(plain) <= QUOTED_LIMIT else plain[: QUOTED_LIMIT - 1] + "…", ensure_ascii=False)


def branch_text(name: object) -> str:
    """A branch name others wrote, for the holder line: as is when it is a plain branch name, else quoted()."""
    return name if isinstance(name, str) and PLAIN_BRANCH.fullmatch(name) else quoted(name)


def unregistered_commits(project: Path, branch: str, fronts: tuple[dict, ...], registered: dict,
                         merged: list[str]) -> list[str]:
    """`<short sha> on <branch> "<subject>"` of each commit on branch (where registered work lands: the default
    branch, or the open RC's `rc/vNNN`) since the commit that added the current RC's file that no registered branch,
    other RC branch or recorded landing brought in: merges, commits only under releases/ (the RC's own), commits in a
    registered branch, an `rc/` branch other than branch or a blocking row's fix branch, in a merged record's
    merged-in parents, and recorded fast-forward or squash landings with what they sit on are left out. merged holds
    full shas only (FULL_SHA)."""
    ref = f"refs/heads/{branch}"
    added = git_text(project, "log", "-1", "--format=%H", "--diff-filter=A", ref, "--",
                     f"releases/rc-{fronts[0]['rc']}.md").strip()
    if not added:
        return []
    fixes = [row.get("fix_branch") for front in fronts for row in front.get("blocking", []) if isinstance(row, dict)]
    names = [*registered, *(fix for fix in fixes if isinstance(fix, str))]
    hidden = [f"refs/heads/{name}" for name in names if PLAIN_BRANCH.fullmatch(name)]
    if merged:
        listed = git_text(project, "rev-list", "--no-walk", "--ignore-missing", "--parents", "--end-of-options",
                          *merged)
        for line in listed.splitlines():
            sha, *parents = line.split()
            hidden += parents[1:] if len(parents) > 1 else [sha]
    listed = git_text(project, "log", "--no-merges", "--ignore-missing", "--format=%x00%h%x09%s", "--name-only",
                      f"{added}..{ref}", "--not", f"--exclude={ref}", "--glob=refs/heads/rc/*", *hidden, "--")
    found = []
    for chunk in listed.split("\0")[1:]:
        head, *files = [line for line in chunk.splitlines() if line]
        if not all(name.startswith("releases/") for name in files):
            short, _, subject = head.partition("\t")
            found.append(f"{short} on {branch} {quoted(subject)}")
    return found


def run_facts(project: Path, since: float, first: bool) -> dict[str, str]:
    """The qg runs of a project that started or finished, by fact key (`run:<id>:started` or `run:<id>:<status>`),
    from the RUNS_DIR/<id>/state.json files changed since `since`; on the first line only runs still going count."""
    repo = canonical_repo(str(project))
    facts = {}
    for path in RUNS_DIR.glob("*/state.json"):
        if path.stat().st_mtime < since - 1:
            continue
        state = json.loads(path.read_text())
        status = state.get("status")
        if state.get("repo") != repo or status == "queued" or (first and status in RUN_FINISHED):
            continue
        key = f"run:{state['id']}:{status if status in RUN_FINISHED else 'started'}"
        facts[key] = f"run {state['id']} {status}"
    return facts


def unfolded(record: dict, pending: dict[int, dict], fronts: tuple[dict, ...]) -> bool:
    """Whether `qg rc` has yet to fold a merged record: its entry is still pending, or its item (same id, the
    record's branch one of its branches, in an RC that is not finished) does not note `merged <sha7>`; a record whose
    entry or item is gone is done; a record of a branch nothing registered (neither item nor entry) stays new."""
    if "entry" in record:
        return record["entry"] in pending
    if "item" not in record:
        return True
    mark = f"merged {record['merged'][:7]}"
    return any(
        item.get("id") == record.get("item") and record.get("branch") in branches_of(item)
        and mark not in str(item.get("notes") or "")
        for front in fronts for item in front["items"]
    )


def holder_facts(project: Path, top: Path, since: float, first: bool) -> dict[str, tuple[str, str]]:
    """What the seat holder of a release project should know, by fact key, each as (group, text): pending inbox
    entries, merged records, unregistered work (branches not merged into the branch registered work lands on,
    landing_branch, worktrees, commits on it outside the RC) and qg runs that started or finished; with the reason
    when the RCs cannot be read."""
    branch, default = landing_branch(project), default_branch(top)
    lines = inbox_lines(project)
    pending = pending_entries(lines)
    facts = {}
    for number, entry in pending.items():
        where = f" ({branch_text(entry['branch'])})" if isinstance(entry.get("branch"), str) else ""
        facts[f"entry:{number}"] = ("entry", f"#{number} {quoted(entry.get('title'))}{where}")
    try:
        fronts = rc_fronts(project)
        registered = registered_branches(project)
    except UnreadableRc as error:
        fronts, registered = (), entry_registrations(project)
        facts[f"norc:{error}"] = ("norc", f"no readable open RC ({error})")
    records = [(n, line) for n, line in enumerate(lines, start=1)
               if line and isinstance(line.get("merged"), str) and FULL_SHA.fullmatch(line["merged"])]
    for number, record in records:
        if unfolded(record, pending, fronts):
            ref = record.get("item", record.get("entry"))
            target = f"for {'item' if 'item' in record else 'entry'} {ref if isinstance(ref, int) else '?'}"
            if "item" not in record and "entry" not in record:
                target = "(not registered)"
            text = f"merged {record['merged'][:7]} from {branch_text(record.get('branch'))} {target}"
            facts[f"merged:{number}"] = ("merged", text)
    worktrees = {path: name for path, name in worktree_branches(top).items()
                 if name not in (branch, default) and not RC_REF.search(name) and name not in registered}
    unmerged = git_text(top, "for-each-ref", f"--no-merged=refs/heads/{branch}", "--format=%(refname:short)",
                        "refs/heads").split()
    for name in unmerged:
        known = name in (branch, default) or name in registered or name in worktrees.values()
        if not known and not RC_REF.search(name):
            facts[f"branch:{name}"] = ("work", f"branch {name}")
    for path, name in worktrees.items():
        facts[f"worktree:{path}:{name}"] = ("work", f"worktree {path} ({name})")
    if fronts:
        merged = [str(record["merged"]) for _, record in records]
        for commit in unregistered_commits(project, branch, fronts, registered, merged):
            facts[f"commit:{commit.split()[0]}"] = ("work", f"commit {commit}")
    facts |= {key: ("run", text) for key, text in run_facts(project, since, first).items()}
    return facts


def held_seat(event: dict) -> tuple[Path, Path] | None:
    """(project, repository top) when the event's session holds the seat of the release project of its cwd, else None;
    a session holding no seat runs no git for it."""
    session = str(event.get("session_id") or "unknown")
    if not holds_a_seat(session):
        return None
    top = repo_top(Path(event.get("cwd") or "."))
    if top is None or not has_release_branches(top):
        return None
    project = project_of(top)
    if project is None or seat_holder(project) != session:
        return None
    return project, top


def rc_next(top: Path) -> dict | None:
    """The seat loop's next step from `qg rc next --json --repo <top>`: {"rc", "step", "text", "seat_can_do"}; None
    when qg cannot run, times out (RC_SHOW_TIMEOUT), exits non-zero or prints no object with a non-empty text."""
    try:
        done = subprocess.run(
            ["qg", "rc", "next", "--json", "--repo", str(top)],
            capture_output=True, text=True, timeout=RC_SHOW_TIMEOUT, check=False, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    try:
        step = json.loads(done.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(step, dict) or not isinstance(step.get("text"), str) or not one_line(step["text"]):
        return None
    return step


def next_line(project: Path, top: Path) -> str | None:
    """`qg rc, <project> <rc> next: <text>` (no rc word when the step names no RC), or None when rc_next has none."""
    step = rc_next(top)
    if step is None:
        return None
    rc = f" {one_line(step['rc'])}" if isinstance(step.get("rc"), str) and one_line(step["rc"]) else ""
    return f"qg rc, {project.name}{rc} next: {one_line(step['text'])}"


def holder_lines(event: dict) -> list[str]:
    """What the seat holder of the release project of the prompt's cwd gets at UserPromptSubmit: the delta line
    (holder_line) when something is new, then the next step (next_line) on every prompt; nothing for other sessions."""
    seat = held_seat(event)
    if seat is None:
        return []
    project, top = seat
    session = str(event.get("session_id") or "unknown")
    return [line for line in (holder_line(session, project, top), next_line(project, top)) if line]


def final_message(event: dict) -> str | None:
    """The turn's final assistant text: the Stop payload's last_assistant_message, else the last text block of a main
    thread assistant line in the JSONL at transcript_path (lines that do not parse are skipped); None when neither."""
    if isinstance(event.get("last_assistant_message"), str):
        return event["last_assistant_message"]
    try:
        lines = Path(str(event.get("transcript_path") or "")).read_text().splitlines()
    except (OSError, ValueError):
        return None
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        content = (entry.get("message") or {}).get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        texts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
                 and isinstance(b.get("text"), str)]
        if texts:
            return texts[-1]
    return None


def asks_the_loop(message: str) -> bool:
    """Whether the last non-empty paragraph of a message asks the operator whether to go on: LOOP_QUESTION, or WAITING
    in a paragraph holding a question mark."""
    paragraphs = [part for part in PARAGRAPH_BREAK.split(message) if part.strip()]
    if not paragraphs:
        return False
    last = paragraphs[-1]
    return LOOP_QUESTION.search(last) is not None or ("?" in last and WAITING.search(last) is not None)


def briefed(event: dict) -> bool:
    """Whether the session works on a brief: the first main thread user message of the JSONL at transcript_path opens
    with BRIEF_PROMPT, the prompt qg and the coordinators hand a worker; False when the transcript cannot be read."""
    try:
        with Path(str(event.get("transcript_path") or "")).open() as transcript:
            for raw in transcript:
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "user" or entry.get("isSidechain"):
                    continue
                content = (entry.get("message") or {}).get("content")
                blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
                texts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
                         and isinstance(b.get("text"), str)]
                return bool(texts) and texts[0].startswith(BRIEF_PROMPT)
    except (OSError, ValueError):
        return False
    return False


def stop_gate(event: dict) -> dict | None:
    """At Stop, block once when the final message asks the operator (asks_the_loop) and stop_hook_active is false: a
    session working on a brief (briefed) gets WORKER_STOP_REASON; the holder of the cwd's seat (held_seat) gets the
    seat loop's next step when `qg rc next` says seat_can_do; a seat holder whose cwd is in no git repository gets
    HOLDER_STOP_REASON. Otherwise None, so the second stop in a row and every other session pass."""
    if event.get("stop_hook_active"):
        return None
    worker = briefed(event)
    if not worker and not holds_a_seat(str(event.get("session_id") or "unknown")):
        return None
    message = final_message(event)
    if message is None or not asks_the_loop(message):
        return None
    if worker:
        return {"decision": "block", "reason": WORKER_STOP_REASON}
    seat = held_seat(event)
    if seat is None:
        if repo_top(Path(event.get("cwd") or ".")) is not None:
            return None
        return {"decision": "block", "reason": HOLDER_STOP_REASON}
    step = rc_next(seat[1])
    if step is None or step.get("seat_can_do") is not True:
        return None
    return {"decision": "block", "reason": STOP_REASON.format(one_line(step["text"]))}


def holder_line(session: str, project: Path, top: Path) -> str | None:
    """The delta line of the seat holder: what is new since the last line this session was shown (holder_facts; the
    facts shown are kept per session and project in HOLDER_LINES_DIR), None when nothing is new."""
    HOLDER_LINES_DIR.mkdir(parents=True, exist_ok=True)
    path = HOLDER_LINES_DIR / f"{safe_name(session)}.json"
    state, now = load_state(path), time.time()
    mine = state.get(str(project), {})
    facts = holder_facts(project, top, mine.get("checked", 0.0), "seen" not in mine)
    seen = set(mine.get("seen", []))
    new = {key: fact for key, fact in facts.items() if key not in seen}
    state[str(project)] = {"seen": sorted(seen | facts.keys()), "checked": now}
    save_state(HOLDER_LINES_DIR, path, state, now)
    if not new:
        return None
    said = {group: [text for kind, text in new.values() if kind == group] for group in ("entry", "merged", "work",
                                                                                         "run", "norc")}
    parts = [", ".join(said["norc"])] if said["norc"] else []
    parts += [f"new inbox entries {', '.join(said['entry'])}"] if said["entry"] else []
    parts += said["merged"]
    if said["entry"] or said["merged"]:
        parts.append(f"{sum(kind == 'entry' for kind, _ in facts.values())} pending in the inbox")
    parts += [f"unregistered work: {', '.join(said['work'])}"] if said["work"] else []
    parts += [f"qg {', '.join(said['run'])}"] if said["run"] else []
    return f"qg rc, {project.name} (you hold the seat): {'; '.join(parts)}."
