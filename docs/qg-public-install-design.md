# qg public: one plugin, curl | bash install, `qg setup`, README

We are publishing qg on GitHub (DBC-Juanma/qg, already public) as one product: the CLI and runner, plus a single
Claude Code plugin, also named `qg`. That plugin carries the working flow that already works: the qg, feature,
release, dream and whoami skills, the guard and the tools; the LSP ships beside it as the plugin `qg-lsp`.

A newcomer installs everything with one `curl | bash` line, or pastes a prompt into a coding agent. Then they run
`qg setup` inside a project to activate it.

## Terms
- **installer**: `install.sh` at the repository root. It is what `curl -fsSL …/install.sh | bash` runs. *Avoid:* setup
  script.
- **assistant**: `qg setup`, run inside a project. It checks the machine, starts the runner, proposes the config,
  writes and commits it, enables qg and proves the setup with a first `qg lite`. *Avoid:* wizard, onboarding.
- **plugin**: the Claude Code plugin `qg`, from marketplace `qg`. It holds every skill, hook and tool of the flow.
  *Avoid:* workflow plugin.

## Why
The operator, 2026-12-09:
- "quiero un readme que explique como se instala y quiero 1 comando curl | bash y un prompt que se pueda copiar y pegar
  para instalarlo desde agentes. Ademas quiero un asistente o alguna manera sencilla (en el prompt) para activarlo y
  configurarlo en un proyecto". (A README explaining how to install, one `curl | bash` command, a copy-paste prompt
  so agents can install it, and an assistant or some simple way, in the prompt, to activate and configure it in a
  project.)
- On the split between qg and its workflow: the skills and generic things are part of qg, not of Claude Code or of a
  company. No company's or project's logic is mixed in, but the flow works and should be the standard way.

## Locked decisions

### One plugin `qg`, the flow is the standard (Q1)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| A. Installer installs qg and its skill only; the workflow is an optional separate line | mixed | mixed | good | good |
| B. As D, but the Orca-dependent tools stay optional | mixed | good | good | good |
| C. One plugin with everything, keeping today's names | mixed | mixed | poor | good |
| **D. One plugin `qg` (skills qg, feature and release, guard, tools, LSP), always installed; no company branding, no project's logic** | good | good | good | good |

**Decision: D.**
- **Names:** marketplace `qg`, plugin `qg` and an LSP plugin `qg-lsp`.
- **Skills:** they live together in the plugin and are invoked as `qg:feature`, `qg:release`, `qg:qg`, `qg:dream`,
  `qg:whoami`.
- **Project-specific logic removed:**
  - The deploy script's name is read from the project's `.qg/verify.json` instead of being hardcoded.
  - The home path in claude-burn is derived from `Path.home()`.
  - The twins directory is named after the repository (`<tmp>/<repo-name>-twins/`).

A lost because it leaves `qg rc` without its skill and its protection. B splits a flow that should be one standard.
C ships a company's branding.

### No sudo in the installer (Q2)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. Never sudo: install what needs no root; `qg doctor` prints the exact distro command for what is missing; the agent prompt has the agent ask the user to run it** | mixed | good | good | good |
| B. The installer runs sudo apt/dnf/pacman itself | good | mixed | poor | good |

**Decision: A.** A `curl | bash` that runs sudo and installs docker is what sensible people refuse to run, and under an
agent the sudo prompt hangs. What A gives up is one manual step when docker or bubblewrap is missing.

### `qg setup`, one command in the project (Q3)

| Option | UX | Correct | Risk | Cost |
|---|---|---|---|---|
| **A. `qg setup` chains doctor → runner started → shows what it detected and asks once → writes the config → commits `.qg/` and the notes on the current branch → `qg enable` → a first `qg lite`; `--yes` skips the question** | good | good | mixed | good |
| B. No new command; the agent prompt chains the existing commands | mixed | mixed | mixed | mixed |
| C. As A without the commit | mixed | good | good | good |

**Decision: A.** One command works the same for a person and an agent. Its weakest axis is risk: it commits in the
user's repo. The commit holds only the files `qg init` writes, and happens only after a yes or `--yes`; setup commits
nothing when init has nothing to write or when the current branch is not the protected ref and already holds
`.qg/verify.json`, and stops when doctor fails. When the current branch is not the protected ref, setup says the
config takes effect once merged there, because qg reads `.qg/verify.json` from the protected ref (in a release repo,
from the open RC's `rc/vNNN`); until the protected ref holds it, the first `qg lite` is reported as not run.

### qg uses the user's Claude Code session (Q5)
qg's agents (QA, audit, simplify) already run the user's `claude` CLI with whatever account is logged in, so they use
that subscription's quota and need no API key. The shim that forwarded runs to another backend goes.

The README states that qg runs on the user's logged-in Claude Code.

## Risks
- **The installer must never be tested against the real HOME of this machine.** It would repoint
  `~/.local/bin/qg` and the runner unit. Test only in a container or a throwaway HOME.
- **Renaming the plugin changes skill names.** Hooks, CLAUDE.md files and memories that name the old ones need
  updating after the switch.
- **The guard reads the deploy command from verify.json.** A project without the key has no protected deploy command;
  one that deploys with a script sets the key before the switch.
