# Writing the acceptance criteria of a phase

Read this when you open a phase (work that will close with `--prd` and `--phase`). When its
request has no acceptance criteria of its own, you write them. A ticket that already carries
criteria is the contract as written: copy them into the tests, tag them, and write none of your
own.

Either way, every criterion becomes a test you see red before you change any code, and the
phase is done when each of those tests is green ("Red first", below). Red to green is the
definition of done.

When you write the criteria, you do it after reading the code and before changing it. No document
comes with them: no problem statement, no solution design, no plan.

## Order

1. Read the request whole. Keep its text; it goes at the head of the file as it was written.
2. Read the code the request touches: models, endpoints, pages, the existing feature files.
   Names, states, routes and screen texts come from the code, never from a guess.
3. Write the criteria (below), or copy the ticket's.
4. Write each criterion as its test and run it. It must fail, and fail on the rule ("Red
   first"). Record each red in the phase's plan.
5. Only then change code, until every criterion's test is green.

## Red first

A test is the criterion only if it failed before the change and passes after it. One that was
green all along proves nothing about the work.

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
- Where the red goes: the phase's plan (the file given to `qg verify --plan`), a section "Red
  before the change" with, per criterion, its id, the command run and the failure line. Not a
  commit of red tests: `qg lite` runs the affected tests and such a commit is `RED`. The test
  and the code that turns it green are committed together.
- Done: at the commit that closes the phase every criterion's test is green, and each one has
  its red in the plan or a dated guard decision. One with neither is not proven.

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
names has an assertion that fails without it. "Once disconnected, webhooks and checkouts reach
nothing" with assertions on the webhook and the store's profile, and none on a checkout link
opened after the disconnect, proves less than it says: add the assertion or shorten the title.
qg shows a criterion `ok` when its tests pass, so a title that claims more than its test makes
the table claim more than was checked.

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

### A repository whose end-to-end tests are Playwright specs

When the repository has no feature files and its end-to-end tests are Playwright specs, the
criteria are tests: one `test(...)` per criterion, its title the tag followed by the rule.

```ts
test("@F12-P1-AC01 changing the price does not touch orders already placed", async ({ page }) => {
```

- qg reads the tag in the title of a `test` or `test.describe`, and in its `tag` option
  (`{ tag: ["@F12-P1-AC01"] }`), in any `*.spec.*` or `*.test.*` file. Several outcomes of one
  rule are several `expect`s of one test; the same rule over several cases is a loop of tests.
- The request, as it was written, and the list of criteria (each id with its rule and any dated
  decision) go in the phase's plan, the file given to `qg verify --plan`, not in comments of the
  spec. qg reads the ids the plan names: one with no test shows as `no test` on the cycle page.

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
