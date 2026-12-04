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
