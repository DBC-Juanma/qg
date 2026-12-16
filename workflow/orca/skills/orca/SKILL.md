---
name: orca
description: Shows qg's workers inside Orca - opens a worker's session in an Orca tab, passes a brief to a session that lives in an Orca terminal, and labels its worktree. Use after `qg worker` or `qg rc handoff` when the operator works in Orca, and when a handoff exits with the brief's path because the session is in a terminal.
---

# qg inside Orca

An extra. qg makes the worktree and starts the session by itself with `git worktree` and `claude --bg`; this skill
only shows that work in Orca. Never create the worktree or launch the agent through Orca: the worker would miss the
coder card, the project's worker profile and the item's session id.

Orca lists by itself the worktrees qg makes, so there is nothing to register.

**Open a worker in a tab.** `qg worker` prints `OK <name> <worktree> <session id>`; for a handoff, `claude agents`
lists the session `<rc>-<item id>` and `git worktree list` its worktree.

```
orca terminal create --worktree path:<worktree> --title <name> --command "command claude attach <session id>"
```

`command` skips a shell alias of `claude`, which can start a new session in place of attaching. Closing the tab leaves
the session running. If the session was woken with a new brief and the tab went dead, open it again.

**Pass a brief to a session in an Orca terminal.** `qg rc handoff` cannot message a session in a terminal, so it exits
with the brief's path. Find the terminal of that session's worktree and send it the path:

```
orca terminal list --worktree path:<worktree> --json
orca terminal send --terminal <handle> --text "Read <brief path> and do it." --enter --wait-submit 15
```

Send only to the session that holds that item. Read the screen first (`orca terminal read --terminal <handle>
--screen`): a terminal that shows a shell or another session is not it.

**Label the worktree**, if it helps the operator:

```
orca worktree set --worktree path:<worktree> --comment "<item and state>"
```
