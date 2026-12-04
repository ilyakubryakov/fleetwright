# macOS notes

Use a Python 3.11+ installation with FTS5, not a system interpreter that lacks
it. Homebrew can install Python and tmux. Run the installer from a normal
logged-in user terminal so `launchctl` can reach the GUI user domain. The
installer writes two plists into `~/Library/LaunchAgents` and uses the Python
executable and a minimal PATH derived at installation. Reinstall after a
Python upgrade.

```sh
launchctl print "gui/$(id -u)/io.fleetwright.ledger"
launchctl kickstart "gui/$(id -u)/io.fleetwright.search"
```

If bootstrap failed over a non-GUI session, log into the desktop and rerun
the installer. LaunchAgents are user jobs, not machine-wide daemons. They
are not intended to run while the machine is asleep.

Check `<state>/logs/` for stdout and stderr. If a scheduled index cannot
read a vault under `~/Documents`, move it to a location such as `~/Vault`
and update `vault_path`. Terminal access does not imply access for a
background job under macOS privacy protections.
[Apple's file access guide](https://support.apple.com/guide/security/secddd1d86a6/web).

The launcher attaches from any compatible terminal. Search `open` uses
the system file opener. The default config location is the same as on Linux,
and does not move to Application Support.
