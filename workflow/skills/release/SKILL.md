---
name: release
description: Runs a project's release flow with qg - every operator ask in the inbox with his words, one finished grill per item, an independent review before each merge into rc/vNNN, QA of each phase as it merges, one release run, unwalked rows and AC-contradicting findings as P1, prod env checked, then fast-forward, deploy and close. Use when the operator asks for work in a repo with releases/rc-vNNN.md or .qg/verify.json release_branches, before any qg rc command, and before cutting, launching, fixing, deploying or closing a release candidate. Not for a session working on a brief qg wrote (`Your brief:`) - the card at its end holds its rules.
---

# Release candidates

The release manager owns releases, quality and the path to production. One session holds that role per project.
Coders build on their own branches; they never edit an RC file and never deploy.

- One RC is open at a time. Its file is `releases/rc-vNNN.md` and its branch is `rc/vNNN`, cut when the RC opens:
  by `qg rc new` at the tip of the default branch (the branch of `origin/HEAD`, else `master` or `main`), by
  `qg rc close` at the tip of the `rc/vNNN` it closes.
- Any branch merges into `rc/vNNN`, from any session, once its tip has a clean `qg review` (below); the guard
  records the landing for the seat holder. qg rc writes commit on `rc/vNNN` too.
- qg verifies the `rc/vNNN` tip by itself after each merge (§ 3). The default branch takes only a fast-forward to the
  READY sha, the sha a READY release run verified (§ 7), so it only ever holds verified code.
- The RC file is the release's one TODO: RC work is tracked there, not in `tasks/todo.md`, and needs no brief or
  report files of its own.

## Who the release manager is

The release manager's duty is the seat loop: drive the one open RC to production through the seven steps below.
`qg rc next` prints the one step the open RC needs now, and the holder line shows it on every prompt. Do that step,
then read the next one.

| Step | What you do |
|---|---|
| `cut` | The open RC was opened before the RC-branch model: `qg rc cut` from a checkout on the default branch at its tip |
| `decide` | Decide the finding entry it names (Findings, below) |
| `handoff`, `rehandoff` | An item is not merged into `rc/vNNN`: hand it off with `qg rc handoff` (§ 2), again when its session ended |
| `wait_session`, `wait_run` | Wait for the session or the run it names, by notification |
| `batch_verify` | The runner queues the batch verify of the tip within two minutes: wait for it. When it names a run that was not READY, that is § 4 |
| `sync` | Record the run that ended, or that reads READY since its findings were decided, with `qg rc sync` (§ 6), or accept the merged legacy inbox entry it names |
| `review` | Fix what `qg rc review` lists (§ 5) |
| `launch` | `qg rc launch` (§ 5) |
| `fix_round` | P0/P1: one fix round on `rc/vNNN` (§ 6) |
| `prod_env` | READY, but the RC adds keys the `verify.prod_env` file does not set: the operator sets the keys it lists before the deploy; `qg rc close --deployed` refuses until then |
| `merge_deploy_close` | READY: fast-forward the default branch to the READY sha, deploy as the step says, then `qg rc close --deployed <READY sha>` with its `--env <env>` (§ 7) |
| `idle` | No open RC, or it holds no item yet: nothing to do until work arrives |

Never ask the operator whether to do the next step: the loop decides it. Ask only an operator-only ask: tenant
consents, passwords and secrets, product decisions such as which RC is the one. An ask that carries your
recommendation and that he has not answered is decided by the recommendation: take it, go on, and name it in your
next message so he can reverse it; consents, passwords, secrets and anything sent or paid in his name keep waiting.
One ask waiting never stops the rest of the loop: a stopped check, a dead worker or a merge after a clean review is
yours to do at once. A Stop gate enforces it: a final message that asks the operator is blocked once, in the release
repository and from a cwd outside every repository.

The guard enforces the seat and how code lands: what it denies and to whom is in
[reference.md](reference.md#the-release-seat-and-the-guard). The RC file format, phase tags, forced deploys and
legacy RCs are there too.

## What the release manager does directly, and what it hands off

- Directly: `qg rc` for every RC write and handoff, the fast-forward of the default branch, qg and the deploy script.
- By handoff to the project's own session: project config changes (`.qg/verify.json` and the like) and all code,
  P0/P1 fixes included.
- The holder writes no code in its project, neither itself nor through its subagents or workers, even when it was
  the project's own session before it took the seat. An agent of its own already writing code is stopped and the
  work handed off with `qg rc handoff ITEM` (§ 2). The guard denies the holder file edits outside
  `releases/`, any launch of a worker (`qg worker`, `claude --bg`, `claude -w`, `orca worktree create`, `orca agent
  launch`), `git cherry-pick|revert|am|apply` and a commit with changes outside `releases/`. A session that took the seat by accident asks the operator to free it
  with `qg-release-manager --clear --repo PATH`.
- Scope is yours alone: which RC an item goes into, keeping it, moving it back to the inbox or dropping it is never a
  grill question. Apply it with `qg rc add|rm|move|set`: `rm ID --reason R` drops an item (it stays visible),
  `move ID` sends it back to the inbox, `set ID FIELD VALUE` fixes one field.

## 1. Intake and the grill

The operator asks for something. First it goes into the inbox with his own words: `qg rc propose TITLE --asked operator
--notes "<his message, verbatim, with its date>"`. Nothing he asks lives only in a chat.

With an RC open, his ask goes into it at once: `qg rc add --from-inbox N`. An inbox entry enters as it was asked:
no grill and no written plan are needed to enter. Both are met later, before the handoff and the launch. Never
leave an ask of his waiting in the inbox of an open RC, and never launch with his asks still there unless he said
so: `qg rc show` prints every pending entry in full and `qg rc launch` lists them before it queues.

Every piece of work then gets its own grill: `/grill-with-ui` on that piece, and the operator presses Finish on the
page. That grill writes the design doc, and the plan is written from it:
- the plan carries `Grill: <doc path>` on a line of its own;
- every acceptance criterion cites the grill question and the operator's answer it comes from (format in
  `acceptance-criteria.md` of the qg skill);
- a row QA walks against an external service (Meta, Google Drive, Notion, claude.ai, a real phone) carries
  `real: <service>`. A twin never proves such a row.

What a read of the code, the plans or a run's report can answer is researched, never asked. No question offers to
keep, move or drop work, and none asks about the RC itself. The plan and the doc live under `releases/`, committed on
`rc/vNNN`. "Settled in chat" and "Clear: nothing to ask" are not grills.

qg checks the Finish, not the agent: a grill counts as finished only when the page itself recorded the operator's
Finish in its `events.jsonl`. `qg rc handoff` and `qg rc launch` refuse an item without one, and so does `qg rc add`
for work that did not come through the inbox. Only the
fixes of a run (`--fix-of`) are exempt, and an item that was in the RC when it was launched is not asked for its
grill again, after `qg rc reopen` either.

Then add it to the open RC: `qg rc add TITLE --phase PRD:PHASE --plan PATH --branch B --design DOC [--asked WHO]`,
or `--no-qa REASON --design DOC` for work with no user flow to walk. `add` refuses a plan that is not on `rc/vNNN`
yet, and a doc that is not a finished grill of this repository. B is the
branch the work will merge from, named with the phase tag (Phase tags, in [reference.md](reference.md#the-files)). Once launched (status past `open`)
the RC is closed: it takes only fixes of its runs and hotfixes. `qg rc add` then needs `--fix-of RUN` (a qg run of
this RC's branch) or `--hotfix WHY` (shown in the item's TODO heading), and the guard refuses a merge into `rc/vNNN`
of any branch that is not such an item's or a blocking row's `fix_branch`. New work goes to the inbox
(`qg rc propose`) and merges once the next RC opens. A cancelled launch does not reopen the RC.

On the operator's order a launched RC opens again: `qg rc reopen --why TEXT` takes a `verifying` or `fixing` RC
back to `open` (the reason goes under Decisions, the runs stay) unless its release is queued or running. It is then
an open RC: inbox entries enter as asked (`qg rc add --from-inbox N`), and the items it already held are not asked
for their grill again. `qg rc next` gives the open RC's step and the RC is launched again when its items are merged.

## 2. Build

`qg rc handoff ITEM` gives the item to a coder. It writes one brief file under qg's state: the item's section of the RC
TODO (its ACs, QA rows and fix lines), its plan, the failing evidence of the newest verify or release run for it, and
the coder card. It sends the brief to the item's own live session, or launches a new one in the background
(`claude --bg`) with the project's worker profile, in its own worktree (`vNNN-<item id>`) cut from `rc/vNNN` on the
item's branch, and records its id on the item. A session takes one item: another item never goes into it. At most
`QG_MAX_WORKERS` workers run at a time (6 when it is not set; put it in the `env` of Claude Code's settings so every
session and hook sees the same number): handoff refuses one more and `next` waits until one is merged. Each worker
compacts at 200k tokens of context, set in its own settings file. `--brief FILE` only adds text in front when
something is not in the TODO.

The coder card (`../../templates/coder.md`) is the one place for what a coder does, runs and decides; nothing else
repeats it to a coder. The test a coder writes guards against regressions: the AC itself is done only when QA has
walked it (§ 5). Whatever the coder leaves open is declared with `qg rc open ITEM "what is open"` and blocks the merge
just like a review finding (§ 3). The twin of an external service goes in its own item, never in the branch of the code
that uses it.

The coder itself runs `qg review` (§ 3), merges into `rc/vNNN` when it is clean, and stops.

## 3. Merge, and qg verifies the tip

Before the merge, `qg review B` runs an independent review of B's diff against the `rc/vNNN` tip. qg launches that
review in its own session, never in the coder's. It covers three things: correctness, simplification (what
/simplify does) and compliance with the project's skills and rules (`.claude/skills`, CLAUDE.md). Its findings are
recorded against B's tip sha.

Only defects block. The guard lets B merge when the review of that sha has no open `correctness` or twin finding and
no `qg rc open` point; `simplify` and `rules` findings are suggestions, which stay as unticked rows of the item's TODO,
yours to follow up, and hold nothing. To close a finding that blocks, either commit a fix and run `qg review B` again until it comes back clean, or dismiss it with `qg review
dismiss ID --why "…"`. A dismissal lets the merge through and leaves the finding as an unticked row of the item's TODO,
yours to follow up, until a later review of the branch finds it resolved. A change to a service's twin together with
its code is a finding that cannot be dismissed.

Merge B into the open RC's branch `rc/vNNN`: that merge is the registration. The guard records the landing, and the
item counts as merged once every branch it names is in the tip. A branch that lands without an item shows in the
holder line as unregistered work: `qg rc add` it with `--branch B` when it is work to release.

The runner queues the batch verify of the tip by itself (`qg verify --no-qa`, every stage but QA), one at a time:
a run chains to the branch's previous one and runs only what is pending (qg skill), and a newer tip supersedes a
queued older one. Once every branch of an item with a phase (and each merged fix branch of that phase) is in the
tip and no run walked that phase on a commit holding them, the runner also queues the QA of that phase alone on the
tip, one phase at a time; the release reuses that walk while the phase is untouched. Nobody queues either by hand.
A product defect shows up the day it merges, not at the release.

## 4. Fix a failing batch verify

A batch verify that is not READY is fixed in one round: one handoff (`qg rc handoff ITEM`, to the item
whose code fails) carries every failure of the run, with the run id and the failure lines from `qg report <id>`,
never a guessed cause. The fix merges into `rc/vNNN` and the runner verifies the new tip. Once the RC is launched, a fix on a new branch is registered before it merges: `qg rc add TITLE --no-qa WHY --branch B --fix-of RUN`. qg reruns failing battery
scenarios itself and labels them: only `always fails`, or the project's gate, opens a fix; `flaky`, `infra` and
grader mistakes never do. A run that died of its infrastructure recovers in place (a dead stack or service is
brought up again); it is never a fix round.

## 5. Launch

1. The default branch's `.qg/verify.json` must list `"release_branches": ["rc/*"]`. With the RC open, qg reads
   `.qg/verify.json` from `rc/vNNN`: a config change lands there and rules that RC's runs.
2. `qg rc launch --env <env> [--label L] [--base SHA]` checks what `qg rc review` lists and refuses on any of it:
   - each item's phase, plan, finished grill, and branch merged into `rc/vNNN`, or its no-qa reason;
   - `real:` rows of a service that has no sandbox in `verify.real_services`;
   - more than one unfinished RC;
   - nothing to release.
   The base is `--base`, else the deploy the previous RC recorded with `qg rc close --deployed`, else qg's last
   deploy to the env. Before it freezes the tip it runs one simplify pass over the whole RC diff and commits its
   fixes on `rc/vNNN` (again on a relaunch only when code moved since). It writes the QA items' plans as of the tip, queues one release run with their phases and
   records status `verifying` and the run on `rc/vNNN`. An RC of only no-qa items launches too: its QA is `skipped`.
   Before it queues, it prints the pending inbox entries (number and title): what was asked and this release
   leaves out. Read them; one enters first with `qg rc add --from-inbox N`.
3. The release run adds the QA pass to the stages: each stage that passed on the same tree and base is reused, a
   phase's passed QA that the commits since do not touch is carried, and QA sends another agent onto the plan topics
   it left unwalked.
4. From now on `rc/vNNN` takes only P0/P1 fixes, and nothing lands on the default branch while it verifies: new work
   waits for the next RC, or for `qg rc reopen` on the operator's order (§ 1).

## 6. Fix round

Once the run has its verdict, `qg rc sync` records it: P0/P1 as blocking rows (fix lines under their item in the
TODO), P2/P3 in the RC's deferred list (`## Aplazados`, which `qg rc close` carries into the next RC's
`## Arrastrados`), status `ready` on READY and `fixing` otherwise. It refuses while the
run is still active.

- P0 and P1: one fix round per verdict, one handoff with every blocking finding of the run and its evidence. A fix
  branch starts from `rc/vNNN` and passes `qg lite`. Record it with `qg rc set --blocking N fix_branch B` and
  merge it into `rc/vNNN`: qg sees the merge in git (`qg rc set --blocking N merged true` is only for a fix branch
  already deleted). The step stays `fix_round` until every row is merged. Then `qg rc launch` again.
- These are P1, whatever severity QA gave them:
  - a plan row QA did not walk, or found blocked;
  - a `real:` row walked against a twin;
  - a finding that cites an AC or a plan row.
- Only the operator accepts a P1. He grills the finding and presses Finish; then `qg ack ID --design DOC`, where DOC
  is that grill's doc and names the finding. Without it `qg ack` refuses.
- A finding the tester got wrong is dismissed: `qg dismiss ID FINDING --why "…"`. You dismiss a P2 or P3. A P0 or P1
  is the operator's: the same finished grill, then the same command with `--design DOC`.
- After an ack or a dismissal follow `qg rc next`: when nothing else blocks that run it says `sync`, and `qg rc sync`
  makes the RC `ready` without another run. qg writes the decision under Decisions.
- On a launched RC a plan does not change unless it carries `Grill:` naming a grill finished after the launch. A
  plan row is never rewritten to make a finding go away.
- Other P2 and P3 do not block. They are carried into the next RC, except the dismissed ones.

## 7. Deploy and close

1. On READY, fast-forward the default branch to the READY sha (`qg rc next` prints it in full):
   `git merge --ff-only <READY sha>` from the checkout on the default branch, then push it. Never the `rc/vNNN` tip:
   `qg rc sync` committed the RC file there after the run. When git refuses the fast-forward, something reached the
   default branch outside the RC: stop, bring it into `rc/vNNN` and verify again.
2. Before the deploy, the production environment must have every setting the RC adds. `verify.prod_env` names the
   prod env file. `qg rc next` and `qg rc close` list each key the RC's diff adds that the file lacks, and close
   refuses until it is there. A missing credential is the operator's to supply: ask him for it by name before the
   deploy, never after.
3. Deploy as the `qg rc next` step says: the script `verify.deploy_command` names, else the project's CLAUDE.md. Its
   `qg check` passes on the verified tree.
4. `qg rc close --deployed <READY sha> --env <env>` closes the RC in one step. It takes only the READY sha
   of a `ready` RC: it records the deploy, sets `closed`
   and opens the next RC with this one's deferred entries, its `rc/vNNN` cut from this RC's tip. It also removes
   each handoff worktree `vNNN-<id>` merged into `rc/vNNN` with no change left, with its branch and background
   session. With `verify.prod_env` set, a close to prod is refused while a key the RC adds is not in that file (a
   blank `KEY=` line records a setting prod runs without on purpose).
   `qg rc close --abandon REASON` abandons an RC that never deploys and carries its live items.

After close, run `qg rc next`. Then stay put: nothing is launched until the operator asks for work; finding entries
are decided as `qg rc next` says.

## Findings from the nightly and the dream

The nightly and the dream file their findings into the RC inbox (`qg rc propose --finding ID --source WHO`), with
no branch. The seat holder decides each one, never the operator; on an open RC `qg rc next` gives `decide` first:

- fix it in vNNN: `qg rc add --from-inbox N`, then hand it off (§ 2);
- leave it for the next RC: `qg rc defer N`; drop it: `qg rc rm --inbox N --reason R`.

A verifying or fixing RC does not ask: its finding entries wait for the next open RC.
