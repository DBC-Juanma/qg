"""The generated plan: the commits since the base and the changed paths grouped by surface."""

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from qg import git, stages
from qg.config import Config

OTHER = "other"
PLAN_UNIT_CHARS = 3000
PLAN_FLOW = "plan:<short name>"
MAX_TOPICS = 12
OTHER_TOPIC = "other user-facing changes"
TOPIC_TITLE = re.compile(r"^### \d+\.[ \t]*(.+?)[ \t]*$", re.MULTILINE)
UNWALKABLE_MARKERS = re.compile(
    r"\b(?:manual|operator|operador)\b|real account|cuenta real", re.IGNORECASE
)
BOLD_SPAN = re.compile(r"\*\*([^*\n]+)\*\*")
GENERATED_TITLE = "# Plan generated from "
GIVEN_MARK = "## Plan given with --plan"
WALK_HEADING = re.compile(r"^(#{2,3})[ \t]+.*\b(?:walk|steps)\b.*$", re.IGNORECASE | re.MULTILINE)
FIRST_ITEM = re.compile(r"^1\.[ \t]", re.MULTILINE)
CRITERIA_HEADING = re.compile(
    r"^(#{2,3})[ \t]+.*\bacceptance criteria\b.*$", re.IGNORECASE | re.MULTILINE
)
ANY_HEADING = re.compile(r"^#{1,6}[ \t]", re.MULTILINE)
ROW_ID = r"[A-Z][A-Z0-9]*-\d+"
PLAN_ROW = re.compile(
    rf"^\|[ \t]*(?:\*\*([^*\s]+)\*\*|({ROW_ID})[ \t]*(?=\|)).*\|[ \t]*$", re.MULTILINE
)
LEADING_ROW_ID = re.compile(rf"^({ROW_ID})(?![\w-])", re.IGNORECASE)
SUBJECT_TYPE = re.compile(r"^\S+ (\w+)(?:\([^)]*\))?!?:")
QUIET_TYPES = frozenset({"test", "docs", "style", "chore", "ci", "build"})
QUIET_DIRS = frozenset({"tests", "__tests__", "e2e", "docs", "tasks", ".claude", ".qg", ".github"})
QUIET_GLOBS = ("*.md", "*.test.*", "*.spec.*", "test_*", "*_test.*", "*.snap")


@dataclass
class Topic:
    """One user-facing topic of a plan: the surface it belongs to and the commits that touch it."""

    name: str
    also: list[str] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)


def commit_section(repo: str, base: str, sha: str) -> str:
    """Returns the markdown listing the commits `base..sha` adds, one `<sha> <subject>` each."""
    lines = git.commit_log(repo, base, sha)
    body = "\n".join(lines) if lines else "(no commits)"
    return f"## Commits since {base[:12]}\n\n```\n{body}\n```\n"


def surface_section(cfg: Config, repo: str, base: str, sha: str) -> str:
    """Returns the markdown listing the changed paths grouped by the surface map's entries."""
    changed = git.paths_between(repo, base, sha)
    groups: list[tuple[str, list[str], list[str]]] = []
    claimed: set[str] = set()
    for entry in stages.surfaces(cfg, repo, sha):
        hit = stages.touches(entry, changed)
        if hit:
            claimed.update(hit)
            title = entry.flows[0] if entry.flows else ", ".join(entry.globs)
            groups.append((title, list(entry.flows[1:]), hit))
    rest = [name for name in changed if name not in claimed]
    lines = [f"## Changed paths ({len(changed)})", ""]
    for title, flows, hit in groups:
        lines += [f"### {title}", ""]
        lines += [f"- also covers: {flow}" for flow in flows]
        lines += [f"- `{name}`" for name in hit]
        lines.append("")
    if rest:
        lines += [f"### {OTHER}", ""] + [f"- `{name}`" for name in rest] + [""]
    return "\n".join(lines)


def _quiet_file(name: str) -> bool:
    """Tells whether a path is a test, document, task note or tooling file no user sees."""
    path = PurePosixPath(name)
    return bool(QUIET_DIRS.intersection(path.parts[:-1])) or any(
        fnmatch.fnmatchcase(path.name, glob) for glob in QUIET_GLOBS
    )


def _user_facing(subject: str, files: list[str]) -> bool:
    """Tells whether a commit can change what a user sees; quiet types and files cannot."""
    kind = SUBJECT_TYPE.match(subject)
    if kind and kind.group(1).casefold() in QUIET_TYPES:
        return False
    if subject.split(" ", 1)[-1].startswith("Revert"):
        return False
    return any(not _quiet_file(name) for name in files)


def unwalkable_topics(text: str) -> list[str]:
    """Returns the `### N.` topics marked manual, operator or real-account, each with where.

    A marker counts in the title, or in the body as a bold span (the `**Data:** **manual,
    operator**` convention); plain body words never do.
    """
    heads = list(TOPIC_TITLE.finditer(text))
    found = []
    for index, head in enumerate(heads):
        title = " ".join(head.group(1).split())
        end = heads[index + 1].start() if index + 1 < len(heads) else len(text)
        in_title = UNWALKABLE_MARKERS.search(title)
        in_body = next(
            (
                m
                for span in BOLD_SPAN.findall(text[head.end() : end])
                if (m := UNWALKABLE_MARKERS.search(span))
            ),
            None,
        )
        if in_title:
            found.append(f'{title} (the word "{in_title.group(0)}" is in the title)')
        elif in_body:
            found.append(f'{title} (the word "{in_body.group(0)}" is in bold in its body)')
    return found


def topics(cfg: Config, repo: str, base: str, sha: str) -> tuple[list[Topic], int]:
    """Groups the user-facing commits of `base..sha` into at most MAX_TOPICS topics.

    A heuristic over what each commit touches, with no model call: a commit joins the surface-map
    entry that matches most of its files, one that matches none joins OTHER_TOPIC, and a commit of
    a quiet type (test, docs, style, chore, ci, build, a revert) or touching only tests, documents
    and tooling is left out. When more than MAX_TOPICS remain, the smallest are merged into
    OTHER_TOPIC. Returns the topics, biggest first, and how many commits were left out.
    """
    entries = stages.surfaces(cfg, repo, sha)
    named: dict[str, Topic] = {}
    other = Topic(OTHER_TOPIC)
    quiet = 0
    for subject, files in git.commit_files(repo, base, sha):
        if not _user_facing(subject, files):
            quiet += 1
            continue
        scores = [len(stages.touches(entry, files)) for entry in entries]
        best = max(scores, default=0)
        if best == 0:
            other.commits.append(subject)
            continue
        entry = entries[scores.index(best)]
        name = entry.flows[0] if entry.flows else ", ".join(entry.globs)
        topic = named.setdefault(name, Topic(name, list(entry.flows[1:])))
        topic.commits.append(subject)
    ranked = sorted(named.values(), key=lambda t: (-len(t.commits), t.name))
    for extra in ranked[MAX_TOPICS - 1 :]:
        other.commits += extra.commits
    ranked = ranked[: MAX_TOPICS - 1] if len(ranked) >= MAX_TOPICS else ranked
    return ([*ranked, other] if other.commits else ranked), quiet


def topic_section(cfg: Config, repo: str, base: str, sha: str) -> str:
    """Returns the markdown of the topics the QA pass walks, one `plan:` flow each."""
    found, quiet = topics(cfg, repo, base, sha)
    lines = [
        f"## Topics to walk ({len(found)})",
        "",
        "The commits below were grouped by the surface their files touch. Each topic is one",
        f"`{PLAN_FLOW}` flow; walk no more than {MAX_TOPICS}.",
        f"{quiet} further commit(s) touch only tests, documents or tooling and need no walk.",
        "",
    ]
    for number, topic in enumerate(found, start=1):
        lines += [f"### {number}. {topic.name}", ""]
        lines += [f"- also covers: {flow}" for flow in topic.also]
        lines += [f"- `{subject}`" for subject in topic.commits]
        lines.append("")
    return "\n".join(lines)


def given_plan(text: str) -> str | None:
    """Returns the plan an operator gave, out of a plan.md in any shape: the text after the last
    GIVEN_MARK (however many times generate wrapped it), the text itself when it is no generated
    plan, None for a generated plan that holds none."""
    _, mark, rest = text.rpartition(GIVEN_MARK)
    if mark:
        return rest.strip()
    return None if text.startswith(GENERATED_TITLE) else text.rstrip()


def walk_section(text: str) -> str:
    """Returns what the QA agent walks in a plan: the section under the first `##` or `###`
    heading naming a walk or steps (Topics to walk, QA walk, QA steps, How to walk it), up to the
    next heading of its level or above; else the plan's first numbered list, up to the next
    heading; else its Acceptance criteria section; empty when there is none."""
    head = WALK_HEADING.search(text)
    if head:
        level = len(head.group(1))
        end = re.compile(rf"^#{{1,{level}}}[ \t]", re.MULTILINE).search(text, head.end())
        return text[head.start() : end.start() if end else len(text)].strip()
    first = FIRST_ITEM.search(text)
    if first:
        end = ANY_HEADING.search(text, first.end())
        return text[first.start() : end.start() if end else len(text)].strip()
    head = CRITERIA_HEADING.search(text)
    if head:
        level = len(head.group(1))
        end = re.compile(rf"^#{{1,{level}}}[ \t]", re.MULTILINE).search(text, head.end())
        return text[head.start() : end.start() if end else len(text)].strip()
    return ""


def plan_rows(text: str) -> dict[str, str]:
    """Returns the plan's table rows by the id that opens their first cell, each as its line
    without the outer pipes; the first row of an id wins. The id is bold and may be followed by
    a title in its cell (`| **R-1** title | ...`), or plain and alone in its cell when it has the
    shape of a row id, letters and digits, a hyphen and digits (`| R-2 | ...`): a header cell
    (`| id |`) or a longer id (`| F01-P1-AC01 |`) is no row."""
    rows: dict[str, str] = {}
    for found in PLAN_ROW.finditer(text):
        rows.setdefault(found.group(1) or found.group(2), found.group(0).strip().strip("|").strip())
    return rows


def row_title(ident: str, row: str) -> str:
    """Returns the title of plan row `row` (as `plan_rows` gives it) of id `ident`: its first
    cell without the id, or its second cell when the id is alone in the first."""
    cells = [" ".join(cell.split()) for cell in row.split("|")]
    first = cells[0].replace(f"**{ident}**", "").strip()
    first = "" if first == ident else first
    return first or (cells[1] if len(cells) > 1 else "")


def walk_headings(text: str) -> tuple[str, ...]:
    """Returns what the QA pass of a plan walks one `plan:` flow each: its `### N.` topic titles,
    or, when it has none, its table rows as `<id> <title>` (`plan_rows`, `row_title`)."""
    topics = tuple(" ".join(h.split()) for h in TOPIC_TITLE.findall(text))
    if topics:
        return topics
    rows = plan_rows(text)
    return tuple(f"{ident} {row_title(ident, row)}".strip() for ident, row in rows.items())


REAL_MARK = re.compile(r"(?<![\w-])real:[ \t]*`?([A-Za-z0-9][A-Za-z0-9_-]*)", re.IGNORECASE)
TABLE_LINE = re.compile(r"^\|.*\|[ \t]*$", re.MULTILINE)


def real_rows(text: str) -> dict[str, str]:
    """Returns the plan rows (`plan_rows`) marked `real: <service>` in their text, each id with
    its service in lower case: rows QA walks against the real service, never a twin."""
    return {
        ident: found.group(1).lower()
        for ident, row in plan_rows(text).items()
        if (found := REAL_MARK.search(row))
    }


def unread_real_rows(text: str) -> list[str]:
    """Returns the table lines marked `real: <service>` that `plan_rows` does not read (their
    id is not bold, `| **ID** |`), so QA would never be told they are real."""
    read = {found.group(0) for found in PLAN_ROW.finditer(text)}
    return [
        line.group(0).strip()
        for line in TABLE_LINE.finditer(text)
        if REAL_MARK.search(line.group(0)) and line.group(0) not in read
    ]


def generate(cfg: Config, repo: str, base: str, sha: str, explicit: str | None, source: str) -> str:
    """Builds plan.md: the commit log, then the explicit plan when one was given, else the paths.

    `source` says where the base came from, so the plan states what it was measured against. An
    explicit plan that is itself a generated plan.md is unwrapped first, so it is wrapped once.
    """
    title = [f"{GENERATED_TITLE}{source}", ""]
    if explicit is not None:
        explicit = given_plan(explicit)
    if explicit is not None:
        commits = commit_section(repo, base, sha)
        return "\n".join([*title, commits, GIVEN_MARK, "", explicit, ""])
    topic_text = topic_section(cfg, repo, base, sha)
    return "\n".join(
        [*title, topic_text, commit_section(repo, base, sha), surface_section(cfg, repo, base, sha)]
    )


TOPIC_HEADING = re.compile(r"^### \d+\. ", re.MULTILINE)
MINUTES_PER_TOPIC = 7
MIN_QA_MINUTES = 14
MAX_QA_MINUTES = 70
PLAN_CAP_FACTOR = 1.9


def qa_minutes(text: str) -> int | None:
    """Returns the QA pass's minutes for a plan with generated topics: 7 per topic plus 7 for the
    retests, 14 to 70. One agent walks each topic and pays its own sign-in and navigation.

    None when the plan has no generated topics (an explicit --plan, or none).
    """
    count = len(TOPIC_HEADING.findall(text))
    if not count:
        return None
    return round(min(max(MINUTES_PER_TOPIC * (count + 1), MIN_QA_MINUTES), MAX_QA_MINUTES))


def scale(text: str, configured_minutes: int) -> float:
    """Returns how much longer than its configured limit the QA agent may run for this plan.

    A plan with generated topics gets `qa_minutes` (turns grow in the same proportion). A plan
    with none falls back to its length, at most PLAN_CAP_FACTOR.
    """
    minutes = qa_minutes(text)
    if minutes is not None:
        return minutes / configured_minutes
    return min(1.0 + 0.5 * (len(text) // PLAN_UNIT_CHARS), PLAN_CAP_FACTOR)
