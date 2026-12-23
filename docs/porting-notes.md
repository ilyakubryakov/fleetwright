# Porting notes

[Fleetwright](../README.md) / [Documentation](README.md) / Maintenance

Fleetwright extracts the local tooling without requiring its original
desktop, notification, quota, or project conventions.

| Area | Public port |
| --- | --- |
| Search | The original machine-specific search command is now `fleet-search`. Index, query, open, status, ranking and JSON output remain. Desktop menu integration, special desktop-state checks, language-specific stemming and nonportable I/O priority tuning are omitted. Source names beyond `vault` and `projects` are configured. The client uses short Ollama keep-alive periods. |
| Launcher | Retains interactive and diagnostic entry points and tmux isolation. It attaches in the current terminal and remembers sessions by canonical project path. No desktop app launch, compositor environment or legacy theme setting. It does not force any permission bypass. |
| Budget | Retains display flags, freshness ranking and offline cache. Codex can use its local app-server. A documented adapter replaces the other machine-specific quota collectors. Local model URLs and auth come from explicit settings. |
| Plan | Retains propose, show, approve, reject, run, list, allows and finish. `--notify` can display a code in the controlling terminal for manual entry. Local terminal confirmation is the default. No phone relay, notification integration or assumed scope allowlist. |
| Evals | Retains TOML suites, attempt matching, isolated Codex profile and Claude hook. Legacy `Bash(safe)` records only by default. The opt-in command filter is not a sandbox. |
| Smoke and drift | Use configured projects and smoke suites. Smoke gate runs inline with idempotent version state and retry backoff. No external notification relay or desktop busy detector. |
| Review | Codex remains the default reviewer. Claude is also available for reviewing a bounded diff. No operating-system-specific agent binary paths. |
| Schedules | Hourly ledger/search jobs use a user timer or LaunchAgent. Model-backed gated tasks are documentation and example only. |
| Crash helper | The optional machine-specific crash collection command is not shipped. |

---

[Previous: Scheduled tasks](gated-scheduling.md) · [All guides](README.md)
