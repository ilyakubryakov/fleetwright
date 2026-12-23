# Budgets and model tiers

[Fleetwright](../README.md) / [Documentation](README.md) / Daily work

`agent-budget` compares the most-used quota window for each provider when
fresh data is available. Stale values stay visible but are excluded from
ranking. Local endpoints are checked independently through `GET /models`.
A listed ID means the server advertises it, not that weights are loaded or
generation works.

```mermaid
flowchart TD
    Q[Quota adapter] -->|timestamped usage windows| B[Budget report]
    M[Local model servers] -->|advertised model IDs| B
    B -->|rank fresh quotas and show local options| L[Lead agent]
    L -->|small mechanical task| W[Light or local worker]
    W -->|draft, patch or test evidence| L
    L -->|verifies and decides| R[Final result]
    classDef default fill:#272629,color:#F5EFE1,stroke:#95897C,stroke-width:1.5px
    classDef input fill:#171719,color:#F5EFE1,stroke:#95897C,stroke-dasharray:4 3
    classDef action fill:#FF9953,color:#171719,stroke:#A64C16,stroke-width:2px
    classDef result fill:#F5EFE1,color:#171719,stroke:#95897C,stroke-width:2px
    class Q,M input
    class L action
    class R result
```

## Read the report

Run `agent-budget` before a large task. Use local models for drafts, log
triage, and simple consistency checks. Prefer the least-loaded eligible
subscription for remaining implementation or review. A strong model designs,
decides and verifies. Light models can run focused mechanical subtasks. Use
`--short --cached` at session start to avoid network and subprocess calls.

## Configure quota sources

Set `budget.codex = true` to read signed-in Codex quotas through its
app-server. There is no bundled provider login or private quota scraper.
For other providers, set `budget.command` to a trusted adapter (an argv array,
not a shell command) returning this shape on stdout. Timestamps are Unix seconds,
and `updatedAt` should reflect the actual fetch time. Provider IDs supported
are `claude`, `codex`, `google` (Antigravity), and `gemini`.

```json
{"providers":[{"id":"claude","updatedAt":0,"windows":[{"usedPercent":38,"windowMinutes":10080,"resetsAt":0}]}]}
```

Replace the example timestamps with current values from your adapter. A
missing data source means that provider's quota is unavailable. If an external
tool already writes quota files, set `budget.provider_cache_files` to a map of
provider IDs to paths. Each file contains a single provider object (the ID
comes from the map). The files are read, never rewritten. They take precedence
over Fleetwright's own saved quotas, but command results or the built-in
Codex probe take precedence over files on an uncached run. Relative cache
paths use `$XDG_CACHE_HOME` or `~/.cache`.

## Local models

Configure local endpoints in `[local_models.NAME]`. They can read a bearer
token from `key_env` or, if that variable is unset or empty, from `key_file`.
Use `budget.local_cache_file` to reuse an existing model-probe cache. An
uncached run refreshes this file and `--cached` reads it without probing.

`budget.preference_hint` appends text to the summary when a fresh provider
can be ranked. `{agent}` is replaced with the least-used fresh provider.
`budget.hint_lines` adds lines only to the full text report. Neither option
changes the structured output from `agent-budget --json`.

---

[Previous: Usage ledger](ledger.md) · [All guides](README.md) · [Next: Delegation](delegation.md)
