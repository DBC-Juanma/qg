# Master only receives READY RCs: items merge into the open RC's branch

Operator rule, given on 2026-12-11 and confirmed in a grill the same day: "MASTER ES SOLO PARA MERGEAR LAS RCS". qg doesn't deploy, so this design names no deploy branch. qg only
deals with the default branch (master or main), the open RC's `rc/vNNN`, and the worktrees that merge into it.

- When an RC opens, its `rc/vNNN` is cut from the default branch.
- Every item's worktree branch, every plan amendment and the RC file merge into `rc/vNNN`.
- Batch verify, launch and QA run on the `rc/vNNN` tip.
- The default branch only fast-forwards to the sha of a READY release run.
- Every RC and every development starts with a grill, whatever its score.

## Terms

- **RC branch**: `rc/vNNN`, cut when the RC opens. Every item of the RC merges into it.
  Avoid: integration branch, develop.
- **default branch**: what qg resolves today (origin/HEAD, else master, else main). It now receives only fast-forwards
  to READY shas. Avoid: deploy branch, protected branch (in new text).
- **READY sha**: the sha the release run that gave READY verified (the RC's last `runs` row).

## Why

Every feature landed on master: the guard lets registered branches land there, `qg rc` commits there,
the batch verify runs on master's tip, and `rc/vNNN` was cut from it only at launch. So master carried unverified
work. Where a project's deploy hooks build on every master push, that work ships unverified. Plan rows amended on master
while the RC is fixing on its `rc/vNNN` leave QA walking stale rows: a false retest failure and an extra fix round.
The operator asked that master receive only merged RCs.

## Locked decisions

### 1. The default branch only fast-forwards to a READY sha

| Option | User experience | Correctness | Risk | Cost |
|---|---|---|---|---|
| **A. Fast-forward only, to the READY sha** | good | good | good | good |
| B. Merge commit (--no-ff), accepted by tree equality | good | mixed | mixed | good |
| C. Squash into one commit | mixed | poor | poor | good |

**Decision: A.** The sha on the default branch is exactly the sha QA verified. `qg check` passes on the verified tree
itself, so its clean-merge path, which lists the commits a run never saw and which release skill §5.2 records as
"entered unverified in vNNN", never fires on the default branch. B lets in a tree no run verified. C breaks ancestry,
which `_verify_base`, `merged_records` and `_branch_problems` depend on.

The target is the READY sha, not the `rc/vNNN` tip. `qg rc sync` and `qg rc close` commit the RC file on `rc/vNNN`
after the run, so the tip is not the tree that was verified.

### 2. A grill comes before every RC and every development

| Option | User experience | Correctness | Risk | Cost |
|---|---|---|---|---|
| **A. Always, before any worker or branch starts** | mixed | good | good | mixed |
| B. Every RC; a development only at score ≥ 2 | good | mixed | mixed | good |
| C. Today's rules | good | poor | poor | good |

**Decision: A, as a clarification grill** (refined by the operator on 2026-12-11). The grill exists to clarify each feature or bug: behaviour, edge cases, open product calls and acceptance
criteria. Scope (which RC, keep, move, drop) is the release manager's
decision and never a grill question. B and C keep the gate the operator
removed.

### 3. The RC branch is the integration point (operator's answer)

The operator rejected a separate integration branch (`develop`) and any deploy-branch key: qg only deals with the
default branch, its RC branch and the worktrees. Everything below follows from that.

## Verified facts

- One resolver, origin/HEAD then master then main, exists in three copies: config.py (`protected_candidates`,
  `default_branch`), git.py (`origin_head`, `base_candidates`, `base_ref`) and guard.py (`protected_candidates`,
  `default_branch`). The guard's `protected_source` breaks ties differently. With no second long-lived branch, the
  difference doesn't matter here.
- `release_branches` is a list of globs for `rc/*` branches allowed to run QA and accepted for prod. It is not a
  deploy target.
- Run checkouts are worktrees of the project's clone, so they share its refs.
- A repository may have origin/HEAD unset and master as its only branch.
