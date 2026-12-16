"""Local web UI: projects, runs, nightlies, release candidates and what needs attention."""

import fnmatch
import html
import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta, tzinfo
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from qg import config, deployed, escapes, gate, git, paths, proc, queue, release, report
from qg.queue import RunState
from qg.util import elapsed, human, parse_iso

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
REFRESH_SECONDS = 15
NIGHTS = 14
MISSING_HOURS = 26
STUCK_MARGIN = timedelta(minutes=30)
FORCED_DAYS = 7
GATE_DAYS = 7
RUN_ROWS = 150
SHORT = 300
MODES = ("verify", "release", "nightly")
RUN_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")
STATUS_LINE = re.compile(r"^[-*\s]*\**Status\**\s*:\s*(.+?)\s*$", re.MULTILINE)
RC_GLOB = "releases/rc-*.md"
NONE = "—"
BROKEN = (OSError, ValueError, KeyError, TypeError, SystemExit)
CSS = (
    report.BOARD_CSS
    + """
main{max-width:110rem}
h2{font-size:1.05rem;margin:1.6rem 0 .5rem}
table{min-width:0}
th,td{padding:.3rem .5rem;font-size:13px}
.banner{background:var(--bad-bg);color:var(--bad);border:1px solid var(--bad);padding:.5rem .8rem;
margin:0 0 1rem}
.banner li{margin:.1rem 0}
.ok{color:var(--ok);background:var(--ok-bg)}
.bad,.broken{color:var(--bad);background:var(--bad-bg)}
.warn{color:var(--warn);background:var(--warn-bg)}
.gap{color:var(--skip);background:var(--skip-bg);font-style:italic}
pre{white-space:pre-wrap;background:var(--surface);border:1px solid var(--line);padding:.8rem;
font:12px/1.45 ui-monospace,Menlo,monospace}
form{margin:0 0 .5rem}
nav a{margin-right:1rem}
"""
)


def _e(text: object) -> str:
    """Returns `text` escaped for HTML."""
    return html.escape(str(text))


def _when(text: str | None, tz: tzinfo) -> str:
    """Returns timestamp `text` as local 'YYYY-MM-DD HH:MM' in `tz`, or the dash when absent."""
    return parse_iso(text).astimezone(tz).strftime("%Y-%m-%d %H:%M") if text else NONE


def _run_link(run_id: str) -> str:
    """Returns a link to run `run_id`'s detail page."""
    return f'<a href="/run/{_e(run_id)}"><code>{_e(run_id)}</code></a>'


def _chip(css: str, text: str) -> str:
    """Returns a chip of class `css` saying `text`."""
    return f'<span class="chip {_e(css)}">{_e(text)}</span>'


def _broken(exc: BaseException) -> str:
    """Returns the text of an error a malformed state file raised."""
    return f"{type(exc).__name__}: {exc}"


def _guarded(render: Callable[[], str], colspan: int, what: str) -> str:
    """Returns `render()`, or one error row of `colspan` cells naming `what` and the error."""
    try:
        return render()
    except BROKEN as exc:
        return (
            f'<tr><td colspan="{colspan}" class="broken">{_e(what)}: {_e(_broken(exc))}</td></tr>'
        )


def _table(headers: list[str], rows: list[str], empty: str) -> str:
    """Returns a table with `headers` and the rendered `rows`, or one row saying `empty`."""
    body = "".join(rows) or f'<tr><td colspan="{len(headers)}">{_e(empty)}</td></tr>'
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    return (
        f'<div class="scroll"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _page(title: str, body: str) -> str:
    """Returns a whole auto-refreshing HTML page titled `title` around `body`."""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{_e(title)}</title><style>{CSS}</style></head><body><main>"
        '<nav><a href="/">overview</a><a href="/#runs">runs</a><a href="/#nightlies">nightlies</a>'
        '<a href="/#releases">release candidates</a></nav>'
        f"{body}</main></body></html>\n"
    )


def _sum(values: list[float | int | None]) -> str:
    """Returns the sum of the recorded `values`, or the dash when none was recorded."""
    known = [value for value in values if value is not None]
    if not known:
        return NONE
    total = sum(known)
    return f"{total:.2f}" if isinstance(total, float) else str(total)


def _cost(run: RunState) -> str:
    """Returns the run's recorded cost in USD summed over its stages, or the dash."""
    return _sum([stage.cost_usd for stage in run.stages.values()])


def _turns(run: RunState) -> str:
    """Returns the run's recorded agent turns summed over its stages, or the dash."""
    return _sum([stage.turns for stage in run.stages.values()])


def _severities(run_id: str) -> str:
    """Returns the count of the run's own findings per severity, e.g. 'P1 2 · P3 1', or '0'."""
    found = report.load_findings(run_id)
    parts = [
        f"{level} {count}"
        for level in report.SEVERITIES
        if (count := sum(1 for f in found if f.severity == level))
    ]
    return " · ".join(parts) or "0"


def _limit_minutes(run: RunState, name: str) -> int | None:
    """Returns the minutes stage `name` of `run` may last: the lenses' limit for the audit."""
    raw = queue.load_request(run.id).config
    audit = raw.get("audit") or {}
    if name == "audit" and audit.get("time_limit_minutes"):
        return audit["time_limit_minutes"]
    return raw.get("timeouts_minutes", {}).get(name, config.DEFAULT_TIMEOUTS.get(name))


def _timed_out(run: RunState, name: str) -> bool:
    """Tells whether stage `name` of `run` ran out of time: it says so, or it lasted its limit."""
    stage = run.stages[name]
    if "timed out" in stage.summary:
        return True
    seconds = elapsed(stage.started, stage.ended) if stage.ended else None
    limit = _limit_minutes(run, name)
    return seconds is not None and limit is not None and seconds >= limit * 60 - 60


def _failing(run: RunState) -> str | None:
    """Returns the name of the run's first failed or errored stage, else its current stage."""
    bad = [n for n, s in run.stages.items() if s.status in ("failed", "error")]
    return bad[0] if bad else run.stage


def _stage_note(run: RunState, name: str | None) -> str:
    """Returns 'stage (duration): summary' of stage `name` of `run`, with the run's error."""
    if name is None or name not in run.stages:
        return run.error or ""
    stage = run.stages[name]
    said = "; ".join(dict.fromkeys(part for part in (stage.summary, run.error or "") if part))
    return f"{name} ({human(elapsed(stage.started, stage.ended))}): {said}"


def _short(text: str) -> str:
    """Returns `text` cut to SHORT characters, marked with an ellipsis when cut."""
    return text if len(text) <= SHORT else text[: SHORT - 1] + "…"


def outcome(run: RunState) -> tuple[str, str, str]:
    """Returns (css class, label, detail) of a run: its stored verdict as its report shows it
    (`report.label_of`: a READY that left QA out is ok and reads `READY (no QA)`), or why it did
    not get one."""
    if run.status in ("queued", "running"):
        return "warn", run.status, run.stage or ""
    if run.status in ("passed", "failed"):
        verdict = report.display_verdict(run)
        if verdict == report.READY:
            return "ok", report.label_of(run, verdict), ""
        name = _failing(run)
        if name in run.stages and _timed_out(run, name):
            return "bad", "timed out", _stage_note(run, name)
        return "bad", verdict, _stage_note(run, name)
    return "bad", run.status, _stage_note(run, _failing(run))


def _deploys() -> list[escapes.Deploy]:
    """Returns the deploy history, oldest first; nothing before qg wrote one."""
    return escapes.history() if paths.DEPLOYS.exists() else []


def _overrides() -> list[dict]:
    """Returns the entries of overrides.log, the reasons of unverified deploys."""
    if not paths.OVERRIDES.exists():
        return []
    return [json.loads(line) for line in paths.OVERRIDES.read_text().splitlines() if line.strip()]


def _reason(deploy: escapes.Deploy, overrides: list[dict]) -> str:
    """Returns the reason the operator gave for an unverified deploy, or the dash."""
    for entry in overrides:
        if (entry["repo"], entry["sha"], entry["env"], entry["when"]) == (
            deploy.repo,
            deploy.sha,
            deploy.env,
            deploy.at,
        ):
            return entry["reason"]
    return NONE


def projects(runs: list[RunState], deploys: list[escapes.Deploy]) -> list[str]:
    """Returns every repository qg knows that still exists: from runs, deploys and deployed.json."""
    known = {run.repo for run in runs if run.repo} | {d.repo for d in deploys}
    known |= set(deployed.load())
    return sorted((repo for repo in known if Path(repo).is_dir()), key=lambda r: (Path(r).name, r))


def protected(repo: str) -> str | None:
    """Returns the repository's protected ref (config.find_protected_ref), None when it has none."""
    return config.find_protected_ref(repo)


def _nightlies(runs: list[RunState], repo: str) -> list[RunState]:
    """Returns the nightly runs of `repo`, oldest first."""
    return [run for run in runs if run.repo == repo and run.mode == "nightly"]


def _night(run: RunState, tz: tzinfo) -> str:
    """Returns the local date, in `tz`, of the night a run belongs to."""
    return parse_iso(run.created).astimezone(tz).date().isoformat()


def _nights(now: datetime) -> list[str]:
    """Returns the local dates of the last NIGHTS nights, newest first."""
    return [(now - timedelta(days=back)).date().isoformat() for back in range(NIGHTS)]


def attention(runs: list[RunState], deploys: list[escapes.Deploy], now: datetime) -> list[str]:
    """Returns what needs the operator: broken or missing nightlies, stuck runs, forced deploys."""
    found = []
    window = set(_nights(now))
    for repo in projects(runs, deploys):
        mine = _nightlies(runs, repo)
        if not any(_night(run, now.tzinfo) in window for run in mine):
            continue
        name = Path(repo).name
        last = mine[-1]
        if last.status in ("queued", "running"):
            continue
        css, label, detail = outcome(last)
        if label in ("error", "interrupted", "timed out"):
            found.append(f"{name}: last nightly {last.id} {label}: {_short(detail)}")
        age = now - parse_iso(last.created)
        if age > timedelta(hours=MISSING_HOURS):
            found.append(f"{name}: no nightly for {human(age.total_seconds())} (last {last.id})")
    for run in runs:
        if (
            run.status == "running"
            and run.deadline
            and now > parse_iso(run.deadline) + STUCK_MARGIN
        ):
            late = human((now - parse_iso(run.deadline)).total_seconds())
            found.append(
                f"run {run.id} ({Path(run.repo).name}) still running {late} past its deadline"
            )
    overrides = _overrides()
    for deploy in deploys:
        if deploy.how == escapes.UNVERIFIED and now - parse_iso(deploy.at) < timedelta(hours=24):
            found.append(
                f"forced deploy of {Path(deploy.repo).name} {deploy.sha[:8]} to {deploy.env} at "
                f"{_when(deploy.at, now.tzinfo)}: {_reason(deploy, overrides)}"
            )
    refused = gate.recent(now, 1)
    if refused:
        latest = refused[0]
        found.append(
            f"{len(refused)} gate refusal(s) in the last 24 h, latest {latest['command']} of "
            f"{Path(latest['repo']).name} {latest['ref']} at {_when(latest['time'], now.tzinfo)}"
        )
    return found


def _gate_rows(now: datetime) -> list[str]:
    """Returns one row per gate.log refusal of the last GATE_DAYS days, newest first."""
    return [
        f"<tr><td>{_e(_when(entry['time'], now.tzinfo))}</td>"
        f"<td>{_e(Path(entry['repo']).name)}</td><td><code>{_e(entry['command'])}</code></td>"
        f"<td><code>{_e(entry['ref'])}</code></td><td>{_e(entry['reason'])}</td></tr>"
        for entry in gate.recent(now, GATE_DAYS)
    ]


def _banner(items: list[str]) -> str:
    """Returns the red banner listing `items`, or nothing when there are none."""
    if not items:
        return ""
    lines = "".join(f"<li>{_e(item)}</li>" for item in items)
    return f'<div class="banner"><strong>Needs attention</strong><ul>{lines}</ul></div>'


def _walk(run: RunState, runs: list[RunState]) -> str:
    """Returns the line under release `run` saying how far it walked its phases, none for any
    other run."""
    return f"<br>{_e(release.progress(run, runs))}" if run.mode == "release" else ""


def _project_row(
    repo: str, runs: list[RunState], deploys: list[escapes.Deploy], now: datetime
) -> str:
    """Returns the projects-table row of `repo`."""
    tz = now.tzinfo
    mine = [run for run in runs if run.repo == repo]
    queued = [run for run in mine if run.status == "queued" and queue.runnable(run)]
    running = [run for run in mine if run.status == "running" and queue.runnable(run)]
    current = (
        f"{len(queued)} queued"
        + "".join(
            f"<br>running {_run_link(run.id)} {_e(run.stage or 'starting')}{_walk(run, runs)}"
            for run in running
        )
        + "".join(
            f"<br>queued {_run_link(run.id)}{_walk(run, runs)}"
            for run in queued
            if run.mode == "release"
        )
    )
    ref = protected(repo)
    branch = git.branch_of(repo, ref) if ref else None
    gate = [
        run
        for run in mine
        if run.branch == branch
        and run.mode in ("verify", "release")
        and run.status in queue.FINISHED
        and run.status not in ("superseded", "cancelled")
    ]
    if gate:
        last = gate[-1]
        css, label, _ = outcome(last)
        verdict = (
            f"{_e(branch)} {_chip(css, label)} {_run_link(last.id)}<br>{_e(_when(last.ended, tz))}"
        )
    else:
        verdict = f"{_e(branch or 'no master/main')} {NONE}"
    nightly = _nightlies(runs, repo)
    if nightly:
        last = nightly[-1]
        css, label, _ = outcome(last)
        took = human(elapsed(last.started, last.ended)) if last.started else NONE
        when = _when(last.started or last.created, tz)
        night = f"{_chip(css, label)} {_run_link(last.id)}<br>{_e(when)}, {_e(took)}"
    else:
        night = NONE
    own = [deploy for deploy in deploys if deploy.repo == repo]
    latest: dict[str, escapes.Deploy] = {deploy.env: deploy for deploy in own}
    shipped = (
        "<br>".join(
            f"{_e(env)} <code>{_e(d.sha[:8])}</code> {_e(d.how)} {_e(_when(d.at, tz))}"
            for env, d in sorted(latest.items())
        )
        or NONE
    )
    forced = sum(
        1
        for d in own
        if d.how == escapes.UNVERIFIED and now - parse_iso(d.at) < timedelta(days=FORCED_DAYS)
    )
    forced_cell = f'<td class="bad">{forced}</td>' if forced else "<td>0</td>"
    return (
        f"<tr><td><strong>{_e(Path(repo).name)}</strong><br><code>{_e(repo)}</code></td>"
        f"<td>{current}</td><td>{verdict}</td><td>{night}</td><td>{shipped}</td>{forced_cell}</tr>"
    )


def _stages_cell(run: RunState) -> str:
    """Returns each stage of a run with its status and time, one per line."""
    return "<br>".join(
        f"{_e(name)} {_e(stage.status)} "
        f"{_e(human(elapsed(stage.started, stage.ended)) if stage.started else '')}"
        for name, stage in run.stages.items()
    )


def _run_row(run: RunState, tz: tzinfo) -> str:
    """Returns the runs-table row of `run`."""
    css, label, _ = outcome(run)
    took = human(elapsed(run.started, run.ended)) if run.started else NONE
    return (
        f"<tr><td>{_run_link(run.id)}</td><td>{_e(Path(run.repo).name)}</td>"
        f"<td><code>{_e(run.branch)}</code><br><code>{_e(run.sha[:8])}</code></td>"
        f"<td>{_e(run.mode)}</td><td>{_chip(css, label)}</td>"
        f"<td>{_e(_when(run.started, tz))}</td><td>{_e(took)}</td>"
        f"<td>{_stages_cell(run)}</td><td>{_e(_cost(run))}</td><td>{_e(_turns(run))}</td>"
        f"<td>{_e(_severities(run.id))}</td></tr>"
    )


def _nightly_rows(repo: str, runs: list[RunState], now: datetime) -> list[str]:
    """Returns one row per night of the window for `repo`, a gap row where no nightly ran."""
    by_night: dict[str, list[RunState]] = {}
    for run in _nightlies(runs, repo):
        by_night.setdefault(_night(run, now.tzinfo), []).append(run)
    rows = []
    name = Path(repo).name
    for night in _nights(now):
        held = by_night.get(night, [])
        if not held:
            rows.append(
                f'<tr class="gap"><td>{_e(name)}</td><td>{night}</td>'
                '<td colspan="4">no nightly ran</td></tr>'
            )
            continue
        last = held[-1]

        def render(last: RunState = last, held: list[RunState] = held, night: str = night) -> str:
            """Returns the row of the night's newest nightly run."""
            css, label, detail = outcome(last)
            took = human(elapsed(last.started, last.ended)) if last.started else NONE
            more = f" (+{len(held) - 1} earlier)" if len(held) > 1 else ""
            return (
                f'<tr class="{css}"><td>{_e(name)}</td><td>{night}</td>'
                f"<td>{_run_link(last.id)}{_e(more)}<br>"
                f"{_e(_when(last.started or last.created, now.tzinfo))}</td>"
                f'<td>{_chip(css, label)}</td><td>{_e(took)}</td><td title="{_e(detail)}">'
                f"{_e(_short(detail))}</td></tr>"
            )

        rows.append(_guarded(render, 6, f"nightly {last.id}"))
    return rows


def rc_files(repo: str, ref: str) -> list[str]:
    """Returns the paths of the release-candidate files on `ref`, newest name first."""
    listed = git.out(repo, "ls-tree", "--name-only", ref, "releases/").splitlines()
    return sorted((p for p in listed if fnmatch.fnmatch(p, RC_GLOB)), reverse=True)


def rc_status(text: str) -> str:
    """Returns the value of an RC file's Status line, or the dash without one."""
    found = STATUS_LINE.search(text)
    return found.group(1) if found else NONE


def _rc_rows(repo: str) -> list[str]:
    """Returns one row per release candidate on the protected branch of `repo`."""
    ref = protected(repo)
    if ref is None:
        return []
    rows = []
    for path in rc_files(repo, ref):
        text = git.show(repo, ref, path) or ""
        link = f"/rc?project={quote(paths.repo_key(repo))}&file={quote(Path(path).name)}"
        rows.append(
            f"<tr><td>{_e(Path(repo).name)}</td><td><code>{_e(ref)}</code></td>"
            f'<td><a href="{_e(link)}">{_e(path)}</a></td><td>{_e(rc_status(text))}</td></tr>'
        )
    return rows


def render_index(project: str, mode: str, now: datetime) -> str:
    """Returns the overview page, the runs filtered by project key `project` and `mode`."""
    runs = queue.list_runs()
    deploys = _deploys()
    repos = projects(runs, deploys)
    tz = now.tzinfo
    state = "enabled" if paths.is_enabled() else "paused (qg disable)"
    head = (
        "<h1>qg</h1>"
        f"<p>qg {_e(state)} · runner {_e(proc.service_state())} · "
        f"read {_e(now.strftime('%Y-%m-%d %H:%M:%S %Z'))}, refreshes every {REFRESH_SECONDS} s</p>"
    )
    project_rows = [
        _guarded(lambda r=repo: _project_row(r, runs, deploys, now), 6, Path(repo).name)
        for repo in repos
    ]
    shown = [
        run
        for run in reversed(runs)
        if (not project or paths.repo_key(run.repo) == project) and (not mode or run.mode == mode)
    ]
    run_rows = [
        _guarded(lambda r=run: _run_row(r, tz), 11, f"run {run.id}") for run in shown[:RUN_ROWS]
    ]
    window = set(_nights(now))
    with_nightly = [
        repo for repo in repos if any(_night(run, tz) in window for run in _nightlies(runs, repo))
    ]
    night_rows = [row for repo in with_nightly for row in _nightly_rows(repo, runs, now)]
    rc_rows = [
        row
        for repo in repos
        for row in [_guarded(lambda r=repo: "".join(_rc_rows(r)), 4, Path(repo).name)]
        if row
    ]
    options = "".join(
        f'<option value="{_e(paths.repo_key(r))}"'
        f"{' selected' if paths.repo_key(r) == project else ''}>"
        f"{_e(Path(r).name)}</option>"
        for r in repos
    )
    modes = "".join(
        f'<option value="{m}"{" selected" if m == mode else ""}>{m}</option>' for m in MODES
    )
    form = (
        '<form method="get" action="/#runs">project <select name="project">'
        f'<option value="">all</option>{options}</select> mode <select name="mode">'
        f'<option value="">all</option>{modes}</select> '
        "<button>filter</button></form>"
        f"<p>Showing {min(len(shown), RUN_ROWS)} of {len(shown)} runs, newest first. "
        "qg lite keeps only its logs (no repository, no verdict), so lite checks are not "
        "listed.</p>"
    )
    return _page(
        "qg",
        head
        + _banner(attention(runs, deploys, now))
        + "<h2>Projects</h2>"
        + _table(
            [
                "project",
                "now",
                "last verdict on protected branch",
                "last nightly",
                "last deploy per env",
                f"forced {FORCED_DAYS} d",
            ],
            project_rows,
            "No project yet.",
        )
        + f'<h2 id="nightlies">Nightlies (last {NIGHTS} nights, projects with one in them)</h2>'
        + _table(
            ["project", "night", "run", "verdict", "took", "failing stage"],
            night_rows,
            "No nightly yet.",
        )
        + '<h2 id="releases">Release candidates (protected branch)</h2>'
        + _table(
            ["project", "ref", "file", "status"],
            rc_rows,
            "No releases/rc-*.md on any protected branch.",
        )
        + f'<h2 id="gate">Gate refusals (last {GATE_DAYS} days)</h2>'
        + _table(
            ["when", "project", "command", "ref", "reason"],
            _gate_rows(now),
            "No gate refusal.",
        )
        + '<h2 id="runs">Runs</h2>'
        + form
        + _table(
            [
                "id",
                "project",
                "branch / sha",
                "mode",
                "verdict",
                "started",
                "took",
                "stages",
                "cost $",
                "turns",
                "findings",
            ],
            run_rows,
            "No run matches.",
        ),
    )


def _detail_stage(run_id: str, name: str, stage: queue.StageState, tz: tzinfo) -> str:
    """Returns the run-detail row of one stage, with its log paths."""
    logs = (
        sorted(paths.logs_dir(run_id).glob(f"{name}*.log"))
        if paths.logs_dir(run_id).is_dir()
        else []
    )
    shown = "<br>".join(f"<code>{_e(log)}</code>" for log in logs) or NONE
    took = human(elapsed(stage.started, stage.ended)) if stage.started else NONE
    cost = NONE if stage.cost_usd is None else f"{stage.cost_usd:.2f}"
    turns = NONE if stage.turns is None else str(stage.turns)
    return (
        f"<tr><td>{_e(name)}</td><td>{_e(queue.stage_text(stage))}</td>"
        f"<td>{_e(_when(stage.started, tz))}</td><td>{_e(_when(stage.ended, tz))}</td>"
        f"<td>{_e(took)}</td><td>{_e(cost)}</td><td>{_e(turns)}</td>"
        f"<td>{_e(stage.summary)}</td><td>{shown}</td></tr>"
    )


def render_run(run_id: str, now: datetime) -> str | None:
    """Returns the detail page of run `run_id`, None when no such run exists."""
    if not RUN_ID.match(run_id) or not paths.state_file(run_id).is_file():
        return None
    tz = now.tzinfo
    run = queue.load(run_id)
    css, label, detail = outcome(run)
    facts = (
        f"<h1>run {_e(run.id)}</h1>"
        f"<p>{_e(Path(run.repo).name)} · <code>{_e(run.branch)}</code> "
        f"<code>{_e(run.sha[:12])}</code> · "
        f"{_e(run.mode)} · env {_e(run.env)} · {_chip(css, label)} {_e(detail)}<br>"
        f"created {_e(_when(run.created, tz))} · started {_e(_when(run.started, tz))} · "
        f"ended {_e(_when(run.ended, tz))} · cost $ {_e(_cost(run))} · turns {_e(_turns(run))}<br>"
        f"logs <code>{_e(paths.logs_dir(run_id))}</code></p>"
    )
    stages = _table(
        ["stage", "status", "started", "ended", "took", "cost $", "turns", "summary", "logs"],
        [_detail_stage(run_id, name, stage, tz) for name, stage in run.stages.items()],
        "No stage.",
    )

    def findings() -> str:
        """Returns the rows of the run's findings.json."""
        return "".join(
            f"<tr><td>{_e(f.id)}</td><td>{_e(f.severity)}</td><td>{_e(f.status)}</td>"
            f"<td>{_e(f.title)}</td><td>{_e(f.area)}</td></tr>"
            for f in report.load_findings(run_id)
        )

    found = _table(
        ["id", "severity", "status", "title", "area (findings carry no file)"],
        [_guarded(findings, 5, "findings.json")],
        "No finding.",
    )
    md = paths.report_md(run_id)
    text = md.read_text() if md.is_file() else "No report.md yet."
    return _page(
        f"qg run {run_id}",
        facts
        + "<h2>Stages</h2>"
        + stages
        + "<h2>Findings</h2>"
        + found
        + "<h2>report.md</h2>"
        + f"<pre>{_e(text)}</pre>",
    )


def render_rc(project: str, name: str) -> str | None:
    """Returns release candidate `name` of project key `project` read from its protected branch,
    None when the project or the file is not one the overview lists."""
    runs = queue.list_runs()
    repo = next((r for r in projects(runs, _deploys()) if paths.repo_key(r) == project), None)
    ref = protected(repo) if repo else None
    if repo is None or ref is None:
        return None
    path = f"releases/{name}"
    if path not in rc_files(repo, ref):
        return None
    text = git.show(repo, ref, path) or ""
    return _page(
        f"qg {name}",
        f"<h1>{_e(Path(repo).name)} {_e(path)}</h1><p>read from <code>{_e(ref)}</code></p>"
        f"<pre>{_e(text)}</pre>",
    )


class Handler(BaseHTTPRequestHandler):
    """Serves the pages, each read live from the state root under one snapshot of the runs."""

    def do_GET(self) -> None:
        """Routes /, /run/<id> and /rc to their pages; anything else is 404, and a request for
        another host (DNS rebinding) is 421."""
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"{HOST}:{port}", f"localhost:{port}"):
            self._send(421, _page("qg: misdirected", "<h1>Misdirected request</h1>"))
            return
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        now = datetime.now().astimezone()
        with queue.snapshot():
            if url.path == "/":
                page = render_index(query.get("project", ""), query.get("mode", ""), now)
            elif url.path.startswith("/run/"):
                page = render_run(url.path.removeprefix("/run/"), now)
            elif url.path == "/rc":
                page = render_rc(query.get("project", ""), query.get("file", ""))
            else:
                page = None
        self._send(200 if page else 404, page or _page("qg: not found", "<h1>Not found</h1>"))

    def _send(self, code: int, page: str) -> None:
        """Sends `page` as the HTML response with status `code`."""
        body = page.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(port: int) -> None:
    """Serves the UI on 127.0.0.1:`port` until interrupted."""
    server = HTTPServer((HOST, port), Handler)
    print(f"qg ui: http://{HOST}:{port}/", flush=True)
    server.serve_forever()
