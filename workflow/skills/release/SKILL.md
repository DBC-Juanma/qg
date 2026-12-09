---
name: release
description: Load before cutting, verifying, fixing, deploying or closing a release candidate, before deciding whether new work or a finding goes into the current release or the next, and before running qg rc or writing a project's releases/rc-vNNN.md. The release manager's procedure - one RC file per release in the repo's releases/, a branch rc/vNNN cut from master and verified with qg, merged into master on READY and master deployed, P0/P1 fixed inside the RC, P2/P3 carried to the next.
---

# Release candidates

The release manager owns releases, quality and the path to production. One session holds that role per project.
Feature sessions and workers build on their own branches and merge into master as always; they never edit an RC
file and never deploy, and hand finished phases in with `qg rc propose`.

## Who the release manager is

The session whose id is in `~/.local/state/qg/release-manager`. Only the operator names it: the session shows its id
with `/qg:whoami`, and the operator types `! qg-release-manager <session_id>` at that session's prompt (a
`!` command runs no hooks) or runs it in a terminal; `qg-release-manager` alone shows the holder (operator only: the guard denies sessions any
command mentioning `release-manager`). In a repository whose
master `.qg/verify.json` lists `verify.release_branches`, the qg guard denies every other session (its
subagents included) `qg verify --release` or with QA, `qg check --unverified`, the deploy script that
`verify.deploy_command` names (none when the key is absent), creating, pushing or
deleting `rc/` branches, editing `releases/*.md` and `qg rc new|add|rm|move|set|launch|sync|close`, matched on the
command text whatever wraps it. `qg rc show`, `qg rc review` and `qg rc propose` stay open to every session.

## What the release manager does directly, and what it hands off

- Directly: run `qg rc` for every RC write, merge `rc/` branches into master, run qg and the deploy script.
- By handoff to the project's own session: project config changes (`.qg/verify.json` and the like) and every code
  fix, including the P0/P1 fixes that land on `rc/vNNN`.

## The files

- `releases/rc-vNNN.md` in the project repo, one per RC (three digits, counting up). `qg rc new` creates it from
  `templates/rc.md` of this plugin. The project allows them past qg lite's new-markdown rule with `"releases/**"` in
  `.qg/verify.json` `rules.markdown_allow`.
- The YAML front matter holds the items and the state, and qg writes it: never edit it by hand. qg regenerates the
  Scope, Carried in, Blocking findings, Deferred and Verification log tables and the header between their
  `<!-- qg:... -->` markers; an edit inside a marker is lost on the next write. Decisions, Round N, Close-out, Deploy
  and any other prose outside the markers stay hand-written, on master.
- Every `qg rc` write commits only the RC files it touched, on master, in the repository's checkout (`rc vNNN:
  <command> <summary>`). It refuses when that checkout is not on master or an RC file has uncommitted edits. Never
  edit an RC file on `rc/vNNN` (an edit there changes the verified tree, and `qg check` no longer recognises it) or on
  a feature branch.
- qg holds the facts: the file links run and finding ids, never a copied status that will go stale.
- Two RC files are always open: the current one and the next one, so deferred work has a place. `qg rc new` creates
  the next one, carries in the previous RC's deferred items and the open P2/P3 findings of its last release, and sets
  the previous RC's `next`.
- Status of an RC: `open` (taking scope) → `verifying` (launched: branch cut, run queued) → `fixing` or `ready` (after
  `qg rc sync`) → `deployed` (merged into master and master deployed) → `closed`. `abandoned` when its scope moves
  wholesale to the next RC.
- `qg rc show` prints the RC (`--json` for the front matter); `--rc vNNN` names another RC than the oldest open one (the current RC).

## 1. Intake: every new piece of work

Other sessions never edit the RC: when a phase lands on master they run `qg rc propose TITLE --phase PRD:PHASE
--plan PATH` (or `--no-qa REASON` for work with no user flow to walk), which appends it to the inbox and prints its
number. When the operator asks for more work, or the inbox (`qg rc show`) has entries, ask the operator before
anything else: does it go into RC vNNN or into the next one? State the current RC's status in the question. An RC
past `open` takes only P0/P1 fixes, so new work on it goes to the next one unless the operator says otherwise. Then
run `qg rc add --from-inbox N`, with `--next` for the next RC; `qg rc rm --inbox N` drops an entry. Work asked of
you directly goes in with `qg rc add TITLE --phase PRD:PHASE --plan PATH [--branch B] [--asked WHO]` or `--no-qa
REASON`.

Every QA item carries a `PRD:phase` tag and a plan on master, and its branch name and merge commit subject start with
the tag. qg reuses a phase's QA only for commits it can attribute to another phase; today its tag pattern reads
`PRD-<n> P<n>` ids (`ABC-12 P1`), so check `qg/phase_scope.py` PHASE_TAG accepts the project's PRD ids before
counting on the reuse. Until it does, every RC verification repeats the QA of every phase in its scope.

## 2. Review: the grill on the RC

1. `qg rc review` lists every problem of the RC without an LLM: a missing or invalid phase or plan, a plan with
   nothing to walk, a branch not merged into master, no passing `qg lite` for the merged sha, an empty `no-qa`
   reason, pending inbox entries and carried P2/P3 findings with no decision. Exit 0 means clean.
2. Run `/grill-with-ui` on the RC with that list as the starting point. The operator decides what stays, what moves
   to the next RC and what is dropped.
3. Apply the answers with `qg rc add|rm|move|set`: `rm ID --reason R` drops an item (it stays visible), `move ID`
   sends it to the next RC and records it in `deferred`, `set ID FIELD VALUE` fixes one field.
4. Repeat until `qg rc review` is clean.

## 3. Launch: freeze and verify

1. Master's `.qg/verify.json` must list `"release_branches": ["rc/*"]`; qg reads it from the protected branch, not
   from the verified one.
2. `qg rc launch --env <env> [--label L]` runs the review checks and refuses with the full list on any gap. When clean
   it creates `rc/vNNN` at master's tip, writes the QA items' plans as of that sha to a plan dir, queues one release
   run with their phases (`no-qa` items add none), records status `verifying`, the branch, the sha and the run, and
   commits on master.
3. From now on master keeps moving with next-RC work; `rc/vNNN` takes only P0/P1 fixes.

## 4. Triage the findings of a release run

Once the run has its verdict, run `qg rc sync`. It fills the verdict and the QA cost in the verification log, lists
P0/P1 under Blocking findings, copies P2/P3 into the next RC's Carried in (creating that RC if missing), sets status
`ready` on READY and `fixing` otherwise, and commits both files. It refuses while the run is still active.

- P0 and P1: blocking, fixed inside this RC. One fix round per verdict: a single handoff carries every blocking
  finding of the run (never one finding per round). Fix branches start from `rc/vNNN`, pass `qg lite`, merge into
  `rc/vNNN`, then `qg rc launch` queues one new release run on the tip of `rc/vNNN` and `qg rc sync` records
  its verdict. Re-run a failing battery scenario three times before it opens a fix round; infra errors and grader
  mistakes never do.
- P2 and P3: never block. They wait in the next RC's Carried in as pending work; close nothing.
- An acknowledged P1 (`qg ack`) is recorded under Decisions with who acknowledged it and why.

## 5. Merge, deploy and close

1. On READY, merge `rc/vNNN` into master. If master did not move, master simply moves to the RC tip.
2. If master moved during the verification, the merge commit is accepted without verifying again: `qg check`
   accepts the clean merge of a verified parent and lists the commits the run never saw. Record those commits in
   the next RC's Decisions prose as "entered unverified in vNNN"; its verification covers them.
3. A merge with conflicts or hand edits is not deployed: resolve on `rc/vNNN` and verify again.
4. Deploy master with the project's deploy script, which runs `qg check` and deploys only from master. Then
   `qg rc close --deployed <merge sha> --env <env>` records the deploy and sets `deployed`; `qg rc close` alone sets
   `closed` once the prose is final, and `qg rc close --abandon REASON` sets `abandoned`.

## Forced deploys

Only on the operator's order, a commit is deployed without a READY verdict. Record it in the current RC file's
Deploy section (commit, time, the order and its reason) and with `qg escape`. The commit joins the current RC's
scope (`qg rc add`), so its next verification covers it.

## What the RC file is not

Not a task list for workers (handoffs carry the work) and not a copy of qg reports. Keep each entry to one line with
its ids.
