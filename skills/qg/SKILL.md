---
name: qg
description: How to verify work with qg, the feature verification runner - which command to use when (qg lite for every change and every commit on a branch, qg verify --no-qa only once per merged batch on the protected branch's tip, the full run with QA to close a phase, a release), how to follow a run and read its verdict, what to do with NOT READY, error, findings (P0 to P3) and a run that stays queued. Load before running any qg command, before calling a change done or verified, before a deploy, and when a repository has .qg/verify.json. Trigger words - qg, qg lite, qg verify, qg wait, qg retest, qg resume, READY, NOT READY, verify.json, .qgignore, rules ratchet, quality gate.
---

# qg: verifying a change

qg verifies a commit, never a working tree: commit first. It reads its configuration,
`.qg/verify.json`, only from the protected branch (master, else main), never from the commit
being verified. A repository's own CLAUDE.md or AGENTS.md may add rules (for example when a QA
pass is allowed); those win over this skill.

## Which command, when

| Moment | Command | What it runs |
|---|---|---|
| Every change on a branch: between iterations, after each commit, before calling anything done and before merging | `qg lite` | Foreground: static commands, the rules ratchet, the affected tests that need no database, mutants. Prints `GREEN` (exit 0) or `RED` (exit 1). No deploy verdict. Merge only on `GREEN`. On the protected branch right after a merge it checks what the merge brought; after a fast-forward add `--since ORIG_HEAD` |
| A batch of merged work, once per batch | `qg verify --feature "<name>" --no-qa` on the protected branch's tip, after the merge | Queued: every stage but the manual QA pass. Its READY covers those stages only and is never enough for a production deploy. Never for one commit, one fix or one branch |
| The commit that closes a phase | `qg verify --feature "<name>" --prd F01 --phase P1 --plan plan.md` | Queued: every stage, then the manual QA pass in a real browser walking the plan |
| A release | `qg verify --release --phases F01:P1,F02:P1 --plan-dir plans/` | The shared stages once, one QA pass per phase, one verdict |
| Before a deploy | `qg check <sha> --env prod` | Exit 0 only for a verified tree, or its clean merge with the branch it is merged into (the commits the run never saw are listed and recorded as warnings); it records the deploy, so use `--dry-run` to only ask |
| Fixing a defect that reached a deploy | `qg escape <brought-sha> <requirement\|build\|unknown> "<what>"`, on the fix's commit | Records the escape: the commit that brought it, the fix (HEAD), and whether the requirement was missing or unclear, or clear and built wrong. `qg escapes` shows the share per repo |
| A phase run's report shows a "Spec review" | Nothing to run: it is report only | Read each item against the code: a `missing`, `partial` or `wrong` one is fixed like a failing criterion, or answered in the plan with a dated decision; an `unasked` one is a behaviour your phase's commits added that the plan never asked for: remove it or add it to the plan with a dated decision. The review reads only the commits whose subject names the phase (`ENT-P2 ...`); when none does it reads the whole range from the last deploy, which holds other phases' work, and its `unasked` items are then left alone. `qg spec <run>` prints it again |

Choose the cheapest one that answers the question:

- Writing code, a commit, a fix, a branch ready to merge: `qg lite`, and nothing else. It is the inner
  loop and costs no agent. A small change never queues a run.
- The whole suites run once per batch of merged work, on the protected branch's tip:
  `qg verify --no-qa`. Before queueing, `qg status`: when a verify run of the repository is queued or
  running, queue nothing; your merged commit goes in the next batch.
- A repository whose verify.json sets `verify.batch_only` enforces this: `qg verify` refuses any ref
  that is not the protected branch's tip, and refuses a plain verify while another verify run of the
  repository is in flight. A phase close (`--prd --phase`) and a release are queued from that tip too.
  A `--release` asked while a run is in flight is accepted as a ticket (`tk-...`): it queues and joins
  the next release, which takes every waiting phase on the tip of that moment. Wait on the ticket,
  `qg wait tk-...`; never chain `qg wait <run>; qg verify --release`. `qg report tk-...` and
  `qg cancel tk-...` (withdraws only your phases) take the ticket too.
- The manual QA pass costs the most (an agent in a browser, tens of minutes). Queue it only for
  the commit that closes a phase, or for a release. Never for an intermediate commit.
- Never run the whole test suite, a test directory or the linters by hand to "check": that is
  what `qg lite` and `qg verify` are for. By hand, run only the test files you wrote; in a
  project where one test compiles and links everything (Rust), not even those: the repository's
  `## Verification (qg)` section says which case it is.

The text handed to qg is English: the `--feature` name and the plan's headings and text.

## Opening a phase

A phase closes against acceptance criteria, and each one is a test you see red before you change
code and green when the phase closes: red to green is the definition of done. Read
`acceptance-criteria.md`, next to this file, when the phase opens, whether the request brings
criteria or not. It says what counts as a criterion, how many, what to decide yourself and what
to ask, what counts as a red and where it is recorded, and how qg reads the
`@<prd>-<phase>-ACnn` tags.

## Following a run

`qg verify` prints the run id and returns; the run is queued.

- `qg wait <id>` blocks until it ends. Exit 0 READY, 1 NOT READY, 2 aborted, 3 timeout, 4 paused.
  Run it in the foreground with a timeout; do not poll in a loop.
- `qg status` shows what runs, what waits and why.
- `qg report <id>` prints the report: the verdict, the reasons, each stage and each finding.

## What each outcome asks of you

| Outcome | What to do |
|---|---|
| READY | Done for the stages it ran. Say which run id and which stages |
| NOT READY, a stage failed | Read the failing stage in `qg report <id>`, fix the code on a branch, `qg lite` until `GREEN`, merge; the next batch run verifies the fix. Never weaken an assertion or skip a test |
| NOT READY, findings | P0 and P1: fix, commit, `qg retest <id>` (every stage runs again). An open P1 can instead be accepted by the operator with `qg ack`; that is the operator's call, never yours. P2 and P3 never block: fix and close with `qg fixed <id> <finding> --commit <sha> --note "..."` |
| `error` | The run did not finish; it says nothing about the code. Read the reason: an infrastructure cause (stack not ready, a service unit, a usage limit) is fixed or waited out, then `qg resume <id>` reuses the stages that passed |
| Cancelled or failed for a cause now fixed, same commit | `qg resume <id>` |
| A defect you fix was already deployed (the operator, a user or an audit found it) | Once the fix is committed: `qg escape <the commit that brought it> <cause> "<the defect>"`. Find that commit in the history (`git log -S`, `git blame`); never guess it from a commit message. The cause is your judgement after reading the request: `requirement` (missing or unclear), `build` (clear and built wrong), `unknown` |
| The run stays queued | `qg status` names the reason (memory, a free slot, disk, another run's Playwright stage, `paused`). Waiting is the answer to all but `paused`, which is the operator's switch (`qg enable`) |

Never report a result you did not get from a run: name the run id.

## Refusals you will meet

- `has uncommitted changes ... commit or stash first`: the worktree is dirty. Commit.
- `verifies only joint batches on <branch>: ... is not its tip`: the repository sets
  `verify.batch_only`. `qg lite` on your branch, merge it; the batch is verified from the tip.
- `verifies one batch at a time: run <id> ... is queued` (or `running`): a batch is in flight. Queue
  nothing; your merged commit goes in the next one. (A `--release` is never refused for this: it
  prints a ticket and waits; `qg wait <ticket>`.)
- `<ref> has no .qg/verify.json`: the configuration is not on the protected branch. Merge it there.
- `verify.json changed in this branch: not used`: expected. A change to the configuration counts
  once it is on the protected branch.
- `new-comment`, `new-markdown` in the static stage: the rules ratchet refuses a comment or a
  markdown file the commit adds. Say it in a name or a one-line docstring; keep notes out of the
  repository.
- `unknown key(s)` in the runner's journal, runs stuck queued: the runner predates a key of the
  configuration. Restarting `qg-runner` is the operator's step; tell them, do not do it.

## Do not

- Do not edit `.qg/verify.json` on a branch to make a run pass; it is not read from there.
- Do not restart, stop or kill the runner, and do not cancel another session's run.
- Do not queue a second run of the same commit while one is in flight; wait for it.
- Do not queue `qg verify` for a commit, a fix or a branch: that is `qg lite`. A full run is one per
  merged batch, on the protected branch's tip.
- Do not touch `~/.local/state/qg` by hand.

The full reference (every key of the configuration, the stages, the verdict rules) is the README
of the qg repository; `qg <command> --help` gives each command's options.
