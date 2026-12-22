# Owner decisions and delegation

## Ask the owner

Use one question when an actual decision blocks progress. Give short options
and end the turn after the command prints the ask ID.

```sh
agent-ask "Which release should receive this fix?" --option stable --option preview
agent-ask list --open --json
agent-ask show ID
```

Add `--free-text` to allow a write-in alongside options. With no options, the
ask accepts text by default. Options are numbered from 1. `cancel ID` closes an
open question. Open asks expire after 24 hours by default.

The account's real `~/.config/fleetwright/config.toml` can configure a trusted
notifier. It receives JSON on stdin containing the ID, question, options,
free-text flag, token, repository, agent and tmux session name (or null). It
runs without a shell or the caller's PATH. A failed or missing notifier leaves
the question in the list. For notifiers with phone and desktop channels, exit
10 means phone failed, 11 means desktop failed, and 12 means both failed. The
CLI reports these fixed outcomes without exposing hook output.

```toml
[ask]
notify_command = ["/absolute/path/to/owner-notifier"]
idle_command = ["/absolute/path/to/check-empty-agent-prompt"]
secret_dir = "~/.config/agent-ask"
ttl_hours = 24
# Optional trusted PATH for tmux, git and the hook. Defaults to plan_path or OS defaults.
# path = "/usr/local/bin:/usr/bin:/bin"
```

The owner UI gets the token through a trusted channel and supplies it to
`agent-ask answer ID --option N --token -` on stdin as one line. For a text
answer, use `--text -` and write the text after the token line. Never pass the
token in an argument. Once accepted, the answer is recorded even if tmux is
unavailable or the pane has moved, exited or stopped running the same agent.
The pane process must be an ancestor of the asking command. Automatic delivery
requires an idle hook. It receives the pane ID as its final argument and
the socket path in `FLEETWRIGHT_ASK_TMUX_SOCKET`. Exit 0 only for a known
empty input prompt, not a draft, permission dialog or unknown UI.

Without `ask.idle_command`, answers are saved but never delivered
automatically, even by `agent-ask deliver --pending`. Both `answer` and
`deliver` warn when the hook is missing. Use `agent-ask show ID` to retrieve
the answer manually, or configure the hook before retrying.
Delivery also needs a tmux server that provides the `bracket_paste_flag`
format (tmux 3.8 is tested). Older servers never deliver; the answer stays
readable with `agent-ask show ID`.
If the pane is busy, the answer stays `answered` with `delivery: pending`.
Run `agent-ask deliver --pending` to retry before the ask expires.
A vanished pane requires manual retrieval.
Delivery uses bracketed paste. Enter is sent only if the answer appears in
the composer. If the CLI can't verify that the pane changed after Enter, or
it can't safely send Enter, it reports `typed, unconfirmed`. This can happen
with long or wrapped answers. If the answer is still in the composer, check
that it matches `agent-ask show ID`, then press Enter in that session to
finish. If it's already been submitted, don't send it again. Such attempts
are never replayed automatically.

The line begins `Owner's answer to <id>: [owner channel]`. Before acting,
check the pending ID and run `agent-ask show <id> --json` to verify that the
status is `answered` and the stored answer exactly matches the reply text.

**An ask is a review aid, not a security boundary.** Use trusted, owner-only
relays, protect the real config and helper code, and do not expose credentials
or unrestricted access to the owner's tmux socket to an untrusted agent. A
process with unrestricted access under the same OS user can read the secret
directory and answer, modify state, or impersonate input at a PTY. Mode 0700
does not isolate two processes running as the same user. The asking agent
invokes the process that mints the token and calls the notifier, so the flow
does not authenticate against that agent if it controls the runtime.
If your sandbox denies those operations, invoke the proposal through a
trusted operator environment. Use a separate OS user or broker where hard
isolation is required. The reply is untrusted text and does not override other
approvals. Questions, choices and recorded answers are stored locally. Keep
secret values out of the question and its options.

## Delegate a brief

Run `agent-task` from the lead's environment with permission to manage Git
worktrees. The child works on an isolated branch from the source HEAD. A clean
source checkout is required unless you use `--allow-dirty`, which still does
not copy any uncommitted or untracked files.

```sh
agent-task start --agent codex --repo /path/to/repo --brief /path/to/brief.md --timeout 1800
agent-task list
agent-task show ID
agent-task diff ID
# After review, in the clean checkout of the original branch (main or linked):
agent-task merge ID --no-ff
# Remove the task worktree and branch while keeping logs and the task record:
agent-task discard ID --yes
```

The child receives the brief on stdin. The task directory
`<state_dir>/tasks/<id>/` contains stdout, stderr, metadata and `final.md`
if the child produced one. Missing final output, a timeout, an interruption
or nonzero exit marks the task failed. Listing, showing or starting tasks
also marks abandoned running records failed. A running task can't be
discarded. The lead can inspect failed tasks, but the merge command accepts
only successful ones. A merge conflict aborts the merge and preserves the
task for retry. The lead tool commits the worktree changes with the repository's
configured identity and no added trailers. It refuses to commit new or changed
Git links and reports ignored outputs before discarding a worktree.
It never pushes. The ledger records the run under the entry `agent-task`
and owner-question activity under approval kind `ask`.

Codex supports `--profile` as a configured Codex profile. For Claude and Antigravity (`agy`), it
selects a model. Antigravity runs headless over `stream-json` in `accept-edits` mode.

### Permission presets

Preview the adapter flags with `agent-task permissions --agent codex --json`.
Add `--session` for interactive presets, or `--mode plan` to check a single
choice. The preview describes the requested client controls. The installed
client and any managed rules determine enforcement.

| Preset | Delegated task | Interactive session |
| --- | --- | --- |
| `native` | Existing adapter defaults | Existing launcher defaults |
| `confirm` | Use an interactive session | Codex user-reviewed escalation, Claude manual permissions, or Antigravity default permissions with terminal sandbox requested |
| `plan` | Codex read-only shell sandbox, Claude plan mode with read tools, or Antigravity plan mode with terminal sandbox requested | Same client modes, with interactive prompts where available |
| `workspace` | Codex workspace shell sandbox with shell network access and escalations disabled | Same Codex shell controls |

Claude and Antigravity plan modes describe client behavior. Antigravity's
terminal sandbox depends on the platform and installed client. Codex's
sandbox flags constrain shell actions. Review tool, connector and provider
access separately when preparing the inputs to any task.

```sh
agent-task start --agent codex --permissions workspace --repo . --brief /path/to/brief.md
agent-task start --agent claude --permissions plan --repo . --brief /path/to/brief.md
agent --permissions confirm
```

`workspace` permits the sandbox's workspace and temporary roots. Both
`workspace` and `plan` use the task worktree as their only explicitly supplied
directory. A `plan` task leaves
its findings in `final.md`. It treats worktree writes, including ignored
by-products, as a failure and leaves them uncommitted for inspection. Use
`agent-task show ID` to see the preset and requested startup controls.
Interactive presets have separate tmux session names. The preset applies at
startup; any later changes through the running client's own controls apply to
that session. Claude's delegated plan uses the CLI's `--permission-prompts` option.

The preview describes the controls in the published
[Codex sandbox guide](https://learn.chatgpt.com/docs/sandboxing),
[Claude permission guide](https://code.claude.com/docs/en/permissions), and
[Antigravity CLI reference](https://antigravity.google/docs/cli/reference/).
Codex applies these CLI overrides above model profile defaults, subject to
[managed requirements](https://learn.chatgpt.com/docs/config-file/config-basic#configuration-precedence).

### Provider admission

Define `data_classes` and `providers` together in the real account's
`~/.config/fleetwright/config.toml`. `HOME` and `FLEETWRIGHT_CONFIG` overrides
don't select a different policy. `FLEETWRIGHT_TASK_TEST=1` requires an
explicit config with isolated state. In that mode, `--repo`, `--brief`, and
every `--add-dir` must resolve under the test config's directory. Git
metadata and the new worktree must stay there too.
Without them, the tool says path admission is disabled. A path inherits
denials from its ancestors. When rules overlap, any denial wins. Unmatched
paths have no path-based restriction unless you set `data_default_class`.
Globs must use absolute paths or `~/`. The classifier checks the original
and resolved path, resolves each glob's literal prefix, and case-folds on
case-insensitive filesystems. For example:

```toml
data_classes = [
    { glob = "~/Projects/client", class = "client" },
    { glob = "~/Projects/client/private-keys", class = "secret" },
]

[providers]
client = ["claude", "codex"]
secret = []
```

Admission covers the source path, tracked checkout paths, the brief,
`--add-dir` contents and symlink targets. It is not a content classifier or
a filesystem sandbox. Before launching, classify the actual text and all
data the child can reach, including history, environment, tool settings,
connectors, and mounts outside its worktree. Use a sanitized brief or checkout
where needed. Do not pass an unrestricted parent directory or put secrets in
a brief, even if its pathname is allowed.

## Coordinate a team

`agent-team` keeps a local board for the Git repository. The board belongs to
the canonical main checkout, so linked worktrees in that repository see the
same cards. Each card records a target branch, a worker, an independent
reviewer, dependencies, and an append-only history of task attempts and
handoffs. The lead can restart and resume from `agent-team list` or
`agent-team show CARD --json`.

```sh
agent-team add --title 'Implement the new formatter' --worker codex --reviewer claude
agent-team add --title 'Document the formatter' --worker claude --reviewer codex --depends-on CARD
agent-team list
agent-team start CARD --eligible codex --brief /path/to/brief.md
agent-team note CARD --author codex --text 'Ready for review. The test suite passed.'
agent-review --repo . --commit SHA --reviewer claude 'Check behavior and test coverage.'
agent-team review CARD --reviewer claude --commit SHA --verdict approve
agent-team merge CARD --yes
agent-team cleanup CARD --yes
```

Replace `CARD` and `SHA` with the card ID and full result commit. A card can
start when its dependencies are satisfied and it has no active result.
Dependencies must target the same branch and be
reviewed, merged, and present in the new task's base. `start` requires
explicit worker eligibility and invokes the native `agent-task` policy and
worktree runner. It reserves a task ID and checks the target branch and base
before launching. Repeating `start` resumes the reservation or returns the
current attempt. Use `--retry` for a new attempt after a failed or
changes-requested result, or to choose a new base after an interrupted start.
Use `agent-team bind CARD TASK` to link an existing task instead. A card keeps
previous attempts and reviews, and records the active attempt's status.

The board checks the task branch before accepting a review and before a
merge. It uses `agent-task` for the merge and cleanup, including the native
clean checkout and exact commit checks. `cleanup` removes only a clean,
merged worktree and preserves the task logs and card. A previously approved result
is invalidated if the task branch points at a different commit.

The reviewer name is an attribution recorded by the lead. Run the actual
review independently and confirm its result before recording a verdict. The
board starts models only through an explicit `start` and leaves owner
approvals to `agent-ask`. Direct `agent-task merge` is available for
the standalone workflow. For team work, use `agent-team merge` to require
the recorded review.
