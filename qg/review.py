"""The review a branch needs before it merges into the open RC's `rc/vNNN`.

`qg review BRANCH` starts one confined headless Claude Code, never the coder's session, on the
branch's diff against the rc tip: correctness, simplification and the project's rules (CLAUDE.md
and `.claude/skills/*/SKILL.md`, read from the rc tip). qg adds the twin check of verify.json
`twins` and carries the items the coder declared open with `qg rc open`. Each reviewed sha has one
record, `STATE_ROOT/reviews/<repo_key>/<sha>.json`, outside the repository; the guard lets a branch
merge into `rc/vNNN` only when the record of its tip is reviewed and every finding in it but the
SUGGESTIONS (simplify, rules) is dismissed. A finding closes when a later review says it is gone,
or by `qg review dismiss` with a reason, run by the release seat's holder; a twin finding only by
a branch that no longer touches both sides. The first review of a branch reports every problem; a
later one reports new findings only in what changed since the last review, so the loop converges.
Every record carries an HMAC under REVIEW_KEY, which qg and the guard check: a record written by
hand never counts.
"""

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from qg import affected, config, conformance, git, jail, paths, proc, qa, settings
from qg import agent as agents
from qg.sandbox import base_env
from qg.util import atomic_write, die, fill, now_iso
from qg.verifier import checkout

PROMPT_FILE = Path(__file__).with_name("review_prompt.md")
FIRST_SCOPE = (
    "This is the branch's first review: report every problem now. A later review of this branch "
    "judges only what changes after this one, so a problem you leave out now is not reported later."
)
RESCOPE = (
    "This branch was reviewed before at {prior}, and everything that review saw was judged then. "
    "`delta.patch` holds what changed since, `git diff {prior}..{sha}` in the files this branch "
    "changes. Report new findings only about code `delta.patch` adds or changes, or what that code "
    "breaks; a problem in code the earlier review already saw is not a new finding."
)
TOOLS = "Read,Glob,Grep"
REVIEW_MINUTES = 60
REVIEW_LEAST_MINUTES = 15
REVIEWED_KINDS = ("correctness", "simplify", "rules")
SUGGESTIONS = ("simplify", "rules")
DECLARED = "declared"
TWIN = "twin"
CONFORMANCE = conformance.KIND
PRESENT = "present"
RESOLVED = "resolved"
CLAUDE_MD = "CLAUDE.md"
SKILLS = ".claude/skills"
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["earlier", "findings"],
    "properties": {
        "earlier": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "verdict", "where"],
                "properties": {
                    "id": {"type": "string"},
                    "verdict": {"enum": [PRESENT, RESOLVED]},
                    "where": {"type": "string"},
                },
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "file", "line", "what", "why"],
                "properties": {
                    "kind": {"enum": list(REVIEWED_KINDS)},
                    "file": {"type": "string"},
                    "line": {"type": ["integer", "null"]},
                    "what": {"type": "string"},
                    "why": {"type": "string"},
                },
            },
        },
    },
}


@dataclass
class Finding:
    """One finding of a review record: its id, kind (correctness, simplify, rules, declared or
    twin), file and line, what is wrong and why; `dismissed` holds the reason it was dismissed with,
    None while it is open; `item` is the RC item a declared one belongs to."""

    id: str
    kind: str
    file: str
    line: int | None
    what: str
    why: str
    dismissed: str | None = None
    dismissed_at: str | None = None
    item: int | None = None


@dataclass
class Record:
    """The review of one sha of a branch: the rc branch and tip it was measured against, their
    merge base, whether a review ran (false while it holds only declared items), when, its cost,
    its findings, the reviewer's verdict on each earlier finding, and why the agent was skipped."""

    sha: str
    branch: str
    rc: str
    rc_tip: str
    base: str
    reviewed: bool
    at: str
    cost_usd: float | None
    findings: list[Finding]
    verdicts: dict[str, dict[str, str]] = field(default_factory=dict)
    skipped: str = ""


def _dir(repo: str) -> Path:
    """Returns the review folder of the repository owning checkout `repo`."""
    return paths.reviews_dir(git.canonical_repo(repo))


def load(repo: str, sha: str) -> Record | None:
    """Returns the review record of `sha` in the repository of `repo`, None when there is none."""
    path = _dir(repo) / f"{sha}.json"
    return _parse(path) if path.is_file() else None


def _key() -> bytes:
    """Returns the key review records are signed with, creating it (mode 0600) on first use."""
    if not paths.REVIEW_KEY.is_file():
        paths.REVIEW_KEY.parent.mkdir(parents=True, exist_ok=True)
        draft = paths.REVIEW_KEY.with_name(f".{paths.REVIEW_KEY.name}.{os.getpid()}")
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secrets.token_hex(32))
        with contextlib.suppress(FileExistsError):
            os.link(draft, paths.REVIEW_KEY)
        draft.unlink()
    return paths.REVIEW_KEY.read_bytes()


def signature(body: dict[str, Any]) -> str:
    """Returns the HMAC-SHA256 of a record's fields as canonical JSON (sorted keys, no spaces), the
    form the guard checks too."""
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(_key(), text.encode(), hashlib.sha256).hexdigest()


def _parse(path: Path) -> Record:
    """Returns the record stored at `path`; exits when its signature does not match."""
    raw = json.loads(path.read_text())
    given = raw.pop("hmac", "")
    if not hmac.compare_digest(str(given), signature(raw)):
        die(f"{path} does not carry qg's signature: it was written by hand and counts for nothing")
    raw["findings"] = [Finding(**item) for item in raw["findings"]]
    return Record(**raw)


def save(repo: str, record: Record) -> Path:
    """Writes `record`, signed, as `<sha>.json` in the review folder of `repo`; returns its path."""
    path = _dir(repo) / f"{record.sha}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = asdict(record)
    signed = {**body, "hmac": signature(body)}
    atomic_write(path, json.dumps(signed, indent=2, ensure_ascii=False) + "\n")
    return path


def records(repo: str) -> list[Record]:
    """Returns every review record of the repository of `repo`, oldest first."""
    folder = _dir(repo)
    found = [_parse(path) for path in folder.glob("*.json")] if folder.is_dir() else []
    return sorted(found, key=lambda record: record.at)


def open_findings(record: Record) -> list[Finding]:
    """Returns the findings of `record` nobody dismissed."""
    return [finding for finding in record.findings if finding.dismissed is None]


def blocking(record: Record) -> list[Finding]:
    """Returns the open findings of `record` that hold a merge: all but the SUGGESTIONS, which are
    written down in the RC TODO."""
    return [finding for finding in open_findings(record) if finding.kind not in SUGGESTIONS]


def clean(record: Record | None) -> bool:
    """Tells whether `record` is a review that ran and has no `blocking` finding: what the merge
    gate asks of the record of a branch's tip."""
    return record is not None and record.reviewed and not blocking(record)


def shortfall(repo: str, sha: str, shipped: str) -> str:
    """Returns why the review of commit `sha` does not prove what `sha` adds to the deployed
    `shipped`: none ran, a `blocking` finding is open, or it measured from a commit `shipped` does
    not hold; empty when it does."""
    record = load(repo, sha)
    if record is None or not record.reviewed:
        return f"no `qg review` of {sha[:12]}"
    left = blocking(record)
    if left:
        return f"the review of {sha[:12]} has findings open: {', '.join(f.id for f in left)}"
    if not git.is_ancestor(repo, record.base, shipped):
        return f"the review measured from {record.base[:12]}, past the last deploy {shipped[:12]}"
    return ""


def _rc(repo: str) -> tuple[str, str]:
    """Returns the open RC's `rc/vNNN` and its tip sha; exits when the open RC lives on none."""
    ref = config.open_ref(repo)
    name = ref.removeprefix("refs/heads/")
    if not config.RC_BRANCH.fullmatch(name):
        die(
            f"{repo} has no RC open on an rc/vNNN branch: `qg review` measures a branch against one"
        )
    return name, git.resolve_commit(repo, ref)


def twin_findings(repo: str, base: str, sha: str, twins: tuple[config.Twin, ...]) -> list[Finding]:
    """Returns one twin finding per service of `twins` whose twin globs and code globs both match
    a path `base..sha` changes: a test against a twin changed in the same branch proves nothing."""
    changed = git.paths_between(repo, base, sha)
    found = []
    for twin in twins:
        touched = affected.touching(changed, twin.twin)
        used = affected.touching(changed, twin.code)
        if touched and used:
            found.append(
                Finding(
                    f"{sha[:7]}-twin-{twin.service}",
                    TWIN,
                    touched[0],
                    None,
                    f"the branch changes the twin of {twin.service} and the code that uses it: "
                    f"cambia el twin de {twin.service} en su propio item",
                    f"twin: {', '.join(touched)}; code: {', '.join(used)}. A test that passes "
                    f"against a twin changed in the same branch proves nothing about the real "
                    f"service, so no one dismisses this: take the twin change out of this branch",
                )
            )
    return found


def _rules(repo: str, tip: str) -> dict[str, str]:
    """Returns the project's rules at rc tip `tip`, keyed by the name the reviewer reads them
    under: `CLAUDE.md` and `skills/<name>/SKILL.md` for each `.claude/skills/<name>/SKILL.md`."""
    listed = git.out(repo, "ls-tree", "-r", "--name-only", tip, "--", CLAUDE_MD, SKILLS)
    found = {}
    for name in listed.splitlines():
        parts = name.split("/")
        skill = name.startswith(SKILLS + "/") and len(parts) == 4 and parts[-1] == "SKILL.md"
        if name == CLAUDE_MD or skill:
            found[name.removeprefix(".claude/")] = git.out(repo, "show", f"{tip}:{name}")
    return found


def _earlier(repo: str, branch: str, sha: str, rc_tip: str) -> list[Finding]:
    """Returns the findings a review of `sha` must answer: every finding, dismissed ones too, of the
    records of the branch's own commits (a sha that is an ancestor of `sha` and not yet in
    `rc_tip`, or a record of the same branch name, so neither a rename nor a rebase alone drops
    one) and of `sha`'s own record, but those a review already found resolved; twin findings left
    out since qg checks them again, and conformance findings, judged afresh; one per id, the
    newest copy."""
    related = _related(repo, branch, sha, rc_tip)
    resolved = _resolved(related)
    fresh = (TWIN, CONFORMANCE)
    held = [f for r in related for f in r.findings if f.kind not in fresh and f.id not in resolved]
    return list({f.id: f for f in held}.values())


def _related(repo: str, branch: str, sha: str, rc_tip: str) -> list[Record]:
    """Returns the records of `sha` and of the branch's own commits, oldest first: a sha that is
    an ancestor of `sha` and not yet in `rc_tip`, or a record of the same branch name."""
    return [
        r
        for r in records(repo)
        if r.sha == sha
        or (
            not git.is_ancestor(repo, r.sha, rc_tip)
            and (r.branch == branch or git.is_ancestor(repo, r.sha, sha))
        )
    ]


def _unjudged(repo: str, branch: str, sha: str, rc_tip: str) -> list[Finding]:
    """Returns the conformance findings of the newest reviewed record of the branch's own commits
    (a record holding only declared items is no review), kept open when the judge does not run on
    `sha`: a rename or an RC edit never clears them. A skipped judge carries them on, so the
    newest review holds every one still open."""
    reviewed = [r for r in _related(repo, branch, sha, rc_tip) if r.reviewed]
    return [f for f in reviewed[-1].findings if f.kind == CONFORMANCE] if reviewed else []


def _prior(repo: str, branch: str, sha: str, rc_tip: str) -> str | None:
    """Returns the sha of the newest reviewed record of the branch's own commits that is an
    ancestor of `sha`: the review a re-review judges the change since. None on a first review."""
    reviewed = [
        r.sha
        for r in _related(repo, branch, sha, rc_tip)
        if r.reviewed and r.sha != sha and git.is_ancestor(repo, r.sha, sha)
    ]
    return reviewed[-1] if reviewed else None


def _resolved(among: list[Record]) -> set[str]:
    """Returns the ids of the findings a review of `among` found resolved."""
    return {fid for r in among for fid, said in r.verdicts.items() if said["verdict"] == RESOLVED}


def _workspace(
    repo: str, record: Record, earlier: list[Finding], work: Path, prior: str | None
) -> tuple[Path, dict[str, str], str, list[str]]:
    """Writes the reviewer's read-only folder `work`/in: diff.patch, rules/, earlier.json and, when
    the branch was reviewed before at `prior`, delta.patch: what changed since then in the files the
    branch changes. Returns it with the rules, the diff and the changed paths."""
    shutil.rmtree(work / "in", ignore_errors=True)
    inside = work / "in"
    (inside / "rules").mkdir(parents=True)
    diff = git.diff_between(repo, record.base, record.sha)
    atomic_write(inside / "diff.patch", diff)
    rules = _rules(repo, record.rc_tip)
    for name, text in rules.items():
        target = inside / "rules" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    shown = [asdict(f) for f in earlier]
    atomic_write(inside / "earlier.json", json.dumps(shown, indent=2, ensure_ascii=False) + "\n")
    files = git.paths_between(repo, record.base, record.sha)
    if prior is not None:
        atomic_write(inside / "delta.patch", git.diff_between(repo, prior, record.sha, files))
    return inside, rules, diff, files


def render_prompt(
    record: Record,
    inside: Path,
    src: Path,
    rules: dict[str, str],
    diff: str,
    files: list[str],
    earlier: list[Finding],
    prior: str | None = None,
) -> str:
    """Fills review_prompt.md for the review of `record` with its folders, rules, diff size,
    changed files, the earlier findings to answer and the scope of new findings: the whole diff
    on a first review, only what changed since `prior` on a re-review."""
    return fill(
        PROMPT_FILE.read_text(),
        {
            "rc": record.rc,
            "branch": record.branch,
            "sha": record.sha,
            "base": record.base,
            "rc_tip": record.rc_tip,
            "src": str(src),
            "work": str(inside),
            "diff_lines": str(diff.count("\n")),
            "rules": ", ".join(f"`rules/{name}`" for name in rules) or "none: the project has none",
            "count": str(len(files)),
            "files": "\n".join(f"- {name}" for name in files),
            "scope": RESCOPE.format(prior=prior, sha=record.sha) if prior else FIRST_SCOPE,
            "earlier": (
                f"`earlier.json` holds {len(earlier)}: answer every one."
                if earlier
                else "`earlier.json` is empty: `earlier` stays an empty list."
            ),
        },
    )


def _ask(
    record: Record, inside: Path, src: Path, prompt: str, schema: dict[str, Any] = SCHEMA
) -> tuple[dict[str, Any], float | None]:
    """Runs the confined reviewer: read and search tools only, `inside` its read-only working
    directory, `src` the read-only checkout. Returns its structured answer and cost; exits when
    it could not start, ended badly or left no answer. The reviewer gets REVIEW_MINUTES, or the
    time the live login covers when that is shorter and at least REVIEW_LEAST_MINUTES."""
    work = inside.parent
    claude = jail.claude_binary()
    home = work / "home"
    out, err = work / "output.json", work / "agent.log"

    def renew(seconds: float) -> None:
        """Renews the live login outside the jail until it covers `seconds`."""
        jail.ensure_login(claude, base_env(), seconds)

    try:
        renew(REVIEW_LEAST_MINUTES * 60.0 + jail.LOGIN_MARGIN_SECONDS)
        budget = min(REVIEW_MINUTES * 60.0, jail.login_left() - jail.LOGIN_MARGIN_SECONDS)
        jail.prepare_home(home, budget + jail.REFRESH_WINDOW_SECONDS)
        paths.NPM.mkdir(parents=True, exist_ok=True)
        inner = [
            *agents.claude_command(claude, prompt, None, None, src, TOOLS),
            "--json-schema",
            json.dumps(schema),
        ]
        command = jail.command(
            inner,
            workdir=inside,
            writable=[],
            workdir_writable=False,
            home=home,
            tools=settings.load(),
            claude=claude,
            npm_cache=paths.NPM,
            readable=(src,),
        )
        try:
            run = qa.retry_on_usage_limit(
                lambda seconds, _resumed: qa.run_agent(
                    command,
                    cwd=inside,
                    env=base_env(),
                    out=out,
                    err=err,
                    timeout=seconds,
                    ledger=work / "usage.jsonl",
                ),
                home=home,
                budget=budget,
                out=out,
                err=err,
                renew=renew,
            )
        finally:
            jail.discard_home(home)
    except (jail.JailError, proc.AccountFailure, settings.SettingsError) as exc:
        die(f"the review of {record.sha[:7]} could not start: {exc}")
    result = qa.read_result(out)
    problems = qa.agent_problems(
        run, result, max_turns=None, max_cost_usd=None, limit=budget, err=err, who="review agent"
    )
    if problems:
        die(f"the review of {record.sha[:7]} wrote no record: {'; '.join(problems)}; see {out}")
    answer = result.get("structured_output") if result else None
    if not isinstance(answer, dict):
        die(f"the review of {record.sha[:7]} wrote no record: no structured answer in {out}")
    return answer, qa.cost_of(result)


def _merge(
    answer: dict[str, Any], earlier: list[Finding], sha: str
) -> tuple[list[Finding], dict[str, str]]:
    """Returns the findings of the new record and the verdicts on the earlier ones: an earlier
    finding stays open unless the reviewer answered RESOLVED for its id; each keeps its id. New
    findings get ids `<sha7>-<n>`. Exits, writing no record, unless the answer gives exactly one
    verdict for each earlier id and none for another."""
    said = {verdict["id"]: verdict for verdict in answer["earlier"]}
    asked = {finding.id for finding in earlier}
    if len(said) != len(answer["earlier"]) or set(said) != asked:
        missing, extra = sorted(asked - set(said)), sorted(set(said) - asked)
        die(
            f"the review did not answer each earlier finding once (missing {missing or 'none'}, "
            f"unknown {extra or 'none'}, {len(answer['earlier'])} answers): no record"
        )
    kept = [finding for finding in earlier if said[finding.id]["verdict"] != RESOLVED]
    new = [
        Finding(f"{sha[:7]}-{n}", got["kind"], got["file"], got["line"], got["what"], got["why"])
        for n, got in enumerate(answer["findings"], 1)
    ]
    verdicts = {fid: {"verdict": v["verdict"], "where": v["where"]} for fid, v in said.items()}
    return [*kept, *new], verdicts


def review(repo: str, branch: str | None) -> tuple[Record, bool]:
    """Returns the review record of the tip of `branch` (default: the checkout's branch) measured
    against the open RC's `rc/vNNN`, and whether this call ran it. A tip that already has a
    review is shown, never reviewed again. A twin finding skips the agent: the branch is cut again
    anyway. Exits when there is nothing to review or the reviewer fails; a failed review writes
    no record."""
    name = branch or git.branch_of(repo, "HEAD")
    if name == "detached":
        die("the checkout is on no branch: name the branch, `qg review BRANCH`")
    sha = git.tip_of_branch(repo, name)
    if sha is None:
        die(f"{name} is no local branch of {repo}")
    rc, tip = _rc(repo)
    if name == rc:
        die(f"{name} is the open RC's branch: review the branches that merge into it")
    base = git.merge_base(repo, tip, sha)
    if base == sha:
        die(f"{name} at {sha[:7]} adds nothing to {rc}: it is already there")
    own = load(repo, sha)
    if own is not None and own.reviewed:
        return own, False
    record = Record(sha, name, rc, tip, base, True, now_iso(), None, [])
    earlier = _earlier(repo, name, sha, tip)
    twins = twin_findings(repo, base, sha, config.load(repo, sha).config.twins)
    if twins:
        record.findings = [*earlier, *_unjudged(repo, name, sha, tip), *twins]
        record.skipped = "twin: the branch is cut again before a review is worth its cost"
        save(repo, record)
        return record, True
    work = _dir(repo) / "work" / sha
    prior = _prior(repo, name, sha, tip)
    inside, rules, diff, files = _workspace(repo, record, earlier, work, prior)
    asked = conformance.inputs(repo, name, tip)
    with checkout(repo, sha, work / "src") as src:
        prompt = render_prompt(record, inside, src, rules, diff, files, earlier, prior)
        answer, record.cost_usd = _ask(record, inside, src, prompt)
        judged = conformance.judge(
            repo,
            name,
            sha,
            base,
            tip,
            inside,
            src,
            asked,
            lambda text, schema: _ask(record, inside, src, text, schema),
        )
    record.findings, record.verdicts = _merge(answer, earlier, sha)
    record.findings += [
        Finding(g.id, CONFORMANCE, g.file, g.line, g.what, g.why) for g in judged.findings
    ]
    if judged.skipped:
        record.findings += _unjudged(repo, name, sha, tip)
    record.skipped = judged.skipped
    if judged.cost_usd is not None:
        record.cost_usd = (record.cost_usd or 0.0) + judged.cost_usd
    record.at = now_iso()
    save(repo, record)
    shutil.rmtree(inside, ignore_errors=True)
    return record, True


def dismiss(repo: str, finding_id: str, why: str) -> Finding:
    """Dismisses finding `finding_id` with reason `why` in every record of the repository that
    holds it; returns it. Exits when there is no such finding, it is a twin finding (no one
    dismisses those), it is already dismissed or `why` is empty."""
    if not why.strip():
        die("a dismissal needs its reason: `qg review dismiss ID --why TEXT`")
    _holder_only(repo)
    holding = [r for r in records(repo) if any(f.id == finding_id for f in r.findings)]
    if not holding:
        die(f"no review of {repo} has a finding {finding_id}")
    finding = next(f for f in holding[-1].findings if f.id == finding_id)
    if finding.kind == TWIN:
        die(f"{finding_id} is a twin finding, which no one dismisses: {finding.why}")
    if finding.kind == CONFORMANCE:
        die(
            f"{finding_id} is a conformance finding, which no one dismisses: it is fixed in the "
            f"code, or by the operator changing the grill. {finding.what}"
        )
    if finding.dismissed is not None:
        die(f"{finding_id} was dismissed on {finding.dismissed_at}: {finding.dismissed}")
    when = now_iso()
    for record in holding:
        for held in record.findings:
            if held.id == finding_id:
                held.dismissed, held.dismissed_at = why.strip(), when
        save(repo, record)
    finding.dismissed, finding.dismissed_at = why.strip(), when
    return finding


def _holder_only(repo: str) -> None:
    """Exits unless the caller may dismiss: an agent session (util.agent_session) only when the
    release seat of `repo`'s project, read as the guard reads it, names the Claude Code session
    (CLAUDE_CODE_SESSION_ID) it runs in, so never an Antigravity one; the operator's own terminal,
    outside any session, always."""
    from qg import rc
    from qg.util import agent_session

    session = agent_session()
    if not session:
        return
    guard = rc._guard()
    project = guard.project_of(rc.root_of(repo))
    holder = guard.seat_holder(project) if project is not None else None
    if holder is None or holder != os.environ.get("CLAUDE_CODE_SESSION_ID"):
        die(
            f"only the Claude Code session holding the release seat of {project} dismisses a "
            f"review finding "
            f"(seat: {holder or 'free'}; this session: {session}); the coder fixes it with a new "
            f"commit and `qg review` again"
        )


def declare(repo: str, item: int, branches: list[str], text: str) -> tuple[Finding, list[str]]:
    """Records what RC item `item` leaves open, said by its coder, as one declared finding on the
    record of the tip of each of `branches` that is a local branch (a record that holds no review
    yet is created). Returns the finding and the branches it went on; exits when none of
    `branches` is a local branch or `text` is empty."""
    if not text.strip():
        die("say what stays open: `qg rc open ITEM TEXT`")
    tips = [(name, sha) for name in branches if (sha := git.tip_of_branch(repo, name))]
    if not tips:
        die(f"item #{item} names no local branch ({', '.join(branches) or 'none'})")
    rc, tip = _rc(repo)
    number = 1 + len({f.id for r in records(repo) for f in r.findings if f.kind == DECLARED})
    finding = Finding(
        f"O{number}",
        DECLARED,
        "",
        None,
        " ".join(text.split()),
        f"declared open by the coder of item #{item} with `qg rc open`",
        item=item,
    )
    for name, sha in tips:
        held = load(repo, sha) or Record(
            sha, name, rc, tip, git.merge_base(repo, tip, sha), False, now_iso(), None, []
        )
        held.findings.append(finding)
        save(repo, held)
    return finding, [name for name, _ in tips]


def _where(finding: Finding) -> str:
    """Returns `file:line`, `file` or nothing for a finding."""
    return finding.file + (f":{finding.line}" if finding.line is not None else "")


def lines(record: Record) -> list[str]:
    """Returns the printed form of `record`: a heading with the gate's verdict, then each finding
    with its state, what and why, and the reviewer's verdict on the earlier ones."""
    left = blocking(record)
    noted = len(open_findings(record)) - len(left)
    cost = f", ${record.cost_usd:.2f}" if record.cost_usd is not None else ""
    state = (
        "no review yet" if not record.reviewed else ("clean" if not left else f"{len(left)} open")
    )
    if noted:
        state += f", suggestions that do not block: {noted}"
    shown = [
        f"review of {record.branch} at {record.sha[:7]} against {record.rc} at "
        f"{record.rc_tip[:7]} (base {record.base[:7]}): {state}{cost}"
    ]
    if record.skipped:
        shown.append(f"  skipped: {record.skipped}")
    for finding in record.findings:
        held = "open" if finding.dismissed is None else f"dismissed: {finding.dismissed}"
        item = f" #{finding.item}" if finding.item is not None else ""
        place = f" {_where(finding)}" if _where(finding) else ""
        shown.append(f"  {finding.id} [{finding.kind}{item}]{place} ({held})")
        shown.append(f"    what: {finding.what}")
        shown.append(f"    why: {finding.why}")
    shown += [
        f"  earlier {fid}: {said['verdict']}: {said['where']}"
        for fid, said in record.verdicts.items()
    ]
    return shown


def item_lines(repo: str, branches: list[str]) -> list[str]:
    """Returns the RC TODO lines of an item whose branches are `branches`: each open finding of
    the newest record of each branch, then every finding of their reviews someone dismissed, with
    the reason: the merge went through and the release manager owes it, so it stays unticked until
    a review of the branch finds it resolved."""
    mine = [r for r in records(repo) if r.branch in branches]
    newest = {r.branch: r for r in mine}
    left = {f.id: f for r in newest.values() for f in open_findings(r)}
    gone = {f.id: f for r in mine for f in r.findings if f.dismissed is not None}
    resolved = _resolved(mine)
    shown = [f"- [ ] review: abierto {_line(f)}\n" for f in left.values()]
    for f in gone.values():
        box, owner = ("x", "") if f.id in resolved else (" ", " — pendiente del release manager")
        reason = _flat(f.dismissed or "")
        shown.append(f"- [{box}] review: descartado {_line(f)} — motivo: {reason}{owner}\n")
    return shown


def _line(finding: Finding) -> str:
    """Returns a finding on one line: id, kind, place when it has one, and what."""
    parts = [finding.id, f"({finding.kind})", _where(finding), _flat(finding.what)]
    return " ".join(part for part in parts if part)


def _flat(text: str) -> str:
    """Returns `text` on one line."""
    return " ".join(text.split())
