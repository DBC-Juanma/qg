# qg carries the release flow by itself — design

Grill of 2026-12-10 with the operator, on the gaps found running a first RC. The goal is that qg (CLI, workflow plugin, guard, skills) enforces the release flow on its
own: no session should depend on the operator or the release manager explaining it.

The design has these parts:
- **Return path:** the hook records every merge it lets through back into the inbox.
- **Seat holder's view:** the seat holder sees new inbox entries, unregistered work and runs in one line, shown
  only when something changed, and the seat loop's next step (`qg rc next`) on every prompt.
- **`qg rc handoff`:** the seat holder starts or messages a project session with one command.
- **No verify in place on a primary checkout:** no repo verifies in place on its primary checkout, and in-place
  runs remove the files their stages created.
- **One shell parser:** the guard judges commands through a single shell parser, so quoted text and reads stop
  being refused.
- **`qg rc adopt`:** converts an open old-format RC to the front-matter format.

Score of this feature: 4 of 5. The signals that held: open choices, several layers (CLI, guard, skills, orca),
three or more briefs, and an area governed by the release decisions.

## Terms

- **release repo**: a repository whose `.qg/verify.json` has `release_branches`. All its work enters through an
  RC. *Avoid*: "protected repo".
- **protected branch**: the branch `config.default_branch` resolves: the branch origin/HEAD points to, else
  `master`, else `main`. When the open RC lives on `rc/vNNN`, it moves only by the seat holder's fast-forward to a
  READY sha.
- **landing branch**: the branch registered work lands on: the open RC's `rc/vNNN`. An RC opened before the
  RC-branch model lands nothing while open until `qg rc cut`, and on the protected branch once past open.
- **seat holder**: the session that holds the release seat of a release repo, i.e. the release manager. It
  writes no code. *Avoid*: "coordinator", "RM".
- **RC inbox**: the entries `qg rc propose` appends to `RC_INBOX/<repo_key>.jsonl`. They wait for the seat
  holder to accept them into the RC. *Avoid*: "queue".
- **registered branch**: a branch named in the `branch` (one name or a list) of an open (in or merged) item of an
  unfinished RC, or of a pending inbox entry.
- **unregistered work**: a branch, a worktree or a commit on the landing branch that matches no open RC item
  and no inbox entry. *Avoid*: "orphan work".
- **primary checkout**: the repository's main worktree (the first line of `git worktree list`), shared by every
  session that opens the project. Linked worktrees (orca, feature) are not primary.

## Why

The operator told a release manager on 2026-12-10: "no quiero tener que decirte cómo funciona QG;
asegúrate que QG como librería es capaz de inyectar la lógica y conocimiento como es debido". On 2026-12-09/10,
every rule below either had to be said by the operator or was improvised by the release manager:

1. `qg rc` could not see an RC file in the old format.
2. Three sessions built outside any RC.
3. A session skipped a required grill.
4. A batch verify broke when another session merged mid-run.
5. A Playwright leftover blocked the next verify.
6. The guard refused harmless commands because of their text.
7. Handoffs had no path.

qg must make each rule happen without anyone saying it.

## Locked decisions

### D3 — Verify never runs in place on a primary checkout; in-place runs clean up after themselves (gaps 4, 5; Q2, Q11)

**Decision for Q2: A. Every verify gets its own tree on a shared checkout.**

- **Scope (Q11=A, any repo):** a `qg verify` started from the primary checkout always gets its own detached
  worktree, as batch and release runs already do (`cli.py:664`, `cli.py:794-820`). In-place runs remain only in
  linked worktrees.
- **Merges** into the protected branch are never blocked during a run.
- **Cleanup:** after an in-place run, qg removes the untracked files that its stages created. The set is
  computed as untracked-after minus untracked-before, and gitignored paths are excluded. A later verify is no
  longer refused because of files such as `web/test-results/`.

| Option | UX | Correctness | Risk | Cost |
|---|---|---|---|---|
| **A. Own worktree on the shared checkout; in-place runs clean their leftovers** | **good** | **good** | **good** | **mixed** |
| B. Stay in place; the guard denies merges while a verify of the repo runs; `qg init` adds ignores | poor | mixed | mixed | good |
| C. Both | poor | good | good | mixed |

**Why A:** a run verifies a sha, not a checkout. Its own tree removes the race at the root and leaves the shared
checkout clean, and nobody is locked out during a 30–60 minute batch.

**Rejected options:**
- B turns a long run into a lock on every session of the repo, and it hides the leftovers with a per-project
  `.gitignore`.
- C adds B's lock without any extra protection.

**Weakest axis, cost:** every verify started from a primary checkout pays for setting up its worktree
(`node_modules` links, setup), which in-place runs avoided.

### D5 — The guard judges commands through one shell parser (gap 6; Q7)

**Decision: A. One shlex-based parser for every release rule.**

- **What is judged:** only real commands and their arguments.
- **Data, not commands:** quoted arguments and heredoc bodies, such as `--prompt`, `--body` and `-m`.
- **Reads always pass:** reads of `releases/` (`git show/log/diff/cat-file`, `cat`, `head`, `Read`).
- **Commits:** judged by the paths they commit (index plus pathspecs, or `-a`), never by other sessions'
  untracked files.
- **Seat-file rule:** it moves from a substring test (`guard.py:1675`) to the parser. Only commands that write
  or delete the seat files are denied.
- **Fail closed:** the bodies of `bash -c`, `sh -c`, `eval`, `$(...)`, backticks, command runners (ssh, su,
  watch, …) and heredocs a shell reads are judged as lines of their own. A line the parser cannot split falls back
  to its raw text and is denied when it names what a rule protects: the landing or protected branch, `releases/`
  or the seat files.

| Option | UX | Correctness | Risk | Cost |
|---|---|---|---|---|
| **A. One shlex parser; quoted args are data; reads pass; commits judged by their paths; fail closed** | **good** | **good** | **mixed** | **good** |
| B. Keep the regexes and add exceptions (ignore text after `--prompt`/`--body`, a reads allowlist) | mixed | poor | mixed | good |

**Why A:** today three methods give different answers for the same line: `executed_commands` splits by regex and
ignores quotes (`guard.py:703`), the substring test runs over raw text (`guard.py:1675`), and only `walk_commits`
uses shlex (`guard.py:1194`). Each exception in B is one more patch over text, and the next quoted command fails
again.

**Weakest axis, risk:** shell is wide. Fail-closed on the dangerous forms covers it.

**Evidence from this session:** the guard denied `git show HEAD:releases/rc-v001.md` (a read). It also denied the
grill's own `server.mjs patch` heredoc, because a question's text named the seat command.

### D6 — `qg rc handoff` starts or messages the project session (gap 7; Q9)

**Changed 2026-12-15.** qg no longer depends on Orca: the handoff makes the worktree with `git worktree add`, starts
the session with `claude --bg` and resumes it with a later brief. `orca-worker` is gone; `qg worker` took its place.
What follows is the decision as it was taken.

**Decision: A. `qg rc handoff ITEM --brief FILE`.**

- **Live session:** when a live project session is registered for the item, the command sends it the brief
  through `orca orchestration send --type handoff`.
- **No live session:** it launches a `claude` session through `orca agent launch`, with the brief as the prompt:
  in a new Orca worktree `<rc>-<item id>` cut from `rc/vNNN` when the open RC lives on one, else in the repo.
- **Record:** it stores the session's handle on the item.
- **Guard:** the seat holder may run this command, and is denied `orca agent launch` and `orca-worker` by hand.
- **Outside Orca:** it prints the prompt and the directory to launch by hand. It never fails silently.

| Option | UX | Correctness | Risk | Cost |
|---|---|---|---|---|
| **A. `qg rc handoff` sends to the live session or launches one; handle stored on the item** | **good** | **good** | **mixed** | **good** |
| B. Documentation only (the release skill explains the orca recipe) | poor | mixed | mixed | good |
| C. Mailbox: any session of the repo picks the handoff up at its next prompt | mixed | mixed | poor | good |

**Why A:** one command does the whole job ("one command, no flags"), and it leaves the item ↔ session link that
D8's return path uses.

**Rejected options:**
- B is exactly what proved insufficient.
- C hands a handoff to whoever passes by, and two sessions can take the same one.

**Weakest axis, risk:** coupling qg to orca. Outside orca the command degrades to printing the launch.

### D8 — No readable RC means no landing (asked after the grill, 2026-12-10)

Asked by AskUserQuestion after Finish, from the advisor's review of this doc. The operator accepted the
recommendation.

- **No readable open RC:** in a release repo with no readable open RC, the gate denies commits and landings onto
  the landing branch. That covers an old-format file and a repo with no
  `rc-v001.md`. The denial says the seat holder must run `qg rc adopt vNNN` or `qg rc new`.
  - Rejected: letting work through with a warning, which is how sessions came to build outside any RC.
  - Consequence for rollout: none in the end. Every open RC had front matter when the gate went live.

## Open threads

- **Vendor-URL refusal:** the handoff says a prompt text containing a vendor URL was refused inside
  `orca agent launch --prompt`. guard.py has no URL check, so that refusal came from another hook or rule. It is
  not located yet, and nothing is briefed for it until it is found.
- **Acceptance wording:** the handoff's acceptance line says "a merge during a running batch is refused". The
  operator chose the opposite in Q2: merges are never blocked, and the run gets its own tree. The report to
  the release manager must say so explicitly.
