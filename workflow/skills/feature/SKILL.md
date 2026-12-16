---
name: feature
description: Builds a feature or a multi-part artifact fast and in parallel - grill the ask, one code map, briefs, background workers or subagents, check each artifact, merge, close; in a release repo the item merges into the open rc/vNNN after qg review. Use before planning, splitting, dispatching, reviewing or merging any feature work in any project. Not for a session working on a brief qg wrote (`Your brief:`) - the card at its end holds its rules.
---

# Building a feature without burning tokens

Speed first: launch every worker the plan allows at once. The rules below remove waste, not parallelism.

The order: grill the ask (Step 0), one code map, the briefs, dispatch, check each artifact, merge, close.

## Step 0: the clarification grill

Every development opens with one `/grill-with-ui <feature>` before the first brief is written and before any worker
or branch starts: a grill that opens once workers are briefed clarifies nothing. In a release repository it is the
grill of the RC item (release skill, § 1), and there is no other. Research comes before the page: what the code, the
docs, a run's report or a search can answer is read, never asked. The grill asks only what is left: behaviour, edge
cases, open product calls and acceptance criteria. Even work that looks clear opens one, with the ACs you propose:
he confirms them and presses Finish. There is no "Clear: nothing to ask" and no "settled in chat". The plan cites the
grill (`Grill: <doc>`) and each AC cites the answer it comes from. Rows that depend on an external service carry
`real: <service>`. Briefs come from that plan, never from a one-line ask. In a release repository qg refuses the item
until the operator has pressed Finish on the page (release skill, § 1).

These grills cover the project's product work only. qg's own design is never grilled: the operator's rules are the
spec. Scope (which RC a piece of work goes into) is never a
grill question: in a release repository the release manager decides it.

The grill is yours to keep open until it is finished. When a round goes up, say the page's URL and each question with
your recommendation in the chat, so the operator can also answer there ("1A 2B", "the recommended ones"). When the
wait for the page ends without a send (a timeout, a wait the harness killed), check what is pending and start it
again at once: never tell the operator to ask for it.

## Roles

- **Coordinator** (the session the operator talks to): plan, briefs, dispatch, check, merge. It never implements and
  never reads code in depth. Wide reads go to a subagent that returns the conclusion, not the dump. Before writing the
  briefs of a feature, ONE Explore subagent writes the feature's code map: the files and line ranges each piece will
  touch, the pattern to copy, the gotchas. Every brief takes its paths from it. The coordinator waits by
  notification: worker watches run in the background and re-invoke it; it never polls `claude agents` in a loop.
- **Worker**: one fresh session per brief, in its own worktree. Workers are launched with `qg worker NAME BRIEF`:
  it creates the worktree beside the checkout (`--base-branch REF` names its base:
  the open RC's `rc/vNNN` in a release repository), adds the coder card to the brief and starts the session with the
  project's `.claude/worker-profile.json` when the repository has one. A stuck worker is closed and relaunched with a
  better brief, not coached for hours.
- **Small, independent work** that does not need its own worktree goes to plain subagents (Agent tool), in parallel.

What a worker does and never does is the coder card, `../../templates/coder.md`: red first, what it runs by hand, what
it decides, when it is done, what it reports. qg adds it to every brief, so no brief, launch line or project skill
repeats it.

## The brief (front-load everything you already know)

A worker that rediscovers context costs 3-5 turns; a longer brief costs one read. The brief is the handoff text
(`qg worker NAME BRIEF`, or `qg rc handoff ITEM` in a release repository) and holds:

1. Goal. For a phase, its ACs, each with its id. For a fix, the failing evidence: the qg run id and the failure
   lines, never a guessed cause.
2. Scope: 2-3 files, or one unit with its tests. Bigger → split into more briefs.
3. Files to change and files to read for reference, as paths with line ranges taken from the code map (no pasted
   content). What the coordinator already found (the pattern to copy, the gotcha) goes here.
4. For UI, the visual check below.

What only that project asks of a worker (its test lock, how migrations are numbered, which dependencies are shared)
lives in its CLAUDE.md or in one skill of its own, which the brief's first line names. It never restates the card.

## Check the artifact, not the report

Agents report what they meant to do. The coordinator checks what happened: `git diff --stat` against the brief's
scope, the qg verdict, the running app when it applies. A scope violation or a silent failure shows in the artifact,
never in the summary. Repeated shortcuts across workers are fixed in the environment (a lint, a qg rule, a skill),
not one by one.

What the check finds inside the brief's scope goes back to the same worker, while its session is still open, as one
closing message: what to close, the red test first, commit. That covers an item its reply left open, a defect the
check found in what it built, and a base that moved. Anything outside the brief's scope is a new brief for a new
session: never chain a second brief onto a worker.

A worker's lite result holds for the base it was cut from. When that base moved before the merge (the default branch,
or `rc/vNNN` in a release repository), the worker merges the base into its branch, resolves, redoes what the base
invalidated (a migration number, a version it bumped) and runs `qg lite` again. Only that result, at exit 0, is merged.

## Visual checks

- `visual-check before.png after.png` answers in text: no change, or the % changed and the regions.
- Only when it reports an unexpected change does a subagent look at the images and return "OK" or the differences.
- An image costs up to ~1.6k tokens and stays in context for every later request: in a check loop, compare with
  `visual-check` instead of looking at every screenshot. Chrome screenshots in the main thread use `scale` ≤ 0.6.

## QA and fix rounds

- qg reruns each failing battery scenario and labels it `always fails` / `flaky k/N` / `infra` (`stages.battery` in
  verify.json); only consistent failures go to a fix brief. Infra errors and grader mistakes never open a fix round:
  a run recovers in place from a dead stack or service. Without the battery stage, re-run a failing scenario 3 times
  by hand before it counts.
- One fix round per failing run: the worker gets every failure of the run at once, with its run id and failure
  lines, never one scenario per round.
- A rate limit never fails a run: the code retries with backoff until it gets through.
- One owner per NOT READY run: the session that launched the run writes the one fix brief. In a release repository
  that is the release manager.

## Closing

Merge each branch on its `qg lite` exit 0, delete the worktree, close the worker sessions that finished. Then:

- **A release repository** (its `.qg/verify.json` lists `verify.release_branches`): the feature's sessions queue no
  run and deploy nothing. Each branch passes `qg lite` and a clean `qg review` (the guard refuses the merge
  without one); merge it into the open RC's branch `rc/vNNN`, and the
  feature stops there. qg verifies the RC tip by itself and the release manager launches the RC
  (release skill).
- **Any other repository**: one `qg verify --no-qa` on the protected branch's tip for the merged batch, and the run
  with QA only for the commit that closes a phase (qg skill).

`claude-burn --hours 8` shows what the feature cost and which sessions overspent: per session the share of fixed
preamble, calls per request and tokens per merged line (`--lines <repo>`). Look at those three.

A deployed phase is finished: its cycle was closed by the deploy, and new work takes the next phase id. qg refuses
a new verify or RC item on the closed phase.
