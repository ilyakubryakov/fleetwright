# Project tool catalog

[Fleetwright](../README.md) / [Documentation](README.md) / Delegation and review

`agent-tool` keeps project tool descriptions under `.fleetwright/tools/` and
active selections in local Fleetwright state. Run it from a Git checkout or
use `agent-tool --repo PATH`. Linked worktrees share the selection history for
the checkout's Git repository.

## Installation report

`installation-report` is the built-in catalog entry. Run `agent-tool report`
to get the installer diagnostics for platform support, Python, SQLite FTS5,
resolved configuration, command availability, and the user scheduler. The
report also works outside a Git checkout and leaves installation and state
files untouched.

```sh
agent-tool list
agent-tool show installation-report
agent-tool report
```

## Draft and review a tool

A draft contains a manifest, brief, entry file, and a starter fixture. Pick
`skill` for a `SKILL.md` that documents an agent procedure or `cli` for a
`tool.py` that implements a repeatable operation. Each manifest includes its
ID, kind, title, description, owner, version, scope, declared permissions,
inputs, outputs, examples and fixture paths. Declared permissions describe the
tool's requirements. Actual permissions come from the agent or runtime.

```sh
agent-tool draft report-check --kind cli --title 'Check report output' --brief /path/to/brief.md
git add .fleetwright/tools/report-check
git commit -m 'Draft report check tool'
```

Put implementation instructions and expected fixture results in `BRIEF.md`.
Include that file in the task brief or pass it to `agent-task start --brief`
after the draft is committed. An eligible worker can implement the entry,
expand the fixtures and add tests in its task worktree. Check its recorded diff,
run the fixture in the intended environment and choose an independent reviewer
for the resulting commit. The task and review commands are described in
[owner decisions and delegation](delegation.md).

## Activate and roll back

After review, use the full commit ID of the version in the project checkout.
The tracked tool directory, Git index and working files must match that
version. The catalog checks raw file contents without Git filters, rejects
symlinks and submodules in the tool directory, and verifies that the manifest,
entry and declared fixture files are tracked.

```sh
agent-tool activate report-check --commit "$reviewed_commit"
agent-tool show report-check --json
agent-tool entry report-check
agent-tool rollback report-check
```

`entry` reads the active Git blob so an agent can inspect the exact selected
version even if the working entry changes. Activation records the revision and
does not execute the entry, add it to `PATH`, or install it into any agent's
skills. Keep commits referenced locally if you need to roll back after a
history rewrite. Rollback restores the preceding selection. Rolling back the
first selection returns the tool to draft status.

If the earlier Git commit is gone, restore it before rolling back or use
`agent-tool deactivate report-check` to clear the local selection and its
rollback history. This leaves project source files and commits intact.

`agent-tool list --json` returns each built-in entry, draft and active tool
with its metadata, status and selected commit. Fleetwright Home's Tools tab
uses this catalog.

## Checked tool delivery

Start from a committed draft. `build` creates or reuses the team card for the
exact starting commit. Choose the worker, explicitly make it eligible to
receive the job, and assign an independent reviewer.

```sh
agent-tool build report-check --worker codex --eligible codex --reviewer claude
agent-team show CARD_ID
agent-tool check report-check --commit RESULT_SHA
agent-review --repo . --commit RESULT_SHA --reviewer claude 'Review the tool and fixture coverage'
agent-team review CARD_ID --reviewer claude --commit RESULT_SHA --verdict approve
agent-team merge CARD_ID --yes
agent-tool release report-check --card CARD_ID
```

The console Tools page provides `g` to build, `G` to retry an interrupted or
failed build, `f` to check the fixtures, and `v` to select the approved,
merged version. A fresh check replaces earlier fixture evidence only when
it succeeds. `release` matches the verification and team verdict against the
same full commit and restricts the result to that tool directory.

A skill fixture contains a `contains` array of text expected in its procedure.
A CLI fixture supplies an `input` JSON value and the `expected` JSON output.
CLI checks require a locally installed, pinned Python image and rootless
Podman on Linux or in a Linux VM. Configure the `tool` fixture executor with
the image ID and the Python entrypoint from that image, for example:

```toml
[isolated_executor.tool]
image = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
entrypoint = "/usr/local/bin/python3"
```

The check invokes the committed tool in a disposable, offline container and
compares its output with the expected value on the host. Selection does not
run the selected tool or install it into the agent's tool configuration.

---

[Previous: Plans and evaluations](plans-and-evals.md) · [All guides](README.md) · [Next: Instruction hygiene](hygiene.md)
