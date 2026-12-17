"""qg's review records and their key: no session writes them."""

import re
from pathlib import Path

from guard_common import (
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
    expanded,
    fans_out,
    line_runs,
    read_only,
    visited_directories,
    writes_named,
)

REVIEWS_WORD = re.compile(rf"(?<![\w.-])({re.escape(STATE_ROOT.name)}|\$\{{?QG_STATE_ROOT\}}?)/reviews(?![\w.-])")
STATE_WORD = re.compile(r"\.local/state|state/qg|QG_STATE_ROOT")
KEY_WORD = re.compile(r"(?<![A-Za-z0-9])key(?![A-Za-z0-9])")


def review_places(command: str, cwd: str) -> tuple[list[Path], list[str]]:
    """The directories a Bash line works in (cwd and every directory its cd/pushd visits; a sequence that cannot be
    followed counts as STATE_ROOT when the line names qg's state folder, fail closed) and its words, raw tokens
    included."""
    visited = visited_directories(command, cwd)
    unknown = [STATE_ROOT] if STATE_WORD.search(command) else []
    places = [Path(cwd), *(visited if visited is not None else unknown)]
    words = re.findall(r"[^\s'\"=;&|()<>`]+", command)
    return places, words


def writes_review_records(command: str, cwd: str) -> bool:
    """Whether a Bash line may write or delete a review record: writes_reviews reads it so, or a word or output target
    resolves, against any directory the line works in, to REVIEWS_DIR, a path inside it or REVIEW_KEY as an output
    target, or as a word of a command that is not read_only (a command that is not read_only run inside REVIEWS_DIR
    counts too); a line that does not split counts when it names `reviews` and works in STATE_ROOT or above."""
    if writes_reviews(command):
        return True
    places, words = review_places(command, cwd)
    try:
        runs = line_runs(command)
    except CannotTell:
        return "reviews" in command and any(under(STATE_ROOT, d) for d in places)
    def protected(word: str) -> bool:
        """Whether a word resolves, against a directory the line works in, to the records or the key."""
        return any(
            under(base / expanded(word), REVIEWS_DIR) or under(base / expanded(word), REVIEW_KEY) for base in places
        )

    inside = any(under(d, REVIEWS_DIR) for d in places)
    named = inside or any(protected(w) for w in words)
    for run in runs:
        if run.program and fans_out(run.words) and not read_only(run.program) and named:
            return True
        targets = [t for t in run.targets if t not in ("/dev/null", "-") and not t.isdigit()]
        if any(map(protected, targets)) or (inside and targets):
            return True
        if run.program and not read_only(run.program) and (inside or any(map(protected, run.program[1:]))):
            return True
    return False


def check_reviews(tool: str, tool_input: dict, cwd: str) -> dict | None:
    """Keep every session, subagents included, off qg's review records and their key: no Edit/Write under
    REVIEWS_DIR or to REVIEW_KEY and no Bash line that writes them (writes_review_records). `qg review` and `qg rc
    open` write the records."""
    if tool in WRITE_TOOLS:
        path = resolve(str(tool_input.get("file_path") or tool_input.get("notebook_path") or ""), cwd)
        if under(path, REVIEWS_DIR) or under(path, REVIEW_KEY):
            return reviews_denial()
        return None
    if tool != "Bash":
        return None
    command = str(tool_input.get("command", ""))
    if writes_review_records(command, cwd):
        return reviews_denial()
    return None


def reviews_denial() -> dict:
    """The deny decision for writing qg's review records, which only `qg review` and `qg rc open` write."""
    return deny(
        f"qg's review records under {REVIEWS_DIR} are written only by `qg review` (the review qg runs) and `qg rc "
        f"open`, signed with {REVIEW_KEY.name}; no session writes or deletes them, so a merge into `rc/vNNN` rests "
        f"on a review nobody hand-edited. Reading them always passes. Close a finding with a new commit and `qg review B`, or have the seat holder run "
        f"`qg review dismiss ID --why ...`."
    )


def writes_reviews(command: str) -> bool:
    """Whether a Bash line may write or delete qg's review records under REVIEWS_DIR (writes_named with
    REVIEWS_WORD): only `qg review` and `qg rc open` write them."""
    return writes_named(command, REVIEWS_WORD)
