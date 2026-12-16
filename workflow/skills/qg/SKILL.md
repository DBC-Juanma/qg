---
name: qg
description: Verifies work with qg, the feature verification runner - which command when (qg lite per change, the batch verify the runner queues on the RC tip, the release run with QA), how to read a verdict, what to do with NOT READY, findings P0-P3, a queued or errored run, and what an RC run reruns or carries. Use before running any qg command, before calling a change done or verified, before a deploy, and in any repo with .qg/verify.json. Triggers - qg, qg lite, qg verify, qg wait, qg retest, qg review, READY, NOT READY, verify.json, battery. Not for a session working on a brief qg wrote (`Your brief:`) - the card at its end holds its rules.
---

# qg: verifying a change

qg verifies a commit, never a working tree: commit first. It reads its configuration,
`.qg/verify.json`, from the default branch (origin/HEAD's branch, else master, else main), never
from the commit being verified. In a release repo (that verify.json lists `verify.release_branches`)
with an RC open, qg reads it from that RC's branch instead, work merges into it, and the batch
verify runs on the open RC's branch `rc/vNNN` at its tip: the runner queues it by itself after
each merge. The default branch only fast-forwards to a READY sha (release skill). In a release repo
the release and any run with QA are the release manager's; every other session stops at a `qg lite`
that exits 0, a clean `qg review` of its branch and the merge into `rc/vNNN`, and queues and waits on nothing. A repository's own CLAUDE.md or
AGENTS.md may add rules (for example when a QA pass is allowed); those win over this skill.

`qg verify` never runs in place on a primary checkout (the repository's main clone): from there the
run verifies the committed sha in its own detached worktree, so uncommitted edits in the checkout
and merges during the run do not touch it. Only a linked worktree (`git worktree add`, `qg worker`) that is
clean at the ref is used in place; what the stages create there is removed when the run ends.

## Which command, when

| Moment | Command | What it runs |
|---|---|---|
| Every change on a branch: between iterations, after each commit, before calling anything done and before merging | `qg lite` | Foreground: static commands, the rules ratchet, the affected tests that need no database. Prints `RED` (exit 1), `GREEN` (exit 0: nothing failed and a test ran) or `NO TEST RAN: <why>` (exit 0: nothing failed, no test ran). No deploy verdict. Merge only on exit 0: `NO TEST RAN` passes like `GREEN` and says the change went untested. On the default branch, or the open RC's `rc/vNNN`, right after a merge it checks what the merge brought; after a fast-forward add `--since ORIG_HEAD` |
| A batch of merged work, once per batch | `qg verify --feature "<name>" --no-qa` on the protected branch's tip, after the merge (release repo: the runner queues it on the `rc/vNNN` tip by itself) | Queued: every stage but the manual QA pass. Its READY covers those stages only and is never enough for a production deploy. Never for one commit, one fix or one branch |
| The commit that closes a phase | `qg verify --feature "<name>" --prd F01 --phase P1 --plan plan.md` | Queued: every stage, then the manual QA pass in a real browser walking the plan |
| A release | `qg verify --release --phases F01:P1,F02:P1 --plan-dir plans/` | The shared stages once, one QA pass per phase, one verdict |
| Before a deploy | `qg check <sha> --env prod` | Exit 0 only for a verified tree, or its clean merge with the branch it is merged into (on prod of a release repo only a release run of an `rc/` branch counts; the commits the run never saw are listed and recorded as warnings); it records the deploy, so use `--dry-run` to only ask. The prod deploy of a ready RC is recorded by `qg rc close --deployed`, after it happened |
| Fixing a defect that reached a deploy | `qg escape <brought-sha> <requirement\|build\|unknown> "<what>"`, on the fix's commit | Records the escape: the commit that brought it, the fix (HEAD), and whether the requirement was missing or unclear, or clear and built wrong. `qg escapes` shows the share per repo |
| A phase run's report shows a "Spec review" | Nothing to run: it is report only | Read each item against the code: a `missing`, `partial` or `wrong` one is fixed like a failing criterion, or answered in the plan with a dated decision; an `unasked` one is a behaviour your phase's commits added that the plan never asked for: remove it or add it to the plan with a dated decision. The review reads only the commits whose subject names the phase (`F01-P2 ...`); when none does it reads the whole range from the last deploy, which holds other phases' work, and its `unasked` items are then left alone. `qg spec <run>` prints it again |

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

## Inside an open RC, a batch verify runs only what is pending

A plain `qg verify` on the open RC's `rc/vNNN` chains to the newest passed or failed run of that branch whose
commit is an ancestor of the new one (an errored or cancelled run, a phase run and a `qg battery` run
are never links). The static stage runs whole. The backend, frontend, Playwright and battery stages
run only what the diff since that run selects, plus what that run failed or marked flaky or infra;
every other pass is carried, and the report lists each carried item with the run that executed it.
The verdict counts the run's own results and the carried passes. A change to `.qg/verify.json`
makes every stage run its full selection, a Python lockfile the backend, a Node lockfile the
frontend and Playwright, the Playwright surface map Playwright; so does a stage the linked run did
not finish with readable results (a timeout, a crash, a stage that did not run). A phase's passed QA is carried the same way while its plan is the same and
the commits since touch nothing of the phase: the paths its plan declares on `paths:` lines, else
the files of the commits whose subject names the phase (`PRD-P1` or `PRD:P1`) or one of its
findings; release files, files `.qgignore` matches, test files and anything under `tests/`, `e2e/`,
`docs/`, `tasks/`, `.claude/`, `.qg/` or `.github/` never touch a phase (a markdown file elsewhere
does). `qg retest`, `qg resume`, `--force`, a release run (`qg verify --release`, which `qg rc launch` queues),
a phase run (`--prd --phase`) and `qg battery` do not chain: every stage they hold runs again. A
release run still carries a phase's passed QA under the rule above.

So after a fix inside an RC, nobody asks for a full run "to be safe": the fix merges into `rc/vNNN`
and the batch verify the runner queues checks the fix and what it touches.

## The battery

Where verify.json configures `stages.battery`, the stage runs when the change touches the agent
paths `stages.battery.paths` names; any other change passes it unrun. A plain `qg verify` then runs
the whole battery, and the nightly runs it whole once a day. Inside an RC's chain the stage runs
the scenarios mapped to the change since the linked run plus the ones that run left failed, flaky or
infra, whether or not the change touches the agent paths. A release never does: it runs only the
scenario ids `stages.battery.scenarios` maps to the change, and with no map, or nothing mapped, the
stage is `skipped` and never makes the release NOT READY. qg reruns each scenario that did not pass
(`reruns` times) and labels it `passed`, `always fails`, `flaky k/N` or `infra`; when the project
sets `stages.battery.gate`, that command judges the labels and its exit code is the stage's verdict
(a gate that exits 0 while more than half the scenarios always fail, none of them among the ids it
prints as `known:`, still fails the stage); without a gate the stage fails only on `always fails`.
qg keeps no baseline: "not worse than the baseline" is the project's gate, never a judgement you
make by reading the labels. Nobody runs the battery by hand or boots a stack for it:
`qg battery REPO REF --scenarios a,b` queues the scenarios you name, and never gates a deploy.

## Opening a phase

A phase closes against acceptance criteria, and each one is a test you see red before you change
code and green when the phase closes: red to green is the definition of done. Read
`acceptance-criteria.md`, next to this file, when the phase opens, whether the request brings
criteria or not. It says what counts as a criterion, how many, what to decide yourself and what
to ask, what counts as a red, and how qg reads the
`@<prd>-<phase>-ACnn` tags. It applies to every phase of an RC item and every phase closed with
`--phase`.

## Following a run

`qg verify` prints the run id and returns; the run is queued.

- `qg wait <id>` blocks until it ends. Exit 0 READY, 1 NOT READY, 2 aborted, 3 timeout, 4 paused.
  Run it in the foreground with a timeout; do not poll in a loop. A NOT READY ends with the
  report's `What blocks:` lines and `Next:` command.
- `qg status` shows what runs, what waits and why.
- `qg report <id>` prints the report: first the verdict, what blocks it and the next command, then
  each stage and each finding. The line pushed to your session carries the same blockers and command.
  Every reader (`qg wait`, `qg status`, the report, the pushed line, the UI) calls a READY of a
  run without QA `READY (no QA)`: it is not a deploy verdict. `qg check` reads the same stored
  verdict: it refuses a run its report calls READY only for an open P0/P1 recorded on its tree.

## What each outcome asks of you

| Outcome | What to do |
|---|---|
| READY | Done for the stages it ran. Say which run id and which stages |
| NOT READY, a stage failed | Read the failing stage in `qg report <id>`, fix the code on a branch, `qg lite` until it exits 0, merge; the next batch run verifies the fix. In a release repo the fix comes as one handoff with the run id and the failure lines. Never weaken an assertion or skip a test |
| NOT READY, findings | P0 and P1: fix, commit, `qg retest <id>` (every stage runs again); in a release repo the fix merges into `rc/vNNN` and the release manager launches the RC again. An open P1 can instead be accepted by the operator with `qg ack`; that is the operator's call, never yours (in a release repo `qg ack` needs `--design`, the doc of his finished grill on that finding). A finding that is not a defect is dismissed, not fixed: `qg dismiss <id> <finding> --why "..."`, by the operator with that same `--design` for a P0 or P1, by the release manager for a P2 or P3. P2 and P3 never block: fix and close with `qg fixed <id> <finding> --commit <sha> --note "..."` |
| `error` (`error in qa`: the stage it stopped in) | The run did not finish; it says nothing about the code. A run recovers in place from a dead stack or a service that fails to start; an error that remains (a usage limit) is waited out, then `qg resume <id>` reuses the stages that passed |
| Cancelled or failed for a cause now fixed, same commit | `qg resume <id>`; in a batch-only repo it is refused, like `qg retest`, while another run is in flight: `qg wait` the one it names |
| A defect you fix was already deployed (the operator, a user or an audit found it) | Once the fix is committed: `qg escape <the commit that brought it> <cause> "<the defect>"`. Find that commit in the history (`git log -S`, `git blame`); never guess it from a commit message. The cause is your judgement after reading the request: `requirement` (missing or unclear), `build` (clear and built wrong), `unknown` |
| The run stays queued | `qg status` names the reason (memory, a free slot, disk, another run's Playwright stage, `paused`). Waiting is the answer to all but `paused`, which is the operator's switch (`qg enable`) |

Never report a result you did not get from a run: name the run id.

## Which tool for what

- Write a file, a plan or a document: the Write tool. Change one: the Edit tool. Never a heredoc, `cat >`, `sed -i`
  or an inline script that writes it.
- Read: the Read tool for a file (in ranges for a long one), Grep and Glob to search. `qg rc show` and
  `qg rc review` to read a release candidate, never its file by shell.
- The shell is for running programs: `git`, `qg`, the project's own commands.
- Wait for something: run it in the background and wait for its notice. No `sleep`.
- A refusal of the guard names its rule. Do the step with the tool above that fits it. If the step is one only the
  release manager does (a `qg rc` write, a deploy, an edit of `releases/rc-v*.md`), it is not yours: stop and say so.
  Never reword a command so that the guard stops matching it.

## Refusals you will meet

- `has uncommitted changes ... commit or stash first`: the linked worktree verified in place is
  dirty. Commit.
- `verifies only joint batches on <branch>: ... is not its tip`: the repository sets
  `verify.batch_only`. `qg lite` on your branch, merge it; the batch is verified from the tip.
- `verifies one batch at a time: run <id> ... is queued` (or `running`): a batch is in flight. Queue
  nothing; your merged commit goes in the next one. (A `--release` is never refused for this: it
  prints a ticket and waits; `qg wait <ticket>`.)
- `runs QA only on the tip of a release branch`: a release repo takes a run with QA (a release, a
  phase close) only on an `rc/` branch's tip, and that run is the release manager's. Stop at
  a `qg lite` that exits 0 and the merge into `rc/vNNN`.
- `<ref> has no .qg/verify.json`: the configuration is not on the branch qg reads it from (the open
  RC's `rc/vNNN`, else the default branch). Merge it there.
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
- Do not touch `~/.local/state/qg` by hand.

The full reference (every key of the configuration, the stages, the verdict rules) is the README
of the qg repository; `qg <command> --help` gives each command's options.
