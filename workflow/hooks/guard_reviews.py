"""qg's review records and their key: no session writes the records, reads the key or runs code
that imports qg.review."""

import glob as globmod
import os
import re
from pathlib import Path

from guard_common import (
    BODY_SHELLS,
    INTERPRETER,
    REVIEW_KEY,
    REVIEWS_DIR,
    STATE_ROOT,
    WRITE_TOOLS,
    CannotTell,
    deny,
    resolve,
    under,
)
from guard_shell import (
    executed_commands,
    expanded,
    line_runs,
    nameable,
    read_only,
    visited_directories,
    writes_named,
)

REVIEW_TEXT = re.compile(r"qg\.review\b|from\s+qg\s+import\b[^\n;]*\breview\b|qg/review\.py|review\.k" "ey")
REVIEW_CODE = re.compile(
    r"(?:^|[;\n]|-c\s*['\"])\s*(?:import\s+qg\.review\b|from\s+qg\.review\s+import\b|from\s+qg\s+import\b[^\n;]*\breview\b)"
    r"|open\([^)\n]*review\.key",
    re.M,
)
RECURSIVE_READERS = {"rg", "tar", "zip", "rsync"}
FIND_READS = {"-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"}
RECURSIVE_FLAGS = {"-r", "-R", "--recursive", "-a", "--archive", "--dereference-recursive"}
FLAG_READERS = {"grep", "egrep", "fgrep", "zgrep", "ag", "ack", "cp", "scp", "diff"}
SCRIPT_BYTES = 1 << 20
REVIEWS_WORD = re.compile(rf"(?<![\w.-])({re.escape(STATE_ROOT.name)}|\$\{{?QG_STATE_ROOT\}}?)/reviews(?![\w.-])")
STATE_WORD = re.compile(r"\.local/state|state/qg|QG_STATE_ROOT")
KEY_WORD = re.compile(r"(?<![A-Za-z0-9])key(?![A-Za-z0-9])")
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
    """Whether a Bash line may read REVIEW_KEY: it names `review.key`; or it says `key` as a word while naming or working in
    STATE_ROOT; or a glob word expands on disk to the key; or a recursive content reader (rg, tar, zip, rsync, find
    with -exec/-ok/-fprint, or FLAG_READERS with a recursive flag such as `grep -r`, `cp -r`) runs on STATE_ROOT or a
    directory above it (its path words, else the directory it works in)."""
    if "review.key" in command:
        return True
    places, words = review_places(command, cwd)

    def bases(word: str) -> list[Path]:
        """The directories a word resolves to: itself when absolute, else against each working directory."""
        text = expanded(word)
        return [Path(text)] if text.startswith("/") else [d / text for d in places]

    if KEY_WORD.search(command) and any(under(b, STATE_ROOT) for w in words for b in bases(w)):
        return True
    key = os.path.realpath(REVIEW_KEY)
    for word in words:
        dynamic = re.search(r"[{`]", word)
        if dynamic and any(under(STATE_ROOT, b) or under(b, STATE_ROOT) for b in bases(re.split(r"[{`]", word)[0] or ".")):
            return True
        if re.search(r"[*?\[{]", word) and any(
            os.path.realpath(hit) == key for base in bases(word) for hit in globmod.glob(str(base), recursive=True)
        ):
            return True
    for program in executed_commands(command):
        name = Path(program[0]).name if program else ""
        finds = name == "find" and FIND_READS & set(program[1:])
        flagged = name in FLAG_READERS and RECURSIVE_FLAGS & set(program[1:])
        if not program or not (name in RECURSIVE_READERS or finds or flagged):
            continue
        named = [b for w in program[1:] if not w.startswith("-") and nameable(w) for b in bases(w) if b.is_dir()]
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
    if REVIEW_TEXT.search(command):
        return True
    places, _ = review_places(command, cwd)
    for words in runners:
        for word in words[1:]:
            if word.startswith("-") or not nameable(word):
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


def writes_reviews(command: str) -> bool:
    """Whether a Bash line may write or delete qg's review records under REVIEWS_DIR (writes_named with
    REVIEWS_WORD): only `qg review` and `qg rc open` write them."""
    return writes_named(command, REVIEWS_WORD)
