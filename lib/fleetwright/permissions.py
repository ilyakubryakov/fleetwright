"""Adapter permission presets for new interactive sessions and delegated tasks."""

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Preset:
    flags: tuple[str, ...]
    startup: str
    task: bool = True
    task_flags: tuple[str, ...] | None = None

    def for_task(self):
        return self.flags if self.task_flags is None else self.task_flags


MODES = ("native", "confirm", "plan", "workspace", "isolated")
NATIVE_TASK_FLAGS = {
    "codex": ("-s", "workspace-write"),
    "claude": ("--permission-mode", "acceptEdits"),
    "agy": ("--mode", "accept-edits"),
}
CODEX_WORKSPACE = (
    "-c", "sandbox_workspace_write.network_access=false",
    "-c", "sandbox_workspace_write.writable_roots=[]",
)
CLAUDE_PLAN = (
    "--permission-mode", "plan", "--tools", "Read,Glob,Grep",
    "--disallowedTools", "ExitPlanMode", "--strict-mcp-config",
)
PRESETS = {
    "codex": {
        "confirm": Preset(
            ("--sandbox", "workspace-write", "--ask-for-approval", "on-request",
             "-c", 'approvals_reviewer="user"'),
            "Workspace sandbox with user-reviewed escalation requests",
            task=False,
        ),
        "plan": Preset(
            ("--sandbox", "read-only", "--ask-for-approval", "never"),
            "Read-only shell sandbox, with approval requests denied",
            task_flags=("--sandbox", "read-only", "-c", 'approval_policy="never"'),
        ),
        "workspace": Preset(
            ("--sandbox", "workspace-write", "--ask-for-approval", "never", *CODEX_WORKSPACE),
            "Workspace shell sandbox with shell network access and escalations disabled",
            task_flags=("--sandbox", "workspace-write", "-c", 'approval_policy="never"', *CODEX_WORKSPACE),
        ),
    },
    "claude": {
        "confirm": Preset(
            ("--permission-mode", "manual"),
            "Claude manual permission mode, with existing allow and deny rules",
            task=False,
        ),
        "plan": Preset(
            CLAUDE_PLAN,
            "Claude plan mode with read tools selected and external MCP configs disabled",
            task_flags=(*CLAUDE_PLAN, "--permission-prompts", "none"),
        ),
    },
    "agy": {
        "confirm": Preset(
            ("--settings", '{"agentMode":""}', "--sandbox"),
            "Antigravity default permission mode with terminal sandbox requested",
            task=False,
        ),
        "plan": Preset(
            ("--mode", "plan", "--sandbox"),
            "Antigravity plan mode with terminal sandbox requested where available",
        ),
    },
}


def resolve(agent, mode, *, task):
    if mode == "isolated":
        if agent not in NATIVE_TASK_FLAGS:
            raise ValueError(f"{agent} has no isolated task adapter")
        if not task:
            raise ValueError("isolated execution requires a delegated task")
        return Preset((), "Unattended worker in a pinned rootless Podman image with networking disabled")
    if mode == "native":
        if agent == "opencode":
            if task:
                raise ValueError("OpenCode requires an interactive session")
            return Preset((), "OpenCode's configured permissions", task=False)
        return Preset((), "Existing launcher or task adapter defaults", task_flags=NATIVE_TASK_FLAGS.get(agent))
    preset = PRESETS.get(agent, {}).get(mode)
    if preset is None:
        raise ValueError(f"{agent} does not support the {mode} permission preset")
    if task and not preset.task:
        raise ValueError(f"{mode} requires an interactive session")
    return preset


def describe(agent, mode, *, task, as_json):
    rows = []
    for name in (mode,) if mode else MODES:
        try:
            preset = resolve(agent, name, task=task)
        except ValueError:
            if mode:
                raise
            continue
        flags = preset.for_task() if task else preset.flags
        row = {"name": name, "startup": preset.startup, "flags": list(flags)}
        if name == "isolated":
            row["requires"] = ["local rootless Podman on Linux", f"isolated_executor.{agent}"]
        rows.append(row)
    target = "task" if task else "session"
    if as_json:
        print(json.dumps({"agent": agent, "target": target, "permissions": rows}))
    else:
        for row in rows:
            print(f"{agent} {target} {row['name']} - {row['startup']}")
