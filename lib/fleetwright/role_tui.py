"""Interactive controls for the existing Fleetwright Home and core commands."""

import curses
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from .role_tui_view import draw, draw_document, fit, palette, wrap, write_line
from .roles import project_root, task_permission

TABS = ("Roles", "Permissions", "Sessions", "Tasks", "Reviews", "Owner", "Knowledge", "System", "OpenCode",
        "Team", "Tools")
TAB_KEYS = "1234567890t"
HINTS = (
    "Enter set lead  g project routing  G machine routing",
    "Enter open  n new  w worker  d/x project preset  D/X machine preset",
    "Enter attach",
    "Enter details  d diff  n new task  h handoff  m merge  x clean up",
    "Enter diff  v review  g code context  G index result",
    "Enter details  b answer  a approve  e run",
    "/ search  a as of date  h history  b context pack  g code context  G index code  o open source",
    "Enter details",
    "l load  / filter  Enter save  n open  c connect  x reset",
    "n card  s/S start/retry  N start+notify  b bind  e review  v verdict  g/G base context/index  p note  m merge  x clean  l limits  ! ask owner",
    "n draft  g/G build/retry  f check  v release  a activate  x rollback  p report",
)
ENTER = ("\n", "\r", curses.KEY_ENTER)
PEERS = ("claude", "codex", "agy")
SNAPSHOT_REVIEWERS = {"claude", "agy"}
TASK_ID = re.compile(r"[0-9a-f]{12}")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
TMUX = ("tmux", "-L", "agents")
LOAD_ERRORS = (OSError, ValueError, TypeError, subprocess.SubprocessError)


@dataclass
class Row:
    label: str
    details: list[str]
    value: dict = field(default_factory=dict)

    @property
    def key(self):
        return self.value.get("kind"), self.value.get("id", self.label)


def run_command(argv, *, cwd=None, timeout=12, data=None):
    completed = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL if data is None else None, input=data,
                               capture_output=True, text=True, errors="replace", timeout=timeout, check=False)
    if completed.returncode:
        lines = (completed.stderr or completed.stdout).strip().splitlines()
        raise ValueError(lines[-1] if lines else f"{Path(argv[0]).name} exited with status {completed.returncode}")
    return completed.stdout


def json_command(argv, expected, *, timeout=12):
    payload = json.loads(run_command(argv, timeout=timeout))
    if not isinstance(payload, expected):
        raise TypeError(f"{Path(argv[0]).name} returned unexpected data")
    return payload


def json_rows(argv):
    rows = [json.loads(line) for line in run_command(argv).splitlines() if line.strip()]
    if any(not isinstance(row, dict) for row in rows):
        raise TypeError(f"{Path(argv[0]).name} returned unexpected rows")
    return rows


def details_for_task(task):
    return [
        f"Task {task['id']}  -  {task['status']}",
        f"Repository  {task.get('repo', '')}",
        f"Worktree    {task.get('worktree', '')}",
        f"Agent       {task.get('agent', '')}",
        f"Permission  {task.get('permissions') or 'native'}",
        f"Result      {task.get('commit') or 'pending'}",
        *[str(error) for error in task.get("errors", [])],
    ]


def task_rows(tasks, *, reviews):
    rows = []
    for task in sorted(tasks, key=lambda item: item.get("started") or 0, reverse=True):
        if not TASK_ID.fullmatch(str(task.get("id", ""))):
            continue
        if reviews and (not COMMIT.fullmatch(str(task.get("commit") or "")) or task["commit"] == task.get("base")
                        or task.get("status") not in {"succeeded", "merged"}):
            continue
        project = Path(task.get("repo") or ".").name
        label = f"{task['status']:<10} {task.get('agent', ''):<7} {project} / {task.get('title', task['id'])}"
        rows.append(Row(label, details_for_task(task), task))
    return rows


class Console:
    def __init__(self, window, role, tool_path, *, home, root):
        self.window = window
        self.colors = palette()
        self.role = str(role)
        self.role_command = (sys.executable, self.role)
        self.tool_path = tool_path
        self.home = home
        self.root = root
        self.brand = "Fleetwright Home" if home else "Fleetwright"
        self.installed_tools = {name: shutil.which(name) for name in ("agent-plan", "agent-ledger", "agent-budget")}
        self.station_search = shutil.which("station-search") if home else None
        self.installed_tools["fleet-search"] = self.station_search or shutil.which("fleet-search")
        self.tab = 0
        self.cursor = 0
        self.rows = []
        self.lead = {}
        self.query = ""
        self.archive_date = None
        self.archive_history = False
        self.models = []
        self.model_filter = ""
        self.permission_worker = None
        self.status = ""
        self.loaders = (self.roles, self.permissions, self.sessions, self.tasks, self.reviews,
                        self.owner, self.knowledge, self.system, self.opencode, self.team, self.tools)
        self.actions = (
            {**dict.fromkeys(ENTER, self.set_lead), "g": self.edit_routing, "G": self.edit_machine_routing},
            {**dict.fromkeys(ENTER, self.open_session), "n": self.new_session,
             "d": self.set_task_default, "x": self.reset_task_default,
             "D": self.set_machine_task_default, "X": self.reset_machine_task_default, "w": self.choose_permission_worker},
            dict.fromkeys(ENTER, self.attach_session),
            {**dict.fromkeys(ENTER, self.show_task), "d": self.diff, "n": self.start_task,
             "m": self.merge, "x": self.cleanup, "h": self.task_handoff},
            {**dict.fromkeys(ENTER, self.diff), "v": self.start_review,
             "g": self.review_code_context, "G": self.index_review_code},
            {**dict.fromkeys(ENTER, self.show_owner), "a": self.approve, "e": self.execute, "b": self.answer},
            {**dict.fromkeys(ENTER, self.show_result), "/": self.search, "o": self.open_source,
             "a": self.open_archive, "h": self.toggle_history, "b": self.context_pack,
             "g": self.code_context, "G": self.index_code},
            {**dict.fromkeys(ENTER, self.show_system)},
            {**dict.fromkeys(ENTER, self.save_model), "l": self.load_models, "/": self.filter_models,
             "n": self.launch_model, "c": self.connect_provider, "x": self.reset_model},
            {**dict.fromkeys(ENTER, self.show_team), "n": self.add_team, "b": self.bind_team, "v": self.review_team,
             "p": self.note_team, "s": self.start_team, "S": self.retry_team, "e": self.request_team_review,
             "g": self.team_code_context, "G": self.index_team_code,
             "m": self.merge_team, "x": self.cleanup_team, "l": self.edit_team_limits, "!": self.escalate_team,
             "N": self.start_team_with_notification},
            {**dict.fromkeys(ENTER, self.show_tool), "n": self.draft_tool, "a": self.activate_tool,
             "x": self.rollback_tool, "p": self.tool_report, "g": self.build_tool, "G": self.retry_tool,
             "f": self.verify_tool, "v": self.release_tool},
        )

    def core(self, name, *args):
        return [self.installed_tools.get(name) or self.tool_path(name), *args]

    def read_role(self, *args):
        return json_command([*self.role_command, "show", "--json", *args], dict)

    @property
    def chosen(self):
        return self.lead.get("lead")

    def refresh(self):
        prior = self.row
        try:
            self.lead = self.read_role()
        except LOAD_ERRORS as error:
            self.lead = {}
            self.status = str(error)
        try:
            self.rows = self.loaders[self.tab]()
        except LOAD_ERRORS as error:
            self.rows = []
            self.status = str(error)
        if prior is not None:
            self.cursor = next((index for index, row in enumerate(self.rows) if row.key == prior.key),
                               min(self.cursor, max(0, len(self.rows) - 1)))
        else:
            self.cursor = min(self.cursor, max(0, len(self.rows) - 1))

    @property
    def row(self):
        return self.rows[self.cursor] if self.rows else None

    def change_tab(self, index):
        self.tab = index % len(TABS)
        self.rows, self.cursor, self.status = [], 0, ""
        self.refresh()

    def roles(self):
        routing = self.lead.get("routing", {}).get("settings", {})
        return [
            Row(f"{'Active' if choice['agent'] == self.chosen else 'Ready' if choice['installed'] else 'Missing':<8} {choice['agent']}",
                [f"Development lead   {self.chosen or 'choose an agent'}",
                 f"Task profile       {self.lead.get('task_profile') or 'provider default'}",
                 ("Delegation         Select an eligible worker per task" if self.chosen == "opencode"
                  else f"Task permissions   {self.lead.get('task_permissions') or 'native'}"),
                 f"Review candidates  {', '.join(self.lead.get('reviewers', [])) or 'none'}",
                 f"Reserve workers    {', '.join(routing.get('reserves', [])) or 'none'}",
                 f"Review priority    {', '.join(routing.get('reviewers', [])) or 'cached budget'}",
                 f"Task time limit    {routing['timeout']} s" if "timeout" in routing else "Task time limit    adapter default",
                 f"Preference         {self.lead.get('source') or 'unavailable'}"],
                choice)
            for choice in self.lead.get("choices", [])
        ]

    def permissions(self):
        if not self.chosen:
            return []
        rows = {}
        for label, flags in (("session", ["--session"]), ("task", [])):
            if label == "task" and self.chosen == "opencode":
                continue
            data = json_command([*self.role_command, "permissions", "--agent", self.chosen, "--json", *flags], dict)
            for preset in data.get("permissions", []):
                rows.setdefault(preset["name"], {})[label] = preset
        default = self.lead.get("task_permissions") or "native"
        origin = self.lead.get("task_permission_source") or "Adapter default"
        result = []
        for name, modes in rows.items():
            detail = [f"Agent         {self.chosen}"]
            if self.chosen != "opencode":
                detail.extend((f"Task default  {default} ({origin})", f"Project       {self.lead.get('task_permission_project')}", ""))
            for label, mode in modes.items():
                detail.extend((f"{label.capitalize()}  /  {mode['startup']}",
                               " ".join(mode["flags"]) or "Adapter defaults", *mode.get("requires", []), ""))
            is_default = "task" in modes and name == default
            result.append(Row(f"{name:<12} {' / '.join(modes)}" + ("  [task default]" if is_default else ""),
                              detail, {"name": name, "agent": self.chosen, **modes}))
        if self.chosen == "opencode" and self.permission_worker:
            state = self.read_role("--worker", self.permission_worker)
            catalog = json_command([*self.role_command, "permissions", "--agent", self.permission_worker, "--json"], dict)
            default = state.get("task_permissions") or "native"
            for mode in catalog.get("permissions", []):
                name = mode["name"]
                result.append(Row(f"{name:<12} task / {self.permission_worker}" + ("  [task default]" if name == default else ""),
                                  [f"Worker        {self.permission_worker}", f"Task default  {default} ({state['task_permission_source']})",
                                   f"Project       {state['task_permission_project']}", "", mode["startup"],
                                   " ".join(mode["flags"]) or "Adapter defaults", *mode.get("requires", [])],
                                  {"name": name, "agent": self.permission_worker, "task": mode}))
        return result

    def choose_permission_worker(self):
        if self.chosen == "opencode":
            worker = self.prompt("Delegated worker (claude, codex, agy)", self.permission_worker or "")
            if worker in PEERS:
                self.permission_worker = worker
                self.refresh()

    def sessions(self):
        try:
            output = run_command([*TMUX, "list-sessions", "-F", "#{session_id}\t#{session_attached}\t#{session_name}"])
        except ValueError as error:
            if str(error).startswith(("no server running", "error connecting to")):
                return []
            raise
        rows = []
        for line in output.splitlines():
            session_id, _, state = line.partition("\t")
            clients, separator, name = state.partition("\t")
            if separator and re.fullmatch(r"\$[0-9]+", session_id):
                rows.append(Row(name, [f"Session   {name}", f"Clients   {clients}"], {"id": session_id}))
        return rows

    def tasks(self):
        return self.read_tasks(reviews=False)

    def reviews(self):
        return self.read_tasks(reviews=True)

    def read_tasks(self, *, reviews):
        return task_rows(json_rows(self.core("agent-task", "list")), reviews=reviews)

    def owner(self):
        rows = []
        try:
            asks = json_command(self.core("agent-ask", "list", "--open", "--json"), list)
            rows.extend(Row(f"Ask   {ask['id']}  {ask.get('question', '')}",
                            ["Owner question", str(ask.get("question", "")), "",
                             *(f"#{n}  {option}" for n, option in enumerate(ask.get("options", []), 1))],
                            {**ask, "kind": "ask"}) for ask in asks)
        except LOAD_ERRORS as error:
            rows.append(Row("Questions unavailable", [str(error)]))
        try:
            plans = json_rows(self.core("agent-plan", "list", "--open"))
            rows.extend(Row(f"Plan  {plan['id']}  {plan.get('status', ''):<9} {plan.get('title', '')}",
                            ["Command plan", f"State  {plan.get('status', '')}", "Enter shows the recorded plan."],
                            {**plan, "kind": "plan"}) for plan in plans)
        except LOAD_ERRORS as error:
            rows.append(Row("Plans unavailable", [str(error)]))
        return rows

    def knowledge(self):
        if self.archive_date:
            return self.decisions()
        if not self.query:
            return []
        data = json_command(self.core("fleet-search", "query", "--no-save", "--json", "-n", "25", " " + self.query),
                            dict, timeout=25)
        if data.get("reason"):
            self.status = f"Keyword search: {data['reason']}"
        return [
            Row(f"{item.get('title', '')} / {item.get('heading', '')}",
                [f"{item.get('path', '')}:{item.get('line', '')}", str(item.get("source", "")), "",
                 str(item.get("snippet", ""))], item)
            for item in data.get("results", [])
        ]

    def decisions(self):
        flags = ["--history"] if self.archive_history else []
        if self.station_search:
            state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "station/search"
            if (state / "index.sqlite").is_file():
                with (self.home / "fleetwright/config.station.toml").open("rb") as stream:
                    config = tomllib.load(stream)
                vault = Path(config["vault_path"]).expanduser()
                flags.extend(("--index-dir", str(state), "--vault", str(vault)))
        data = json_command([self.tool_path("fleet-search"), "decisions", "--at", self.archive_date, "--json", *flags],
                            dict, timeout=25)
        return [Row(f"{item['effective']}  {item['title']}",
                    [f"As of    {self.archive_date}", f"State    {'effective' if item['active'] else item['status']}",
                     f"Scope    {item['scope'] or 'vault'}", f"Source   {item['path']}",
                     f"Confirmed by   {item['confirmed_by'] or 'see note'}",
                     f"Replaced by    {', '.join(item['superseded_by']) or 'none'}"], item)
                for item in data.get("results", [])]

    def context_pack(self):
        provider = self.prompt("Context destination (codex, claude, agy, local)")
        if provider not in (*PEERS, "local"):
            return
        flags = ["--at", self.archive_date] if self.archive_date else []
        query = [] if self.archive_date or not self.query else ["--", " " + self.query]
        output = run_command([self.tool_path("fleet-search"), "context", "--provider", provider, *flags, *query], timeout=25)
        self.document(f"Context for {provider}", output)

    def code_context(self, repo=None, revision=None):
        symbol = self.prompt("Code symbol or qualified name")
        if not symbol:
            return
        if revision is None:
            revision = self.prompt("Git commit (full SHA, or leave empty for a clean checkout)")
            if revision is None:
                return
        provider = self.prompt("Context destination (codex, claude, agy, local)")
        if provider not in (*PEERS, "local"):
            return
        flags = ["--code-revision", revision] if revision else []
        output = run_command([self.tool_path("fleet-search"), "context", "--provider", provider,
                              "--code-only", "--code-repo", str(repo or Path.cwd()), *flags, "--", " " + symbol],
                             timeout=30)
        self.document(f"Code context for {provider}", output)

    def index_code(self, repo=None, revision=None):
        flags = ["--revision", revision] if revision else []
        stats = json_command([self.tool_path("fleet-search"), "graph", "index", "--repo",
                              str(repo or Path.cwd()), *flags], dict, timeout=90)
        self.status = f"Indexed {stats['symbols']} symbols at {stats['revision'][:12]}"

    def row_revision(self, field):
        revision = self.row.value.get(field) if self.row else None
        if not COMMIT.fullmatch(revision or ""):
            raise ValueError("select a task with a recorded Git commit")
        return revision

    def review_code_context(self):
        revision = self.row_revision("commit")
        self.code_context(self.row.value["repo"], revision)

    def index_review_code(self):
        revision = self.row_revision("commit")
        self.index_code(self.row.value["repo"], revision)

    def team_code_context(self):
        self.code_context(revision=self.row_revision("base"))

    def index_team_code(self):
        self.index_code(revision=self.row_revision("base"))

    def edit_routing(self, *, project=True):
        field = self.prompt("Routing setting (profile, reserve, reviewer, timeout, clear, reset)")
        if not field:
            return
        labels = {"profile": "Worker model/profile (WORKER=PROFILE)", "reserve": "Ordered reserve workers (space separated)",
                  "reviewer": "Ordered reviewers (space separated)", "timeout": "Default task limit in seconds",
                  "clear": "Clear setting (profiles, reserves, reviewers, timeout)"}
        if field == "reset":
            flags = ["--reset"]
        else:
            if field not in labels:
                raise ValueError("choose a listed routing setting")
            value = self.prompt(labels[field])
            if not value:
                return
            words = value.split() if field in {"reserve", "reviewer"} else [value]
            flags = [f"--{field}={word}" for word in words]
        scope = ["--project", str(Path.cwd())] if project else []
        command = [*self.role_command, "routing", *scope, *flags]
        self.document("Routing preview", run_command([*command, "--dry-run"]))
        if self.confirm(f"Apply {'project' if project else 'machine'} routing change?"):
            run_command(command)
            self.status = "Routing saved"
            self.refresh()

    def edit_machine_routing(self):
        self.edit_routing(project=False)

    def system(self):
        return [
            Row("Installation", ["Resolved config and installed command paths."], {"tool": "home", "args": ["--doctor"]}),
            Row("Budgets", ["Cached subscription and local model status."], {"tool": "agent-budget", "args": ["--cached"]}),
            Row("Ledger", ["Recent approvals, findings and usage totals."], {"tool": "agent-ledger", "args": ["summary"]}),
            Row("Search index", ["Current local index status."], {"tool": "fleet-search", "args": ["status", "--json"]}),
        ]

    def opencode(self):
        current = run_command(self.core("agent", "opencode-model", "show")).strip()
        rows = [Row("OpenCode default" if current else "Active    OpenCode default",
                    [f"Project override   {current or 'OpenCode default'}", "Use l to load the project catalog.",
                     "Use c to connect a provider in OpenCode."], {"model": None})]
        for model in dict.fromkeys([current, *self.models]):
            if model and self.model_filter.casefold() in model.casefold():
                prefix = "Active    " if model == current else ""
                rows.append(Row(prefix + model, [model, f"Project override   {current or 'OpenCode default'}"],
                                {"model": model, "id": model}))
        return rows

    def load_models(self):
        self.models = run_command(self.core("agent", "opencode-model", "list"), timeout=24).splitlines()
        self.status = f"{len(self.models)} models available for this project"
        self.refresh()

    def filter_models(self):
        text = self.prompt("Filter by provider or model", self.model_filter)
        if text is not None:
            self.model_filter = text
            self.refresh()

    def save_model(self):
        if not self.row:
            return
        if self.row.value["model"] is not None:
            self.status = run_command(self.core("agent", "opencode-model", "set", self.row.value["model"]),
                                      timeout=24).strip()
            self.refresh()
        else:
            self.reset_model()

    def reset_model(self):
        self.status = run_command(self.core("agent", "opencode-model", "reset")).strip()
        self.refresh()

    def launch_model(self):
        if self.row:
            model = self.row.value["model"]
            flags = ["--model", model] if model is not None else ["--native-model"]
            self.foreground(self.core("agent", "--once", "opencode", "--new", *flags), pause=False)

    def connect_provider(self):
        self.foreground(self.core("agent", "opencode-model", "connect"))
        self.models = []
        self.refresh()

    def team_command(self, *args):
        return self.core("agent-team", "--repo", str(Path.cwd()), *args)

    def team(self):
        data = json_command(self.team_command("list", "--json"), dict)
        return [Row(f"{item['status']:<18} {item['title']}",
                    [f"Card        {item['id']}", f"Worker      {item['worker']}", f"Reviewer    {item['reviewer']}",
                     f"Depends on  {', '.join(item['depends_on']) or 'none'}", f"Task        {item['task_id'] or 'unassigned'}",
                     f"Result      {item['commit'] or 'pending'}", f"Branch      {item['branch']}",
                     f"Notes       {len(item['notes'])}"], {**item, "repo": data['repo']}) for item in data['items']]

    def show_team(self):
        if self.row:
            item = self.row.value
            data = run_command(self.team_command("show", item["id"], "--json"))
            self.document(f"Team card {item['id']}", json.dumps(json.loads(data), ensure_ascii=False, indent=2))

    def edit_team_limits(self):
        self.document("Team limits and usage", run_command(self.team_command("limits", "--json")))
        limit = self.prompt("Limit to edit (parallel, starts, worker-seconds)")
        if limit not in {"parallel", "starts", "worker-seconds"}:
            return
        amount = self.prompt("Limit value (0 clears)")
        if amount is not None:
            self.document("Updated team limits", run_command(self.team_command("limits", f"--{limit}={amount}", "--json")))
            self.refresh()

    def escalate_team(self):
        if not self.row:
            return
        item = self.row.value
        question = self.prompt(f"Owner question for {item['id']}")
        if question and self.confirm("Send this question through the configured owner channel?"):
            self.foreground(self.team_command("escalate", item["id"], f"--question={question}", "--notify"))

    def team_update(self, *args):
        data = json_command(self.team_command(*args, "--json"), dict)
        self.status = f"Card {data['id']}  {data['status']}"
        self.refresh()

    def add_team(self):
        title = self.prompt("Team card title")
        if not title:
            return
        worker = self.prompt("Assigned worker (claude, codex, agy)")
        if worker not in PEERS:
            return
        reviewer = self.prompt("Independent reviewer (claude, codex, agy)")
        if reviewer not in PEERS or reviewer == worker:
            raise ValueError("choose a reviewer other than the worker")
        dependencies = self.prompt("Prerequisite card IDs (space separated, optional)")
        if dependencies is not None:
            flags = [part for item in dependencies.split() for part in ("--depends-on", item)]
            self.team_update("add", f"--title={title}", "--worker", worker, "--reviewer", reviewer, *flags)

    def bind_team(self):
        if self.row and (task := self.prompt("Link existing delegated task ID")):
            self.team_update("bind", self.row.value["id"], task)

    def start_team(self, *, retry=False, notify=False):
        if not self.row:
            return
        item = self.row.value
        brief = self.prompt("Team task brief file")
        prompt = f"Authorize {item['worker']} using the permission policy of {item['branch']}?"
        if notify:
            prompt = f"Authorize {item['worker']} and notify the configured owner channel on failure?"
        if not brief or not self.confirm(prompt):
            return
        self.foreground(self.team_command("start", item["id"], "--eligible", item["worker"],
                                          f"--brief={Path(brief).expanduser()}",
                                          *(["--notify-on-failure"] if notify else []),
                                          *(["--retry"] if retry else [])))

    def retry_team(self):
        self.start_team(retry=True)

    def start_team_with_notification(self):
        self.start_team(notify=True)

    def request_team_review(self):
        if not self.row:
            return
        item = self.row.value
        if not COMMIT.fullmatch(item.get("commit") or ""):
            raise ValueError("the team card needs a committed result")
        if item["reviewer"] not in SNAPSHOT_REVIEWERS:
            raise ValueError("this request needs a snapshot reviewer. Record a completed independent review with v")
        if self.confirm(f"Send patch {item['commit'][:12]} and project instructions to {item['reviewer']}?"):
            self.foreground([*self.role_command, "review", "--author", item["worker"], "--eligible", item["reviewer"], "--",
                             "--repo", item["repo"], "--commit", item["commit"], f"Review team card {item['id']}."])

    def review_team(self):
        if not self.row:
            return
        item = self.row.value
        if not item.get("commit"):
            raise ValueError("the team card needs a committed result")
        decision = self.prompt(f"Record {item['reviewer']}'s verdict on {item['commit'][:12]} (approve or changes-requested)")
        if decision is None:
            return
        if decision not in ("approve", "changes-requested"):
            raise ValueError("choose approve or changes-requested")
        note = self.prompt("Review summary (optional)")
        if note is not None:
            self.team_update("review", item["id"], "--reviewer", item["reviewer"], "--commit", item["commit"],
                             "--verdict", decision, f"--note={note}")

    def note_team(self):
        if self.row and (note := self.prompt("Lead note for the team")):
            self.team_update("note", self.row.value["id"], "--author", "lead", f"--text={note}")

    def merge_team(self):
        self.finish_team("merge", "approved", "Merge approved result for")

    def cleanup_team(self):
        self.finish_team("cleanup", "merged", "Remove the clean worktree for")

    def finish_team(self, action, required, label):
        if not self.row:
            return
        item = self.row.value
        if item["status"] != required:
            raise ValueError(f"select a team card in state {required}")
        if self.confirm(f"{label} {item['id']}?"):
            self.foreground(self.team_command(action, item["id"], "--yes"))

    def tools(self):
        items = json_command(self.core("agent-tool", "list", "--json"), list)
        return [Row(f"{item['status']:<11} {item['title']}",
                    [f"Tool      {item['id']}", f"Kind      {item['kind']}", f"Version   {item['version']}",
                     f"Scope     {item['scope']}", f"Required  {', '.join(item['permissions']) or 'none'}", "",
                     item["description"], f"Commit    {item.get('commit') or 'unselected'}"], item) for item in items]

    def show_tool(self):
        if self.row:
            data = json_command(self.core("agent-tool", "show", self.row.value["id"], "--json"), dict)
            self.document(self.row.value["title"], json.dumps(data, ensure_ascii=False, indent=2))

    def draft_tool(self):
        ident = self.prompt("Tool ID")
        if not ident:
            return
        kind = self.prompt("Tool kind (skill or cli)")
        if kind not in ("skill", "cli"):
            return
        title = self.prompt("Tool title", ident)
        if title:
            brief = self.prompt("Optional authoring brief file")
            if brief is None:
                return
            extra = [f"--brief={Path(brief).expanduser()}"] if brief else []
            self.status = run_command(self.core("agent-tool", "draft", ident, "--kind", kind, f"--title={title}", *extra)).strip()
            self.refresh()

    def activate_tool(self):
        if self.row and self.row.value["kind"] != "builtin":
            tool = self.row.value["id"]
            commit = self.prompt(f"Reviewed commit for {tool}")
            if commit and self.confirm(f"Select {tool} from reviewed commit {commit[:12]} for this project?"):
                self.status = run_command(self.core("agent-tool", "activate", tool, "--commit", commit)).strip()
                self.refresh()

    def build_tool(self, *, retry=False):
        if not self.row or self.row.value["kind"] not in ("skill", "cli"):
            return
        tool = self.row.value["id"]
        worker = self.prompt("Tool worker (claude, codex, agy)")
        if worker not in PEERS:
            return
        reviewer = self.prompt("Independent reviewer (claude, codex, agy)")
        if reviewer not in PEERS or reviewer == worker:
            return
        permissions = task_permission(worker, project_root(Path.cwd()))[0] or "native"
        if self.confirm(f"Authorize {worker} to build {tool} from the committed draft with {permissions} permissions?"):
            self.foreground(self.core("agent-tool", "build", tool, "--worker", worker, "--eligible", worker,
                                      "--reviewer", reviewer, "--permissions", permissions, *(["--retry"] if retry else [])))

    def retry_tool(self):
        self.build_tool(retry=True)

    def verify_tool(self):
        if self.row and self.row.value["kind"] in ("skill", "cli"):
            tool = self.row.value["id"]
            commit = self.prompt(f"Exact commit to check for {tool}", self.row.value.get("commit") or "")
            if commit:
                self.foreground(self.core("agent-tool", "check", tool, "--commit", commit))

    def release_tool(self):
        if self.row and self.row.value["kind"] in ("skill", "cli"):
            tool = self.row.value["id"]
            card = self.prompt(f"Reviewed and merged team card for {tool}")
            if card and self.confirm(f"Select {tool} from the verified result of {card}?"):
                self.status = run_command(self.core("agent-tool", "release", tool, "--card", card)).strip()
                self.refresh()

    def rollback_tool(self):
        if self.row and self.row.value["kind"] != "builtin":
            tool = self.row.value["id"]
            if self.confirm(f"Roll back the selected version of {tool}?"):
                self.status = run_command(self.core("agent-tool", "rollback", tool)).strip()
                self.refresh()

    def tool_report(self):
        self.document("Installation report", run_command(self.core("agent-tool", "report")))

    def set_lead(self):
        row = self.row
        if row and row.value["installed"] and row.value["agent"] != self.chosen:
            run_command([*self.role_command, "set", row.value["agent"]])
            self.status = f"Development lead set to {row.value['agent']}"
            self.refresh()

    def open_session(self, *, new=False):
        if self.row and "session" in self.row.value:
            mode = self.row.value
            self.foreground([*self.role_command, "session", "--expect-lead", mode["agent"], "--permissions", mode["name"],
                             *(["--new"] if new else [])], pause=False)

    def new_session(self):
        self.open_session(new=True)

    def attach_session(self):
        if self.row:
            socket = run_command([*TMUX, "display-message", "-p", "#{socket_path}"]).strip()
            session_id = self.row.value["id"]
            inside = os.environ.get("TMUX", "").split(",", 1)[0] == socket
            env = dict(os.environ)
            if not inside:
                env.pop("TMUX", None)
                env.pop("TMUX_PANE", None)
            self.foreground([*TMUX, "switch-client" if inside else "attach-session", "-t", session_id],
                            pause=False, env=env)

    def set_task_default(self, *, scoped=True):
        if self.row and "task" in self.row.value:
            mode = self.row.value
            scope = ["--project", str(Path.cwd())] if scoped else []
            worker = ["--worker", mode["agent"]] if self.chosen == "opencode" else []
            self.status = run_command([*self.role_command, "task-permission", "--expect-lead", self.chosen, "--mode",
                                       mode["name"], *scope, *worker]).strip()
            self.refresh()

    def set_machine_task_default(self):
        self.set_task_default(scoped=False)

    def reset_task_default(self, *, scoped=True):
        if self.chosen in PEERS or (self.chosen == "opencode" and self.permission_worker):
            scope = ["--project", str(Path.cwd())] if scoped else []
            worker = ["--worker", self.permission_worker] if self.chosen == "opencode" else []
            self.status = run_command([*self.role_command, "task-permission", "--expect-lead", self.chosen, "--reset",
                                       *scope, *worker]).strip()
            self.refresh()

    def reset_machine_task_default(self):
        self.reset_task_default(scoped=False)

    def show_task(self):
        if self.row:
            self.document("Task record", run_command(self.core("agent-task", "show", self.row.value["id"])))

    def task_handoff(self):
        if self.row:
            self.document("Task handoff", run_command(self.core("agent-task", "handoff", self.row.value["id"])))

    def diff(self):
        if self.row:
            task_id = self.row.value["id"]
            self.document(f"Task diff  {task_id}", run_command(self.core("agent-task", "diff", task_id)))

    def start_task(self):
        selected = self.read_role()
        lead = selected.get("lead")
        if lead == "opencode":
            choices = [item["agent"] for item in selected["choices"] if item["installed"] and item["agent"] in PEERS]
            if not choices:
                raise ValueError("install a delegated task worker")
            agent = self.prompt(f"Eligible delegated worker ({', '.join(choices)})")
            if agent is None:
                return
            if agent not in choices:
                raise ValueError("choose an installed worker allowed to receive the task")
            worker = ["--worker", agent]
        elif lead in PEERS:
            agent = lead
            worker = []
        else:
            raise ValueError("choose a development lead in Roles")
        repo = self.prompt("Repository", str(Path.cwd()))
        if not repo:
            return
        brief = self.prompt("Brief file")
        if not brief:
            return
        title = self.prompt("Task title", Path(brief).stem)
        if title is None:
            return
        effective = self.read_role("--project", str(Path(repo).expanduser()), *worker)
        if effective["lead"] != lead:
            raise ValueError("the development lead changed; refresh the current selection")
        installed_agents = {item["agent"] for item in effective["choices"] if item["installed"]}
        if lead in PEERS and agent not in installed_agents:
            reserves = effective.get("routing", {}).get("settings", {}).get("reserves", [])
            agent = next((candidate for candidate in reserves if candidate in installed_agents), None)
            if agent is None:
                raise ValueError("the lead is unavailable and there is no installed reserve for this project")
        mode = task_permission(agent, project_root(repo))[0] or "native"
        prompt = (f"Run {agent} on the brief and checkout with isolated permissions?" if mode == "isolated"
                  else f"Send brief and checkout to {agent} with {mode} permissions?")
        if not self.confirm(prompt):
            return
        self.foreground([*self.role_command, "task", "--eligible", agent, "--expect-lead", lead, *worker,
                         "--expect-worker", agent, "--permissions", mode, "--",
                         f"--repo={Path(repo).expanduser()}", f"--brief={Path(brief).expanduser()}",
                         *([f"--title={title}"] if title else [])])

    def selected_task(self):
        return json_command(self.core("agent-task", "show", self.row.value["id"]), dict) if self.row else None

    def merge(self):
        task = self.selected_task()
        if task is None:
            return
        if task["status"] != "succeeded" or task.get("permissions") == "plan":
            raise ValueError("select a successful implementation task")
        if self.confirm(f"Merge {task['id']} into {task['branch']} in the original repository?"):
            self.status = run_command(self.core("agent-task", "merge", task["id"]), cwd=task["repo"], timeout=130).strip()
            self.refresh()

    def cleanup(self):
        task = self.selected_task()
        if task is None:
            return
        if task["status"] != "merged":
            raise ValueError("select a merged task for cleanup")
        if not self.confirm(f"Remove worktree and branch for merged task {task['id']}?"):
            return
        self.status = run_command(self.core("agent-task", "discard", task["id"], "--yes", "--merged-only"),
                                  timeout=130).strip()
        self.refresh()

    def start_review(self):
        task = self.selected_task()
        if task is None:
            return
        commit = task.get("commit") or ""
        if task.get("status") not in {"succeeded", "merged"} or not COMMIT.fullmatch(commit) or commit == task.get("base"):
            raise ValueError("the task has no completed change to review")
        available = [choice["agent"] for choice in self.read_role()["choices"]
                     if choice["installed"] and choice["agent"] in SNAPSHOT_REVIEWERS
                     and choice["agent"] != task["agent"]]
        if not available:
            raise ValueError("no independent snapshot reviewer is installed")
        reviewer = self.prompt(f"Snapshot reviewer ({', '.join(available)})", available[0])
        if reviewer is None:
            return
        if reviewer not in available:
            raise ValueError("choose an installed reviewer other than the author")
        if self.confirm(f"Send patch {commit[:12]} and repository instructions from {Path(task['repo']).name} to {reviewer}?"):
            self.foreground([*self.role_command, "review", "--author", task["agent"], "--eligible", reviewer, "--",
                             "--repo", task["repo"], "--commit", commit, f"Review task {task['id']}."])

    def show_owner(self):
        if not self.row or not self.row.value:
            return
        item = self.row.value
        tool = "agent-plan" if item["kind"] == "plan" else "agent-ask"
        self.document(f"{item['kind'].capitalize()} {item['id']}", run_command(self.core(tool, "show", item["id"])))

    def approve(self):
        if not self.row or self.row.value.get("kind") != "plan":
            return
        item = self.row.value
        if item.get("status") != "proposed":
            raise ValueError("select a proposed plan")
        usage = run_command(self.core("agent-plan", "approve", "--help")).partition("\n\n")[0]
        native_confirmation = re.search(r"\[--code\s", usage) is not None
        hint = " (blank for terminal confirmation)" if native_confirmation else " required"
        code = self.prompt(f"Approve {item['id']}. Owner code{hint}", masked=True)
        if code is None:
            return
        command = self.core("agent-plan", "approve", item["id"], "--channel", "terminal")
        if code:
            self.status = run_command([*command, "--code", "-"], data=code + "\n", timeout=30).strip()
            self.refresh()
        elif native_confirmation:
            self.foreground(command)
        else:
            raise ValueError("the installed plan command requires an owner code")

    def answer(self):
        if not self.row or self.row.value.get("kind") != "ask":
            return
        item = self.row.value
        options = item.get("options", [])
        value = self.prompt("Answer text or #option number" if item.get("free_text") else "Answer by #option number")
        if not value:
            return
        if re.fullmatch(r"#[0-9]+", value):
            number = int(value[1:])
            if not 1 <= number <= len(options):
                raise ValueError("choose an option shown in the question")
            selection, body = ["--option", str(number)], ""
        elif item.get("free_text"):
            selection, body = ["--text", "-"], value
        else:
            raise ValueError("this question accepts numbered options")
        token = self.prompt(f"Submit answer for {item['id']}. Owner token", masked=True)
        if token:
            self.status = run_command(self.core("agent-ask", "answer", item["id"], "--channel", "terminal",
                                                "--token", "-", *selection), data=token + "\n" + body).strip()
            self.refresh()

    def execute(self):
        if self.row and self.row.value.get("kind") == "plan":
            item = self.row.value
            if item.get("status") != "approved":
                raise ValueError("select an approved command plan")
            if self.confirm(f"Run approved plan {item['id']}?"):
                self.foreground(self.core("agent-plan", "run", item["id"]))

    def search(self):
        query = self.prompt("Search indexed knowledge", self.query)
        if query is not None:
            self.query, self.cursor, self.rows = query, 0, []
            self.archive_date = None
            self.refresh()

    def open_archive(self):
        value = self.prompt("Decisions effective on date (YYYY-MM-DD)", self.archive_date or date.today().isoformat())
        if value:
            self.archive_date = date.fromisoformat(value).isoformat()
            self.cursor, self.rows = 0, []
            self.refresh()

    def toggle_history(self):
        if self.archive_date:
            self.archive_history = not self.archive_history
            self.refresh()

    def show_result(self):
        if self.row:
            self.document(self.row.value.get("title", "Knowledge result"), "\n".join(self.row.details))

    def open_source(self):
        if not self.row or not self.row.value.get("path"):
            return
        path = Path(self.row.value["path"]).resolve(strict=True)
        if not path.is_file():
            raise ValueError("the indexed source is no longer a file")
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        self.foreground([opener, str(path)], pause=False)

    def show_system(self):
        if not self.row:
            return
        item = self.row.value
        if item["tool"] == "home":
            entry = (self.home / "bootstrap.sh") if self.home else (self.root / "install.sh")
            cmd = [str(entry), *item["args"]]
        else:
            cmd = self.core(item["tool"], *item["args"])
        self.document(self.row.label, run_command(cmd))

    def foreground(self, argv, *, pause=True, env=None):
        curses.def_prog_mode()
        curses.endwin()
        try:
            result = subprocess.run(argv, env=env, check=False)
            self.status = f"Command exited with status {result.returncode}" if result.returncode else "Command finished"
            if pause or result.returncode:
                input(f"\nPress Enter to return to {self.brand}. ")
        except EOFError:
            pass
        except KeyboardInterrupt:
            self.status = "Command interrupted"
        finally:
            curses.reset_prog_mode()
            self.window.refresh()
        self.refresh()

    def prompt(self, label, initial="", *, masked=False):
        value = initial
        try:
            while True:
                self.window.erase()
                height, width = self.window.getmaxyx()
                labels = wrap(label, width - 4)
                for line, text in enumerate(labels[:max(0, height - 4)], 1):
                    write_line(self.window, line, 2, text, width - 4, self.colors["accent"])
                shown = "*" * len(value) if masked else value
                shown = fit(shown[-max(1, width - 7):], width - 6)
                write_line(self.window, height - 3, 2, f"> {shown}_", width - 4)
                write_line(self.window, height - 1, 2, "Enter submit   Esc cancel   Ctrl+U clear", width - 4,
                           self.colors["muted"])
                self.window.refresh()
                key = self.window.get_wch()
                if key in ENTER and height >= 6 and labels and len(labels) <= height - 4:
                    return value.strip()
                if key == "\x1b":
                    return None
                if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    value = value[:-1]
                elif key == "\x15":
                    value = ""
                elif isinstance(key, str) and key.isprintable():
                    value += key
        except KeyboardInterrupt:
            return None

    def confirm(self, label):
        return (self.prompt(label + "  [y/N]") or "").lower() == "y"

    def document(self, heading, content):
        lines = content.splitlines() or ["No output"]
        offset = 0
        column = 0
        while True:
            height, _ = self.window.getmaxyx()
            span = max(1, height - 4)
            offset = min(offset, max(0, len(lines) - span))
            draw_document(self.window, self.colors, heading, lines, offset,
                          f"↑↓ lines  ←→ columns ({column})  PgUp/PgDn  Esc back", column=column)
            key = self.window.get_wch()
            if key in ("q", "\x1b"):
                return
            if key in (curses.KEY_DOWN, "j", curses.KEY_NPAGE):
                offset += span if key == curses.KEY_NPAGE else 1
            if key in (curses.KEY_UP, "k", curses.KEY_PPAGE):
                offset = max(0, offset - (span if key == curses.KEY_PPAGE else 1))
            if key == curses.KEY_RIGHT:
                column += 12
            if key == curses.KEY_LEFT:
                column = max(0, column - 12)

    def draw(self):
        title = TABS[self.tab]
        if title == "Knowledge":
            if self.archive_date:
                title = f"{'History' if self.archive_history else 'Decisions'} / {self.archive_date}"
            elif self.query:
                title = f"Knowledge / {self.query}"
        empty = ["Press / to search indexed knowledge."] if title == "Knowledge" else ["No items to display."]
        draw(self.window, self.colors, brand=self.brand, tabs=TABS, shortcuts=TAB_KEYS, active=self.tab,
             context=f"Lead  {self.chosen or 'unset'}    /    {Path.cwd().name}", title=title,
             rows=[item.label for item in self.rows], selected=self.cursor if self.rows else -1,
             details=self.row.details if self.row else empty, status=self.status,
             footer=f"? help   {HINTS[self.tab]}")

    def loop(self):
        self.window.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.refresh()
        while True:
            self.draw()
            key = self.window.get_wch()
            try:
                if key in ("q", "\x1b"):
                    return 0
                if key in ("\t", curses.KEY_RIGHT):
                    self.change_tab(self.tab + 1)
                elif key in (curses.KEY_BTAB, curses.KEY_LEFT):
                    self.change_tab(self.tab - 1)
                elif isinstance(key, str) and key in TAB_KEYS:
                    self.change_tab(TAB_KEYS.index(key))
                elif key in (curses.KEY_DOWN, "j"):
                    self.cursor = min(self.cursor + 1, max(0, len(self.rows) - 1))
                elif key in (curses.KEY_UP, "k"):
                    self.cursor = max(0, self.cursor - 1)
                elif key == "r":
                    self.status = ""
                    self.refresh()
                elif key == "?":
                    self.document("Fleetwright shortcuts", "\n".join([
                        "Tab / Shift+Tab  change page   Up/Down  select   r refresh   q quit", "",
                        *(f"{shortcut}  {tab:<12}  {hints}" for shortcut, tab, hints in zip(TAB_KEYS, TABS, HINTS, strict=True)),
                    ]))
                elif action := self.actions[self.tab].get(key):
                    self.status = ""
                    action()
            except LOAD_ERRORS as error:
                self.status = str(error)


def run(role, tool_path, *, home=None, root):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("the Fleetwright console requires an interactive terminal")
    try:
        return curses.wrapper(lambda window: Console(window, role, tool_path, home=home, root=root).loop())
    except KeyboardInterrupt:
        return 130
    except curses.error as error:
        raise ValueError(f"terminal interface unavailable: {error}") from error
