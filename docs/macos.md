# macOS notes

[Fleetwright](../README.md) / [Documentation](README.md) / Setup

Use a Python 3.11+ installation with FTS5. Homebrew can install Python,
tmux and Git. Run `./install.sh --doctor` to check the interpreter and
dependencies, then run the installer from a normal
logged-in user terminal so `launchctl` can reach the GUI user domain. The
installer writes two plists into `~/Library/LaunchAgents` and uses the Python
executable and a minimal PATH derived at installation. Reinstall after a
Python upgrade.

```sh
launchctl print "gui/$(id -u)/io.fleetwright.ledger"
launchctl kickstart "gui/$(id -u)/io.fleetwright.search"
```

## Background jobs

Use `./install.sh --no-schedule` to install commands in a non-GUI session
and run jobs manually. For hourly jobs, rerun the installer from a signed-in
desktop session. LaunchAgents run in that user's domain while the machine
is awake.

Check `<state>/logs/` for stdout and stderr. If a scheduled index cannot
read a vault under `~/Documents`, move it to a location such as `~/Vault`
and update `vault_path`. Terminal access does not imply access for a
background job under macOS privacy protections.
[Apple's file access guide](https://support.apple.com/guide/security/secddd1d86a6/web).

## Terminal sessions

The launcher attaches from any compatible terminal. Search `open` uses
the system file opener. The default config location is the same as on Linux,
and does not move to Application Support.

---

[Previous: Configuration](configuration.md) · [All guides](README.md) · [Next: FAQ](faq.md)
