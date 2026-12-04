# Shared memory in Markdown

The vault is a shared directory of ordinary Markdown. Obsidian is optional.
Project maps say what is true now and point to weekly history files named
`Project - History YYYY-Www.md`. This keeps the map small when the project
accumulates months of work.

```mermaid
flowchart TD
    W[Verified work] -->|updates current facts and next steps| M[Project map]
    W -->|records events and evidence| H[Weekly history]
    O[Owner decision] -->|records rationale and tradeoffs| D[type/decision note]
    W -->|extracts reusable practice| R[Reference note]
    M -->|links to weeks| H
    M -->|links to durable decisions| D
    M -->|links to guidance| R
    H -->|search returns a section| N[New session]
    D -->|constrains future work| N
```

At the start of a task, search the vault and read the map plus matching
sections. Treat them as historical evidence. Check live state when it matters
and prefer newer owner instructions. At each meaningful step, update the map
and put decisions or reusable findings in the right note. On handoff, write
what is done, verified, remaining and blocked. Keep Git and notes in sync
under the owner's project-specific rules.

Copy [the starter vault](../templates/vault/) into a new directory and set
`vault_path`. Its frontmatter uses `created`, `updated`, `tags`, `status`, and
`related`. Use the actual ISO week-year for history names. Do not copy
transcripts, credentials or other sensitive material into shared notes.
