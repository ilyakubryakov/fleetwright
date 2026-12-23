# Shared memory in Markdown

[Fleetwright](../README.md) / [Documentation](README.md) / Daily work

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
    classDef default fill:#272629,color:#F5EFE1,stroke:#95897C,stroke-width:1.5px
    classDef input fill:#171719,color:#F5EFE1,stroke:#95897C,stroke-dasharray:4 3
    classDef action fill:#FF9953,color:#171719,stroke:#A64C16,stroke-width:2px
    classDef result fill:#F5EFE1,color:#171719,stroke:#95897C,stroke-width:2px
    class W,O input
    class M action
    class N result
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

[Decisions](#decision-archive) · [Provider context](#assemble-context-for-a-provider) · [Git revisions](#code-context-from-a-git-revision)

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

## Assemble context for a provider

`fleet-search context` creates a bounded set of source-linked excerpts for one
explicit provider. Search terms use the keyword index, with effective decisions
first. Omit the terms to browse effective decisions only. `--at` can select an
earlier date, and `--scope` limits the pack to decisions with that scope.

```sh
fleet-search context --provider codex -n 5 --max-bytes 5000 -- 'release policy'
fleet-search context --provider local --at 2026-02-20 --scope release --json
```

The command uses the account's Fleetwright data admission policy, the same
configuration used by `agent-task`. Install the Home source configuration if
the account's configured vault or index differs from the companion search
launcher. `--index-dir` can select a companion index, while file eligibility
still follows the account's configured source roots and exclusions.

Each source needs a class permitted for that destination, either an explicit
path rule or the configured default class. Secret classes and sources with
detected credentials are excluded. The known provider IDs are `claude`,
`codex`, `agy` and `local`; each needs an explicit policy mapping. For an
OpenCode workflow, select the actual destination provider when preparing the
pack.

Excerpts come from the current file at the indexed revision. The export skips
source symlinks and files with multiple hard links. Drafts and
decisions outside the reference date are excluded from export, even when
ordinary search finds those notes. Source locations are relative to the named
configured root and include the line number. The byte limit applies to the
entire UTF-8 output, including source locations and JSON syntax if selected.
The command builds locally from the keyword index and writes to stdout.
Review the pack before passing it on, and keep it with the requested provider.

## Code context from a Git revision

The optional code graph indexes committed Python definitions and statically
recognizable calls in local SQLite. The indexer uses Git and the Python
standard library. Run it explicitly for a project.

```sh
fleet-search graph index --repo .
fleet-search context --provider codex --code-repo . -- 'package.module.symbol'
fleet-search context --provider codex --code-repo . --code-only -- 'package.module.symbol'
```

Use the [account's data admission rules](delegation.md#provider-admission)
to allow the project for the chosen provider. The graph cache is local
Fleetwright state. It contains paths,
symbols, call estimates and line ranges. The graph does not store source
bodies. Both ends of a call must pass the destination policy before the lookup
can traverse it. Returned excerpts come from Git and carry the full SHA,
repository-relative path and starting line. The Markdown and code results
share the same `-n` and `--max-bytes` limits.

`graph index` reads `HEAD` by default, ignoring local edits. It can index a
specific commit with `--revision FULL_SHA`. A context query without
`--code-revision` requires a clean checkout. If its commit has no usable graph,
the query uses Git keyword search. When the checkout is dirty, the pack keeps
its ordinary knowledge results and shows a notice.
For a task brief or review, pass `--code-revision FULL_SHA` to read the
recorded base or result commit directly, independently of local edits.
`--code-mode lexical` selects the same Git keyword search for comparison.

The Knowledge page uses `G` to index the current commit and `g` to preview a
code context pack. These keys use the recorded base on Team and the recorded
result on Reviews. Previews stay in the terminal until the operator uses them
in a brief. Each graph lookup returns up to four short excerpts and follows
at most two call links. Computed calls and test candidates are static
estimates. Dynamic dispatch, symlinks, submodules, credential-filtered files
and files outside the Python corpus can leave gaps. The index command reports
coverage for candidate Python files.

---

[Previous: Sessions](sessions.md) · [All guides](README.md) · [Next: Search](search.md)
