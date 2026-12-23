# Install or remove Fleetwright

[Fleetwright](../README.md) / [Documentation](README.md) / Setup

Use a permanent checkout on Linux or macOS with Python 3.11+ on `PATH`.
Fleetwright needs Python's SQLite FTS5 support, tmux for interactive
sessions, and Git for worktree tasks and reviews. Install the dependencies
through your package manager and sign in to the agent CLIs you use. Ollama
and `pdftotext` are optional. The installer runs as your user.
Windows support is planned for a later release.

## Preview and install

```sh
./install.sh --doctor
./install.sh --dry-run
./install.sh
./install.sh --no-schedule
./install.sh --prefix "$HOME/tools"
./install.sh --uninstall
```

## Paths and removal

The default prefix is `~/.local`. Tools are symlinked into `PREFIX/bin`; an
existing unrelated file or symlink is never replaced. If `~/.local/bin/agent`
belongs to another CLI, the installer skips that link and installs the other
tools and jobs. Use `--prefix "$HOME/tools"` to install the launcher in a
different directory and put `$HOME/tools/bin` on `PATH` or invoke it by
its full path. Pass the same prefix to uninstall. The config example is
copied only if no active config exists. Uninstall keeps config and state.

`--doctor` prints the interpreter, checks FTS5 and Python's curses support,
resolves the config and bin
paths, and reports which agent, Git, tmux, and scheduler commands are visible
on `PATH`. It makes no writes. `--dry-run` previews the file and link changes
and checks for collisions. If macOS or an older Linux distribution supplies
an older `python3`, put the directory containing a Python 3.11+ executable
named `python3` earlier on `PATH` before installing and running the commands.

## Choose tools and schedules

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
on install. `--no-schedule` and `schedule = false` remove previously installed
Fleetwright jobs without changing external units or user schedules. The
flag applies to the current invocation. Set `schedule = false` to keep jobs
disabled on later installs.

Scheduled jobs use the absolute Python executable recorded at install time.
Their PATH contains only the directories of that interpreter, detected agent
CLIs, and standard system directories. Reinstall after a Python upgrade,
moving the checkout, or changing the scheduled environment.

## Linux timers

On Linux with `systemctl`, two systemd user timers run the ledger import and
the incremental search index every hour. Their stdout and stderr go to the
systemd user journal. If the user manager is unavailable at install time,
the timer links remain installed for the next user session. Linux systems
without `systemctl` install the commands without automatic scheduling. Use
`--no-schedule` for a manual setup on any host. Diagnose or trigger manually:

```sh
systemctl --user list-timers 'fleetwright-*'
systemctl --user start fleetwright-search.service
journalctl --user -u fleetwright-search.service
```

## macOS LaunchAgents

On macOS, the equivalent LaunchAgents run at load and on an hourly interval.
Stdout and stderr are saved separately under `<state>/logs/`.
macOS privacy protections (TCC) can block background access to a vault under
`~/Documents` even if it is readable in Terminal. Use a location such as
`~/Vault` for scheduled indexing. See [macOS notes](macos.md) if bootstrap
cannot run. There is no sudo step.
If you use neither scheduler, you can invoke `agent-ledger import` and
`fleet-search index` directly. Smoke and model-backed jobs are not scheduled.

## Test coverage

The offline suite exercises install and uninstall, including generated
launchd plists and their activation sequence. We also verified both jobs in
a signed-in macOS arm64 session, both systemd user timers in Debian Live, and
the manual scheduling fallback in Alpine Live. The checks used disposable
profiles, with the console captures linked from the README.

---

[All guides](README.md) · [Next: Configuration](configuration.md)
