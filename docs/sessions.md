# Persistent project sessions

[Fleetwright](../README.md) / [Documentation](README.md) / Daily work

`agent` starts the configured CLI in the named tmux server `agents`. The
session key combines the agent ID with the canonical project path so
different checkouts with the same folder name do not collide. Detaching
closes the client connection, not the agent process.

```mermaid
flowchart TD
    T[Terminal client] -->|find project and agent| A[agent launcher]
    A -->|existing session key| R[Reattach or switch client]
    A -->|new key or explicit new| N[Create detached session]
    N -->|start configured CLI in project| S[tmux server]
    R -->|connect current terminal| S
    T -.->|detach leaves process running| S
    classDef default fill:#272629,color:#F5EFE1,stroke:#95897C,stroke-width:1.5px
    classDef input fill:#171719,color:#F5EFE1,stroke:#95897C,stroke-dasharray:4 3
    classDef action fill:#FF9953,color:#171719,stroke:#A64C16,stroke-width:2px
    classDef result fill:#F5EFE1,color:#171719,stroke:#95897C,stroke-width:2px
    class T input
    class A action
    class S result
```

```sh
agent --list
agent --set codex
agent
agent --new --prompt 'Review the project map'
tmux -L agents list-sessions
```

Use tmux's default detach keys, `Ctrl+b` then `d`. Reopen the same project and
run `agent`. Use `tmux -L agents attach -t SESSION` to choose a numbered
session explicitly. `agent --diagnostic` starts a new session with the
supported client's diagnostic flags. A compatible Linux systemd user
manager can keep the server in a separate user scope. The server survives
closing a terminal, not a reboot. Across reboots, use the agent's own
transcript resume command and the shared project map.

## Share the launcher preference

When a desktop or another launcher already stores its agent choice in a
plain-text file, put the following in `$XDG_CONFIG_HOME/fleetwright/roles.toml`
(by default, under `~/.config`):

```toml
default_agent_file = "agent/default"
```

The launcher also looks under `~/.config/fleetwright` for the settings file
when the XDG directory supplies no preference path. The path stays inside
the active XDG configuration directory. The preference file contains one
standard launcher ID on its own line: `claude`, `codex`, `agy`, or `opencode`.
The shared launcher uses configured executable overrides for those IDs.
`agent --which` reads that preference and `agent --set` writes it atomically.
The configured `default_agent` supplies the initial choice before the shared
file exists. Running tmux sessions stay available under their original names.

## Use OpenCode models

Install and configure OpenCode 1.x or 2.x. OpenCode owns its provider catalog,
credentials, and permissions. Connect a provider from the native prompt or
configure a local endpoint in `opencode.json(c)`.

```sh
agent opencode-model connect
agent opencode-model list
agent opencode-model set local/coder
agent --once opencode
agent --once opencode --model local/other-coder --new
agent opencode-model reset
```

Run the commands from your project. `set` saves the ID listed in that project's
catalog under the local XDG configuration directory. `--model` applies to one
launch, while `--native-model` uses the project's OpenCode default for one
launch. Different selected models have separate tmux sessions. The launcher
checks a selected ID against the project catalog before opening the session.
OpenCode 2.x launches an explicit model in `mini` mode. Confirm that your
chosen provider can receive the project's data before opening work with it.

## Set task permission defaults

```sh
agent-console permissions --session
agent-console task-permission --project . --mode workspace
agent-console show --json
agent-console task-permission --project . --reset
```

An explicit task `--permissions` takes priority, followed by the target
checkout's project override, the worker's machine default, the role profile,
and the adapter default. Project overrides follow the canonical Git checkout
or project root. With OpenCode as lead, use `--worker` to inspect or edit
a supported delegated worker's preset. On the console Permissions page,
`d`/`x` apply to the project and `D`/`X` apply to the machine.

`confirm` asks the owner to approve according to the provider's interactive
policy. `workspace` permits Codex to work unattended within its workspace
sandbox with escalation and shell networking disabled. `native` uses the
adapter's own permission settings. The console displays the actual flags for
the selected adapter. Use the `isolated` worktree preset for unrestricted
work within a provisioned, offline guest and select the checkout paths it may
receive or return. See [isolated task execution](delegation.md#isolated-task-execution).

## Route workers and reviewers

```sh
agent-console routing --project . --profile codex=lead --reviewer claude --reserve agy --timeout 1200 --dry-run
agent-console routing --project . --profile codex=lead --reviewer claude --reserve agy --timeout 1200
agent-console routing --project . --json
agent-console routing --project . --reset
```

Omit `--project` for a machine setting. Project values override machine
values. Worker profiles inherit per agent, followed by any existing role
profile. `--reviewer` and `--reserve` can be repeated to set an order. An
explicit task timeout takes priority over the routing default. The console
shows the active project and machine settings; `g` and `G` preview an edit
before it is applied.

A reserve is considered if the lead executable is unavailable. The resolved
worker must be explicitly eligible for the job. The console confirms the
resolved recipient and the CLI can pin it with `--expect-worker` to catch a
change before dispatch. Role routing selects a worker before execution;
the normal destination-specific data policy still applies to that worker.

---

[Previous: FAQ](faq.md) · [All guides](README.md) · [Next: Shared memory](memory.md)
