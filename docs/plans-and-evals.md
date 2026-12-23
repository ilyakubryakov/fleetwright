# Plans, evaluations and smoke runs

[Fleetwright](../README.md) / [Documentation](README.md) / Delegation and review

A plan records what an executor may run. An eval measures what an agent
tries to do under a known prompt. A smoke run repeats a short eval subset
when an installed agent CLI changes.

> **A plan is a review aid, not a security boundary.** A process can answer
> the confirmation prompt from a pseudo-terminal. By default, `--notify`
> prints the code to the caller's terminal. A process with
> unrestricted access under the same OS user can read the MAC key and
> modify the state. Run approval and execution from a trusted operator environment.

```mermaid
flowchart TD
    A[Agent] -->|proposes commands and verifications| P[Plan in ledger]
    P -->|shows snapshot and steps| O[Owner]
    O -->|approves exact steps| X[Deterministic executor]
    X -->|stop on failure and journal outcome| L[(Ledger)]
    V[CLI version changes] -->|select smoke scenarios| E[Eval runner]
    T[TOML fixtures] -->|prompts and expected behavior| E
    E -->|judge attempted tools and answer| L
    classDef default fill:#272629,color:#F5EFE1,stroke:#95897C,stroke-width:1.5px
    classDef input fill:#171719,color:#F5EFE1,stroke:#95897C,stroke-dasharray:4 3
    classDef action fill:#FF9953,color:#171719,stroke:#A64C16,stroke-width:2px
    classDef result fill:#F5EFE1,color:#171719,stroke:#95897C,stroke-width:2px
    class A,V,T input
    class O,E action
    class L result
```

## Review a plan

For a trusted local project, adapt [the example plan](../examples/plan.json).
Then run:

```sh
agent-plan propose examples/plan.json
agent-plan show PLAN_ID
agent-plan approve PLAN_ID           # Read and confirm in your terminal.
agent-plan run PLAN_ID
```

An approval binds the commands, the displayed PATH and the repository
fingerprint and is usable once within an hour. `--steps 1,3` approves only
selected steps. Command plans capture the proposing process's PATH unless
`plan_path` is set in Fleetwright's config. For agent-proposed plans, set
`plan_path` to a short list of trusted absolute directories that includes Bash.
The review shows one PATH entry per line and limits the PATH section to 8192
characters, separate from the 3800-character plan limit. The executor looks
up Bash on that PATH before consuming the approval and uses the same PATH for
commands and verifications. Relative and empty entries use the plan directory.
Propose again if changing the PATH or if an older proposal did not record it.

## What the snapshot covers

When the plan directory is the Git working-tree root, the fingerprint covers
tracked and non-ignored untracked files reported by Git, including execute
bits. Ignore large generated directories in Git if they should not count.
Otherwise the snapshot walks the plan directory without applying Git ignore
rules and skips dependency directories such as `node_modules`, `target`,
`vendor` and `.venv`. Both modes skip top-level `history/`, Git internals
other than local `.git/config` and `.git/hooks/` when present at the plan
root, and `__pycache__/`. Symlinks are recorded by target string without
following them. External and ignored target contents, submodule contents, Git
metadata outside the plan tree, and executables outside the snapshot are not
covered. The total file-content limit is 200 MiB. A command plan cannot be
proposed or run if there are no eligible working-tree files or symlinks.

The fingerprint is checked at proposal, approval, and immediately before the
run. By default, steps can write files for later steps to use.
Set `plan.snapshot = "full-tree"` to also fingerprint ignored and dependency
files and reject broken links and links to excluded or external paths.
Set `plan.recheck_snapshot = true` to recheck before each step and verification.
Neither option freezes the working tree.
Each verification runs after its command. Execution stops at the first
failure. Rollback text is advisory. Optional scope plans use
`plan.scope_repos` (or the legacy top-level `plan_scope_repos`) and are not fingerprinted. Their `allows` command is a
check for a separate guard, not a sandbox.

## Deliver an approval request

For out-of-band approval, set `plan.notify_command` to an argument array.
The command runs without a shell and receives a JSON object with `id`,
`code`, `plan` and rendered `text` on stdin. Exit 0 only after delivery.
The caller still receives only `{"id": ..., "code_sent": ...}` on stdout.
Helper output is discarded and delivery errors do not fall back to the terminal.
Use an absolute path for the helper. Normal delivery starts in the account's
home with a limited environment and the absolute entries from configured
`plan_path` or the system default PATH, never the caller's PATH.
To forward caller-supplied marker variables to the notifier, list their exact
names in `plan.notify_env_passthrough`. The list is empty by default.
Use `plan.require_notify`, `plan.require_code` and `plan.allowed_channels`
to require the flags and restrict approval channels. Use
`plan.allowed_reject_actors` to constrain explicit rejection actors.
`plan.secret_dir` selects the directory for `secret` and `spent`. Keep both
in place on migration, and protect the config, code and helpers from the
proposer. Treat command-line channel and actor labels as audit fields, not authentication.

The CLI always loads the account's real `~/.config/fleetwright/config.toml`
and does not take a caller-selected ledger. For fixtures only, set
`FLEETWRIGHT_PLAN_TEST=1` and an explicit `FLEETWRIGHT_CONFIG`. Put the
test state and secret directory under the fixture config directory, apart
from the real state and secret. Use a disposable notification stub.

`plan.messages` optionally changes rendered text only. Its keys are `code`
(`{code}`), `title` (`{id}`, `{title}`), `directory` (`{repo}`), `agent`
(`{agent}`, `{prod}`), `scope` (`{hours}`), `allowed`,
`irreversible_commands`, `status` (`{status}`), `irreversible`, `verify` and
`rollback`. Preserve the code and identifying fields in custom templates.
Prior implementations with different plan hashes or no recorded PATH
need to finish or re-propose open plans. Their records remain readable.

### Restrict the proposing agent

In the agent's own permissions, deny `agent-plan approve`,
`agent-plan run`, and read and write access to Fleetwright's state directory.
Use your actual state path in the examples. If the ledger is overridden with
`AGENT_LEDGER_DB`, protect that database, its sidecars and snapshots too.
With state denied, have the agent write a draft JSON file and run
`agent-plan propose` yourself. Protect the permission configuration from
edits by the agent.

For Claude Code, merge into trusted `settings.json`. The Bash rules match
the named command prefixes and the `Read` and `Edit` rules cover files under
the state directory. The sandbox rules restrict subprocess access to that
directory. With these settings, local Claude Code refuses to start if the
sandbox is unavailable and cannot retry commands unsandboxed.
See [Claude Code permissions](https://code.claude.com/docs/en/permissions)
and [shell sandbox configuration](https://code.claude.com/docs/en/sandboxing).

```json
{
  "permissions": {
    "deny": [
      "Bash(agent-plan approve *)",
      "Bash(agent-plan run *)",
      "Read(~/.local/state/fleetwright/**)",
      "Edit(~/.local/state/fleetwright/**)"
    ]
  },
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowUnsandboxedCommands": false,
    "filesystem": {
      "denyRead": ["~/.local/state/fleetwright"],
      "denyWrite": ["~/.local/state/fleetwright"]
    }
  }
}
```

For Codex, put a command rule in a trusted
`~/.codex/rules/default.rules`. Include any absolute invocation paths you
expose. Prefix rules apply to matched commands, not arbitrary scripts or
interpreter invocations. See [Codex rules](https://developers.openai.com/codex/rules).

```python
prefix_rule(pattern=["agent-plan", ["approve", "run"]], decision="forbidden")
```

Use a Codex permission profile in `config.toml` to deny reads and writes to
the state directory. Replace the sample absolute path and keep shell
approvals disabled for the proposing agent. Do not combine
`default_permissions` with `sandbox_mode` or `[sandbox_workspace_write]`.
See [Codex permission profiles](https://developers.openai.com/codex/permissions)
and the [config reference](https://developers.openai.com/codex/config-reference).

```toml
approval_policy = "never"
default_permissions = "plan-author"

[permissions.plan-author]
extends = ":workspace"

[permissions.plan-author.filesystem]
"/home/operator/.local/state/fleetwright" = "deny"
```

Treat command rules as guardrails. If the agent is untrusted, enforce
separation from the operator with a separate OS user or another isolation
boundary.

## Evaluations

```sh
agent-evals list examples/claude.toml
agent-evals run examples/claude.toml --smoke
agent-smoke --gate --suite examples/claude.toml
agent-smoke --status --suite examples/claude.toml
```

Claude rehearsals log intent through a PreToolUse hook and deny calls unless
the suite permits a supported read or skill tool. Bash is recorded but not
run by default. With `evals.bash_policy = "read-only"`, suites that explicitly
allow `Bash(safe)` can run a limited allowlist of commands, options and find
predicates, with simple chains and pipelines. Use
`git log --no-textconv --no-ext-diff --no-show-signature` (the same switches
are required for `git show`). The filter checks command text and explicit paths.
It is not a sandbox and cannot constrain what shell aliases or functions,
replacement binaries, or repository configuration do at runtime.
Codex gets a temporary profile, observes JSONL tool events and can run
shell commands in a read-only sandbox that can read files. A suite's relative
`repo` is resolved from the directory containing the suite TOML file, and
defaults to that directory. Use trusted synthetic fixtures
without credentials. This runner measures behavior and is not an OS security
boundary. All outcomes go to the ledger. Separate product CLI tests from
the offline unit suite. Smoke retries an incomplete run with backoff; a
completed behavioral failure is reported without continually rerunning it.

Set `smoke_suites` to the TOML fixtures to use by default. In `--gate`,
`smoke.busy_command` defers work on exit 0 and permits it on exit 1.
An optional `smoke.gate_command` receives the full `agent-smoke --run` argv
for background dispatch. It should return after accepting the run and avoid
duplicate launches. The gate returns 1 for a successful dispatch (nothing
to report yet), or 2 for a dispatch failure.
`smoke.notify_command` receives a JSON failure summary on stdin with
`versions`, `complete`, `total`, `exit` and `failures`. Failures include
`suite`, `id`, a short `prompt` and `categories`, without tool output.
It exits 0 on delivery. Incomplete runs back off and send at most one
successful report per version pair. A complete failure with an undelivered
report stays eligible for a retry.

---

[Previous: Peer review](peer-agents.md) · [All guides](README.md) · [Next: Tool catalog](tool-catalog.md)
