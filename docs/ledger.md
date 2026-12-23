# Token ledger

[Fleetwright](../README.md) / [Documentation](README.md) / Daily work

`agent-ledger import` reads local Claude Code, Codex and Antigravity (`agy`) JSONL transcripts. It
keeps byte offsets and imports complete lines only. Claude usage belongs to
a message ID once, even when repeated across streaming blocks or forks. Codex
uses the latest complete cumulative usage snapshot per session. Antigravity
deduplicates per-step `PLANNER_RESPONSE` usage by `(run_id, step_index)` and
reads workspace metadata from its local summary database or history log. Subagent
runs remain distinguishable, and input, cache write, cache read and output tokens
are kept separate.

```mermaid
flowchart TD
    C[Claude transcript] -->|deduplicate message IDs across runs| I[Importer]
    X[Codex transcript] -->|take last complete usage total| I
    A[Antigravity transcript] -->|count each run and step once| I
    I -->|persist runs, calls and offsets| S[(SQLite ledger)]
    S -->|group entries, agents, repos or days| G[Usage report]
    S -->|order by relative units| H[Heaviest sessions]
    E[Plans and evals] -->|write outcomes and approvals| S
    classDef default fill:#272629,color:#F5EFE1,stroke:#95897C,stroke-width:1.5px
    classDef input fill:#171719,color:#F5EFE1,stroke:#95897C,stroke-dasharray:4 3
    classDef action fill:#FF9953,color:#171719,stroke:#A64C16,stroke-width:2px
    classDef result fill:#F5EFE1,color:#171719,stroke:#95897C,stroke-width:2px
    class C,X,E,A input
    class I action
    class G,H result
```

## Read a usage report

During extraction of the original method, message-level deduplication
corrected double counting in repeated Claude blocks and forked history. Run
count alone was a poor measure of cost. The report's `units` column is a
relative heuristic used to sort rows, not billing or subscription quota.

```sh
agent-ledger import
agent-ledger usage --days 14 --by entry
agent-ledger usage --by repo --json
agent-ledger usage --by day
agent-ledger usage --top 15
agent-ledger runs --agent claude
```

The installer schedules hourly imports. `import --usage-backfill` recomputes
usage for already imported runs without moving call offsets. Use a private
state directory. The ledger contains paths, selected tool inputs and
outputs, and evaluation details. It is not a sanitized export.

## Approval records

`agent-ledger approval record` writes manual entries and refuses entries of
kind `plan`. Use `agent-plan` for plan records. The summary shows each entry's
`source` as `manual`, `agent-plan`, or `unknown` for older entries.
Set `[ledger].summary_plan_only = true` to keep legacy dashboards limited to the
six most recent plan approvals. This does not change stored approvals.

## Reuse an existing ledger

To keep an existing ledger in place, point `state_dir` at its directory and
leave `ledger.db`, its SQLite sidecars, and the snapshot there. Before the
first write, make a consistent SQLite backup or stop all writers and
checkpoint the WAL. Never copy just the main file during active WAL writes.
The first writer adds a nullable `approvals.source` column. Older readers
and writers that use named columns can still use the migrated file, so
switching back need not restore an older snapshot over newer data.

---

[Previous: Search](search.md) · [All guides](README.md) · [Next: Provider budgets](budgets.md)
