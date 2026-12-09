---
name: feature
description: Load before building a feature or an artifact with several parts, in any project — planning it, splitting it into briefs, dispatching Orca workers or subagents, reviewing and merging their work, or checking it visually. The way of working - fast and parallel, Opus everywhere, no tokens burnt for nothing.
---

# Building a feature without burning tokens

Speed first: launch every worker the plan allows at once. The rules below remove waste, not parallelism.

## Step 0: score the ask, grill it when it is complex

Before the code map and the briefs, score the request: one point per signal that holds.

1. It leaves two or more behaviour or design choices open, things the operator did not say and you would be guessing.
2. It crosses two or more layers: agent or prompts, backend, frontend, channels, billing, data model.
3. It adds a table, a migration, a new add-on or an external integration.
4. It changes what a customer receives, money, identity, or an area a signed decision or PRD governs.
5. It needs three or more briefs.

- **0–1 points**: plan and dispatch.
- **2 or more points**: run `/grill-with-ui <feature>` with the operator first. Briefs are written from the grill's
  design doc, never from the one-line ask.

Write the score and the signals that held at the top of the plan. At closing, set them next to what the feature
actually cost: fix rounds, briefs, and `claude-burn`. A feature that scored under 2 and still needed a fix round or a
re-brief marks a signal the rubric missed; add it here.

## Roles

- **Coordinator** (the session the operator talks to): plan, briefs, dispatch, check, merge. It never implements and
  never reads code in depth. Wide reads go to a subagent that returns the conclusion, not the dump. Before writing the
  briefs of a feature, ONE Explore subagent writes the feature's code map (`<feature>-map.md` next to the briefs): the
  files and line ranges each piece will touch, the pattern to copy, the gotchas. Every brief takes its paths from it.
  The coordinator waits by notification: `qg wait <run>` and worker watches run in the background and re-invoke it; it
  never polls `qg status` or a terminal list in a loop.
- **Worker**: one fresh session per brief, in its own worktree (Orca: load `orchestration` for the mechanics). Orca
  workers are launched with `orca-worker NAME BRIEF`; repos with a profile in the plugin's `profiles/` get the lean
  settings and the guard refuses the direct `orca worktree create --agent claude` there. It does the brief, commits,
  runs `qg lite`, reports in ≤5 lines and closes. Never chain a second brief onto a worker: more work = a new session
  with a new brief. A stuck worker is closed and relaunched with a better brief, not coached for hours. Reads are
  batched: `peek` or several commands in one call, never one lone grep or file slice per turn; an exploration wider than
  the brief's paths goes to an Explore subagent that returns paths and ranges.
- **Small, independent work** that does not need its own worktree goes to plain subagents (Agent tool), in parallel.

## The brief (front-load everything you already know)

A worker that rediscovers context costs 3-5 turns; a longer brief costs one read. Each brief holds:

1. Goal and the definition of done, in one or two sentences.
2. Scope: 2-3 files, or one unit with its tests. Bigger → split into more briefs.
3. Files to change and files to read for reference, as paths with line ranges taken from the code map (no pasted
   content). What the coordinator already found
   (the cause, the pattern to copy, the gotcha) goes here.
4. How to verify: the command (`qg lite`, the project's `verify` skill) and, for UI, the visual check below.
5. What to report: ≤5 lines — commit sha, verdict, anything left open.

`brief-lint <brief>` must pass before dispatch.

## Check the artifact, not the report

Agents report what they meant to do. The coordinator checks what happened: `git diff --stat` against the brief's
scope, the qg verdict, the running app when it applies. A scope violation or a silent failure shows in the artifact,
never in the summary. Repeated shortcuts across workers are fixed in the environment (a lint, a qg rule, a skill),
not one by one.

## Visual checks

- `visual-check before.png after.png` answers in text: no change, or the % changed and the regions.
- Only when it reports an unexpected change does a subagent look at the images and return "OK" or the differences.
- An image costs up to ~1.6k tokens and stays in context for every later request: in a check loop, compare with
  `visual-check` instead of looking at every screenshot. Chrome screenshots in the main thread use `scale` ≤ 0.6.

## QA and fix rounds

- Where the project has qg's `battery` stage (`stages.battery` in verify.json), qg already does the first two rules:
  it reruns, labels `always fails` / `flaky k/N` / `infra`, and its NOT READY is the one batch for the fix brief.
  Elsewhere, apply them by hand.
- Before a fix round, re-run every failing scenario 3 times; only consistent failures go to a fix brief. Infra
  errors (rate limit, dead stack) and grader mistakes are reported apart and never open a fix round.
- One fix round per batch: the worker gets every consistent failure of a battery run at once, never one scenario per
  round.
- A rate limit never fails a run: the code retries with backoff until it gets through.
- One owner per NOT READY run: the session that launched the run writes the one fix brief. Other sessions do not open
  rounds on a run they did not launch.

## Closing

Merge, delete the worktree, close the worker sessions that finished. Run the full qg once on the protected branch at
the end of the feature. `claude-burn --hours 8` shows what the feature cost and which sessions overspent: per session the share of fixed
preamble, calls per request and tokens per merged line (`--lines <repo>`). Look at those three.
