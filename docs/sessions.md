# Persistent project sessions

`agent` starts the configured CLI in the named tmux server `agents`. The
session key combines the agent ID with the canonical project path so
different checkouts with the same folder name do not collide. Detaching
closes the client connection, not the agent process.

```mermaid
flowchart LR
    T[Terminal client] -->|find project and agent| A[agent launcher]
    A -->|existing session key| R[Reattach or switch client]
    A -->|new key or explicit new| N[Create detached session]
    N -->|start configured CLI in project| S[tmux server]
    R -->|connect current terminal| S
    T -.->|detach leaves process running| S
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
