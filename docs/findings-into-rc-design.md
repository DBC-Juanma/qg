# Nightly and dream findings into the project's RC

Whatever a release project's nightly or dream finds reaches its RC inbox by itself, as a finding entry. The release
seat holder decides each one through `qg rc next`: fix it in the open RC, defer it to the next, or drop it with a
reason. An RC that holds only no-qa items (findings or other no-qa
work) can now release.

## Terms

- **Finding entry**: an RC inbox entry filed by the nightly or the dream, carrying `source` and `finding`. Avoid:
  "task", "ticket".
- **Source**: `nightly <date>` or `dream <date>`. Avoid: "origin".
- **Finding id**: `S-xxxxxx` (audit backlog id), `B-xxxxxx` (a nightly battery failure group), `dream-<date>-<n>`.
- **Decide**: the holder's step on a pending finding entry: accept (fix in vNNN), defer (next RC) or drop with a reason.

## Why

Operator, 2026-12-11: "meter en RC lo que encuentre de la nightly y la dream … TU NO DECIDES NADA, ES COSA DEL
MANAGER". Today audit findings stop in the simplify backlog, dream questions stop
in its report, and nothing reaches the release seat.

## Locked decisions

### D1. A finding entry is a no-qa entry with `source` and `finding`, and no branch

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. no-qa entry, reason `finding <id> from <source>`, fields `source`/`finding`, no branch** | good | good | mixed | good |
| B. a third entry kind | mixed | mixed | mixed | good |

A reuses every no-qa path (review, accept, move, show). B would add a kind every reader must learn. A's weakest axis
is risk: a branchless accepted item is flagged by review ("no branch or merge sha") until the fix lands, which is the
intended nag. `Entry` and `Item` both gain `source: str | None` and `finding: str | None` (last, default None), so
accept and move keep them. `qg rc propose --finding ID --source SRC` sets the no-qa reason itself, files no branch
(the CLI does not fill one from HEAD) and skips the protected-branch refusal. `inbox()` reads the new keys.

### D2. An RC that holds only no-qa items releases with a zero-phase release run

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. yes, verified by a release run with no phases** | good | good | mixed | good |
| B. no, wait for a phase item | poor | mixed | good | good |

Operator: "ok" to releasing a no-qa-only RC on its READY. `qg rc launch` queues `verify --release` with an empty
phase list. That run has every stage except QA: its qa stage is `skipped` ("no phase items", advisory as today),
`release.integrity` no longer blocks on zero phases, the CLI accepts an empty `--phases` for a release. It keeps
`mode == "release"`, so `gate.accepted`, `_newest`, `sync`, pending tickets and the prod deploy check work unchanged.
`next_step` drops the `wait_phase` step and `problems` drops "no item has a phase"; an RC with no live item at all is
still refused ("nothing to release"). The weakest axis is risk: no QA walks it, but its items have no phase for QA.
Traced path: `_await_phases` returns at once with no declared phase; `release.qa_stage` and `release.integrity` are the
two places that say "declares no phases" (the first becomes `skipped`, the second stops blocking); `report.evaluate`
treats a skipped qa as advisory even when the prod policy lists `qa`; `release.partial` finds nothing.
Nothing stops a hand-made empty release (`qg verify --release` with an
empty `--phases`): it runs the same stages as `qg verify --no-qa` plus the release's own checks, and says "no phase
items" on its qa stage.

### D3. The holder decides findings through `qg rc next`

On an open RC, before every other step but `cut` (an RC opened before the RC-branch model is cut first), `next_step`
returns step `decide` (seat_can_do true) while a pending finding entry is undecided: `decide finding entry N
"<title>" (<source>): qg rc add --from-inbox N to fix it in vNNN, qg rc defer N for the next RC, or qg rc rm --inbox
N --reason …` (+K more). `qg rc defer N` appends
`{"defer": N, "rc": "vNNN"}` to the inbox; an entry deferred in the current RC is not asked again until the next RC
opens. `qg rc move ID` on an item with a finding sends it back to the inbox and also records the defer for the
current RC, so `decide` does not ask again in the same RC. An accepted finding is a branchless item, so the next step
hands it off. The guard already shows the next step
on every holder prompt and the Stop gate pushes it, so the holder sees findings with no guard change. A verifying or
fixing RC does not ask: entries wait for the next open RC.

### D4. Nightly files what the night found first

After `nightly_tasks.write` and `nightly.notify` in `executor.finalize`, in a repo with `release_branches` and an RC
file, `qg/findings.py` files:
- each audit finding ingested by this night (backlog items whose `run_id` is in the run's `retest_of` lineage, lens not
  `simplify`): one entry per P0/P1 (`finding` = its id); one entry per night for all P2/P3 (`finding` = their ids
  comma-joined, notes = the backlog path);
- each battery failure group of the night's tasks but infrastructure ones (rate limit, dead stack: never a fix
  round): one entry, `finding` = `B-` + 6 hex of sha1(repo, check, signature); a failed battery stage that named no
  scenario is keyed by `stage <kind>`, so its changing counts do not file it again.
The no-qa reason is `finding <id> from <source>` for one id and `<N> findings from <source>` for the P2/P3 entry (the
reason lands in the RC table cell; the ids stay only in `finding`).
Every id already named by any inbox line (pending, taken or dropped) is skipped, so a dropped finding never comes back.
No backfill; nothing in audit.py, its prompts or scope changes. Filing runs after notify, so a filing error never hides
the night's alert, and it is not caught (fail fast): the run's final state is already written, so `runner.reap`
does not abandon or requeue it; the traceback lands in executor.log.

### D5. Dream files undecidable decisions

In a project with RCs, step 4 of `workflow/skills/dream/SKILL.md` files every decision the pass cannot take with
`qg rc propose --finding dream-<date>-<n> --source "dream <date>" …`, lists them in the report as filed with their entry
numbers, and asks the operator nothing. A project without RCs is unchanged.

### D6. qg:release says who decides

Intake (§1) and the grill (§2): finding entries are decided by the seat holder (accept, defer, drop with a reason) and
never go to the operator. The grill for other items stays as it is.

## Risks

- The executor runs inside qg-runner: D4 is live only after a runner restart (with no run in flight).
- A night with many P0/P1 files many entries; the holder decides each (no cap, by the operator's rule).
- A filing error after notify shows only in executor.log; that night's findings are filed by nobody.
- A battery `B-` id is stable, so a failure that was dropped, fixed and later regressed is not filed again.
- Zero-phase release is reachable by hand (`qg verify --release --phases ""`); it still runs every other stage.
