# qg workflow: Claude Code sessions that do not burn tokens

The Claude Code side of qg: a plugin, a few CLIs and a timer. Install everything with `workflow/bin/install`
(idempotent; run it again after pulling). It needs `claude`, `uv` and `npm`; `orca-worker` also needs the `orca` CLI.

What `install` does:
- adds this repository as the `qg` plugin marketplace and installs `qg@qg` (on) and `qg-lsp@qg` (off:
  a project turns it on in its worker profile);
- links every CLI of `workflow/bin` into `~/.local/bin`;
- installs the LSP binaries (`bin/lsp-setup`);
- installs and starts the `claude-burn.timer` user unit.

## Plugin `qg`

- `hooks/guard.py`, main thread only (subagent calls carry `agent_id` and always pass). It blocks reading or dumping
  files over 800/200 lines, a bare `sleep`, and Chrome screenshots without `scale` ≤ 0.6. When a message talks about a
  feature it points to the `feature` skill. Release rules apply to every session and subagent: in a repository whose
  master (else main) `.qg/verify.json` lists `verify.release_branches`, only the release manager session runs
  `qg verify --release` or with QA, `qg check --unverified`, the script named by `verify.deploy_command` (none when
  the key is absent), creates/pushes/deletes `rc/` branches and edits `releases/*.md` (matched on the command text whatever wraps it, so it over-denies quoted mentions; scope fails
  closed when git or the JSON cannot be read); no session runs a Bash line mentioning `release-manager` or writes
  `~/.local/state/qg/release-manager`.
- `skills/whoami`: prints the session id, for `! qg-release-manager <session_id>`.
- `skills/qg`: which qg command to use when, how to follow a run and read its verdict (`qg:qg`).
- `skills/feature`: one-shot coordinator and workers, the brief with its budget, checking the artifact (`qg:feature`).
- `skills/release`: the release manager's procedure, one RC per release (`qg:release`).

## Plugin `qg-lsp`

Symbol navigation with Claude Code's `LSP` tool: Python through `ty server`, TypeScript through TypeScript 7's native
server (`tsc-native --lsp --stdio`); both answer correctly on the first query (pyright does not until it has indexed).
`bin/ty-lsp` starts ty with the main checkout's `.venv` when a worktree has none (without third-party types ty
silently misses references).

## CLIs

- `orca-worker NAME BRIEF [--repo DIR] [--model ID] [--effort LEVEL] [--dry-run]`: one command to launch an Orca
  worker. Runs `brief-lint`, creates the worktree (`orca worktree create`) and opens a terminal running `claude`
  with `--settings <repo>/.claude/worker-profile.json` when the project has one (the flag beats the main checkout's
  settings), in auto permission mode (`--permission-mode auto`): Claude Code's classifier approves safe actions and
  stops risky ones, instead of skipping every permission check. The profile belongs to the project and is versioned with it.
- `brief-lint`: checks a brief has what a worker needs (paths, how to verify, a report cap) before launch.
- `peek`: reads a slice of a file without dumping it.
- `visual-check A.png B.png`: compares screenshots in text; `--thumb` shrinks an image.
- `claude-burn`: spend per session and warnings; the timer writes a daily report to `~/.local/state/claude-burn/`.
- `qg-release-manager [SESSION_ID|--clear]`: the operator names the release manager session. Run it at the prompt as
  `! qg-release-manager <id>` (a `!` command runs no hooks) or in a terminal; without arguments it
  shows the holder (operator only too).
- `git-worktree-share`: shares untracked folders (`.venv`, `node_modules`, `target`) across a repo's worktrees.

## Shared dependencies across worktrees

`bin/git-worktree-share` is keithamus/git-worktree-share 0.1.6 with one change: worktrees under a path prefix listed in
`.git/shared/.skip` are left alone (list qg's state directory there, because qg builds hermetic dependencies in its
own worktrees). It keeps the folders in `.git/shared/` and links them into every worktree; its `post-checkout` hook
links them into each new worktree, Orca's and qg's included. For a repository, from the worktree holding the good
folder: `git worktree-share add FOLDER && git worktree-share hook install`, plus the path in `.git/info/exclude` when
`.gitignore` only ignores directories. It is one tree for everyone: whoever adds or removes a dependency does it for
every worktree.

No tests: these tools are checked by running them.
