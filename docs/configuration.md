# Configuration

[Fleetwright](../README.md) / [Documentation](README.md) / Setup

Fleetwright uses one optional TOML file at
`${XDG_CONFIG_HOME:-$HOME/.config}/fleetwright/config.toml`, on Linux and
macOS. `FLEETWRIGHT_CONFIG` overrides that location. Paths expand `~`;
prefer absolute paths for scheduled jobs. See the fully commented
[example configuration](../config.example.toml).

`agent-plan` is the exception. It uses the account home from the system
user database and reads `~/.config/fleetwright/config.toml` there. It ignores
caller config, XDG state and ledger overrides. An operator can symlink that
file to a trusted config kept elsewhere.

| Keys | Defaults and meaning |
| --- | --- |
| `projects_root`, `vault_path` | `~/Projects`, `~/Vault`. Roots for discovery and notes. |
| `extra_search_roots` | Empty. Map additional source names to directories with Markdown, text or PDFs. |
| `search_excludes` | Empty. Map source names to paths relative to their roots. |
| `state_dir` | `${XDG_STATE_HOME:-$HOME/.local/state}/fleetwright`. Ledger, search index and caches. |
| `employer_groups`, `excluded_project_dirs` | No groups skipped by default. Discovery skips `archive`, `node_modules`, hidden directories and the configured vault. |
| `agents`, `default_agent` | Built-in CLI IDs by default. Set an ID to an executable name or path. The default is the first installed agent unless set. |
| `embedding`, `search` | Omit for keyword search. See [search](search.md) for ranking, embedding and local integration options. |
| `local_models`, `budget` | Empty. Named model listing endpoints, optional signed-in Codex quota reads, and an external quota adapter. |
| `plan`, `evals`, `smoke`, `smoke_suites` | Local approval, rehearsal and smoke options. See [plans and evals](plans-and-evals.md). |
| `plan_path` | The proposing process's PATH. Override with a colon-separated string for command plans. |
| `hygiene`, `drift` | Optional typography checks and local drift conventions. See [hygiene](hygiene.md). |
| `ledger` | Optional [summary compatibility](ledger.md) settings. |
| `install` | Optional aliases, tool selection and scheduler controls. See [install](install.md). |

## Launcher and transcript sources

`agents` replaces the launcher's default list if provided. Claude and Codex
have special prompt and diagnostic adapters. Generic IDs get a positional
prompt. A disabled launcher choice does not prevent explicit peer/eval
adapters from trying their standard CLI executable.

Transcript sources default to Claude's projects and Codex's sessions
directories under their respective homes. Fleetwright respects
`CLAUDE_CONFIG_DIR` and `CODEX_HOME` and retains legacy
`AGENT_LEDGER_CLAUDE` and `AGENT_LEDGER_CODEX` glob overrides and
`AGENT_LEDGER_DB` for migration or tests.

## Provider credentials and embeddings

Do not store keys in the TOML. Embedding and model endpoint settings can
name an environment variable that contains a bearer token. Local model
probes can also reference a private key file. Scheduled jobs
do not copy arbitrary shell secrets into their definitions. Use authenticated
endpoints only from an environment in which you intentionally supply the key.

With an endpoint set, embedding defaults to Ollama,
`qwen3-embedding:0.6b`, and 512 dimensions. For `api = "openai"`, the
default model is `text-embedding-3-small`. Set the model and dimensions to
values accepted by your local backend.

---

[Previous: Installation](install.md) · [All guides](README.md) · [Next: macOS](macos.md)
