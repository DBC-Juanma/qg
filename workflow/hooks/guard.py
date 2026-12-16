"""Claude Code hook: keeps large payloads out of the main thread, points feature requests to the feature skill, and
reserves release work to the session holding each project's release seat.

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
session off the records and the key: no writes there, no read of the key, no code that imports qg.review. On a legacy landing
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
seat runs no git for it. At Stop the guard blocks once with `{"decision": "block", "reason": STOP_REASON}` (stop_gate:
the step's text; do it when the question was about that step, else end the turn again unchanged) only when
stop_hook_active is false, the session holds the seat of the cwd's release project, the last paragraph of the final
assistant message (last_assistant_message, else the last main thread assistant text in transcript_path) asks the
operator whether to go on (LOOP_QUESTION, whole words, case-insensitive: si quieres, ¿quieres que, quieres que, te
parece, want me to, shall i, should i, do you want, let me know if) and `qg rc next --json` says seat_can_do; the
second stop in a row always passes.
No Bash call, subagents included, writes a remote's HEAD ref or its followRemoteHEAD config
(remote_head_write, in every repository, before any seat is claimed): origin/HEAD names the branch
whose verify.json judges the work, so the operator re-points it with `! <command>`; Write/Edit onto
`.git/` is not screened. Other subagent calls carry `agent_id` and are never denied: isolating
payloads is their job. PostToolUse never denies: it counts lone read calls and polling per session and agent (subagents
included) and adds a nudge as context. Malformed or empty stdin exits 0 silently.
"""

import fcntl
import functools
import hashlib
import hmac
import json
import os
import pwd
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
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
LOOP_QUESTION = re.compile(
    r"(?<!\w)(?:si quieres|¿quieres que|quieres que|te parece|want me to|shall i|should i|do you want|let me know if)"
    r"(?!\w)",
    re.IGNORECASE,
)
PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
STOP_REASON = (
    "qg seat loop: the next step is {}. If your question was about that step, the loop decides it: do it, without "
    "asking. If it was about anything else (another action, an operator-only ask such as consents, passwords, which "
    "RC is the one), end the turn again unchanged: the second stop passes."
)
SEGMENT_SPLIT = re.compile(r"\|\||&&|;|\n")
NUDGE_READ_PROGRAMS = {"grep", "rg", "cat", "head", "tail", "ls", "find", "wc", "peek"}
GIT_READS = {"show", "log", "diff"}
POLL_COMMANDS = (
    ("qg", "status"),
    ("qg", "report"),
    ("claude", "agents"),
    ("claude", "logs"),
    ("orca", "terminal", "list"),
    ("orca", "terminal", "read"),
)
SUGGESTIONS = ("simplify", "rules")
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
STATE_ROOT = Path(os.environ.get("QG_STATE_ROOT") or Path.home() / ".local" / "state" / "qg")
RELEASE_MANAGER_FILE = STATE_ROOT / "release-manager"
LANDINGS_DIR = STATE_ROOT / "rc-landings"
HOLDER_LINES_DIR = STATE_ROOT / "holder-lines"
RUNS_DIR = STATE_ROOT / "runs"
REVIEWS_DIR = STATE_ROOT / "reviews"
REVIEW_KEY = STATE_ROOT / "review.key"
REVIEW_CODE = re.compile(r"qg\.review\b|from\s+qg\s+import\b[^\n;]*\breview\b|qg/review\.py|review\.key")
RECURSIVE_READERS = {"rg", "find", "tar", "zip", "rsync"}
RECURSIVE_FLAGS = {"-r", "-R", "--recursive", "-a", "--archive", "--dereference-recursive"}
SCRIPT_BYTES = 1 << 20
REVIEWS_WORD = re.compile(rf"(?<![\w.-])({re.escape(STATE_ROOT.name)}|\$\{{?QG_STATE_ROOT\}}?)/reviews(?![\w.-])")
RUN_FINISHED = ("passed", "failed", "cancelled", "interrupted", "superseded", "error")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
QUOTED_LIMIT = 60
SEATS_NAME = "release-seats"
SEATS_DIR = STATE_ROOT / SEATS_NAME
SEATS_MIGRATED = SEATS_DIR / ".migrated"
SEATS_LOCK = SEATS_DIR / ".lock"
SEAT_WORD = re.compile(rf"(?<![\w.-])({re.escape(SEATS_NAME)}|(qg-)?{re.escape(RELEASE_MANAGER_FILE.name)})(?![\w.-])")
SESSIONS_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"
UNREADABLE_VERIFY = {"release_branches": ["unreadable"]}
ORIGIN_HEAD_TEXT = re.compile(r"origin/HEAD|refs/remotes|--stdin|set-head")
GIT_REMOTE_REFS = re.compile(r"\.git/(refs/remotes|packed-refs)")
PROTECTED_REFS = ("refs/heads/master", "refs/remotes/origin/master", "refs/heads/main", "refs/remotes/origin/main")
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
RC_BRANCH = re.compile(r"rc/v\d+")
RC_NUMBERED = re.compile(r"rc/v(\d+)")
CUT_AT_OPEN = re.compile(r"^cut_at_open: true$", re.M)
RC_HEAD_GIT = {"push", "commit", "reset", "merge", "cherry-pick", "rebase", "revert", "am", "pull"}
MERGING_OPTIONS = {"--no-ff", "--ff-only", "--ff", "--squash", "-q", "--quiet", "--no-edit", "--log", "--no-log",
                   "--stat", "--no-stat"}
LANDING_OPTIONS = {
    "merge": MERGING_OPTIONS,
    "pull": MERGING_OPTIONS | {"--no-rebase"},
    "push": {"-q", "--quiet", "-v", "--verbose"},
    "fetch": {"-q", "--quiet", "-v", "--verbose"},
}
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
HIDDEN_WORD = re.compile(r"[$`\\{}*?\[~]|^--stdin$")
DETACHED_WORKTREE_OPTIONS = {"-q", "--quiet", "-d", "--detach", "-f", "--force"}
PUSH_SAFE_OPTIONS = {
    "-u", "--set-upstream", "-f", "--force", "--force-with-lease", "--force-if-includes", "-q", "--quiet", "-v",
    "--verbose", "--no-verify", "--dry-run", "-n", "--porcelain", "--progress", "--atomic", "-o", "--push-option",
}
PLAIN_BRANCH = re.compile(r"(refs/heads/)?(?!(refs|heads|tags|remotes|HEAD)(/|$))[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
PLACED_LINE_PROGRAMS = {"git", "cd", "echo", "printf", "true", "pwd", "ls", "cat"}
RC_HEAD_WRITE = re.compile(r"\bgit\b.*\b(push|commit|reset|merge|cherry-pick|rebase|revert|am|pull)\b(?!-)", re.S)
RC_REF_WRITING_SUBCOMMANDS = {
    "push", "fetch", "pull", "update-ref", "branch", "switch", "checkout", "worktree", "tag", "symbolic-ref", "config",
}
RC_VALUE_OPTIONS = {"--repo", "--rc"}
READ_ONLY_PROGRAMS = {
    "cat", "head", "tail", "less", "grep", "wc", "ls", "diff", "cd", "pwd", "echo", "printf", "true", "read", "test",
    "[", ":",
}
GIT_READ_FILES = {"log", "show", "diff", "status", "blame", "ls-files", "cat-file"}
FIND_WRITES = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
COPY_FLAGS = {"cp": "aprRvfinuLPH", "rsync": "avrlptgoDzhPcqn", "install": "pvC"}
COPY_LONG = {
    "cp": {"--archive", "--recursive", "--verbose", "--force", "--interactive", "--no-clobber", "--update",
           "--preserve", "--dereference", "--no-dereference"},
    "rsync": {"--archive", "--verbose", "--recursive", "--links", "--perms", "--times", "--group", "--owner",
              "--compress", "--human-readable", "--partial", "--progress", "--checksum", "--quiet", "--dry-run"},
    "install": {"--preserve-timestamps", "--verbose", "--compare"},
}
RELEASE_TEXT = r"releases/(\./)*(rc-v|[*?\[])|releases/[^\s'\"]*[$`{]|releases/(.*/)?\.\.(?![\w.-])"
RELEASES_MENTION = re.compile(rf"(?<![\w.-])({RELEASE_TEXT})")
RELEASES_INSIDE = re.compile(RELEASE_TEXT)
RELEASES_WORD = re.compile(r"(^|/)releases(/|$)")
RC_FILE = re.compile(r"rc-v[^/]*\.md")
RC_NAME = re.compile(r"rc-v\d+\.md")
RC_MENTIONED = re.compile(r"rc-v(?!\d+-[\w.-]+\.md)")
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
GRILL_LINE = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?Grill(?::\*\*|\*\*:|:)[ \t]*`?([^\s`]+)", re.M)
NOT_LITERAL = re.compile(r"[$`*?\[{]")
DYNAMIC = re.compile(r"[$`{]")
REDIRECT = re.compile(r"\d*>[>|&]?")
RC_OPEN_SUBCOMMANDS = {"show", "review", "propose", "next", "open"}
CODE_LANDING_GIT = {"cherry-pick", "revert", "am", "apply"}
STAGING_GIT = ("add", "stage", "rm", "mv")
INDEX_REWRITING_GIT = {"restore", "reset", "stash", "update-index", "read-tree", "merge", "pull", "rebase"}
COMMIT_VALUE_OPTIONS = {
    "--message", "--file", "--reuse-message", "--reedit-message", "--fixup", "--squash", "--template", "--author",
    "--date", "--cleanup", "--trailer",
}
BODY_SHELLS = {"bash", "sh", "zsh", "dash", "eval"}
STDIN_RUNNERS = BODY_SHELLS | {"ksh", "fish", "source", ".", "xargs", "exec"}
INTERPRETER = re.compile(r"python[\d.]*|node(js)?|deno|bun|perl|ruby|php|lua|Rscript|osascript|tclsh")
INLINE_CODE_OPTIONS = {"-c", "-e", "-E", "-m", "-r", "--eval", "--print", "-p"}
HEREDOC_SPLIT = re.compile(r"\|\||&&|;|\|&?|(?<![<>])&(?!>)|[()]")
NOT_COMMANDS = {"for", "select", "case", "done", "esac", "fi", "}"}
COMMAND_RUNNERS = {"ssh", "su", "runuser", "watch", "script", "flock", "parallel", "chroot", "nsenter", "unshare"}
DATA_OPTIONS = {
    "git commit": {"-m", "--message"},
    "git tag": {"-m", "--message"},
    "git merge": {"-m"},
    "git stash": {"-m", "--message"},
    "git notes": {"-m", "--message"},
    "gh": {"-t", "--title", "-b", "--body"},
    "glab": {"-t", "--title", "-d", "--description", "-m", "--message"},
    "orca": {"--prompt", "--message", "--body", "--title", "--description"},
}
LANDING_GIT = {"commit", "merge", "pull", "rebase", "reset", "cherry-pick", "revert", "am", "push"}
INERT_PROGRAMS = {"cd", "ls", "wc", "echo", "true", "head", "tail", "cut", "uniq", "grep"}
INERT_GIT = {"status", "log", "diff", "show", "rev-parse", "merge-base", "rev-list"}
LINE_SPLIT = re.compile(r"\|\||&&|;|\|&?|(?<![<>])&(?!>)")
SED_PRINT = re.compile(r"(\d+|\$)(,(\d+|\$))?p")
COMMIT_LINE_PROGRAMS = {"cd", "echo", "printf", "true", ":", "cat", "head", "tail", "grep", "wc", "ls", "pwd", "date"}
READ_GIT = {*STAGING_GIT, "commit", "checkout", *INDEX_REWRITING_GIT, *GIT_READ_ONLY, "push", "fetch", "switch"}
LINE_PUNCTUATION = "();<>|&\n"
FLAT_OPERATOR = re.compile(r"(?:&&|;|\n|\|(?!\|))+")
HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_]\w*)\2")
GLOB = re.compile(r"[*?\[]")
OPEN_ITEM_STATUSES = ("in", "merged")
RC_SHOW_TIMEOUT = 30
MAX_ORIGIN_DEPTH = 3
DIRECT_COMMIT_GIT = {"commit", "cherry-pick", "revert", "am"}
SEQUENCE_CONTROL = {"--abort", "--continue", "--quit", "--skip", "--edit-todo", "--show-current-patch"}
MERGE_VALUE_OPTIONS = {
    "-m", "-F", "-s", "-X", "--strategy", "--strategy-option", "--file", "--message", "--into-name", "--cleanup",
}
PULL_VALUE_OPTIONS = {
    "-s", "-X", "--strategy", "--strategy-option", "--depth", "--deepen", "--shallow-since", "--shallow-exclude", "-j",
    "--jobs", "--upload-pack", "-o", "--server-option",
}
PUSH_VALUE_OPTIONS = {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}
REBASE_VALUE_OPTIONS = {"--onto", "-s", "-X", "--strategy", "--strategy-option", "-x", "--exec", "-C"}
BRANCH_RENAME_OPTIONS = {"-m", "-M", "--move", "-c", "-C", "--copy"}
BRANCH_DELETE_OPTIONS = {"-d", "-D", "--delete"}
BRANCH_PLAIN_CREATE_OPTIONS = {"-t", "--track", "--no-track", "-f", "--force", "-q", "--quiet"}
BRANCH_HARMLESS_OPTIONS = BRANCH_LIST_OPTIONS | {
    "-u", "--set-upstream-to", "--unset-upstream", "--edit-description", "-v", "-vv", "--verbose",
}
LANDING_WORD = re.compile(
    r"\b(commit|merge|pull|push|rebase|reset|cherry-pick|revert|am|update-ref|symbolic-ref|branch|fetch|checkout|"
    r"switch|worktree)\b(?!-)"
)
MOVING_CREATE_OPTIONS = {"-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"}
WORKTREE_VALUE_OPTIONS = {"-b", "-B", "--reason"}
PROTECTED_READ_GIT = GIT_READ_ONLY | {
    "blame", "cherry", "describe", "name-rev", "show-branch", "shortlog", "range-diff", "merge-tree", "grep", "ls-tree",
    "cat-file", "tag", "format-patch", "whatchanged", "diff-tree", "archive", "restore", "stash", "config", "remote",
    "reflog", "worktree", "checkout", "switch", "fetch",
}
GIT_BUILTINS = PROTECTED_READ_GIT | GIT_NON_REF_WRITING | LANDING_GIT | {
    "branch", "update-ref", "symbolic-ref", "pull", "push", "fetch", "notes", "replace", "sparse-checkout", "lfs",
}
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
    """Deny a bare sleep, or printing a long file whole when its output is not piped."""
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
    return program in NUDGE_READ_PROGRAMS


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
    """Whether a command polls state: qg status/report, claude agents/logs, orca terminal list/read."""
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


def repo_top(path: Path) -> Path | None:
    """The nearest directory at or above path (or its nearest existing parent) holding `.git`; None outside git."""
    for candidate in [path, *path.parents]:
        if (candidate / ".git").exists():
            return candidate
    return None


def git(directory: Path, *args: str) -> subprocess.CompletedProcess:
    """Runs one git command in directory and returns it finished."""
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=False)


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


def release_projects(paths: list[str], cwd: str) -> list[Path | None]:
    """The canonical projects (project_of) of the session cwd's repository and the paths' repositories that release
    through RCs; None stands for one whose main worktree git cannot name."""
    tops = dict.fromkeys(repo_top(resolve(p, cwd).resolve()) for p in [cwd, *paths])
    return list(dict.fromkeys(project_of(top) for top in tops if top is not None and has_release_branches(top)))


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
    """Whether a path names a release file, releases/rc-v<name>.md."""
    return bool(re.search(r"(^|/)releases/rc-v[^/]*\.md$", path))


def unwrapped(words: list[str]) -> list[str]:
    """A command's words from its program on, past variable assignments and wrappers with their options."""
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
    return words


def executed_commands(command: str) -> list[list[str]]:
    """The words of every command a Bash line runs, from its program on, read by the shell parser (line_runs): wrappers
    (env, timeout, nice, xargs, eval, sudo, ...) and their options are dropped, the argument of bash/sh/source/.
    counts as the program it runs, `bash -c`, eval and `$(...)` bodies count too, and other quoted arguments stay
    single words. A line that does not split falls back to raw_commands, which over-reads (fail closed)."""
    try:
        return [run.program for run in line_runs(command) if run.program]
    except CannotTell:
        return raw_commands(command)


def raw_commands(command: str) -> list[list[str]]:
    """The words of every command a Bash line may run, split on shell operators, parentheses, backticks and quotes,
    so quoted text counts as commands too."""
    commands = []
    for segment in re.split(r"\|\||&&|[;&|\n()`]", command):
        words = unwrapped(re.findall(r"[^\s'\"<>]+", segment))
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


def fetches_into_rc(args: list[str]) -> bool:
    """Whether git fetch arguments hold a refspec whose destination is an rc/ ref outside refs/remotes/ (a local rc/
    branch in any spelling); refspecs without a destination and remote-tracking destinations only update
    refs/remotes/."""
    destinations = [w.rsplit(":", 1)[-1] for w in positionals(args) if ":" in w]
    return any(is_rc_ref(d) and not d.startswith("refs/remotes/") for d in destinations)


def writes_rc_ref(sub: list[str]) -> bool:
    """Whether a git subcommand with its arguments may create, move, delete or push an rc/ branch: every push outside
    push_allowed counts."""
    name, args = sub[0], sub[1:]
    if name == "push":
        return not push_allowed(args)
    if name == "rebase":
        return any(map(is_rc_ref, positionals(args)))
    if name == "fetch":
        refmap = any(a.startswith("--refmap") for a in args) and any(map(is_rc_ref, args))
        return refmap or fetches_into_rc(args)
    if name == "pull":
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


def detached_worktree(sub: list[str]) -> bool:
    """Whether a git subcommand with its arguments is, positively, `worktree add` of a detached HEAD that writes no
    ref: every option exactly one of DETACHED_WORKTREE_OPTIONS with -d/--detach among them (git refuses -b/-B/--orphan
    beside it), one or two positionals, and the commit-ish, when given, literal and no rc/ ref; only the path may
    hold `$`."""
    if sub[:2] != ["worktree", "add"]:
        return False
    options = [a for a in sub[2:] if a.startswith("-")]
    named = positionals(sub[2:])
    commit = named[1:]
    return (
        set(options) <= DETACHED_WORKTREE_OPTIONS
        and bool(set(options) & {"-d", "--detach"})
        and 1 <= len(named) <= 2
        and not any(HIDDEN_WORD.search(c) or is_rc_ref(c) for c in commit)
    )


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
        return not any(a.startswith("--refmap") for a in args) and not fetches_into_rc(args)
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


def shell_programs(command: str, runs: "list[Run] | None", programs: list[list[str]]) -> list[list[str]]:
    """The programs a Bash line runs as the shell expands it: line_runs of shell_text(expanded), bodies of quoted
    heredocs no shell reads left out; `programs` (the line's own reading) when those bodies name git, the line does
    not split (runs is None) or its expanded text does not."""
    shown = shell_text(command, expanded=True)
    if runs is None or len(re.findall(r"\bgit\b", command)) > len(re.findall(r"\bgit\b", shown)):
        return programs
    try:
        return [r.program for r in line_runs(shown) if r.program]
    except CannotTell:
        return programs


def rc_branch_action(command: str) -> bool:
    """Whether a Bash line may create, move, delete or push an rc/ branch; fails closed.

    True when a git command writes an rc/ ref (writes_rc_ref, any spelling, every push outside push_allowed), a git
    -c/--config-env or GIT_CONFIG* variable sets config (rc/, alias, include, push/mirror/fetch/pushurl of a remote,
    push.default), a line mentioning rc/ (quotes and backslashes removed) runs an unknown git subcommand, names git more
    often than it runs it, or names git with push/branch/update-ref/config/switch/checkout/worktree/tag/symbolic-ref/
    fetch/pull or `-c alias.`, and is not read_only_line, a line naming git runs a program held in `$` or backticks
    (bodies of quoted heredocs no shell reads left out, for `$` unless those bodies name git),
    or a ref-writing or unknown git subcommand has `$`, backticks, backslashes, globs, braces, `~`, xargs or --stdin in
    its words and is neither read_only_git nor detached_worktree. The text checks read code_text, so quoted data (a prompt, a PR body, a commit
    message) mentioning rc/ or git is not read; a line that does not split is read as raw text (fail closed)."""
    plain = code_text(command)
    try:
        runs = line_runs(command)
    except CannotTell:
        runs = None
    programs = [r.program for r in runs if r.program] if runs is not None else raw_commands(plain)
    mentions_rc = RC_MENTION.search(plain) is not None
    names_git = len(re.findall(r"\bgit\b", plain))
    if names_git and "GIT_CONFIG" in plain:
        return True
    gits = [w for w in programs if Path(w[0]).name == "git"]
    if mentions_rc and names_git > len(gits) and not read_only_line(command):
        return True
    if names_git and any(re.match(r"\$[A-Za-z_{(]", words[0]) for words in shell_programs(command, runs, programs)):
        return True
    for words in programs:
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
    if re.search(r"(^|&&|\|\||[;&|(])\s*([A-Za-z_]\w*=\S*\s+)*`", shell_text(command, expanded=True)) and re.search(
        r"\bgit\b", plain
    ):
        return True
    if runs is None:
        for segment in re.split(r"\|\||&&|[;&|\n]", command):
            if not HIDDEN_ARGUMENT.search(segment):
                continue
            for words in raw_commands(re.sub(r"['\"\\]", "", segment)):
                sub = git_subcommand(words)
                if sub is not None and sub[0] not in GIT_NON_REF_WRITING and not read_only_line(segment):
                    return True
        return False
    for run in runs:
        sub = git_subcommand(run.program) if run.program else None
        if sub is None or sub[0] in GIT_NON_REF_WRITING or read_only_git(run.program) or detached_worktree(sub):
            continue
        if any(HIDDEN_WORD.search(w) for w in code_words(run)) or "xargs" in map(os.path.basename, run.words):
            return True
    return False


def writes_remote_refs(command: str) -> bool:
    """Whether a Bash line naming .git/refs/remotes or .git/packed-refs may write there: it holds `$(` or a backtick,
    does not parse, redirects output anywhere but /dev/null or a descriptor, or runs a command that is not read_only."""
    if not GIT_REMOTE_REFS.search(command):
        return False
    if "$(" in command or "`" in command:
        return True
    try:
        commands = redirected_commands(shell_tokens(command))
    except CannotTell:
        return True
    for words, targets, _ in commands:
        if any(target != "/dev/null" and not target.isdigit() for target in targets):
            return True
        program = unwrapped(words)
        if program and not read_only(program):
            return True
    return False


def moves_origin_head(command: str) -> bool:
    """Whether a Bash line may move origin/HEAD, which picks a protected_candidates ref; a fail-closed backstop. True
    when a command it runs (line_runs, which reaches eval, bash -c and `$(...)` bodies) is `git remote` other than a
    listing (bare, -v, show, get-url), or git symbolic-ref/update-ref on a line mentioning origin/HEAD, refs/remotes,
    --stdin or set-head (update-ref with any `--s` option too); when it writes .git/refs/remotes or .git/packed-refs
    (writes_remote_refs); or, on a line that does not split, when it mentions remote, symbolic-ref, update-ref or
    packed-refs."""
    try:
        parsed = [run.program for run in line_runs(command) if run.program]
    except CannotTell:
        return bool(re.search(r"remote|symbolic-ref|update-ref|packed-refs", command))
    for words in parsed:
        sub = git_subcommand(words)
        if sub is None:
            continue
        name, args = sub[0], sub[1:]
        if name == "remote" and args not in ([], ["-v"], ["--verbose"]) and args[:1] not in (["show"], ["get-url"]):
            return True
        if name in ("symbolic-ref", "update-ref") and ORIGIN_HEAD_TEXT.search(command):
            return True
        if name == "update-ref" and any(a.startswith("--s") for a in args):
            return True
    return writes_remote_refs(command)


def bash_release_action(command: str, cwd: str = ".", rc_landing: bool = False) -> str | None:
    """What a Bash line run in cwd does that only the release manager may do, read from its text whatever wraps it;
    else None. Comments and data heredoc bodies (shell_text with sinks_only) are left out, and quoted data is read as
    data (line_runs). rc_landing (rc_landing_exempt) leaves out the `rc/` branch write alone."""
    written = command
    command = shell_text(command, sinks_only=True)
    for words in executed_commands(written):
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
        if qg[:1] == ["review"] and "dismiss" in qg[1:]:
            return "run `qg review dismiss`"
    if moves_origin_head(command):
        return "move `origin/HEAD`"
    if open_rc_line(command):
        return None
    if not rc_landing and rc_branch_action(written):
        return "create, push, move or delete an `rc/` branch"
    if release_file_write(written, cwd):
        return "edit `releases/rc-v*.md`"
    return None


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


def under(path: Path, root: Path) -> bool:
    """Whether path, links resolved, is root or lies inside it."""
    real, top = os.path.realpath(path), os.path.realpath(root)
    return real == top or real.startswith(top + os.sep)


def expanded(word: str) -> str:
    """A shell word with `~`, $HOME and $QG_STATE_ROOT (braced or not) spelled out."""
    word = re.sub(r"\$\{?QG_STATE_ROOT\}?", str(STATE_ROOT), word)
    return os.path.expanduser(re.sub(r"\$\{?HOME\}?", str(Path.home()), word))


STATE_WORD = re.compile(r"\.local/state|state/qg|QG_STATE_ROOT")
CHANGES_DIR = re.compile(r"(?<![\w-])(?:cd|pushd)(?![\w-])")


def review_places(command: str, cwd: str) -> tuple[list[Path], list[str]]:
    """The directories a Bash line works in (cwd and every directory its cd/pushd visits; a sequence that cannot be
    followed counts as STATE_ROOT when the line changes directory or names qg's state folder, fail closed) and its
    words, raw tokens included."""
    visited = visited_directories(command, cwd)
    unknown = [STATE_ROOT] if STATE_WORD.search(command) or CHANGES_DIR.search(command) else []
    places = [Path(cwd), *(visited if visited is not None else unknown)]
    words = re.findall(r"[^\s'\"=;&|()<>`]+", command)
    return places, words


def reads_review_key(command: str, cwd: str) -> bool:
    """Whether a Bash line may read REVIEW_KEY: it names `review.key`; or it says `key` while naming or working in
    STATE_ROOT; or a glob word whose directory part resolves to STATE_ROOT or a directory above it has as many
    components as the path down to the key (or `**`); or a recursive reader (rg, find, tar, zip, rsync, `grep -r`,
    `cp -r`, ...) runs on STATE_ROOT or a directory above it (its path words, else the directory it works in)."""
    if "review.key" in command:
        return True
    places, words = review_places(command, cwd)

    def bases(word: str) -> list[Path]:
        """The directories a word resolves to: itself when absolute, else against each working directory."""
        text = expanded(word)
        return [Path(text)] if text.startswith("/") else [d / text for d in places]

    if "key" in command and any(under(b, STATE_ROOT) for w in words for b in bases(w)):
        return True
    for word in words:
        glob = re.search(r"[*?\[{]", word)
        if not glob:
            continue
        cut = word.rfind("/", 0, glob.start()) + 1
        rest = word[cut:]
        for base in bases(word[:cut] or "."):
            if under(STATE_ROOT, base):
                needed = len(Path(os.path.realpath(REVIEW_KEY)).relative_to(os.path.realpath(base)).parts)
                if "**" in rest or len(rest.split("/")) >= needed:
                    return True
    for program in executed_commands(command):
        if not program or not (Path(program[0]).name in RECURSIVE_READERS or RECURSIVE_FLAGS & set(program[1:])):
            continue
        named = [b for w in program[1:] if not w.startswith("-") for b in bases(w) if b.is_dir()]
        if any(under(STATE_ROOT, b) for b in named or places[-1:]):
            return True
    return False


def runs_review_code(command: str, cwd: str) -> bool:
    """Whether a Bash line runs code that may import qg.review or touch the review records or key (REVIEW_CODE):
    an interpreter, `uv run` or a shell runs in it while its text, heredoc bodies and inline code included, matches,
    or an interpreter's script file argument (read up to SCRIPT_BYTES) matches."""
    runners = [
        words
        for words in executed_commands(command)
        if words
        and (
            INTERPRETER.fullmatch(Path(words[0]).name)
            or Path(words[0]).name in BODY_SHELLS
            or (Path(words[0]).name == "uv" and "run" in words)
        )
    ]
    if not runners:
        return False
    if REVIEW_CODE.search(command):
        return True
    places, _ = review_places(command, cwd)
    for words in runners:
        for word in words[1:]:
            if word.startswith("-"):
                continue
            for base in places:
                script = base / expanded(word)
                if script.is_file():
                    with script.open("rb") as handle:
                        if REVIEW_CODE.search(handle.read(SCRIPT_BYTES).decode("utf-8", "replace")):
                            return True
    return False


def writes_review_records(command: str, cwd: str) -> bool:
    """Whether a Bash line may write or delete a review record: writes_reviews reads it so, or a word or output target
    resolves, against any directory the line works in, to REVIEWS_DIR, a path inside it or REVIEW_KEY while the line
    runs a command that is not read_only or sends output to a file; a line that does not split counts when it names
    `reviews` and works in STATE_ROOT or above."""
    if writes_reviews(command):
        return True
    places, words = review_places(command, cwd)
    try:
        runs = line_runs(command)
    except CannotTell:
        return "reviews" in command and any(under(STATE_ROOT, d) for d in places)
    targets = [t for run in runs for t in run.targets if t not in ("/dev/null", "-") and not t.isdigit()]
    writing = bool(targets) or any(run.program and not read_only(run.program) for run in runs)
    hits = [
        word
        for word in [*words, *targets]
        for base in places
        if under(base / expanded(word), REVIEWS_DIR) or under(base / expanded(word), REVIEW_KEY)
    ]
    inside = any(under(d, REVIEWS_DIR) for d in places)
    return writing and (bool(hits) or inside)


def check_reviews(tool: str, tool_input: dict, cwd: str) -> dict | None:
    """Keep every session, subagents included, off qg's review records and their key: no Edit/Write under
    REVIEWS_DIR or to REVIEW_KEY, no Read of REVIEW_KEY, no Grep or Glob over STATE_ROOT or the key, and no Bash line
    that writes the records (writes_review_records), may read the key (reads_review_key) or runs code that imports
    qg.review or names them (runs_review_code). `qg review` and `qg rc open` write the records."""
    if tool in WRITE_TOOLS:
        path = resolve(str(tool_input.get("file_path") or tool_input.get("notebook_path") or ""), cwd)
        if under(path, REVIEWS_DIR) or under(path, REVIEW_KEY):
            return reviews_denial()
        return None
    if tool == "Read":
        return reviews_denial() if under(resolve(str(tool_input.get("file_path", "")), cwd), REVIEW_KEY) else None
    if tool in ("Grep", "Glob"):
        path = resolve(str(tool_input.get("path") or cwd), cwd)
        broad = under(path, STATE_ROOT) or under(STATE_ROOT, path)
        return reviews_denial() if broad or under(path, REVIEW_KEY) else None
    if tool != "Bash":
        return None
    command = str(tool_input.get("command", ""))
    if writes_review_records(command, cwd) or reads_review_key(command, cwd) or runs_review_code(command, cwd):
        return reviews_denial()
    return None


def reviews_denial() -> dict:
    """The deny decision for writing qg's review records, which only `qg review` and `qg rc open` write."""
    return deny(
        f"qg's review records under {REVIEWS_DIR} are written only by `qg review` (the review qg runs) and `qg rc "
        f"open`, signed with {REVIEW_KEY.name}; no session writes or deletes them, reads that key or runs code that "
        f"imports qg.review, so a merge into `rc/vNNN` rests on a review nobody hand-edited. Reading the records "
        f"with plain readers passes. Close a finding with a new commit and `qg review B`, or have the seat holder run "
        f"`qg review dismiss ID --why ...`."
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


class CannotTell(Exception):
    """A Bash line whose commits the guard cannot read: what they land is unknown, so the holder's commit is denied."""


@dataclass
class Landing:
    """What the walk of a holder's Bash line found: per checkout the paths in the index (staged, then what the line's
    adds put there), the paths its commits land, how many git add/rm/mv/commit it read, the checkouts
    its git commands ran in and the programs it does not read."""

    index: dict[Path, set[str]] = field(default_factory=dict)
    landed: list[str] = field(default_factory=list)
    read: int = 0
    tops: set[Path] = field(default_factory=set)
    unread: list[str] = field(default_factory=list)
    blind: list[str] = field(default_factory=list)


def inert_command(segment: str) -> bool:
    """Whether one command of a heredoc's opening line never runs repository or script code: INERT_PROGRAMS with any
    arguments, `mkdir -p`, or git running an INERT_GIT subcommand with no config set on its line (-c, --config-env);
    False when it is empty or does not parse."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    if not words:
        return False
    if words[0] in INERT_PROGRAMS:
        return True
    if words[0] == "git":
        sub = git_subcommand(words)
        return sub is not None and sub[0] in INERT_GIT and not git_config_values(words)
    return words[0] == "mkdir" and "-p" in words


def opening_line_inert(line: str, start: int) -> bool:
    """Whether a heredoc's opening line can run nothing that reads its body: no `$`, backtick, backslash, parenthesis
    or brace, and every command on it (split on `&&`, `||`, `;`, `|` and `&`) but the one holding the heredoc operator
    at line[start] an inert_command."""
    if re.search(r"[$`\\(){}]", line):
        return False
    edge = 0
    for match in [*LINE_SPLIT.finditer(line), None]:
        stop = match.start() if match else len(line)
        if not edge <= start < stop and not inert_command(line[edge:stop]):
            return False
        edge = match.end() if match else stop
    return True


def runnable_target(path: str) -> bool:
    """Whether a file a heredoc writes may be run as code: a `.py` or `.sh` name, an existing executable file, or a
    file in a directory on PATH."""
    full = os.path.realpath(os.path.expanduser(path))
    on_path = {os.path.realpath(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d}
    executable = os.path.isfile(full) and os.access(full, os.X_OK)
    return path.endswith((".py", ".sh")) or executable or os.path.dirname(full) in on_path


def data_sink(line: str, start: int, end: int) -> bool:
    """Whether the heredoc whose operator spans line[start:end] feeds a data sink: `cat` with its output redirected to a
    file, or `tee` naming files, with every other word of that command literal (no `$`, backtick, quote, backslash or
    other input) and no pipe before or after it, on an opening line whose other commands cannot run text
    (opening_line_inert), and no file it writes a runnable_target."""
    if not opening_line_inert(line, start):
        return False
    left, right = line[:start], line[end:]
    before = re.findall(r"\|\||&&|[;&|()]", left)
    after = re.search(r"\|\||&&|[;&|()]", right)
    if (before and before[-1] == "|") or (after and after.group() == "|"):
        return False
    segment = re.split(r"\|\||&&|[;&|()]", left)[-1] + " " + (right[: after.start()] if after else right)
    if re.search(r"[$`'\"\\<#]", segment):
        return False
    tokens, words, outputs = re.findall(r"\d*>[>|&]?|[^\s>]+", segment), [], []
    while tokens:
        token = tokens.pop(0)
        if REDIRECT.fullmatch(token):
            if not tokens:
                return False
            outputs.append((token, tokens.pop(0)))
        else:
            words.append(token)
    if any(runnable_target(target) for _, target in outputs):
        return False
    if words == ["cat"]:
        return any(op in (">", ">>", ">|", "1>", "1>>") for op, _ in outputs)
    files = [w for w in words[1:] if w not in ("-a", "--append")]
    if any(map(runnable_target, files)):
        return False
    return words[:1] == ["tee"] and bool(files) and not any(w.startswith("-") for w in files)


def script_input(words: list[str]) -> bool:
    """Whether a command reads its standard input as data for a script it names: an interpreter (`uv run` past its
    options) whose first argument, with no option before it, is a script file path outside /dev and /proc, no shell,
    source, eval, xargs or exec among its wrappers and no program held in `$` or a backtick."""
    program = unwrapped(words)
    wrappers = {Path(w).name for w in words[: len(words) - len(program)]}
    if not program or re.search(r"[$`]", program[0]) or wrappers & STDIN_RUNNERS:
        return False
    name, args = Path(program[0]).name, program[1:]
    if name == "uv" and args[:1] == ["run"]:
        rest = args[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in UV_RUN_VALUE_OPTIONS else rest[1:]
        return script_input(rest)
    if not INTERPRETER.fullmatch(name) or not args or args[0].startswith("-"):
        return False
    script = os.path.realpath(os.path.expanduser(args[0]))
    return re.search(r"[./]", args[0]) is not None and not re.match(r"/(dev|proc)(/|$)", script)


def stdin_message(words: list[str]) -> bool:
    """Whether a command is `git commit`, run as itself, reading its message from standard input (`-F -`,
    `--file -`, `--file=-`)."""
    sub = git_subcommand(words) if words else None
    return bool(sub) and sub[0] == "commit" and "-" in option_values(sub[1:], {"-F", "--file"})


def printed_heredoc(body: str) -> bool:
    """Whether a command substitution's body only prints a heredoc whose delimiter is quoted (no expansion in it):
    `cat <<'EOF'` alone once heredoc bodies and comments are left out (shell_text)."""
    return re.fullmatch(r"cat\s*<<-?\s*(['\"])[A-Za-z_]\w*\1", shell_text(body).strip()) is not None


def shell_reads_body(line: str, start: int, end: int) -> bool:
    """Whether the body of the heredoc whose operator spans line[start:end] may run as commands: a pipe before or
    after it, the command holding it not one plain command, its program held in `$` or a backtick, or a shell or
    command runner (STDIN_RUNNERS, COMMAND_RUNNERS) among its words; True when it does not split."""
    left, right = line[:start], line[end:]
    before = HEREDOC_SPLIT.findall(left)
    after = HEREDOC_SPLIT.search(right)
    if (before and before[-1] in ("|", "|&")) or (after and after.group() in ("|", "|&")):
        return True
    segment = HEREDOC_SPLIT.split(left)[-1] + " " + (right[: after.start()] if after else right)
    try:
        commands = redirected_commands(shell_tokens(segment))
    except CannotTell:
        return True
    if len(commands) != 1 or not commands[0][0]:
        return True
    words = commands[0][0]
    program = unwrapped(words)
    if not program or re.search(r"[$`]", program[0]):
        return True
    return bool({Path(w).name for w in words} & (STDIN_RUNNERS | COMMAND_RUNNERS))


def heredoc_data(line: str, start: int, end: int) -> bool:
    """Whether the body of the heredoc whose operator spans line[start:end] is data: a data_sink reads it, or the one
    command holding it is an interpreter running a named script (script_input) or, with the delimiter quoted, a
    commit reading its message (stdin_message), with no pipe before or after it, no `$`, backtick, backslash or other
    input in it, and its output going nowhere but /dev/null or a descriptor. Every other body (a shell, su, patch, an
    unknown program) is read as lines."""
    if data_sink(line, start, end):
        return True
    left, right = line[:start], line[end:]
    before = HEREDOC_SPLIT.findall(left)
    after = HEREDOC_SPLIT.search(right)
    if (before and before[-1] in ("|", "|&")) or (after and after.group() in ("|", "|&")):
        return False
    segment = HEREDOC_SPLIT.split(left)[-1] + " " + (right[: after.start()] if after else right)
    if re.search(r"[$`\\<]", segment):
        return False
    try:
        commands = redirected_commands(shell_tokens(segment))
    except CannotTell:
        return False
    if len(commands) != 1:
        return False
    words, targets, _ = commands[0]
    quoted = bool(HEREDOC.match(line, start).group(2))
    reader = script_input(words) or (quoted and stdin_message(words))
    return all(t == "/dev/null" or t.isdigit() for t in targets) and reader


def shell_text(command: str, sinks_only: bool = False, expanded: bool = False) -> str:
    """A Bash line as the shell runs it: line continuations joined, and comments (a `#` starting a word outside quotes)
    and heredoc bodies (up to a line that is exactly the delimiter, leading tabs dropped for `<<-`) left out. With
    sinks_only, only the bodies of heredocs that are data (heredoc_data) are left out, the others kept as written, and
    a line whose heredoc never closes is returned as written. With expanded, only the bodies the shell never expands
    (a quoted delimiter) and that no shell reads (shell_reads_body) are left out, the others and every delimiter line
    kept as written, so the text still splits as the line does."""
    kept, quote, ends = [], None, []
    for line in command.replace("\\\n", "").split("\n"):
        if ends and quote is None:
            delimiter, dashed, keep = ends[0]
            if (line.lstrip("\t") if dashed else line) == delimiter:
                ends.pop(0)
                if expanded:
                    kept.append(line)
            elif keep:
                kept.append(line)
            continue
        out, index, opened = [], 0, []
        while index < len(line):
            char = line[index]
            if quote is None and char == "#" and (index == 0 or line[index - 1] in " \t;&|()"):
                break
            heredoc = HEREDOC.match(line, index) if quote is None and line[index - 1 : index] != "<" else None
            if heredoc and not line.startswith("<<<", index):
                opened.append((heredoc.group(3), heredoc.group(1) == "-", index, heredoc.end(), bool(heredoc.group(2))))
            if char == "\\" and quote != "'":
                out.append(line[index : index + 2])
                index += 2
                continue
            if char in "'\"" and quote in (None, char):
                quote = None if quote else char
            out.append(char)
            index += 1
        kept.append("".join(out))
        ends.extend(
            (d, dashed, (expanded and (not quoted or shell_reads_body(line, a, b))) or (sinks_only and not heredoc_data(line, a, b)))
            for d, dashed, a, b, quoted in opened
        )
    if (sinks_only or expanded) and ends:
        return command
    return "\n".join(kept)


def shell_tokens(command: str, sinks_only: bool = False) -> list[str]:
    """The words and operators of a Bash line as the shell reads its quotes (shell_text, with sinks_only); raises
    CannotTell when its quotes do not close."""
    lexer = shlex.shlex(
        quoted_substitutions(shell_text(command, sinks_only)), posix=True, punctuation_chars=LINE_PUNCTUATION
    )
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        return list(lexer)
    except ValueError as error:
        raise CannotTell(f"the line does not parse ({error})") from error


def double_quote_end(command: str, start: int) -> int | None:
    """The index after the `"` closing the double quote opened at start, a `$(...)` inside it read by
    substitution_end; None when it does not close."""
    index = start + 1
    while index < len(command):
        if command[index] == "\\":
            index += 2
        elif command[index] == '"':
            return index + 1
        elif command.startswith("$(", index):
            end = substitution_end(command, index)
            if end is None:
                return None
            index = end + 1
        else:
            index += 1
    return None


def substitution_end(command: str, start: int) -> int | None:
    """The index of the `)` closing the `$(` at start, read as bash reads its body: its own single and double quotes,
    escapes and nested parentheses; None when it does not close."""
    depth, index = 0, start + 1
    while index < len(command):
        char = command[index]
        if char == "\\":
            index += 2
            continue
        if char == "'":
            close = command.find("'", index + 1)
            if close == -1:
                return None
            index = close + 1
            continue
        if char == '"':
            after = double_quote_end(command, index)
            if after is None:
                return None
            index = after
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0:
            return index
        index += 1
    return None


def quoted_substitutions(command: str) -> str:
    """A Bash line with the `"` and `\\` of each `$(...)` inside double quotes (not `$((`) backslashed, so shlex keeps
    the substitution in the outer word with its own quotes as bash reads them; returned as written when one does not
    close."""
    out, quote, index = [], None, 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            out.append(command[index : index + 2])
            index += 2
            continue
        if quote == '"' and command.startswith("$(", index) and not command.startswith("$((", index):
            end = substitution_end(command, index)
            if end is None:
                return command
            out.append(re.sub(r'(["\\])', r"\\\1", command[index : end + 1]))
            index = end + 1
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        out.append(char)
        index += 1
    return "".join(out)


def shell_commands(tokens: list[str]) -> tuple[list[list[str]], bool]:
    """The words of each command in shell tokens, redirections and their targets dropped, and whether every operator
    between them is `&&`, `;`, a newline or a pipe, so a `cd` holds for every command after it."""
    commands, words, flat, skip = [], [], True, False
    for token in tokens:
        if skip:
            skip = False
        elif not set(token) <= set(LINE_PUNCTUATION):
            words.append(token)
        elif "<" in token or ">" in token:
            if words and words[-1].isdigit():
                words.pop()
            skip = True
        else:
            flat = flat and FLAT_OPERATOR.fullmatch(token) is not None
            if words:
                commands.append(words)
            words = []
    return [*commands, words] if words else commands, flat


@dataclass
class Run:
    """One command a Bash line runs: its words, its words from the program on (unwrapped; empty for a loop header or
    closer and for a body read as lines of its own), and its output targets and input sources."""

    words: list[str]
    program: list[str]
    targets: list[str]
    sources: list[str]


def marked_backticks(command: str) -> str:
    """A Bash line with each backtick body outside single quotes rewritten as the shell reads it: outside quotes as a
    command of its own (` ; ` on each side), inside double quotes as `$(...)`."""
    out, quote, opened, index = [], None, False, 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            out.append(command[index : index + 2])
            index += 2
            continue
        end = substitution_end(command, index) if quote == '"' and command.startswith("$(", index) else None
        if end is not None:
            out.append(command[index : end + 1])
            index = end + 1
            continue
        if char in "'\"" and quote in (None, char):
            quote = None if quote else char
        if char == "`" and quote != "'":
            out.append((")" if opened else "$(") if quote else " ; ")
            opened = not opened if quote else opened
        else:
            out.append(char)
        index += 1
    return "".join(out)


def substitutions(word: str) -> list[str]:
    """The bodies of the `$(...)` command substitutions in a shell word (arithmetic `$((...))` left out); raises
    CannotTell when one does not close."""
    bodies, start = [], word.find("$(")
    while start != -1:
        depth, index = 0, start + 1
        while index < len(word):
            depth += {"(": 1, ")": -1}.get(word[index], 0)
            if depth == 0:
                break
            index += 1
        if depth:
            raise CannotTell(f"a `$(` in {word!r} does not close")
        if not word.startswith("((", start + 1):
            bodies.append(word[start + 2 : index])
        start = word.find("$(", index + 1)
    return bodies


def runs_its_arguments(words: list[str]) -> bool:
    """Whether a command may run its quoted arguments as code: a shell, eval or command runner (ssh, su, watch, script,
    flock, parallel, ...) among its words, an interpreter given inline code (`python -c`, `node -e`, ...), or
    `git submodule foreach` and `git rebase -x/--exec`."""
    names = {Path(w).name for w in words}
    if names & (BODY_SHELLS | COMMAND_RUNNERS | {"ksh", "fish"}):
        return True
    program = unwrapped(words)
    if program and INTERPRETER.fullmatch(Path(program[0]).name):
        return any(a.split("=", 1)[0] in INLINE_CODE_OPTIONS for a in program[1:])
    sub = git_subcommand(program) if program else None
    if not sub:
        return False
    return sub[:2] == ["submodule", "foreach"] or (sub[0] == "rebase" and bool({"-x", "--exec"} & set(sub)))


def token_runs(tokens: list[str]) -> list[Run]:
    """Every command shell tokens run, in order: loop headers and closers (for, select, case, done, esac, fi, `}`) run
    no program, and the bodies of `$(...)`, of a program word holding spaces or operators (what bash/sh -c and eval
    run) and of the quoted arguments of a command that runs them (runs_its_arguments) are read as lines of their own,
    so every other quoted argument stays one word of data. A `$(...)` that only prints a quoted heredoc
    (printed_heredoc) in the value of a data option (a commit message) of a command that does not run its arguments
    is data too. Raises CannotTell when a body does not split."""
    runs = []
    for words, targets, sources in redirected_commands(tokens):
        program = unwrapped(words)
        run = Run(words, program, targets, sources)
        texts = set() if runs_its_arguments(words) else set(words) - set(code_words(run))
        for word in [*words, *targets, *sources]:
            for body in substitutions(word):
                if word not in texts or not printed_heredoc(body):
                    runs += line_runs(body)
        if program[:1] and program[0] in NOT_COMMANDS:
            program = []
        if program and re.search(r"[\s;&|<>()]", program[0]):
            runs += line_runs(program[0])
            program = []
        elif runs_its_arguments(words):
            for word in program[1:]:
                if re.search(r"[\s;&|<>()]", word):
                    runs += line_runs(word)
        runs.append(Run(words, program, targets, sources))
    return runs


def line_runs(command: str) -> list[Run]:
    """Every command a Bash line runs (token_runs), read through the one shell parser: comments and data heredoc
    bodies (heredoc_data) left out, then backticks as the shell reads them; raises CannotTell when it does not split."""
    return token_runs(shell_tokens(marked_backticks(shell_text(command, sinks_only=True)), sinks_only=True))


def data_options(program: list[str]) -> set[str]:
    """The options whose values are text for people, not paths or refs (DATA_OPTIONS): a commit or tag message, a PR
    title or body, an agent's prompt."""
    name = Path(program[0]).name
    sub = git_subcommand(program) if name == "git" else None
    return DATA_OPTIONS.get(f"git {sub[0]}" if sub else name, set())


def code_words(run: Run) -> list[str]:
    """A command's words with the values of its data_options left out (`-m value`, `--body=value`, `-mvalue`)."""
    if not run.program:
        return run.words
    options, kept, skip = data_options(run.program), [], False
    for word in run.words:
        if skip:
            skip = False
        elif word in options:
            skip = True
        elif not (word.split("=", 1)[0] in options and "=" in word) and not any(
            len(o) == 2 and word.startswith(o) and len(word) > 2 for o in options
        ):
            kept.append(word)
    return kept


def code_text(command: str) -> str:
    """A Bash line as the text of the commands it runs: each run's code_words joined, words holding spaces (quoted
    text) left out; the line with quotes and backslashes removed when it does not split."""
    try:
        runs = line_runs(command)
    except CannotTell:
        return re.sub(r"['\"\\]", "", command)
    return "\n".join(" ".join(w for w in code_words(run) if not re.search(r"\s", w)) for run in runs)


def names_seats(word: str) -> bool:
    """Whether a word names the release seats directory, the legacy holder file or the operator's override."""
    return SEAT_WORD.search(word) is not None


def writes_seats(command: str) -> bool:
    """Whether a Bash line may write or delete the release seats (writes_named with SEAT_WORD)."""
    return writes_named(command, SEAT_WORD)


def writes_reviews(command: str) -> bool:
    """Whether a Bash line may write or delete qg's review records under REVIEWS_DIR (writes_named with
    REVIEWS_WORD): only `qg review` and `qg rc open` write them."""
    return writes_named(command, REVIEWS_WORD)


def writes_named(command: str, word: re.Pattern) -> bool:
    """Whether a Bash line may write or delete what `word` names: a command it runs (line_runs) sends output to a path
    `word` matches, or the line names it in a command's code_words (the override `qg-release-manager` as a program
    included) and runs a command that is not read_only or sends output to any file; a line that does not split when
    it names it anywhere. Reads, quoted data (prompts, messages) and data heredoc bodies naming it pass."""
    if not word.search(command):
        return False
    try:
        runs = line_runs(command)
    except CannotTell:
        return True
    if any(word.search(t) for run in runs for t in run.targets):
        return True
    if not any(word.search(w) for run in runs for w in code_words(run)):
        return False
    files = [t for run in runs for t in run.targets if t not in ("/dev/null", "-") and not t.isdigit()]
    return bool(files) or any(run.program and not read_only(run.program) for run in runs)


def names_branch(word: str, branch: str) -> bool:
    """Whether a git argument names branch as a ref or a refspec or range side: `<b>`, `heads/<b>`, `refs/heads/<b>`,
    `origin/<b>` or `[refs/]remotes/<remote>/<b>`, with any `~`, `^` or `@` suffix."""
    sides = re.split(r":|\.\.\.?", word.lstrip("+"))
    pattern = rf"(refs/heads/|heads/|(refs/)?remotes/[^/]+/|origin/)?{re.escape(branch)}([~^@].*)?"
    return any(re.fullmatch(pattern, side) for side in sides)


def touches_protected(tokens: list[str], top: Path) -> bool:
    """Whether shell tokens (shell_tokens) of a line run in the checkout top touch what the release rules protect: a
    command they run (token_runs) names the seats (names_seats) or releases/ outside releases/plans/ in its code_words
    or redirections, or is git naming the protected branch (default_branch, names_branch) or landing on it (LANDING_GIT
    while top is on it); quoted data is not read. Raises CannotTell when a body does not split."""
    branch = default_branch(top)
    current = git(top, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
    for run in token_runs(tokens):
        words = code_words(run)
        if any(map(names_seats, [*words, *run.targets])):
            return True
        if any(names_releases(w, str(top)) for w in [*words, *run.targets, *run.sources]):
            return True
        sub = git_subcommand(run.program) if run.program else None
        if sub and (any(names_branch(a, branch) for a in sub[1:]) or (current == branch and sub[0] in LANDING_GIT)):
            return True
    return False


def literal(word: str, what: str) -> str:
    """word, when the shell passes it as written; raises CannotTell when it holds `$`, a backtick or a brace, starts
    with `~user`, or (as a pathspec) uses pathspec magic."""
    if re.search(r"[$`{}]", word) or re.match(r"~[^/]", word) or (what == "pathspec" and word.startswith(":")):
        raise CannotTell(f"the {what} {word!r} is not written literally")
    return word


def in_releases(path: str) -> bool:
    """Whether a repo-relative path is releases/ or lies under it."""
    return path == "releases" or path.startswith("releases/")


def status_paths(directory: Path, specs: list[str], tracked: bool, ignored: bool = False) -> set[str]:
    """The repo-relative paths with a staged, unstaged or (unless tracked) untracked change that the pathspecs match
    from directory (the whole tree without pathspecs), ignored files too when ignored; raises CannotTell when git
    status fails."""
    flags = ["--ignored=matching"] if ignored else []
    status = git(directory, "status", "--porcelain", "-z", "--untracked-files=all", *flags, "--", *specs)
    if status.returncode != 0:
        raise CannotTell(f"git status failed in {directory}: {status.stderr.strip()}")
    fields, paths = status.stdout.split("\0"), set()
    while fields:
        entry = fields.pop(0)
        if entry and not (tracked and entry[:2] == "??"):
            paths.add(entry[3:])
            if entry[0] in "RC" and fields:
                paths.add(fields.pop(0))
    return paths


def staged_paths(top: Path) -> set[str]:
    """The repo-relative paths staged in a checkout, both sides of a rename; raises CannotTell when git fails."""
    diff = git(top, "diff", "--cached", "--name-only", "--no-renames", "-z")
    if diff.returncode != 0:
        raise CannotTell(f"git diff --cached failed in {top}: {diff.stderr.strip()}")
    return {path for path in diff.stdout.split("\0") if path}


def as_written(top: Path, directory: Path, spec: str) -> str:
    """A path given in directory, relative to the checkout top."""
    return os.path.normpath(os.path.relpath(directory / spec, top))


def spec_paths(top: Path, directory: Path, specs: list[str], tracked: bool, ignored: bool = False) -> set[str]:
    """What pathspecs given in directory stand for: every current change they match, and each one written as a plain
    file path (no glob, not a directory) as itself, so a file created earlier in the same line counts."""
    found = status_paths(directory, specs, tracked, ignored) if specs else set()
    plain = [spec for spec in specs if not GLOB.search(spec) and not (directory / spec).is_dir()]
    return found | {as_written(top, directory, spec) for spec in plain}


def added_paths(top: Path, directory: Path, sub: str, args: list[str]) -> set[str]:
    """The paths a `git add|stage|rm|mv` run in directory puts in the index: every current change under each pathspec
    (tracked ones only with -u/-p), the whole tree for bare -A/--all (its tracked changes for bare -u/-p), and rm/mv
    paths as written."""
    specs, every, tracked, forced, after = [], False, False, False, False
    for arg in args:
        if after or not arg.startswith("-"):
            specs.append(literal(arg, "pathspec"))
        elif arg == "--":
            after = True
        elif arg.split("=", 1)[0] == "--pathspec-from-file":
            raise CannotTell("`--pathspec-from-file` hides the paths")
        elif arg.startswith("--"):
            every |= arg in ("--all", "--no-ignore-removal")
            tracked |= arg in ("--update", "--patch", "--interactive", "--edit")
            forced |= arg == "--force"
        else:
            every |= "A" in arg
            tracked |= bool(set(arg[1:]) & set("upie"))
            forced |= "f" in arg
    if sub in ("rm", "mv"):
        return {as_written(top, directory, spec) for spec in specs}
    if not specs:
        return status_paths(top, [], tracked=not every) if every or tracked else set()
    return spec_paths(top, directory, specs, tracked and not every, forced)


def commit_paths(top: Path, directory: Path, args: list[str]) -> set[str]:
    """The paths a `git commit` run in directory lands beyond the index: tracked changes with -a/--all/-p, and its
    pathspecs (after `--` or plain, with or without --include/--only) as tracked changes and plain file paths."""
    specs, everything, after, rest = [], False, False, list(args)
    while rest:
        arg = rest.pop(0)
        if after or not arg.startswith("-"):
            specs.append(literal(arg, "pathspec"))
        elif arg == "--":
            after = True
        elif arg.split("=", 1)[0] == "--pathspec-from-file":
            raise CannotTell("`--pathspec-from-file` hides the paths")
        elif arg.startswith("--"):
            everything |= arg in ("--all", "--patch", "--interactive")
            if arg in COMMIT_VALUE_OPTIONS and rest:
                rest.pop(0)
        else:
            for index, flag in enumerate(arg[1:]):
                everything |= flag in "ap"
                if flag in "mFCct" and index == len(arg) - 2 and rest:
                    rest.pop(0)
                if flag in "mFCctSu":
                    break
    found = status_paths(top, [], tracked=True) if everything else set()
    return found | spec_paths(top, directory, specs, tracked=True)


def rewrites_index(sub: str, args: list[str]) -> bool:
    """Whether a git subcommand may change the index or HEAD in a way the guard does not read: checkout with paths,
    restore, reset, stash, update-index, read-tree, merge, pull, rebase."""
    if sub == "checkout":
        return "--" in args or len([arg for arg in args if not arg.startswith("-")]) > 1
    return sub in INDEX_REWRITING_GIT


def redirected_commands(tokens: list[str]) -> list[tuple[list[str], list[str], list[str]]]:
    """The words, output redirection targets (`>`, `>>`, `&>`, `>|`, `<>`, ...) and input sources (`<`, `<<`, `<<<`)
    of each command in shell tokens; a file-descriptor number before a redirection is dropped."""
    commands, words, targets, sources, pending = [], [], [], [], None
    for token in tokens:
        if pending is not None:
            (targets if pending else sources).append(token)
            pending = None
        elif not set(token) <= set(LINE_PUNCTUATION):
            words.append(token)
        elif "<" in token or ">" in token:
            if words and words[-1].isdigit():
                words.pop()
            pending = ">" in token
        else:
            if words or targets or sources:
                commands.append((words, targets, sources))
            words, targets, sources = [], [], []
    return [*commands, (words, targets, sources)] if words or targets or sources else commands


def releases_part(word: str, directory: str) -> str | None:
    """The part of a word's real path (resolved against directory) below its last `releases` component, '' for that
    directory itself; None when the path lies outside any releases/ directory."""
    resolved = os.path.realpath(os.path.join(directory, os.path.expanduser(word)))
    match = re.search(r".*/releases(?:/(.*))?$", resolved)
    return None if match is None else match.group(1) or ""


def release_part(part: str) -> bool:
    """Whether a releases_part may name a release file: the releases/ directory itself (''), a direct child that is
    a glob or named `rc-v*.md`, or a deeper file named exactly like one, `rc-vNNN.md` (a directory symlink made on the
    same line cannot hide one); releases/plans/v005/rc-v005-scope-design.md is an ordinary file."""
    if "/" not in part:
        return part == "" or RC_FILE.fullmatch(part) is not None or NOT_LITERAL.search(part) is not None
    return RC_NAME.fullmatch(part.rsplit("/", 1)[-1]) is not None


def names_releases(word: str, directory: str) -> bool:
    """Whether a word names a release file (RELEASES_MENTION as written, or a release_part other than the releases/
    directory itself once resolved against directory)."""
    part = releases_part(word, directory)
    return RELEASES_MENTION.search(word) is not None or (part not in (None, "") and release_part(part))


def risky_write(word: str, directory: str) -> bool:
    """Whether writing to a word (or its value after `=`, as in `of=`) may land on a release file: it lies under a
    releases/ directory, as written or resolved against directory, and holds `$`, a backtick, a brace or a `..`
    component, resolves outside any releases/ directory, or is a release_part."""
    for value in dict.fromkeys([word, word.split("=", 1)[-1]]):
        part = releases_part(value, directory) if value else None
        if part is None and not RELEASES_WORD.search(value):
            continue
        if DYNAMIC.search(value) or ".." in value.split("/") or part is None or release_part(part):
            return True
    return False


def sed_prints(args: list[str]) -> bool:
    """Whether sed arguments only print line ranges: `-n`, then one script, or `-e` scripts, each a SED_PRINT range
    such as `1,60p` or `$p`, then files; any other option fails."""
    scripts, quiet, rest = [], False, list(args)
    expressions = "-e" in args
    while rest:
        arg = rest.pop(0)
        if arg in ("-n", "--quiet", "--silent"):
            quiet = True
        elif arg == "-e" and rest:
            scripts.append(rest.pop(0))
        elif arg == "--":
            break
        elif arg.startswith("-"):
            return False
        elif not expressions and not scripts:
            scripts.append(arg)
    return quiet and bool(scripts) and all(SED_PRINT.fullmatch(script) for script in scripts)


SED_FILTER_OPTIONS = set("nErszu")
SED_SUBSTITUTE_FLAGS = re.compile(r"[gpiIM0-9]*")


def sed_substitutes(args: list[str]) -> bool:
    """Whether sed arguments only print substitutions: options from SED_FILTER_OPTIONS (alone or clustered, as
    `-nE`), then one script or `-e` scripts, each one `s` command whose flags write and run nothing (SED_SUBSTITUTE_FLAGS:
    no `w` file, no `e`, nothing after them), then files; any other option, `-i` included, fails."""
    scripts, rest = [], list(args)
    expressions = "-e" in args
    while rest:
        arg = rest.pop(0)
        if arg == "-e" and rest:
            scripts.append(rest.pop(0))
        elif arg == "--":
            break
        elif arg.startswith("-"):
            if arg.startswith("--") or not set(arg[1:]) <= SED_FILTER_OPTIONS:
                return False
        elif not expressions and not scripts:
            scripts.append(arg)
    return bool(scripts) and all(one_substitution(script) for script in scripts)


def one_substitution(script: str) -> bool:
    """Whether a sed script is exactly one `s<d>regex<d>replacement<d>flags` command, split at every delimiter a
    backslash does not escape, with flags SED_SUBSTITUTE_FLAGS allows and no newline."""
    if len(script) < 4 or script[0] != "s" or "\n" in script or script[1].isalnum() or script[1] in "\\ ":
        return False
    delimiter, parts, part, escaped = script[1], [], "", False
    for char in script[2:]:
        if escaped:
            part, escaped = part + char, False
        elif char == "\\":
            part, escaped = part + char, True
        elif char == delimiter:
            parts.append(part)
            part = ""
        else:
            part += char
    parts.append(part)
    return len(parts) == 3 and SED_SUBSTITUTE_FLAGS.fullmatch(parts[2]) is not None


SORT_WRITING_OPTIONS = ("--output", "--compress-program")


def sort_prints(args: list[str]) -> bool:
    """Whether sort arguments only print: no `-o` in a short option cluster and no long option that is
    SORT_WRITING_OPTIONS or an abbreviation of one."""
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--"):
            name = arg.split("=", 1)[0]
            if any(option.startswith(name) for option in SORT_WRITING_OPTIONS):
                return False
        elif arg.startswith("-") and "o" in arg[1:]:
            return False
    return True


UNIQ_VALUE_OPTIONS = {"-f", "-s", "-w"}


def uniq_prints(args: list[str]) -> bool:
    """Whether uniq arguments only print: at most one file, its input (a second one is its output)."""
    files, rest = [], list(args)
    while rest:
        arg = rest.pop(0)
        if arg in UNIQ_VALUE_OPTIONS and rest:
            rest.pop(0)
        elif arg == "--":
            files += rest
            break
        elif arg == "-" or not arg.startswith("-"):
            files.append(arg)
    return len(files) <= 1


def writes_output(args: list[str]) -> bool:
    """Whether git arguments name `--output` or any abbreviation of it (`--outp`, `--o=`, ...)."""
    names = [a.split("=", 1)[0] for a in args]
    return any(n.startswith("--output") or (len(n) > 2 and "--output".startswith(n)) for n in names)


def read_only(program: list[str]) -> bool:
    """Whether a command, from its program on, only reads files: READ_ONLY_PROGRAMS, rg without --pre, find without
    FIND_WRITES, sed printing line ranges only (sed_prints), git log/show/diff/status/blame/ls-files/cat-file without
    --output (writes_output) or -c, and exactly `qg rc show|review|propose`."""
    name, args = program[0].rsplit("/", 1)[-1], program[1:]
    if name in READ_ONLY_PROGRAMS:
        return True
    if name == "rg":
        return not any(a.startswith("--pre") for a in args)
    if name == "find":
        return not FIND_WRITES & set(args)
    if name == "sed":
        return sed_prints(args) or sed_substitutes(args)
    if name == "sort":
        return sort_prints(args)
    if name == "uniq":
        return uniq_prints(args)
    if name == "git":
        sub = git_subcommand(program)
        return sub is not None and sub[0] in GIT_READ_FILES and not git_config_values(program) and not writes_output(sub)
    qg = exact_qg_arguments(program)
    return qg is not None and rc_subcommand(qg) in RC_OPEN_SUBCOMMANDS


def copies_out(program: list[str], directory: str) -> bool:
    """Whether a command run in directory is, positively, a cp, rsync or install whose destination (its last operand)
    is no release file, so a release file among its sources is only read: every option one of COPY_FLAGS (bundled
    short flags too) or COPY_LONG, or install's -m/--mode with its value; at least two operands; no `$`, backtick,
    glob or brace in any operand nor in directory when the destination is relative; and the destination neither
    mentions `releases` nor resolves under a releases/ directory."""
    name = program[0].rsplit("/", 1)[-1]
    if name not in COPY_FLAGS:
        return False
    operands, ended, skip = [], False, False
    for word in program[1:]:
        if skip:
            skip = False
        elif ended or word == "-" or not word.startswith("-"):
            operands.append(word)
        elif word == "--":
            ended = True
        elif name == "install" and word.split("=", 1)[0] in ("-m", "--mode"):
            skip = "=" not in word
        elif name == "install" and word.startswith("-m"):
            continue
        elif word not in COPY_LONG[name] and (word.startswith("--") or not set(word[1:]) <= set(COPY_FLAGS[name])):
            return False
    if skip or len(operands) < 2 or any(NOT_LITERAL.search(w) for w in operands):
        return False
    destination = operands[-1]
    if NOT_LITERAL.search(directory) and not destination.startswith(("/", "~")):
        return False
    return "releases" not in destination and releases_part(destination, directory) is None


def release_file_write(command: str, cwd: str) -> bool:
    """Whether a Bash line run in cwd may write a release file, judged on the commands it runs (line_runs, which reads
    `bash -c`, eval, `$(...)` and backtick bodies and the heredoc bodies that are not data as lines of their own, loop
    headers as no command, and quoted data option values as data). Only releases/rc-v*.md is a release file; the rest
    of releases/ is ordinary. Fails closed: a line naming a release file in a command's code_words or redirections
    (names_releases, `cd` followed) or changing into releases/ writes one unless every command on it is read_only and
    every redirection goes to /dev/null, a descriptor or a path that is no release file (a copy whose destination is
    no release file, copies_out, reads its sources and counts as read_only here); on any line a risky_write
    redirection target or argument of a command that is not read_only, an argument of such a command naming
    releases/rc-v, a glob or `$` under releases/, or a `..` after releases/ (RELEASES_INSIDE), and `ln` naming a
    path under releases/ or holding `rc-v`, write one. A command whose program starts with `#` (a comment the parser
    kept, inside a heredoc an interpreter reads) runs nothing: only its redirections count. A line that does not
    split writes one when it mentions a release file (RELEASES_INSIDE) or both `releases` and an `rc-v` that does not
    start a deeper doc's name such as rc-v005-scope-design.md (RC_MENTIONED)."""
    try:
        runs = line_runs(command)
    except CannotTell:
        return RELEASES_INSIDE.search(command) is not None or ("releases" in command and RC_MENTIONED.search(command)
                                                                is not None)
    commands, directory, named = [], cwd, releases_part(".", cwd) == ""
    for run in runs:
        commands.append((run, directory))
        inert = bool(run.program[:1]) and run.program[0].startswith("#")
        words = [*run.targets, *run.sources, *([] if inert else code_words(run))]
        named = named or any(names_releases(w, directory) for w in words)
        if run.program[:1] in (["cd"], ["pushd"]) and len(run.program) > 1:
            named = named or releases_part(run.program[1], directory) == ""
            directory = os.path.join(directory, os.path.expanduser(run.program[1]))
    for run, directory in commands:
        for target in run.targets:
            if target in ("/dev/null", "-") or target.isdigit():
                continue
            if risky_write(target, directory) or (named and re.search(r"[$`]", target)):
                return True
        program = run.program
        if not program or read_only(program) or program[0].startswith("#") or copies_out(program, directory):
            continue
        arguments = code_words(Run(program, program, [], []))[1:]
        if named or any(risky_write(a, directory) or RELEASES_INSIDE.search(a) for a in arguments):
            return True
        if program[0].rsplit("/", 1)[-1] == "ln" and any(
            RELEASES_WORD.search(a) or releases_part(a, directory) is not None or "rc-v" in a for a in program[1:]
        ):
            return True
    return False


def walk_commits(command: str, cwd: Path, landing: Landing) -> None:
    """Walks a Bash line's commands in order from cwd and adds to landing every path outside releases/ that one of its
    commits lands: `cd` moves on, `bash -c`/`eval` bodies are walked too; raises CannotTell when the line cannot be
    read."""
    commands, flat = shell_commands(shell_tokens(command))
    directory, rewritten = cwd, None
    for words in commands:
        program = unwrapped(words)
        hidden = [Path(word).name for word in words[: len(words) - len(program)]]
        if not program:
            continue
        if set(hidden) & BODY_SHELLS:
            walk_commits(" ".join(program), directory, landing)
            continue
        if program[0] in ("pushd", "popd") or program[:2] == ["cd", "-"]:
            raise CannotTell(f"`{program[0]}` leaves the directory unknown")
        if program[0] == "cd":
            if not flat:
                raise CannotTell("`cd` in a line with subshells, `||` or `&`")
            target = literal(program[1], "directory") if len(program) > 1 else "~"
            directory = (directory / Path(target).expanduser()).resolve()
            if not directory.is_dir():
                raise CannotTell(f"`cd` into {directory}, which does not exist yet")
            continue
        if Path(program[0]).name != "git":
            if program[0] not in COMMIT_LINE_PROGRAMS:
                landing.unread.append(program[0])
            continue
        here, rest = directory, program[1:]
        while rest and rest[0].startswith("-"):
            if rest[0] == "-C" and len(rest) > 1:
                here = (here / literal(rest[1], "directory")).resolve()
            elif rest[0].split("=", 1)[0] in ("--git-dir", "--work-tree"):
                raise CannotTell("`--git-dir`/`--work-tree` moves the checkout")
            elif rest[0].split("=", 1)[0] in GIT_CONFIG_GLOBALS or rest[0].startswith("-c"):
                if any(v.lower().startswith("alias.") for v in git_config_values(["git", *rest[:2]])):
                    raise CannotTell("a `-c alias.` hides the git command it runs")
                landing.unread.append("git -c")
            rest = rest[2:] if rest[0] in GIT_VALUE_OPTIONS else rest[1:]
        top = repo_top(here)
        landing.tops |= {top} if top else set()
        if rest and rest[0] not in READ_GIT:
            landing.unread.append(f"git {rest[0]}")
        if not rest or rest[0] not in (*STAGING_GIT, "commit", *INDEX_REWRITING_GIT, "checkout"):
            continue
        if "xargs" in hidden or any(word.startswith("GIT_") for word in words[: len(words) - len(program)]):
            raise CannotTell("xargs or a GIT_ variable feeds git")
        sub, args = rest[0], rest[1:]
        landing.read += sub != "checkout" and sub not in INDEX_REWRITING_GIT
        if top is None:
            continue
        if rewrites_index(sub, args):
            rewritten = f"`git {sub}`"
        elif sub in STAGING_GIT:
            landing.index.setdefault(top, staged_paths(top)).update(added_paths(top, here, sub, args))
        elif sub == "commit":
            landing.blind += landing.unread
            if rewritten:
                raise CannotTell(f"{rewritten} before the commit changes the index")
            index = landing.index.setdefault(top, staged_paths(top))
            landing.landed += sorted(index | commit_paths(top, here, args))


def landing_paths(command: str, cwd: Path) -> set[str]:
    """The repo-relative paths a Bash line run in cwd commits, for any session (walk_commits: the index plus what the
    line stages, and each commit's pathspecs or, with -a, its tracked changes); raises CannotTell when the line cannot
    be read or a git add/rm/mv/commit shows only to the raw reading of the line."""
    return set(walk_landing(command, cwd).landed)


def walk_landing(command: str, cwd: Path) -> Landing:
    """The walk_commits Landing of a Bash line run in cwd, checked against executed_commands: raises CannotTell when it
    runs more git add/rm/mv/commit than the walk read."""
    landing = Landing()
    walk_commits(command, cwd, landing)
    seen = [w for w in executed_commands(command) if (git_subcommand(w) or [""])[0] in (*STAGING_GIT, "commit")]
    if len(seen) > landing.read:
        raise CannotTell("a git add/rm/mv/commit shows only once quotes are ignored")
    return landing


def judge_commit(command: str, cwd: Path) -> str | None:
    """Why the holder may not run a Bash line that commits (see commit_outside_releases); raises CannotTell."""
    landing = walk_landing(command, cwd)
    outside = [path for path in dict.fromkeys(landing.landed) if not in_releases(path)]
    if outside:
        return f"commit changes outside releases/ ({', '.join(outside[:5])})"
    if not landing.blind:
        return None
    tops = {top for top in [repo_top(cwd), *landing.tops, *landing.index] if top is not None}
    changed = sorted(path for top in tops for path in status_paths(top, [], tracked=False) if not in_releases(path))
    if not changed:
        return None
    unread = ", ".join(f"`{name}`" for name in dict.fromkeys(landing.blind))
    return (
        f"commit after it runs {unread}, which the guard does not read and which may stage anything, while the "
        f"checkout has changes outside releases/ ({', '.join(changed[:5])}); run the commit as a line of its own"
    )


def commit_outside_releases(command: str, cwd: Path) -> str | None:
    """Why the holder may not run a Bash line that commits: its commits land paths outside releases/; it runs a
    program or git subcommand the guard does not read before a commit while the checkout has changes outside
    releases/ (what runs after the last commit, and other sessions' files when nothing unread runs first, never
    count); or the guard
    cannot tell what the commits land (a path not literal, git failing, a git add/rm/mv/commit seen only once quotes
    are ignored). None when every commit lands only releases/."""
    try:
        return judge_commit(command, cwd)
    except CannotTell as error:
        return (
            f"commit, and the guard cannot tell what the commit lands: {error}. To commit release files, run "
            f"`git add <literal paths under releases/>` and `git commit -m '...'` as a line of their own"
        )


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
    with `.grill-with-ui`, `$` or a backtick, or from a cwd under ~/.grill-with-ui, and runs a command that is not
    read_only (cp, mv, tee, sed -i, an interpreter, ...); `cd` is followed. Fails closed when such a line cannot be
    read."""
    home = os.path.realpath(GRILL_HOME)
    inside = os.path.realpath(cwd).startswith(home + "/") or os.path.realpath(cwd) == home
    named = "events.jsonl" in command and (".grill-with-ui" in command or DYNAMIC.search(command) or inside)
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


class UnreadableRc(Exception):
    """A release project whose open RC `qg rc show --json` cannot read: no landing passes (D8)."""


@dataclass
class GitRun:
    """One git command a Bash line runs: the checkout it runs in, the branch that checkout is on at that point of the
    line (None when detached or unknown), and its subcommand with the arguments."""

    here: Path
    current: str | None
    sub: list[str]


def current_branch(directory: Path) -> str | None:
    """The branch the checkout at directory is on, read like on_rc_branch; None when detached or not a checkout."""
    return git(directory, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip() or None


def switched_branch(here: Path, sub: list[str], current: str | None) -> str | None:
    """The branch the checkout at here is on after git checkout/switch with sub's arguments: the branch it creates,
    the one it names alone (`-` and `@{-N}` read from git), or current when it only restores paths. Raises CannotTell
    when the target is not literal or a previous branch git cannot name."""
    args = sub[1:]
    created = option_values(args, MOVING_CREATE_OPTIONS)
    if created:
        return literal(created[0], "branch")
    if "--" in args or "--detach" in args:
        return current
    named = positionals(args, TRACK_OPTIONS) + (["@{-1}"] if "-" in args else [])
    if len(named) != 1:
        return current
    target = named[0]
    if re.fullmatch(r"@\{-\d+\}", target):
        previous = git(here, "rev-parse", "--abbrev-ref", target)
        if previous.returncode != 0:
            raise CannotTell(f"git cannot name the branch `{target}` switches to")
        return previous.stdout.strip()
    return literal(target, "branch")


@functools.cache
def git_runs(command: str, cwd: Path) -> list[GitRun]:
    """Every git command a Bash line runs (line_runs), in order, with its checkout: `cd` moves on and `-C` moves one
    command, and git checkout/switch on the line move the branch later commands of that checkout run on. Raises
    CannotTell when a program or a directory is not literal or does not exist yet, `cd` sits in a line with subshells,
    `||` or `&`, xargs, parallel or a GIT_ variable feeds git, or `--git-dir`, `--work-tree` or a `-c alias.` hides
    the checkout or the command. Only git commands run in a release repository are listed."""
    tokens = shell_tokens(marked_backticks(command), sinks_only=True)
    flat = shell_commands(tokens)[1]
    directory, branches, found = cwd, {}, []
    for run in token_runs(tokens):
        program = run.program
        if not program:
            continue
        literal(program[0], "program")
        if program[0] in ("pushd", "popd") or program[:2] == ["cd", "-"]:
            raise CannotTell(f"`{program[0]}` leaves the directory unknown")
        if program[0] == "cd":
            if not flat:
                raise CannotTell("`cd` in a line with subshells, `||` or `&`")
            target = literal(program[1], "directory") if len(program) > 1 else "~"
            directory = existing((directory / Path(target).expanduser()).resolve())
            continue
        if Path(program[0]).name != "git":
            continue
        hidden = run.words[: len(run.words) - len(program)]
        if {Path(w).name for w in hidden} & {"xargs", "parallel"} or any(w.startswith("GIT_") for w in hidden):
            raise CannotTell("xargs, parallel or a GIT_ variable feeds git")
        here, rest = directory, program[1:]
        while rest and rest[0].startswith("-"):
            if rest[0] == "-C" and len(rest) > 1:
                here = existing((here / literal(rest[1], "directory")).resolve())
            elif rest[0].split("=", 1)[0] in ("--git-dir", "--work-tree"):
                raise CannotTell("`--git-dir`/`--work-tree` moves the checkout")
            elif any(v.lower().startswith("alias.") for v in git_config_values(["git", *rest[:2]])):
                raise CannotTell("a `-c alias.` hides the git command it runs")
            rest = rest[2:] if rest[0] in GIT_VALUE_OPTIONS else rest[1:]
        top = repo_top(here)
        if not rest or top is None or not has_release_branches(top):
            continue
        if here not in branches:
            branches[here] = current_branch(here)
        found.append(GitRun(here, branches[here], rest))
        if rest[0] in ("checkout", "switch"):
            branches[here] = switched_branch(here, rest, branches[here])
    return found


def existing(directory: Path) -> Path:
    """directory, when it exists; raises CannotTell when it does not exist yet, so its checkout is unknown."""
    if not directory.is_dir():
        raise CannotTell(f"{directory} does not exist yet")
    return directory


def is_branch_ref(word: str, branch: str) -> bool:
    """Whether a ref names the local branch itself: `<b>`, `heads/<b>` or `refs/heads/<b>`."""
    return word.lstrip("+") in (branch, f"heads/{branch}", f"refs/heads/{branch}")


def upstream_of(here: Path) -> list[str]:
    """The upstream of the checkout's branch (`origin/master`); [] when it has none, so a bare merge or pull fails."""
    found = git(here, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    return [found.stdout.strip()] if found.returncode == 0 else []


def refspec_landings(specs: list[str], branch: str) -> list[tuple[str, str]]:
    """The landings of push or fetch refspecs whose destination is the local branch: each source, or an
    unclassified deletion."""
    found = []
    for spec in specs:
        source, colon, destination = spec.lstrip("+").partition(":")
        if is_branch_ref(destination if colon else source, branch) or (colon and names_branch(destination, branch)):
            found.append(("land", source) if source else ("unclassified", f"delete {branch} with `{spec}`"))
    return found


def protected_landings(run: GitRun, branch: str) -> list[tuple[str, str]]:
    """What a git command does to the protected branch: ("commit", subcommand) for a commit, cherry-pick, revert or am
    made on it; ("land", source) for each commit-ish a merge, pull, push, fetch, update-ref, reset, rebase, branch,
    checkout/switch or worktree add moves it to; ("stdin", what) for update-ref reading its refs from stdin;
    ("unclassified", what) for any other git command that names it or an alias run while on it (fail closed); [] when
    it leaves the branch alone."""
    name, args, here = run.sub[0], run.sub[1:], run.here
    on = run.current == branch
    if name in DIRECT_COMMIT_GIT:
        return [("commit", name)] if on else []
    if name == "merge":
        if not on or SEQUENCE_CONTROL & set(args):
            return []
        return [("land", s) for s in positionals(args, MERGE_VALUE_OPTIONS) or upstream_of(here)]
    if name == "pull":
        specs = positionals(args, PULL_VALUE_OPTIONS)[1:]
        found = [
            ("land", s.lstrip("+").partition(":")[0])
            for s in specs
            if ":" in s and names_branch(s.partition(":")[2], branch)
        ]
        if on:
            found += [("land", s.lstrip("+").partition(":")[0]) for s in specs or upstream_of(here)]
        return found
    if name == "push":
        return refspec_landings(positionals(args, PUSH_VALUE_OPTIONS)[1:], branch)
    if name == "fetch":
        if "--stdin" in args:
            return [("unclassified", "`git fetch --stdin`, whose refspecs the guard cannot read")]
        specs = positionals(args, PULL_VALUE_OPTIONS)[1:]
        return refspec_landings([s for s in specs if ":" in s], branch)
    if name == "update-ref":
        words = positionals(args, {"-m"})
        if any(len(a) > 3 and "--stdin".startswith(a) for a in args):
            return [("stdin", "`git update-ref --stdin`, whose refs the guard cannot read")]
        if not words or not names_branch(words[0], branch):
            return []
        if "-d" in args or len(words) < 2:
            return [("unclassified", f"delete {branch} with `git update-ref`")]
        return [("land", words[1])]
    if name == "reset":
        before, paths = (args[: args.index("--")], args[args.index("--") + 1 :]) if "--" in args else (args, [])
        words = positionals(before, {"--pathspec-from-file"})
        modes = {"--soft", "--mixed", "--hard", "--keep", "--merge"} & set(before)
        if not on or (paths and not modes) or len(words) != 1:
            return []
        target = words[0]
        commit = git(here, "rev-parse", "--verify", "-q", f"{target}^{{commit}}").returncode == 0
        moves = modes or commit or NOT_LITERAL.search(target)
        return [("land", target)] if moves else []
    if name == "rebase":
        if SEQUENCE_CONTROL & set(args):
            return []
        words = positionals(args, REBASE_VALUE_OPTIONS)
        rebased = words[1] if len(words) > 1 else run.current
        if rebased is None or not is_branch_ref(rebased, branch):
            return []
        onto = option_values(args, {"--onto"})
        return [("land", base) for base in onto[:1] or words[:1] or upstream_of(here)]
    if name == "branch":
        options = {a.split("=", 1)[0] for a in args if a.startswith("-")}
        words = positionals(args, {"-u", "--set-upstream-to"})
        if options & BRANCH_DELETE_OPTIONS:
            named = any(is_branch_ref(w, branch) for w in words)
            return [("unclassified", f"delete {branch} with `git branch`")] if named else []
        if options & BRANCH_RENAME_OPTIONS:
            old = words[0] if len(words) > 1 else run.current or "HEAD"
            if words and is_branch_ref(words[-1], branch):
                return [("land", old)]
            renamed = is_branch_ref(old, branch) and options & {"-m", "-M", "--move"}
            return [("unclassified", f"rename {branch} with `git branch`")] if renamed else []
        if not words or not is_branch_ref(words[0], branch) or options & BRANCH_HARMLESS_OPTIONS:
            return []
        if options - BRANCH_PLAIN_CREATE_OPTIONS:
            return [("unclassified", f"`git branch {' '.join(sorted(options))}` naming {branch}")]
        return [("land", words[1] if len(words) > 1 else "HEAD")]
    if name in ("checkout", "switch"):
        if not any(is_branch_ref(c, branch) for c in option_values(args, MOVING_CREATE_OPTIONS)):
            return []
        named = positionals(args[: args.index("--")] if "--" in args else args, MOVING_CREATE_OPTIONS | TRACK_OPTIONS)
        return [("land", named[0] if named else "HEAD")]
    if name == "worktree" and args[:1] == ["add"]:
        if not any(is_branch_ref(c, branch) for c in option_values(args[1:], {"-b", "-B"})):
            return []
        words = positionals(args[1:], WORKTREE_VALUE_OPTIONS)
        return [("land", words[1] if len(words) > 1 else "HEAD")]
    if name == "symbolic-ref":
        words = positionals(args, {"-m"})
        if words and names_branch(words[0], branch):
            return [("unclassified", f"point {branch} elsewhere with `git symbolic-ref`")]
        return []
    names = any(names_branch(a, branch) for a in args)
    if names and name not in PROTECTED_READ_GIT:
        return [("unclassified", f"`git {name}` naming {branch}")]
    if (on or names) and name not in GIT_BUILTINS and git(here, "config", "--get", f"alias.{name}").returncode == 0:
        return [("unclassified", f"the git alias `{name}`")]
    return []


def foreign_name(run: GitRun, source: str, protected_ref: str, branch: str) -> str | None:
    """The branch name a landing of source on the protected branch must have registered; None when it adds nothing
    foreign: source names the protected branch (local or a remote's) or its commit is already in protected_ref."""
    word = source.lstrip("+")
    if NOT_LITERAL.search(word):
        return word
    if word in ("HEAD", "@") and run.current:
        word = run.current
    if names_branch(word, branch):
        return None
    if git(run.here, "merge-base", "--is-ancestor", word, protected_ref).returncode == 0:
        return None
    for prefix in ("refs/heads/", "heads/"):
        word = word.removeprefix(prefix)
    remotes = git(run.here, "remote").stdout.split()
    for remote in remotes:
        for prefix in (f"refs/remotes/{remote}/", f"remotes/{remote}/", f"{remote}/"):
            if word.startswith(prefix):
                return word.removeprefix(prefix)
    return word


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


def signed_record(path: Path, key: bytes) -> dict:
    """The review record at path, checked: a JSON object whose `hmac` is the HMAC-SHA256 under key of the rest as
    canonical JSON (sorted keys, no spaces), as qg.review signs it, with a list of findings that are objects.
    Raises ValueError naming what is wrong."""
    record = json.loads(path.read_text())
    if not isinstance(record, dict):
        raise ValueError("it is no JSON object")
    given = record.pop("hmac", None)
    body = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    if not isinstance(given, str) or not hmac.compare_digest(given, hmac.new(key, body, hashlib.sha256).hexdigest()):
        raise ValueError("it does not carry qg's signature, so it was written by hand")
    findings = record.get("findings")
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        raise ValueError("it holds no list of findings")
    return record


def review_refusal(run: GitRun, project: Path, word: str, name: str, rc: str) -> str | None:
    """Why branch `name`, which a git run lands on the open RC's branch rc as `word`, may not land for want of a clean
    review; None when it may. Every record under REVIEWS_DIR/<repo_key>/ must carry qg's signature (signed_record,
    key REVIEW_KEY, which no session may read). The record of the commit `word` names must exist, hold a review that
    ran (`reviewed: true`) and leave no finding undismissed but SUGGESTIONS; and no record of a commit that is an
    ancestor of it and not yet in rc may hold a declared finding that is neither dismissed nor found resolved by a review. A pull or
    fetch from a remote other than `.`, a word that names no commit, or anything unreadable denies (fail closed)."""
    if run.sub[0] in ("pull", "fetch") and positionals(run.sub[1:], PULL_VALUE_OPTIONS)[:1] != ["."]:
        return (
            f"`git {run.sub[0]}` from a remote lands a commit the guard cannot match to a review: fetch it into a "
            f"local branch, `qg review {name}`, then `git merge {name}`."
        )
    found = git(run.here, "rev-parse", "--verify", "-q", "--end-of-options", f"{word.lstrip('+')}^{{commit}}")
    if found.returncode != 0:
        return (
            f"The guard cannot tell which commit `{word}` names, so it cannot check its review: merge `{name}` by name."
        )
    sha = found.stdout.strip()
    fix = f"`{name}` no tiene review limpia de {sha[:7]}: `qg review {name}`, arregla o `qg review dismiss`."
    try:
        repo = canonical_repo(str(project))
    except UnreadableRc as error:
        return f"{fix} The guard cannot read the repository its reviews are kept for: {error}."
    folder = REVIEWS_DIR / f"{Path(repo).name}-{hashlib.sha1(repo.encode()).hexdigest()[:8]}"
    if not (folder / f"{sha}.json").is_file():
        return f"{fix} {sha[:7]} has no review yet."
    try:
        key = REVIEW_KEY.read_bytes()
        records = {path: signed_record(path, key) for path in sorted(folder.glob("*.json"))}
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return f"{fix} A review record cannot be trusted: {error}."
    own = records[folder / f"{sha}.json"]
    left = [f for f in own["findings"] if f.get("dismissed") is None and f.get("kind") not in SUGGESTIONS]
    if left:
        shown = "; ".join(f"{f.get('id')} ({f.get('kind')}) {str(f.get('what'))[:200]}" for f in left)
        return f"{fix} Open: {shown}."
    if own.get("reviewed") is not True:
        return f"{fix} {sha[:7]} has items declared open but no review yet."
    resolved = {
        fid
        for record in records.values()
        if isinstance(record.get("verdicts"), dict)
        for fid, said in record["verdicts"].items()
        if isinstance(said, dict) and said.get("verdict") == "resolved"
    }
    tip = f"refs/heads/{rc}"
    carried = [
        f
        for record in records.values()
        if record.get("sha") != sha
        for f in record["findings"]
        if f.get("kind") == "declared" and f.get("dismissed") is None and f.get("id") not in resolved
        and git(run.here, "merge-base", "--is-ancestor", str(record.get("sha")), sha).returncode == 0
        and git(run.here, "merge-base", "--is-ancestor", str(record.get("sha")), tip).returncode != 0
    ]
    if carried:
        shown = "; ".join(f"{f.get('id')} {str(f.get('what'))[:200]}" for f in carried)
        return f"{fix} Declared open on an earlier commit of the branch and never closed: {shown}."
    return None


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


def ready_landing(run: GitRun, source: str, project: Path, branch: str) -> bool:
    """Whether a landing of source on a marked release project's default branch is the move to a READY sha
    (ready_shas): `git merge --ff-only` of that one commit-ish, whose commit has the branch's local tip as an
    ancestor, or an unforced push whose source is that commit. Raises UnreadableRc when the RCs cannot be read."""
    name, args = run.sub[0], run.sub[1:]
    if NOT_LITERAL.search(source) or source.startswith(("+", "-")):
        return False
    resolved = git(run.here, "rev-parse", "--verify", "-q", f"{source}^{{commit}}")
    sha = resolved.stdout.strip()
    if resolved.returncode != 0 or sha not in ready_shas(project):
        return False
    if name == "push":
        words = landing_words(name, args)
        return words is not None and len(words) == 2 and not words[1].startswith("+")
    if name != "merge" or "--ff-only" not in args or len(positionals(args, MERGE_VALUE_OPTIONS)) != 1:
        return False
    return git(run.here, "merge-base", "--is-ancestor", f"refs/heads/{branch}", sha).returncode == 0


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


def gate_denial(project: Path, branch: str, why: str, register: str = "<branch>") -> dict:
    """The deny decision for a line that would put code on a release project's protected branch outside the RC; when
    the project's open RC was cut at open and branch is not its branch (landing_branch), the default branch that
    takes only the READY sha, naming the RC branch as where work lands; when its open RC predates the RC-branch model
    (uncut_rc), the default branch that takes nothing until the seat holder runs `qg rc cut`."""
    target = landing_branch(project)
    uncut = uncut_rc(project) if target == branch else None
    if uncut is not None:
        name, rc_branch = uncut
        return deny(
            f"{why} {project} releases through RCs, and its open RC {name} opened before the RC-branch model: "
            f"{rc_branch} is not cut yet, so nothing lands or is committed on {branch} until it is. The seat holder "
            f"runs `qg rc cut` (checkout on {branch} at its tip), which cuts {rc_branch} and moves the RC onto it; "
            f"work then lands on {rc_branch}, where any branch merges. There is no bypass: what fits no RC the "
            f"operator does by hand."
        )
    if target != branch:
        return deny(
            f"{why} {project} releases through RCs, and its open RC lives on {target}: {branch} moves only by the "
            f"seat holder's `git merge --ff-only <sha>` (or a push of `<sha>` to it), where `<sha>` is the READY sha "
            f"of an RC whose status is `ready` (`qg rc next` prints it); nothing else lands or is committed on it. "
            f"Work lands on {target}: merge your branch into it (`git merge <branch>` in a checkout on {target}); "
            f"any branch may land there and the guard records the landing for the seat holder. There is no bypass: "
            f"what fits no RC the operator does by hand."
        )
    if RC_REF.search(branch):
        return deny(
            f"{why} {project} releases through RCs and {branch} is its open RC's branch: any branch merges into it "
            f"(`git merge <branch>` in a checkout on {branch}, or a push or fetch of `<branch>:{branch}`); only the "
            f"seat holder commits there, files under releases/ alone, and moves it any other way."
        )
    return deny(
        f"{why} {project} releases through RCs: code reaches {branch} only by landing a registered branch, the "
        f"`branch` of an open item of an unfinished RC or of a pending inbox entry. Register the work from its branch "
        f"with {propose_command(register)}, then land it; plans, briefs and docs go the same way. Only the seat holder "
        f"commits directly on {branch}, and only files under releases/. There is no bypass: what fits no RC the "
        f"operator does by hand."
    )


def no_rc_denial(project: Path, branch: str, error: UnreadableRc) -> dict:
    """The deny decision for a landing in a release project whose open RC cannot be read (D8), naming the branch
    registered work lands on (landing_branch)."""
    return deny(
        f"{project} releases through RCs, and this line lands on {branch}, but it has no readable open RC: {error}. "
        f"No landing passes until it has one: the seat holder runs `qg rc adopt vNNN` (an open RC in the old format) "
        f"or `qg rc new`. Meanwhile keep the work on its own branch; it then merges into {landing_branch(project)}."
    )


def default_cannot_tell(command: str, cwd: Path, error: CannotTell) -> dict | None:
    """The deny decision for a line the gate cannot read that holds a git word that writes refs (LANDING_WORD, looked
    for in the line as the shell expands it unless quoted heredoc bodies name git) and names a release repository's
    default branch or runs in a checkout on it (its cwd, a path it names or a directory its cd/pushd/-C visit); else
    None: such a line on the open RC's `rc/vNNN`, or anywhere else, passes the gate."""
    shown = shell_text(command, expanded=True)
    hidden_git = len(re.findall(r"\bgit\b", command)) > len(re.findall(r"\bgit\b", shown))
    if not LANDING_WORD.search(command if hidden_git else shown):
        return None
    visited = visited_directories(command, str(cwd)) or []
    places = [cwd, *(resolve(p, str(cwd)).resolve() for p in command_paths(command, str(cwd))), *visited]
    tops = dict.fromkeys(top for top in map(repo_top, places) if top is not None and has_release_branches(top))
    for top in tops:
        branch = default_branch(top)
        named = re.search(rf"(?<![\w.-]){re.escape(branch)}(?![\w-])", command)
        on = any(current_branch(p) == branch for p in places if p.is_dir() and repo_top(p) == top)
        if named or on:
            return gate_denial(top, branch, f"The guard cannot tell what this line lands on {branch}: {error}.")
    return None


def gate_landing(run: GitRun, kind: str, word: str, target: tuple[Path, Path, str, str], session: str,
                 command: str, cwd: Path) -> tuple[dict | None, str | None]:
    """The merge gate's answer to one landing (protected_landings) of a git run on a branch of a release project,
    target being (project, repository top, branch, the ref foreign_name reads it at): (deny decision, None), (None,
    branch it lets through and records) or (None, None) when it passes unrecorded. On the open RC's `rc/vNNN`
    (open_rc_branch) any branch lands: a merge-shaped landing (rc_merge) is recorded, any other move is left to the
    seat rules. On the default branch of a project whose open RC was cut at open nothing lands but the seat holder's
    ready_landing and nothing is committed; on a legacy landing branch (the default branch, no RC branch) a registered
    branch lands from any session and a legacy holder lands the `rc/vNNN` of an RC not finished; only the holder
    commits on the landing branch, files under releases/ alone. While the open RC predates the RC-branch model
    (uncut_rc) nothing lands or is committed on the default branch."""
    project, _, branch, ref = target
    holder = seat_holder(project) == session
    rc = open_rc_branch(project)
    ready_only = rc is not None and rc != branch
    closed = ready_only or (rc is None and uncut_rc(project) is not None)
    if kind == "stdin" and holder and not closed:
        return None, None
    if kind in ("unclassified", "stdin"):
        return gate_denial(project, branch, f"The guard cannot classify {word}, which touches {branch}."), None
    if kind == "commit":
        outside = commit_outside_releases(command, cwd) if word == "commit" and holder else None
        if word == "commit" and holder and not outside and not closed:
            return None, None
        direct = f"`git {word}` would commit directly on {branch}."
        why = f"The seat holder's commit would {outside}." if outside else direct
        return gate_denial(project, branch, why), None
    name = foreign_name(run, word, ref, branch)
    if name is None:
        return None, None
    if branch == rc:
        try:
            refused = closed_rc_refusal(project, name)
        except UnreadableRc as error:
            return no_rc_denial(project, branch, error), None
        if refused:
            return deny(f"`git {run.sub[0]}` would land `{word}` on {branch}. {refused}"), None
        unreviewed = review_refusal(run, project, word, name, rc)
        if unreviewed:
            return deny(f"`git {run.sub[0]}` would land `{word}` on {branch}. {unreviewed}"), None
        return None, name if rc_merge(run, project, rc) else None
    register = "<branch>" if RC_REF.search(name) else name
    if closed and not ready_only:
        why = f"`git {run.sub[0]}` would land `{word}` on {branch}."
        return gate_denial(project, branch, why, register), None
    try:
        if ready_only:
            if holder and ready_landing(run, word, project, branch):
                return None, None
            why = f"`git {run.sub[0]}` would land `{word}` on {branch}, which takes only the READY sha."
            return gate_denial(project, branch, why, register), None
        if name in registered_branches(project):
            return None, name
        if holder and name in rc_branches(project):
            return None, None
    except UnreadableRc as error:
        return no_rc_denial(project, branch, error), None
    why = f"`git {run.sub[0]}` would land `{word}` on {branch}, and `{name}` is not registered."
    return gate_denial(project, branch, why, register), None


def merge_gate(command: str, cwd: Path, session: str) -> tuple[dict | None, list[tuple[Path, Path, str, str]]]:
    """The deny decision for a Bash line that puts code on a branch of a release repository outside the RC, judged
    by gate_landing for each landing (protected_landings) on the branch registered work lands on (landing_branch) and,
    when that is the open RC's branch, on the default branch too: a direct commit, a landing of a branch that is
    neither registered nor already there, a landing while the project has no readable open RC, every unclassified
    command that touches the branch (fail closed), and on such a default branch anything but the holder's move to the
    READY sha; with the (project, repository top, branch, landed branch) of each landing it lets through and records.
    A line the gate cannot read passes it unless it writes refs on the default branch (default_cannot_tell)."""
    try:
        runs = git_runs(command, cwd)
    except CannotTell as error:
        return default_cannot_tell(command, cwd, error), []
    landings = []
    for run in runs:
        top = repo_top(run.here)
        if top is None or not has_release_branches(top):
            continue
        ref, default = protected_source(top)[0], default_branch(top)
        project = project_of(top)
        if ref is None or project is None:
            unread = "The guard cannot read which branch is protected or the project's main worktree."
            return gate_denial(top, default, unread), []
        rc = open_rc_branch(project)
        for branch, branch_ref in [(rc, f"refs/heads/{rc}"), (default, ref)] if rc else [(default, ref)]:
            for kind, word in protected_landings(run, branch):
                denial, name = gate_landing(run, kind, word, (project, top, branch, branch_ref), session, command, cwd)
                if denial:
                    return denial, []
                if name:
                    landings.append((project, top, branch, name))
    return None, landings


def worker_branch(words: list[str]) -> str | None:
    """The branch label of a `qg worker` or `orca worktree create` command: its --branch, else its name."""
    for option in ("--branch", "--name"):
        values = option_values(words, {option})
        if values:
            return values[0]
    if words[0] == "orca":
        return None
    named = positionals(words[2:], {"--repo", "--model", "--effort", "--base-branch", "--branch", "--profile"})
    return named[0] if named else None


def nudge_targets(command: str, cwd: Path) -> list[tuple[Path, str, bool]]:
    """The work a Bash line starts that the RC should know of: (checkout, branch, whether only an unregistered branch
    counts) for each branch git checkout -b/switch -c/branch/worktree add creates or checks out, each worker it
    launches, and each commit on a branch that is neither detached nor rc/. Unreadable lines start nothing here."""
    found = []
    try:
        runs = git_runs(command, cwd)
        programs = [run.program for run in line_runs(command) if run.program]
    except CannotTell:
        return []
    for words in programs:
        if words[:2] == ["qg", "worker"] or words[:3] == ["orca", "worktree", "create"]:
            label = worker_branch(words)
            if label:
                found.append((cwd, label, False))
    for run in runs:
        name, args = run.sub[0], run.sub[1:]
        if name in ("checkout", "switch"):
            found += [(run.here, c, False) for c in option_values(args, MOVING_CREATE_OPTIONS)]
        elif name == "branch":
            options = {a.split("=", 1)[0] for a in args if a.startswith("-")}
            words = positionals(args)
            if words and not options - BRANCH_PLAIN_CREATE_OPTIONS:
                found.append((run.here, words[0], False))
        elif name == "worktree" and args[:1] == ["add"]:
            created = option_values(args[1:], {"-b", "-B"})
            words = positionals(args[1:], WORKTREE_VALUE_OPTIONS)
            label = created[0] if created else words[1] if len(words) > 1 else Path(words[0]).name if words else None
            if label:
                found.append((run.here, label, False))
        elif name == "commit" and run.current:
            found.append((run.here, run.current, True))
    return found


def branch_nudge(command: str, cwd: Path, session: str) -> str | None:
    """The context asking a session to register the work it starts in a release repository with `qg rc propose`, at
    most once per session, project and branch (kept in the state directory like track's counters), only where a
    landing still needs registration: a landing branch that is not an `rc/` branch (landing_branch). A commit nudges
    only on a branch that is not registered (with no readable RC, one absent from the inbox). Never a denial."""
    targets = nudge_targets(command, cwd)
    directory = state_dir() if targets else None
    if directory is None:
        return None
    path = directory / f"{re.sub(r'[^A-Za-z0-9_-]', '_', session)}.branches.json"
    state, lines, changed = load_state(path), [], False
    for here, label, unregistered_only in targets:
        top = repo_top(here)
        if top is None or not has_release_branches(top) or RC_REF.search(label):
            continue
        project, branch = project_of(top), default_branch(top)
        if project is None or label == branch or label in state.get(str(project), []):
            continue
        if RC_REF.search(landing_branch(project)):
            continue
        state.setdefault(str(project), []).append(label)
        changed = True
        if unregistered_only:
            try:
                known = registered_branches(project)
            except UnreadableRc:
                known = entry_registrations(project)
            if label in known:
                continue
        lines.append(
            f"{project} releases through RCs: `{label}` is work the RC does not know of yet, and merging it into "
            f"{landing_branch(project)} is denied until it is registered. Register it now with "
            f"{propose_command(label)}."
        )
    if changed:
        save_state(directory, path, state, time.time())
    return " ".join(dict.fromkeys(lines)) or None


def with_context(decision: dict | None, text: str | None) -> dict | None:
    """decision with text joined to its PreToolUse context; a deny is returned as it is."""
    if not text or (decision and "permissionDecision" in decision["hookSpecificOutput"]):
        return decision
    if decision is None:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}
    output = decision["hookSpecificOutput"]
    output["additionalContext"] = f"{output['additionalContext']} {text}"
    return decision


def safe_name(text: str) -> str:
    """text with every character but letters, digits, `_` and `-` replaced by `_`, for a state file name."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", text)


def protected_tips(top: Path, branch: str) -> dict[str, str]:
    """The sha of the protected branch's local and origin refs in a repository, for each of them that exists."""
    tips = {}
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        resolved = git(top, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if resolved.returncode == 0:
            tips[ref] = resolved.stdout.strip()
    return tips


def mark_landings(tool_use_id: str, landings: list[tuple[Path, Path, str, str]]) -> None:
    """Keep, for the PostToolUse event of the same call, each landing the gate let through with the item or entry
    that registers it, when one does, and the protected tips before the line runs (LANDINGS_DIR/<tool_use_id>.json)."""
    marks = []
    for project, top, branch, name in dict.fromkeys(landings):
        registered = registered_branches(project).get(name)
        target = {registered[0]: registered[1]} if registered else {}
        tips = protected_tips(top, branch)
        marks.append({"project": str(project), "top": str(top), "branch": branch, "name": name, **target,
                      "tips": tips})
    LANDINGS_DIR.mkdir(parents=True, exist_ok=True)
    save_state(LANDINGS_DIR, LANDINGS_DIR / f"{safe_name(tool_use_id)}.json", {"landings": marks}, time.time())


def record_landings(event: dict) -> None:
    """After a Bash call whose landings the gate let through (mark_landings), append to the project's RC inbox
    `{"merged": <sha>, "branch": <b>, "item": N}` (or `"entry": M`, or neither for a branch nothing registers) for
    each landing that moved the protected branch, the sha read from git (the local tip, else origin's); a call with no
    mark costs one stat."""
    tool_use_id = str(event.get("tool_use_id") or "")
    path = LANDINGS_DIR / f"{safe_name(tool_use_id)}.json"
    if not tool_use_id or not path.exists():
        return
    marks = load_state(path).get("landings", [])
    path.unlink()
    for mark in marks:
        after = protected_tips(Path(mark["top"]), mark["branch"])
        moved = [sha for ref, sha in after.items() if mark["tips"].get(ref) != sha]
        if moved:
            target = {key: mark[key] for key in ("item", "entry") if key in mark}
            append_inbox(Path(mark["project"]), {"merged": moved[0], "branch": mark["name"], **target})


def creates_plain_branch(run: GitRun) -> bool:
    """Whether a git run only creates one branch that is not `rc/`, whatever its start point: git checkout -b,
    git switch -c, git branch NAME [START] or git worktree add -b NAME PATH [START]."""
    name, args = run.sub[0], run.sub[1:]
    options = {a.split("=", 1)[0] for a in args if a.startswith("-")}
    if name in ("checkout", "switch"):
        created = option_values(args, {"-b", "-c", "--create"})
        moving = options & {"-B", "-C", "--force-create", "--orphan", "--"}
        return len(created) == 1 and not moving and not is_rc_ref(created[0])
    if name == "branch":
        words = positionals(args)
        plain = not options - {"-t", "--track", "--no-track", "-q", "--quiet"}
        return plain and len(words) in (1, 2) and not is_rc_ref(words[0])
    if name == "worktree" and args[:1] == ["add"]:
        created = option_values(args[1:], {"-b"})
        return len(created) == 1 and "-B" not in options and not is_rc_ref(created[0])
    return False


def landing_words(name: str, args: list[str]) -> list[str] | None:
    """The positional arguments of a git merge, pull, push or fetch whose every option is one of LANDING_OPTIONS
    spelled out in full (a merge's -m/--message with its value too); None for any other subcommand, option, bundled
    short option, abbreviated long option or `--`."""
    safe = LANDING_OPTIONS.get(name)
    if safe is None:
        return None
    words, rest = [], list(args)
    while rest:
        word = rest.pop(0)
        if name == "merge" and word in ("-m", "--message"):
            if not rest:
                return None
            rest.pop(0)
        elif name == "merge" and word.startswith("--message="):
            continue
        elif word.startswith("-"):
            if word not in safe:
                return None
        else:
            words.append(word)
    return words


def rc_merge(run: GitRun, project: Path, rc: str) -> bool:
    """Whether a git run only merges branches, any branch, onto the open RC's branch rc, which an open RC cut at open
    records as its `branch`, each named literally and bringing something foreign (foreign_name), with only the
    options landing_words accepts: a merge, a pull of one ref from one remote with no pull.rebase or
    branch.<b>.rebase set, or a push or fetch of exactly one unforced `src:rc` refspec; False when the RCs cannot be
    read."""
    name, args = run.sub[0], run.sub[1:]
    words = landing_words(name, args)
    if words is None or not words or any(w.startswith("+") for w in words):
        return False
    if name == "pull":
        keys = ["pull.rebase", *([f"branch.{run.current}.rebase"] if run.current else [])]
        configured = [git(run.here, "config", "--get", key).stdout.strip() for key in keys]
        if len(words) != 2 or ":" in words[1] or any(value not in ("", "false") for value in configured):
            return False
    if name in ("push", "fetch"):
        source, colon, destination = words[-1].partition(":")
        if len(words) != 2 or not colon or not source or not is_branch_ref(destination, rc):
            return False
    landed = protected_landings(run, rc)
    if not landed or any(kind != "land" for kind, _ in landed):
        return False
    try:
        recorded = {front.get("branch") for front in rc_fronts(project) if front.get("cut_at_open") is True}
    except UnreadableRc:
        return False
    if rc not in recorded:
        return False
    names = [foreign_name(run, word, f"refs/heads/{rc}", rc) for _, word in landed]
    return all(name is not None and not NOT_LITERAL.search(name) for name in names)


def rc_landing_exempt(command: str, cwd: Path) -> bool:
    """Whether a Bash line's `rc/` writes are all exempt from the holder-only rule for `rc/` branches: the line splits
    (git_runs, line_runs), runs git only as plain commands in release repositories with no hidden word, GIT_CONFIG or
    `-c`/`--config-env`, and each git command that writes an `rc/` ref, names one or commits,
    merges, resets, rebases, pulls or pushes in a checkout on one, other than a read, is in a project whose open RC
    lives on its `rc/vNNN` (open_rc_branch) and either merges branches there (rc_merge) or creates a branch that is
    not `rc/` (creates_plain_branch). False when no git command touches `rc/`."""
    plain = code_text(command)
    if "GIT_CONFIG" in plain:
        return False
    try:
        runs = git_runs(command, cwd)
        gits = [run for run in line_runs(command) if run.program and Path(run.program[0]).name == "git"]
    except CannotTell:
        return False
    if len(runs) != len(gits) or len(re.findall(r"\bgit\b", plain)) != len(gits):
        return False
    if any(HIDDEN_WORD.search(w) for run in gits for w in code_words(run)):
        return False
    if any(git_config_values(run.program) for run in gits):
        return False
    touched = False
    for run in runs:
        on_rc = bool(run.current and RC_REF.search(run.current)) and run.sub[0] in RC_HEAD_GIT
        named = any(RC_MENTION.search(f" {word}") for word in run.sub)
        if run.sub[0] in GIT_READ_ONLY or not (on_rc or named or writes_rc_ref(run.sub)):
            continue
        touched = True
        top = repo_top(run.here)
        project = project_of(top) if top is not None else None
        rc = open_rc_branch(project) if project is not None else None
        if rc is None or not (creates_plain_branch(run) or rc_merge(run, project, rc)):
            return False
    return touched


def only_aborts_a_merge(command: str) -> bool:
    """Whether a Bash line is exactly `git merge --abort`, with no environment, global option or other command: it
    drops a merge that stopped on a conflict, or git refuses it when none is in progress, and writes no branch."""
    return code_text(command).strip() == "git merge --abort"


def stopped_rc_merge(directories: list[Path]) -> str | None:
    """The `rc/` branch of the first checkout in directories that is on one with a merge stopped on a conflict
    (MERGE_HEAD present), None when there is none."""
    for directory in directories:
        if on_rc_branch(directory) and git(directory, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
            return git(directory, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip()
    return None


def with_way_out(decision: dict | None, rc: str | None) -> dict | None:
    """A deny for completing a merge stopped on a conflict on the `rc/` branch rc, with the way out joined to its
    reason; any other decision as it is."""
    if rc is None or not decision or decision["hookSpecificOutput"].get("permissionDecision") != "deny":
        return decision
    output = decision["hookSpecificOutput"]
    output["permissionDecisionReason"] += (
        f" A landing on {rc} stopped on a conflict here, and it is never resolved on {rc}: run `git merge --abort` "
        f"(any session may), merge {rc} into your own branch, resolve the conflict there, check it with `qg lite` "
        f"and land it again; it then lands clean."
    )
    return decision


def rc_write_checkouts(command: str, cwd: Path, repos: list[Path]) -> list[Path]:
    """The checkouts a Bash line's git commands run in (git_runs), so a write is judged by the branch of the checkout it
    reaches, not the session's cwd; cwd and every repo the line visits when git_runs cannot tell, places fewer git
    commands than the line names, or the line runs any program but git, cd and read-only ones (one could run git
    from a string)."""
    try:
        runs = git_runs(command, cwd.resolve())
        programs = [Path(run.program[0]).name for run in line_runs(command) if run.program]
    except CannotTell:
        return [cwd, *repos]
    if not runs or any(name not in PLACED_LINE_PROGRAMS for name in programs):
        return [cwd, *repos]
    if len(re.findall(r"\bgit\b", code_text(command))) != len(runs):
        return [cwd, *repos]
    return [run.here for run in runs]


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
    """Whether the last non-empty paragraph of a message asks the operator whether to go on (LOOP_QUESTION)."""
    paragraphs = [part for part in PARAGRAPH_BREAK.split(message) if part.strip()]
    return bool(paragraphs) and LOOP_QUESTION.search(paragraphs[-1]) is not None


def stop_gate(event: dict) -> dict | None:
    """At Stop, block once when the seat holder of a release project ends its turn asking the operator about a step
    the seat can do itself: stop_hook_active is false, the session holds the cwd's seat (held_seat), the final message
    asks (asks_the_loop) and `qg rc next` says seat_can_do. Otherwise None, so the second stop in a row passes."""
    if event.get("stop_hook_active"):
        return None
    seat = held_seat(event)
    if seat is None:
        return None
    message = final_message(event)
    if message is None or not asks_the_loop(message):
        return None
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


def decide(event: dict) -> dict | None:
    """The hook's answer to one event, or None to let it through."""
    name = event.get("hook_event_name") or ("PreToolUse" if "tool_name" in event else None)
    if name == "UserPromptSubmit":
        texts = [FEATURE_NUDGE] if FEATURE_WORDS.search(event.get("prompt", "")) else []
        texts += holder_lines(event)
        if not texts:
            return None
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(texts)}}
    if name == "Stop":
        return stop_gate(event)
    if name == "PostToolUse":
        record_landings(event)
        return track(event, time.time())
    if name == "PostToolUseFailure":
        record_landings(event)
        return None
    if name != "PreToolUse":
        return None
    session = str(event.get("session_id") or "unknown")
    tool, tool_input, cwd = event.get("tool_name", ""), event.get("tool_input") or {}, event.get("cwd", ".")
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
    if tool == "Read":
        other = check_read(tool_input, cwd)
    elif tool == "Bash":
        other = check_bash(tool_input, cwd)
    elif tool == "mcp__claude-in-chrome__computer":
        other = check_screenshot(tool_input)
    return other or released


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
