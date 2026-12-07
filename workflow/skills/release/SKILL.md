---
name: release
description: Load before cutting, verifying, fixing, deploying or closing a release candidate, before deciding whether new work or a finding goes into the current release or the next, and before writing a project's releases/rc-vNNN.md. The release manager's procedure (operator-approved 2026-12-07) - one RC file per release in the repo's releases/, a branch rc/vNNN cut from master and verified with qg, merged into master on READY and master deployed, P0/P1 fixed inside the RC, P2/P3 carried to the next.
---

# Release candidates

The release manager owns releases, quality and the path to production. One session holds that role per project.
Feature sessions and workers build on their own branches and merge into master as always; they never edit an RC
file and never deploy.

## Who the release manager is

The session whose id is in `~/.local/state/qg/release-manager`. Only the operator names it: the session shows its id
with `/dbc-workflow:whoami`, and the operator types `! qg-release-manager <session_id>` at that session's prompt (a
`!` command runs no hooks) or runs it in a terminal; `qg-release-manager` alone shows the holder (operator only: the guard denies sessions any
command mentioning `release-manager`). In a repository whose
master `.qg/verify.json` lists `verify.release_branches`, the dbc-workflow guard denies every other session (its
subagents included) `qg verify --release` or with QA, `qg check --unverified`, `deploy_vps.sh`, creating, pushing or
deleting `rc/` branches and editing `releases/*.md`, matched on the command text whatever wraps it.

## What the release manager does directly, and what it hands off

- Directly: write the RC files, create the `rc/` branches and merge them into master, run qg and the deploy script.
- By handoff to the project's own session: project config changes (`.qg/verify.json` and the like) and every code
  fix, including the P0/P1 fixes that land on `rc/vNNN`.

## The files

- `releases/rc-vNNN.md` in the project repo, one per RC, from `templates/rc.md` of this plugin (three digits,
  counting up). The project allows them past qg lite's new-markdown rule with `"releases/**"` in `.qg/verify.json`
  `rules.markdown_allow`.
- Edit them only on master, never on `rc/vNNN` (an edit there changes the verified tree, and `qg check` no longer
  recognises it) and never on feature branches.
- The file records decisions: scope, what was added or moved and when, what was deferred, acks, the branch commit,
  every verification run, the merge and the deploy. qg holds the facts: link run and finding ids, never copy a
  status that will go stale.
- Two RC files are always open: the current one (open or frozen) and the next one, so deferred work has a place.
- Status of an RC: `open` (taking scope) → `frozen` (branch cut) → `verifying` → `ready` → `deployed` (merged into
  master and master deployed) → `closed`. `abandoned` when its scope moves wholesale to the next RC.

## Intake: every new piece of work

When the operator asks for more work, ask before anything else: does it go into RC vNNN or into the next one? State
the current RC's status in the question. A frozen RC takes only P0/P1 fixes, so new work on a frozen RC goes to the
next one unless the operator says otherwise. Record the answer in the scope table of the chosen RC with its
`PRD:phase` tag and the date.

Every scope item carries a `PRD:phase` tag, and its branch name and merge commit subject start with it. qg reuses
a phase's QA only for commits it can attribute to another phase; today its tag pattern reads `PRD-<n> P<n>` ids
(`YED-76 P1`), so check `qg/phase_scope.py` PHASE_TAG accepts the project's PRD ids before counting on the reuse.
Until it does (R6), every RC verification repeats the QA of every phase in its scope.

## Freeze

1. Every scope item of the RC is merged into master and passed `qg lite`. An item that is not on master moves to
   the next RC (record it in both files).
2. Create the branch at master's tip: `git branch rc/vNNN <sha>`. Record the sha and date; status `frozen`.
3. From now on master keeps moving with next-RC work; `rc/vNNN` takes only P0/P1 fixes.

## Verify

1. Master's `.qg/verify.json` must list `"release_branches": ["rc/*"]`; qg reads it from the protected branch, not
   from the verified one.
2. One release run on the branch tip: `qg verify --release --ref rc/vNNN --phases <PRD:phase,...> --plan-dir <dir>
   --env <env>`.
3. Record the run id, verdict and the QA cost from `qg report` in the verification log.

## Triage the findings of a release run

- P0 and P1: blocking, fixed inside this RC. List them all in "Blocking findings" with run and finding ids. One fix
  round per verdict: a single handoff carries every blocking finding of the run (never one finding per round). Fix
  branches start from `rc/vNNN`, pass `qg lite`, merge into `rc/vNNN`, then one new release run. Re-run a failing
  battery scenario three times before it opens a fix round; infra errors and grader mistakes never do.
- P2 and P3: never block. Copy each into the next RC's "Carried in" as pending work, with its ids, and close nothing.
- An acknowledged P1 (`qg ack`) is recorded under Decisions with who acknowledged it and why.

## Merge and deploy

1. On READY, merge `rc/vNNN` into master. If master did not move, master simply moves to the RC tip.
2. If master moved during the verification, the merge commit is accepted without verifying again: `qg check`
   accepts the clean merge of a verified parent and lists the commits the run never saw. Record those commits in
   the next RC's "Carried in" as "entered unverified in vNNN".
3. A merge with conflicts or hand edits is not deployed: resolve on `rc/vNNN` and verify again.
4. Deploy master with the project's deploy script, which runs `qg check` and deploys only from master. Record the merge sha, env, commit, time and the `qg check` result; status `deployed`,
   then `closed` once the RC file is final.

## Forced deploys

Only on the operator's order, a commit is deployed without a READY verdict. Record it in the current RC file's
Deploy section (commit, time, the order and its reason) and with `qg escape`. The commit joins the current RC's
scope, so its next verification covers it.

## What the RC file is not

Not a task list for workers (handoffs carry the work) and not a copy of qg reports. Keep each entry to one line with
its ids.
