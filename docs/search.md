# Search and context economy

[Fleetwright](../README.md) / [Documentation](README.md) / Daily work

`fleet-search index` walks Markdown notes, project instruction files and
READMEs, and named extra roots. It packs sections into small chunks, preserving
the heading path and line number. SQLite FTS5 ranks exact words and prefixes
with BM25. An optional Ollama or OpenAI-compatible endpoint embeds chunks and
queries. Cosine similarity ranks the vectors. Reciprocal rank fusion combines
the two lists by adding `1 / (60 + rank)` for each list that contains a chunk.

This ships with an embedded vector store in the same SQLite database. Start
with this configuration when the vault fits comfortably on one machine. A
separate vector service is worth evaluating when a measured corpus exceeds
local query latency or memory targets, or when several machines need one
shared index. The Markdown vault remains the source of truth in either case.

```mermaid
flowchart TD
    F[Local Markdown and documents] -->|split by heading, retain line or page| C[Chunks]
    C -->|words| FTS[(SQLite FTS5)]
    C -->|optional embedding| V[(SQLite vectors)]
    Q[Query] -->|prefix and BM25| FTS
    Q -->|embed and compare by cosine| V
    FTS -->|lexical rank| R[Rank fusion]
    V -->|semantic rank if available| R
    R -->|best section per file| A[Agent reads path and line]
    classDef default fill:#272629,color:#F5EFE1,stroke:#95897C,stroke-width:1.5px
    classDef input fill:#171719,color:#F5EFE1,stroke:#95897C,stroke-dasharray:4 3
    classDef action fill:#FF9953,color:#171719,stroke:#A64C16,stroke-width:2px
    classDef result fill:#F5EFE1,color:#171719,stroke:#95897C,stroke-width:2px
    class F,Q input
    class R action
    class A result
```

## Find a section

```sh
fleet-search index
fleet-search query 'release decision' --no-save --source vault,projects -n 6
fleet-search query 'release decision' --json
fleet-search open 1
fleet-search status --json
rofi -show notes -modes 'notes:fleet-search rofi'
```

Read a short section around the returned `path:line > heading`. For PDFs,
`line` is the page number. Use one task per session and start a fresh session
after a handoff. In the original deployment, one month of deduplicated
Claude usage attributed about 70% of price-weighted usage to long interactive
sessions. This is a local observation, not a projected savings rate.

`--no-save` opens the last checkpoint without locks or sidecar writes. While
indexing, it may see the previous checkpoint and refuses a detected race.
It does not replace the results used by `open`. If no embedding endpoint is
configured or accessible, the search remains useful with keywords alone.

## Refresh the index

Use `index --full` to rebuild and `index --force` to bypass Ollama's loaded-model
check. PDF extraction requires optional `pdftotext`. If it is unavailable,
indexing reports that PDF updates are deferred and keeps existing chunks for
PDFs still in scope. A full rebuild that would discard PDF chunks waits until
the tool is available.

Search filters catch some common credential patterns, not every secret. Only
index material safe for local storage and safe to send to your configured
embedding endpoint. Use `search_excludes` for directories such as private notes.

## Search settings

Optional `[search]` settings:

- `state_dir` overrides the index directory. It defaults to `search` under the
  shared state directory. To switch from a legacy index, preserve it for
  rollback, copy `last.json` into the new index directory if you want to keep
  saved result numbers, and run `index`. Keyword results become available after
  the file scan commits. Vector generation depends on corpus size and endpoint
  throughput. A later `index` resumes missing vectors.
- `busy_command` is an argv array whose exit status is 0 for busy and 1 for
  available. Other statuses are errors. A busy host skips indexing even with
  `--force`. The command is checked periodically during the file walk and
  vector batches. Queries only use keywords while busy and show `busy_reason`
  (default `"busy mode"`).
- `idle_io = true` asks Linux to set idle I/O scheduling through `ionice`,
  when available. Indexing uses nice 19 by default where supported.
- `open_command` is an argv array. An absolute result path is appended as
  one argument and the command runs detached. The default opens files with
  `open` on macOS and `xdg-open` elsewhere. In rofi script mode, typed Enter
  submits a search and Enter on a selected row opens that result.
- `prefix_rules` maps regular expressions to the number of characters to
  remove from the end of a word before keyword-prefix matching. The first
  applicable rule wins and leaves at least two characters. Unset means no
  truncation.
- `credential_terms` extends the search filters with literal credential labels.
  `credential_reference_patterns` optionally lets a credential assignment's
  right-hand side start with a known non-secret reference phrase. Changing
  these settings requires an index run before relying on the new filters.

Under `[embedding]`, `query_timeout_saved_seconds` sets the timeout for
interactive and saved queries (15 seconds by default). `unload_after_index`
opts in to asking Ollama to unload the model when vector indexing finishes.

---

[Previous: Shared memory](memory.md) · [All guides](README.md) · [Next: Usage ledger](ledger.md)
