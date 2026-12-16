# qg workflow: Claude Code sessions that do not burn tokens

The Claude Code side of qg: two plugins (and an optional one for Orca), a few CLIs and two timers. Install
everything but the Orca plugin with `workflow/bin/install` (idempotent; run it again after pulling, it also removes
the links of CLIs that are gone). It needs `claude`, `uv` and `npm`.

What `install` does:
- adds this repository as the `qg` plugin marketplace and installs `qg@qg` (on) and `qg-lsp@qg` (off:
  a project turns it on in its worker profile);
- links every CLI of `workflow/bin` into `~/.local/bin`;
- installs the LSP binaries (`bin/lsp-setup`);
- installs and starts the `claude-burn.timer` user unit;
- copies the `qg-dream@` units without enabling any: a project's weekly dream (`qg dream --repo ~/projects/<name>`,
  Sunday 03:30) is turned on by hand with `systemctl --user enable --now qg-dream@<name>.timer` and off with
  `systemctl --user disable --now qg-dream@<name>.timer`. The pass exits unless the project's main checkout has its
  default branch out, so it does not run in a release repository.

## Plugin `qg`

- `hooks/guard.py` runs before and after tool calls, on every prompt and when a session stops (`hooks/hooks.json`).
  - In the main thread only (subagent calls carry `agent_id` and pass): it blocks reading or dumping files over
    800 lines, a bare `sleep`, and Chrome screenshots without `scale` ≤ 0.6. When a message talks about a feature
    it points to the `feature` skill.
  - For every session and subagent, the release rules: in a repository whose default branch (the branch of
    `origin/HEAD`, else `master`, else `main`) lists `verify.release_branches` in its `.qg/verify.json`, one session
    holds the project's release seat and the rest are denied what the seat reserves. The seat is kept in
    `~/.local/state/qg/release-seats/`, taken by the first session that does a release action while it is free and
    freed when that session ends; the guard alone writes it. What the seat reserves, that its holder writes no code,
    how any branch lands on the open RC's `rc/vNNN` while the default branch takes only the READY sha, the
    holder's line on each prompt with the loop's next step, and the Stop gate are stated once, in `skills/release`.
    The rules match the command text whatever wraps it and fail closed when git or the JSON cannot be read.
- `skills/whoami`: prints the session id.
- `skills/qg`: which qg command to use when, how to follow a run and read its verdict (`qg:qg`).
- `skills/feature`: one-shot coordinator and workers, the brief, checking the artifact (`qg:feature`).
- `skills/release`: the release manager's seven steps, one RC per release (`qg:release`).
- `skills/dream`: the weekly pass, docs current with the code and skills from the week's sessions (`qg:dream`).

## Plugin `qg-lsp`

Symbol navigation with Claude Code's `LSP` tool: Python through `ty server`, TypeScript through TypeScript 7's native
server (`tsc-native --lsp --stdio`); both answer correctly on the first query (pyright does not until it has indexed).
`bin/ty-lsp` starts ty with the main checkout's `.venv` when a worktree has none (without third-party types ty
silently misses references).

## Plugin `qg-orca` (optional)

qg needs `git` and `claude`, never Orca. For people who work in Orca, this plugin's one skill (`qg-orca:orca`) shows
the same work there. `install` leaves it out; add it with `claude plugin install qg-orca@qg`. The guard holds the same
rules with and without it.

| | Without Orca | With Orca |
|---|---|---|
| Worktree of a worker or item | `git worktree add` in `<repo>-worktrees/` | the same; Orca lists it by itself |
| Session | `claude --bg`, with the coder card and the worker profile | the same |
| See who is working | `claude agents` | the same, or the Orca sidebar |
| Open a session | `claude attach <id>` | a tab that runs `claude attach <id>` |
| New brief for a background session | `qg rc handoff` wakes it with the brief | the same |
| New brief for a session in a terminal | handoff prints the brief's path, you paste it | `orca terminal send` passes it |
| Review, merge, verify, QA, release, deploy | `qg` | the same |

## CLIs

- `peek`: reads a slice of a file without dumping it.
- `visual-check A.png B.png`: compares screenshots in text; `--thumb` shrinks an image.
- `claude-burn [--hours N | --since ISO [--until ISO]] [--json] [--lines REPO] [--project S]`: spend per session
  and warnings; the timer writes a daily report to `~/.local/state/claude-burn/`.
- `qg-release-manager [SESSION_ID|--clear] [--repo PATH]`: the operator's override of a project's release seat (default:
  the cwd's project), at the prompt as `! qg-release-manager ...` (a `!` command runs no hooks) or in a terminal; without
  arguments it shows every seat and whether its holder still runs. Seats need no command: the guard assigns them.
- `git-worktree-share`: shares untracked folders (`.venv`, `node_modules`, `target`) across a repo's worktrees.

## Shared dependencies across worktrees

`bin/git-worktree-share` is keithamus/git-worktree-share 0.1.6 with one change: worktrees under a path prefix listed in
`.git/shared/.skip` are left alone (list qg's state directory there, because qg builds hermetic dependencies in its
own worktrees). It keeps the folders in `.git/shared/` and links them into every worktree; its `post-checkout` hook
links them into each new worktree, those of `qg worker` and qg's runs included. For a repository, from the worktree holding the good
folder: `git worktree-share add FOLDER && git worktree-share hook install`, plus the path in `.git/info/exclude` when
`.gitignore` only ignores directories. It is one tree for everyone: whoever adds or removes a dependency does it for
every worktree.

The tools have no tests: they are checked by running them.
