# Writing the acceptance criteria of a phase

Read this when you open a phase: an RC item's phase, or one you close with `--phase`. When its request has no acceptance criteria of its own, you write them. A ticket that already carries
criteria is the contract as written: copy them into the tests, tag them, and write none of your
own.

Either way, every criterion becomes a unit test, seen red before you change any code, and the
phase is done when each of those tests is green ("Red first", below). Red to green is the
definition of done.

When you write the criteria, you do it after reading the code and before changing it. No document
comes with them: no problem statement, no solution design, no plan.

## Order

1. Read the request whole. Keep its text; it goes at the head of the file as it was written.
2. Read the code the request touches: models, endpoints, pages, the existing feature files.
   Names, states, routes and screen texts come from the code, never from a guess.
3. Write the criteria (below), or copy the ticket's.
4. Write each criterion as a unit test tagged with its id: pytest, or vitest for a frontend
   component ("A repository whose criteria are unit tests", below). Run it by hand. It must
   fail, and fail on the rule ("Red first").
5. A criterion that is a user flow also gets a Playwright spec or a feature scenario carrying
   the same tag. Only qg runs it: never run a spec by hand and never start a local stack for it.
6. Only then change code, until every criterion's unit test is green.

## Red first

A test is the criterion only if it failed before the change and passes after it. One that was
green all along proves nothing about the work. The red you see is a unit test's, run by hand
(`uv run pytest tests/unit/test_refunds.py`, `npx vitest run src/Refund.test.tsx`); the flow's
spec goes red or green in qg's run, not on your machine.

- Write it against what you read in step 2: the routes, pages, fixtures and names that exist.
  Where the request adds an entry that is not there yet (a button, a route, a field), the test
  drives the one the request names and fails because it is missing. "It is not there" is a red.
  Its name or text comes from the request; when the request gives none, follow the names
  beside it in the code and record the choice as a dated decision.
- Read the failure. It counts when it fails on the criterion's outcome: the button not found,
  the wrong total, no email sent, a 404 on the route the request creates. It does not count
  when the test itself is broken: a wrong selector on a page that exists, a missing fixture, a
  failed login, a syntax error. Fix the test and run it again.
- A unit test that cannot even be collected, because it imports a module the change will
  create, is not a red. Drive the behaviour through what exists (the endpoint, the page, the
  public function the change alters), or add the empty function first so that the assertion
  is what fails.
- A criterion green before the change: if it is a negative the request makes a decision of
  this block ("no refund in this version") and the code already holds it, keep it as a guard
  and say so over it, `# decisión YYYY-MM-DD (agente): verde antes del cambio, guarda`
  (in a repository of Playwright specs, beside the criterion in the plan's list).
  Any other criterion green before the change means the request is already met or the test
  does not check it: read both again, and fix the test or tell the person who asked.
- A fix has one criterion: the test reproduces the defect as it was seen, red on the code that
  has it.
- Not a commit of red tests: `qg lite` runs the affected tests and such a commit is `RED`. The
  test and the code that turns it green are committed together.
- Done: at the commit that closes the phase every criterion's test is green.

## What is a criterion

One rule the request states, in a form a person can check by using the product.

- It comes from the request: a requirement it states, or a decision recorded in it. A sentence
  of context, a description of how things are today, a rule that belongs to another block or a
  consequence you inferred is not a criterion.
- Its outcome is observable: something on a screen, in a message someone receives, in a file
  someone downloads. Do not add "is recorded", "is audited" or "the service is reused" on your
  own. When the request itself demands a record ("we must record who accepted and when"), that
  is a rule: write it with exactly what is recorded, even if no screen shows it.
- One rule, one scenario. Several outcomes of the same action are `Y` lines of one scenario,
  not scenarios. The same rule over several cases is one `Esquema del escenario` / `Scenario
  Outline` with examples. Merging never drops an outcome: every outcome the request names for
  that rule stays, as a `Y` line.
- A negative is a criterion in two cases: the request states it as a decision of this block
  ("no withdrawal in this version"), or the request sets a gate (accept before seeing, be
  invited before applying) and the negative is what happens to whoever has not passed it. Do
  not write a negative for everything the request leaves out.
- A request shown on one case is about the behaviour, not the case. When it points at one
  channel, one page or one record and the code does the same thing elsewhere (the same
  component, the same writer, a sibling page of the same shape), the criterion covers every
  such place, as an outline, and a comment over it names the places you found.
- Quote the exact text of buttons, messages and emails when the request gives it.

Count before you finish: the scenarios should number about as many as the rules the request
states. Twice as many means you split rules or promoted context; merge and cut. A fix has the
one rule it restores.

Then check the request against your list, sentence by sentence:

- Every requirement, and every limit it puts on one ("published products only", "never",
  "refused"), points at a criterion or at a dated decision to leave it out. A limit buried in
  a build step counts as much as one in a list headed "criteria".
- A criterion keeps the place the request names for the outcome. "The status reaches the chat"
  is not met by a criterion on the ledger the chat reads from: either the chat is the outcome,
  or a dated decision says why it is not.

## A test proves its whole title

Before the phase closes, read each tagged test against its title. Every outcome the title
names has an assertion that fails without it. "A cancelled order sends no email and
charges nothing" with an assertion on the email and none on the charge, proves less than it says: add the assertion or shorten the title.
A title that claims more than its test checks makes the table claim more than was checked.

## The test checks the outcome where the criterion puts it

The test must reach the outcome by the same road the criterion names. A stand-in proves nothing about the criterion.
A product ships broken behind each of these stand-ins:
- reading the API when the criterion is a screen;
- typing the model's output by hand, or faking the decision model, when the criterion is what the agent answers;
- forcing a mode or a state that the product reaches on its own;
- asserting the bad behaviour as correct;
- a twin when the criterion is an external service. That row carries `real: <service>` and QA walks it against the
  real service (release skill, § 1). A twin never changes in the branch of the code that uses it.

When the right road cannot run in a unit test, the unit test stays as a regression guard and the criterion's row is
walked by QA.

## In a release repository

- Every criterion cites the grill question and the operator's answer it comes from:
  `# grill <doc> q3: "<his words>"`. A criterion with no answer behind it is a question for the
  grill, never a `decisión (agente)`. Product calls are never the agent's.
- A criterion is done when QA has walked it on the RC and no open finding cites it. A green test alone does not
  tick it. A QA finding that cites the criterion is a P1.

## When the request does not settle something

- The request contradicts itself (two lists, a decision against a table): follow the most
  recent dated decision, and say so in a comment over the scenario. If nothing dates them, this
  is a question for the person who asked.
- The request rests on something the code shows is no longer true: do not write a scenario on
  it. This is a question.
- A detail is missing and the code already answers it (a default, an existing text, who has
  access): take the code's answer.
- A detail is missing and nothing answers it: decide the plainest reading and record it over
  the scenario as `# decisión YYYY-MM-DD (agente): ...` (in the file's language). Do not ask.

Questions go to the person who asked only for the first two cases, in one message, each with
what you looked for and where. Everything else you decide, date and carry on.

## The file

`tests/e2e/features/<prd>_<slug>.feature` (the directory the repository's features live in),
in the language and step phrasing of the features already there.

```gherkin
# language: es
# Petición (2026-11-22), tal como se escribió:
#   <the request, verbatim, one comment line per line>

Característica: <the functional cluster>

  @F12-P1-AC01
  Escenario: <the rule, as a plain statement>
    Dado <one starting state>
    Cuando <one action>
    Entonces <what the person observes>
    Y <a second outcome of the same action, if any>
```

- Tags are `@<prd>-<phase>-ACnn`, numbered in file order. qg reads them: the cycle page lists
  each criterion with the result of the scenarios that carry its tag, and a failing test is
  owned by the phase of its tag.
- A scenario title is the rule in plain words ("Changing the price does not touch orders already placed"),
  not a test name.
- Comments carry scope and decisions, never logic.

### A repository whose criteria are unit tests

A criterion is a unit test whose docstring opens with its tag, the rule in plain words after it:

```python
def test_price_change_keeps_placed_orders(orders):
    """@F12-P1-AC01 changing the price does not touch orders already placed"""
```

- qg reads the tags of the docstring's first line of a `test*` function, at module level or in
  a `Test*` class or `unittest.TestCase` subclass, in any `test_*.py` or `*_test.py` file. A tag
  in a comment, a later docstring line, a helper or a test `@pytest.mark.skip` always skips
  carries nothing.
- A vitest test carries its tag in its title, as a Playwright test does (next section); qg
  tells it from a spec by its import from `vitest`.
- qg judges a pytest criterion by the run's backend stage and a vitest one by its frontend
  stage: `failed` when a failure line names the test (or its file could not be collected),
  `not run` when the stage did not run or its affected selection left the file out, `no result`
  when the stage failed with no failure line or with a full list (30, so the test's line may
  have been cut), else `ok`. A criterion that also has a spec reads the worse of the two.

### A repository whose end-to-end tests are Playwright specs

When the repository has no feature files and its end-to-end tests are Playwright specs, the
criteria are tests: one `test(...)` per criterion, its title the tag followed by the rule.

```ts
test("@F12-P1-AC01 changing the price does not touch orders already placed", async ({ page }) => {
```

- qg reads the tag in the title of a `test` or `test.describe`, and in its `tag` option
  (`{ tag: ["@F12-P1-AC01"] }`), in any `*.spec.*` or `*.test.*` file that does not import from
  `vitest`. Several outcomes of one
  rule are several `expect`s of one test; the same rule over several cases is a loop of tests.
- The request, as it was written, and the list of criteria (each id with its rule and any dated
  decision) go in the phase's plan, the file given to `qg rc add --plan` or `qg verify
  --plan`, not in comments of the spec. qg reads the ids the plan names: one with no test shows as `no test` on the cycle page.

### A criterion only the LLM battery can prove

A rule the agent's prompt holds (the refund answer names the deadline) never goes red in
the end-to-end runs, which use a mock LLM: its test is a battery scenario. Tag it in the
scenario's own `tags` field, after its `id` field, and list the id in the battery stage of the
verify.json qg reads (the default branch's, or the open RC's `rc/vNNN` while an RC is open; its `run` list
or `scenarios`):
`Scenario(id="refund-02", ..., tags=["refunds", "@F01-P1-AC03"])`. qg reads only that field,
never a comment; its red is the battery run that fails it, and the cycle page judges the
criterion by that id's battery outcome.

## Three scenarios, and two that are not criteria

```gherkin
  Scenario: Changing the price does not touch orders already placed
    Given orders placed at the old price
    When the owner changes the price of the product
    Then no existing order changes its total
    And no customer is notified

  Scenario Outline: Each import failure has its own message and way out
    Given the customer starts the import of their contacts
    When the import fails because of <reason>
    Then they see a message for that failure
    And they are offered a way out: retry, fill it in by hand or upload a file

    Examples:
      | reason            |
      | malformed URL     |
      | profile not found |
      | provider down     |

  Scenario: No refund from the app in this version
    # Out of scope on purpose (decision of the request)
    Given a paid order
    When the customer opens it
    Then there is no "Refund" button
    And the order shows how to reach support
```

Not criteria:

- "Search bar for projects": it does not say what is searched, what an empty result shows or
  who sees what. Whatever gets built would pass it.
- "The existing flow has been audited before it is reused": a step of the work. Nobody can
  observe it in the product.
