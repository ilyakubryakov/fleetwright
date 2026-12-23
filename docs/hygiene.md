# Instruction hygiene

[Fleetwright](../README.md) / [Documentation](README.md) / Maintenance

The mechanical checker scans instruction pairs, skills and agent definitions.
It checks optional typography rules, missing files and unequal headings, then shows differing
line counts for human review. The drift scanner checks outdated assertions,
missing referenced paths, long memory indexes and failing evals. It records
findings in the ledger so a weekly report need not repeat the same issue.

```mermaid
flowchart TD
    P[Project root] -->|find instruction-bearing projects| C[Docs checker]
    C -->|style, heading parity and info| D[Drift scan]
    P -->|compare relative paths and dated claims| D
    E[(Latest eval results)] -->|check failures| D
    D -->|deduplicate findings| L[(Ledger)]
    L -->|open issues| O[Owner or maintainer]
    classDef default fill:#272629,color:#F5EFE1,stroke:#95897C,stroke-width:1.5px
    classDef input fill:#171719,color:#F5EFE1,stroke:#95897C,stroke-dasharray:4 3
    classDef action fill:#FF9953,color:#171719,stroke:#A64C16,stroke-width:2px
    classDef result fill:#F5EFE1,color:#171719,stroke:#95897C,stroke-width:2px
    class P,E input
    class D action
    class O result
```

## Check the project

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

## Configure typography

Typography checks are off by default. List the characters to flag in
`hygiene.forbidden_chars`. To let `--fix-style` replace a character, map it
to replacement text in `hygiene.replacements`. This example uses a TOML
Unicode escape for a non-breaking space.

```toml
[hygiene]
forbidden_chars = ["\u00A0"]

[hygiene.replacements]
"\u00A0" = " "
```

`--fix-style` requires explicit repository paths. It leaves fenced code
blocks unchanged by default and reports any configured characters without
replacements. A policy can opt in to checking and fixing fenced code with
`hygiene.scan_fenced_code = true`. `hygiene.normalize_pairs = true` applies
configured replacements to the comparison without editing either file.
If a replacement would create a Markdown list marker,
`hygiene.move_leading_chars` can list the source character. In prose the
replacement moves to the end of the preceding line, or is omitted after a
blank line, heading, or fence. The first line and code use direct substitution.
`agent-drift` uses the same policy.

## Track drift

The `[drift]` table can add literal directory prefixes to inline-path
references with `extra_path_roots` and literal phrases before stale dates
with `extra_date_markers`. Defaults recognize common project directories
and the phrases "last updated" and "as of". Repository keys are normally
relative to the project root. `bare_repo_groups` uses only the folder name
in named top-level groups. When reusing a ledger from a previous installation,
set `style_finding_suffix` to match its style finding text after the path.
Changing either identity setting can make old findings appear new.

`agent-drift --gate` exits 0 with new findings and a `#commit` JSON payload,
1 when there is nothing new, or 2 for an error. Pass only the JSON to
`agent-drift --commit` once the downstream report succeeds. Customize human
report labels via `drift.messages.heading` (which accepts `{date:%Y-%m-%d}`),
`drift.messages.denied` and `drift.messages.plans`. This does not change
the payload or the ledger keys.

---

[Previous: Tool catalog](tool-catalog.md) · [All guides](README.md) · [Next: Scheduled tasks](gated-scheduling.md)
