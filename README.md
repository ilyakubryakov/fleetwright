<a id="top"></a>

<h1 align="center"><img src="docs/assets/masthead.svg" width="1080" alt="Fleetwright"></h1>

<p align="center">Run coding agents from one terminal. Keep project decisions, reviews and usage records on your machine.</p>

<p align="center">
  <a href="#quickstart">Quickstart</a> ·
  <a href="#terminal-console">Console</a> ·
  <a href="docs/README.md">Guides</a> ·
  <a href="#tools">Commands</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

![Fleetwright console with OpenCode models for a project](docs/images/console-opencode.png)

Choose a lead from Claude Code, Codex, Antigravity and OpenCode. Work in a
separate Git worktree, ask another agent to review the diff and keep the result
with the project. Fleetwright stores state locally in Git, Markdown and SQLite.
OpenCode can use configured local or cloud providers.

## How a session works

- Start a fresh session without starting from scratch. Search for a heading,
  read the relevant lines, then continue from the last recorded decision.
- Get an independent review without rewriting the task for a new tool. Keep
  one rule set and end the review loop after at most three passes.
- See which sessions actually dominate usage. A long session can account for
  more than hundreds of short runs, and a fork can repeat previously counted messages.
- Detach from an agent and come back from another terminal. Its workspace and
  process stay on a dedicated tmux server for the current machine boot.

### On the workstation

<img src="docs/assets/oninix-relay.svg" width="22" height="22" alt=""> [OniNix 0.5.1](https://github.com/ilyakubryakov/oninix/releases/tag/v0.5.1)
ships an [earlier revision](https://github.com/ilyakubryakov/fleetwright/tree/b863b007ade050e105265dc0e8d2a626d8d678c0)
when `oninix.agents.enable` is on. You can run `agent` and `fleet-search` in a
project terminal. That revision predates `agent-console`.

On Linux and macOS, [ForgeBraid 1.1](https://github.com/ilyakubryakov/forgebraid#optional-fleetwright-integration)
can open a session or search project decisions from the **Agents** tab.
If it cannot find a compatible checkout, choose **Install Fleetwright** there.
That copy stays in the app's data folder. For the latest terminal commands
on your own `PATH`, follow the standalone setup below.

## Quickstart

Install Python 3.11+ with SQLite FTS5 and curses, Git, tmux, and at least one
coding-agent CLI.
On macOS, one option is `brew install python tmux`. On Linux, use the Python
and tmux packages for your distribution. For a standalone installation, clone into a permanent location.
The installer links commands back to this checkout.

```sh
git clone https://github.com/ilyakubryakov/fleetwright.git
cd fleetwright
```

Check dependencies and preview changes before installing:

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

## How the workspace fits together

![The owner assigns work to an author and an independent reviewer. Their local tools read decisions, search sections and record usage.](docs/diagrams/architecture.svg)

A project map records the latest decision. Search returns the matching section
for the next session. The ledger records usage separately from your notes.
See [shared memory](docs/memory.md) and [peer review](docs/peer-agents.md).

## Terminal console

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

Open a full-size capture to inspect the diagnostic output.

| Platform | Installation path | Evidence |
| --- | --- | --- |
| macOS arm64 | LaunchAgents | [Diagnostics](docs/images/console-macos-doctor.png) · [Sessions](docs/images/console-macos-sessions.png) |
| Debian 13.8 Live | systemd user timers | [Diagnostics](docs/images/console-debian-vm.png) |
| Alpine 3.23.4 Live | Manual scheduling | [Diagnostics](docs/images/console-alpine-vm.png) |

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

---

[Back to top](#top) · [Documentation](docs/README.md) · [OniNix](https://github.com/ilyakubryakov/oninix) · [ForgeBraid](https://github.com/ilyakubryakov/forgebraid)
