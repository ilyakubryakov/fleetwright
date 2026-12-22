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

## Decision archive

Tag an accepted decision `type/decision` and set `status: accepted` or
`status: active`. The archive uses `effective` as the first date of the decision
and falls back to `created`. Add `scope` for a project or subject, `confirmed_by`
for the approval reference, and `supersedes` with links to earlier decisions.
Use a vault-relative link to disambiguate notes with the same name.

```yaml
created: 2026-02-01
effective: 2026-02-05
tags:
  - type/decision
status: accepted
scope: release
confirmed_by: "[[Release review]]"
supersedes:
  - "[[Decisions/Previous release policy]]"
```

Run `fleet-search index` after updating decisions. `fleet-search decisions`
lists effective decisions for today. `--at YYYY-MM-DD` changes the reference
date, `--scope release` narrows the subject and `--history` includes superseded
entries. Each result includes the source path and replacement links. The query
is read-only and uses indexed vault notes whose metadata still matches the
index. A revoked decision can be marked archived or superseded. Its historical
effective interval is available when an accepted successor links to it.

Use `agent-task handoff TASK_ID` or `h` on the console Tasks page to draft a
handoff with the task ID, permission preset, and result commit. Fill in the
verified evidence and follow-up before saving it in the appropriate project
note. The draft stays in the terminal until you record it.
