"""The merge gate: the git runs a line makes, the landings they make on the protected branch, the
review and READY each one needs, the merges into rc/ any session may make, branch nudges and
landing records."""

import functools
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from guard_actions import (
    commit_outside_releases,
    is_rc_ref,
    names_branch,
    on_rc_branch,
    writes_rc_ref,
)
from guard_common import (
    BRANCH_LIST_OPTIONS,
    GIT_NON_REF_WRITING,
    GIT_READ_ONLY,
    GIT_VALUE_OPTIONS,
    HIDDEN_WORD,
    LANDING_GIT,
    NOT_LITERAL,
    RC_MENTION,
    RC_REF,
    REVIEW_KEY,
    REVIEWS_DIR,
    STATE_ROOT,
    TRACK_OPTIONS,
    CannotTell,
    UnreadableRc,
    current_branch,
    deny,
    git,
    load_state,
    repo_top,
    resolve,
    safe_name,
    save_state,
    state_dir,
)
from guard_rc import (
    append_inbox,
    canonical_repo,
    closed_rc_refusal,
    entry_registrations,
    landing_branch,
    open_rc_branch,
    propose_command,
    rc_branches,
    rc_fronts,
    ready_shas,
    registered_branches,
    uncut_rc,
)
from guard_seats import (
    default_branch,
    has_release_branches,
    project_of,
    protected_source,
    seat_holder,
)
from guard_shell import (
    code_text,
    code_words,
    command_paths,
    git_config_values,
    line_runs,
    literal,
    marked_backticks,
    option_values,
    positionals,
    shell_commands,
    shell_text,
    shell_tokens,
    token_runs,
    visited_directories,
)

SUGGESTIONS = ("simplify", "rules")
LANDINGS_DIR = STATE_ROOT / "rc-landings"
RC_HEAD_GIT = {"push", "commit", "reset", "merge", "cherry-pick", "rebase", "revert", "am", "pull"}
MERGING_OPTIONS = {"--no-ff", "--ff-only", "--ff", "--squash", "-q", "--quiet", "--no-edit", "--log", "--no-log",
                   "--stat", "--no-stat"}
LANDING_OPTIONS = {
    "merge": MERGING_OPTIONS,
    "pull": MERGING_OPTIONS | {"--no-rebase"},
    "push": {"-q", "--quiet", "-v", "--verbose"},
    "fetch": {"-q", "--quiet", "-v", "--verbose"},
}
PLACED_LINE_PROGRAMS = {"git", "cd", "echo", "printf", "true", "pwd", "ls", "cat"}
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


@dataclass
class GitRun:
    """One git command a Bash line runs: the checkout it runs in, the branch that checkout is on at that point of the
    line (None when detached or unknown), and its subcommand with the arguments."""

    here: Path
    current: str | None
    sub: list[str]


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
