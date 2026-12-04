# Instruction hygiene

The mechanical checker scans instruction pairs, skills and agent definitions.
It checks typography, missing files and unequal headings, then shows differing
line counts for human review. The drift scanner checks outdated assertions,
missing referenced paths, long memory indexes and failing evals. It records
findings in the ledger so a weekly report need not repeat the same issue.

```mermaid
flowchart LR
    P[Project root] -->|find instruction-bearing projects| C[Docs checker]
    C -->|style, heading parity and info| D[Drift scan]
    P -->|compare relative paths and dated claims| D
    E[(Latest eval results)] -->|check failures| D
    D -->|deduplicate findings| L[(Ledger)]
    L -->|open issues| O[Owner or maintainer]
```

```sh
agent-docs-check .
agent-docs-check --fix-style .
agent-drift
agent-drift --report
```

Set `projects_root`, `employer_groups`, and `excluded_project_dirs` in config.
Discovery checks projects directly under the root and one grouping level
below it. Global files get style checks, but different tools' global profiles
are not mechanically paired. A human or peer still needs to check whether the
wording in a pair has the same meaning.

`agent-drift --gate` exits 0 with new findings and a `#commit` JSON payload,
1 when there is nothing new, or 2 for an error. Pass only the JSON to
`agent-drift --commit` once the downstream report succeeds.
