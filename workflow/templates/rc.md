# RC vNNN — PROJECT

- Status: open
- Release manager: SESSION
- Branch: not cut (will be `rc/vNNN` from master's tip at freeze)
- Base: last deployed COMMIT (ENV, DATE, qg run RUN or `unverified`)
- Next RC: `releases/rc-vNNN.md`

## Scope

| # | Item | PRD:phase | Branch / merge | Asked | Added | Notes |
|---|------|-----------|----------------|-------|-------|-------|

## Carried in (from the previous RC)

P2/P3 findings, and commits that entered unverified in the previous RC's merge.

| Item, finding or commit | Priority | Ids (run · finding) | From |
|-------------------------|----------|---------------------|------|

## Blocking findings (P0/P1, fixed in this RC)

| Finding | Priority | Run | Phase | Fix branch | Merged into rc |
|---------|----------|-----|-------|------------|----------------|

## Deferred to the next RC

| Item or finding | Priority | Ids | Why |
|-----------------|----------|-----|-----|

## Verification log

| Date | Commit | qg run | Verdict | QA cost | Notes |
|------|--------|--------|---------|---------|-------|

## Decisions

- DATE — decision — who

## Deploy

- Merged into master at: SHA (fast-forward or merge; unseen commits listed in the next RC)
- Env, commit, date, `qg check` result:

Forced deploys (operator's order only, also recorded with `qg escape`):

| Date | Commit | Env | Ordered by | Reason |
|------|--------|-----|------------|--------|
