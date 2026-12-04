# macOS notes

Use a Python 3.11+ installation with FTS5, not a system interpreter that lacks
it. Homebrew can install Python and tmux. Run the installer from a normal
logged-in user terminal so `launchctl` can reach the GUI user domain. The
installer writes two plists into `~/Library/LaunchAgents` and uses the Python
executable and PATH detected during installation.

```sh
launchctl print "gui/$(id -u)/io.fleetwright.ledger"
launchctl kickstart "gui/$(id -u)/io.fleetwright.search"
```

If bootstrap failed over a non-GUI session, log into the desktop and rerun
the installer. LaunchAgents are user jobs, not machine-wide daemons. They
are not intended to run while the machine is asleep.

The launcher attaches from any compatible terminal. Search `open` uses
the system file opener. The default config location is the same as on Linux,
and does not move to Application Support.
