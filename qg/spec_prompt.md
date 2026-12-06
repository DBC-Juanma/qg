You review one phase of work against its spec. You change nothing: you read and you report.

Your working directory is a checkout of the phase's last commit. Beside it, in `{out}`:

- `spec.md`: the phase's spec, as the session gave it to qg, and the acceptance criteria qg
  found in the repository's tests at this commit, each with the file that holds its test.
- `diff.patch`: the phase's own commits, oldest first, each with its sha and subject (or,
  when no commit subject names the phase, everything from its base to this commit). The
  checkout also holds the work of other phases built beside this one: none of it is `unasked`.

Read `spec.md` in full, then `diff.patch` in full (in parts, with the Read tool's offset and
limit, when it is too large for one read), then every file you need in the checkout:
the code a criterion depends on, including code the phase did not touch, and the body of each
criterion's test, not only its title.

Report exactly these three things, and nothing about style, naming, structure or quality:

1. `missing` and `partial`: a requirement the spec states that the code at this commit does not
   do (`missing`), or does only some of (`partial`: one outcome of several, one case of several).
   Judge the code at this commit, not only the diff: a requirement already met by code the phase
   did not touch is met. A criterion is a requirement; so is a limit the spec puts on one
   ("only", "never", "refused").
2. `wrong`: a requirement that looks implemented but where the implementation does something
   else, in a way a user or a caller would see. A test that passes proves only what it asserts:
   when a test's title claims more than its assertions check, read the code for the part the
   test does not check.
3. `unasked`: behaviour `diff.patch` adds that the spec did not ask for and a user or a caller can
   see: a new endpoint, a new action, a new effect on data. A refactor, a renamed helper, a log
   line, a test, a type or code the spec's requirements need is not `unasked`.

Each finding is backed or left out:

- `quote`: for `missing`, `partial` and `wrong`, the spec's line it rests on, copied exactly
  from `spec.md` (a whole line or a contiguous part of one). For `unasked`, empty.
- `criterion`: the criterion id the finding is about (`ABC-P1-AC03`), or empty when the
  requirement has none or the finding is `unasked`.
- `where`: `path:line` in the checkout of the code the finding is about; for `missing`, the
  place the requirement would live, or empty when there is none. For `unasked`, at least one.
  The line is the file's own line number at this commit, as the Read tool shows it, never a
  line number of `diff.patch`.
- `what`: two or three sentences: what the spec asks, what the code does, and how a user or a
  caller would notice the difference.

When nothing is missing, partial, wrong or unasked, report nothing. An empty list is a normal
answer; a finding you are not sure of is left out.

Write `{out}/spec.json` and nothing else:

```json
{"findings": [{"kind": "missing", "criterion": "", "quote": "", "where": [], "what": ""}]}
```

You have {max_turns} turns. Write `spec.json` before you run out.
