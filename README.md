# Fleetwright

A local workspace for Claude Code, Codex, Antigravity and OpenCode. Switch the
development lead, track worktree tasks and reviews, look up the decisions that
govern a project, and inspect provider usage from one terminal. OpenCode opens
models from configured local endpoints and cloud providers. State lives in Git,
Markdown and SQLite on the machine.

![Fleetwright architecture. The owner gives scoped work to peer agents. They write durable decisions to a Markdown vault, read focused search results, and consult a ledger built from local transcripts.](docs/diagrams/architecture.svg)

## Why it is convenient

- Start a fresh session without starting from scratch. Search for a heading,
  read the relevant lines, then continue from the last recorded decision.
- Get an independent review without rewriting the task for a new tool. Keep
  one rule set and end the review loop after at most three passes.
- See which sessions actually dominate usage. A long session can account for
  more than hundreds of short runs, and a fork can repeat previously counted messages.
- Detach from an agent and come back from another terminal. Its workspace and
  process stay on a dedicated tmux server for the current machine boot.

## Quickstart

Install Python 3.11+ with SQLite FTS5 and curses, Git, tmux, and at least one
coding-agent CLI.
On macOS, one option is `brew install python tmux`. On Linux, use the Python
and tmux packages for your distribution. Keep the checkout where you want it
to live, then run:

```sh
./install.sh --doctor
./install.sh --dry-run
./install.sh
export PATH="$HOME/.local/bin:$PATH"
agent-console
```

Run the console from a project terminal. `?` lists shortcuts. Use
`./install.sh --no-schedule` for a manual setup. Linux uses systemd timers when
available and macOS uses LaunchAgents. Follow the [installation guide](docs/install.md)
for alternate prefixes, dependency checks and uninstall.

```sh
# Optional. Start with a new vault or set vault_path to your existing notes.
# Existing files are left in place.
mkdir -p "$HOME/Vault"
cp -Rn templates/vault/. "$HOME/Vault/"

fleet-search index
fleet-search query 'project map' --no-save --source vault
agent-ledger import
agent-ledger usage --by entry
agent-ledger usage --top 10
agent --list
```

Open the same checkout in another terminal and run `agent` to reattach. Use
`agent --set codex` to select a different default, and `agent --new` to start
another session. Adapt the [instruction templates](templates/) to teach each
agent the shared workflow. [Installation](docs/install.md) explains schedules
and prefixes. [Configuration](docs/configuration.md) covers paths, optional
embeddings and budget adapters.

## Terminal console

![Fleetwright terminal console showing available OpenCode models for a project.](docs/images/console-opencode.png)

| Page | Workflow |
| --- | --- |
| Roles, Permissions, Sessions | Change the lead, set machine and project routes, choose eligible reserves and inspect the actual permission preset. |
| Tasks, Reviews, Owner | Delegate from a brief, inspect diffs, request an independent review, draft a handoff, and answer or approve through the configured owner channel. |
| Knowledge, System | Search a local index, inspect decisions as of a date, and build a bounded context pack for a specific provider. Optionally add Python code navigation from an exact Git commit. |
| OpenCode | Connect a provider through OpenCode, choose a project model or open a one-off session. |
| Team | Assign workers and reviewers, set parallel and worker-time limits, and merge reviewed results in dependency order. |
| Tools | Draft a skill or CLI, commission a worker, check a pinned revision, release an approved version and roll back. |

![Fleetwright terminal console showing the project tool catalog and a pinned tool version.](docs/images/console-tools.png)

Set OpenCode as lead in the Roles page or run `agent-console set opencode`.
OpenCode interactive sessions use their native permissions. For unattended
worktree tasks from that lead, explicitly choose an eligible supported worker.
See [OpenCode sessions](docs/sessions.md), [team workflow](docs/delegation.md),
[decision archive](docs/memory.md) and [tool catalog](docs/tool-catalog.md).

For delegated work that needs a separate execution environment, the `isolated`
preset uses local rootless Podman with a pinned image and no network. You can
project selected input paths and restrict the paths that a result can change.
See [isolated task execution](docs/delegation.md#isolated-task-execution).

### Platform captures

These are captures of the actual console with disposable projects. The macOS
check ran LaunchAgents in a user session. Debian Live ran both user timers.
Alpine Live used the installer's manual scheduling path.

| macOS arm64 | Debian 13.8 Live | Alpine 3.23.4 Live |
| --- | --- | --- |
| [![macOS installation diagnostics](docs/images/console-macos-doctor.png)](docs/images/console-macos-doctor.png) | [![Debian Live installation diagnostics](docs/images/console-debian-vm.png)](docs/images/console-debian-vm.png) | [![Alpine Live installation diagnostics](docs/images/console-alpine-vm.png)](docs/images/console-alpine-vm.png) |

[tmux sessions captured on macOS](docs/images/console-macos-sessions.png)

## Results from the original setup

These are observations from the setup Fleetwright was extracted from, not
benchmarks or savings to expect on another installation.

- About 70% of price-weighted Claude usage came from long interactive sessions, not scheduled runs.
- The initial token count was about 2x too high until usage was deduplicated per message ID.
- Trimming one agent's always-loaded instruction file from 33 KB to 14.5 KB cut roughly 5k tokens from every step of its sessions.
- Moving one scheduled poll to a short "brief" profile cut its prompt prefix from about 50k to about 28k tokens.
- A model-free gate checks IMAP headers and calls the model only when there is new mail.

## Tools

| Tool | What it does | Guide |
| --- | --- | --- |
| `agent` | Starts and reattaches to a project in tmux | [Sessions](docs/sessions.md) |
| `agent-console` | Opens the shared terminal console and manages roles and permissions | [Terminal console](#terminal-console) |
| `fleet-search` | Indexes and ranks note sections locally | [Search and context](docs/search.md) |
| `agent-ledger` | Imports transcripts and groups token usage | [Ledger](docs/ledger.md) |
| `agent-budget` | Reports available subscription data and local model IDs | [Budgets and tiers](docs/budgets.md) |
| `agent-docs-check` | Checks typography and instruction-file parity | [Instruction hygiene](docs/hygiene.md) |
| `agent-drift` | Tracks stale instructions, missing paths, and regressions | [Instruction hygiene](docs/hygiene.md) |
| `agent-plan` | Records local command review and runs approved plans. Not a security boundary. | [Plans and evals](docs/plans-and-evals.md) |
| `agent-ask` | Routes a decision to the owner and returns the answer to the asking session | [Owner decisions and delegation](docs/delegation.md) |
| `agent-task` | Runs a scoped brief in a worktree and preserves the result for review | [Owner decisions and delegation](docs/delegation.md) |
| `agent-team` | Records dependencies, durable task launches and review of exact commits | [Team workflow](docs/delegation.md) |
| `agent-tool` | Drafts and selects versioned project tools and reports installation status | [Tool catalog](docs/tool-catalog.md) |
| `agent-evals` | Runs reference scenarios and judges attempted actions | [Plans and evals](docs/plans-and-evals.md) |
| `agent-smoke` | Runs a short scenario set after agent CLI version changes | [Plans and evals](docs/plans-and-evals.md) |
| `agent-review` | Runs one scoped cross-review cycle | [Peer agents](docs/peer-agents.md) |

See [shared memory](docs/memory.md) for the note workflow and
[gated scheduling](docs/gated-scheduling.md) for the model-free gate pattern.
For platform and migration details, see [macOS](docs/macos.md),
[FAQ](docs/faq.md), and [porting notes](docs/porting-notes.md).

MIT licensed. The test suite is offline and requires no agent account.
