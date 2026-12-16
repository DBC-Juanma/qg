# Incremental re-verify inside an open RC

Within the open RC, a qg run on `rc/vNNN` never verifies again what an earlier run of that RC already validated: it
chains to the previous run of the RC and runs only what is pending. Every run records the result of every test, spec
and scenario in full, so the chain always knows exactly what is pending.

## Terms

- **chain**: a run on the open RC's `rc/vNNN` linked to the previous run of the same RC, whose sha is an ancestor of
  the new one; it carries that run's passes and runs only what is pending. Avoid: delta run, partial verify.
- **pending**: what failed or was flaky in the previous run, plus what the diff between that run's sha and the new sha
  selects, stage by stage. Avoid: "the new stuff".
- **carried**: an item (test, spec, scenario) the new run does not execute because an earlier link of the chain
  passed it and the diff does not select it. Each carried item names the run that executed it.

## Why

Operator, 2026-12-12: what is already validated in an RC stays validated, and qg verifies only what is pending. A run
that ends NOT READY on two Playwright failures passed every other stage, and the RC then takes two more items.
Re-verifying the tip today runs the whole RC again, because the base is the RC's cut point and `git.change_paths`
always unions the whole RC.

## Locked decisions

### Every per-item result is recorded in full

Operator: "obviamente hay que tener traza de todo". No cap of 30 lines and nothing that depends on logs that prune
deletes: each stage stores the outcome of every item it selected (passed, failed, flaky, skipped) in the run's state.
A stage therefore never has to run in full because the previous results are missing. Runs recorded before this
feature are read from what they kept (a passed backend stage passed every selected test; Playwright from its log's
✓/✘ while it exists; battery from its outcomes); only what cannot be recovered that way runs in full.

## Routine choices

- A plain `qg verify` on the open RC's `rc/vNNN` chains; nightly, battery, phase and release runs, `--force`,
  `--stress` and `qg retest` do not. A release run can still be the link of a later run.
- The previous link is the newest passed or failed run (neither nightly, battery nor phase) of the same RC on
  `rc/vNNN` whose asked sha is the new sha or an ancestor of it. With none, the run is a normal one (selection from the
  RC's base).
- The diff that selects is `prev_sha..new_sha` alone (no union with the RC's whole diff against the default branch).
- static always runs whole (it is minutes and checks the whole tree).
- QA does not chain: a phase's passed QA from an earlier run of the same cycle stands while no commit since touched
  that phase's files. Tests, specs, task notes, docs, tooling directories and `releases/` never touch a phase; a
  markdown file elsewhere (a knowledge article, a landing page) does.
- backend, frontend, Playwright and battery run: the diff's selection (affected map, `select_specs`, scenarios mapped
  from touched agent paths) plus every item the previous link failed or marked flaky or infra, the passes it leaves out
  carried. A stage runs its full selection on the whole change from the RC's base, carrying nothing, when its
  configuration or dependencies changed since the link, when the link's outcomes for it cannot be read (it neither
  passed nor failed, or failed with no failing item), or when its selection cannot place a pending item. A stage with
  nothing pending and nothing selected passes unrun ("chained: nothing pending since run <id>") and carries every pass.
- The run's verdict and everything that reads it (`qg check`, `qg rc next`, `qg rc review`) count its own results plus
  the carried passes, so the chain covers the RC's base..new sha. The report lists the carried items with the run that
  executed them.

## Deferred (default applied)

- Q3, a change of configuration between the two runs (`.qg/verify.json`, lockfiles, the affected map, the battery
  config): deferred by the operator. Default applied: the stages that configuration or those dependencies feed run on
  their full selection; the others stay chained. Reopen if the operator wants a config change to break the chain
  entirely.

## Risks

- A carried pass is only as good as the selection that left it out: the affected map and `select_specs` must select
  everything a change can break. Gaps there now hide regressions across a chain instead of within one run.
