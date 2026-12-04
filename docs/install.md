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
existing unrelated file or symlink is never replaced. If `~/.local/bin/agent`
belongs to another CLI, the installer skips that link and installs the other
tools and jobs. Use `--prefix "$HOME/tools"` to install the launcher in a
different directory and put `$HOME/tools/bin` on `PATH` or invoke it by
its full path. Pass the same prefix to uninstall. The config example is
copied only if no active config exists. Uninstall keeps config and state.

If another system already manages the jobs or the launcher, set the relevant
options in your active config before running the installer.

```toml
[install]
aliases = { notes-search = "fleet-search" }
schedule = false
skip_tools = ["agent"]
```

By default all tools and jobs are installed and no aliases are added. Aliases
are new names for existing Fleetwright tools, subject to the same collision
checks as regular links. Keep alias entries until uninstall so the installer
can identify their links. Skipping a tool leaves its existing link untouched
on install. Disabling scheduling removes previously installed Fleetwright
jobs without changing external units or user schedules.

Scheduled jobs use the absolute Python executable recorded at install time.
Their PATH contains only the directories of that interpreter, detected agent
CLIs, and standard system directories. Reinstall after a Python upgrade,
moving the checkout, or changing the scheduled environment.

On Linux, two systemd user timers run the ledger import and the incremental
search index every hour. Their stdout and stderr go to the systemd user
journal. If the user manager is unavailable at install time,
the timer links remain installed for the next user session. Diagnose or
trigger manually:

```sh
systemctl --user list-timers 'fleetwright-*'
systemctl --user start fleetwright-search.service
journalctl --user -u fleetwright-search.service
```

On macOS, the equivalent LaunchAgents run at load and on an hourly interval.
Stdout and stderr are saved separately under `<state>/logs/`.
macOS privacy protections (TCC) can block background access to a vault under
`~/Documents` even if it is readable in Terminal. Use a location such as
`~/Vault` for scheduled indexing. See [macOS notes](macos.md) if bootstrap
cannot run. There is no sudo step.
If you use neither scheduler, you can invoke `agent-ledger import` and
`fleet-search index` directly. Smoke and model-backed jobs are not scheduled.

Not yet verified: launchd activation on a real Mac, live tmux reattachment.
