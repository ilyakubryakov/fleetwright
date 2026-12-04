# Install or remove Fleetwright

Use a permanent checkout and a user account with Python 3.11+ (with SQLite
FTS5), tmux and Git. The installer checks Python's SQLite build directly.
Git is used for peer review. Install and sign in to the coding-agent CLIs
you intend to use. Ollama and `pdftotext` are optional.

```sh
./install.sh --dry-run
./install.sh
./install.sh --prefix "$HOME/tools"
./install.sh --uninstall
```

The default prefix is `~/.local`. Tools are symlinked into `PREFIX/bin`; an
existing unrelated file or symlink is never replaced. Put that directory on
`PATH`. The config example is copied to the active config path only if it
does not exist. Reinstall after moving the checkout or changing the scheduled
environment. When using a custom prefix, pass it again to uninstall.
Uninstall keeps the config and state.

On Linux, two systemd user timers run the ledger import and the incremental
search index every hour. If the user manager is unavailable at install time,
the timer links remain installed for the next user session. Diagnose or
trigger manually:

```sh
systemctl --user list-timers 'fleetwright-*'
systemctl --user start fleetwright-search.service
journalctl --user -u fleetwright-search.service
```

On macOS, the equivalent LaunchAgents run at load and on an hourly interval.
See [macOS notes](macos.md) if bootstrap cannot run. There is no sudo step.
If you use neither scheduler, you can invoke `agent-ledger import` and
`fleet-search index` directly. Smoke and model-backed jobs are not scheduled.
