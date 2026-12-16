# qg teaches and gates the release seat's loop (gaps 8-12)

The release manager's whole job is to drive the one open RC to production. qg itself carries that job: a
`qg rc next` command computes the one next step of the open RC. The holder sees it on every prompt, and a Stop gate
blocks once a final message that asks the operator for a step the loop decides. The release skill states the loop as
a duty. Four `qg rc` defects (gaps 8-11) that forced the release manager into workarounds are fixed. One active RC
(gap 12.4) is built apart and is not part of this design.

Grill of 2026-12-11; the operator accepted every recommendation ("haz los recomendados").

## Terms

- **seat loop**: the release manager's duty for the one open RC. Items not merged → hand them off (`qg rc handoff`)
  and wait. All merged → batch verify. Green → `qg rc launch`. READY → fast-forward the default branch to the READY
  sha (a legacy RC: merge rc/vNNN), deploy with `verify.deploy_command`, `qg rc close --deployed`. P0/P1 → one fix round on rc/vNNN. Avoid: workflow, procedure.
- **next step**: the one action of the seat loop the open RC needs now, computed by qg from the RC file, the inbox, git
  and the last qg run. Avoid: todo, suggestion.
- **operator-only ask**: what qg cannot do and the seat may ask the operator for: tenant consents, passwords and
  secrets, product decisions such as which RC is the one. Avoid: confirmation.

## Why

Asked whether the RC was implemented and deployed, a release manager listed what was missing and ended with
an offer to hand the next item off "if you want", then saved the lesson to its own memory. The operator: "these rules are not a
session's memory; qg must inject in its skills and hook context how qg works, how and when to use it, which commands,
which flow is allowed and which not, and have gates."

## Locked decisions

### D1. One source for the next step: `qg rc next` (q1)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. One function in qg/rc.py, command `qg rc next`; hook, gate, `qg rc show` and skill use it** | good | good | good | good |
| B. Hook computes inline; skill describes rules in prose | mixed | poor | poor | good |

**A.** `rc.next_step(repo) -> NextStep` (the RC's vNNN or none, step id, one-line text, and whether the seat can do
it itself, true for every step but `idle`, `wait_session` and `wait_run`) lives next to `show` in qg/rc.py.
`qg rc next [--json]` prints it, and `qg rc show` adds it as its last line. The guard runs `qg rc next --json --repo P`
as a subprocess, the same way it already runs `qg rc show --open-at` (it never imports qg). `next` joins
`RC_OPEN_SUBCOMMANDS`, so any session may run it.

The steps, in order (first that applies):
1. No unfinished RC → `idle: no open RC; P2/P3 and deferred wait for the next one` (step `idle`; the seat can do
   nothing; not a blocking step).
2. In a release repo, an open RC opened before the RC-branch model (no `cut_at_open`, read from the default branch)
   → `cut rc/vNNN for vNNN: qg rc cut (checkout on <default> at its tip)` (step `cut`; seat does it). Comes before every other step, `decide` included; the guard lets
   nothing land on the default branch until it is done.
3. Open RC with a pending finding entry not deferred in it → `decide finding entry N "<title>" (<source>): qg rc
   add --from-inbox N to fix it in vNNN, qg rc defer N for the next RC, or qg rc rm --inbox N --reason …` (+K more)
   (step `decide`; seat does it; docs/findings-into-rc-design.md D3). Comes before every other step of an open RC
   but `cut`.
   `qg rc defer N` appends `{"defer": N, "rc": "vNNN"}`; `qg rc move` of an item with a finding records the same.
4. Items `in` that are not merged:
   - with no handoff record → `hand off #N: qg rc handoff N` (step `handoff`; seat does it);
   - handed off to a live session → `#N with <session>: wait` (step `wait_session`; nothing to do);
   - handed off to a dead session → `#N's session ended: hand it off again: qg rc handoff N` (step
     `rehandoff`; seat does it).
5. A pending inbox entry that a merged record names → `accept merged inbox entry N: qg rc add --from-inbox N` (step
   `sync`; seat does it). Merged records of items are folded into them first and need no step.
6. Every live item is no-qa → no step of its own: the RC goes on to the batch verify and launch, and releases with a
   zero-phase release run (`verify --release --phases ""`: every stage but QA, its qa stage `skipped` "no phase
   items"). An open RC with no live item at all gets `idle: vNNN holds no item yet; P2/P3 and deferred wait for the
   next one` (step `idle`, after `decide`), and review refuses it ("nothing to release: the RC holds no live item").
7. All live items merged, no green batch verify of the base branch (the RC's rc/vNNN once cut at open, else the
   default branch) since the last code change → `batch verify: qg verify --no-qa` (step `batch_verify`; after a
   batch that was not READY it adds `(run <id> was <verdict>)`; seat does it); a batch run in flight →
   `wait for run <id>` (step `wait_run`).
8. Batch green on an open RC, and `qg rc review` lists a problem (the same `problems()` launch checks) → `fix
   what qg rc review lists before launch: <first problem> (+N more)` (step `review`; seat does it).
9. Batch green, RC open, no problem, no launch since; or a fixing RC whose blocking rows are merged and whose
   branch moved (launch checks no problem on a fixing RC) → `launch: qg rc launch`, on a fixing RC `re-verify
   rc/vNNN: qg rc launch` (step `launch`; seat does it). `next` never names launch while launch would refuse.
10. Launched, run in flight → `wait for run <id>`, or `wait for ticket <id>` before its ticket starts a run (step
   `wait_run`); finished but not synced → `run <id> ended: qg rc sync` (step `sync`).
11. Status fixing (P0/P1) → `one fix round on rc/vNNN: hand off the findings of run <id>` (step `fix_round`;
   seat does it).
12. Status ready (step `merge_deploy_close`) → `fast-forward <default> to the READY sha: git merge --ff-only <sha>
   on <default>, deploy (<deploy_command>), qg rc close --deployed <sha> --env ENV` (seat does it), `<sha>` the full
   sha of the RC's newest release run. A legacy RC (no `cut_at_open`) reads `merge rc/vNNN into <default>, deploy
   (<deploy_command>), qg rc close --deployed SHA --env ENV`. With no `deploy_command`, the deploy part reads
   `deploy as the project's CLAUDE.md says`.

Rejected: B writes the loop twice (hook and prose); they drift and cannot be tested once.

### D2. The holder sees the next step on every prompt (q2)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. Every prompt of the holder, one line** | good | good | good | mixed |
| B. Only when the next step changes | mixed | mixed | poor | good |

**A.** The holder line (guard.py `holder_line`) keeps its delta facts (inbox, merged, unregistered work, runs). The
next step is added on every prompt of the holder, outside the seen-set dedupe:
`qg rc, <project> v003 next: #3 with term_x: wait` (no RC word when the step names none; omitted when `qg rc next`
fails or times out). About 30 tokens per prompt, only in the seat's session. Rejected: B is what failed; the
session had the facts and still asked.

### D3. Stop gate: block once on a loop question (q3)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. Block once; the second stop in a row passes** | good | good | mixed | mixed |
| B. Warn on the next prompt | poor | mixed | poor | good |
| C. Block until the message has no such question | poor | mixed | poor | poor |

**A.** hooks.json gains a `Stop` entry running guard.py. On Stop, the guard acts only when all hold:
`stop_hook_active` is false; the session holds the seat of a release repo (holds_a_seat → repo_top →
has_release_branches → seat_holder, as holder_line); `qg rc next` returns a step the seat can do itself; and the final
assistant message asks the operator for permission. Detection is a case-insensitive whole-word phrase match in
the last non-empty paragraph: `si quieres`, `¿quieres que`, `quieres que`, `te parece`, `want me to`, `shall i`,
`should i`, `do you want`, `let me know if`. The final message comes from the payload's `last_assistant_message` when
present, else the last text block of a main-thread assistant line in `transcript_path` (JSONL). Output:
`{"decision": "block", "reason": "qg seat loop: the next step is <text>. If your question was about that step, the
loop decides it: do it, without asking. If it was about anything else (another action, an operator-only ask such as
consents, passwords, which RC is the one), end the turn again unchanged: the second stop passes."}`. The second stop
in a row (`stop_hook_active` true) always passes, so a real operator-only ask or a false positive never traps a turn.

Its weakest axes are risk (a phrase match misses rephrasings) and cost (one extra turn when it fires). Rejected: B
already failed (the operator had read the question); C can trap a turn on a false positive.

## Risks

- The phrase match misses rephrasings ("I can hand #3 off if you like"); the every-prompt next step is the first
  defence, the gate the second.
- A slow `qg rc next` on every holder prompt and Stop: it reuses the cached subprocess pattern and the RC_SHOW_TIMEOUT;
  on timeout the line is omitted and the gate passes (it never blocks on missing data).
- The new hooks.json `Stop` entry loads only at session start; running sessions get it after a restart.
- The list form of `branch` changes the JSON the guard reads from `qg rc show --open-at`; old strings must keep working.

## Deferred

- Detecting loop questions beyond the phrase list (a model classifier): reopen if the gate misses in practice.
