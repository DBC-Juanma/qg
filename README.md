# qg

qg decides when the code your coding agents write may ship. Each change gets a quick check; the changes merged
together get the full verification: static analysis, an architecture-rules ratchet, the affected tests and Playwright,
then a QA agent in a real browser. It ends with READY or NOT READY, and deploy scripts refuse code without a READY.

## Quick start

qg's agents run your logged-in Claude Code (`claude` on `PATH`): they use your subscription's quota and need no API
key. Linux only.

**1. Install** qg, its analysis tools, the Claude Code plugin `qg` and the runner service. The installer never uses
sudo; when a system package is missing, it ends with the exact command to run.

```bash
curl -fsSL https://raw.githubusercontent.com/DBC-Juanma/qg/main/install.sh | bash
```

**Or let a coding agent do it.** Paste this prompt into it:

```
Install qg (https://github.com/DBC-Juanma/qg) on this machine and activate it in this project:
1. Run: curl -fsSL https://raw.githubusercontent.com/DBC-Juanma/qg/main/install.sh | bash
2. If it ends listing missing system packages, show me the exact command it printed, wait for me to run it, then
   run step 1 again.
3. In this project's root run: qg setup --yes
4. Tell me what qg detected, what it committed, and the verdict of the first qg lite.
```

**2. Activate** it in a project, from the project's root:

```bash
qg setup
```

The assistant checks the machine (`qg doctor`, stopping with the fix command when something fails), makes sure the
runner service runs, prints what it detected (toolchains, tests, the proposed `.qg/verify.json`) and asks once
`write and commit? [Y/n]`. Then it writes the files `qg init` proposes, commits exactly those as
`qg: activate (qg setup)` on the current branch, runs `qg enable` and a first `qg lite`, and ends with:

```
== qg setup done
detected  profile python-layered, python (uv), tests tests
committed 3f1c2a9d0e7b on main: .qg/verify.json, CLAUDE.md, .qgignore
lite      no step failed (its last line above says GREEN, or NO TEST RAN when no test ran)
```

`--yes`, or a stdin that is not a terminal, answers the question with yes. qg reads `.qg/verify.json` only from the
default branch (the branch `origin/HEAD` points to, else master, else main; in a release repository, the open RC's
`rc/vNNN`): on another branch, setup says the config takes effect once merged into the default branch, and
the first lite waits for that merge. Then use `qg lite` on every change and `qg verify` before a deploy; the skill
`qg:qg` tells your agent which one when.

## What qg is

qg is an operator-driven gate for code written by coding agents: the agents iterate, qg decides what may ship. In a
repository that releases through release candidates (RC), work goes through it in this order:

1. **Each change, on its branch.** The agent runs `qg lite` on its commit: static analysis, rules and the affected
   tests that need no database, in the foreground. `qg review` then has a separate agent read the branch, and the
   branch merges into the RC's branch, `rc/vNNN`.
2. **The RC, as it fills.** The runner verifies the tip of `rc/vNNN` by itself, every stage but QA, and a QA agent
   walks each finished phase of work in a real browser.
3. **The release.** `qg rc launch` first runs one simplify pass over the whole RC diff (merge base with the default
   branch to the `rc/vNNN` tip) and commits its fixes on `rc/vNNN`, then freezes the tip and runs the release: the
   shared stages once and the QA of every phase, with one verdict, READY or NOT READY.
4. **The deploy.** The default branch moves to exactly the READY commit. The deploy script calls `qg check`, which
   refuses code without a passing run.

A repository without RCs uses the same pieces by hand: `qg lite` per change, `qg verify` on a batch of merged work and
at the close of a phase, `qg check` before the deploy.

A run always verifies one commit, the tip of what was merged, and never a working folder that keeps changing. It has
its own ports and throwaway Postgres, so several runs and your own servers do not collide. The verdict belongs to the
commit's **tree**, its exact content.

Python 3.12, `uv`, no dependency but PyYAML. Linux only. qg itself has no tests: a change to it is proven on real
repos and runs. A repository qg verifies never runs its whole suite by hand: `qg lite` checks a commit, `qg verify`
queues the full run; by hand a session runs only the test files it wrote.

This README and `workflow/` describe what qg does now. `docs/` keeps the design of each feature as it was decided, with
the options turned down; where the two differ, the README is right.

- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [What you need to make it work](#what-you-need-to-make-it-work)
- [Troubleshooting](#troubleshooting)
- [Reference](#reference)

## How it works

### The life of a run

```
qg verify ──> queue ──> admission ──> setup ──┬──> static lane: S1 static + rules ratchet
 (CLI)       (state    (slot, memory,  (worktree, │
              root)     disk)          deps,      └──> tests lane: S2 backend ─> S3 frontend ─> S4 playwright
                                       Postgres)                                                  │
                                                         qa lane (phase close or release only) <──┘
                                                         QA Postgres ─> stack boot ─> S5 QA agent ─> probe / verifier
                                                                                                    │
            teardown <── verdict READY / NOT READY (report.md, report.json, cycle) <────────────────┘
  (stacks, teardown commands, services released, containers, worktree)
```

1. **Queue.** `qg verify --feature "<name>"` resolves the repository, branch, sha and tree, reads
   `.qg/verify.json` from the **config ref** (the open RC's `rc/vNNN` when it was cut at open, else the default
   branch: `origin/HEAD`'s branch, else `master`, `origin/master`, `main`, `origin/main`; never the commit being
   verified),
   computes the stages the env policy asks for, and writes the run under `~/.local/state/qg/runs/<id>/`. A newer
   commit of the same repo and branch supersedes a plain verification still queued, or running and queued less than 120 s ago.
2. **Admission.** The runner (`qg runner`, a systemd user service) starts a queued run when one of four slots is
   free, the run started last has had 20 s to take its memory, `MemAvailable` covers the run's measured need, and
   the state root has at least 10 GiB free. Nothing runs until the operator has run `qg enable`.
3. **Setup.** The executor starts in its own systemd scope. It uses the given linked worktree in place when it is
   clean at the commit, else a detached worktree of the sha (always for a primary checkout). It links the cached Python venv and node packages, picks free
   ports in 21000-21999 and starts a Postgres container (`qg-<id>-pg`) on tmpfs.
4. **Lanes.** The static and tests lanes start together, each command in a systemd scope with the lane's CPU and
   memory caps. The static lane runs `stages.static` and then the rules ratchet. The tests lane runs backend
   (the affected pytest selection), frontend (vitest related), then Playwright (critical specs plus the specs the
   surface map ties to the changed files); a plain verification chained on the open RC's `rc/vNNN` narrows those
   three to what changed since the previous run of that branch plus what that run failed, and carries its other
   passes. The QA lane runs only when a phase is closed (`--prd` and `--phase`) or
   at release. It starts when the tests lane has ended, with its own ports and Postgres (`qg-<id>-qapg`): it boots
   the app stack, runs a jailed Claude Code agent with a Playwright MCP browser, then the P0 probe and the P0
   verifier. A failed stage never stops another stage or lane, so one run reports everything that is wrong.
5. **Verdict.** The run is judged against `deploy.<env>` of verify.json: the listed stages passed, no blocking
   finding (an open P0 the verifier did not refute, an open P1 the operator did not acknowledge). The result goes to
   `report.md`, `report.json`, the run's cycle and the topic pages.
6. **Teardown.** Always, in a `finally`: the app stacks stop, the `teardown` commands run (the run's Postgres still
   exists), the run's hold on its `services` is released, the `qg-<id>-*` containers are removed, and the detached
   worktree is removed (a worktree used in place is kept; only what qg added is removed).
7. **Deploy.** The deploy script runs `qg check <sha> --env prod`. It exits 0 only when a finished run of that
   tree (or of a parent the sha is git's clean merge of) satisfies the whole policy, and then records the sha as
   the env's last deploy, the base of the next plan. The production deploy of a ready RC is recorded by
   `qg rc close --deployed`, after it happened.

### Side loops

- **Lite, between iterations.** `qg lite` checks a commit in the foreground in seconds to minutes: static, the rules
  ratchet, the affected tests that need no database. No Postgres, stack, agent or queue slot, and
  never a deploy verdict. See [Lite verification](#lite-verification).
- **Rules ratchet.** With `rules:` in verify.json, the static stage fails when the commit adds, per rule and file,
  more violations than its base held: forbidden imports between layers, banned patterns, new code comments, new
  markdown files. Existing debt never fails a run. See [Architecture rules](#architecture-rules).
- **Nightly audit and battery.** `qg nightly` runs the audit stage over what reached the default branch since the
  last night, then the full battery when verify.json configures one, when no verification waits; the default branch
  already passed the suite in its batch run. In a release repository, what a night finds first is filed into the
  project's RC inbox as finding entries (`nightly <date>`) that `qg rc next` asks the seat to decide. The audit runs the `audit:` lenses (a security lens first, any quality lenses after it),
  then a headless `/simplify` agent whose fixes land on an unmerged `qg/simplified/<run>` branch. See
  [Nightly audit](#nightly-audit).
- **Weekly dream.** `qg dream --repo PATH` digests a project's week (first-parent commits on the default branch, and
  per main session the operator's messages, slash commands, Skill loads, Agent dispatches and tool-call counts) into
  `$QG_STATE_ROOT/dream/<repo>/<date>/evidence.md`, then runs headless `claude -p "/qg:dream <evidence>"` on Fable
  5.2, effort high, in a worktree on `dream/<date>`. The `qg-dream@<repo>.timer` template fires Sunday 03:30. It
  exits unless the main checkout has a default-branch candidate out, so it does not run in a release repository,
  whose checkout stays on `rc/vNNN`.
- **Release candidates.** In a repository whose verify.json lists `verify.release_branches`, work ships as one open
  RC at a time, `releases/rc-vNNN.md`. The RC opens with `rc/vNNN` cut at the default branch's tip; any branch
  whose tip has a clean `qg review` merges there, the runner verifies its tip after each merge, verify.json and the RC are read from it, and the
  default branch only fast-forwards to the READY sha of the RC's release. One session per project holds the release seat: it alone runs the `qg rc` writes,
  `qg verify --release` and the deploy, writes no code, and follows `qg rc next`. See the Release candidates table
  under [Commands](#commands).
- **Cycles and pages.** Every run of one feature or PRD phase joins a cycle. After each run qg rebuilds one HTML
  page per walked QA topic; a Claude session can publish them as artifacts, nothing does it by itself. See
  [Cycles and the published pages](#cycles-and-the-published-pages).
- **Deploy check.** `qg check` is the only thing a deploy script needs. It answers for the tree of the commit
  with the verdict its runs stored, the one their reports show, and on OK records the deploy and closes the cycles of the run (the production deploy of a ready RC: `qg rc close
  --deployed` does both, after the deploy). See [Verdicts](#verdicts).

## What you need to make it work

### 1. System requirements

qg runs on **Linux only**: every stage runs in a `systemd-run` scope of the user session and every agent in a
`bubblewrap` jail. macOS and Windows are not supported (WSL2 with systemd enabled is untested).

| Needed for | Program | Notes |
|---|---|---|
| everything | Python 3.12, [`uv`](https://docs.astral.sh/uv/) | `uv` installs qg and the right Python |
| everything | `git`, `curl` | |
| everything | systemd user session (`systemd-run`, `systemctl --user`), cgroup v2, `nice`, `ionice`, `choom` (util-linux) | the default on current distributions |
| everything | Docker Engine, usable without `sudo` | runs the Postgres container of each run |
| agent stages | `bubblewrap` at `/usr/bin/bwrap` | the jail of every agent |
| agent stages | [Claude Code](https://code.claude.com/docs) (`claude` on `PATH`), logged in | |
| QA stage | Node.js 18 or newer with `npx` | runs `@playwright/mcp` |
| rules ratchet, nightly audit | `semgrep` 1.183.0 on `PATH` | |
| nightly audit | `ruff`, `gitleaks`, `osv-scanner` on `PATH` | then `qg audit-rules` downloads the semgrep packs |
| cycle page thumbnails (optional) | `ffmpeg` or ImageMagick (`magick` / `convert`) | without it the page links the full images |

System packages:

```bash
# Debian / Ubuntu (24.04 or newer; older releases ship Node < 18: install Node from nodesource.com instead)
sudo apt install git curl bubblewrap docker.io nodejs npm gitleaks ffmpeg
sudo usermod -aG docker "$USER"        # log out and in again

# Fedora
sudo dnf install git curl bubblewrap nodejs npm
# Docker Engine: https://docs.docker.com/engine/install/fedora/ ; gitleaks and ffmpeg: see below

# Arch
sudo pacman -S git curl bubblewrap docker nodejs npm ffmpeg
sudo systemctl enable --now docker && sudo usermod -aG docker "$USER"
```

The same on every distribution:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh        # uv
curl -fsSL https://claude.ai/install.sh | bash         # Claude Code, then run `claude` once to log in
uv tool install ruff && uv tool install semgrep        # rules and audit tools
```

`gitleaks` (where the distribution has no package) and `osv-scanner` are single binaries: download them from
<https://github.com/gitleaks/gitleaks/releases> and <https://github.com/google/osv-scanner/releases> into a directory
on `PATH`.

### 2. Install qg

The installer does this step, installs the Claude Code plugin `qg` and starts the runner service of step 3; then
`qg setup` in a project does the rest of step 3 and steps 4 and 5 (see [Quick start](#quick-start)):

```bash
curl -fsSL https://raw.githubusercontent.com/DBC-Juanma/qg/main/install.sh | bash
```

It runs as your user and never uses sudo. Run it again to update: it pulls the checkout with `git pull --ff-only`,
reinstalls, and restarts an active runner when `qg status` shows every slot free; while a run is in flight it prints
the restart command to run once idle. `QG_HOME` changes where the checkout lives, `QG_REPO` where it is cloned from.
It installs with `--force`, so an editable install of qg from another checkout is replaced by this one. By hand, the
same is:

```bash
git clone https://github.com/DBC-Juanma/qg ~/.local/share/qg
uv tool install --editable --python 3.12 ~/.local/share/qg   # puts qg in ~/.local/bin
~/.local/share/qg/workflow/bin/install                       # the Claude Code plugin qg, when claude is installed
qg doctor                                                    # docker, systemd-run, bubblewrap, node, uv, git, claude, curl, state root, disk, ports, images
```

qg is installed editable because `qg rc` reads `workflow/` (the RC template and the guard) and `qg install-service`
reads `systemd/` from the checkout. `qg doctor` prints ok, warn or fail per item and exits 1 when any fails. It checks that
a user scope with `CPUQuota` can be created, that bubblewrap and node 18 or newer with npx are installed, that the
state root is writable, that 10 GiB are free on it and that ports of 21000-21999 are free. After the table it prints
`fix` lines for what failed: one `sudo apt install` (or `dnf install`, `pacman -S`) line with every missing package of
this distribution, then the installers that are not packages (uv, Claude Code). `warn` is only the optional image
tool.

With an editable install, a commit to the qg checkout is live for every new `qg` command at once, but the runner
daemon keeps the code it started with until it is restarted (see step 5).

### 3. Enable the runner

```bash
qg install-service                                     # copies systemd/qg-runner.service to ~/.config/systemd/user, daemon-reload
systemctl --user enable --now qg-runner.service        # starts the daemon
loginctl enable-linger "$USER"                         # optional: keep it running without a login session
qg enable                                              # the operator's switch: until it is on, the runner executes nothing
```

The unit runs `%h/.local/bin/qg runner` with `Restart=on-failure`. `qg install-service` also records the `node` and
`npx` the QA browser server uses (`settings.json` in the state root); it enables and starts nothing. `qg disable`
turns the switch off again (a run in flight finishes); `qg status` then shows
`paused: the operator has not activated qg`.

### 4. Onboard a repository with `qg init`

```bash
cd /path/to/repo
qg init                 # writes .qg/verify.json, the note for coding agents and .qgignore; never commits
qg init --dry-run       # only prints what it detected and what it would write
```

`qg setup` runs both: the dry run, one question, then the write, and it commits exactly the files init wrote.

`qg init` reads the git tree of the protected ref and detects the toolchains (uv by `uv.lock`, cargo by `Cargo.toml`, go by `go.mod`; none is required), ruff, the
yarn packages, the test and unit-test directories, and the layers of the rules profile. For a repository without
verify.json it proposes a whole minimal file; for one that has it, only the optional `rules:` and `lite:` sections it
lacks, appended byte for byte. Values to check are printed as `review` lines. See
[Onboarding a repository](#onboarding-a-repository).

### 5. Commit verify.json to the protected ref

qg reads `.qg/verify.json` **only** from the config ref, never from the working tree or the branch being verified. The
config ref is the default branch: the branch `origin/HEAD` points to (local, else `origin/`'s), else `master`,
`origin/master`, `main`, `origin/main`. In a release repository whose open RC was cut at open, it is that RC's
`rc/vNNN` instead, while its tip contains the default branch's tip. Until the file is on the config ref, `qg verify`
and `qg check` refuse the repository.

Restart the runner before a verify.json commit adds a key the running daemon does not know:

```bash
systemctl --user restart qg-runner.service     # when no run is in flight
```

`qg verify` runs the new code and accepts the key, but the daemon parses each queued run's configuration with the
code it started with. There the key is `unknown key(s)`: while another run is running the parse fails on every tick
and the queue stalls; on an idle machine the run ends `error` with `runner failed: ... unknown key(s) ...`. `qg init` prints a `WARNING` when the service started before the
last change of the installed `qg/config.py`. A run already in flight survives a restart: its executor lives in its
own scope and the new daemon re-adopts it.

### 6. Declare shared services

When the app stacks need a long-running dependency that nothing else keeps up (a vector store, a model server), list
its systemd **user** units under `services:`:

```json
{
  "services": [
    "vector-store.service"
  ]
}
```

The contract:

- Before the Playwright or QA stage runs (never for a reused stage), the run starts a transient unit
  `qg-<id>-services.service` that `Requires` and is ordered `After` each listed unit, so the units start with it.
  A unit that waits for its own readiness in `ExecStartPost` is ready when the stage starts.
- A unit that does not start ends the run `error` (`services ... did not start`), not `failed`.
- Teardown stops the transient unit. Each listed unit must declare `StopWhenUnneeded=yes`: it stops when the last
  run holding it releases it, and keeps running while another run still holds it.
- Never enable these units at boot: qg starts what it uses and stops it when done.

### 7. Turn on the rules

`qg init` proposes `rules:` with `enforce: false`: in a run the regressions are logged as advisory and never fail
the static stage. `qg rules baseline` counts the whole tree and tracks the burn-down. When the team is ready, set
`enforce: true` (the default when the key is absent) on the default branch: from then on a commit that adds a violation fails
the static stage. See [Architecture rules](#architecture-rules).

### 8. The daily flow

| When | Command | What it gives |
|---|---|---|
| between iterations | `qg lite` | static, rules, Postgres-free affected tests; exit 0 `GREEN` (or `NO TEST RAN: <why>` when nothing failed and no test ran) or 1 `RED` |
| a batch of merged work, once per batch | `qg verify --feature "<name>" --no-qa` on the default branch's tip (in a release repository the runner queues it on the `rc/vNNN` tip by itself) | every stage but QA; READY on those stages, never enough for a deploy; never for one commit, fix or branch |
| closing a phase | `qg verify --feature "<name>" --prd F01 --phase P1 --plan plan.md` | every stage, QA included |
| a release | `qg verify --release --phases F01:P1,F02:P1 --plan-dir plans/` | shared stages once, one QA per phase, one verdict |
| a release in a release repository | `qg rc next`, then the step it prints (`qg rc launch`, `qg rc sync`, `qg rc close`) | the seat's loop: the runner's batch verify on `rc/vNNN`, one release, the default branch fast-forwarded to the READY sha, one close |
| following a run | `qg wait <id>` | exit 0 READY, 1 NOT READY |
| before deploy | `qg check <sha> --env prod` | exit 0 only for a verified tree, or its clean merge with the branch it is merged into; records the deploy, except the production one of a ready RC, which `qg rc close --deployed` records |

A verification without `--prd` and `--phase` leaves QA out on its own; `--no-qa` makes it explicit and also leaves
QA out of a phase close. P0 and P1 findings are fixed and re-verified with `qg retest <id>`; P2 and P3 are fixed
and closed with `qg fixed`.

### Minimal verify.json

```json
{
  "version": 1,
  "deps": {
    "python_sync": "uv sync --frozen"
  },
  "postgres": {
    "image": "postgres:16-alpine",
    "db": "app_verify"
  },
  "stages": {
    "static": [
      "uv run ruff check .",
      "uv run ruff format --check ."
    ],
    "backend": [
      "DATABASE_URL={pg_url_async} uv run pytest -q tests"
    ]
  },
  "deploy": {
    "prod": {
      "stages": [
        "static",
        "backend"
      ]
    },
    "staging": {
      "stages": [
        "static",
        "backend"
      ]
    }
  }
}
```

This is close to what `qg init` proposes for a Python repository with ruff and a `tests/` directory; `qg init` leaves
passing the run's database (`{pg_url_async}`) to you as a `review` line, and adds `rules:` when it detects layers. Add `playwright` and
`qa` to `stages` and to `deploy.prod` once configured, `affected:` to run only the tests a change needs, then
`lite:` and `rules:`. The full schema is in [verify.json](#verifyjson).

## Claude Code workflow

`workflow/` holds the Claude Code side: a plugin whose guard keeps large payloads out of the main thread and
reserves release work to the session holding each project's release seat (the merge gate on `rc/vNNN`, the holder
line, the Stop gate); the skills `qg:qg`, `qg:release`, `qg:dream`, `qg:feature` (the feature procedure for
coordinator and one-shot workers) and `qg:whoami`;
`claude-burn`, symbol navigation through LSP, and `git-worktree-share` for dependencies shared across
worktrees. `install.sh` installs it through `workflow/bin/install`, which also copies the `claude-burn` and
`qg-dream@` units; see [workflow/README.md](workflow/README.md). Orca is not needed: the optional plugin `qg-orca`
shows qg's workers in Orca for those who use it
([what changes](workflow/README.md#plugin-qg-orca-optional)).

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Runs stay queued and the runner's journal (`journalctl --user -u qg-runner`) repeats `qg runner: start failed` with `unknown key(s)`; or a run ends `error` with `runner failed: ... unknown key(s)` | the daemon started before qg learned a key that the config ref's verify.json now uses | `systemctl --user restart qg-runner.service`, when no run is in flight; then `qg resume` an errored run |
| `qg status` shows `paused: the operator has not activated qg`; `qg wait` exits 4 | the switch is off | `qg enable` |
| `qg verify` says `<ref> has no .qg/verify.json: merge the verify configuration into <ref> first` | verify.json is not on the config ref (the default branch, or the open RC's `rc/vNNN`) | commit it there; qg never reads it from the branch |
| `qg verify` says `has none of refs/heads/master, refs/remotes/origin/master, refs/heads/main, refs/remotes/origin/main` | the repository has neither master nor main | create a local `master` or `main` |
| The report says `verify.json changed in this branch: not used` | the branch edits verify.json | expected: merge the change into the default branch (the open RC's `rc/vNNN` in a release repository) to make it count |
| Run ends `error`: `services <unit> did not start` | a `services` unit failed | `systemctl --user status <unit>` and `journalctl --user -u <unit>`; fix the unit, then `qg resume <id>` |
| Run ends `error`: `infrastructure, not the code: stage <name> gave no verdict ...` | the stage crashed in qg, was stopped by a signal, or (Playwright) reported no test, once more after its rerun | read the trouble it names and `logs/<stage>.log`; fix it, then `qg resume <id>` |
| Run ends `error`: `infrastructure, not the code: ...` stack not ready | the QA stack did not boot within 10 minutes, or died | read `logs/qa-stack.log`; a plain verification is queued again once automatically |
| Run ends `error` naming a usage limit or disabled access | the Claude account cannot run the agent | wait for the reset time it prints, or log in to another account; never retried automatically |
| Static fails with `new-comment` | the commit adds a code comment or a multi-line docstring | say it in a name, or in a one-line docstring |
| Static fails with `new-markdown` | the commit adds a `.md` file outside the allow-list | put usage in the README; keep plans and notes out of the repository, or extend `rules.markdown_allow` |
| Static fails with `components-import-services` or another import rule | a layer imports one it may not | follow the rule's message (for example, import the domain's manager) |
| `qg status` says `waiting for memory: needs N GiB available` | `MemAvailable` is below the run's measured need | wait; the oldest running run never waits, so the queue drains. Lower parallel load or the lane's `memory_max` |
| `waiting for a free slot (4 runs are running)` | four runs hold the slots | wait |
| `waiting for disk: N GiB free` | less than 10 GiB free on the state root | the runner prunes under pressure every 5 minutes; `qg prune --dry-run` shows what it would free |
| `waiting for another run's playwright stage` or `qa boot lock` | one Playwright stage and one QA stack boot at a time on the machine | wait |
| A stage fails with `out of memory in lane <lane>` | the kernel killed a command at the lane's `memory_max` | raise `resources.lanes.<lane>.memory_max` |
| `qg verify` refuses: `verifies only joint batches on master: ... is not its tip` | the repository sets `verify.batch_only` | `qg lite` on the branch, merge it into master; the batch is verified from master's tip |
| `qg verify` refuses: `verifies only joint batches on rc/vNNN: ... is not its tip` | `verify.batch_only` in a release repo with an RC open on `rc/vNNN` | `qg lite` on the branch, merge it into `rc/vNNN`; the batch is verified from its tip |
| `qg verify` (not `--release`) refuses: `verifies one batch at a time: run <id> ... is queued` (or `running`) | `verify.batch_only` and a verify run of the repository in flight | let it end (`qg wait <id>`), then queue the next batch |
| `qg verify --release` prints `queued release request tk-...` and `waits behind run <id>` | `verify.batch_only` and a run of the repository in flight (or release requests already waiting) | nothing: the request joined the pending release; `qg wait tk-...` blocks until the release that carries it ends, `qg report tk-...` prints its report, `qg cancel tk-...` withdraws only your phases |
| `qg verify` refuses: `has uncommitted changes ... commit or stash first` | the worktree is dirty | commit; qg verifies a commit |
| `qg verify` refuses: `cycle ... was closed when <sha> was deployed` | the phase shipped | open a new phase with a new `--feature`; `--reopen "<reason>"` only after a rollback |
| `qg verify` refuses: plan `has topics the QA agent cannot walk` | plan topics marked manual, operator or real account | move them out of the plan, or pass `--allow-manual` |
| `qg verify --env prod` exits: `pass --base <sha> or --plan PATH` | no last-deploy record for prod | pass `--base` or `--plan`, or record one with `qg deployed` |
| `qg check` says NOT VERIFIED and names `qg/simplified/<run>` | the run verified a simplified commit | fast-forward the branch to that ref, then check the new tip |
| `qg lite` notes uncommitted changes | lite checks the commit, not the working tree | commit first |
| The probe agent's next attempt is refused for cache files | `__pycache__` or `.pytest_cache` under `probe.dir` are not gitignored | gitignore them |

## Reference

### Commands

Every command that takes a run id accepts a unique prefix. Run ids are `YYYYMMDD-HHMMSS-xxxx`.

**Verifying**

| Command | What it does |
|---|---|
| `qg verify --feature TEXT [options]` | Queues a verification of one commit; see below. |
| `qg verify --release --phases F01:P1,F02:P1 --plan-dir DIR [--ref] [--env] [--base] [--label WHO]` | Queues one release: see [Release gate](#release-gate). `--feature` is not needed. `--label` names who asks, shown to the other requesters of a `verify.batch_only` repository (default: the current directory). |
| `qg lite [--repo PATH] [--ref HEAD] [--since REF]` | Checks a commit now, in the foreground, with static, rules and the affected tests that need no database; exit 1 when a step failed, else 0, printing `GREEN` only when a test ran. Never queued and never a deploy verdict (see [Lite verification](#lite-verification)). |
| `qg battery REPO REF --scenarios a,b [--repeat N] [--dry-run]` | Queues a run of only those battery scenarios (ids as `stages.battery.rerun` takes them) on the commit, through the runner's slots and locks: the qa boot, the `rerun` command, reruns of what did not pass, or with `--repeat N` (1-10) N passes labelled together. No gate, no base, no plan. Never a deploy gate, never blocks or supersedes a verification; its verdict is its battery stage alone. This is how scenarios a release does not map are run. |
| `qg nightly [--repo] [--ref REF] [--feature nightly] [--since REF] [--skip STAGE] [--dry-run]` | Queues the audit stage of a commit (default: the default branch's tip), then its full battery when verify.json configures `stages.battery`; never static, backend, frontend, playwright or QA. `--skip audit` or `--skip battery` leaves one out (`--since` cannot go with `--skip audit`). Never a deploy gate (`qg check` and reuse ignore it), never supersedes a verification and starts only when no verification waits. One a waiting verification cannot start beside is stopped and queued again (`preempted for run <id>; queued again as run <id>`) as often as that happens; the new run reuses only what its own earlier attempts passed and runs the rest, the stage it was stopped in included. `qg cancel` still cancels it for good. See [Nightly audit](#nightly-audit). |
| `qg worker NAME BRIEF [--repo PATH] [--base-branch REF] [--branch NAME] [--model ID] [--effort LEVEL] [--profile FILE] [--dry-run]` | Starts a claude worker in the background on the text of the BRIEF file with the coder card (`workflow/templates/coder.md`) after it, written together to `workers/<repo-key>/<name>.md` in the state root: makes the worktree NAME with `git worktree add` in `<repo>-worktrees/` beside the main checkout, cut from `--base-branch` (default HEAD) on `--branch` (default NAME; checked out when it exists), and runs `claude --bg --name NAME` in it with `--settings workers/<repo-key>/<name>.settings.json`: the main checkout's `.claude/worker-profile.json` (or `--profile`) when there is one, with compaction at 200k tokens of context and the background-shell memory reaper off added to its `env` (a background session keeps the claude daemon's environment, never the launcher's; `--resume` wakes it with the settings it started with), then `--permission-mode auto` and `--model` (default `claude-opus-5-5`). Prints `OK <name> <worktree> <session id>`; `claude agents` lists the session and `claude attach <id>` opens it. `--dry-run` prints the two steps. |
| `qg dream [--repo PATH] [--digest-only]` | Writes the week's evidence (commits and sessions since the `last` stamp in `$QG_STATE_ROOT/dream/<repo>/`, else the memory's `.last-dream`, else 7 days; plus `inbox.md`) to `<date>/evidence.md`; `--digest-only` prints its path and stops. Exits first unless the repository's main checkout has a default-branch candidate out (`the dream lands only on the default branch`). Otherwise runs `claude -p "/qg:dream <evidence>" --model claude-fable-5-2 --effort high --permission-mode auto` with the memory dir, the state dir and the repository as `--add-dir`, in a worktree `<date>/tree` on branch `dream/<date>`, output to `<date>/run.log`, no turn or cost cap; a usage limit waits for its reset and retries once. When the skill left `<date>/done` (first line: the page URL) writes `last`, removes the worktree and raises a desktop alert; otherwise exits 1 and keeps the worktree. Units: `workflow/systemd/qg-dream@.{service,timer}` (instance = folder name under `~/projects`), copied by `workflow/bin/install`, enabled per project. |
| `qg review [BRANCH] [--repo PATH]` / `qg review dismiss ID --why TEXT` | In a repository whose open RC lives on `rc/vNNN`, reviews the tip of BRANCH (default: the checkout's) against `git diff <merge base with the rc tip>..<tip>`: one headless Claude Code started by qg, never the coder's session, in the jail with Read, Glob and Grep only, the diff and the project's rules (`CLAUDE.md` and `.claude/skills/*/SKILL.md` read from the rc tip, not the branch) in its read-only working folder and a checkout of the tip, reports `correctness`, `simplify` and `rules` findings (id, file:line, what, why) and answers each earlier finding (present or resolved). The branch's first review reports every problem; a later one gets `delta.patch`, the diff since the branch's last reviewed commit in the files the branch changes, and reports new findings only in that, so fixing findings converges instead of drawing fresh ones from code already reviewed. The earlier findings are every finding, dismissed ones too, of the records of the branch's own commits (ancestors of the tip not yet in `rc/vNNN`, or records of the same branch name) and each item declared with `qg rc open`. An earlier finding stays open unless the answer says resolved for its id; an answer that skips or invents an id writes no record. qg adds a twin finding when the diff touches both sides of a `twins` service, and then starts no agent. The record is `$QG_STATE_ROOT/reviews/<repo_key>/<sha>.json`, never in the repository, signed with an HMAC under `$QG_STATE_ROOT/review.key` (created on first use, mode 0600); qg and the guard refuse a record whose signature does not match, and the guard denies every session writes under `reviews/`. A tip already reviewed is printed, not reviewed again; a failed review writes no record. `simplify` and `rules` findings are suggestions: they block nothing and stay as unticked rows under the item in the RC TODO. Exit 1 while any other finding is open. `dismiss` (the seat holder only: the guard denies it to other sessions and qg checks `CLAUDE_CODE_SESSION_ID` against the seat, so an Antigravity session never dismisses) lets the merge through with its reason and leaves the finding as an unticked row under the item in the RC TODO, the release manager's to follow up, until a later review of the branch finds it resolved; twin findings are never dismissed. The guard refuses a merge into `rc/vNNN` whose landed commit has no record, no review yet or an open finding that is not a suggestion, while a record of an earlier commit of the branch holds a declared item never closed, or while any record is unsigned; a pull or fetch from a remote is refused (merge the reviewed local branch). |
| `qg wait <id> [--timeout S]` | Polls `state.json` every 5 s, one line per stage transition, and follows a run that ended `error` and was queued again to its retry. It ends with the verdict as the report words it (`READY (no QA)` for a run without QA) and, for a NOT READY, the report's `What blocks:` lines and `Next:` command. Exit 0 READY, 1 NOT READY, 2 cancelled, interrupted, superseded or error, 3 timeout, 4 while qg is paused. Cheap; if it dies the run goes on. |
| (no command) verdict delivery | When a run's verdict is final (a release: once its phases' QA ended too), qg sends `qg run <id> (<repo> <branch> @ <sha>): <verdict>. Report: <path>` (a run that is not READY has, before `Report:`, `Blocks:` with each blocker, a finding by its title and a failed stage by its first failing tests or the last error lines of its log, and `Next:` with the next command; a READY run without QA reads `READY (no QA)`) as a user message to the Claude session that queued it, over the `CLAUDE_CODE_MESSAGING_SOCKET` and `CLAUDE_CODE_MESSAGING_TOKEN` Claude Code gives its children (kept in the run's `requesters.json`, mode 600, never in the request or report; a release request that waited as a ticket keeps its requester until a release carries it). Every verdict line is also appended to `$QG_STATE_ROOT/verdicts.log`; a desktop alert is raised through gdbus as well, since an inbox accepts a line without confirming it was taken (a nightly run keeps its own alert). Sent once per run. |
| `qg retest <id> [--allow-manual]` | Queues a new run for the same repo, branch tip and feature with `retest_of=<id>`. Never deduplicated, and nothing is reused. Not for a nightly run. Passes the checks of `qg verify`: QA only on a release branch and, with `verify.batch_only`, a branch it verifies and no other run in flight. |
| `qg resume <id> [--allow-manual]` | Re-queues a cancelled, failed, interrupted or errored run for the same requested commit, base, plan and feature (`retest_of=<id>`), reusing every stage that passed (see [Stage reuse](#stage-reuse)). Same checks as `qg retest`; its commit may be behind the branch's tip. |
| `qg cancel <id>` | Queued: cancelled at once. Running: stops the run's systemd scopes (SIGTERM to everything in them), tears the sandbox down, status `cancelled`. A release run's cancel cancels its phase runs: the queued ones at once, the one it walks when the release ends. |

`qg verify` options:

- `--repo PATH` (default `.`): the worktree. A linked worktree clean at `--ref` is worked on in place; a dirty one is
  refused. A primary checkout always gets its own detached worktree. `--ref` (default `HEAD`) is the commit.
- `--feature TEXT`: the cycle's title; required except for `--release`.
- `--prd ID --phase ID`: a phase close. Together they key the cycle and turn QA on. Either one alone is refused.
- `--plan PATH`: the plan document. A plan with topics marked manual, operator or real account is refused unless
  `--allow-manual`.
- `--base SHA`: the commit the change is measured from (default: the `deployed.json` record of the repo and env). It
  must be an ancestor of the commit and not newer than the last deploy to the env. With a base qg writes
  `runs/<id>/plan.md` (see [The deployed record, the base and the plan](#the-deployed-record-the-base-and-the-plan)).
  **`--env prod` with no base and no `--plan` exits non-zero: "pass --base <sha> or --plan PATH".**
- `--env prod|staging` (default `prod`): the deploy policy.
- `--no-qa`: leave QA out even of a phase close. `--audit`: run the optional audit stage first.
- `--stress N` (1 to 20): run the whole Playwright stage N times (see [Stress pass](#stress-pass)).
- `--force`: queue even when the tree is verified; reuse nothing.
- `--reopen REASON`: reopen a cycle closed by a deploy that was rolled back; the reason is recorded.
- `--dry-run`: print the base, the generated plan, the stages (the audit included), the commands with example values, the
  specs S4 would run and the teardown commands; create nothing.

What `qg verify` does:

- Resolves the canonical repository (the real path of the git common dir's parent, so every worktree of one
  repository is the same repo), branch (`detached` when none), sha and tree. Refuses a repository whose config ref has
  no `.qg/verify.json`.
- Prints the existing run and queues nothing when a finished run of the same repo and tree already satisfies the
  asked stage set (unless `--force`).
- Otherwise queues the run (superseding a queued run of the same repo and branch), appends it to its cycle and prints
  the run id, queue position and an ETA from the last five runs.
- A plain verification on the open RC's `rc/vNNN` (no `--force` nor `--stress`) chains the run to the newest passed or
  failed run of that branch whose commit is an ancestor; release, phase, nightly and battery runs, `qg retest` and
  `qg resume` never chain. Backend, frontend, Playwright and the battery run only what changed since that run plus
  what it failed, marked flaky or infra, and carry its other passes with the run that executed them. A change to
  verify.json makes every one of them run in full, a Python lockfile backend, a Node lockfile frontend and Playwright,
  the surface map Playwright; a stage whose items the linked run cannot give back (a timeout, a crash) runs in full.
  A stage with nothing pending passes as `chained: nothing pending since run <id>`. `--dry-run` prints the link.
- Without `--prd` and `--phase` prints `QA left out: the QA pass runs only when a phase is closed (--prd <id>
  --phase <id>) or at release (--release); this run checks the other stages`.
- A plain verification (no `--force`, `--stress`, retest or resume, on a branch) starts as soon as a slot is free.
  A newer request for the same branch supersedes it while it is queued, or running and queued less than 120 s ago: the runner
  stops it and it ends `superseded`. Nightly, release and phase runs and automatic retries are never superseded.

**Deploying**

| Command | What it does |
|---|---|
| `qg check <sha> --env prod\|staging [--repo PATH] [--dry-run] [--unverified REASON [--order WORDS]]` | Exit 0 only when a finished run of that sha's tree satisfies the env policy, or, when that tree has no finished run, when the sha is a merge of two parents, one of which (the verified parent) has such a run and is not already held by the env's last recorded deploy (unless that deploy is this sha, checked again), and the sha's tree is exactly git's clean automatic merge of the two (`git merge-tree --write-tree`): a release merged into a master that moved during its run passes without a new run. The OK line names the verified parent and the base, the commits the run never saw are printed (20 and a count) and recorded as the deploy's warnings, so `qg escapes` counts it `warned`, never `clean`; a merge resolved or edited by hand, or whose own tree has a NOT READY run, is NOT VERIFIED. Known gap: a READY master tip never deployed to that env counts as a verified parent, so a clean merge of an unverified branch into it passes, listed as unseen commits. On OK it records the sha in `deployed.json` (the base of the next plan) and closes the cycle of the run (of every phase run for a release); for `prod` and the READY sha of a ready RC it records nothing and says so: `qg rc close --deployed` records that deploy and closes its cycles once it happened. `--dry-run` records nothing. A run that simplified verified another tree, so the requested sha is NOT VERIFIED until `qg/simplified/<run-id>` is fast-forwarded into the branch; the output names the ref. `--unverified` skips the check, appends `{when, repo, sha, tree, env, reason, order, last_run_id, open_findings, gaps}` to `overrides.log`, prints a loud warning (one line when it goes down as a `hotfix`) and exits 0; with `--dry-run` it only prints what is missing; `--order WORDS` carries the operator's order, required on prod when `verify.release_branches` is set, where prod also takes only a release run of a release branch (see `verify.release_branches`). |
| `qg deployed <sha> --env prod\|staging [--repo PATH]` | Sets the last-deployed record by hand. |
| `qg escape <brought> <requirement\|build\|unknown> "<what>" [--fixed SHA] [--repo PATH]` | Records a defect found after a deploy: the commit that brought it, the one that fixed it (default HEAD, must come after) and its cause. |
| `qg escapes [--days 60]` | Per repo and env, the deploys of the window, how many first shipped a defect fixed later, split by what qg had said (clean, minor, warned, hotfix, unverified, by hand) and by cause. |
| `qg spec <run>` (or `--sha --base --plan --prd --phase [--repo PATH]`) | Report only: one confined agent reads the phase's `--plan` and the criteria its tests carry against the phase's own commits (those whose subject names it, else the whole diff) and the code, and lists what is missing, partial, wrong or unasked, each quoting the spec or naming a line. A phase run (`--prd`, `--phase`, a base) runs it after its QA pass; it never changes the verdict. |

**Findings**

| Command | What it does |
|---|---|
| `qg report <id>` | Prints `report.md`: the verdict, `What blocks:` and `Next:` first, then the warnings, the run, its stages (carried tests as a count per source run under `## Carried`), its findings and `## Backend log errors` (each distinct error of the QA stack log once, with its count, excerpt file and the findings that cite it; it never blocks). |
| `qg ack <id> <finding-id> --note TEXT [--design DOC]` | Acknowledges a P1 (who `operator`, when, note, in the run's `findings.json`): it stops blocking READY. A P0 cannot be acknowledged. In a repository whose verify.json lists `release_branches` it needs `--design DOC`, the doc of a grill the operator finished (`qg grill`) after the run was queued, whose version first committed after that Finish cites the run id (or its last part) and the finding id; without it: "a P1 is accepted only by the operator". |
| `qg dismiss <id> <finding-id> --why TEXT [--design DOC]` | Dismisses an open QA finding that is not a defect (who, when, why, in the `findings.json` of the run and of every later run of its cycle that carries it): it blocks nothing and no later QA pass files it again. A P0 or P1, in any of those runs, is the operator's: it needs `--design DOC`, checked as `qg ack` checks it, in every repository. A P2 or P3 is the release manager's (the session holding the release seat) or the operator's, from a terminal. A coverage gap (`G-`) is never dismissed. |
| `qg grill DOC [--repo .] [--after ISO]` | Prints when the operator finished the grill whose doc is DOC: a `send` with a `finish` action in the grill's `events.jsonl` (written only by the grill page), in a session of `~/.grill-with-ui/sessions/` of this repository whose `state.json` `finished.doc` is DOC (the folder comes from the password database: `GRILL_HOME` and `HOME` do not move it). Exit 1 when there is none, or none after `--after`. The guard denies every session a write to a grill's `events.jsonl`. |
| `qg fixed <id> <finding-id> --commit SHA --note TEXT` | Closes a P2 or P3 the session fixed, without a run: status `fixed` and `closed` `{who: session, when, commit, note}`; the report, cycle page and topic pages are rebuilt ("closed without a run") and later runs of the cycle no longer carry it. Refused for a P0 or P1 ("a P0 or P1 is closed only by a run of its cycle that re-verifies it"), for a finding that is not open, and on a run when a later finished run of the same cycle holds the same finding (close it there). |
| `qg probe-review <id> <finding-id> [--probe accepted\|rejected] [--flip accepted\|rejected] --why TEXT` | The operator's review of a P0's red probe and its flip patch. It replaces the verifier's review (reason `operador: …`; only an accepted probe is rerun by retests) and is kept with the probe file, its output and the patch in `calibration/<run>-<finding>/`, outside `qg prune`'s reach, as an example for later verifiers. |
| `qg verify-p0 <id>` | Lets the P0 verifier judge a finished run's open P0 findings that no verifier has judged, on a temporary worktree of its commit; prints the tally and rewrites the run's report (and its release's). |
| `qg remerge <id> --reason TEXT` | Recomputes a finished run's findings from its own QA output with the current merge. |

**Pages and cycles**

| Command | What it does |
|---|---|
| `qg topics <run-id>` | Rebuilds the topic pages of the run's cycle and prints, per topic, `topic:`, `name:`, `verdict:`, `page:` and `artifact:`. These are what gets published. |
| `qg topic-artifact <cycle-id> <slug> <url>` | Stores the claude.ai artifact URL of one topic. One topic keeps one URL: a different one is refused. |
| `qg cycle-page <run-id>` | Rebuilds the local cycle page (debugging only, not published) and the topic pages, and prints `cycle:`, `feature:`, `page:` and `artifact:`. |
| `qg cycle-artifact <cycle-id> <url>` | Stores the artifact URL of a cycle; kept for old records. |
| `qg prd <prd>` | Prints every phase of a PRD: state (open, or closed with the deployed commit), last run, artifact. |
| `qg prd-artifact <prd> <url>` | Stores the artifact URL of a PRD on every phase cycle of it. |
| `qg cycle-assign <cycle> <prd> <phase>` | Maps a cycle that predates `--prd`/`--phase` to a PRD phase (one-off). |
| `qg board` | Writes `~/.local/state/qg/board.html`, a static table of the last run per repo and branch with verdict, findings, stage times and links, and prints its path. |
| `qg ui [--port 8765]` | Serves a live page on 127.0.0.1 only, read from the state root on every request and refreshed every 15 s: what needs attention (a nightly that errored, timed out or is missing for over 26 h, a run stuck past its deadline, an unverified deploy in the last 24 h), each project (queued and running, last verdict on the protected branch, last nightly, last deploy per env, unverified deploys in 7 days), the last 14 nights per project with gaps, the `releases/rc-*.md` of each protected branch with their Status, and the runs filtered by project and mode with a detail page (stages, findings, report.md). |

**Repository setup and rules**

| Command | What it does |
|---|---|
| `qg setup [--repo PATH] [--yes]` | Activates qg in a repository: `qg doctor` (stops on a failure), installs and starts the runner service unless it is active, prints what `qg init` detects and asks once `write and commit? [Y/n]`, writes init's files and commits exactly those as `qg: activate (qg setup)`, runs `qg enable` and a first `qg lite`, then prints what it detected, committed and the lite verdict. `--yes`, or a stdin that is not a terminal, means yes. On a branch other than the protected one it says the config takes effect once merged there, and lite waits for that merge. |
| `qg init [--repo PATH] [--profile NAME] [--dry-run] [--no-baseline]` | Onboards or reforms a repository (see [Onboarding a repository](#onboarding-a-repository)). Writes its files unless `--dry-run`; never commits (`qg setup` does). |
| `qg rules check --base SHA --head SHA [--repo PATH] [--config FILE]` | Prints the rule violations `--head` adds over `--base`, then one summary line. Exit 0 when it adds none, 1 otherwise. |
| `qg rules baseline [--repo PATH] [--config FILE]` | Counts every violation at `HEAD`, per rule (with its change since the previous snapshot) and for the 20 files that hold most, and stores the snapshot. Reads git objects only. |
| `qg simplify-queue [--repo] [--all] [--lens L] [--severity P0,P1]` | Lists what simplify passes and the audit left alone, to decide. |
| `qg simplify-decide <S-id> accepted\|rejected\|done --why TEXT [--repo]` | Decides a simplify queue item: accepted (the next simplify pass fixes it), rejected, or done (fixed by hand). |
| `qg audit-rules` | Downloads the semgrep registry packs the nightly audit runs, replacing the ones it has. |
| `qg audit-memory [--repo PATH] [--key FILE [--leaks RANGE]]` | Prints the repository's audit memory (`.qg/audit-memory.json`: problems, attempts and their outcomes, noise floors). With `--key`, checks a seed's answer key (JSON) against its commits; with `--key` and `--leaks`, lists the seed's names the prompts and skills of that qg commit range add. Exit 1 on a problem or a leak. |

**Release candidates** (`releases/rc-vNNN.md` and its inbox; every command takes `--repo`, and `--rc vNNN` where it names an RC, default the current one)

| Command | What it does |
|---|---|
| `qg rc new` | Creates the first RC, or the next one when the last finished without `qg rc close` opening it; in a release repo (`verify.release_branches`) it cuts `rc/vNNN` at the default branch's tip, switches the checkout to it and commits the RC there. Refused while an RC is unfinished (one RC at a time: `qg rc close` opens the next). |
| `qg rc adopt vNNN` | Converts an old-format RC (no front matter) into the front-matter format: reads its header bullets and its Scope, Carried, Blocking, Deferred and Verification log tables, keeps the rest of its text, prints how it read each part and commits only that file. Refuses, writing nothing, a row or bullet it cannot read. |
| `qg rc cut` | In a release repo, cuts `rc/vNNN` for an open RC opened without it (no `cut_at_open`) at the default branch's tip, moves the checkout onto it and commits the RC's `branch` and `cut_at_open` there. Run with the checkout on the default branch at its tip. |
| `qg rc show [--json] [--open-at REF \| --open]` | Prints an RC: items, every pending inbox entry in full (number, title, the date it was proposed, who asked, its phase, no-qa reason, plan and branch when it has them, its notes whole; read at call time), last run; `--json` prints the front matter. `--open-at REF` prints as a JSON list every RC not finished in `releases/` of git REF; `--open`, the same list on the ref the open RC is read from (its `rc/vNNN`, else the default branch). |
| `qg rc next [--json]` | Prints the one next step of the seat loop for the open RC; any session may run it. `--json` prints the RC, the step id, its text and whether the seat can do it (`seat_can_do`). |
| `qg rc add [TITLE] [--phase P] [--plan PATH] [--no-qa WHY] [--branch B] [--asked WHO] [--notes N] [--score N] [--design DOC] [--fix-of RUN] [--hotfix WHY] [--from-inbox N [--into M]] [--next]` | Adds an item, or accepts inbox entry N (an operator's ask, a nightly or dream finding); with `--into M` entry N's branch joins item M instead of making a new item. An accepted entry enters as it was asked: no finished grill and no written plan are needed to enter; its grill is checked at `qg rc handoff` and its plan and grill at `qg rc review` and `qg rc launch`. Any other item but a fix of a run (`--fix-of`), hotfix and no-qa items included, needs `--design DOC`: the doc of a grill the operator finished (`qg grill`), committed on `rc/vNNN`; an item with a plan needs a `Grill: DOC` line in it. Once the RC is launched only a fix of one of its runs (`--fix-of RUN`) or a hotfix (`--hotfix WHY`, an urgent fix no run of the RC found) enters. `--score` is a note that nothing checks. `--next` is refused: later work waits for the next RC. |
| `qg rc rm [ID] [--inbox N] [--reason WHY]` | Drops an item (it stays listed) or an inbox entry. |
| `qg rc move ID [--reason WHY]` | Sends an item back to the inbox, recorded in the RC's deferred. |
| `qg rc defer [N] [--carried ID[,ID...] --why WHY]` | Defers inbox entry N past the open RC (`qg rc next` asks about it again once the next RC opens), or, with `--carried`, writes the carried P2/P3 rows those ids name (a whole `run · finding` pair or one id of it, naming exactly one row) into the RC's deferred with WHY, which `qg rc close` carries into the next RC. |
| `qg rc set [ID] FIELD VALUE ... [--blocking N]` | Sets fields of an item, or of blocking row N (its `fix_branch`; `qg rc next` and `qg rc launch` see in git that it merged). A new `design` or `plan` needs the finished grill `qg rc add` asks for, on a launched RC too. |
| `qg rc propose TITLE [item flags] [--finding ID[,ID...] --source WHO]` | Files an inbox entry; any session may. The operator's ask goes in with `--asked operator --notes "<his words>"`; an entry needs `--phase` and `--plan` (the plan may be written later) or `--no-qa WHY`. Its branch, by default the checkout's, may be neither the default branch nor an `rc/vNNN` branch: from such a checkout give `--branch` with the item's own branch. The nightly and the dream use it with `--finding` and `--source` (`nightly DATE`, `dream DATE`) for a finding entry: no-qa by itself, no branch unless `--branch`. A branch needs no proposal to merge into the open `rc/vNNN`; only a legacy RC on the default branch still takes a branch through the inbox. |
| `qg rc handoff ID [--brief FILE]` | Hands item ID to its project session. The brief always holds the item's section of the RC TODO and its plan (path and text at the RC branch tip; the `--brief` file's text goes in front, never in their place), then the failing evidence of the newest verify or release run of the RC branch for it (failing tests with their error lines, open findings of its phase) and the coder card, `workflow/templates/coder.md`: every rule of a coder's work in one file, with its last steps filled in (clean `qg review`, what stays open declared with `qg rc open`, merge into the RC branch and stop). It is written to `rc/<repo-key>/<vNNN>/handoff/<id>.md` in the state root. One item per session: the brief goes to the item's running session only while that session holds no other item of any RC file. A session is running when `claude agents` lists one with the id stored on the item, or one working in the item's worktree `<rc>-<id>`. qg sends to a background session by stopping it and waking it on its own conversation with the brief as the next message; a session in a terminal cannot be messaged, so it exits with the brief's path. Otherwise qg starts a new session the way `qg worker` does (`claude --bg` with its settings file: the main checkout's `.claude/worker-profile.json` when there is one, plus `CLAUDE_CODE_AUTO_COMPACT_WINDOW` and the memory reaper off in its `env`; `--permission-mode auto`) and commits its id as the item's `session`; `claude attach <id>` opens it. The session starts in the repo, or, when the open RC lives on `rc/vNNN`, in the worktree `<rc>-<id>` cut from that branch, made with `git worktree add` in `<repo>-worktrees/` beside the checkout (one git already lists by that name is reused). claude refuses a folder it does not trust: a worktree of a trusted repository is trusted. Refused for an item that does not come from a finished grill (as `qg rc add` checks it), unless the item was already in the RC at a launch or at `qg rc reopen`. Refused too while `QG_MAX_WORKERS` sessions of the RC's other items run (6 when it is not set; anything but a whole number of at least 1 stops qg), and `qg rc next` waits until one is merged. |
| `qg rc open ID TEXT` | The coder declares what item ID leaves open; any session may. It becomes an open finding on the review record of the tip of each of the item's branches and blocks their merge into `rc/vNNN` as a defect does, until a later `qg review` of the branch finds it done or the seat holder runs `qg review dismiss`. |
| `qg rc review` | Lists the RC's problems without an LLM: more than one unfinished RC, nothing to release, and per live item its phase, plan, branch merged into `rc/vNNN`, no-qa reason and, unless it fixes a run or was already in the RC at a launch or at `qg rc reopen`, the finished grill it comes from (as `qg rc add` checks it); exit 1 on any. |
| `qg rc launch [--env prod] [--label WHO] [--base SHA]` | Freezes the RC at the `rc/vNNN` tip (cut when the RC opened; a legacy RC gets it at launch) and queues its release against a base: `--base`, else the deploy the previous RC recorded, else qg's last deploy to the env. Before it freezes, an RC cut at open gets one `audit.simplify` pass over its whole diff (merge base with the default branch to the `rc/vNNN` tip, logs under `rc/<repo-key>/<vNNN>/simplify/<sha>` in the state root): its fixes fast-forward `rc/vNNN` as one `qg simplify` commit, recorded as `simplified` in the front matter, and a relaunch runs it again only when code moved since. No `audit.simplify` in verify.json, or nothing to change, moves nothing; a failed or refused pass stops the launch. Before it queues it prints the pending inbox entries (number and title), which the release leaves out: information, it refuses nothing. It marks every live item of the RC `launched`. |
| `qg rc sync` | Records the last run's verdict and triages its findings: P0/P1 blocking, P2/P3 deferred on the RC. A `fixing` RC whose last run reads READY because its findings were then dismissed or acknowledged is synced again and becomes `ready`: each decided row leaves the blocking list and goes under Decisions with who, when and why. |
| `qg rc reopen --why TEXT` | Takes a launched RC (`verifying` or `fixing`) back to `open`, so new items enter it: status `open`, `frozen_sha` cleared, TEXT and the date under Decisions, the runs, blocking and deferred rows and the verify base kept, one commit where the other `qg rc` writes land. From then on it is an open RC for `add`, `add --from-inbox`, `handoff`, `review`, `launch` and `next`. The live items it already held are marked `launched` and are not asked for their grill again; an item that enters afterwards needs its finished grill (an accepted inbox entry at its handoff and launch). Refused only while a release of that RC is queued or running (it names the ticket or run), or when the RC has another status. |
| `qg rc close [--deployed SHA --env ENV] [--abandon REASON]` | `--deployed SHA --env ENV` (SHA: the READY sha the default branch was fast-forwarded to) records the deploy and closes the RC in one step; it is refused while the RC is not `ready` or when SHA is not its READY sha. `--abandon` abandons it. With `verify.prod_env`, `--env prod` is refused, listing them, while a key the RC adds (`verify_base..SHA`: a new blank `KEY=` line of a `*.env*.example` or `env.*.example` file, or a new pydantic-settings field with no value) is not in that file (a blank `KEY=` line records a setting prod runs without on purpose); `qg rc next` says so before the deploy. Either opens the next RC, its `rc/vNNN` cut from this RC's tip, carrying the deferred entries but the findings dismissed since (and an abandoned RC's live items). A plain close only closes an RC an older qg left `deployed`. |
| `qg rc fold vNNN` | Moves open RC vNNN's live items and carried entries into the oldest unfinished RC and abandons vNNN. |

`qg rc next` computes the next step of the seat loop from the RC file, the inbox, git and the last qg run: `qg rc cut`
for an open RC opened without its `rc/vNNN`; decide each pending finding entry of the nightly or the dream (accept,
`qg rc defer N` or drop); hand off unmerged items and wait; the batch verify (`qg verify --no-qa`) of the
`rc/vNNN` tip, which the runner queues by itself; fix what `qg rc review` lists; `qg rc launch`; wait for the run, then
`qg rc sync`, again when `qg dismiss` or `qg ack` left that run READY; one fix round for P0/P1, then `qg rc launch`
again; fast-forward the default branch to the READY sha
(`git merge --ff-only <sha>`), deploy and `qg rc close --deployed <sha> --env ENV`. The `qg` plugin's guard adds that step to every prompt of the release seat's session
(`qg rc, <project> v003 next: ...`). Its Stop gate blocks the seat's final message once when it asks the operator
for a step the loop decides, and from a cwd outside every repository when it asks at all (an ask carrying its
recommendation is decided by the recommendation). A session working on a brief (its first prompt is `Your brief: `)
is blocked once the same way when it asks: its card already orders the step. The second stop in a row passes, so an
operator-only ask (consents, passwords, which RC is the one) still gets through.

Every `qg rc` write renders the RC file's TODO again. Besides one section per item, it holds `## Asked and not in the
RC yet` (each pending inbox entry with its number, title, date, who asked, notes in full, plan, branch and whether
it comes from a finished grill), `## Arrastrados` (each carried finding once, the runs it came from named on its
line) and, under it, `### QA walk gaps` (each coverage-gap text with how many carried entries hold it).

**Operating**

| Command | What it does |
|---|---|
| `qg status [--all]` | In one screen: enabled or paused, service state, the four slots, the runs running and queued with why each waits, and the caller's own branch. `--all` adds the memory needs, the last-deployed record per repo and env and the last run per repo and branch (id, sha, env, verdict, open P0/P1, when, feature). |
| `qg doctor` | Checks docker, systemd-run (a user scope with `CPUQuota`, `nice`, `ionice`, `choom`), bubblewrap, node 18+ with npx, uv, git, claude, curl, the state root, free disk (10 GiB), free ports (21000-21999) and the image tool, then prints a `fix` line with the exact install command for what failed (apt, dnf or pacman). |
| `qg enable` / `qg disable` | Create or remove `~/.local/state/qg/enabled`. |
| `qg runner` | The daemon loop, in the foreground. systemd runs it. |
| `qg install-service` | Copies `systemd/qg-runner.service` to `~/.config/systemd/user/`, records node and npx, runs `systemctl --user daemon-reload`. Enables and starts nothing. |
| `qg prune [--dry-run]` | Deletes the bulk and logs of old finished runs, stale containers and caches (see [Resources and cleanup](#resources-and-cleanup)). The runner does it daily and when the disk is low. |

### State

State lives under `~/.local/state/qg` (override with `QG_STATE_ROOT`):

```
enabled  queue.lock  playwright.lock  qa-boot.lock  overrides.log  gate.log  verdicts.log  deployed.json  deploys.jsonl  lite.jsonl  escapes.jsonl  pending-releases.json  board.html  settings.json  prune.stamp  review.key
runs/<id>/        request.json state.json plan.md report.md report.json findings.json qa.json requesters.json peaks.json logs/ usage/ qa/ evidence/ probes/ audit/ simplify/ spec/ executor.log src/
cycles/<id>/      cycle.json page.html attempts/<run-id>.json topics/ topics.json thumbs/
cache/venvs/<sha256(uv.lock)[:16]>   cache/node/<package>-<sha256(yarn.lock)[:16]>   cache/npm/
calibration/  simplify-queue/  audit/semgrep/  audit/ledger/  lite/  rules/  pending-plans/
rc-inbox/<repo-key>.jsonl   rc/<repo-key>/<vNNN>/plans/   rc/<repo-key>/<vNNN>/handoff/   workers/<repo-key>/   nightly/<repo>/   dream/<repo>/
reviews/<repo-key>/
```

### verify.json

Read from the repository's **config ref**: the open RC's branch when there is one (the highest-numbered local
`rc/vNNN` whose tip contains the protected ref's tip and whose `releases/rc-vNNN.md` there carries
`cut_at_open: true`), else the **protected ref**: the branch `origin/HEAD` points to (`refs/heads/<branch>`, then
`refs/remotes/origin/<branch>`) when the repository has `origin/HEAD`, else `refs/heads/master` if it exists, else
`refs/remotes/origin/master` (the local master wins because the operator keeps master local and pushes nothing
without an OK, so `origin/master` lags), else `refs/heads/main`, else `refs/remotes/origin/main`. It is never read
from the commit being verified, so a branch cannot rewrite its own stage commands or poison the shared dependency
caches. The ref is resolved fully qualified with `git rev-parse --verify --end-of-options`, so a branch or tag named
like a ref cannot stand in, and the file is read as `<sha>:.qg/verify.json` of that sha.
The sha is recorded in the run state and report. When the verified commit's verify.json differs, the report and
`verify` say "verify.json changed in this branch: not used". If the config ref has no verify.json, `verify` and
`check` refuse.

The schema is closed: an unknown key is an error that names its path. The file is JSON, read only by `qg/configfile.py`,
which owns its path and format: a duplicate key is refused, and every command must be a string. The surface map
stays YAML, parsed strictly (no duplicate key, `<<` merge key, alias, anchor or explicit tag).

```json
{
  "version": 1,
  "deps": {
    "python_sync": "uv sync --frozen",
    "node_packages": [
      "frontend",
      "admin-ui"
    ],
    "node_install": "yarn --cwd {pkg} install --frozen-lockfile"
  },
  "postgres": {
    "image": "postgres:16-alpine",
    "db": "app_verify"
  },
  "resources": {
    "cpu_quota": "100%",
    "memory_max": "1G",
    "lanes": {
      "tests": {
        "cpu_quota": "1000%",
        "memory_max": "11G"
      }
    }
  },
  "timeouts_minutes": {
    "audit": 30,
    "static": 5,
    "backend": 15,
    "frontend": 8,
    "playwright": 15,
    "qa": 30,
    "setup": 30,
    "teardown": 5
  },
  "typical_minutes": {
    "backend": 6,
    "qa": 12
  },
  "affected": {
    "backend": {
      "command": "uv run pytest -q {tests}",
      "always": [],
      "map": [],
      "all": [
        "tests"
      ],
      "whole_when": []
    },
    "frontend": [
      {
        "package": "frontend",
        "related": "... {files}",
        "all": "...",
        "whole_when": [],
        "shared": []
      }
    ]
  },
  "stages": {
    "static": [
      "<cmd>"
    ],
    "backend": [
      "<cmd>"
    ],
    "frontend": [
      "<cmd>"
    ],
    "playwright": {
      "critical": [
        "frontend/e2e/<spec>.spec.ts"
      ],
      "surface_map": "docs/smoke/surface-map.yml",
      "run": "<cmd with {specs}>",
      "shards": 1
    },
    "qa": {
      "boot": "<cmd that boots the app stack and stays in the foreground>",
      "ready_url": "http://localhost:{frontend_port}",
      "ready_marker": "STACK READY",
      "app_url": "http://localhost:{frontend_port}",
      "api_url": "http://localhost:{backend_port}",
      "surfaces": [
        {
          "name": "mail catcher",
          "url": "http://localhost:8025",
          "notes": "..."
        }
      ],
      "secrets_env_file": "/abs/path/.env",
      "secrets_keys": [
        "MODEL_API_KEY"
      ],
      "accounts": [
        {
          "role": "admin",
          "name": "...",
          "email": "...",
          "password": "..."
        }
      ],
      "time_limit_minutes": 40,
      "max_turns": 250,
      "max_cost_usd": 15,
      "notes_file": ".claude/qa-notes.md"
    }
  },
  "probe": {
    "dir": "tests/qg_probes/",
    "max_p0": 5,
    "max_cost_usd": 3,
    "time_limit_minutes": 40
  },
  "mutants": {
    "max": 12,
    "time_limit_minutes": 20
  },
  "lite": {
    "command": "uv run pytest -q {tests}",
    "tests": [
      "tests/unit/**"
    ]
  },
  "audit": {
    "lenses": [
      "security"
    ],
    "time_limit_minutes": 240,
    "simplify": {
      "paths": [
        "src/",
        "frontend/src/"
      ],
      "time_limit_minutes": 25,
      "max_turns": 150,
      "max_cost_usd": 10
    }
  },
  "rules": {
    "profile": "python-layered",
    "layers": {
      "components": [
        "app/api/**"
      ],
      "managers": [
        "app/managers/**"
      ],
      "services": [
        "app/services/**"
      ],
      "repositories": [
        "app/repositories/**"
      ]
    },
    "tests": [
      "tests/**"
    ],
    "markdown_allow": [
      "docs/**"
    ],
    "disable": [],
    "enforce": true
  },
  "verify": {
    "batch_only": true
  },
  "teardown": [
    "<cmd>"
  ],
  "services": [
    "vector-store.service"
  ],
  "containers": {
    "qdrant": {
      "image": "qdrant/qdrant:v1.12.4",
      "port_env": [
        "QDRANT__SERVICE__HTTP_PORT"
      ],
      "extra_ports": {
        "grpc": [
          "QDRANT__SERVICE__GRPC_PORT"
        ]
      },
      "env": {
        "QDRANT__SERVICE__HOST": "127.0.0.1"
      },
      "data": "/qdrant/storage",
      "ready": "/readyz",
      "memory": "1g",
      "cpus": 2
    }
  },
  "deploy": {
    "prod": {
      "stages": [
        "static",
        "backend",
        "frontend",
        "playwright",
        "qa"
      ],
      "max_p0": 0
    },
    "staging": {
      "stages": [
        "static",
        "backend",
        "frontend",
        "playwright"
      ]
    }
  }
}
```

- `resources.cpu_quota`: the executor
- `resources.lanes`: setup, static, tests, qa_stack, qa_agent
- `typical_minutes`: the estimate when there is no history
- `stages.playwright.shards`: optional: N > 1 runs the specs as N shards at once
- `stages.qa.ready_marker`: optional: the stack log must also print this
- `stages.qa.surfaces`: optional extra pages
- `stages.qa.routes`: optional: a repo-relative route table (a JSON file, whose `/…` string values are
  listed once each, or a text file, listed as it is) put in the charter's Where section
- `stages.battery`: optional: the LLM battery, on a stack booted with `stages.qa`'s `boot` in the tests lane (needs
  `stages.qa`)
- `stages.battery.paths`: the agent's path globs: a change that touches none passes the stage unrun; a run with no
  base and no branch diff runs it
- `stages.battery.run`: the command that runs the whole battery
- `stages.battery.rerun`: the command that runs only the scenarios `{scenarios}` names
- `stages.battery.reruns`: optional: how many more times a scenario that did not pass runs (default 3)
- `stages.battery.gate`: optional: run after the reruns with `{labels}` the file
  `.qg-battery-labels.json` in the checkout, `{"protected_tip": bool, "scenarios": {id: {label,
  reason}}}` (label `passed`, `always fails`, `flaky k/N` or `infra`); its exit code is the stage's
  verdict and each stdout line a failure. qg keeps no baseline; the project's gate does. A gate may print a line
  `known: id1,id2` (the scenario ids its baseline holds; never a failure line): when it exits 0 but more than half of
  the scenarios `always fail` or did not run and none of those ids is among the known ones, the stage fails saying the
  gate knew none of the failing ids (a renamed baseline judges nothing). A gate that prints no `known:` line is not
  second-guessed
- `stages.battery.result`: the JSON object the battery writes, scenario id -> `{status: PASS|FAIL|INFRA, reason}`;
  a scenario may add `started` and `ended` (ISO times) and `conversations` (ids its log lines carry). The reason's
  `check@turn` items, and those times and ids (else the `(<N>s` duration of a battery.log line naming the
  scenario), give the report's "What fails and why" section: per failing scenario or test the check and turn, the
  error lines of its own log window, the commits since its last pass that touch its paths with the
  `releases/rc-vNNN.md` rows naming them on a `rc/vNNN` branch, and caveats (no recorded pass, already failing on
  the deployed sha). It is built once when the run ends (`failures.json`, and `failing` in report.json)
- `stages.battery.scenarios`: optional: a map of path glob to the scenario ids `rerun` takes. A release (and its
  retests) never runs the whole battery: it runs only the ids the globs map to the change, through `rerun`; with no
  map, or nothing mapped, the stage passes as `skipped: ...` and never makes a release NOT READY. A plain
  `qg verify` runs the whole battery when the change touches `stages.battery.paths` (on the open RC's branch only the
  mapped and pending scenarios, see the chain of runs), and the nightly run always runs the whole battery. Other
  scenarios run on demand with `qg battery`
- `probe`: optional: the P0 probe and flip (needs affected.backend)
- `probe.dir`: where the probe agent writes test_qg_<finding>.py
- `probe.max_cost_usd`: per P0 and agent (probe, flip), across its attempts
- `probe.time_limit_minutes`: the whole probe pass of a run
- `mutants`: optional: the mutant hunt after a passing backend stage (needs affected.backend)
- `mutants.max`: mutants per run, one changed line at a time across the changed files
- `mutants.time_limit_minutes`: added to the deadline of a run with the backend stage
- `lite`: optional: the tests `qg lite` runs (needs affected.backend or lite.test_files)
- `lite.command`: runs the selected tests that need no database
- `lite.tests`: globs of the tests that need no database (default: every selected test)
- `lite.test_files`: for a repository with no `affected.backend`, the globs of its test files; lite runs the ones the
  commit changes and nothing else (a `*` does not cross a directory: `tests/*.rs` leaves `tests/support/mod.rs` out)
- `lite.each`: with `lite.test_files`, what `{tests}` holds for each test file, from its `{path}` and `{stem}` (for
  cargo: `--test {stem}`); default: the path
- `audit`: optional: the nightly audit's lenses
- `audit.docs`: optional: the repository documents (paths or globs, a directory standing for every file under it)
  every agent of the night follows; each must match a file at the audited commit or the audit fails (default: the
  root `CLAUDE.md`)
- `audit.simplify`: optional: the limits of the audit's `/simplify` agent and the directories it may edit
- `rules`: optional: architecture rules in the static stage
- `twins`: optional: per service, `{"twin": [globs], "code": [globs]}`, fnmatch globs of the service's twin and of
  the code that uses it. `qg review` gives a branch whose diff against `rc/vNNN` touches both sides of one service
  a twin finding no one dismisses ("cambia el twin de <svc> en su propio item"): a test against a twin changed in
  the same branch proves nothing about the real service
- `verify.batch_only`: optional: the repository verifies only joint batches. `qg verify` (`--release` too) refuses a
  ref that is not the tip of the protected branch (run `qg lite` on the branch and merge it; in a release repo
  with an RC open the refusal names its `rc/vNNN` as the branch to merge into), and refuses to queue
  while another verify run of the repository (any branch, a release or phase run included, never a nightly) is
  queued or running, naming it. A `--release` request in that case is not refused: it is stored (its phases, the
  text of each phase plan, `--env`, and `--label` or the current directory as requester) as a ticket `tk-...`
  and prints what it waits behind and the phases pending from all requesters. Requests coalesce: the pending
  release is the union of the phases (a phase asked twice keeps the latest plan), all with one `--env`. When
  every run of the repository has ended, the runner starts ONE release for the whole pending set on the tip of
  the protected branch at that moment. `qg wait tk-...` then follows that release run, `qg report tk-...`
  resolves to it, `qg status` lists the pending releases, and `qg cancel tk-...` withdraws only that
  requester's phases. The pending requests live in the state root (`pending-releases.json`) and survive a
  runner restart. `qg retest` and `qg resume` are refused while a run is in flight, a release's too (they never
  wait as a ticket), and on a branch `qg verify` refuses; `qg lite` and `qg check` are unaffected
- `verify.release_branches`: optional, with `verify.batch_only`: a list of fnmatch globs of local branches (such as
  `["rc/*"]`) whose tip is accepted like the protected branch's tip; a release request on one is ticketed apart
  from master's and starts on that branch's tip at that moment. A non-empty list also turns on the
  release-candidate model and gates (a repository without it is unaffected):
  - The RC branch is cut at open: `qg rc new` (and the next RC `qg rc close` opens) cuts `rc/vNNN`, every item
    merges into it, qg rc writes commit there, and the batch verify, launch and QA run on its tip. The default
    branch only fast-forwards to the READY sha of a release run (`git merge --ff-only <READY sha>`). The release
    skill holds the procedure.
  - QA only on an rc tip: `qg verify --release` and a phase close (`--prd --phase` without `--no-qa`) are refused
    unless the ref is the tip of a matching branch; the refusal says to create an rc branch or ask the release
    manager for one. A release ticket for the protected branch is refused when queued (`--release` while a run is
    in flight) and fails when the runner would start it. `--no-qa` batch runs and nightlies stay allowed.
  - Prod only from an RC: `qg check --env prod` passes only on a release run of a matching branch for the tree, or
    on the clean merge of such a run's tip with a moved protected branch; a READY run of plain master no longer
    satisfies prod. Other envs are unchanged.
  - Forced prod deploys only by order: `qg check --env prod --unverified REASON` also needs
    `--order "<the operator's words>"`; both go to `overrides.log` and to the deploy history (`qg escapes` lists
    each forced deploy with its order), and qg prints that the commit must join the current RC. Without
    `--order` it is refused. It goes down as a `hotfix` when the commit has a green `qg lite` in which a test ran and
    a clean `qg review`, both measured from a commit held by the last deploy to prod that was not `unverified`;
    else as `unverified`, with what is missing printed and recorded. Missing evidence never stops a deploy the
    operator ordered; a review record of that commit whose signature does not match does.
  - Every refusal of these gates is appended to `gate.log` in the state root (JSON lines: time, repo, command,
    ref, reason); `qg ui` shows the last 7 days under "Gate refusals" and a banner line when one occurred in
    the last 24 h
- `verify.phase_branches`: optional: regexes with a `(?P<prd>...)` group, searched in the upper-cased subject of
  each commit, that name a PRD by the project's branch convention (such as
  `["(?<![A-Z0-9])FIX\\d+-(?P<prd>[A-Z][A-Z0-9]*)(?![A-Z0-9])"]` for `FIX2-F01`); a match attributes the commit
  to every phase cycle of that PRD when a release decides whether a phase's earlier QA still stands. Without
  it a commit is attributed by a ticket tag (`ABC-12·P1`), a `PRD-P1` or `PRD:P1` tag of a known phase, or a
  finding id; a commit attributed to none counts for every phase. Files under `releases/`, files the
  protected ref's `.qgignore` matches, and tests, specs, task notes, docs and tooling (a path in a `tests`,
  `__tests__`, `e2e`, `docs`, `tasks`, `.claude`, `.qg` or `.github` directory, or named `*.test.*`, `*.spec.*`,
  `test_*`, `*_test.*` or `*.snap`) never count; a markdown file elsewhere does
- `verify.deploy_command`: optional, with `verify.release_branches`: the script that deploys the project, as a
  name or path (such as `scripts/deploy.sh`). qg itself never runs it; the `qg` Claude Code plugin's guard reads
  it from the protected ref's `.qg/verify.json` and lets only the release manager session run a script with that
  file name, whatever wraps it (`env`, `timeout`, `bash`, ...). Without it no script counts as the deploy
- `verify.prod_env`: optional: the production environment file, relative to the repository (such as `.env.vps`,
  kept out of git). `qg rc close --deployed SHA --env prod` refuses while a key the RC adds is not in it (a blank
  `KEY=` line records a setting prod runs without on purpose), and `qg rc next` names those keys before the
  deploy. Only key names are read out, never values
- `verify.real_services`: optional: `{"<service>": {"env": ["VAR", ...]}}`, the sandbox credentials the QA stack
  walks a plan row marked `real: <service>` with. `qg rc review` and `qg rc launch` refuse a real row whose service
  has no entry, or whose variables are not in `stages.qa.secrets_keys` or are empty in `stages.qa.secrets_env_file`.
  The charter tells QA to walk those rows against the real service and record each as a `real:<row id>` flow; a
  real row not recorded walked, or walked while the runner served director calls to that service's twin, is a P1
- `services`: optional: systemd user units the app stacks need
- `containers`: optional: throwaway containers per lane, started empty like Postgres
- `containers.qdrant`: on the host network: the image is told its ports and bind address by env
- `containers.<name>.probe`: optional: what the battery's dependency probe does to the container, one mapping or a
  list of steps: an HTTP request `{path, method (GET), body (a JSON object or list), status (200)}` on its port, or
  `{command}`
  run with `docker exec <container> sh -c`. Default by image: Qdrant deletes, creates and upserts one point into a
  throwaway collection `qg_probe`; any other image is not probed
- `containers.qdrant.port_env`: set to the lane's port, {qdrant_port}
- `containers.qdrant.extra_ports`: each its own port, {qdrant_grpc_port}

**Any language:** `deps` and `postgres` are optional, so a project that is not Python needs only its own commands:
`deps.setup` lists commands run in the checkout during setup, in order, after the Python and node installs (for
example `cargo fetch --locked`); they are not cached by qg. Without `deps.python_sync` no `uv.lock` is needed and no
Python environment is built. Without `postgres` no database container starts, the `{db}`, `{pg_port}`,
`{pg_url_async}` and `{pg_url_sync}` placeholders do not exist and a command that uses one is refused. The programs
the commands run must be on the PATH of `qg-runner.service`.

**Required:** `version` (must be 1), `stages`, `deploy` (at least
one of `prod`, `staging`) and `deploy.<env>.stages` (at least one stage, none twice). When present,
`stages.playwright` needs `run` (containing `{specs}`) and `stages.qa` needs `boot`, `ready_url`, `app_url` and
`api_url`. `postgres`, when present, needs `image` and `db`. `deps.node_install` is required when `node_packages` is not empty. In `qa.accounts`, `role`, `email` and
`password` are required and `name` is optional; in `qa.surfaces`, `name` and `url`. `secrets_keys` needs
`secrets_env_file`. Each `containers.<name>` needs `image` and `port_env`, the environment variables the image reads its
listening port from (at least one); the name is lowercase letters, digits and `_`, starting with a letter, and not
`pg`, `backend`, `frontend`, `qapg` or `pg<N>`. `extra_ports` maps a port name (same characters) to the variables of
one more port the image listens on; `env` maps variable names to fixed values, such as the bind address. No variable
is set twice, and no `<name>_<extra port>` may equal another container's name. A `port` key is refused: the containers
run on the host network, so there is no container port to publish.
`affected.backend` needs `command` and `all`; each `affected.frontend` entry needs `package`,
`related` and `all`. `probe` and `mutants` need `affected.backend`; `probe` needs `dir`, a relative directory ending
in `/`. `lite` needs `command` (containing `{tests}`) and either `affected.backend` or `lite.test_files`, never both:
`test_files` and `each` are refused when `affected.backend` exists; `lite.each` must contain `{path}` or `{stem}`.
Every stage a deploy policy lists must be configured under `stages`; `audit` is never a policy stage. A stage list may be empty (the stage passes with `no commands`).
`stages.battery` needs `stages.qa`, `paths` (at least one glob), `run`, `rerun` (containing `{scenarios}`) and
`result` (a path inside the checkout); its `gate` must contain `{labels}` and each `scenarios` glob lists at least one
id. `audit.docs` lists at least one path or glob inside the repository. `rules` needs `profile` and `layers`
(`{}` only for a profile without layers).

**Defaults:**

- `resources`: executor 100% and 1G; lanes `setup` 1600% / 8G, `static` 200% / 2G, `tests` 1000% / 11G, `qa_stack`
  500% / 5G, `qa_agent` 200% / 2G. A `memory_max` is a systemd size (`4G`) or `infinity`.
- `timeouts_minutes`: audit 30 (plus `audit.time_limit_minutes` when `audit` is set), static 5, backend 15, frontend 8, playwright 15, battery 20, qa 30, setup 30 (per sandbox
  step), teardown 5 (per teardown command).
- `typical_minutes`: setup 3, static 3, backend 6, frontend 3, playwright 6, battery 10, qa 12.
- `stages.battery`: `reruns` 3, no `gate`, no `scenarios`.
- `stages.qa`: `time_limit_minutes` 15, `max_turns` 150, `max_cost_usd` 15 (a number > 0).
- `audit.simplify`: `time_limit_minutes` 25, `max_turns` 150, `max_cost_usd` 10, `paths` the app source
  directories `src/` and `frontend*/src/` listed in `DEFAULT_SIMPLIFY_PATHS` of `qg/config.py`.
- `probe`: `max_p0` 5, `max_cost_usd` 3, `time_limit_minutes` 40. `mutants`: `max` 12, `time_limit_minutes` 20.
  `audit`: `lenses [security]` (any of `security`, `architecture`, `api`, `concurrency`, `performance`,
  `practices`), `time_limit_minutes` 240.
- `deploy.<env>.max_p0` 0, `p1_acknowledged` false (read, gates nothing on its own). `playwright.critical`,
  `teardown`, `services`, `containers` empty. `rules.enforce` true. `verify.batch_only` false.
- `containers.<name>`: `memory` 1g (a docker size), `cpus` 2, no `extra_ports`, no `env`, no `data` tmpfs, no
  `ready` path.

#### Placeholders and environment

Every command runs with `bash -c` in the worktree, a failing pipe stage failing it. It may use these placeholders;
a `{name}` is replaced unless a `$` precedes it, so `${X}` and other braces (`{a,b}`) are untouched:

- `{run_id}` `{src}` `{run_dir}` `{backend_port}` `{frontend_port}` `{pg_port}` `{db}`;
- `{pg_url_async}` (`postgresql+asyncpg://postgres:postgres@127.0.0.1:{pg_port}/{db}`) and `{pg_url_sync}`
  (`postgresql://postgres:postgres@127.0.0.1:{pg_port}/{db}`);
- `{<name>_port}` and `{<name>_url}` (`http://127.0.0.1:{<name>_port}`) for each of `containers`, the lane's own,
  and `{<name>_<extra>_port}` / `{<name>_<extra>_url}` for each of its `extra_ports`;
- `{specs}` in `playwright.run`: the selected specs, space-separated and shell-quoted;
- `{shard}`, `{shards}`, `{shard_dir}` in a sharded `playwright.run`;
- `{pkg}` in `deps.node_install`: the absolute path of a temporary copy of the package directory, holding
  `package.json`, `yarn.lock` and any `.yarnrc*`; the command itself runs in the worktree root;
- `{tests}` in `affected.backend.command` and `lite.command`, `{files}` in `affected.frontend[].related`.
- `{scenarios}` in `stages.battery.rerun`: the scenario ids to run; `{labels}` in `stages.battery.gate`: the labels
  file `.qg-battery-labels.json`.

The environment of every command is an allowlist of the runner's (`PATH` `HOME` `USER` `LOGNAME` `LANG` `LC_*` `TERM`
`TMPDIR` `XDG_RUNTIME_DIR` `XDG_CACHE_HOME` `XDG_DATA_HOME` `XDG_CONFIG_HOME` `NVM_DIR` `UV_CACHE_DIR`
`UV_PYTHON_INSTALL_DIR` `YARN_CACHE_FOLDER` `PLAYWRIGHT_BROWSERS_PATH` `DOCKER_*`), so `DATABASE_URL`, service URLs
and model keys are never inherited. Added: `UV_PROJECT_ENVIRONMENT` (the cached venv), `UV_FROZEN=1`,
`PYTHONUNBUFFERED=1` and the placeholders as variables: `QG_RUN_ID` `QG_SRC` `QG_RUN_DIR` `QG_BACKEND_PORT`
`QG_FRONTEND_PORT` `QG_PG_PORT` `QG_DB` `QG_PG_URL_ASYNC` `QG_PG_URL_SYNC`, and `QG_<NAME>_PORT` `QG_<NAME>_URL` per
container.

### Stages

| Stage | What |
|---|---|
| setup | the given worktree in place (or a detached worktree of the sha), Python and node dependency caches, ports, Postgres |
| S0 audit | **every nightly, optional in `qg verify` (`--audit`), not part of the gate**: the `audit:` lenses (see [Nightly audit](#nightly-audit)), then headless `/simplify` over `base..sha`; its fixes become one commit on `refs/heads/qg/simplified/<run-id>` and every later stage verifies that commit (see [The audit's simplify agent](#the-audits-simplify-agent)) |
| S1 static | commands from `stages.static`, then the rules ratchet when `rules:` is set |
| S2 backend | commands from `stages.backend` (alembic and the `-m pg` tests are just commands) plus the affected tests of `affected.backend`, then the mutant hunt |
| S3 frontend | commands from `stages.frontend` plus `vitest related` per changed package from `affected.frontend` |
| S4 playwright | critical specs plus the specs the surface map ties to the files the feature touched |
| battery | `stages.battery`: boots the stack with the qa `boot` in the tests lane and runs the LLM battery when the change touches `stages.battery.paths` (a release only the mapped scenarios, a nightly the whole battery), then reruns what did not pass and labels it |
| S5 qa | headless Claude Code QA agent with a Playwright MCP browser, then the P0 probe and verifier (see [S5, the manual QA pass](#s5-the-manual-qa-pass)) |

What a run executes is what `deploy.<env>.stages` lists; `audit` runs only with `--audit` or in a nightly, and `qa` only at a
phase close or release. Because the stages run in lanes, a normal deploy verification takes about 15 minutes of wall
clock; the QA pass is the real gate.

**The chain of runs.** A plain `qg verify` on the open RC's `rc/vNNN` (the batch verify) links to the newest passed or
failed run of that branch whose commit is an ancestor of its own, and prints `chain after run <id> @ <sha>: runs only
what is pending`; nightly, battery, phase and release runs, `--force`, `--stress`, `qg retest` and `qg resume` do not
chain. Static, the audit and QA run as usual; backend, frontend, Playwright and the battery run only what changed
since the link plus what it failed or marked flaky or infra, and carry its other passes, each with the run that
executed it (see [Stage reuse](#stage-reuse) for when a stage runs its full selection instead).

#### Lanes

After setup the static and tests lanes start together, each in its own systemd scope; the QA lane starts when the
tests lane has ended, so a run never holds the Playwright stack and the QA stack, two app stacks and two browsers, at
once:

```
setup -> static                                                                              (lane static: S1)
      -> backend -> frontend -> playwright -> battery -> QA Postgres -> stack boot -> agent   (lane tests: S2, S3, S4, battery, then lane qa: S5)
```

The QA lane has its own ports and its own Postgres container (`qg-<id>-qapg`), so its stack never shares a database
with the tests. A failed stage never stops another lane or another stage of its lane. The audit runs alone before
the lanes; when it fails in a `qg verify --audit`, every other stage is skipped (`not run: audit failed`). In a
nightly an audit that fails, or raises before or while its agent runs, never stops the battery: the stage ends failed
with its reason (skipped, deferred to the next night, when no Claude account could run it) and the lanes run. A
sandbox that cannot be put back on the verified commit afterwards still ends the run, so no lane runs on it.

#### Cgroups

Commands run as `systemd-run --user --scope -p CPUQuota -p MemoryMax -p MemorySwapMax=0` per lane
(`resources.lanes`). The defaults sum to 20 cores and 21 GB while the lanes run (executor 100% / 1G, static 200% / 2G,
tests 1000% / 11G, qa_stack 500% / 5G, qa_agent 200% / 2G); setup, before the lanes, has 1600% / 8G. Docker Postgres
containers are capped at 1 GB and 2 cores each outside those scopes, each of `containers` at its `memory` and `cpus`
(its `data` tmpfs counts against its `memory`). `qg cancel` and the janitor stop `qg-<id>.scope`
and `qg-<id>-*.scope`. A command killed by the OOM killer fails its stage with "out of memory in lane <lane>".
Every stage's commands but Playwright's, and the setup installs, run under `choom -n 500` (or the runner's own
`oom_score_adj` when higher), so under memory pressure the kernel and earlyoom pick them before the Playwright
browser and the dev server its `webServer` starts, which keep the score they inherit. With earlyoom, keep `node` out
of `--prefer`: its regex matches the process name, and the dev server is a `node` like any other.

#### How command stages behave

- Commands of a stage run in order. The first non-zero exit fails the stage and skips that stage's remaining
  commands; a stage timeout kills the command's process group. Output goes to `runs/<id>/logs/<stage>.log`.
  Background processes a command leaves behind are not killed until the run ends.
- Summaries are read from the output: pytest's final line, vitest's `Tests` line, Playwright's `N passed` and
  `N failed` lines, plus the first 30 `FAILED` lines (and `ERROR`, vitest `FAIL`, Playwright failures). pytest
  commands containing `-m pg` count as the Postgres suite on the cycle page.
- Dependencies: the Python environment is `cache/venvs/<sha256(uv.lock)[:16]>`, synced once per key under a file
  lock; each node package's `node_modules` is installed once per `yarn.lock` hash in a temporary copy and then
  hard-linked into the worktree. The cached node files are made read-only (`chmod a-w`), so a run cannot mutate the
  shared cache. Installs use the config ref's commands only.
- Postgres is `docker run -d --name qg-<id>-pg --network host --tmpfs /var/lib/postgresql/data <image> postgres -c
  port=<port> -c listen_addresses=127.0.0.1` on a free port of 21000-21999, and the run waits for `pg_isready -p
  <port>`. Every qg container runs on the host network: no veth is created and docker0 never changes, so starting
  one does not make a browser of another run abort its requests with `net::ERR_NETWORK_CHANGED`. The container's `postgres` user is a superuser (`POSTGRES_PASSWORD=postgres`), so
  `CREATEDB` and `DROP DATABASE` work: a stack may drop and recreate the database `postgres.db`.
- `battery dependency probe`: before the battery and again after an attempt that passed nothing, left no result or
  lost over half of the scenarios it was asked, qg uses each dependency of the stack for real: each `services` unit is
  active, Postgres answers `SELECT 1` through psql in its container, each container passes its `probe`. A failing
  dependency ends the stage as an infrastructure `error` naming it with the probe's response (the run is queued again
  once like any stack failure) and no scenario is labelled from that attempt. When every failing dependency is a
  container qg restarts it, boots the stack again and runs the stage once more. Whenever the stage does not pass,
  `docker logs --tail 400` of every stack container is in the run's `logs/` as `<container>.docker.log`
  (`<container>-before-restart.docker.log` for the failure that caused a restart). With healthy probes the labels and
  the gate stand
- `containers`: every lane (tests, QA, each extra Playwright shard) starts its own copy of each, empty, right after its
  Postgres: `docker run -d --name qg-<id>-<name>` (`qg-<id>-qa-<name>`, `qg-<id>-<name>-<shard>`) with
  `--network host`, `--tmpfs <data>`, `--memory`, `--cpus`, `--ulimit nofile=65536:65536`, `-e <port_env var>=<port>`
  for its own free port of 21000-21999, `-e` likewise for each of `extra_ports` on a port of its own, and `-e` for each of `env`. The lane
  waits up to 60 s for HTTP 200 at `ready` on 127.0.0.1:<port>, or without `ready` for the port to accept a
  connection; otherwise setup fails with the container's last log lines. Once ready, setup fails when any of the
  container's ports listens beyond loopback (per `ss -ltn`): set the image's bind address to 127.0.0.1 in `env`. The tests seed what they need; the container is removed with the others at teardown.
- `teardown` commands run last, in the worktree with the placeholders and the environment above, after the stacks
  stopped and **before the Postgres container is removed**, so a command can still read the run's database (for
  example to drop the run's vector-store collections). Their output is `logs/teardown.log`. A failing or timed-out
  teardown command is logged and never fails the run.
- `services`: see [Declare shared services](#6-declare-shared-services).

#### Affected tests

`affected` (read from the config ref) maps the changed paths (the union of `base..sha` and the change against the
base branch; in a chained run the paths changed since its link plus the files of its pending tests) to tests:

- `affected.backend.map` is a list of `{paths: [globs], tests: [pytest paths]}`.
- The `always` list (the core: tenant isolation, billing, auth and permissions, webhook signatures) runs whatever
  changed.
- Every changed test module under top-level `tests/` or under a path of `all` runs.
- A path in `whole_when` (fixtures, root conftest, lockfile) selects `all`.
- A changed path that maps to nothing is named in the stage summary.
- `command` must contain `{tests}`. The Postgres `-m pg` lane stays in `stages.backend`.
- `affected.frontend` lists packages with `related` (`{files}`: vitest's module graph, the tests that import a
  changed file) and `all` (the whole suite, used when a `whole_when` path of the package or a `shared` path
  changed). A package with no change runs nothing.

The selected tests are part of the stage fingerprint, so `resume` reuses a pass only for the same selection.

#### Playwright

S4 runs the `critical` specs, every spec the change edits, plus the `specs` of every surface-map entry whose `paths`
globs (`fnmatch`) match a changed file (`base..sha` and `git diff --name-only <merge-base(sha, base branch)>..<sha>`;
the base branch is the branch `origin/HEAD` points to, local then origin's, else the first of `master`,
`origin/master`, `main`, `origin/main`). A chained run leaves out the critical specs the change does not touch and
carries their passes. Specs that do not exist in the commit are dropped, the rest are
deduplicated. The surface map is a YAML list of `{paths, flows, specs}`; every listed spec is handed to
`playwright.run`, so keep non-Playwright files out of `specs`. With no spec at all the stage is skipped with
`no specs`, which is not a pass. **S4 boots its own stack**: the repository's Playwright `webServer` does it inside
`playwright.run`, on the run's ports and Postgres. Two runs never run their Playwright stage together: a stage takes
`playwright.lock` first.

**Shards.** `stages.playwright.shards: N` (default 1) runs the selected specs as at most N shards at once, dealt
round-robin. Shard 0 keeps the tests lane's ports and Postgres. Every other shard has its own backend, frontend and
Postgres ports, its own container (`qg-<id>-pg<k>`) and its own `TMPDIR` (`<run>/shards/<k>/tmp`), and runs `run`
with its own `{backend_port}`, `{frontend_port}`, `{pg_url_*}`, plus `{shard}`, `{shards}` and `{shard_dir}` (a
scratch directory: point Playwright's `--output` there, or the shards wipe each other's `test-results`). The tests
lane's cpu and memory limits are divided among the shards, so raise `resources.lanes.tests` when sharding. Each shard
logs to `playwright-shard<k>.log`, joined into `playwright.log`. The stage fails when any shard fails; its failures
are the union, its commands every shard's, its specs the whole selection.

#### Release gate

`qg verify --release --repo <candidate> --phases F01:P1,F02:P1,... --plan-dir <dir> [--ref] [--env] [--base]` queues
one release:

- one release run (mode `release`, in the cycle `RELEASE-<sha12>`) with the stages of `deploy.<env>.stages` but QA
  (static, backend, frontend, Playwright and the battery's mapped scenarios when listed);
- one QA-only run per phase (mode `phase`, the plan being `<dir>/F01-P1.md`), each an attempt of its own phase cycle
  with its own QA, ACs and findings. The runner never starts one: the release run walks them all in one pass.
  After its tests lane it boots the QA stack once on its own sandbox and walks each phase's
  QA on it, one phase after another, each pass recorded on its phase run (charter, agent, evidence, findings,
  `qa.json`, the slice of the stack log written while it walked as its `logs/qa-stack.log`) and the phase run
  finalized as soon as its pass ends. A phase whose QA on an earlier commit still stands is closed with it and not
  walked. The release's deadline grows by the QA lane (its setup, one boot, each pass) before the boot. A stack that
  dies fails the phase it walked, and the release ends every phase run it left unwalked with that failure. When the
  release run finishes, its shared stages are copied onto every phase run as `reused from <release run>`.

There is **one verdict**: the release run's, judged on its stages plus the QA of every phase and every finding of the
tree. A phase run is never accepted by `qg check` on its own, and the recorded deploy of the release closes every phase cycle.
A failing Playwright test belongs to the phase whose tag its scenario carries: an AC tag `@F01-P1-AC03` names its
phase, a PRD tag `@F01-D10` names the PRD's one phase in the release. The release report says "1 test failed, owned
by F01·P1" and lists each failing test with its owner (`unowned` for none); the other phases' pages say "blocked
by F01·P1" instead of repeating the failure.

**Battery scenarios carry AC tags too.** A criterion only an LLM battery can turn red (a prompt rule; the e2e runs
use a mock LLM) is tagged in the scenario's own `tags` field: `Scenario(id="refund-02", tags=["refunds",
"@F01-P1-AC03"], ...)`. qg lists the ids the config ref's `stages.battery` names (the comma list `run`
holds where `rerun` holds `{scenarios}`, and every id of `scenarios`) and, at the commit, in each file that holds an
AC tag and is no feature or spec file, gives a listed id the `@` tags of the first `tags=[...]` (or `tags: [...]`)
after its `id` field (`id="refund-02"`, `id: "refund-02"`) and before the next listed id's. A comment, or the id
mentioned anywhere but its `id` field, carries nothing, an id no file holds carries nothing,
and no verify.json key is added. Such a scenario covers its criteria on the cycle page, judged by the battery
stage's outcome for its id: `passed`
is ok, `always fails` failed, flaky or infra no result, absent not run. It owns no Playwright failure.

**Flake hunt.** When the Playwright stage of any run but a `--stress` one fails, only the failed tests are run again 3 times with
the stage's own `run` command (one `file::test` node id for pytest lines, `file:line` for Playwright lines; each
rerun capped at 10 minutes, and the deadline of a run that is no release grows by 30). A failed test of a serial file (`test.describe.serial`,
or `test.describe.configure({ mode: 'serial' })`) depends on the tests before it and cannot pass alone, so its whole
file runs again instead, under the spec path the stage gave it, and the test is still judged by whether its own
`file:line` failed again. Playwright prints that file relative to its own working directory, which the `run` command
may move (`yarn --cwd frontend`), so it is matched to the one stage spec ending with it; with none or several, or a
file qg cannot read, the test runs alone. Each failed test is labelled `always fails` (failed
in all 3) or `flaky N/3`; the labels show beside the test and its owner and as a tally in the verdict line.
When every failed test is `flaky 0/3` (it failed once and passed all its reruns) the stage passes and the
report lists the tests under "Warnings" as intermittent, to be fixed; any other label keeps the stage failed. The
reruns use the run's own ports and database, not the stack of the first pass (a repo whose run command boots the
stack boots it again).

#### Stress pass

`qg verify --stress N` (any verification, 1 to 20) runs the whole Playwright stage N times on the same tree, never
reusing an earlier pass, and reports every test that failed at least once, labelled `always fails` (failed in all
N) or `flaky k/N`. The stage still fails when any pass failed, and the run's deadline grows by (N-1)
Playwright timeouts. A run with `--stress` skips the flake hunt.

#### QA only at phase close or release

`qg verify` runs the QA stage only when given both `--prd` and `--phase`, and `qg verify --release` runs one QA pass
per phase. A verification without them is queued without QA and joins the cycle of its `--feature` (opening it when
there is none). Its verdict is judged on the stages it ran, so it ends READY when they pass: `report.md`, the
pushed line, `verdicts.log`, `qg wait` (exit 0), `qg status`, the UI and the cycle page all show it as
`READY (no QA)` (`label` in `report.json`), green like any READY, and its first warning says `QA not run: ...`.
A run that did not end passed or failed has no verdict on the code: the title of `report.md`, `label`, the pushed
line and `qg status` show its status instead (`error in qa`, `cancelled`), and the title of an `error` gives its cause.
`qg check` asks every run for the whole `deploy.<env>` policy, so a run without QA
never satisfies a deploy that lists `qa`. `qg retest` and `qg resume` keep the QA setting of the run they repeat;
`qg nightly` never runs QA. A plain verification of exactly the tree a phase QA of its cycle already passed carries
that QA over.

#### Findings: what the session does with them

P0 and P1 block (an open P0 the verifier did not refute, an open P1 the operator has not acknowledged): the session
fixes them and the next run of the cycle (`qg retest <run>`) re-verifies them. P2 and P3 never block and never need a
run: the session fixes them, commits, and closes each with `qg fixed <run> <finding> --commit <sha> --note <text>`.
A later QA pass of the cycle never re-checks an earlier P2 or P3: the charter lists them apart as known, and the
retest agent gets only the P0 and P1.

### The deployed record, the base and the plan

- A successful `qg check <sha> --env <env>` is the moment a deploy script proceeds. On OK it writes `deployed.json`:
  `{<canonical repo>: {<env>: {sha, tree, at}}}`. The production deploy of a ready RC is written by `qg rc close
  --deployed` instead, so a deploy that fails leaves no record and no closed cycle. `qg status --all` shows it; `qg deployed` sets it by hand.
- Every deploy is also appended to `deploys.jsonl`: repo, env, sha, tree, time, how it passed
  (`verified`, `hotfix`, `unverified`, `by hand`) and, for a verified one, its run and what that run left
  open (findings, acknowledged P1s, warnings), so the file alone tells what qg had said. A
  hotfix or unverified deploy never becomes the last-deploy record. The first read fills the file with
  the deploys known before it, marked `backfilled`: the cycles still closed (one deploy per
  repo, env and commit, a release with its phases, what their runs said read from each run's
  own files) and every last-deploy record. A deploy rolled back since is not known.
- `escapes.jsonl` keeps each `qg escape`. `qg escapes` counts a commit deployed twice once, and
  gives an escape to the oldest deploy of each env that holds the commit that brought it and not the fix; a deploy said `warned` for a
  warning or a P0/P1 left open (acknowledged), `minor` for only P2/P3, else `clean`.
- `qg verify --base <sha>`; absent, the base is that record for the repo and env. With a base and no `--plan`, qg
  writes `runs/<id>/plan.md` and records it as the run's plan: `git log --no-merges --format='%h %s' base..sha`,
  then the paths of `git diff --name-only base..sha` grouped by the `surface_map` entries (paths matching no entry
  under "other"). An explicit `--plan` wins but is still prefixed with the commit log. Staging may run with no base:
  the audit and the generated plan are skipped and the report says so. Production refuses (see `qg verify`).
- Without `--plan`, the generated plan opens with **Topics to walk**: the user-facing commits grouped, by a heuristic
  over the files each touches against the surface map (no model call), into at most 12 topics. Commits of type test,
  docs, style, chore, ci, build, reverts and commits that touch only tests, documents or tooling are left out. The
  section is first in the plan, so a truncated plan never loses it, and the charter tells the agent to walk those
  topics as its `plan:` flows.
- The QA budget follows the plan. With generated topics the agent gets 7 minutes per topic plus 7 for the retests,
  at least 14 and at most 70; its turn cap and the stage timeout grow in the same proportion
  (`qa.time_limit_minutes` and `max_turns` set the turns per minute). A plan without generated topics scales the
  limits by 1 + 0.5 per full 3000 characters, at most 1.9 times. The cost cap never grows. `qg verify` prints the
  estimate up front.

### Onboarding a repository

`qg init [--repo PATH] [--profile NAME] [--dry-run] [--no-baseline]` reads the git tree of the protected ref
(git objects only, so a bare clone works too) and detects:

- the Python project (`uv.lock` at the root, ruff in `pyproject.toml`);
- the node packages: every `package.json` directory with a `yarn.lock` (the others are listed as skipped: qg installs
  yarn packages only);
- the test directories and the unit-test directories (`unit`) inside them;
- the profile's layers: the profile's `detect:` mapping gives, per layer and for `tests`, the directory names that
  betray it (`python-layered`: components `api`, `routers`, `routes`, `endpoints`, `websockets`, `cli`; managers
  `managers`; services `services`; repositories `repositories`, `repos`, `dao`; tests `tests`, `test`). A directory
  counts only when it holds Python files, lies outside every test directory and inside no other match of the same
  layer; each becomes a `<dir>/**` glob. A layer with no match is left out and reported. Without `--profile` it
  takes `python-layered` when one of its layers is found, else `generic` (no layers, so none is reported missing and
  `rules:` is proposed all the same);
- the source files whose comments no lexer of qg reads (`.c`, `.java`, `.sh`, `.tf`, … : `UNREAD` in
  `qg/languages.py`), named with their counts in a `review` line;
- the top-level directories that hold source files (Python, TS/JS, Rust, Luau, Go) outside the test directories,
  `node_modules` and the `.qgignore` patterns below, and the source files at the root, which no directory names;
- which of `tasks/`, `docs/`, `*.md` and `.claude/` match a path of the tree.

It then proposes the configuration and prints it as a unified diff:

- **verify.json at the protected ref**: only the optional sections it lacks, appended to its text, which survives
  byte for byte. `rules:` with the detected layers and tests and `enforce: false`, so the first rollout is advisory.
  `lite:` when `affected.backend` exists: its command is `affected.backend.command` without the pytest-xdist options
  after its `pytest` word (`-n`, `--numprocesses`, `--dist`, with their values; a command with an unclosed quote or a
  `$(…)` or backtick substitution is copied as is), so the tests run in one process: for a small selection, workers
  each importing the application cost more than they save. Its `tests` are each unit-test directory and its `/**`
  glob (left out, and said so, when there is none). With both present it proposes nothing: already configured.
- **no verify.json**: a whole minimal file, prod and staging gating the static and backend stages. For a uv project
  (`uv.lock`): `uv sync --frozen`, `postgres:16-alpine` and a `<repo>_verify` database, ruff as the static stage when
  the project uses it, pytest on the test directories as the backend stage, and `rules:`. For cargo (`Cargo.toml`):
  `cargo fetch --locked` as `deps.setup`, `cargo fmt --all --check` and clippy as static, `CARGO_PROFILE_DEV_DEBUG=0 cargo test --workspace --locked` as backend (no debug info: with it every test binary of a large crate is gigabytes written to disk), every member of a workspace included.
  For go (`go.mod`): `go mod download`, `go vet ./...`, `go test ./...`. Plus the yarn packages. A tree with none of
  them gets empty stages and a `review` line asking for the project's own lint and test commands. Every whole file
  gets `audit.simplify.paths` set to the directories that hold the sources, named in a `review` line, since they
  bound what the simplify agent may edit and what the nightly audit reads (without it the default `src/` and
  `frontend*/src/` stays, and a repository whose code lies elsewhere is never audited); with a verify.json already
  there, a `review` line names the source directories no configured path covers, and another counts the source
  files at the root.
- **`.qgignore`**, when the protected ref has none: the patterns among `tasks/`, `docs/`, `*.md` and `.claude/` that
  match a path, one per line, written beside verify.json (`--dry-run` only prints them).

Every proposal is parsed with the verify.json schema and its rules resolved against the profile before it is shown;
the values to review (database name, commands, deploy policies, frontend stage, a lite command that uses a database
placeholder) are listed as `review` lines. Then it counts the proposed rules over the whole tree and stores the
snapshot (see *The burn-down*); `--no-baseline` skips it.

It writes `.qg/verify.json` into the working tree of `--repo` (`--dry-run` only prints), only when the file there is absent or equal
to the protected ref's; `qg init` never commits it (`qg setup` writes and commits init's files). It also owns the section `## Verification (qg)` of each agent-instructions file tracked at
the root (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.github/copilot-instructions.md`, `.cursorrules`,
`.windsurfrules`): it appends it to a file that does not name the verify file, and rewrites it where it exists, so a
change of the note reaches a repository by running `qg init` again. The note depends on the toolchains found: where one
test file compiles and links the whole project (Rust) and the static stage compiles it with that tool (`cargo clippy`,
`check` or `build`), it forbids running the tool by hand at all and names `qg lite`
and `qg verify --no-qa`; elsewhere it allows running by hand only the test files the session wrote. A file that names
the verify file outside that section is left alone. The qg skill (which command to use when, how to follow a run, what
each outcome asks of a coding agent) ships with the `qg` Claude Code plugin; init does not install it. It ends with the next steps: commit to the default branch (the protected ref's branch), restart the runner if it
predates the new keys, `qg lite`, `qg rules baseline`, `rules.enforce: true`.

### Architecture rules

A profile is data bundled with qg: `qg/profiles/<name>.json` names the layers of an architecture, the imports
forbidden between them, banned patterns per layer and two hygiene rules, each with an id and a message naming the
fix. `python-layered` describes a layered Python backend (components → managers → services → repositories):

- **Forbidden imports**: a component may not import a service or a repository; a service may not import a manager
  or a component; a repository may not import a service, manager or component.
- **Banned patterns**: `.model_dump()` and `.dict()` in managers and services; swallowed exceptions
  (`except Exception: pass`) and bare `except:` in every layer; `TestClient` in tests; SQLite URLs and imports
  outside tests.
- **Code quality**, outside tests unless a layer is named: `blocking-call-in-async` (`time.sleep`, `requests.*`,
  `httpx.Client` and its module calls, `subprocess.run`/`call`/`check_*`, `urllib.request.urlopen`,
  `socket.create_connection` inside an `async def`; a lambda, an argument of `asyncio.to_thread` or
  `run_in_executor`, and an `async def` that holds a nested `def` are left out); `discarded-task` (an
  `asyncio.create_task` or `ensure_future` whose result is neither assigned, returned, awaited, yielded nor passed
  on); `unawaited-coroutine` (`asyncio.sleep`, `gather`, `wait_for`, `wait` as a bare statement);
  `mutable-default-argument` (a `[...]`, `{...}`, `list()`, `dict()` or `set()` default); `broad-except` in
  services and repositories (`except Exception` or `BaseException` whose handler neither re-raises nor is a bare
  `pass`, which `swallowed-exception` counts); `global-statement` in managers, services and repositories;
  `components-query-database` (SQLAlchemy or SQLModel `select`, `insert`, `update`, `delete` or `text` in a
  component); `print-call` in every layer.
- **`new-comment`**: no new code comment in `.py`, `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.rs`, `.luau`,
  `.lua` and `.go` files. One-line
  docstrings, `# noqa`, `# type:`, `# pragma`, `# fmt:`, `# pyright:`, `# mypy:`, `# ruff:`, `# pylint:`, shebang and
  encoding lines are not comments here; a docstring of two or more lines is. In TS/JS, `//` and `/* */` count, but
  not text in strings, template literals, regex literals or JSX, tool pragmas (`eslint-disable`,
  `@ts-expect-error`, `@ts-ignore`, `prettier-ignore`, …), `/// <reference`, a shebang, or a one-line `/** … */`
  alone above a function, method, class or exported declaration. Rust, Luau/Lua and Go are read by one lexer driven
  by the table `qg/languages.py` (line and block comments, nesting `/* */` in Rust, long brackets `--[[ ]]` and
  `[==[ ]==]` in Lua, and the strings to skip: Rust raw strings and chars, not lifetimes; Lua long and backtick
  strings; Go raw strings and runes). Exempt: Go directives `//go:` and `//nolint`, and Luau `--!strict`, `--!nonstrict`,
  `--!nocheck` and `--!native`; `// SAFETY:` is a comment. Doc comments (Rust `///`, `//!`, `/** */`, `/*! */`; Luau `---`) follow the docstring rule: a run of one
  line is free, every line of a run of two or more consecutive doc lines counts. A comment line is new only when
  the change really adds it: each comment line the change removes pays for one it adds, the same text anywhere (a
  move) or any line of the hunk that replaces it (a reword), so only what a hunk adds beyond that is reported.
- **`file-too-long`**: a file of the suffixes above longer than the profile's `max_lines` (800, or
  `rules.max_file_lines`) that the change makes longer; the profile's `allow` and `size_allow` exempt globs.
- **`new-markdown`**: no new `.md` file outside the allow-list: `README.md` and `CLAUDE.md` at any depth,
  `CHANGELOG.md` and `LICENSE.md` at the root, plus `markdown_allow`.

`generic` is the profile of a repository without Python layers: the three hygiene rules above, with the same ids,
messages and limits, and no layers, forbidden imports or banned patterns. Its `rules.layers` is `{}`.

A repository opts in with the top-level `rules:` of its verify.json: `profile`, `layers` (each profile layer it has,
mapped to path globs), `tests` (globs), `markdown_allow` (globs), `disable` (rule ids), `enforce` (default
`true`), `max_file_lines` (the `file-too-long` limit instead of the profile's `max_lines`) and `size_allow` (globs
`file-too-long` exempts). Globs are `fnmatch`, so `*` crosses `/`. A forbidden import matches any import whose dotted module has, as
one of its parts, the last directory (or module) the target layer's globs name: `app/services/**` stands for any
`…services…` module, `from app import services` included. A layer the repository leaves out has no rules. Without
`rules:` the static stage is exactly its commands.

**The ratchet.** No baseline is stored. The check lists the files `base..head` adds, modifies or renames, reads each
one from git at the base and at the head into a temporary directory, runs the profile's generated semgrep rules on
both sides in one semgrep call, and fails only where the head holds more matches of one rule in one file than the
base held (a new file starts at 0, a renamed one is compared with its old path); it never keys on line numbers. For a
regression it prints every head-side match of that rule in that file as `path:line rule-id message`. Comments count
only on the lines the change adds and markdown only for added files. Code moved into a new file counts as new there.
Nothing is written into the repository. The repository's contents are untrusted: files are read by blob id
(`git diff --raw -z`, `git ls-tree -z`, `git cat-file --batch`, each answer checked against the id asked for), only
regular files are written (a symlink or submodule entry is skipped), and a path that is absolute, holds an empty,
`.` or `..` part, a backslash, NUL or newline fails the check instead of being written.

In a run, the check follows the static stage's commands: its base is the run's `--base`, else the merge-base of the
commit with the base branch. semgrep runs in the static lane's scope, its lines go to `logs/static.log` and the
stage's failures, and a regression fails the stage. The rules and their profile are part of the static stage's
reuse fingerprint. `qg rules check` runs the same check by hand; `--config FILE` takes a JSON file holding only a
`rules` mapping instead of the config ref's verify.json, to try a repository that has not opted in. Both need `semgrep`
on `PATH` (the audit's pinned 1.183.0).

`enforce: false` is the rollout mode: in a run the static stage still checks, logs every regression and the summary
(marked `(advisory)`) to `static.log` and records the `qg rules check` command, but never fails the stage;
`qg rules check` still exits 1 on a regression.

**The burn-down.** `qg rules baseline` (and `qg init`) count the whole tree: every Python file read from git by blob
id, semgrep in a systemd scope with the static lane's default limits (`qg-rules-<id>-static-<n>`), at nice 10 in the
idle I/O class. Each count is stored as `~/.local/state/qg/rules/<repository>-<hash>/<UTC time>-<sha12>.json` (the
commit, the `rules:` it counted with, and every rule, file and count), and the output gives the total and each rule's
change since the previous snapshot, noting when the rules configuration changed in between. The ratchet never reads
these snapshots.

### Mutant hunt

With `mutants` in verify.json, a passing backend stage is followed by the mutant hunt (`qg/mutants.py`, no LLM).

- **What is mutated**: for every changed Python file under `audit.simplify.paths` (no test or tooling file), the
  lines the commit adds over the merge-base get simple mutations: a comparison swapped (`==`/`!=`, `<`/`>=`,
  `>`/`<=`, `in`/`not in`, `is`/`is not`), `and`/`or`, `True`/`False`, an integer +1, `return x` to `return None`.
  Only the operator or literal is rewritten in place, so format and comments stay; an operator next to a
  parenthesis or a comment is left alone.
- **How**: at most `mutants.max`, one line at a time, on a scratch worktree (`runs/<id>/mutants/src`) against the
  tests `affected.backend.map` ties to that file (not the `always` list: its tests would kill every mutant without
  the file's own tests saying anything). Each set of tests runs once unmutated first; a mutant is killed only by a
  `FAILED` or `ERROR` line that run did not have, so a test that already fails or flakes kills nothing. A mutant the
  tests still pass is a gap in them.
- **Memory**: the hunt's commands run in their own systemd scopes (`qg-<run>-mutants-<n>`), so what a mutant
  allocates never becomes the tests lane's measured peak that admission reads. A mutant may use twice what its
  unmutated run peaked at plus 1 GiB, never more than the tests lane's `memory_max` nor the memory admission asks
  free for a tests stage of the repository (`qg status --all` shows it); one that needs more is killed by its cgroup and
  reported undecided.
- **Output**: it only reports. The stage summary ends with "mutantes: 2 vivos de 12 (src/x.py:41 `>=` -> `<`; …)" and
  `runs/<id>/mutants.json` lists each mutant as killed, survived or undecided; the stage's status never changes. A
  changed file that does not parse is named and skipped, and a crash of the hunt becomes its note.

### Lite verification

`qg lite [--repo PATH] [--ref HEAD] [--since REF]` is the inner loop a coding agent runs between iterations: a foreground check of
one commit. It runs only the deterministic steps, one after the other:

- **what it compares**: the commit against its merge-base with the base branch; on the protected branch's own
  first-parent line (the tip right after a merge) against the commit before it, so it checks what that merge brought
  (a root commit fails with a message). In a release repo with an RC open on `rc/vNNN` (cut at open), a commit on
  that branch's first-parent line is measured the same way, and any other commit from its merge-base with
  `rc/vNNN`, whose diff against `rc/vNNN` also bounds the changed files. After a fast-forward of several commits pass `--since REF` (an ancestor of
  the commit, e.g. `ORIG_HEAD`). Changed files, affected tests and the rules ratchet base all use that
  one base, and the header prints `checks <base>..<sha>`, why, and the number of changed files;
- **static**: the commands of `stages.static`, stopping at the first that fails and printing its output tail;
- **rules**: the ratchet of the commit against the base above, when verify.json has `rules:`
  (`path:line rule-id message` per new violation, also written to `logs/rules.log`; with `enforce: false` they
  are shown as `info` and never fail);
- **tests**: the affected tests of the change (`affected.backend`) narrowed to the `lite.tests` globs and run with
  `lite.command`, when verify.json has `lite:`; without it the line says the tests are not configured for lite; in a
  repository with no `affected.backend`, the test files of `lite.test_files` that the commit changes, each passed
  through `lite.each`. A changed test module is among the affected tests when it lies under top-level `tests/` or
  under a path of `affected.backend.all`.

The mutant hunt is not part of lite: its step stays in `qg/lite.py` behind `lite.run(..., hunt=True)`, which no
command passes.

There is no Postgres container, no app stack, no agent and no Playwright. The commit is checked out in a detached
worktree under `~/.local/state/qg/lite/<id>/src` with the cached Python and node dependencies (the runner's caches,
built on a miss), and removed afterwards; uncommitted changes are never checked, and the output says so when the
worktree has some. verify.json is read from the config ref (the open RC's branch, else the protected ref). Commands run in systemd scopes like the runner's
(`qg-lite-<id>-<lane>-<n>`) with the lane limits exactly as verify.json configures them, and no memory wait of its
own. At most 2 lite checks run at once on the machine (the others print `waiting for a lite slot`), at nice 10 in
the idle I/O class. Lite never takes a runner slot.

The output is one line per step (passed, failed, skipped or info, with its time), the lines to fix under a failed
step, and one summary line: `RED: <steps> failed` (exit 1), `GREEN` (exit 0) when nothing failed and a test ran,
or `NO TEST RAN: <why>; only <steps> passed` (exit 0) when nothing failed and the tests step ran no test. Logs stay in
`~/.local/state/qg/lite/<id>/logs` for a day. Lite writes nothing under `runs/`: `qg check` never accepts it and no
run reuses it.

Every lite appends one JSON line to `lite.jsonl` in the state root (repo, ref, sha, base, start, seconds, verdict
`green`, `red` or `interrupted`, `no_test` with the reason when a green one ran no test, failed steps, and each
step's time and, for the rules step, its `hits` as `path:line rule-id`).

### Nightly audit

`qg nightly [--since REF]` runs the audit stage, then the full battery when verify.json configures `stages.battery`;
the suite stages and QA never run in a nightly, since master passed them in its batch run. `--skip audit` or
`--skip battery` leaves one out for one night. The audit reviews what reached the commit since `--since` (default:
the commit the repository's previous passed nightly audit was asked to review, else the last commit older than 7
days): its lenses first, then /simplify, which publishes its fixes as `qg/simplified/<run>`, never merged, for the
developers to take or leave: garbage collection of the drift agents leave on master. The battery of that nightly run
verifies the simplified commit. Its report lists each change with why (the agent's `summary.json`, redacted, kept as
`simplify/explained.json`), the full diff, the findings the agent left alone, and how to take it:
`git cherry-pick <sha>`. qg ships no timer: schedule `qg nightly` with a systemd user timer of your own (for example
`qg-nightly-<repo>.timer`), turned on with `systemctl --user enable --now <timer>` and off with
`systemctl --user disable --now <timer>`.

When the repository has `release_branches` and an RC file on the ref the open RC is read from, a finished nightly
files what it found first into the RC inbox as finding entries (`source` `nightly <date>`) for the release seat to
decide: each P0 and P1 audit finding of the night as its own entry, its P2 and P3 together in one, and each battery
failure group but infrastructure ones (`B-<hex>`); an id the inbox already names is never filed again.

**The simplify queue.** Every simplify pass queues each `left_alone` finding that starts with a file of the checkout in
`STATE_ROOT/simplify-queue/<repo>.json`, out of `qg prune`'s reach; a note that names no file is not queued.
`qg simplify-queue` lists it and `qg simplify-decide <S-id> accepted|rejected --why` decides an item. The next pass's
prompt carries the queue: accepted items are fixed first (their file is in scope even outside the diff) and cited by
id, which marks them `done` once the commit is published; pending items are not listed again; rejected ones are not
proposed again. **Coverage**: the agent must not finish while a changed file under `audit.simplify.paths` is unread
and turns remain, and lists the rest in `unreviewed`; the report shows them, and the stage summary says how many, how
many items it queued, and when the agent wrote no `summary.json`.

**The lenses.** With a top-level `audit:` (`lenses: [security]`, `time_limit_minutes` 240), a nightly's audit stage
audits the night before the simplify agent runs, commit by commit, with no cap on cost, turns or findings. Its
minutes are added to the audit stage's timeout and only guard against a hung audit: reaching them, or the 30
minutes one agent may take, fails the audit while the security lens runs.

`lenses` may name, besides `security`, the quality lenses `architecture` (layering, coupling, cohesion, OOP misuse,
duplication), `api` (contract changes, validation, status codes, pagination, idempotent writes), `concurrency`
(blocking IO in async paths, sessions and locks across awaits, races, tasks, unbounded fan-out, timeouts, missed
parallelism), `performance` (N+1, unbounded queries, missing indexes, repeated work, quadratic loops, heavy work on
the request path) and `practices` (error handling, typing, dead code, hard-wired dependencies, configuration,
resource handling). `security` reads every reviewed file; `architecture` and `practices` read every source file
(`.py`; `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`; and the suffixes of `qg/languages.py`: `.rs`, `.luau`, `.lua`, `.go`);
`api`, `concurrency` and `performance` the backend ones (`.py` and that table's), never TS/JS (`LENS_SUFFIXES` in
`qg/audit.py`). The lenses share the time limit and run one after the other, security first whatever the order
listed. When the limit passes during a quality lens, that lens stops, and it and every lens after it count the parts
they have left as deferred, without failing the audit; `audit.json` holds the count and the commit the audit started
from, and the stage summary and the report name it. After a night that deferred parts the next audit starts from that
same commit, while it is at most 7 days old (`CARRY_DAYS`), and its lenses start where the ledger stops; any other
failure of one part in a quality lens counts as that part unfinished and the lens goes on. The simplify agent's base
is unchanged.

1. **Deterministic tools**, on the files the night adds or changes under `audit.simplify.paths` (tests and tooling
   left out): ruff `S` and `PERF` (the repository's own ruff config, extended) and semgrep with the registry packs
   `qg audit-rules` downloads into `STATE_ROOT/audit/semgrep`, both kept only on lines the diff adds; gitleaks over
   the commits `base..sha` with `--redact`; osv-scanner over the tracked lockfiles (`uv.lock`, `poetry.lock`,
   `requirements*.txt`, `yarn.lock`, `package-lock.json`, `pnpm-lock.yaml`, `Cargo.lock`, `go.mod`). semgrep
   reads the Python and TS/JS files only: the registry's `p/rust` and `p/golang` are not run, since most of what
   they flag on real trees is a construct rather than a flaw (`unsafe` blocks, `std::env::args`, `temp_dir`;
   `math/rand` imports, md5/sha1, a TLS config without `MinVersion`), and Luau has no semgrep support; the lenses
   are those languages' cover. Their hits are leads for the lens, never findings.
2. **Lens agents**: per lens, one confined agent per commit (merges left out, a commit's reviewed files cut into
   parts of at most 25 files and 3000 lines, a longer file a part of its own, a commit with none listed in the report
   as without code), on Sonnet (`LENS_MODEL` in
   `qg/audit.py`), with read-only access to the checkout at the night's tip (`qg/audit_<lens>_prompt.md`). It reads
   the commit's message and diff and every file of it in full as it stands at the tip, and gets the tool hits on
   those files (the first part also those on files the commit changes outside the review, such as a lockfile). A
   file a lens leaves unread is given to it again, in up to 3 rounds in all; each round after the first runs one agent
   per 3 files still unread, each with only its own diff. The security lens is also given the
   tracked files that set a runtime policy (`git grep` at the tip for Content-Security-Policy, CORS, allowed hosts,
   framing and cookie settings, `POLICY_NAMES` in `qg/audit.py`; markdown, tests and `.qgignore`d files left out),
   and reads the one that applies when the commit loads, frames, posts to or redirects to an origin or sets a
   cookie, so a resource a policy outside the commit refuses is a finding. A part still unread after the last round
   stays in the ledger as unread and does not fail the audit: the lens reads it first the next night, whatever that
   night's base, and `audit.json` (`unread`), the stage summary, the nightly digest and its alert list every part
   still unread; a security part first left unread 2 nights or more before (`SECURITY_UNREAD_NIGHTS`) fails the audit
   as unfinished. A part whose findings file is malformed, or that fails otherwise, is left out of the ledger and the
   lens goes on; after the last lens the audit fails, naming each part left unfinished and why, and the next night
   reads those parts again. The findings carry file, line, symbol,
   rule, severity, the evidence path and a one-line fix.
3. **Refuter**: as each part ends, its findings deduplicated by file, rule and symbol, less those already queued or
   judged earlier that night, go to a refuter, another confined agent on the default model that sees the claims but
   not the lens's reasoning (`qg/audit_refute_prompt.md`) and tries to disprove them in batches of 8. What it
   confirms goes to the simplify queue at once with its lens, severity, evidence and fix, identified by lens, file,
   rule and symbol, so a rejected finding is never queued again however it is reworded. What it refutes, and what
   it left unjudged, goes only to the report.
4. **Ledger**: a part read to its last line whose findings were all judged is recorded in
   `STATE_ROOT/audit/ledger/<repo>-<hash>.json` (lens, commit, part, files, run, date) and no later night reads it
   again, even when a later part, stage or the whole run fails. Since a failed night keeps its base, the next one
   starts at the first part the ledger lacks, so a normal night costs only the new commits' agents.

**`.qgignore`.** A `.qgignore` at the repository root, in gitignore syntax (one pattern per line: `tasks/`,
`docs/`, `*.md`, `.claude/`), leaves the files it matches out of the audit. Like verify.json it is read from the
protected branch, never from the audited commit, so a commit cannot ignore its own flaw. git itself matches it
against the files of the audited commit (`read-tree` into a temporary index, then `git ls-files --cached
--ignored --exclude-from`, run on the repository with hooks and fsmonitor off, never in the checkout), and a
matching file goes to no lens, to neither ruff nor semgrep, and is no unit of the ledger, so a
commit that only touches plans or markdown costs no agent (it is listed as without code). gitleaks still reads the
whole commit range and osv-scanner every tracked lockfile, so an ignored path hides no secret: a hit on an ignored
file of a commit that also changes reviewed files reaches that commit's first part, as any file outside the review
does. Without the file nothing is ignored. The stage summary names how many files it left out, the report lists
them and `audit.json` holds them (`ignored`). It holds paths only, and only the audit honours it: neither the rules
ratchet nor the simplify agent reads it.

Each agent writes only its own fresh directory under `runs/<id>/audit/` and its file tools reach only that, the
checkout and the directory it reads (`--add-dir` each); qg's own files there (tool hits, commit patches, claims,
`audit.json`) are read-only to every agent and out of the simplify agent's reach, and the refuter is shown only the
claims. Each agent renews the Claude login for its own time. `qg simplify-queue --lens security --severity P0,P1`
narrows the list. An accepted audit item is fixed by the next simplify pass like any other. A part left unfinished, a
malformed verdicts file, a missing tool or rule pack, or the time guard fails the audit stage. The audit only
informs: no finding blocks a deploy. Tools on `PATH`: semgrep 1.183.0 (the version the installer pins), ruff,
gitleaks and osv-scanner.

### The audit's simplify agent

Runs first, in the sandbox checkout of the requested sha, only when there is a base. The headless Claude launcher,
the bubblewrap jail, the fresh HOME and the systemd scope are S5's. The agent has only Read, Edit, Write, Glob and Grep
(no shell, no browser, no MCP); the working directory is the checkout, `--add-dir` is `runs/<id>/simplify/` (the full
`git diff base..sha`, its summary, its output) and the jail binds nothing else read-write. It never takes a host
`flock` and never reaches the host checkout. The prompt is the `/simplify` review (reuse, simplification, efficiency,
altitude) limited to the diff, plus the repo's CLAUDE.md; the four lenses are embedded in `qg/simplify_prompt.md`
because a jailed, settings-less session has no skills. The agent runs no tests: the later stages run the suites on
its result.

What the agent may change is enforced in code after the agent ends, never by the prompt alone. A violation fails the stage:
nothing is dropped silently, nothing is committed, `simplify/rejected.diff` keeps the attempt and the report shows it.

- A file must be in `git diff base..sha` and under `audit.simplify.paths`.
- Never a test, `tests/`, `__tests__/`, `e2e/`, `*.test.*`, `*.spec.*`, snapshot, fixture, `conftest.py`,
  `quality-gates-notes.md`, `.claude/`, `.github/`, `.git*`, lockfile.
- No new file, no file the diff deleted, no symlink (nor a path through one), no submodule, no mode change, no added,
  removed or changed ignored file, no rewrite of the sandbox's `.git` file; the sandbox must be clean before the
  agent runs.
- Path rules compare NFKC-casefolded components (`Tests/`, fullwidth spellings, `Test_x.py`, `Makefile` are
  protected too). The commit must be the requested sha plus exactly the checked files and leave the sandbox clean;
  the executor asserts at the end that the sandbox's HEAD tree is the tree the run recorded as verified.
  `audit.simplify.paths` comes from the protected master, never the branch.

Outcomes:

- No change passes with "nothing to simplify" (sha and tree unchanged).
- Changes become one commit on top of the requested sha (message `simplify: ...`, the agent's one-line changes and
  the files, last line `qg run <id>`), created in the canonical repository as the **new** ref
  `refs/heads/qg/simplified/<run-id>` (an `update-ref` with the null old value, so it can never move an existing
  ref; qg writes no other ref, and never a branch checked out in a worktree). `state.json` keeps
  `requested_sha`/`requested_tree` and sets `sha`/`tree` to the verified commit; report.md and report.json carry
  `requested_sha`, `verified_sha` and `verified_tree`, the report says "merge `qg/simplified/<run-id>` into
  `<branch>` (fast-forward) before deploying" and shows the simplify diff. `qg check` gates on the verified tree, or its
  clean merge with the branch it is merged into, so it passes only after that merge.
- If the agent fails or times out the stage fails; in a `qg verify --audit` every other stage is skipped and the run
  is NOT READY, in a nightly the lanes still run.

The deduplication of `qg verify` is by the requested tree and the stage set: a tree whose READY run found nothing to
simplify is not queued again, and after the fast-forward the new tip's tree is the verified one of that run.

### Stage reuse

A queued run does not repeat what an earlier run of the same repository and env already proved. The executor decides,
stage by stage, just before the stage would run (so a source that finished while the run waited counts). A source is
any earlier run with the hardened provenance (see [Verdicts](#verdicts)) whose status is passed, failed, cancelled,
interrupted or error, for the same repo and env, the same **requested tree** and the same **base**, a nightly only for
a nightly and never for another run, and whose own reused stages stand. Newest first; the first one that proves out
lends the stage. `qg verify --force` and `qg retest` reuse nothing; `qg resume` and a plain
`qg verify` do.

- **S0 audit** is reused only if the source's audit passed and, when it committed, its `qg/simplified/<id>` ref still
  points at the recorded sha, that commit's tree is the recorded one and its parent is the requested sha itself.
  With nothing simplified the verified commit must be the requested one. The sandbox then checks out the verified
  commit and every later stage verifies that tree. If the checkout fails the audit runs.
- **static, backend, frontend, playwright** are reused only if the source stage passed **and** its fingerprint equals
  the one the stage would have now: the verified tree, the stage's commands from the protected config, the
  dependency and Postgres configuration, the env allowlist and, for Playwright, the selected specs and the run
  command (for backend and frontend, the selected tests). A fingerprint is stored on every stage a run executes; a
  stage of an older run has it rebuilt from the run's own request and state (not possible for qa, which is then
  never reused). They also lend a failure, only from a run that ended failed and never one a command of which was
  killed (exit 137 or 143): the failure may be the kill itself, so the stage runs again.
- A **nightly run queued again after a preemption** reuses only from its own earlier attempts (its `retest_of`
  chain); every other nightly run reuses nothing.
- **qa** is reused with the same fingerprint, which adds the whole QA configuration (scaled limits, accounts,
  boot) and the **plan text**, from a run of the same cycle with its `qa.json` on disk. A phase run's QA also stands
  from the newest QA verdict of its cycle on an earlier commit when that QA passed with no open P0 or P1, under the
  same QA configuration, the same plan given with `--plan` and at least the time budget this run asks, and the commits
  since touch nothing of the phase: the paths its plan declares on `paths:` lines, else the files of the commits
  attributed to the phase (a commit attributed to none counts for all), else every `frontend/` or `src/` file.
  Files under `releases/`, `.qgignore`d files, and tests, specs, documents, task notes and tooling (`tests/`,
  `__tests__/`, `e2e/`, `docs/`, `tasks/`, `.claude/`, `.qg/`, `.github/`, `*.test.*`, `*.spec.*`, `test_*`,
  `*_test.*`, `*.snap`) never touch a phase; a markdown file outside those directories does. A plain verification
  of exactly the tree such a QA passed carries it too. The walked flows,
  findings and evidence are copied into the new run (paths rewritten to its directory), refusing symlinks and any
  path that resolves outside its run directory.
- A reused stage keeps the source's summary, counts, specs, flows, cost and turns, and records `reused_from=<run>`
  and its fingerprint. `state.json`, `report.md`, `qg wait`, the cycle page and a topic page show it as
  `passed (reused from <run>)`.
- Anything uncertain re-runs the stage: no source, an unreadable source, a ref that moved, another tree, base or
  config, a fingerprint that cannot be rebuilt.
- `qg check` (and every verdict) accepts a run built from reused stages only while each source still exists as a
  trusted finished run of the repository, passed that very stage itself (or by a reuse that stands, recursively),
  verified exactly the same tree (a stage other than the audit and QA may come from an earlier link of the run's
  chain on another tree; a phase run's QA carried from an earlier commit stands by the phase-scope rules) and still
  stands on what it carried: a reused stage answers for what its source carried. Otherwise the reason is listed and
  the run is NOT READY. Retention never deletes a run another run reuses.

**Chained runs.** A plain `qg verify` on the open RC's branch `rc/vNNN` (the batch verify) chains to the RC's
previous run: the newest passed or failed run of that branch whose asked commit is an ancestor of its own
(`qg verify --dry-run` names it). Nightly, battery, phase and release runs, `--force`, `--stress`, `qg retest` and
`qg resume` do not chain; a release run still carries a phase's passed QA under the phase-scope rule (the qa bullet above). Nightly,
battery and phase runs never serve as a link; a release run can. backend, frontend, playwright and battery run only
what is pending: their selection of the paths changed since the link's commit plus the files of the items the link
failed or marked flaky or infra (the untouched critical specs are left out of a chained Playwright selection); the
battery runs the scenarios mapped from that change plus its pending ones. The passes a stage does not run again are
carried, each recorded with the run that executed it (`carried` in `state.json`). A stage with nothing pending and
nothing selected passes unrun (`chained: nothing pending since run <id>`) and carries every pass of its link. A stage
runs its full selection on the whole change from the base and carries nothing when its link's stage did not pass or
fail, its items cannot be read (an older run whose stage kept no per-item outcomes and cannot be rebuilt from what it
kept: a failed backend or frontend stage, a Playwright log pruned, interrupted, or listing fewer tests than it
started; in an older Playwright log that says tests did not run, each `-` reads as failed, so it runs again while the
passes are kept), it failed with no failing item (a timeout, a crash), a pending item falls outside its selection, or
the change since the link touches its configuration: `.qg/verify.json` for every chained stage, `uv.lock` for
backend, a Node lockfile for frontend and Playwright, the surface map for Playwright. static, the audit and QA run as
in a run that does not chain. Every stage stores the outcome of every item it ran (`results` in `state.json`: pytest
node ids, `file > title` for vitest, `file › title` for Playwright; the battery its per-scenario outcomes), read from
the junit, vitest JSON and Playwright report files its commands write.

### Verdicts

A run is judged against a policy once, when it ends, and its verdict is stored with its reasons in `report.json`
(`verdict`, `reasons`, `blocks`, `next`, `judged`): `qg wait`, `qg status`, the UI, the pushed line and `qg rc` read
it from there, and reading never judges again. It is judged again, and dated again when the verdict or a reason
changed, only when one of its inputs changes: `qg ack`, `qg dismiss`, `qg fixed`, `qg remerge`, `qg verify-p0`, a probe review,
or the end of another run of the same tree or release; that judges again every run of the tree and the release
too, and a verdict of the other word that was replaced stays in `history` and in `report.md`. A report written
before this keeps the verdict it has. `qg check`, the `already verified` answer of `qg verify`, the open P0/P1 of
`qg status` and the triage of `qg rc sync` read the same stored verdict and the findings stored with it
(`findings` and `phases` in `report.json`), and none of them judges a run again. A run satisfies the policy it is
asked for when its stored verdict is READY, it passed every stage of that policy its verdict was not judged on, and
the findings recorded now on its tree (`findings.json` of every trusted run of the tree, severities as written, none
raised at read) are within that policy's limits: so a policy stricter than the run's own applies its own `max_p0`,
and a finding written after the verdict was stored closes the gate at once, before any report is stored again. A
report is loaded, judged and stored under the queue lock, so two runs of one tree that end together never store
over each other. `deploy.<env>` demands its command stages `passed` (a
`skipped` stage never counts), a finished QA stage when it lists `qa`, and at most `max_p0` open P0 findings. READY
means the policy is satisfied; otherwise NOT READY, with the reasons in the report. Operator decisions D7-D13:

- A P0 blocks until the P0 verifier refutes it; one it confirmed or could not judge keeps blocking, and the reason
  names the ones still `unverified` (D7). A P0 without a red, accepted probe keeps blocking (D13).
- An open P1 blocks until the operator acknowledges it (`qg ack`). `p1_acknowledged` is still read from old configs
  and gates nothing on its own. P2 and P3 never block; the session closes them with `qg fixed`, without a run.
- A QA that walked nothing blocks (D12): a run, or a phase of a release, whose QA ended without walking a single flow
  of its plan (stack not ready, agent dead, account, cancelled) is NOT READY with `no QA:` and the reason. A phase
  run of a release that ends so is retried once automatically (`release.retry`: a fresh walk of the same plan,
  `retest_of` the first run, walked by the release while it still runs: a phase closed during the walk (its QA
  machinery crashed, or its agent left no result while the stack lives) is retried on the same stack in the same
  round, any other in one more round on a QA stack booted again on the same lane once the first walks are recorded;
  a stack that died queues no retry; the newest run of the chain stands for the phase). A QA that walked part of its
  plan and then failed only warns: `QA incomplete` under "Warnings" (D9). A QA stage still pending or running blocks
  until it ends.
- A release still blocks on its integrity: no phases declared, a declared phase with no run or several runs that are
  not one retry chain, a run of an undeclared phase, a phase run on another tree, untrusted, or whose reuse does not
  stand.
- A chained run (see [Stage reuse](#stage-reuse)) counts its carried passes as passes of its own stages: each carried
  item stands only while the run it names is an earlier link of the run's chain, on disk, a trusted finished run of
  the repository, and its own result for that item is `passed`; otherwise the reason is listed and the run is NOT
  READY. A reused stage's carried items are its source's to answer for. The report gives the chain's first base as
  the run's base (the first link's, `base` in `report.json`), the chain of runs (`chain` in `report.json`),
  `N carried from <run>` beside each stage's status and a `## Carried` section with the count per stage and per run
  that executed them; the ids are `stages.<stage>.carried` in `report.json`.
- Warnings (`report.json` key `warnings`, section "Warnings" of `report.md`, the cycle page header and `qg check`'s
  output) never change the verdict. A phase closed with QA where no unit test (pytest or vitest), feature scenario,
  Playwright test or battery scenario carries a `@<prd>-<phase>-ACnn` tag is warned `No acceptance criteria`; the skill's `acceptance-criteria.md` says how a session writes them.

How env and stage set interact:

- `qg verify --env X` asks for the stages of `deploy.X`, `qa` only at a phase close (see
  [QA only at phase close or release](#qa-only-at-phase-close-or-release)).
- `qg check <sha> --env X` asks the runs of that tree for the policy of X: a run satisfies it when its stored
  verdict is READY, it passed the stages of X its verdict was not judged on, and the findings recorded now on the
  tree are within the limits of X. A run whose own verdict is NOT READY satisfies no env, and a `READY (no QA)` run
  none that lists `qa`.
- A run whose state lacks the provenance fields of the hardened runner (a 40-hex `config_sha`, `config_ref`, tree and
  sha, a canonical absolute repo path) is legacy: `qg check` and reuse ignore it, so it never satisfies a deploy.
- A run's own verdict (`qg wait`, `report.md`) is the one under the env it was requested for.

### Cycles and the published pages

A **cycle** groups the runs of one unit of work. With `--prd` and `--phase` the key is repo + PRD + phase (the cycle
of that phase, whatever the branch or feature text). Without them a run joins the cycle of repo + branch + feature
name (whitespace collapsed, case ignored), opening it when there is none. Every later `verify` or `retest` of the
same key appends a run (attempt 2, 3, ...), also after it reached READY. `qg retest <id>` inherits the cycle. A run
superseded before it started stays in the cycle's list but is not an attempt. A recorded deploy (`qg check`, or `qg rc close --deployed` for a ready RC on prod) closes the
cycle; a later `qg verify` of it is refused unless it names a new phase or passes `--reopen "<reason>"` after a
rollback.

`cycles/<cycle-id>/cycle.json` holds `{id, repo, branch, feature, plan, runs: [run ids in order], status: open |
ready, artifact_url, created, updated}` plus the PRD, phase, closing and reopening records. The status is `ready` when
the latest finished attempt satisfies its own env policy and no run of the cycle is queued or running.

**What is published is one page per topic, not the cycle page** (see *Topic pages*). The cycle page stays a local
file for debugging.

After every run finishes, qg freezes it as an attempt (`attempts/<run-id>.json`, so run retention never erases
history) and regenerates `cycles/<cycle-id>/page.html`, one self-contained page in English:

- header with the feature, repo and branch, latest sha and tree, the verdicts for prod and staging, attempts and
  total time;
- figure tiles (attempts, wall time, tests per suite, Playwright specs, findings open and fixed);
- the attempts timeline (what failed, the first failing tests or P0 titles, `git log --oneline` between attempts,
  duration) and the stages of the latest attempt;
- "Tests" (the S4 specs and flows, the S5 flows walked with widths and locales);
- "Findings" (P0 and P1 with status open, fixed in attempt n, or acknowledged with the operator's note, steps,
  expected, actual and evidence) and "Improvements" (P2 and P3);
- the report and log paths.

Evidence screenshots are embedded as JPEG data URIs at most 1280 px wide, 8 MB per page, converted with `ffmpeg` or
ImageMagick (`magick` or `convert`); without one of them, or beyond the budget, they are listed by path. The page is
an artifact fragment: it starts at `<title>` (the feature name) and has no doctype, `html`, `head` or `body`, because
the Artifact tool wraps it. It follows the artifact page contract: colours as tokens on `:root` with the two
dark-mode blocks, an explicit body background, Google Fonts as the only external resource, and no horizontal scroll
at 390 px.

#### What the page, report.md and report.json may contain

Every text that reaches them goes through `qg/redact.py`. Replaced by `[redacted]`:

- the run's secret values: the `secrets_keys` read from `secrets_env_file` and every `stages.qa.accounts` password;
- `Authorization`/`Bearer` values, `password`/`secret`/`api_key`/token assignments (`password=x`,
  `"password": "x"`), `sk_`/`pk_`/`whsec_`/`polar_`/`xox` style keys, JWTs, `enc:v1:`/`enc:v2:` blobs;
- URL userinfo (`scheme://user:pass@`), including the Postgres password in connection URLs, and
  `POSTGRES_PASSWORD=` assignments (the bare word `postgres` is not blanket-replaced).

Emails are masked to their first letter (`t***@example.com`). The backend-log excerpts
(`evidence/backend-<n>.txt`) and the findings' title, area, steps, expected and actual are redacted when written, and
everything is redacted again at render (the page, via its escape function) and in report.json and report.md. The page
never renders account emails, roles or any other `stages.qa.accounts` value, nor config values. Not covered: text
inside screenshots, and a secret in a form no pattern or configured value matches.

#### Topic pages

The operator reads only manual-test results, one page per topic like a ticket. A topic is one user-facing change of
the plan: each `plan:<name>` flow S5 walked. qg writes `cycles/<id>/topics/<slug>/page.html` for each, an
`index.html` of them and `cycles/<id>/topics.json` (slug, name, verdict, `artifact_url`). **No page exists until S5
has walked the topic.** A page holds:

- what the change is (one paragraph);
- the verdict (works, works with improvements, broken, blocked and why; derived from the walk and the open findings);
- the walk as a sequence of screenshots, one per step at 1280 px and at 390 px, each with a caption;
- the topic's findings P0-P3 with their screenshot (an improvement says what should change, anchored to its
  screenshot).

It never lists failing tests, test counts, commit logs, stage tables or durations; an attempt that stopped before S5
adds one line, "attempt n stopped at <stage>: <one-sentence reason>". The 8 MB image budget applies per page; the
redaction above applies to every text.

#### Publishing procedure for a Claude session

qg cannot reach claude.ai, so a Claude session publishes the pages; no skill and no verdict message asks for it.
One topic, one URL, forever.

1. Start the run: `qg verify --feature "<feature name>" [--prd ID --phase ID] [--base SHA] [--plan PATH]
   [--env staging]`. Keep the feature name identical on every attempt. Follow it with `qg wait <run-id> --timeout S`
   in the foreground.
2. When the run ends (READY or not, also `error`), run `qg topics <run-id>`. For each topic it prints:
   ```
   topic: <slug>
   name: <topic name>
   verdict: works | works with improvements | broken | blocked
   page: ~/.local/state/qg/cycles/<cycle-id>/topics/<slug>/page.html
   artifact: none | https://claude.ai/artifact/<id>
   ```
   With no topic it says so: no page exists.
3. Publish each `page:` file unchanged as an artifact. With `artifact: none`, store the URL it gets with
   `qg topic-artifact <cycle-id> <slug> <url>`; with `artifact: <url>`, publish a new version of that artifact and
   store nothing.
4. After each later attempt, repeat steps 2 and 3. A page is rebuilt from the frozen attempts; `qg topics <run-id>`
   regenerates a stale one.

#### Files the QA stage writes (read by `qg ack`, `qg check` and the page)

`runs/<id>/findings.json`:

```json
{"findings": [{"id": "F-001", "severity": "P0", "title": "...", "area": "bookings / calendar",
  "steps": ["..."], "expected": "...", "actual": "...", "evidence": ["/abs/shot.png"],
  "status": "open", "acknowledged": null, "verification": null}]}
```

- `severity` is P0 to P3.
- `status` is `open` or `fixed`: a retest marks a finding `fixed` when its fix shows on another tree; `qg fixed` marks
  a P2 or P3 the session fixed, recording `closed`: `null` or `{"who": "session", "when": "...", "commit": "<sha>",
  "note": "..."}`.
- `acknowledged` is `null` or `{"who": "...", "when": "...", "note": "..."}`.
- `dismissed` is `null` or `{"who": "...", "when": "...", "note": "..."}`: the finding blocks nothing and the report
  and the cycle page show who, when and why. A QA retest that does not reproduce the finding writes it (`who`
  `qa retest`); so does `qg dismiss`, with a written reason, on any open finding but a coverage gap (`G-`): the
  operator for a P0 or P1, the release manager or the operator for a P2 or P3.
- `verification` is `null` or `{"verdict": "confirmed|refuted|error", "reason": "...", "category": "...",
  "filed": "P0", "when": "..."}` (see the P0 verifier in S5).
- Evidence paths are absolute or relative to the run directory, and only a regular image file (`.jpg` `.jpeg` `.png`
  `.webp`, at most 10 MB) whose real path is inside `runs/<id>/evidence/` is read; any other path (`..`, absolute,
  symlink out) is listed as `rejected evidence path` and never opened.
- Across attempts findings are matched by `id`: the first mention gives the description, every mention adds
  evidence, the latest decides severity, status, acknowledgement and verification.

`runs/<id>/qa.json`: `{"flows": [{"name": "...", "widths": [1280, 390], "locales": ["es"], "result": "...",
"summary": "", "steps": [{"caption": "...", "width": 1280, "locale": "en", "screenshot": "/abs/evidence/x.jpg"}]}],
"log": [{"kind": "traceback|error|access", "title": "...", "line": "...", "evidence": "/abs/evidence/backend-1.txt",
"findings": ["F-001"]}]}` (`log`: each distinct error of the backend log, with the tester's findings that carry it).
A plan flow (`plan:<name>`) has `summary` and `steps`; a finding may carry `flow` to name its topic. Evidence may
also be a `.txt` file (the backend-log excerpts), shown on the page as a `<pre>` block under the same realpath
restriction.

### S5, the manual QA pass

Runs in the QA lane, after the tests lane has ended, only at a phase close or release. It waits for the memory its
`qa_stack` lane needs (see [Resources and cleanup](#resources-and-cleanup)), holds the run's `services`, then:

1. **Boot.** `stages.qa.boot` (placeholders filled, the QA lane's own ports and Postgres) starts in the worktree in
   its own process group, with the stage environment plus **only** the `secrets_keys` read from `secrets_env_file`
   (KEY=VALUE lines, no shell). Output goes to `logs/qa-stack.log`. Ready when `ready_url` answers and, when
   `ready_marker` is set, the log holds it too; 10 minutes at most, counted once the run holds the machine-wide boot
   lock (`qa-boot.lock`): no two QA stacks boot, seed or build at the same time, since concurrent seeds and builds
   starve each other. While it waits, `qg status` shows `qa boot lock`; the wait is bounded by what the stage has
   left. The QA stack of a release run that is not ready in time is stopped and booted once more in the same turn, the
   release's deadline growing by one boot.
2. **Charter.** `runs/<id>/qa/charter.md` holds:
   - the feature and "Plan changes to walk": the agent derives every user-facing change from the plan, walks each at
     1280 and 390 px (one locale is enough; a second when the UI offers it and there is time), and
     records each as its own flow `plan:<short name>` with `walked`, `blocked` or `not reachable`, a summary and a
     screenshot of every step at both widths. A run that records no `plan:` flow fails the stage. A `blocked` or `not reachable` flow, with
     its reason in `notes`, never fails it (a blocked plan topic is kept as a P1 finding `not walked: blocked
     or not reachable`, and a plan whose only flow is `plan:no user-facing change` is complete). A given plan with
     no `### N.` topics whose walk is a table of rows with ids (`| **R-1** title |`, or a plain `| R-2 |` cell)
     has one flow per row, named `plan:<id> <title>`; a flow named by a row's id or title counts as that row;
   - the turn, time and cost budget, and the order to rewrite `findings.json` after every topic, so a run stopped by
     a cap keeps its walk;
   - first, the phase's own plan (`--plan`, read from the sandbox when inside the repository, out of any generated
     wrapper) or the generated topics, never the commit list, and which part of it is the walk (a section headed
     with a walk or steps, else its first numbered list; a given plan with neither stops the pass); then the
     accounts and URLs (with `surfaces`, the `routes` table and the twin origins), the `git diff --stat` summary
     line and at most 100 changed files since the merge-base, the project notes file, and an end line;
   - "Journeys to walk": with a plan, none (Playwright covers the generic journeys; the agent walks only the plan
     topics); without one, the critical specs as journeys to walk by hand and the surface-map flows the diff touches.
     A journey with no `walked` entry is a P2 finding;
   - the P0 and P1 still open or acknowledged in earlier attempts of the cycle (re-check first, with the next free
     `F-nnn` id). Earlier P2 and P3 are listed apart as known, not to be re-checked nor filed again.
3. **Agent.** The pass is split: one short agent per plan topic and one more for the retests of earlier findings,
   run one after another on the same stack, each with its share of the turns and minutes and a note naming only its
   own topics and ids; their `findings.json` are merged before judging. Several short contexts cost a fraction of
   one long one. Each is `claude -p <qg/qa_prompt.md> --model sonnet --max-turns N --max-budget-usd CAP
   --output-format json --restricted --strict-mcp-config --mcp-config=qa/mcp.json --tools=Read,Write
   --allowedTools=mcp__playwright,Read,Write` (file upload, drop, run-code and browser install disallowed), with cwd
   `runs/<id>/qa`, no user or project settings, no hooks, no shell. The MCP is `npx -y @playwright/mcp@0.0.86
   --isolated --headless --snapshot-mode none (actions return no page snapshot; `browser_find` locates, `browser_snapshot` is on demand) --viewport-size 1280x800 --output-dir runs/<id>/evidence --allowed-origins <app, api and
   surfaces>` (`--isolated`: the shared `~/.cache/ms-playwright-mcp` profile is never touched). Time limit: the
   smaller of the scaled `time_limit_minutes` and what is left of the stage timeout; SIGTERM, 30 s, SIGKILL for the
   whole process group, which also ends the browser. The agent is a tester: it records findings P0 (broken, 5xx,
   wrong data, dead end), P1 (misleading, stuck), P2 (unclear, needless step), P3 (cosmetic) and writes
   `qa/findings.json`:

   ```json
   {"walked": [{"flow": "...", "widths": [1280, 390], "locales": ["en"], "result": "walked", "notes": "..."}],
    "findings": [{"id": "F-001", "severity": "P1", "area": "...", "title": "...", "steps": ["..."],
                  "expected": "...", "actual": "...", "evidence": ["evidence/F-001-x.jpg"]}],
    "improvements": [{"id": "I-001", "severity": "P3", "area": "...", "title": "...", "steps": [], "expected": "",
                      "actual": "", "evidence": []}]}
   ```

   A plan topic or row blocked, not reachable, not reached or with no flow is a P1 finding `not walked: <why>` on
   that topic (`G-` ids; a plan with no plan flow at all is one P1); running out of time, turns or money, a missing
   locale or width, or a journey left out is a P2. An earlier `G-` is never a retest: it becomes `fixed` only when a
   later run walked its flow fully, or left no gap at all (over a plan with topics or rows, or for a gap with no
   flow). A walked plan flow needs 1280 and 390 px in at
   least one locale; one with steps at one width only is the P2 `partly walked: no step at <width> px`, keeping its
   `G-` id. Every reader of findings.json (`report.load_findings`: verdict, `qg rc sync`, reports) raises a P2 or
   P3 to P1 when its run's given plan has rows or ACs and the finding cites one of them in its own title, steps,
   expected or actual (never through the notes of its flow), or is a defect (`F-`) on a plan flow, or is such an
   unwalked gap; the next run's charter re-checks it as the P1 it is.
4. **Backend log** (read by qg, not the agent), over the stack log written while the agent ran: every distinct Python
   traceback (chained ones as one), every distinct ` ERROR ` line and every HTTP 5xx access-log line is evidence,
   never a finding by itself. Errors that differ only in a number or an identifier (a request id, an address) are one.
   Each is saved as `evidence/backend-<n>.txt` and listed once under `log` in `qa.json`; the file is added to the
   evidence of every finding of the tester whose own words name the error (the exception's class, or the 5xx
   status), and the stage summary says how many there are. An ERROR line that heads a traceback is part of it. A
   flow the tester reports `failed` makes no finding either: what is wrong with it is the finding the tester files,
   and a `failed` flow that no finding of the pass names fails the stage
   (`qa agent reported the flow '<flow>' as failed and filed no finding for it`).
5. **Validation.** A missing file fails the stage with `qa agent produced no findings file`. An invalid file gets up
   to 3 repair turns; one still invalid is read leniently: every valid `walked`, `findings` and `improvements` entry
   is kept and only the invalid ones are dropped, the stage problem saying `findings.json: N invalid entries
   dropped: <first error>` (a file that is not JSON, or not an object with its lists, still fails). An account the
   CLI reports as limited or with subscription access disabled is handed to the rotator and the agent retried once
   on the next account; a login file caught mid-rotation is re-read for up to 150 s before failing. Evidence names
   become absolute paths inside `evidence/`. The merged list is written to `runs/<id>/findings.json` (improvements
   are P2/P3 findings) and the walked flows to `qa.json`. A finding of an earlier attempt of the cycle that is open or
   acknowledged is carried forward, and the tester's `retest <id>` answer closes it only with a screenshot of this
   run: `fixed` on a tree other than the one it was last seen on writes it as `fixed` (the page says "fixed in
   attempt n"); `cannot_reproduce`, or `fixed` on that same tree, where no code changed, writes it as dismissed
   (`who` `qa retest`, the date and the tester's notes), unless a probe reproduced it. A dismissed finding is not
   carried into later passes.
6. **P0 probe and flip** (`qg/probe.py`, prompts `qg/probe_prompt.md` and `qg/flip_prompt.md`; only when verify.json
   has `probe`, D13). After the stack is stopped, every P0 carried from an earlier run with an accepted probe is
   re-run 3 times on this commit (a scratch worktree with the earlier probe file copied in): green in all 3 marks it
   `fixed` though the QA agent never saw it again; the same failing test in all 3 keeps it open whatever the agent
   said; runs that disagree (a flaky probe) or an error leave what the QA stage recorded. Then each open P0 without
   a probe, at most `probe.max_p0`, gets a scratch worktree of the commit (`runs/<id>/probes/<finding>/src`, removed
   afterwards) where:
   - a **probe agent** (`claude -p --model opus --tools=Read,Edit,Write,Glob,Grep`, no shell, the same jail, the
     finding's card, the plan and its evidence read-only in `probes/<finding>/card/`) writes exactly one new pytest
     file, `<probe.dir>test_qg_<finding>.py`; any other change ends the probe. qg runs it with
     `affected.backend.command` on that file, on the QA lane's ports and Postgres in the `qa_stack` scope. It is
     **red** only with exit 1, exactly one `FAILED` line of that file, no `ERROR` line and no passed test, and only
     when two more runs fail the same test; anything else is an error, and the next agent (up to 3) is told why with
     the output. Each agent's time leaves room for those 3 runs;
   - on red, a **flip agent** edits product files under `audit.simplify.paths` (never tests, fixtures, conftest,
     tooling, lockfiles, seeds or the probe) until the probe passes and then the tests `affected.backend` maps to the
     changed files pass (up to 3 attempts). A flip with which the probe passes but existing tests fail, and no attempt
     reaches green, is kept as `contradicts` with those tests named: they may assert the defect itself (the verifier
     decides). A green or contradicts flip's diff is `probes/<finding>/flip.patch`; it is never committed, merged or
     published as a ref. Each agent's .git file and ignored files are compared right before and after it runs, so
     the caches qg's own test runs write are never held against it;
   - for a green or contradicts flip, a **held-out variant**: a third agent, on a fresh scratch worktree
     (`probes/<finding>/variant-src`), writes `<probe>_variant.py`, a second test of the same defect with other
     data, seeing the first probe but never the flip; it must be red 3/3 like the probe. qg then applies
     `flip.patch` there (dropping the changed files' bytecode) and runs it: a flip with which the variant still fails
     is `special-case` ("flip that only fixes the probe's case"). It only informs: the P0 blocks either way. No
     clean variant leaves the flip as it was, with the reason.

   Each agent gets at most `probe.max_cost_usd` over its attempts and the whole pass `probe.time_limit_minutes`
   (added to the run's deadline); a P0 left out gets "not reproduced" with the reason. The finding's `probe`
   records status (red, error, none), reason, file, flip and the reviews. To turn it on: `probe.dir` must be a
   directory the repository's `affected.backend.command` really runs (a command that drops arguments under `tests/`
   needs its probes elsewhere, for example `src/tests/qg_probes/`), and `__pycache__` and `.pytest_cache` there must
   be gitignored, or the probe agent's next attempt is refused for the cache files pytest wrote. Then add `probe:` to
   master's verify.json and restart `qg-runner`. The stage summary adds
   `probes: 1 red of 1 P0; flips: 0 green, 1 contradicting existing tests`.
7. **P0 verifier** (`qg/verifier.py`, prompt `qg/verify_prompt.md`). After the stack is stopped, every open P0 of the
   run that no verifier has judged (the agent's and the unjudged P0s carried from earlier attempts) goes to one independent agent: `claude -p --model opus --tools=Read,Grep,Glob --add-dir
   <worktree>`, in the same bubblewrap jail with a fresh copy of the login, its working directory `runs/<id>/verify/`
   (read-only: `p0.json`, `plan.md`, `charter.md` and the evidence files of this run the findings cite; nothing
   outside the run's own `evidence/` is ever copied), the worktree of the commit read-only, 15 minutes
   (`config.VERIFY_MINUTES`, added to the run's deadline), 80 turns, $5. It tries to refute each P0 and answers
   `confirmed`, or `refuted` with a category (`harness`, `designed`, `duplicate`, `unreachable`, `minor`,
   `unsupported`) and the severity it deserves (P1-P3). A refuted P0 takes that severity; the finding's
   `verification` keeps the verdict, category, reason with its file:line references, the severity filed and when.
   A confirmed P0 keeps blocking; so does one it could not judge, with that reason. The stage summary ends with the
   tally (`verifier: 1 P0 confirmed; 3 refuted (duplicate 3)`). A P0 with a red probe also carries the probe
   file, its output and the flip patch: the verifier accepts or rejects the probe (it must fail because of exactly
   this defect, through the product as shipped) and the flip (no special case of the probe's data, no weakened
   check, the cause rather than the symptom; for `contradicts`, every failing test must assert the defect itself).
   Only an accepted probe is rerun by later retests, and the report and the cycle page say "reproduced by …",
   "not reproduced: …", "flip proposed in …/flip.patch" or why not. Up to 3 earlier operator reviews
   (`qg probe-review`; those that overruled a verifier first, then the newest) are copied to `verify/examples/` so
   the verifier holds itself to the operator's standard. `qg verify-p0 <run>` does the same for a finished run on a
   temporary worktree of its commit; it makes no probes.
8. **Teardown.** The stack is stopped (SIGTERM to the group, 30 s, SIGKILL) before the run's teardown commands.

The stage **fails** only when the run did not complete: the agent exited with an error, left no valid findings file,
walked no flow or took no screenshot, reported a flow `failed` with no finding for it, or claude reported no cost (the cost cap would be unchecked); the turn cap
counts as reached only when claude ends with `error_max_turns`. An agent that left no readable JSON result is a `StackFailure` (below). Running out of budget is not a failure: a timeout, the
turn cap, or the **cost cap** (`stages.qa.max_cost_usd`, default 15, passed to claude as `--max-budget-usd` and
checked against `total_cost_usd` in its JSON output: `cost cap exceeded ($x > $y)`) stops the agent, keeps what it
walked, and becomes a P2 `not walked` finding. Cost and turns are stored on the stage (`cost_usd`, `turns` in
`report.json`) and shown in the summary and on the cycle page. Findings found by a failed stage are still recorded. A failed QA stage that walked part of its plan is a warning (D9); one that walked
nothing blocks (D12). The rest of the verdict comes from the findings.

**Infrastructure failures** are not a verdict on the code. They are typed where they happen (`qg/proc.py`) and end
the run `error` (never `failed`), its error reading `infrastructure, not the code: <cause>`:

- `StackFailure`: the QA stack was not ready after 10 minutes or exited, died while the agent ran, or the agent left
  no readable JSON result. A plain verification that ends so is queued again once, at once, with the same
  request as a retest of the failed run (`retest_of`), so the stages that passed are reused; its error ends
  `; queued again as run <id>`. A run that is itself a retest, resume or retry is not queued again, nor one
  with a newer run of its line.
- `AccountFailure`: the claude CLI said the account cannot run the agent (a usage limit, with its reset time as the
  CLI prints it, or an organisation that disabled subscription access) after the one switch to another account, or
  the login is missing or too short and did not renew. Never queued again; it ends a verification's audit stage (a nightly's is deferred instead), and
  a phase run that ends so is not retried by `release.retry`.
- Any other `Infrastructure` failure, such as `services` that did not start.
- Trouble of qg itself: a stage fails only by the result it returns. A stage that crashes in qg's code or exits the
  process, and a command stage that gives no verdict (every failing command stopped by a signal, or a Playwright
  run that reported no test), runs once more inside the run when it is a command stage, Playwright or the
  battery and the run has time left. A second trouble, or the first of QA or of a release's walk of its phases,
  ends the run `error` with `stage <name> gave no verdict: <each trouble>`, never NOT READY. A crash of the probe pass or
  the P0 verifier after a finished walk runs it once more, then becomes its note in the QA summary: the walk and its
  findings are kept and judged, and an unjudged P0 keeps blocking.

When a stage of the run already failed on the code the run ends `failed` as before, and it is not queued again.

Looking at the evidence: `runs/<id>/evidence/` holds the JPEG screenshots and the `backend-<n>.txt` excerpts; the
cycle page embeds them. Also under the run: `qa/charter.md`, `qa/mcp.json`, `qa/findings.json` (the agent's own
file), `qa/claude-output.json`, `logs/qa-stack.log`, `logs/qa-agent.log`.

### Resources and cleanup

**Admission** (`qg/admission.py`).

- Four slots machine-wide, `auto` to `auto4`: a run holds one from setup to its end.
- A run starts only when a slot is free, the run started last has had 20 s to take its memory, the state root has at
  least 10 GiB free, and `MemAvailable` (`/proc/meminfo`) is at least the need of its setup lane.
- The need of a lane: with a measured peak (the biggest recent one of that lane in the repository) it is peak × 1.25
  + 1 GiB, never above `memory_max` + 1 GiB; with no history it is min(`memory_max`, 4 GiB) + 1.5 GiB (`infinity`
  counts as 4 GiB). The need is recomputed on every pass, so queued runs see new peaks at once and a changed formula
  once the runner restarts.
- Queue order is FIFO, verifications before nightly runs. When the head does not fit, a later run whose setup fits
  starts first. A nightly run starts only when no verification waits, and a running nightly run is stopped and
  queued again when a verification cannot start, but never once past its deadline. A run alone on the machine
  always starts (limits are caps, not use).
- Each tick of the runner reads only the queued and running runs; with none it takes no lock. While qg is enabled
  it also queues, every 120 s, the batch verify of each open RC tip that has none and the QA of a phase whose item
  landed there unwalked. An item whose branch has commits the tip lacks is not walked until they merge, and holds no
  other phase back.
- Once two runs run, the younger run's stages (`static`, `tests` and `qa_stack` lanes) wait for the same
  `MemAvailable` need; the oldest running run never waits, so there is no deadlock. Two runs never run their
  Playwright stage together (`playwright.lock`) and two QA stacks never boot together (`qa-boot.lock`). Nothing is
  killed by qg's choice; the reasons show in `qg status`. The run's deadline keeps counting while it waits.

**The executor** of a run starts as `systemd-run --user --scope --unit qg-<id> --collect -p CPUQuota=<cfg>
-p MemoryMax=<cfg> -p TimeoutStopSec=300 nice -n 10 ionice -c2 -n7 python -m qg _execute <id>`. The executor names
its process `qg-executor` and the runner `qg-runner` (the comm earlyoom's `--prefer` and `--avoid` patterns match), so
a qg process is told apart from any other python. The executor stores its pid in the run's state; `qg cancel` stops the scope, and a runner restart does not kill a run in flight (the new runner
re-adopts it while that pid is alive). A run whose executor pid is gone is finished `interrupted` (`cancelled` after
`qg cancel`) and its scope stopped. A run past its overall deadline is stopped and ends `interrupted`, never passed. A failure while handling one
run marks that run `error` and the daemon goes on.

**In place.** `qg verify` run from a linked worktree (`--repo`, default the current directory; `git worktree add`,
`qg worker`) whose HEAD is the requested commit works on that path directly: no `git worktree add`. A primary checkout
(its `--git-dir` is its `--git-common-dir`) is never used in place: the run gets its own detached worktree, so merges
into it during the run cannot fail the run.

- At `qg verify` time a dirty path (tracked changes, or untracked files outside gitignored paths) is refused
  ("commit or stash first; qg verifies a commit").
- When the run starts, under the path's lock (`qg-inplace.lock` in the worktree's own git dir; two runs on one path
  serialise, the run's QA and Playwright share it), HEAD must still be the commit and the tree clean, else the run
  gets a detached worktree.
- `--ref` of another commit, `--audit`, `nightly`, retest and release runs always use a detached worktree.
- Dependencies link `node_modules` into the worktree (it must be gitignored; one already there, a symlink included, is
  moved aside under `runs/<id>/aside` before that check and put back, at once when the check refuses the run, else at
  teardown). A `git check-ignore` that errors stops the run with git's own message.
- The untracked files outside gitignored paths are recorded when the run starts. At the end HEAD and the tracked
  files are compared with the start; a change makes the run `failed` ("the worktree changed during the
  verification"), never READY. Untracked files do not count.
- Teardown removes only what qg added and never the worktree: the untracked files that were not there at the start
  (a stage's `web/test-results/`) and the directories they leave empty, once per run. Gitignored output the stages
  write (caches) stays.

**Teardown** always runs in a `finally` (its subprocesses get default signal handlers): the stacks stop, the
`teardown` commands run, the `services` hold is released, the containers named `qg-<id>-*` are removed, then the
mutant hunt's scratch worktree (`runs/<id>/mutants/src`, left by a hunt killed mid-way) and the run's own worktree
(`git worktree remove --force`; if the directory is already gone, only that run's entry under `.git/worktrees` is
removed).

**The janitor**, at runner start and every 10 minutes, stops the scopes of finished runs, tears down leftovers of
runs whose sandbox was not torn down, and applies retention.

**Retention** (`qg/prune.py`) runs daily, at once when the state root has less than 30 GiB free, and, while runs
wait for disk (under 10 GiB), at most every 5 minutes. `qg prune [--dry-run]` runs it by hand. Per finished run:

- kept whole: a run whose sandbox is not torn down yet, the latest run of each repo and branch line (nightly runs
  have their own line), a run whose P0 awaits `verify-p0`, a run of a cycle that still has a run queued or running,
  any run within 3 days of its end (1 hour under disk pressure), and a failed, cancelled, interrupted or errored run
  for 7 days (it may be resumed; not under pressure);
- only the bulk removed (QA home, built bundles, storage, worktrees): a run with an open blocking finding, a run
  another run reuses a stage from, the newest QA of a cycle, a run of an open cycle within 7 days;
- otherwise the bulk plus the logs and evidence are removed; the small files (state, request, plan, report,
  findings, qa) stay;
- dropped whole after 45 days, before every rule above but the first (a run not torn down yet), except the newest
  READY run of each branch line, a READY run of a deployed tree, a run another run reuses a stage from, a run of a
  live cycle or of an open cycle a run joined within 45 days, and a run with an open blocking finding while a run of
  its tree is unfinished or within 45 days; a run with an open blocking finding is dropped only together with every
  run of its tree.

It also removes stale `qg-*` containers, the thumbnails of cycles untouched for 45 days, venv and node caches unused
for 14 days, `.tmp-*` install directories older than an hour, and cycles with no runs left and no artifact URL idle
for 45 days, then runs `git worktree prune` in each repository a removed run verified (teardown itself never
prunes). `calibration/`, the simplify queue and the audit ledger are out of its reach.

**Ports** are free only if `127.0.0.1`, `::1` and `0.0.0.0` all bind. The queue has its own lock (`queue.lock`).

## License

MIT. See [LICENSE](LICENSE).
