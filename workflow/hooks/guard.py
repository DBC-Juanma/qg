"""Claude Code hook: reserves release work to the session holding each project's release seat. A call that only
reads (Read, Grep, Glob, or a Bash line whose every command reads and writes no file, reads_only) is never refused.

Input: the hook event JSON on stdin. Output: a deny decision or extra context (PreToolUse, UserPromptSubmit,
PostToolUse) or a top-level block decision (Stop) as JSON on stdout, or nothing. Release rules apply to every call, subagents included: in a repository
where any protected_candidates ref's `.qg/verify.json` (the branch origin/HEAD points to, local then origin's, master,
main, each read) lists `release_branches`, only the session holding that project's seat
(SEATS_DIR/<name>-<sha1(main worktree path)[:8]>, one session id) runs qg verify with QA or --release, qg check --unverified, `qg rc` with any subcommand but show/review/propose
(new, add, rm, move, set, launch, sync, close; past rc's --repo/--rc options), the script named by `verify.deploy_command`
(none when the key is absent), moves of origin/HEAD (moves_origin_head, and Edit/Write under .git/refs/remotes or
.git/packed-refs), git push other than an explicit remote and
plain non-rc/ branch refspecs, creates/moves/deletes/commits to rc/ branches (fail closed: see rc_branch_action) and
writes to releases/rc-v*.md, the only release files (release_file_write, fail closed: a line naming one, or changing
into releases/, passes only when every command on it is a known reader and every redirection goes to /dev/null or
to a path that is no release file; risky targets, `$`/`..` under releases/ and globs or the directory itself, and `ln`
reaching one, are writes on any line; the rest of releases/ is ordinary). Every release rule judges the commands a line runs
through one shell parser (line_runs on shell_tokens): wrappers (env/timeout/nice/xargs/sudo, ...) are dropped, the
bodies of bash/sh -c, eval, `$(...)`, backticks, command runners (ssh, su, watch, ...) and heredocs that a shell or an
interpreter reads as code are read as lines of their own, loop headers are not commands, comments are dropped, and
every other quoted argument, the values of message/prompt options (DATA_OPTIONS: `-m`, `--body`, `--prompt`, ...) and
heredoc bodies read as input (heredoc_data) are data, so reading, grepping, quoting or prompting about them stays
allowed. A line that does not split falls back to its raw text and is denied when it names what a rule protects (fail
closed). Scope covers the cwd, every
path, every bare word naming a directory and every directory the line's cd/pushd sequence visits, simulated left to
right, with each -C/--git-dir/--work-tree target resolved against it; it fails closed when git or the JSON cannot be
read or a target holds `$`, a backtick or `~user`, or names no existing directory; a line that is exactly one `qg rc
show|review|propose`, with no shell operator outside quotes, is never matched on its text. The first such action in
a project whose seat is empty, or held by a session that is gone (SESSIONS_DIR names no running process with its id
and start time), claims the seat and adds a context line; while the holder runs, every other session is denied; a
line whose directories cannot be read needs the seats of the cwd's and literal paths' projects, and is denied when
there are none; seats that cannot be read or written deny the action. The holder, subagents included, writes no code
in a project whose seat it holds: Edit/Write/MultiEdit/NotebookEdit outside releases/, `qg worker`, `claude --bg` or
`claude -w`, `orca worktree create` or `orca agent launch`, git cherry-pick/revert/am/apply, and a git commit that
lands paths outside releases/ (landing_paths: the index plus what the line stages, its pathspecs, or its tracked changes with -a), or that follows a program the guard
does not read while the checkout has changes outside releases/, are denied; other files never count. On first
use the live ids of the legacy global holder file seed their cwd's project once. No session writes or deletes the
seats or the legacy `release-manager` file, or runs the operator's override `qg-release-manager` (writes_seats):
the guard alone writes seats. Likewise no session writes or deletes qg's review records under REVIEWS_DIR
(writes_reviews, and Edit/Write there): `qg review` and `qg rc open` alone write them. In a release repository
code reaches the branch work lands on (landing_branch: the
open RC's `rc/vNNN` when that RC was cut at open, open_rc_branch, else the default branch) through the merge gate
(merge_gate, for every session, after the seat rules). On the open RC's `rc/vNNN` any branch merges (rc_merge: a
merge, a pull without rebase, or a push or fetch of one unforced `src:rc/vNNN` refspec, sources named literally) from
any session with no seat (rc_landing_exempt); every other move of it stays with the seat holder. Every landing there,
fix branches included, needs a clean review of the landed commit (review_refusal: qg's record of it under
REVIEWS_DIR exists, ran and has every finding but the SUGGESTIONS dismissed, every record carries qg's
HMAC under REVIEW_KEY, and no record of an earlier commit of the branch holds a declared item never closed; `qg review B` writes it, `qg rc open`
adds the coder's open items to it), and only the seat holder runs `qg review dismiss`. check_reviews keeps every
session off the records and the key: no writes there, no code that imports qg.review. On a legacy landing
branch (the default branch, no RC branch) a landing passes only for a registered branch, any branch in the `branch`
(one or a list) of an open (in or merged) item of any RC not finished, the current one and the next, read from that
branch's local tip whatever the primary checkout has checked out (`qg rc show --open-at refs/heads/<branch> --repo
<project>`), or of a pending RC inbox entry. When the open RC lives on `rc/vNNN`, the default branch takes only the
holder's `git merge --ff-only <READY sha>` or a push of it (ready_landing) and no commit. On the landing branch a commit,
cherry-pick, revert or am made on it is denied except the holder's commit (limited to releases/ above); no readable
open RC denies every landing (run `qg rc adopt vNNN` or `qg rc new`); any other git command naming the protected
branch, an alias run on it and `update-ref --stdin` (except the holder's) are denied (fail closed). A line the gate
cannot read passes it, unless it holds a ref-writing git word and names the default branch or runs in a checkout on
it (default_cannot_tell); its `rc/` writes still need the seat. On a legacy landing branch, creating a branch or worktree, launching a worker, and the first
commit on an unregistered branch add a context asking for `qg rc propose`, at most once per session and branch
(branch_nudge); it never denies. After a call whose landings the gate let through moves the landing branch,
PostToolUse appends `{"merged": <sha from git>, "branch": <b>, "item": N}` (or `"entry": M`, or neither for a branch
nothing registers) to the project's RC inbox under its flock (mark_landings, record_landings; PostToolUseFailure too,
since a line whose landing ran can still exit non-zero). At UserPromptSubmit the seat
holder of the cwd's release project gets one line with what is new since the last line it was shown: inbox entries
and merged records with the total pending, unregistered branches, worktrees and landing-branch commits outside the
RC, and qg runs that started or finished (holder_line, state under HOLDER_LINES_DIR); on every prompt, outside that
dedupe, it also gets the seat loop's next step, `qg rc, <project> <rc> next: <text>` from `qg rc next --json --repo
<top>` (next_line; omitted when qg fails, times out after RC_SHOW_TIMEOUT or prints no step); a session holding no
seat runs no git for it. At Stop the guard blocks once (stop_gate) when stop_hook_active is false and the last
paragraph of the final assistant message (last_assistant_message, else the last main thread assistant text in
transcript_path) asks the operator (LOOP_QUESTION, case-insensitive: si quieres, ¿quieres que, quieres que, te parece,
want me to, shall i, should i, do you want, do you approve, let me know if, and a question opening with ¿doy, ¿lanzo,
¿relanzo, ¿sigo, ¿hago, ¿paro, ¿paras, ¿cierro, ¿aplico, ¿reinicio, ¿arranco, ¿fusiono, ¿empiezo, ¿continúo, ¿lo
hago; or WAITING, waiting on/for you(r), need your, necesito tu, depende de ti, in a paragraph holding a `?`): a
session on a brief (briefed: its transcript's first main thread user message opens with `Your brief: `) gets
WORKER_STOP_REASON (its card orders the step: do it, else end the turn again unchanged); the session holding the seat
of the cwd's release project gets STOP_REASON with the step's text when `qg rc next --json` says seat_can_do; a seat
holder whose cwd is in no git repository gets HOLDER_STOP_REASON (take the recommendation and go on; only consents,
secrets and what is sent in the operator's name wait). The second stop in a row always passes.
No Bash call, subagents included, writes a remote's HEAD ref or its followRemoteHEAD config
(remote_head_write, in every repository, before any seat is claimed): origin/HEAD names the branch
whose verify.json judges the work, so the operator re-points it with `! <command>`; Write/Edit onto
`.git/` is not screened. Other subagent calls carry `agent_id` and are never denied: isolating
payloads is their job. PostToolUse never denies. Malformed or empty stdin exits 0 silently.
"""

import json
import os
import pwd
import re
import sys
from pathlib import Path

HOOKS = str(Path(__file__).resolve().parent)
sys.path.insert(0, HOOKS)

from guard_common import (
    GIT_READ_ONLY,
    INTERPRETER,
    NOT_LITERAL,
    WRITE_TOOLS,
    CannotTell,
    deny,
    resolve,
)
from guard_gate import record_landings
from guard_holder import holder_lines, stop_gate
from guard_limits import check_bash
from guard_release import check_release
from guard_reviews import check_reviews
from guard_seats import project_of, seat_holder, session_alive
from guard_shell import (
    git_config_values,
    git_subcommand,
    line_runs,
    positionals,
    raw_commands,
    read_only,
    reads_only,
    shell_text,
)

__all__ = ["main", "project_of", "seat_holder", "session_alive"]
SIBLINGS = (
    "guard_common",
    "guard_shell",
    "guard_limits",
    "guard_seats",
    "guard_reviews",
    "guard_actions",
    "guard_rc",
    "guard_gate",
    "guard_release",
    "guard_holder",
)
READ_TOOLS = frozenset({"Read", "Grep", "Glob"})
LONE_SURROGATE = re.compile("[\ud800-\udfff]")
GRILL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".grill-with-ui"
GRILL_EVENTS_DENIAL = (
    "No session writes a grill's events.jsonl (~/.grill-with-ui/sessions/<key>/<id>/events.jsonl): only the grill "
    "page writes it, one line per press of the operator, and qg reads the operator's Finish from it. Read the "
    "operator's sends with `node <skill>/server.mjs pending|wait --session <session>`; a grill is finished only when "
    "the operator presses Finish on its page."
)
GRILL_SEND_DENIAL = (
    "No session talks to a grill page in the operator's place: a POST to its /send (curl, wget, an interpreter) or a "
    "browser tool opened on its address would forge his answers and his Finish. Only the operator answers on the page; "
    "read his sends with `node <skill>/server.mjs pending|wait --session <session>`."
)
BROWSER_TOOL = re.compile(r"^mcp__(?:plugin_playwright_playwright|claude-in-chrome|playwright)__")
SEND_PATH = "/" + "send"
PORT_WORD = re.compile(r"(?<!\d)(\d{4,5})(?!\d)")
NET_CLIENT = re.compile(
    r"://|\bcurl\b|\bwget\b|\bnc\b|\bncat\b|\bsocat\b|\btelnet\b|/dev/tcp|urllib|requests|httpx|aiohttp|fetch\(|"
    r"http\.client|http\.request|https?['\"]\)|net::http|io::socket|socket|websocket",
    re.IGNORECASE,
)
LOOPBACK = re.compile(r"127\.\d+\.\d+\.\d+|127\.1\b|localhost|\[::1\]|0\.0\.0\.0|2130706433|0x7f", re.IGNORECASE)
GRILL_DIR_WORD = ".grill-with-ui"
TREE_WRITERS = frozenset({"mv", "cp", "ln", "mkdir", "rsync", "tar", "unzip", "install", "rm", "rmdir"})
REMOTE_HEAD = re.compile(r"\+?\S+/HEAD")
REMOTE_HEAD_KEYWORD = re.compile(r"set-head|symbolic-ref|update-ref|followremotehead", re.I)
FOLLOW_REMOTE_HEAD = re.compile(r"followremotehead", re.I)
FOLLOW_ASSIGNMENT = re.compile(r"(?:^|(?<=[\s;&|(]))[A-Za-z_]\w*=\S*followremotehead", re.I)
SYMBOLIC_REF_READ_OPTIONS = {"-q", "--quiet", "--short", "--recurse", "--no-recurse"}
REMOTE_HEAD_DENIAL = (
    "No session or subagent writes a remote's HEAD (`refs/remotes/<remote>/HEAD`, as origin/HEAD): "
    "qg and the guard read `.qg/verify.json` from the branch origin/HEAD names, so moving it picks "
    "the configuration that judges this work. That covers `git remote set-head`, "
    "`git remote add -m`, `symbolic-ref`/`update-ref` and fetch/push refspecs onto a remote HEAD, "
    "`followRemoteHEAD` config in any form, and those commands with arguments the guard cannot "
    "read (`$`, backticks, xargs, --stdin). If the default branch really changed, ask the operator to run it with "
    "`! <command>`."
)


def forget_siblings() -> None:
    """Takes this directory off sys.path and the guard_* modules out of sys.modules again, so that each load of
    guard.py imports them afresh, with the environment of that load."""
    sys.path.remove(HOOKS)
    for name in SIBLINGS:
        del sys.modules[name]


forget_siblings()


def is_grill_events(path: str) -> bool:
    """Whether a path is, once resolved, the events.jsonl of a grill session under ~/.grill-with-ui."""
    real = Path(os.path.realpath(path))
    return real.name == "events.jsonl" and real.is_relative_to(os.path.realpath(GRILL_HOME))


def grill_ports() -> set[int]:
    """Ports of the grill pages recorded under ~/.grill-with-ui (each session's server.json), whether or not they
    still listen."""
    ports = set()
    for record in (GRILL_HOME / "sessions").glob("*/*/server.json"):
        try:
            port = json.loads(record.read_text()).get("port")
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(port, int):
            ports.add(port)
    return ports


def grill_send(text: str) -> bool:
    """Whether `text` (a Bash line, or a browser tool's input as JSON) may reach a grill page in the operator's place:
    it names a grill page's port, however the host is spelt, or the page's send path together with a network client
    or a URL."""
    if SEND_PATH in text and (NET_CLIENT.search(text) or LOOPBACK.search(text)):
        return True
    ports = grill_ports()
    return any(int(port) in ports for port in PORT_WORD.findall(text))


def grill_events_write(command: str, cwd: str) -> bool:
    """Whether a Bash line run in cwd may write a grill's events.jsonl: a redirection target that is one (or lies
    under ~/.grill-with-ui and holds `$`, a backtick, a glob or `..`), or a line that names `events.jsonl` together
    with `.grill-with-ui`, or from a cwd under ~/.grill-with-ui, and runs a command that is not
    read_only (cp, mv, tee, sed -i, an interpreter, ...); `cd` is followed. Fails closed when such a line cannot be
    read."""
    home = os.path.realpath(GRILL_HOME)
    inside = os.path.realpath(cwd).startswith(home + "/") or os.path.realpath(cwd) == home
    named = "events.jsonl" in command and (".grill-with-ui" in command or inside)
    if not named and ".grill-with-ui" not in command and not inside:
        return False
    try:
        runs = line_runs(command)
    except CannotTell:
        return bool(named)
    directory = cwd
    for run in runs:
        if run.program[:1] in (["cd"], ["pushd"]) and len(run.program) > 1:
            directory = os.path.join(directory, os.path.expanduser(run.program[1]))
        for target in run.targets:
            real = os.path.realpath(os.path.join(directory, os.path.expanduser(target)))
            loose = NOT_LITERAL.search(target) or ".." in target.split("/")
            if is_grill_events(real) or ((real == home or real.startswith(home + "/")) and loose):
                return True
        if named and run.program and not run.program[0].startswith("#") and not read_only(run.program):
            return True
        if (inside or GRILL_DIR_WORD in command) and tree_write(run.program):
            return True
    return False


def tree_write(program: list[str]) -> bool:
    """Whether a command run on the grill home changes its tree in a way that can swap a session's event log: a
    move, copy, link, new folder, removal, archive or sync, or an interpreter other than the grill's own `node
    <skill>/server.mjs`."""
    if not program or program[0].startswith("#"):
        return False
    name = os.path.basename(program[0])
    if name == "node" and len(program) > 1 and program[1].endswith("server.mjs"):
        return False
    return name in TREE_WRITERS or bool(INTERPRETER.fullmatch(name)) or name in ("uv", "bash", "sh", "zsh")


def is_remote_head(word: str) -> bool:
    """Whether a ref names a remote's HEAD in any spelling: `refs/remotes/<r>/HEAD`,
    `remotes/<r>/HEAD` or `<r>/HEAD`."""
    return REMOTE_HEAD.fullmatch(word) is not None


def writes_remote_head(sub: list[str]) -> bool:
    """Whether a git subcommand with its literal arguments writes or deletes a remote's HEAD, or
    reads or sets the followRemoteHEAD config that lets fetch move it."""
    name, args = sub[0], sub[1:]
    if name == "remote":
        named = positionals(args, {"-t", "-m", "--master"})
        master = any(a.startswith("--master") or re.fullmatch(r"-[a-z]*m.*", a) for a in args)
        return named[:1] == ["set-head"] or (named[:1] == ["add"] and master)
    if name == "symbolic-ref":
        named = positionals(args, {"-m"})
        options = {a for a in args if a.startswith("-")}
        read = options <= SYMBOLIC_REF_READ_OPTIONS and len(named) == 1
        return not read and any(map(is_remote_head, named))
    if name == "update-ref":
        return any(map(is_remote_head, positionals(args, {"-m"})))
    if name == "config":
        return any(map(FOLLOW_REMOTE_HEAD.search, args))
    if name in ("fetch", "pull", "push"):
        return any(is_remote_head(a.rsplit(":", 1)[-1]) for a in args if ":" in a)
    return False


def remote_head_write(command: str) -> bool:
    """Whether a Bash line may write a remote's HEAD ref (writes_remote_head, after any wrapper).

    Also True when it sets followRemoteHEAD through git -c/--config-env or a GIT_CONFIG*
    assignment, defines a git -c alias on a segment naming set-head, symbolic-ref, update-ref or
    followRemoteHEAD, runs a git command whose arguments the guard cannot read (`$` in its own
    words, a backtick or xargs in its segment, --stdin) on a segment naming one of those or a remote
    HEAD, or runs a program held in `$` on a segment naming one. Data-sink heredoc bodies are left
    out."""
    text = shell_text(command, sinks_only=True)
    if FOLLOW_ASSIGNMENT.search(text) and re.search(r"\bgit\b", text):
        return True
    for segment in re.split(r"\|\||&&|[;&|\n]", text):
        plain = re.sub(r"['\"\\]", "", segment)
        named = REMOTE_HEAD_KEYWORD.search(plain) is not None
        opaque = "`" in segment or re.search(r"\bxargs\b", segment) is not None
        for words in raw_commands(plain):
            if "$" in words[0] and named:
                return True
            sub = git_subcommand(words)
            if sub is None:
                continue
            configs = git_config_values(words)
            if any(map(FOLLOW_REMOTE_HEAD.search, configs)):
                return True
            if named and any(v.lower().startswith("alias.") for v in configs):
                return True
            if writes_remote_head(sub):
                return True
            hidden = opaque or "--stdin" in sub or any("$" in w for w in sub)
            names_head = sub[0] not in GIT_READ_ONLY and any(map(is_remote_head, sub))
            if hidden and (named or names_head):
                return True
    return False


def decide(event: dict) -> dict | None:
    """The hook's answer to one event, or None to let it through."""
    name = event.get("hook_event_name") or ("PreToolUse" if "tool_name" in event else None)
    if name == "UserPromptSubmit":
        texts = holder_lines(event)
        if not texts:
            return None
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(texts)}}
    if name == "Stop":
        return stop_gate(event)
    if name == "PostToolUse":
        record_landings(event)
        return None
    if name == "PostToolUseFailure":
        record_landings(event)
        return None
    if name != "PreToolUse":
        return None
    session = str(event.get("session_id") or "unknown")
    tool, tool_input, cwd = event.get("tool_name", ""), event.get("tool_input") or {}, event.get("cwd", ".")
    if tool in READ_TOOLS or (tool == "Bash" and reads_only(str(tool_input.get("command", "")))):
        return None
    if tool == "Bash" and remote_head_write(str(tool_input.get("command", ""))):
        return deny(REMOTE_HEAD_DENIAL)
    if tool in WRITE_TOOLS and is_grill_events(str(resolve(str(tool_input.get("file_path") or ""), cwd))):
        return deny(GRILL_EVENTS_DENIAL)
    if tool == "Bash" and grill_events_write(str(tool_input.get("command", "")), cwd):
        return deny(GRILL_EVENTS_DENIAL)
    if tool == "Bash" and grill_send(str(tool_input.get("command", ""))):
        return deny(GRILL_SEND_DENIAL)
    if BROWSER_TOOL.match(tool) and grill_send(json.dumps(tool_input)):
        return deny(GRILL_SEND_DENIAL)
    reviews = check_reviews(tool, tool_input, cwd)
    if reviews:
        return reviews
    released = check_release(tool, tool_input, cwd, session, str(event.get("tool_use_id") or ""))
    if (released and "permissionDecision" in released["hookSpecificOutput"]) or event.get("agent_id"):
        return released
    other = None
    if tool == "Bash":
        other = check_bash(tool_input, cwd)
    return other or released


def mended(value: object) -> object:
    """`value` from the hook's JSON with every lone surrogate made U+FFFD, the character the shell and the file
    tools receive in its place."""
    if isinstance(value, str):
        return LONE_SURROGATE.sub("�", value)
    if isinstance(value, list):
        return [mended(item) for item in value]
    if isinstance(value, dict):
        return {mended(key): mended(item) for key, item in value.items()}
    return value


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
    answer = decide(mended(event))
    if answer is not None:
        print(json.dumps(answer, ensure_ascii=False))


if __name__ == "__main__":
    main()
