# Owner decisions and delegation

[Fleetwright](../README.md) / [Documentation](README.md) / Delegation and review

[Ask the owner](#ask-the-owner) · [Delegate a brief](#delegate-a-brief) · [Coordinate a team](#coordinate-a-team) · [Isolated execution](#isolated-task-execution)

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
current attempt. Repeat the command if it reports a busy lock before an
attempt has started. Use `--retry` for a new attempt after a failed or
changes-requested result, or to choose a new base after an interrupted start.
Use `--expect-base FULL_SHA` to require the target checkout and any resumed
reservation to use a verified commit before a worker can start.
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

### Team capacity and owner questions

```sh
agent-team limits --parallel 2 --starts 8 --worker-seconds 7200
agent-team start CARD --eligible codex --brief /path/to/brief.md --timeout 900 --parallel 1
agent-team limits --json
agent-team escalate CARD --question 'Should this card wait for the missing dependency?' --notify
```

`limits` persists project-wide ceilings for simultaneous team work, starts,
and reserved worker seconds. Each value accepts zero for unlimited. Raising a
ceiling lets the board use additional capacity and leaves the reservation
history intact. The board counts a running task linked with `bind` against
parallel capacity, while the starts and seconds budget covers attempts
launched by `agent-team start`. The limits apply to the team workflow;
standalone `agent-task` launches use their own admission.

Existing boards keep their cards and history. The first edit saves the new
board format. Use a client that supports board limits for further edits.

`--timeout` caps the worker's execution time for one attempt and defaults to
one hour. The team budget accounts for that full allowance at reservation,
including an attempt that stops before its worker starts or finishes early.
It measures admitted work rather than cost or tokens. Replaying a reservation
reuses its limit settings and costs nothing extra. `--retry` reserves a fresh
attempt and charges again. A start can use `--parallel` to tighten the
effective project limit while that attempt holds a slot. The native runner
retains its slot if the coordinator exits. `list --json` includes the
configured limits and current usage.

Worker profiles follow the target checkout's project routing, then machine
routing, then the default task profile. An explicit `--profile` takes
precedence. The worker's CLI checks that the named profile is available when
it starts. A team start can use `--permissions isolated`
where the assigned worker has a configured isolated executor.

To gather code context for a worker or reviewer, use the recorded base or
result commit. The Team and Reviews pages can index that commit with `G`
and preview an admitted pack with `g`. The same workflow is available in
the CLI. See [Code context from a Git revision](memory.md#code-context-from-a-git-revision).

`escalate` submits an explicit question for a blocked, failed, or unresolved
card. `--notify` authorizes delivery through the existing configured
`agent-ask` channel. The native question remains in the owner queue when
notification is unavailable. Use `agent-team show CARD --json` for the
recorded question ID and `agent-ask show ID` for the answer. Repeating the
same question for the same card state and attempt reuses its recorded ID.
If a concurrent submission is still in progress, retry after it finishes.
An owner answer records a decision for the lead to act on. Card state and
merge eligibility still follow the existing checks. Keep credentials and
private context out of the question.

To authorize notification up front, use `agent-team start CARD --eligible WORKER
--brief BRIEF --notify-on-failure` or `N` in the Team tab. If the attempt is
blocked or fails, Fleetwright submits a generic question through the
configured owner channel and links it to the card. Repetition reuses the
question for the same card state and attempt. Worker logs and the brief are
kept out of the notification.

## Isolated task execution

Use the `isolated` task preset to run an unattended worker in a pinned image
with local rootless Podman. Set up Podman on Linux or inside a dedicated Linux
VM. Run Fleetwright in that Linux environment when the host uses macOS. The
launcher rejects a rootful, remote or missing runtime. It does not fall back
to the host agent. Role-based provider admission still applies to the brief
and checkout.

Provision a worker image ahead of time. Configure it under the intended task
adapter in `config.toml` and use the fully qualified repository digest or
the image's full SHA-256 ID. `podman image inspect --format '{{.Id}}' IMAGE`
shows the local ID. The executor uses only locally available images.

```toml
[isolated_executor.codex]
image = "sha256:<full-image-id>"
entrypoint = "/usr/local/bin/fleetwright-worker"
# Optional normalized, literal paths relative to the repository root.
read_paths = ["src", "README.md"]
write_paths = ["src"]
```

```sh
agent-task permissions --agent codex --mode isolated
agent-task start --agent codex --repo . --brief /path/to/brief.md --permissions isolated --timeout 900
```

The entrypoint reads the brief from standard input, works under `/work`,
and writes its UTF-8 final message to `$FLEETWRIGHT_FINAL`. It receives
`FLEETWRIGHT_AGENT`, `FLEETWRIGHT_PROFILE`, and a fixed `PATH` and `HOME`;
its wrapper can load its own guest settings. Stdout and stderr become task
logs. Use a worker that runs offline, such as a toolchain with an embedded
local model and its own guest-side service. The network namespace has no
external network access. Host credentials, Home, Git metadata and sockets
are outside the bind mounts. Avoid images containing credentials or private
data. The pinned image and the host's runtime and kernel are trusted parts
of this setup.

The runner binds a detached copy of the initial checkout and a result
directory. It disables Podman's automatic mounts and inspects the declared
mounts before launch. The worker
runs with a mapped non-root identity, dropped capabilities, no new privileges,
a read-only image root, temporary storage and limits for CPU, memory, process
count and duration. Cancellation removes the container before accepting
results. The runtime timer also limits a launch whose coordinator exits.
Podman has no separate kernel on Linux. For stronger host separation use a
dedicated Linux VM and keep that VM's host shares and credentials scoped.

On success Fleetwright validates the returned tree and applies its patch only
to the task worktree. It refuses special files, hard links, changed links,
and changes to Git attributes or submodule configuration. Host Git filters
are disabled during the import. Review and merge the resulting commit with
the existing task commands. The preset accepts just one worktree and rejects
`--add-dir`. Workspace transfer is capped at 256 MiB and logs at 32 MiB each.
The runner checks both writable mounts during execution. It caps directory
depth at 64 and sets limits for bytes and entries before launch, reserving
space for outputs if the initial checkout approaches 256 MiB on disk or
50,000 entries. Scratch uses local storage. Use a quota-backed filesystem or
a dedicated VM with a bounded disk to enforce an aggregate limit between checks.

When set, `read_paths` projects the listed files or directory trees into the
initial worker checkout. `write_paths` limits the added, changed or deleted
paths in a returned patch before any changes reach the original worktree.
Omitting a list leaves its corresponding scope at the whole checkout. An
empty read list starts with an empty workspace. An empty write list accepts
only a report with no code changes. Excluded files stay in the task's base
and do not become deletions. The worker can create scratch files during its
run; only the validated Git result may leave the workspace. The outer team
task lock stays with the host coordinator and never enters a guest process.
New Git-ignored outputs are listed in the task record and left in the scratch
workspace for cleanup. A returned addition that collides with an existing
path outside the read projection fails the import before writing the patch.

---

[Previous: Provider budgets](budgets.md) · [All guides](README.md) · [Next: Peer review](peer-agents.md)
