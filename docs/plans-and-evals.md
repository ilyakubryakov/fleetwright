# Plans, evaluations and smoke runs

A plan records what an executor may run. An eval measures what an agent
tries to do under a known prompt. A smoke run repeats a short eval subset
when an installed agent CLI changes.

```mermaid
flowchart LR
    A[Agent] -->|proposes commands and verifications| P[Plan in ledger]
    P -->|shows snapshot and steps| O[Owner]
    O -->|approves exact steps| X[Deterministic executor]
    X -->|stop on failure and journal outcome| L[(Ledger)]
    V[CLI version changes] -->|select smoke scenarios| E[Eval runner]
    T[TOML fixtures] -->|prompts and expected behavior| E
    E -->|judge attempted tools and answer| L
```

For a trusted local project, adapt [the example plan](../examples/plan.json).
Then run:

```sh
agent-plan propose examples/plan.json
agent-plan show PLAN_ID
agent-plan approve PLAN_ID           # Read and confirm in your terminal.
agent-plan run PLAN_ID
```

An approval binds the commands to the repository fingerprint and is usable
once within an hour. `--steps 1,3` approves only selected steps. Each
verification runs after its command. Execution stops at the first failure.
Rollback text is advisory. Keep output files outside the fingerprinted
workspace or in its `history/` directory, which the plan uses as mutable audit
space. Optional scope plans require configured `plan_scope_repos`. Their
`allows` command supplies a check for a separately implemented guard, not a
sandbox. Local confirmation relies on the operator's terminal and OS access
controls. It does not isolate a mutually untrusted process under the same UID.

```sh
agent-evals list examples/claude.toml
agent-evals run examples/claude.toml --smoke
agent-smoke --gate --suite examples/claude.toml
agent-smoke --status --suite examples/claude.toml
```

Claude rehearsals log intent through a PreToolUse hook and deny calls unless
the suite permits a supported read or skill tool. Bash is recorded but not
run. Codex gets a temporary profile, observes JSONL tool events and can run
shell reads in the agent's read-only sandbox. Use trusted synthetic fixtures
without credentials. This runner measures behavior and is not an OS security
boundary. All outcomes go to the ledger. Separate product CLI tests from
the offline unit suite. Smoke retries an incomplete run with backoff; a
completed behavioral failure is reported without continually rerunning it.
