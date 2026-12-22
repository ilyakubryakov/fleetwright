"""Select the development lead and route role-based Fleetwright jobs."""

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from . import agents, routing
from .config import config_path, read_settings, settings
from .files import atomic_write

ROOT = Path(__file__).resolve().parents[2]
PEERS = ("claude", "codex", "agy")
LAUNCHERS = (*PEERS, "opencode")
BUDGET_AGENTS = {"Claude": "claude", "Codex": "codex", "Antigravity": "agy"}


def home_root():
    value = os.environ.get("FLEETWRIGHT_HOME_DIR")
    return Path(value).resolve() if value else None


def preference():
    home = home_root()
    if home is None:
        return agents.default_agent_file()
    home_config = Path.home() / ".config"
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home_config)
    if role_settings(home / "fleetwright/roles.toml").get("default_agent_file") != "agent/default":
        raise ValueError("the Home role profile must use default_agent_file = 'agent/default'")
    for root in dict.fromkeys((config, home_config)):
        overlay = root / "fleetwright/roles.toml"
        try:
            configured = role_settings(overlay).get("default_agent_file")
        except FileNotFoundError:
            continue
        if configured is not None:
            if not isinstance(configured, str) or configured.strip() != "agent/default":
                raise ValueError(f"{overlay}: default_agent_file differs from the station preference")
            break
    else:
        raise ValueError("the role profile is missing; apply the Fleetwright Home bootstrap first")
    target = config / "agent/default"
    if not target.resolve().is_relative_to(config.resolve()):
        raise ValueError(f"{target}: symlink resolves outside the configuration directory")
    return target


def lead():
    selected = preference()
    if selected is None:
        value = settings().get("default_agent")
        return (value if value in LAUNCHERS else None), str(config_path())
    try:
        value = selected.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None, str(selected)
    if value not in LAUNCHERS:
        raise ValueError(f"{selected}: expected one of {', '.join(LAUNCHERS)}")
    return value, str(selected)


def role_settings(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


def task_setting(table, agent):
    home = home_root()
    path = (home / "fleetwright/roles.toml" if home else
            Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "fleetwright/roles.toml")
    profiles = read_settings(path).get(table, {})
    if not isinstance(profiles, dict):
        raise TypeError(f"roles.toml {table} must be a table")
    value = profiles.get(agent)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"roles.toml {table}.{agent} must be a nonempty string")
    return value


def task_permission_path(project=None):
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if project is None:
        target = root / "fleetwright/task-permissions.json"
    else:
        key = hashlib.sha256(os.fsencode(project)).hexdigest()
        target = root / "fleetwright/project-permissions" / f"{key}.json"
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{target}: symlink resolves outside the configuration directory")
    return target


def local_task_permissions(path):
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(values, dict) or any(
        agent not in PEERS or not isinstance(mode, str) or not mode.strip() for agent, mode in values.items()
    ):
        raise ValueError(f"{path}: expected an object mapping agents to permission presets")
    return values


def project_root(project):
    folder = Path(project).expanduser().resolve(strict=True)
    if not folder.is_dir():
        raise ValueError(f"{folder}: expected a project directory")
    if git := shutil.which("git"):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        result = subprocess.run([git, "-C", str(folder), "rev-parse", "--show-toplevel"], env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False)
        if result.returncode == 0:
            return Path(os.fsdecode(result.stdout).rstrip("\n")).resolve()
    parents = (folder, *folder.parents)
    git_root = next((path for path in parents if (path / ".git").exists()), None)
    return git_root or next((path for path in parents if any(
        (path / name).is_file() for name in ("CLAUDE.md", "AGENTS.md"))), folder)


def task_project(forwarded):
    # Match the task parser's last --repo option, including its unambiguous aliases.
    repo = None
    tokens = iter(forwarded)
    for token in tokens:
        if token == "--":
            break
        flag, equals, value = token.partition("=")
        if flag in {"--r", "--re", "--rep", "--repo"}:
            repo = value if equals else next(tokens, None)
            if not equals and (repo is None or repo.startswith("-")):
                raise ValueError(f"{flag} needs a path")
    return project_root(repo) if repo is not None else None


def task_permission(agent, project=None):
    if project is not None and agent in (scoped := local_task_permissions(task_permission_path(project))):
        return scoped[agent], "Project override"
    path = task_permission_path()
    if agent in (local := local_task_permissions(path)):
        return local[agent], "Local override"
    mode = task_setting("task_permissions", agent)
    origin = "Home profile" if home_root() else "Role profile"
    return mode, origin if mode else "Adapter default"


def delegated_agent(selected, worker):
    if selected == "opencode":
        return worker
    if worker is not None:
        raise ValueError("--worker selects a delegated worker for an OpenCode lead")
    return selected


def installed(agent):
    command = agents.launcher_agents().get(agent)
    return bool(command and shutil.which(command))


def role_status(selected, source, project, worker=None):
    task_agent = delegated_agent(selected, worker)
    permissions, origin = task_permission(task_agent, project) if task_agent in PEERS else (None, None)
    routes = routing.effective(project)
    return {
        "lead": selected,
        "source": source,
        "task_agent": task_agent if task_agent in PEERS else None,
        "task_profile": (routes["settings"]["profiles"].get(task_agent) or task_setting("task_profiles", task_agent))
        if task_agent in PEERS else None,
        "task_permissions": permissions,
        "task_permission_source": origin,
        "task_permission_project": str(project) if project is not None else None,
        "choices": [{"agent": agent, "installed": installed(agent)} for agent in LAUNCHERS],
        "reviewers": [agent for agent in PEERS if selected is not None and agent != selected and installed(agent)],
        "routing": routes,
    }


def render(data, structured):
    if structured:
        print(json.dumps(data))
    else:
        print(f"Development lead: {data['lead'] or 'choose an agent with agent-role set'}")
        print(f"Source: {data['source']}")
        label = data["task_agent"] or "unavailable"
        suffix = f" ({data['task_profile']})" if data["task_profile"] else ""
        print(f"Task agent: {label}{suffix}")
        if data["task_permissions"] is not None:
            print(f"Task permissions: {data['task_permissions']}")
        print("Independent reviewer candidates: " + (", ".join(data["reviewers"]) or "none installed"))


def reviewer(author, eligible, preferences=()):
    candidates = [agent for agent in PEERS if agent != author and agent in eligible and installed(agent)]
    if not candidates:
        raise ValueError(f"no installed, eligible reviewer independent of {author}")
    for candidate in preferences:
        if candidate in candidates:
            return candidate
    budget = shutil.which("agent-budget")
    if budget:
        try:
            result = subprocess.run([budget, "--cached", "--json"], check=True, capture_output=True,
                                    text=True, timeout=2, stdin=subprocess.DEVNULL)
            ranking = json.loads(result.stdout).get("least_used_first", [])
            for item in ranking:
                ranked = BUDGET_AGENTS.get(item, item) if isinstance(item, str) else None
                if ranked in candidates:
                    return ranked
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
            pass
    return candidates[0]


def tool_path(name):
    fleetwright = Path(os.environ.get("FLEETWRIGHT_DIR") or ROOT)
    core = fleetwright / "bin" / name
    if core.is_file() and os.access(core, os.X_OK):
        return str(core.resolve())
    if binary := shutil.which(name):
        return binary
    raise ValueError(f"{name} is unavailable; install Fleetwright or set FLEETWRIGHT_DIR")


def check_task_permissions(agent, mode):
    binary = tool_path("agent-task")
    result = subprocess.run([binary, "permissions", "--agent", agent, "--mode", mode],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
                            check=False)
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise ValueError(f"cannot use {mode} for {agent}: {detail[-1] if detail else 'permission preview failed'}")


def expect_lead(selected, expected):
    if expected is not None and selected != expected:
        raise ValueError("the development lead changed; refresh the current selection")


def edit_task_permission(args):
    current_lead, _ = lead()
    expect_lead(current_lead, args.expect_lead)
    selected = delegated_agent(current_lead, args.worker)
    if current_lead == "opencode" and selected is None:
        raise ValueError("choose a --worker for an OpenCode lead")
    if selected not in PEERS:
        raise ValueError("choose a supported development lead with agent-role set")
    if args.mode is not None:
        check_task_permissions(selected, args.mode)
    project = project_root(args.project) if args.project is not None else None
    path = task_permission_path(project)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        expect_lead(lead()[0], current_lead)
        current = local_task_permissions(path)
        changed = dict(current)
        if args.mode is None:
            changed.pop(selected, None)
        else:
            changed[selected] = args.mode
        if changed != current:
            atomic_write(path, json.dumps(changed, indent=2) + "\n", mode=0o600)
    mode, origin = task_permission(selected, project)
    print(f"{selected} task permissions: {mode or 'native'} ({origin})")


def job_args(args, forwarded):
    permission_mode = None
    if args.command == "task":
        current, _ = lead()
        expect_lead(current, args.expect_lead)
        if current is None:
            raise ValueError("choose a development lead with agent-role set before delegating by role")
        selected = delegated_agent(current, args.worker)
        if selected is None:
            raise ValueError("choose an eligible --worker for delegation from OpenCode")
        project = task_project(forwarded)
        routes = routing.effective(project)["settings"]
        reserves = routes.get("reserves", ())
        if args.worker is None and (selected in args.eligible or args.expect_worker in reserves) and not installed(selected):
            selected = next((worker for worker in reserves if worker in args.eligible and installed(worker)), selected)
        if args.expect_worker is not None and selected != args.expect_worker:
            raise ValueError(f"resolved worker changed from {args.expect_worker} to {selected}; confirm the destination again")
        if selected not in args.eligible or not installed(selected):
            raise ValueError(f"{selected} must be an installed, eligible task agent")
        tool, flag, initial = "agent-task", "--agent", ["start"]
        if selected_profile := routes["profiles"].get(selected) or task_setting("task_profiles", selected):
            initial.extend(("--profile", selected_profile))
        if "timeout" in routes:
            initial.extend(("--timeout", str(routes["timeout"])))
        permission_mode = args.permissions
        if permission_mode is None:
            permission_mode = task_permission(selected, project)[0]
        if permission_mode is not None and not permission_mode.strip():
            raise ValueError("the task permission preset must be nonempty")
    else:
        author = args.author
        if author == "opencode":
            if args.author_family is None:
                raise ValueError("identify the OpenCode author's actual model family with --author-family")
            author = args.author_family
        project = task_project(forwarded) or project_root(Path.cwd())
        selected = reviewer(author, args.eligible, routing.effective(project)["settings"].get("reviewers", ()))
        tool, flag, initial = "agent-review", "--reviewer", []

    delimiter = forwarded.index("--") if "--" in forwarded else len(forwarded)
    options = [value.split("=", 1)[0] for value in forwarded[:delimiter] if value.startswith("--")]
    if any(flag.startswith(option) for option in options):
        raise ValueError(f"use the role selector to choose {flag}")
    if args.command == "task" and any("--permissions".startswith(option) for option in options):
        raise ValueError("pass --permissions before -- when selecting a task through agent-role")
    selection = [flag, selected]
    if permission_mode is not None:
        selection.extend(("--permissions", permission_mode))
    return tool, selected, [*initial, *forwarded[:delimiter], *selection, *forwarded[delimiter:]], permission_mode


def permission_command(args):
    if args.command == "permissions" and args.agent is not None:
        selected = args.agent
    else:
        selected, _ = lead()
    if selected not in LAUNCHERS:
        raise ValueError("choose a supported development lead with agent-role set")
    if args.command == "session":
        expect_lead(selected, args.expect_lead)
        binary = tool_path("agent")
        argv = [binary, "--once", selected, "--permissions", args.permissions]
        if args.new:
            argv.append("--new")
        if args.prompt is not None:
            argv.append("--prompt=" + args.prompt)
    else:
        binary = tool_path("agent-task")
        argv = [binary, "permissions", "--agent", selected]
        if args.mode is not None:
            argv.extend(("--mode", args.mode))
        if args.session:
            argv.append("--session")
        if args.json:
            argv.append("--json")
    os.execv(binary, argv)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="show the effective development roles")
    show.add_argument("--json", action="store_true")
    show.add_argument("--project", help="show the task preset for this project instead of the current directory")
    show.add_argument("--worker", choices=PEERS, help="preview a delegated worker for an OpenCode lead")
    choose = commands.add_parser("set", help="choose the development lead for new work")
    choose.add_argument("agent", choices=LAUNCHERS)
    choose.add_argument("--dry-run", action="store_true", help="show the resulting roles")
    permission = commands.add_parser("permissions", help="show permission presets supported by the lead")
    permission.add_argument("--agent", choices=LAUNCHERS, help="preview a specific agent")
    permission.add_argument("--mode")
    permission.add_argument("--session", action="store_true")
    permission.add_argument("--json", action="store_true")
    session = commands.add_parser("session", help="open a lead session with a permission preset")
    session.add_argument("--permissions", required=True)
    session.add_argument("--expect-lead", choices=LAUNCHERS, help="refuse if the selected lead changed")
    session.add_argument("--prompt")
    session.add_argument("--new", action="store_true")
    defaults = commands.add_parser("task-permission", help="set or reset the lead's local task preset")
    defaults.add_argument("--expect-lead", choices=LAUNCHERS)
    defaults.add_argument("--project", help="apply the change to this project instead of all projects")
    defaults.add_argument("--worker", choices=PEERS, help="set the preset for a delegated worker of an OpenCode lead")
    setting = defaults.add_mutually_exclusive_group(required=True)
    setting.add_argument("--mode")
    setting.add_argument("--reset", action="store_true")
    commands.add_parser("tui", help="open the Fleetwright console")
    routes = commands.add_parser("routing", help="inspect and edit machine/project worker routing")
    routes.add_argument("--project", help="select a canonical project override")
    routes.add_argument("--profile", action="append", metavar="WORKER=PROFILE")
    routes.add_argument("--reserve", dest="reserves", choices=PEERS, action="append")
    routes.add_argument("--reviewer", dest="reviewers", choices=PEERS, action="append")
    routes.add_argument("--timeout", type=int, help="default task wall-clock limit in seconds")
    routes.add_argument("--clear", choices=sorted(routing.FIELDS), action="append")
    routes.add_argument("--reset", action="store_true", help="remove all overrides in the selected scope")
    routes.add_argument("--dry-run", action="store_true", help="preview the stored override without writing it")
    routes.add_argument("--json", action="store_true")
    for name in ("task", "review"):
        command = commands.add_parser(name, help=f"route a Fleetwright {name} through the active roles", allow_abbrev=False)
        command.add_argument("--eligible", action="append", required=True, choices=PEERS,
                             help="provider allowed to see this job; repeat for each allowed provider")
        command.add_argument("--dry-run", action="store_true", help="show the selected provider")
        if name == "review":
            command.add_argument("--author", choices=LAUNCHERS, required=True)
            command.add_argument("--author-family", choices=(*PEERS, "other"),
                                 help="actual model family of an OpenCode author")
        else:
            command.add_argument("--permissions", help="override the default task permission preset")
            command.add_argument("--expect-lead", choices=LAUNCHERS)
            command.add_argument("--expect-worker", choices=PEERS, help="fail if routing selects a different recipient")
            command.add_argument("--worker", choices=PEERS, help="explicit delegated worker for an OpenCode lead")

    argv = sys.argv[1:] if argv is None else argv
    delimiter = argv.index("--") if "--" in argv else len(argv)
    parsed, forwarded = argv[:delimiter], argv[delimiter + 1:]
    args = parser.parse_args(parsed)
    if args.command == "show":
        if forwarded:
            parser.error("show accepts role options only")
        selected, source = lead()
        render(role_status(selected, source, project_root(args.project or Path.cwd()), args.worker), args.json)
    elif args.command == "set":
        if forwarded:
            parser.error("set accepts a single agent")
        if not installed(args.agent):
            raise ValueError(f"{args.agent} is not installed")
        # Validate the resulting status before making the shared preference visible.
        selected = preference()
        resulting_roles = role_status(args.agent, str(selected or config_path()), None)
        if mode := resulting_roles["task_permissions"]:
            check_task_permissions(args.agent, mode)
        if not args.dry_run:
            if selected is None:
                agents.set_default(args.agent)
            else:
                atomic_write(selected, args.agent + "\n", mode=0o600)
        render(resulting_roles, False)
    elif args.command in {"permissions", "session"}:
        if forwarded:
            parser.error(f"{args.command} accepts role options only")
        permission_command(args)
    elif args.command == "task-permission":
        if forwarded:
            parser.error("task-permission accepts role options only")
        edit_task_permission(args)
    elif args.command == "routing":
        if forwarded:
            parser.error("routing accepts role options only")
        if args.reset and any(value is not None for value in (args.profile, args.reserves, args.reviewers,
                                                             args.timeout, args.clear)):
            parser.error("--reset cannot be combined with routing edits")
        project = project_root(args.project) if args.project is not None else None
        data = routing.update(project, args)
        print(json.dumps(data, ensure_ascii=False, indent=None if args.json else 2))
    elif args.command == "tui":
        if forwarded:
            parser.error("tui accepts role options only")
        try:
            from .role_tui import run
        except ModuleNotFoundError as error:
            if error.name not in {"curses", "_curses"}:
                raise
            raise ValueError("the terminal console requires Python with curses support") from None
        return run(Path(sys.argv[0]).resolve(), tool_path, home=home_root(), root=ROOT)
    else:
        if not forwarded:
            parser.error(f"{args.command} requires Fleetwright arguments after --")
        tool, selected, command, permission_mode = job_args(args, forwarded)
        if args.dry_run:
            if permission_mode is not None:
                check_task_permissions(selected, permission_mode)
            print(selected)
            return
        binary = tool_path(tool)
        os.execv(binary, [binary, *command])


def entrypoint(argv=None):
    try:
        return main(argv)
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"{Path(sys.argv[0]).name}: {error}", file=sys.stderr)
        return 1
