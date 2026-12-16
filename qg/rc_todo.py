"""The body of an RC file as the release's one TODO: one section per live item whose AC, QA and fix
lines are ticked from real results, a last section for the failing items of no item, then what
was asked and waits in the inbox, the carried, deferred and run lines. `gather` reads git, the
runs and the inbox once; `blocks` renders from it."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from qg import acs, git, loop_context, ownership, paths, qa, queue, release, report, review
from qg.loop_context import Failing
from qg.plan import TOPIC_TITLE, plan_rows, walk_headings
from qg.queue import RunState

if TYPE_CHECKING:
    from qg.rc import Blocking, Entry, Front, Item

LIVE = ("in", "merged")
JUDGED = ("passed", "failed")
CHECKED = ("verify", "release")
TOPIC_NUMBER = re.compile(r"^### (\d+)\.")
TAG = re.compile(r"@\S+")
MARKUP = " \t-*|#:"
SHOWN = {acs.FAILED: "failed", acs.NOT_RUN: "not run", acs.UNKNOWN: "no result"}
NOTHING = "- none\n"
GAP = "G-"
IDS = " · "


@dataclass(frozen=True)
class Asked:
    """One pending inbox entry: its number, the entry, and why it does not come from a finished
    grill as `rc.grill_problem` says it (None when it does)."""

    number: int
    entry: "Entry"
    ungrilled: str | None


@dataclass(frozen=True)
class Evidence:
    """What one render reads: the tagged scenarios and the item plans at the RC branch's tip, the
    newest finished verify or release run of the branch with its selected spec texts and failing
    items, and per phase label the phase run of the newest finished release with the flows its QA
    walked, the open findings of that phase (`report.phase_findings`), per live item the open and
    dismissed findings of its branches' reviews, and the pending inbox entries (`_pending`; None
    for a finished RC)."""

    scenarios: list[acs.Scenario] = field(default_factory=list)
    plans: dict[str, str] = field(default_factory=dict)
    verify: RunState | None = None
    texts: dict[str, str] = field(default_factory=dict)
    failing: list[Failing] = field(default_factory=list)
    walks: dict[str, tuple[str, list[qa.Walked]]] = field(default_factory=dict)
    findings: dict[str, list[report.Finding]] = field(default_factory=dict)
    reviews: dict[int, list[str]] = field(default_factory=dict)
    asked: list[Asked] | None = None


@dataclass(frozen=True)
class Seen:
    """One `### N.` topic or table row of a phase plan as the QA of the newest release left it:
    its row id (empty for a topic), how a line names it (the row id, or `N.`), its checkbox line,
    and whether QA walked and passed it."""

    ident: str
    name: str
    line: str
    passed: bool


def _live(front: "Front") -> list["Item"]:
    """Returns the items the release carries: neither dropped nor deferred."""
    return [item for item in front.items if item.status in LIVE]


def _phase(item: "Item") -> tuple[str, str] | None:
    """Returns the PRD and phase whose ACs `item` delivers; None for a no-qa item."""
    return release.split_phase(item.phase) if item.no_qa is None and item.phase else None


def _flows(run_id: str) -> list[qa.Walked]:
    """Returns the flows the QA of run `run_id` walked, from its qa.json; none without one."""
    path = paths.qa_file(run_id)
    if not path.is_file():
        return []
    walked = []
    for flow in json.loads(path.read_text())["flows"]:
        result, _, notes = flow["result"].partition(":")
        walked.append(
            qa.Walked(
                flow["name"],
                flow["widths"],
                flow["locales"],
                result,
                notes.strip(),
                [],
                flow.get("summary", ""),
            )
        )
    return walked


def _pending(root: Path, front: "Front", base: tuple[str, str]) -> list[Asked] | None:
    """Returns the pending inbox entries of the repo at `root` that are not in the RC `front`
    yet, each with its grill judged on `base` (branch and commit) as `qg rc add --from-inbox`
    judges it; None for a finished RC, which nothing enters. An entry whose title and branches
    a live item holds is in: `rc.accept` commits the item before it takes the entry out."""
    from qg import rc

    if front.status in rc.FINISHED:
        return None
    held = {(item.title, tuple(rc.branches(item.branch))) for item in _live(front)}
    found = []
    for number, e in rc.inbox(str(root)):
        if (e.title, tuple(rc.branches(e.branch))) in held:
            continue
        item = rc.draft(
            e.title,
            e.phase,
            e.plan,
            e.no_qa,
            e.branch,
            e.asked,
            e.notes,
            e.score,
            e.design,
            e.session,
            e.source,
            e.finding,
        )
        found.append(Asked(number, e, rc.grill_problem(str(root), base, item)))
    return found


def gather(root: Path, front: "Front") -> Evidence:
    """Returns the evidence of the RC `front` of the repo at `root`, read on the branch its items
    merge into: its `rc/vNNN` once cut, else its base. Reads that branch's tip once, the inbox
    once, the runs once and each run file it needs once; only the inbox when the branch does not
    exist."""
    branch = front.branch or front.base
    tip = git.tip_of_branch(str(root), branch)
    asked = _pending(root, front, (branch, tip or branch))
    if tip is None:
        return Evidence(asked=asked)
    reviews = {
        item.id: review.item_lines(
            str(root), [item.branch] if isinstance(item.branch, str) else list(item.branch or [])
        )
        for item in _live(front)
    }
    phased = [item for item in _live(front) if _phase(item)]
    scenarios = acs.scenarios(str(root), tip) if phased else []
    plans = {
        item.plan: text
        for item in phased
        if item.plan and (text := git.show(str(root), tip, item.plan)) is not None
    }
    canonical = git.canonical_repo(str(root))
    runs = queue.list_runs()
    mine = [r for r in runs if (r.repo, r.branch) == (canonical, branch)]
    finished = [r for r in mine if r.status in JUDGED]
    checked = [r for r in finished if r.mode in CHECKED]
    verify = checked[-1] if checked else None
    playwright = verify.stages.get(acs.PLAYWRIGHT) if verify else None
    texts = (
        acs.spec_texts(str(root), verify.sha, playwright.specs)
        if verify and playwright and playwright.specs
        else {}
    )
    written = paths.report_json(verify.id) if verify else None
    failing = (
        loop_context.items(json.loads(written.read_text())["failing"])
        if written and written.is_file()
        else []
    )
    walks = {}
    held: dict[str, list[report.Finding]] = {}
    releases = [r for r in finished if r.mode == "release"]
    if releases:
        parent = releases[-1]
        kids = [r for r in runs if r.release == parent.id and r.mode == "phase"]
        for label, kid in release.phase_runs(parent, kids).items():
            walks[label] = (kid.id, _flows(kid.id))
        for phase in report.phase_findings(parent):
            held.setdefault(phase.label, []).extend(i.finding for i in phase.findings)
    return Evidence(scenarios, plans, verify, texts, failing, walks, held, reviews, asked)


def _flat(value: object) -> str:
    """Returns `value` as text on one line."""
    return " ".join(str(value).split())


def _joined(parts: list[object]) -> str:
    """Returns the non-empty `parts` joined by ` · `, each on one line."""
    return " · ".join(_flat(part) for part in parts if part not in (None, ""))


def _plan_text(plan: str, ident: str) -> str:
    """Returns the text of the first plan line that names AC `ident`, its tags and list or table
    markup left out; empty when no line names it."""
    named = re.compile(rf"@{re.escape(ident)}\b", re.IGNORECASE)
    for line in plan.splitlines():
        if named.search(line):
            return _flat(TAG.sub("", line).strip(MARKUP))
    return ""


def _title(test: acs.Covering) -> str:
    """Returns the title of `test` without its tags."""
    return _flat(TAG.sub("", test.scenario))


def _ref(test: acs.Covering) -> str:
    """Returns how an AC line names `test`: a pytest node id, a battery scenario, or a file and
    its test title."""
    if test.stage == acs.BACKEND:
        return f"{test.file}::{test.scenario}"
    if test.stage == acs.BATTERY:
        return f"battery {test.scenario}"
    return f"{test.file} › {_title(test)}"


def _told(finding: report.Finding) -> str:
    """Returns what a finding says in its own words: title, steps, expected and actual."""
    return " ".join([finding.title, *finding.steps, finding.expected, finding.actual])


def _ac_line(criterion: acs.Criterion, plan: str, run: str | None, qa_seen: str | None) -> str:
    """Returns the checkbox line of one AC: its tests and their result in words with the run
    that earned it, kept as the AC's regression check; ticked only when that result is ok and QA
    saw the AC (`qa_seen` is None, see `_unseen`), else it says what QA has not seen."""
    short = criterion.id.rsplit("-", 1)[1]
    text = _plan_text(plan, criterion.id) or (_title(criterion.tests[0]) if criterion.tests else "")
    if criterion.status == acs.UNTESTED:
        tail = "no test carries it"
    else:
        tail = ", ".join(dict.fromkeys(_ref(test) for test in criterion.tests))
        if criterion.status != acs.OK:
            tail += f" ({SHOWN[criterion.status]} in {run})" if run else " (no run yet)"
    if qa_seen is not None:
        tail += f" — QA no lo ha visto ({qa_seen})"
    box = "x" if criterion.status == acs.OK and qa_seen is None else " "
    return f"- [{box}] {short}{f' {text}' if text else ''} — {tail}\n"


def _unseen(
    ident: str, plan: str, seen: list[Seen], flows: list[qa.Walked], held: list[report.Finding]
) -> str | None:
    """Returns why the QA of its phase has not seen AC `ident` (`PRD-PHASE-ACnn`), None once it
    has. The plan rows that cite the AC in their own line cover it; else the rows its own plan
    lines cite; else, as the plan does not say, every topic and row of its phase (`seen`). QA saw
    it when every covering topic and row was walked and passed (`Seen.passed`) and no open finding
    of the phase (`held`) cites it in its own words. A plan with no topic or row has only its
    phase's plan flows (`flows`) to go by: every one of them must have been walked, and one at
    least."""
    number = frozenset({int(ident.rsplit("AC", 1)[1])})
    rows = plan_rows(plan)
    by_row = {s.ident for s in seen if s.ident and report.cites(rows[s.ident], frozenset(), number)}
    own = [line for line in plan.splitlines() if ident.casefold() in line.casefold()]
    by_line = {s.ident for s in seen if s.ident and any(_names_row(s.ident, line) for line in own)}
    picked = by_row or by_line
    covering = [s for s in seen if s.ident in picked] if picked else seen
    left = [s.name for s in covering if not s.passed]
    if not seen:
        walked = [w for w in flows if release.is_plan(w.flow)]
        left = [w.flow for w in walked if w.result != "walked"] or ([] if walked else ["no flow"])
    citing = [f.id for f in held if report.cites(_told(f), frozenset(), number)]
    if not left and not citing:
        return None
    why = [f"{', '.join(left)} sin caminar y pasar"] if left else []
    why += [f"{', '.join(citing)} abierto lo cita"] if citing else []
    return "; ".join(why)


def _names_row(ident: str, text: str) -> bool:
    """Tells whether `text` names row id `ident` as a whole word."""
    return report.cites(text, frozenset({ident}), frozenset())


def _seen(plan: str, run: str, flows: list[qa.Walked], held: list[report.Finding]) -> list[Seen]:
    """Returns each `### N.` topic of `plan`, or with none each of its table rows
    (`plan.walk_headings`), as the phase run `run` of the newest release left it, with the flows
    its QA walked and the open findings of its phase. A flow stands for a topic or row only by
    its name, as the QA pass names them (`qa.canonical_flows`): the heading, or for a row its id
    or title; what a flow's notes or summary mention never counts. It is ticked when that flow
    was walked and no open finding is on that flow or, for a row, cites its id in its own words;
    else the line says what that run recorded, the open findings on it, or not walked."""
    headings = walk_headings(plan)
    numbers = [TOPIC_NUMBER.match(m.group(0)) for m in TOPIC_TITLE.finditer(plan)]
    idents = list(plan_rows(plan))
    named, _ = qa.canonical_flows(qa.AgentFindings(flows, held), headings)
    last = {w.flow: w for w in named.walked}
    found = []
    for index, heading in enumerate(headings):
        if numbers:
            number = numbers[index]
            ident, name = "", f"{number.group(1) if number else '?'}."
        else:
            ident = name = idents[index]
        topic = f"QA {_flat(heading)}" if not numbers else f"QA {name} {_flat(heading)}"
        flow = f"{qa.PLAN_PREFIX}{heading}"
        walk = last.get(flow)
        on = [
            f.id
            for f in named.findings
            if f.flow == flow or (ident and _names_row(ident, _told(f)))
        ]
        if walk is None:
            found.append(Seen(ident, name, f"- [ ] {topic} — not walked\n", False))
        elif walk.result != "walked":
            said = f"{walk.result}: {_flat(walk.notes)}" if walk.notes else walk.result
            found.append(Seen(ident, name, f"- [ ] {topic} — {said} ({run})\n", False))
        elif on:
            why = f"walked, open {', '.join(dict.fromkeys(on))}"
            found.append(Seen(ident, name, f"- [ ] {topic} — {why} ({run})\n", False))
        else:
            found.append(Seen(ident, name, f"- [x] {topic} — walked ({run})\n", True))
    return found


def _blocking_line(row: "Blocking") -> str:
    """Returns the fix line of a blocking row, ticked once its fix is merged."""
    run, _, finding = row.run.partition(" · ")
    ids = f"{run.rsplit('-', 1)[-1]}·{finding}" if finding else row.run
    fix = f"fix branch {row.fix_branch}" if row.fix_branch else "no fix branch yet"
    box = "x" if row.merged else " "
    return f"- [{box}] Fix {row.priority} {ids}: {_flat(row.finding)} — {fix}\n"


def _failing_line(item: Failing, run: str) -> str:
    """Returns the open fix line of a failing test or scenario of run `run`."""
    name = item.name.removeprefix("FAILED ").removeprefix("FAIL ").removeprefix("ERROR ")
    return f"- [ ] Fix {_flat(name)} — {item.label} in {run}\n"


def _criteria(item: "Item", evidence: Evidence) -> list[acs.Criterion]:
    """Returns the ACs of the item's phase judged by the newest verify; none without a phase."""
    found = _phase(item)
    if found is None:
        return []
    prd, phase = found
    covered = acs.tagged(evidence.scenarios, prd, phase)
    named = acs.tag_pattern(prd, phase).findall(evidence.plans.get(item.plan or "", ""))
    stages = evidence.verify.stages if evidence.verify else {}
    return acs.judge(covered, named, stages, evidence.texts)


def _section(item: "Item", found: list[acs.Criterion], evidence: Evidence, fixes: list[str]) -> str:
    """Returns the section of one live item: its heading, then its AC, QA and fix lines."""
    kind = (
        f"no-qa: {item.no_qa}" if item.no_qa is not None else (item.phase or "").replace(":", " ")
    )
    where = item.branch if isinstance(item.branch, str) else ", ".join(item.branch or [])
    why = f"HOTFIX: {_flat(item.hotfix)}" if item.hotfix else ""
    fixes_run = f"fix de la run {item.fix_of}" if item.fix_of else ""
    heading = f"## {item.id}. " + " — ".join(
        [
            _flat(item.title),
            _joined([why, fixes_run, kind, f"rama {where}" if where else "", item.status]),
        ]
    )
    lines: list[str] = []
    phase = _phase(item)
    if phase is not None:
        plan = evidence.plans.get(item.plan or "", "")
        run = evidence.verify.id if evidence.verify else None
        label = ownership.label(*phase)
        walked_in, flows = evidence.walks.get(label, ("", []))
        held = evidence.findings.get(label, [])
        seen = _seen(plan, walked_in, flows, held)
        lines += [
            _ac_line(criterion, plan, run, _unseen(criterion.id, plan, seen, flows, held))
            for criterion in found
        ]
        lines += [s.line for s in seen]
    lines += evidence.reviews.get(item.id, [])
    lines += fixes
    return heading + "\n" + ("\n" + "".join(lines) if lines else "")


@dataclass(frozen=True)
class Scope:
    """The live items of an RC, their judged ACs, the fix lines, blocking-row lines and failing
    items each owns, and the fix lines of no item."""

    live: list["Item"]
    found: dict[int, list[acs.Criterion]]
    fixes: dict[int, list[str]]
    rows: dict[int, list[str]]
    failing: dict[int, list[Failing]]
    stray: list[str]


def _owned(front: "Front", evidence: Evidence) -> Scope:
    """Returns the scope of `front`: a blocking row goes to the live item of its phase, a failing
    item to the live item one of whose ACs its test carries, the rest to no item."""
    live = _live(front)
    found = {item.id: _criteria(item, evidence) for item in live}
    fixes: dict[int, list[str]] = {item.id: [] for item in live}
    rows: dict[int, list[str]] = {item.id: [] for item in live}
    failing: dict[int, list[Failing]] = {item.id: [] for item in live}
    stray: list[str] = []
    for row in front.blocking:
        owner = next((i for i in live if row.phase and i.phase == row.phase), None)
        (fixes[owner.id] if owner else stray).append(_blocking_line(row))
        if owner:
            rows[owner.id].append(_blocking_line(row))
    run = evidence.verify.id if evidence.verify else ""
    for item in evidence.failing:
        owner = next(
            (
                i
                for i in live
                for criterion in found[i.id]
                for test in criterion.tests
                if acs.names(test, item.stage, item.name)
            ),
            None,
        )
        (fixes[owner.id] if owner else stray).append(_failing_line(item, run))
        if owner:
            failing[owner.id].append(item)
    return Scope(live, found, fixes, rows, failing, stray)


def _scope(front: "Front", evidence: Evidence) -> str:
    """Returns the item sections and, last, `## Sin item` with the blocking rows of no live item's
    phase and the failing items whose test carries no live item's AC tag."""
    owned = _owned(front, evidence)
    sections = [
        _section(item, owned.found[item.id], evidence, owned.fixes[item.id]) for item in owned.live
    ]
    if owned.stray:
        sections.append("## Sin item\n\n" + "".join(owned.stray))
    return "\n".join(sections)


def _finding_lines(located: report.Located) -> list[str]:
    """Returns the line of an open finding, then what it expected, saw and kept as evidence."""
    finding = located.finding
    lines = [f"- {finding.severity} {finding.id} {_flat(finding.title)} ({located.run_id})\n"]
    lines += [f"  - step: {_flat(step)}\n" for step in finding.steps]
    lines += [
        f"  - {name}: {_flat(value)}\n"
        for name, value in (("expected", finding.expected), ("actual", finding.actual))
        if value
    ]
    lines += [f"  - evidence: {_flat(seen)}\n" for seen in finding.evidence]
    return lines


def _findings(item: "Item", run: RunState) -> list[str]:
    """Returns the open findings of `item`'s phase in release `run`, under one heading; none for
    another mode, a no-qa item or a phase with none open."""
    phase = _phase(item)
    if run.mode != "release" or phase is None:
        return []
    label = ownership.label(*phase)
    lines = [
        line
        for held in report.phase_findings(run)
        if held.label == label
        for located in held.findings
        for line in _finding_lines(located)
    ]
    return [f"## Open findings of {label}\n\n", *lines] if lines else []


def handoff(front: "Front", evidence: Evidence, item_id: int) -> tuple[str, list[str], str]:
    """Returns live item `item_id`'s section, as the RC file shows it, its blocking-row lines (the
    section holds them too), and the failing evidence of the newest verify or release run for it:
    the run, each failing test the item owns with its failure lines, and the open findings of its
    phase; the evidence is empty when there is none."""
    owned = _owned(front, evidence)
    item = next(i for i in owned.live if i.id == item_id)
    section = _section(item, owned.found[item_id], evidence, owned.fixes[item_id])
    rows = owned.rows[item_id]
    run = evidence.verify
    if run is None:
        return section, rows, ""
    fails = loop_context.markdown(owned.failing[item_id])
    findings = _findings(item, run)
    if not fails and not findings:
        return section, rows, ""
    where = f"Failing evidence of the newest {run.mode} run {run.id} of {run.branch}.\n"
    failed = "\n".join(fails).strip("\n") + "\n" if fails else ""
    return section, rows, "\n".join(part for part in [where, failed, "".join(findings)] if part)


def _listed(heading: str, lines: list[str]) -> str:
    """Returns a `## heading` with one bullet per line, or `- none`."""
    return f"## {heading}\n\n" + ("".join(f"- {line}\n" for line in lines) or NOTHING)


def _asked(asked: list[Asked] | None) -> str:
    """Returns `## Asked and not in the RC yet`, one bullet per pending inbox entry with its
    number and title and, under it, when it was proposed, who asked, its phase and score, its
    no-qa reason, its notes in full, its plan, its branches and whether it comes from a finished
    grill; empty for a finished RC (None)."""
    if asked is None:
        return ""
    lines = []
    for one in asked:
        e = one.entry
        where = [e.branch] if isinstance(e.branch, str) else list(e.branch or [])
        grill = (
            f"no finished grill ({one.ungrilled})" if one.ungrilled else f"finished ({e.design})"
        )
        said = [
            _joined(
                [
                    f"proposed {e.proposed[:10]}",
                    f"asked by {e.asked}",
                    e.phase,
                    None if e.score is None else f"score {e.score}",
                ]
            ),
            f"no-qa: {_flat(e.no_qa)}" if e.no_qa is not None else "",
            f"notes: {_flat(e.notes)}" if e.notes.strip() else "",
            f"plan: {e.plan}" if e.plan else "",
            f"branch: {', '.join(where)}" if where else "",
            f"grill: {grill}",
        ]
        lines.append(f"- inbox {one.number}: {_flat(e.title)}\n")
        lines += [f"  - {line}\n" for line in said if line]
    return "## Asked and not in the RC yet\n\n" + ("".join(lines) or NOTHING) + "\n"


def _carried(front: "Front") -> str:
    """Returns `## Arrastrados`: each carried finding once, the runs it came from named on its
    line (entries that differ only in the run before the finding id of their `ids` are one
    finding), then `### QA walk gaps` with each text of the coverage gaps (finding id `G-`) and
    how many entries carry it."""
    found: dict[tuple[str, str | None, str, str], list[str]] = {}
    gaps: dict[str, int] = {}
    for c in front.carried:
        run, _, ident = (c.ids or "").rpartition(IDS)
        if ident.startswith(GAP):
            gaps[c.text] = gaps.get(c.text, 0) + 1
        else:
            found.setdefault((c.text, c.priority, ident, c.from_), []).append(run)
    listed = _listed(
        "Arrastrados",
        [
            _joined([text, priority, ", ".join(dict.fromkeys(runs)), ident, f"from {from_}"])
            for (text, priority, ident, from_), runs in found.items()
        ],
    )
    if not gaps:
        return listed
    counted = "".join(f"- {count} × {_flat(text)}\n" for text, count in gaps.items())
    return f"{listed}\n### QA walk gaps\n\n{counted}"


def blocks(front: "Front", evidence: Evidence) -> dict[str, str]:
    """Returns the generated content of every marker block of an RC but its header: the items in
    `scope` (the blocking rows render inside them, so `blocking` stays empty), then the pending
    inbox entries and the carried lines in `carried`, then the deferred and run lines."""
    return {
        "scope": _scope(front, evidence),
        "carried": _asked(evidence.asked) + _carried(front),
        "blocking": "",
        "deferred": _listed(
            "Aplazados", [_joined([d.text, d.priority, d.ids, d.why]) for d in front.deferred]
        ),
        "log": _listed(
            "Runs",
            [
                _joined(
                    [
                        r.date,
                        r.sha,
                        r.run,
                        r.verdict or "pending",
                        None if r.qa_cost is None else f"QA ${r.qa_cost:.2f}",
                        r.notes,
                    ]
                )
                for r in front.runs
            ],
        ),
    }
