# Release reference

Read the part you need; SKILL.md holds the flow itself.

- [The release seat and the guard](#the-release-seat-and-the-guard)
- [The files](#the-files)
- [Forced deploys](#forced-deploys)
- [Legacy RCs](#legacy-rcs)

## The release seat and the guard

Each project has one release seat. The first session that does a release action in the project while its seat
is free takes it (the guard records it and says so in a context line), and the seat frees when that session ends;
no one names the holder. The guard alone writes the seats: it denies every session any command mentioning
`release-manager` or `release-seats`.

In a repository whose default branch's `.qg/verify.json` lists `verify.release_branches`, while the holder runs the
qg guard denies every other session (its subagents included), naming the holder:

- `qg verify --release` or with QA, and `qg check --unverified`;
- the deploy script that `verify.deploy_command` names (none when the key is absent);
- creating, moving, pushing or deleting `rc/` branches other than a merge into the open `rc/vNNN`, and any
  `git push` other than an explicit remote with explicit plain branches that are not `rc/`;
- editing `releases/rc-v*.md` (the rest of `releases/`, plans and grills included, is ordinary);
- `qg rc new|adopt|cut|add|rm|defer|move|set|handoff|launch|sync|close|fold`.

It matches the command text whatever wraps it. `qg rc show` (which names the holder), `qg rc next` and
`qg rc review` stay open to every session, and so does reading `releases/` with plain readers (`cat`, `grep`,
`sed -n 'N,Mp'`, `git log|show|diff`, ...) or the Read tool. A script fed to an interpreter that names an RC file or
writes an `rc/` ref is judged as a write.

Once the RC is launched, the guard denies every session, the holder included, an edit or a commit of an item's plan
unless one of the plan's `Grill:` lines names a grill the operator finished after the launch. No session writes a
grill's `events.jsonl`: only the grill page does, and qg reads the operator's Finish from it.

How code lands, for every session, the holder included:

- Any branch merges into the open RC's `rc/vNNN` once `qg review B` has reviewed its tip and every finding but
  the suggestions (`simplify`, `rules`) is closed: fixed by a new commit that a new `qg review B` finds resolved, or dismissed by the holder with
  `qg review dismiss ID --why "..."`, which the RC TODO shows under the item. The guard refuses the merge
  otherwise, fix branches included. `qg rc open ID "text"`, run by the coder, adds what the item leaves open as a
  finding that blocks the same way; a twin finding is never dismissed. Every other write to `rc/vNNN` stays with
  the holder, whose own commits there touch only `releases/`. Cutting a new branch from `rc/vNNN` is open to anyone.
- A merge that stops on a conflict is aborted with `git merge --abort` run alone from the checkout on `rc/vNNN` and
  resolved on the branch, never on `rc/vNNN`.
- The guard judges a git write by the checkout it runs in: reach your worktree with `cd <literal path> && git ...` or
  `git -C <literal path> ...`, and never route a denied command through a script or wrapper.
- The default branch takes nothing but the holder's `git merge --ff-only <sha>`, or a push that moves the remote
  default branch to `<sha>`, where `<sha>` is the READY sha of an RC whose status is `ready`.
- With no readable open RC nothing lands until the holder runs `qg rc adopt vNNN` (an open RC in the old
  hand-written format: it converts it to front matter and commits) or `qg rc new`.

While you hold the seat, the guard adds one line to each prompt: the next step always, and, when they changed, the
landings and inbox entries still pending, unregistered work and qg runs of the repo that started or finished.

## The files

- `releases/rc-vNNN.md` in the project repo, one per RC, created by `qg rc new` (the first) or `qg rc close` from
  `templates/rc.md` of this plugin. The project allows them past qg lite's new-markdown rule with `"releases/**"` in
  `.qg/verify.json` `rules.markdown_allow`.
- qg writes the YAML front matter and, between the `<!-- qg:... -->` markers, the header and the release's one TODO:
  one section per live item with its AC lines (ticked when every covering test passed in the newest finished verify
  or release run of `rc/vNNN` and the newest release's QA walked and passed the rows that cover it with no open
  finding citing it, else `QA no lo ha visto`), its QA lines (the plan's `### N.` topics, or with none its table
  rows, each ticked once the newest release walked the flow named after it with no open finding on it) and its fix
  lines (its blocking rows, ticked once merged, and the failing tests that carry its AC tags), then
  `## Sin item`, `## Asked and not in the RC yet` (every pending inbox entry as of the file's last `qg rc` write:
  its number, title, date, who asked, notes in full, plan, branch and whether it comes from a finished grill; not
  in a finished RC), `## Arrastrados` (each carried finding once with the runs it came from, then the QA walk gaps,
  ids `G-`, counted per text under `### QA walk gaps`; the front matter keeps every entry), `## Aplazados` and
  `## Runs`. Never edit inside the markers: it is lost on the next write. Decisions, Deploy and other prose outside
  them stay hand-written, on `rc/vNNN`.
- Every `qg rc` write commits only the RC files it touched, on `rc/vNNN`, in the repository's checkout, and refuses
  when that checkout is not on `rc/vNNN` or an RC file has uncommitted edits.
- Status: `open` → `verifying` (launched) → `fixing` or `ready` (after `qg rc sync`) → `closed` (deployed, by
  `qg rc close --deployed`), or `abandoned`. `qg rc reopen --why TEXT` takes a `verifying` or `fixing` RC back to
  `open`. `qg rc show` prints the RC (`--json` for the front matter).
- Several unfinished RCs are folded into the oldest with `qg rc fold vNNN`.

**Phase tags.** Every QA item carries a `PRD:phase` tag and a plan on `rc/vNNN`, and its branch name and merge commit
subject start with the tag. That is how qg tells which phase a commit touches: a phase's passed QA is carried while
its plan is the same and the commits since touch nothing of it (the paths its plan declares on `paths:` lines, else
the files of the commits that name it). Release files, `.qgignore`d files, tests, docs and task notes never touch a
phase; an untagged merge's files count as every phase's own.

## Forced deploys

Only on the operator's order, a commit is deployed without a READY verdict: the holder runs
`qg check <sha> --env prod --unverified REASON --order "<the operator's words>"`, deploys, and records it in the RC
file's Deploy section. The commit joins the RC (`qg rc add`) and merges into `rc/vNNN`, so the next release run
verifies it.

The normal way is the hotfix lane, minutes long: cut the branch from the commit in production, fix, then `qg lite`
(static checks and the tests of what it touches) and `qg review B` on its tip. With both clean that same `qg check`
records a `hotfix`; without them it records an `unverified` deploy and prints what is missing. Add `--dry-run` to see
which one it would be. `qg review` needs an open RC on `rc/vNNN`: with none, open one (`qg rc new`) first.

## Legacy RCs

An RC launched before the RC branch was cut at open (no `cut_at_open`, status past `open`) finishes the old way: its
`rc/vNNN` was cut at launch, qg rc writes stay on the default branch, and on READY the holder merges `rc/vNNN` into the
default branch and closes with `--deployed <merge sha> --env <env>`. On such a default-branch RC a branch still lands
only once registered (`qg rc propose --branch B`, accepted with `qg rc add --from-inbox N`). An RC still `open`
without the marker is migrated by `qg rc cut`, from a checkout on the default branch at its tip.
