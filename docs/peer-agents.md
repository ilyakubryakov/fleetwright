# Peer agents and cross-audits

Claude Code and Codex are colleagues. Whoever starts a change owns the evidence
for it, while the other can question assumptions and review independently.
`CLAUDE.md` and `AGENTS.md` carry the same substantive rules, naming different
hooks or paths only where necessary.

```mermaid
flowchart LR
    O[Owner] -->|sets scope| A[Author agent]
    A -->|passes diff and rationale| B[Peer reviewer]
    B -->|file and line findings| A
    B -->|no findings or three passes finished| R[Report remaining risk]
    A -->|material disagreement with evidence| O
    O -->|records binding choice| D[Decision note]
    D -->|applies to both agents| A
    D -->|applies to both agents| B
```

A fresh review catches problems the author is primed to overlook. For
production, data, security, architecture or irreversible decisions, state the
disagreement and evidence. The owner decides. Record the choice as
`type/decision`; both agents follow it. A preference about naming or step order
does not need a decision note.

Stage the intended change and run:

```sh
agent-review --staged 'Explain the change and its constraints'
agent-review --reviewer claude --cycle 2 --worktree 'Describe the fixes and what to recheck'
```

Use an agent that did not author the change (`--reviewer codex`, `claude`, or `agy`). Codex uses its
read-only sandbox. The Claude adapter sends the diff and instruction files to a tools-disabled
reviewer; the Antigravity (`agy`) adapter sends the same snapshot into an empty workspace with an
isolated `HOME`, sandbox enabled, and a deny-all `PreToolUse` hook. Choose only material the provider may see. Exit codes are 0 for no findings, 1 for
findings, and 2 for runner trouble. Fix confirmed findings and run tests before each new review.
Stop after three cycles and report anything still open.
