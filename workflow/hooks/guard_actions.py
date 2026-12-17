"""What a Bash line does to release state: rc/ branch writes, remote refs, deploys, writes to
releases/ files, and the paths a line lands with its commits."""

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from guard_common import (
    BODY_SHELLS,
    BRANCH_LIST_OPTIONS,
    DYNAMIC,
    GIT_CONFIG_GLOBALS,
    GIT_NON_REF_WRITING,
    GIT_READ_ONLY,
    GIT_REMOTE_REFS,
    GIT_VALUE_OPTIONS,
    HIDDEN_WORD,
    LANDING_GIT,
    NOT_LITERAL,
    PLAIN_BRANCH,
    RC_MENTION,
    RC_OPEN_SUBCOMMANDS,
    RC_REF,
    TRACK_OPTIONS,
    CannotTell,
    git,
    repo_top,
)
from guard_seats import default_branch, names_seats, protected_verify
from guard_shell import (
    Run,
    code_text,
    code_words,
    executed_commands,
    git_config_values,
    git_subcommand,
    line_runs,
    literal,
    open_rc_line,
    option_values,
    positionals,
    qg_arguments,
    raw_commands,
    rc_subcommand,
    read_only,
    redirected_commands,
    shell_commands,
    shell_text,
    shell_tokens,
    token_runs,
    unwrapped,
)

ORIGIN_HEAD_TEXT = re.compile(r"origin/HEAD|refs/remotes|--stdin|set-head")
BRANCH_MODE_OPTIONS = {
    "-m", "-M", "--move", "-c", "-C", "--copy", "-d", "-D", "--delete", "-f", "--force", "--set-upstream-to", "-u",
    "--track", "-t", "--unset-upstream", "--edit-description",
}
BRANCH_READ_OPTIONS = {"--list", "-l", "-a", "--all", "-r", "--remotes", "--show-current"}
CREATE_BRANCH_OPTIONS = {"-b", "-B", "-c", "-C", "--orphan", "--create", "--force-create"}
RC_LINE_GIT_WRITE = re.compile(
    r"\bgit\b.*(\b(push|branch|update-ref|config|switch|checkout|worktree|tag|symbolic-ref|fetch|pull)\b|-c\s*alias\.)",
    re.S,
)
GIT_SAFE_GLOBALS = {"-C", "--git-dir", "--work-tree", "--no-pager"}
GIT_SAFE_VALUE_GLOBALS = {"-C", "--git-dir", "--work-tree"}
RC_CONFIG = re.compile(
    r"(?<!\w)rc/|alias\.|include|pushurl|push\.default|remote\.\S*\.(push|mirror|fetch)\b", re.I
)
HIDDEN_ARGUMENT = re.compile(r"['\"$`\\{}*?\[~]|\bxargs\b|--stdin")
DETACHED_WORKTREE_OPTIONS = {"-q", "--quiet", "-d", "--detach", "-f", "--force"}
PUSH_SAFE_OPTIONS = {
    "-u", "--set-upstream", "-f", "--force", "--force-with-lease", "--force-if-includes", "-q", "--quiet", "-v",
    "--verbose", "--no-verify", "--dry-run", "-n", "--porcelain", "--progress", "--atomic", "-o", "--push-option",
}
RC_REF_WRITING_SUBCOMMANDS = {
    "push", "fetch", "pull", "update-ref", "branch", "switch", "checkout", "worktree", "tag", "symbolic-ref", "config",
}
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
STAGING_GIT = ("add", "stage", "rm", "mv")
INDEX_REWRITING_GIT = {"restore", "reset", "stash", "update-index", "read-tree", "merge", "pull", "rebase"}
COMMIT_VALUE_OPTIONS = {
    "--message", "--file", "--reuse-message", "--reedit-message", "--fixup", "--squash", "--template", "--author",
    "--date", "--cleanup", "--trailer",
}
COMMIT_LINE_PROGRAMS = {"cd", "echo", "printf", "true", ":", "cat", "head", "tail", "grep", "wc", "ls", "pwd", "date"}
READ_GIT = {*STAGING_GIT, "commit", "checkout", *INDEX_REWRITING_GIT, *GIT_READ_ONLY, "push", "fetch", "switch"}
GLOB = re.compile(r"[*?\[]")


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


def on_rc_branch(directory: Path) -> bool:
    """Whether the checkout at directory is on an rc/ branch, so commit, reset, merge, rebase or push there write it."""
    return git(directory, "symbolic-ref", "--short", "-q", "HEAD").stdout.startswith("rc/")


def is_release_file(path: str) -> bool:
    """Whether a path names a release file, releases/rc-v<name>.md."""
    return bool(re.search(r"(^|/)releases/rc-v[^/]*\.md$", path))


def is_rc_ref(word: str) -> bool:
    """Whether a ref or refspec side names an rc/ branch in any spelling: `rc/x`, `+rc/x`, `heads/rc/x`, `refs/rc/x`,
    `refs/heads/rc/x` or `origin/rc/x`."""
    return RC_REF.search(word.lstrip("+")) is not None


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
    of releases/ is ordinary. Each command is judged on its own words (`cd` followed): a risky_write redirection
    target, or a command that is not read_only (a copy whose destination is no release file, copies_out, counts as
    read_only) whose own arguments name a release file (names_releases), are a risky_write, hold releases/rc-v, a
    glob or `$` under releases/, or a `..` after releases/ (RELEASES_INSIDE), and `ln` naming a
    path under releases/ or holding `rc-v`, write one. A command whose program starts with `#` (a comment the parser
    kept, inside a heredoc an interpreter reads) runs nothing: only its redirections count. A line that does not
    split writes one when it mentions a release file (RELEASES_INSIDE) or both `releases` and an `rc-v` that does not
    start a deeper doc's name such as rc-v005-scope-design.md (RC_MENTIONED)."""
    try:
        runs = line_runs(command)
    except CannotTell:
        return RELEASES_INSIDE.search(command) is not None or ("releases" in command and RC_MENTIONED.search(command)
                                                                is not None)
    directory = cwd
    for run in runs:
        if run.program[:1] in (["cd"], ["pushd"]) and len(run.program) > 1:
            directory = os.path.join(directory, os.path.expanduser(run.program[1]))
            continue
        for target in run.targets:
            if target in ("/dev/null", "-") or target.isdigit():
                continue
            if risky_write(target, directory):
                return True
        program = run.program
        if not program or read_only(program) or program[0].startswith("#") or copies_out(program, directory):
            continue
        arguments = code_words(Run(program, program, [], []))[1:]
        if any(names_releases(a, directory) or risky_write(a, directory) or RELEASES_INSIDE.search(a) for a in arguments):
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
