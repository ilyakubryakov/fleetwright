# Search and context economy

`fleet-search index` walks Markdown notes, project instruction files and
READMEs, and named extra roots. It packs sections into small chunks, preserving
the heading path and line number. SQLite FTS5 ranks exact words and prefixes
with BM25. An optional Ollama or OpenAI-compatible endpoint embeds chunks and
queries. Cosine similarity ranks the vectors. Reciprocal rank fusion combines
the two lists by adding `1 / (60 + rank)` for each list that contains a chunk.

```mermaid
flowchart LR
    F[Local Markdown and documents] -->|split by heading, retain line or page| C[Chunks]
    C -->|words| FTS[(SQLite FTS5)]
    C -->|optional embedding| V[(SQLite vectors)]
    Q[Query] -->|prefix and BM25| FTS
    Q -->|embed and compare by cosine| V
    FTS -->|lexical rank| R[Rank fusion]
    V -->|semantic rank if available| R
    R -->|best section per file| A[Agent reads path and line]
```

```sh
fleet-search index
fleet-search query 'release decision' --no-save --source vault,projects -n 6
fleet-search query 'release decision' --json
fleet-search open 1
fleet-search status --json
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
Use `index --full` to rebuild and `index --force` to bypass Ollama's loaded-model
check. PDF extraction requires optional `pdftotext`. If it is unavailable,
indexing reports that PDF updates are deferred and keeps existing chunks for
PDFs still in scope. A full rebuild that would discard PDF chunks waits until
the tool is available.

Search filters catch some common credential patterns, not every secret. Only
index material safe for local storage and safe to send to your configured
embedding endpoint. Use `search_excludes` for directories such as private notes.
