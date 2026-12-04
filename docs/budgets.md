# Budgets and model tiers

`agent-budget` compares the most-used quota window for each provider when
fresh data is available. Stale values stay visible but are excluded from
ranking. Local endpoints are checked independently through `GET /models`.
A listed ID means the server advertises it, not that weights are loaded or
generation works.

```mermaid
flowchart LR
    Q[Quota adapter] -->|timestamped usage windows| B[Budget report]
    M[Local model servers] -->|advertised model IDs| B
    B -->|rank fresh quotas and show local options| L[Lead agent]
    L -->|small mechanical task| W[Light or local worker]
    W -->|draft, patch or test evidence| L
    L -->|verifies and decides| R[Final result]
```

Run `agent-budget` before a large task. Use local models for drafts, log
triage, and simple consistency checks. Prefer the least-loaded eligible
subscription for remaining implementation or review. A strong model designs,
decides and verifies. Light models can run focused mechanical subtasks. Use
`--short --cached` at session start to avoid network and subprocess calls.

Set `budget.codex = true` to read signed-in Codex quotas through its
app-server. There is no bundled provider login or private quota scraper.
For other providers, set `budget.command` to a trusted adapter returning
this shape on stdout. Timestamps are Unix seconds,
and `updatedAt` should reflect the actual fetch time. Provider IDs supported
are `claude`, `codex`, `google` (Antigravity), and `gemini`.

```json
{"providers":[{"id":"claude","updatedAt":0,"windows":[{"usedPercent":38,"windowMinutes":10080,"resetsAt":0}]}]}
```

Replace the example timestamps with current values from your adapter. A
missing data source means that provider's quota is unavailable. Configure local endpoints in
`[local_models.NAME]` and optionally name a bearer-token environment
variable with `key_env`. Use `agent-budget --json` for structured output.
