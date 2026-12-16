# RC process metrics

Status: design, not built.

qg computes the process metrics of each release candidate itself and never takes them by hand. It stores them in the RC's front matter and shows their trend across RCs with `qg rc metrics`. That way the operator can tell whether releases get better or worse. Tokens are attributed exactly where a branch or a run ties a session to an RC. Only the release manager's main-checkout sessions are split by time, and that share is flagged as approximate.

## Terms

- **RC window**: the span the metrics cover, from the RC's launch to its deploy (or close). *Avoid:* sprint, cycle.
- **Launch**: the moment the RC's first release run was queued, which is that run's `created` time in qg's run state. *Avoid:* start, kickoff.
- **Escape**: a P0/P1 defect found after a deploy, recorded with `qg escape` against the commit that brought it. *Avoid:* regression, bug leak.
- **Exact share**: tokens of sessions tied to the RC by its branch or by its run, not by time. *Avoid:* attributed tokens.
- **Window share**: tokens of main-checkout sessions (the release manager's seat, the project session), split by the RC window and flagged as approximate. *Avoid:* overhead.
- **Fix round**: a NOT READY release run of the RC that is followed by another release run. *Avoid:* iteration, retry.
- **False finding**: a finding the operator accepted with `qg ack`, or one whose plan row was amended after it was filed. *Avoid:* invalid finding, noise.
- **Unconfirmed finding**: a finding a retest closed as `cannot_reproduce`. *Avoid:* false finding.

## Why

The operator: "it is important to have metrics of the whole RC process, to see whether it improves or gets worse". The metric set below was asked for on 2026-12-10. Today an RC file records its runs with a date, a sha, a verdict and the QA cost, and nothing else. Nobody can say whether one RC went better than the one before.

The metric set, all computed by qg:

- **Time**:
  - launch → first verdict;
  - launch → READY;
  - READY → deployed;
  - total.
  Queue wait and running time are kept apart.
- **Iterations**:
  - release runs;
  - fix rounds;
  - first-pass READY (yes/no);
  - retests;
  - infrastructure runs (`error` or cancelled), counted apart.
- **Findings**:
  - by severity (P0–P3);
  - by source (QA, battery, static, e2e);
  - false findings and unconfirmed findings, each apart;
  - carried to the next RC;
  - reopened.
- **Cost**: QA $ per run and in total, and battery $ where known.
- **Tokens**, using claude-burn's measures:
  - the three shares (exact by branch, exact by run, window), each apart;
  - weight;
  - tokens per merged line;
  - flagged sessions.
- **Churn**: plan rows amended after launch, and Decisions entries dated after launch.
- **Escapes**: `qg escape` records attributed to the RC.

## Locked decisions

### Tokens are attributed by branch, then by run, then by window

The build of one RC overlaps the verification of the one before, so a plain time window would charge it to the wrong RC.

| Option | User experience | Correctness | Risk | Cost |
|---|---|---|---|---|
| **A. By branch, then by run, then by window; the three shares shown apart** | **good** | **good** | **mixed** | **good** |
| B. Time window only | mixed | poor | poor | good |
| C. Exact shares only; main-checkout sessions left out | mixed | mixed | good | good |

**Decision: A.** The rules, applied in this order:

1. A worktree session goes to the RC whose item branch it has checked out. That includes an `<item>-<part>` sub-branch and an `rc/vNNN` fix branch.
2. The QA and battery agents of a qg run go to the RC that owns the run.
3. Main-checkout sessions (the release manager's seat, the project session) are split by the RC window, and that share is flagged as approximate.

The three shares are shown apart, so the trend can be read on the exact part alone.

Its weakest axis is risk: a worktree on a branch that is not an RC item gets no RC, so its spend is missed unless the RC registers the branch. B loses because overlapping RCs make it wrong by construction. C loses because the release manager's own spend is part of what the operator wants to see go down.

claude-burn needs a `--since/--until` window and `--json` output. It also needs each session's checked-out branch and, for QA and battery agents, the run id, so that qg can apply the rules.

### Metrics live in the RC front matter, recomputed whole

| Option | User experience | Correctness | Risk | Cost |
|---|---|---|---|---|
| **A. `metrics:` block in the front matter, recomputed whole by `qg rc sync` and `qg rc close`** | **good** | **good** | **good** | **good** |
| B. Computed on read, nothing stored | good | mixed | poor | mixed |
| C. A separate file per RC in qg's state directory | mixed | good | mixed | good |

**Decision: A.** Transcripts and run state get pruned, so a number computed later may no longer be computable. Stored numbers survive pruning and travel with the repository. Recomputing the whole block on every sync means a hand edit never drifts. The RC file is written only by the seat holder, through `qg rc` commands, which is enforced by the guard. So the backfill is run by the seat holder.

B loses because it breaks once the sources are pruned. C loses because the numbers would leave the repository that the RC describes.

## Routine choices

- **Escapes**: every `qg escape` record whose brought-sha is in the RC's `base..frozen` range. The release manager records every production defect with `qg escape`. A defect nobody records is not counted. The rejected alternative was to read regressions from the next RC's findings.
- **Launch**: the `created` time of the RC's first release run, for old and new RCs alike, with no new field. `qg rc launch` queues that run in the same step.
- **Default view of `qg rc metrics [--project P] [--last N]`**: one row per RC. Every column shows its delta against the previous RC and the median of the last N (default 5). The row holds:
  - total time;
  - release runs and first-pass READY;
  - P0+P1 findings, with false findings apart;
  - escapes.
  A second line under the row shows the exact tokens and the QA $. `--all` shows every metric.
- **Fix round**: each NOT READY release run followed by another release run. Runs that end in `error` or are cancelled are counted apart as infrastructure, never as fix rounds.
- **False finding**: a finding acked with `qg ack`, or one whose own plan row was amended after the finding was filed. The amendment is linked to that finding's row, not to the whole plan. A retest closed as `cannot_reproduce` counts as unconfirmed, not as false.
- **Backfill**: `qg rc metrics --backfill` writes every RC with front matter in full. RCs in the old format get only what their runs give. The seat holder runs it after build (c) is merged.

## Verified facts

- `qg rc` front matter (`qg/rc.py` `Front`, `Run`) holds `runs` with `date`, `sha`, `run`, `verdict`, `qa_cost`, and nothing about time spent or tokens.
- `qg rc sync` (`qg/rc.py` `sync`) already reads the last run's state and writes its verdict and QA cost. It is the natural place to recompute the block.
- Each qg run state has a `created` time (queued), and the queue computes waits from it (`qg/queue.py`).
- Battery scenario ids and AC tags are being added separately. Findings by source "battery" rely on the battery stage's own findings.

## Builds

- **(a) claude-burn**: `--since/--until` (ISO times), `--json`, and each session's cwd, worktree branch and, for qg QA and battery agents, run id.
- **(b) qg metrics module**: computes the block from run state, the RC file, git history (plan churn, base..frozen), `qg escape` records and claude-burn's JSON. `qg rc sync` and `qg rc close` write it.
- **(c) `qg rc metrics`**: the trend view and `--backfill`.

Build (b) depends on (a)'s JSON shape; (c) depends on (b).

## Risks

- A worktree on an unregistered branch leaves its spend unattributed.
- Escapes depend on the habit of recording `qg escape`.
- The window share overlaps when two RCs are open at once. It is flagged as approximate, never added to the exact shares.
- Transcripts pruned before an RC closes make its token numbers partial. The block records which sources were missing instead of writing zeros.
