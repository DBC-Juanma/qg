# qg rc — commands to manage release candidates

`qg rc` turns the release candidate from a hand-edited markdown file into something qg reads and writes.
`releases/rc-vNNN.md` keeps its human prose. A YAML front matter at the top holds the items, the RC's state and its
runs. qg writes the front matter and regenerates the tables from it.

**Simplified 2026-12-13.** Marked *Removed* below: `review` and `launch` no longer check the red table, AC tags, a
green `qg lite` per item branch, carried decisions or score/design; `close --deployed SHA --env ENV` closes in one
step; any branch merges into `rc/vNNN` with no proposal (the guard records the landing), so `propose` and the inbox
serve only nightly and dream findings and legacy RCs on the default branch; the runner queues the batch verify of
the open RC's tip by itself. The release skill holds the seven-step flow.

The session holding the project's release seat uses these commands to:
- open the first RC: `new` (refused while an RC is unfinished; `close` opens the next one);
- convert an RC written before the front matter: `adopt`; cut `rc/vNNN` for an open RC opened before the RC-branch
  model: `cut`;
- manage its items: `add`, `rm`, `move`, `set`, and the inbox fed by `propose` with nightly and dream findings
  (`defer` keeps an inbox entry or carried findings for the next RC);
- hand an item's brief to its project session: `handoff`;
- freeze and verify it in one step: `launch`;
- record the verdict: `sync`;
- close it after the deploy: `close`; fold a second open RC into the oldest: `fold`.

Every other session may read the RC with `show`, check it with `review` and read the seat loop's step with `next`.
*Removed:* proposing a branch with `propose` before it merges; a branch merges into `rc/vNNN` directly.

## Terms

- **RC**: release candidate. A `releases/rc-vNNN.md`. In a release repository (its `.qg/verify.json` lists
  `release_branches`) the RC gets the branch `rc/vNNN`, cut from the default branch's tip when the RC opens; its items
  merge into it, its file lives on it, and qg verifies its tip in one pass. Elsewhere the file lives on the default
  branch and `rc/vNNN` is cut at launch. *Avoid:* release, version.
- **item**: one piece of work inside an RC: one phase of a PRD with its plan, its branch and its status, or a `no-qa`
  piece with a reason. *Avoid:* task, ticket, loose phase.
- **launch**: freeze the RC (record the tip of `rc/vNNN` as `frozen_sha`; cut `rc/vNNN` at the default branch's tip
  for an RC that has none yet) and queue `qg verify --release` with its items' phases. *Avoid:* deploy, publish.
- **inbox**: finding entries the nightly and the dream file, waiting for the seat holder to decide them, and the
  landings the guard records. *Removed:* branches proposed by other sessions.

## Why

The operator, 2026-12-09: "hacer RC es una muy buena idea pero necesitamos una manera fácil de crear RC nueva,
meter/quitar/gestionar items en el RC, hacer /grill-with-ui al RC para mejorarlo y luego poder lanzarlo y ya empezar el
flujo normal". ("Making RCs is a very good idea, but we need an easy way to create a new RC, add, remove and manage
the RC's items, run /grill-with-ui on the RC to improve it, and then launch it and start the normal flow.")

What the release manager does by hand today:
- **Creating an RC:** copy `workflow/templates/rc.md`, fill the header, open the next file.
- **Adding an item:** write a scope row by hand.
- **Freezing:** check every item by hand.
- **Launching:** build the `--phases` list and a plan directory by hand.
- **Recording the verdict:** copy run id, verdict and cost into the log, and sort the findings into Blocking or the
  next RC.

Nothing reads the file. The `PRD:phase` column holds free labels that `qg verify --release`
cannot launch. Every gap found mid-release costs a whole QA pass.

## Locked decisions

### Where the RC data lives (Q1)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| A. The markdown stays the source; qg owns fixed-column tables and rewrites them | good | mixed | mixed | good |
| **B. YAML front matter holds the items and state; qg writes it and regenerates the tables; the prose stays hand-written** | good | good | good | good |
| C. A separate `rc-vNNN.json` is the source and the whole `.md` is generated from it | mixed | good | mixed | good |
| D. The data lives in qg state outside the repo; the `.md` is only a report | mixed | mixed | poor | good |

**Decision: B.**
- The front matter gives qg strict data to parse.
- The human keeps a readable file. The Scope, Carried in, Blocking, Deferred and Verification log tables are
  regenerated. Decisions, Round N, Close-out, Deploy and any other prose stay hand-written.
- A lost because it parses tables that people edit and break. They already mix shas, "building" and run ids in a
  single cell.
- C doubles the file, and a fully generated `.md` loses the prose.
- D takes the RC out of the repo and out of git.

### What an item is at minimum (Q2)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| A. Always `PRD:phase` plus a plan path; `add` refuses otherwise | mixed | good | good | good |
| **B. `PRD:phase` plus a plan for work QA walks; work with no user flow is marked `no-qa` with a reason and counts only for the non-QA stages** | good | good | good | good |
| C. A free label; the phase mapping is asked at launch | mixed | poor | poor | mixed |

**Decision: B.**
- Some work has no user flow to walk: the QA stack seed, an infra fix. Forcing a fake plan on it produces empty phases
  and wasted QA.
- With an explicit `no-qa` and its reason, everything else stays strict, and launch never finds a gap at the end.
- A forces fake plans. C moves the failure to launch time.

### Who writes the RC (Q3)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| A. Only the release manager writes; any session reads | mixed | good | good | good |
| **B. As A, plus any session can `qg rc propose` an item into an inbox, which the release manager accepts into the current RC or the next** | good | good | good | good |
| C. Any session writes; the guard is relaxed | good | mixed | poor | good |

**Decision: B.** *Superseded 2026-12-13:* a branch no longer goes through the inbox; any branch merges into
`rc/vNNN` and the guard records the landing. `propose` stays for nightly and dream findings.
- **Writes are release-manager only:** `new`, `add`, `rm`, `move`, `set`, `launch`, `sync`, `close`.
- **Any session may run:** `show`, `review`, `propose`.
- A session that finishes a phase hands it in with its `PRD:phase` and plan. The release manager only decides current
  or next, the decision the release skill already asks of the operator.
- There is one writer, so two sessions never overwrite the RC.
- A keeps the copying by message. C lets sessions race on the file.

### What `qg rc launch` does (Q4)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| A. Translate only: create `rc/vNNN` from master and queue the release | mixed | mixed | poor | mixed |
| **B. Check first and stop on the whole list of gaps; when clean, freeze, queue, and record status `verifying`, the sha and the run id** | good | good | good | good |
| C. As B, but move items that are not ready to the next RC by itself and launch the rest | mixed | mixed | mixed | good |

**Decision: B.** The preflight runs the same checks as `review` and refuses on any of them, listing all.
- Checking costs seconds. Finding a gap mid-release costs a whole QA pass.
- C lost because it decides for the operator what leaves the release, and that call is the operator's.

### What `qg rc sync` does after the verdict (Q7)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. `qg rc sync`, run by the release manager as one commit on master: it writes the log row, puts P0/P1 in Blocking and P2/P3 in the next RC's Carried in, and sets status `ready` or `fixing`** | good | good | good | good |
| B. The runner writes and commits to master by itself when the release ends | good | mixed | poor | good |
| C. Nothing is written; `show` reads the result live from qg state | mixed | mixed | mixed | good |

**Decision: A.**
- There is one writer, and the commit comes from the session about to open the fix round.
- B lost because it has the runner commit to a client repo's master with nobody watching, which the guard forbids.
- C leaves the RC in git without its release history.

## Routine choices

- **Q6, `qg rc new`:**
  - It creates the first `rc-vNNN.md` from the template with base the default branch, or the next one when the last
    finished without `close` opening it; `qg rc close --deployed` or `--abandon` opens every later RC.
  - The RC that opens carries in the previous RC's `deferred` entries (items moved out and the P2/P3 findings `sync`
    deferred), each with its origin.
  - It sets the previous RC's `next`.
  - One RC is open at a time; later work waits in the inbox.
- **Q8, names:** `qg rc new | adopt | show | next | cut | add | rm | defer | move | set | propose | handoff | review |
  launch | sync | close | fold`.
- **Decided by the coordinator (implementation detail):**
  - **Inbox:** `propose` writes to qg state at `~/.local/state/qg/rc-inbox/<repo-key>.jsonl` and never to `releases/`,
    so the guard does not block other sessions. `qg rc add --from-inbox <n> [--into M]` accepts an entry (as a new
    item, or into item M), `qg rc defer <n>` keeps it for the next RC, and `rm --inbox <n>` drops it.
  - **Plans:** at `launch`, qg writes every QA item's plan, as of the `rc/vNNN` tip it verifies
    (`git show <sha>:<path>`), to `~/.local/state/qg/rc/<repo-key>/<rc>/plans/<PRD>-<PHASE>.md`. That directory
    becomes `--plan-dir`, and the `--phases` list comes from the QA items. `no-qa` items add no phase.
  - **Commits:** each write command commits only the RC files it touched, in the repository's checkout, on the open
    RC's `rc/vNNN` in a release repository and on the default branch otherwise. It refuses when that checkout is on
    another branch or when the RC file has uncommitted edits, naming the file. The commit message is
    `rc vNNN: <command> <summary>`.
  - **Launch queues through the existing code path** (`cmd_release` / `_queue_release_runs`), so release behaviour is
    unchanged. Launch also honours `--env` and `--label` like `qg verify --release`.

## Risks

- **Hand edits to the front matter can break the YAML.** Every command parses first and refuses with the line number.
  It never rewrites a file it could not parse.
- **Edits inside a generated table are lost on the next write.** The markers say so in a comment.
- **The seat holder's checkout must be on the branch RC files are written on to write**: the open RC's `rc/vNNN` in a
  release repository, the default branch otherwise.
