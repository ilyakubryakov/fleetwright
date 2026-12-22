"""Coordinate a project board over delegated tasks and exact-commit reviews."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import routing, task
from .config import config_path, state_dir
from .files import write_json
from .permissions import resolve
from .roles import task_permission, task_setting

AGENTS = ("claude", "codex", "agy")
IMPLEMENTATION_MODES = ("native", "workspace", "isolated")
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
RETRYABLE = {"failed", "discarded", "no-change", "changes-requested", "invalid-result"}
ESCALATABLE = RETRYABLE | {"blocked", "merged-unreviewed", "starting"}
LIMITS = ("parallel", "starts", "worker_seconds")
BOARD_VERSION = 2


def project(path):
    checkout = Path(task.line(path, "rev-parse", "--show-toplevel"))
    repo = next(task.worktrees(checkout))[0].resolve()
    if os.environ.get("FLEETWRIGHT_TASK_TEST") == "1":
        fixture = config_path().parent
        metadata = Path(task.line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        if not (repo.is_relative_to(fixture) and metadata.is_relative_to(fixture)):
            raise ValueError("team repository and Git metadata must stay under the test config directory")
    return repo


def board_path(repo):
    key = hashlib.sha256(os.fsencode(repo)).hexdigest()
    return state_dir() / "teams" / f"{key}.json"


def load_board(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": BOARD_VERSION, "items": [], "limits": dict.fromkeys(LIMITS, 0)}
    if not isinstance(value, dict) or value.get("version") not in {1, BOARD_VERSION} or not isinstance(value.get("items"), list):
        raise ValueError("unsupported team board format")
    limits = value.get("limits", {})
    if not isinstance(limits, dict) or any(
        name not in LIMITS or type(count) is not int or count < 0 for name, count in limits.items()
    ):
        raise ValueError("invalid team board limits")
    return {**value, "version": BOARD_VERSION, "limits": {**dict.fromkeys(LIMITS, 0), **limits}}


@contextmanager
def locked(path, *, wait=True):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield lock.fileno()


@contextmanager
def edit_board(path):
    with locked(path.with_suffix(".lock")):
        board = load_board(path)
        yield board
        write_json(path, board, indent=2, newline=True, fsync=True, fsync_parent=True)


def clean(text, label, limit):
    value = " ".join(text.split())
    if not value or len(value) > limit or any(not char.isprintable() for char in value):
        raise ValueError(f"{label} must contain 1 to {limit} printable characters")
    return value


def find(items, ident):
    item = next((row for row in items if row["id"] == ident), None)
    if item is None:
        raise ValueError(f"unknown board item {ident}")
    return item


def ancestor(repo, commit, target):
    return task.git(repo, "merge-base", "--is-ancestor", commit, target, check=False).returncode == 0


def valid_ref(repo, record):
    ref = "refs/heads/" + record["task_branch"]
    result = task.git(repo, "rev-parse", "--verify", "--end-of-options", ref, check=False)
    return result.returncode == 0 and result.stdout.decode("ascii", errors="replace").strip() == record["commit"]


def matches(repo, item, record):
    return (record.get("agent") == item["worker"] and record.get("branch") == item["branch"]
            and record.get("permissions") != "plan" and record.get("main_checkout") == str(repo))


def result_status(repo, record, review):
    status = record["status"]
    if status in {"running", "failed"}:
        return status
    commit = record.get("commit")
    if status in {"succeeded", "merged", "discarded"} and commit and commit == record["base"]:
        return "no-change"
    if status == "discarded" and (record.get("exit_code") != 0 or record.get("errors")):
        return "discarded"
    if not commit or not SHA.fullmatch(commit):
        return "discarded" if status == "discarded" else "invalid-result"
    if status in {"merged", "discarded"}:
        if not ancestor(repo, commit, "refs/heads/" + record["branch"]):
            return "discarded" if status == "discarded" else "invalid-result"
        return "merged" if review and review["verdict"] == "approve" else "merged-unreviewed"
    if status != "succeeded" or not valid_ref(repo, record):
        return "invalid-result"
    if review is None:
        return "awaiting-review"
    return "approved" if review["verdict"] == "approve" else "changes-requested"


def view(repo, items):
    visible = {}
    for item in items:
        ready = all(visible[dep]["status"] == "merged" for dep in item["depends_on"])
        current = {**item, "task_id": None, "base": None, "commit": None, "review": None,
                   "status": "ready" if ready else "blocked"}
        if item["attempts"]:
            task_id = item["attempts"][-1]
            current.update(task_id=task_id, status="invalid-result")
            reservation = item.get("reservation")
            if reservation and reservation["id"] == task_id:
                current["base"] = reservation["base"]
            directory = task.directory(task_id)
            try:
                record = task.load(directory)
            except ValueError:
                record = None
            if record is None and reservation and reservation["id"] == task_id and not directory.exists():
                current["status"] = "starting" if ready else "blocked"
            if record is not None and matches(repo, item, record):
                revision = record.get("commit")
                review = next((event for event in reversed(item["reviews"])
                               if event["task_id"] == task_id and event["commit"] == revision
                               and event["base"] == record["base"]), None)
                current.update(base=record["base"], commit=revision, review=review,
                               status=result_status(repo, record, review))
                if not ready and current["status"] in {"approved", "awaiting-review"}:
                    current["status"] = "blocked"
        visible[item["id"]] = current
    return visible


def launch_lock(path, ident):
    return path.with_suffix(f".{ident}.launch")


def launch_in_progress(path, ident):
    try:
        fd = os.open(launch_lock(path, ident), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def board_usage(path, board, visible, skip=None):
    active = [row for row in visible.values() if row["id"] != skip and (
        row["status"] == "running" or ("reservation" in row and launch_in_progress(path, row["id"]))
    )]
    allocation = [reservation for item in board["items"] for reservation in item.get("allocations", ())]
    caps = [row.get("reservation", {}).get("parallel", 0) for row in active]
    return {"active": len(active), "starts_reserved": len(allocation),
            "worker_seconds_reserved": sum(reservation["timeout"] for reservation in allocation),
            "effective_parallel": min((cap for cap in [board["limits"]["parallel"], *caps] if cap), default=0)}


def require_slot(usage, requested=0):
    limit = min((cap for cap in (requested, usage["effective_parallel"]) if cap), default=0)
    if limit and usage["active"] >= limit:
        raise ValueError(f"parallel limit {limit} reached ({usage['active']} active team launches)")


def reserve_budget(board, item, reservation, usage):
    limits = board["limits"]
    if limits["starts"] and usage["starts_reserved"] >= limits["starts"]:
        raise ValueError("project team start budget exhausted")
    if limits["worker_seconds"] and usage["worker_seconds_reserved"] + reservation["timeout"] > limits["worker_seconds"]:
        remaining = max(0, limits["worker_seconds"] - usage["worker_seconds_reserved"])
        raise ValueError(f"project team worker budget has {remaining} seconds left; choose a smaller --timeout")
    item.setdefault("allocations", []).append(reservation.copy())


def add(args, items, branch):
    if args.worker == args.reviewer:
        raise ValueError("the reviewer must differ from the worker")
    deps = list(dict.fromkeys(args.depends_on))
    if any(find(items, dep)["branch"] != branch for dep in deps):
        raise ValueError("dependencies must target the same branch")
    item = {"id": secrets.token_hex(6), "title": clean(args.title, "title", 160), "branch": branch,
            "worker": args.worker, "reviewer": args.reviewer, "depends_on": deps,
            "attempts": [], "reviews": [], "notes": [], "created": time.time()}
    items.append(item)
    return item


def bind(args, repo, path, board, item, visible):
    old = visible[item["id"]]
    if old["task_id"] == args.task_id:
        return
    if launch_in_progress(path, item["id"]):
        raise ValueError("this item already has an active launch")
    if old["status"] not in RETRYABLE | {"ready"}:
        raise ValueError("this item is blocked or already has an active result")
    if any(args.task_id in other["attempts"] for other in board["items"]):
        raise ValueError("task already belongs to a board item")
    record = task.load(task.directory(args.task_id))
    if not matches(repo, item, record):
        raise ValueError("task repository, target branch, or worker differs, or task is plan-only")
    if record["status"] == "discarded":
        raise ValueError("cannot bind a discarded task")
    if record["status"] == "running":
        require_slot(board_usage(path, board, visible))
    for dep in item["depends_on"]:
        prerequisite = visible[dep]
        if prerequisite["status"] != "merged" or not ancestor(repo, prerequisite["commit"], record["base"]):
            raise ValueError("task base must contain all reviewed and merged dependencies")
    item["attempts"].append(args.task_id)
    item.pop("reservation", None)


def review(args, item, current):
    if args.reviewer != item["reviewer"]:
        raise ValueError("use the assigned independent reviewer")
    if current["status"] not in {"awaiting-review", "changes-requested", "approved", "merged-unreviewed"}:
        raise ValueError("the item has no valid result to review")
    if args.commit != current["commit"]:
        raise ValueError("review must name the exact current commit")
    record = task.load(task.directory(current["task_id"]))
    if record["commit"] != args.commit:
        raise ValueError("task result changed while recording the review")
    item["reviews"].append({"task_id": current["task_id"], "base": record["base"], "commit": args.commit,
                           "reviewer": args.reviewer, "verdict": args.verdict, "at": time.time(),
                           "note": clean(args.note, "review note", 1000) if args.note else ""})


def merge_or_clean(args, current, repo):
    task_id = current["task_id"]
    binary = Path(__file__).resolve().parents[2] / "bin/agent-task"
    if args.action == "merge" and current["status"] == "approved":
        target = "refs/heads/" + current["branch"]
        checkout = next((folder for folder, ref in task.worktrees(repo) if ref == target), None)
        if checkout is None:
            raise ValueError(f"check out {current['branch']} before merging")
        command = ["merge", task_id, "--expect-commit", current["commit"]]
    elif args.action == "cleanup" and current["status"] == "merged":
        checkout = repo
        command = ["discard", task_id, "--merged-only", "--yes"]
    else:
        raise ValueError(f"cannot {args.action} an item in state {current['status']}")
    result = subprocess.run([sys.executable, str(binary), *command], cwd=checkout, capture_output=True,
                            text=True, timeout=360, check=False)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).strip() or "agent-task failed")


def prepare_launch(args, repo, path, board):
    items = board["items"]
    item = find(items, args.id)
    if args.eligible != item["worker"]:
        raise ValueError("the assigned worker must be explicitly eligible to receive the task")
    visible = view(repo, items)
    current = visible[args.id]
    status = current["status"]
    if status == "blocked":
        raise ValueError("finish the card's reviewed dependencies before starting a task")
    retry = args.retry and status in RETRYABLE | {"starting"}
    if status not in {"ready", "starting"} and not retry:
        return None
    target = "refs/heads/" + item["branch"]
    checkout = next((folder for folder, ref in task.worktrees(repo) if ref == target), None)
    if checkout is None:
        raise ValueError(f"check out {item['branch']} before starting this card")
    reuse = status == "starting" and not retry
    reservation = item["reservation"] if reuse else None
    expected = args.expect_base
    if expected is not None and reuse and reservation["base"] != expected:
        raise ValueError("the reserved attempt does not match the expected base commit; use --retry")
    if not reuse or expected is not None:
        base = task.line(checkout, "rev-parse", "--verify", "HEAD")
        if expected is not None and base != expected:
            raise ValueError("the target checkout does not match the expected base commit")
    worker = item["worker"]
    permissions = args.permissions or task_permission(worker, checkout)[0] or "native"
    if permissions not in IMPLEMENTATION_MODES:
        raise ValueError(f"{permissions} is unavailable for implementation cards")
    resolve(worker, permissions, task=True)
    profile = args.profile
    if profile is None:
        profiles = routing.effective(checkout)["settings"]["profiles"]
        profile = profiles.get(worker) or task_setting("task_profiles", worker)
    if profile is not None and (not profile.strip() or not profile.isprintable()):
        raise ValueError("the worker profile must be nonempty and printable")
    usage = board_usage(path, board, visible, skip=item["id"])
    if reservation is not None and "timeout" in reservation:
        if (args.timeout is not None and args.timeout != reservation["timeout"]) or (
            args.parallel is not None and args.parallel != reservation["parallel"]
        ):
            raise ValueError("the reservation already has run limits; use --retry to change them")
        require_slot(usage, reservation["parallel"])
    else:
        parallel = args.parallel or 0
        timeout = args.timeout if args.timeout is not None else task.DEFAULT_TIMEOUT
        require_slot(usage, parallel)
        if reservation is None:
            for dep in item["depends_on"]:
                prerequisite = visible[dep]
                if prerequisite["status"] != "merged" or not ancestor(repo, prerequisite["commit"], base):
                    raise ValueError("task base must contain all reviewed and merged dependencies")
            reservation = {"id": secrets.token_hex(6), "base": base}
            item["attempts"].append(reservation["id"])
        reservation.update(timeout=timeout, parallel=parallel)
        reserve_budget(board, item, reservation, usage)
        item["reservation"] = reservation
    return checkout, item, reservation, permissions, profile


def start_card(args, repo, path):
    if not task.TASK_ID.fullmatch(args.id):
        raise ValueError("invalid team item ID")
    if args.expect_base is not None and not SHA.fullmatch(args.expect_base):
        raise ValueError("--expect-base needs a full Git commit ID")
    find(load_board(path)["items"], args.id)
    with locked(launch_lock(path, args.id), wait=False) as launch_fd:
        if launch_fd is not None:
            with edit_board(path) as board:
                launch = prepare_launch(args, repo, path, board)
            if launch is not None:
                checkout, item, reservation, permissions, profile = launch
                worker = item["worker"]
                binary = Path(__file__).resolve().parents[2] / "bin/agent-task"
                command = [sys.executable, str(binary), "start", "--repo", str(checkout),
                           "--brief", str(Path(args.brief).expanduser().absolute()), "--agent", worker,
                           "--task-id", reservation["id"], "--expect-branch", item["branch"],
                           "--expect-base", reservation["base"], f"--title={item['title']}",
                           "--permissions", permissions, "--timeout", str(reservation["timeout"])]
                if profile is not None:
                    command.append(f"--profile={profile}")
                # The native runner retains this lock if the coordinator exits.
                result = subprocess.run(command, cwd=checkout, capture_output=True, text=True,
                                        pass_fds=(launch_fd,), check=False)
                if result.returncode:
                    raise ValueError((result.stderr or result.stdout).strip() or "agent-task failed")
        current = find(view(repo, load_board(path)["items"]).values(), args.id)
        status = current["status"]
        starting = status in {"ready", "starting"} or (status == "invalid-result" and not current["commit"])
        if launch_fd is None and (starting or (args.retry and status in RETRYABLE)):
            raise ValueError("card launch lock is busy; repeat start")
        if args.expect_base is not None and current["base"] != args.expect_base:
            raise ValueError("the existing attempt does not match the expected base commit")
        return current


def ask_cli(repo, lock_fd, *args):
    binary = Path(__file__).resolve().parents[2] / "bin/agent-ask"
    env = os.environ.copy()
    if env.get("FLEETWRIGHT_TASK_TEST") == "1":
        env["FLEETWRIGHT_ASK_TEST"] = "1"
    result = subprocess.run([sys.executable, "-I", str(binary), *args], cwd=repo, env=env,
                            pass_fds=(lock_fd,), capture_output=True, text=True, timeout=60, check=False)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout).strip() or "agent-ask failed")
    return result


def escalation_event(args, path, repo):
    reason = clean(args.question, "owner question", 500)
    with edit_board(path) as board:
        current = find(view(repo, board["items"]).values(), args.id)
        if current["status"] not in ESCALATABLE:
            raise ValueError("escalate a blocked, failed, or unresolved card")
        # A starting card with a live worker must not be escalated as abandoned.
        if current["status"] == "starting" and launch_in_progress(path, args.id):
            raise ValueError("the card is still starting")
        item = find(board["items"], args.id)
        history = item.setdefault("escalations", [])
        key = (reason, current["task_id"], current["status"])
        previous = next((event for event in reversed(history)
                         if (event["reason"], event["task_id"], event["status"]) == key), None)
        if previous is not None:
            return previous
        event = {"id": secrets.token_hex(6), "reason": reason, "task_id": current["task_id"],
                 "status": current["status"], "at": time.time(), "ask_id": None}
        history.append(event)
        return event


def escalate(args, repo, path):
    if not task.TASK_ID.fullmatch(args.id):
        raise ValueError("invalid team item ID")
    find(load_board(path)["items"], args.id)
    with locked(path.with_suffix(f".{args.id}.escalate"), wait=False) as fd:
        if fd is None:
            raise ValueError("this card's owner escalation is in progress")
        event = escalation_event(args, path, repo)
        if event["ask_id"] is None:
            question = f"[Fleetwright card {args.id}/{event['id']}] {event['reason']}"
            # Recover a native question if the board writer stopped after submission.
            records = json.loads(ask_cli(repo, fd, "list", "--json").stdout)
            existing = next((row["id"] for row in records if row.get("question") == question
                             and row.get("repo") == str(repo)), None)
            if existing is None:
                submitted = ask_cli(repo, fd, "new", question)
                if submitted.stderr:
                    print(submitted.stderr.rstrip(), file=sys.stderr)
                match = re.match(r"Asked ([0-9a-f]{16})\.", submitted.stdout)
                if match is None:
                    raise ValueError("agent-ask did not report an ID; see agent-ask list")
                existing = match[1]
            with edit_board(path) as board:
                entry = find(board["items"], args.id)
                find(entry["escalations"], event["id"])["ask_id"] = existing
        items = load_board(path)["items"]
        return find(view(repo, items).values(), args.id)


def start_with_notification(args, repo, path):
    try:
        return start_card(args, repo, path)
    except (OSError, ValueError, subprocess.SubprocessError):
        if args.notify_on_failure:
            try:
                current = find(view(repo, load_board(path)["items"]).values(), args.id)
                if current["status"] in {"blocked", "failed", "invalid-result", "starting"}:
                    notice = argparse.Namespace(id=args.id, question="This team card needs a decision before it can continue.")
                    escalate(notice, repo, path)
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
                print(f"Owner escalation could not be completed: {error}", file=sys.stderr)
        raise


def limit_value(raw):
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("the limit must be zero or larger")
    return value


def positive(raw):
    value = limit_value(raw)
    if value == 0:
        raise argparse.ArgumentTypeError("the run limit must be positive")
    return value


def board_limits(args, repo, path):
    updates = {name: getattr(args, name) for name in LIMITS if getattr(args, name) is not None}
    if updates:
        with edit_board(path) as board:
            board["limits"].update(updates)
    board = load_board(path)
    return {"limits": board["limits"], "usage": board_usage(path, board, view(repo, board["items"]))}


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--repo", default=".")
    actions = cli.add_subparsers(dest="action", required=True)
    create = actions.add_parser("add", help="create a card with an assigned worker and reviewer")
    create.add_argument("--title", required=True)
    create.add_argument("--worker", choices=AGENTS, required=True)
    create.add_argument("--reviewer", choices=AGENTS, required=True)
    create.add_argument("--depends-on", action="append", default=[])
    start = actions.add_parser("start", help="reserve and start a task with the assigned worker")
    start.add_argument("--eligible", choices=AGENTS, required=True)
    start.add_argument("--brief", required=True)
    start.add_argument("--permissions", choices=IMPLEMENTATION_MODES, help="override the worker's project preset")
    start.add_argument("--profile")
    start.add_argument("--timeout", type=positive, help="cap this attempt's worker time in seconds")
    start.add_argument("--parallel", type=positive, help="tighten project parallelism while this attempt is active")
    start.add_argument("--retry", action="store_true", help="reserve a new attempt after a failed start or task")
    start.add_argument("--expect-base", metavar="SHA", help="use only a checkout and attempt on this exact base commit")
    start.add_argument("--notify-on-failure", action="store_true", help="send a generic owner question if this card cannot start or finish")
    bind = actions.add_parser("bind", help="link a delegated task to the card")
    verdict = actions.add_parser("review", help="record the assigned reviewer's verdict on a result")
    verdict.add_argument("--reviewer", choices=AGENTS, required=True)
    verdict.add_argument("--commit", required=True)
    verdict.add_argument("--verdict", choices=("approve", "changes-requested"), required=True)
    verdict.add_argument("--note")
    note = actions.add_parser("note", help="leave a short handoff for another role")
    note.add_argument("--author", choices=("lead", *AGENTS), required=True)
    note.add_argument("--text", required=True)
    limits = actions.add_parser("limits", help="show or set project launch limits (0 means unlimited)")
    for name in LIMITS:
        limits.add_argument("--" + name.replace("_", "-"), type=limit_value)
    escalation = actions.add_parser("escalate", help="ask the owner about an unresolved team card")
    escalation.add_argument("--question", required=True)
    escalation.add_argument("--notify", action="store_true", required=True,
                            help="explicitly submit to the configured agent-ask owner channel")
    for action in ("show", "merge", "cleanup"):
        command = actions.add_parser(action)
        if action in {"merge", "cleanup"}:
            command.add_argument("--yes", action="store_true", required=True)
    actions.add_parser("list", help="show the project board and current status")
    for action, command in actions.choices.items():
        if action not in {"list", "add", "limits"}:
            command.add_argument("id")
        if command is bind:
            command.add_argument("task_id")
        command.add_argument("--json", action="store_true")
    return cli


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    try:
        location = Path(args.repo).expanduser().resolve()
        repo = project(location)
        path = board_path(repo)
        task.reap_tasks()
        if args.action in {"list", "show"}:
            board = load_board(path)
            visible = view(repo, board["items"])
            if args.action == "list":
                if args.json:
                    print(json.dumps({"repo": str(repo), "items": list(visible.values()), "limits": board["limits"],
                                      "usage": board_usage(path, board, visible)}, ensure_ascii=False))
                else:
                    for row in visible.values():
                        print(f"{row['id']}  {row['status']:<18} {row['title']}")
                return 0
            result = find(visible.values(), args.id)
        elif args.action == "start":
            result = start_with_notification(args, repo, path)
        elif args.action == "limits":
            result = board_limits(args, repo, path)
        elif args.action == "escalate":
            result = escalate(args, repo, path)
        else:
            with edit_board(path) as board:
                items = board["items"]
                if args.action == "add":
                    branch = task.line(location, "symbolic-ref", "--short", "HEAD")
                    item = add(args, items, branch)
                else:
                    item = find(items, args.id)
                    visible = view(repo, items)
                    current = visible[args.id]
                    if args.action == "bind":
                        bind(args, repo, path, board, item, visible)
                    elif args.action == "review":
                        review(args, item, current)
                    elif args.action == "note":
                        if args.author not in {"lead", item["worker"], item["reviewer"]}:
                            raise ValueError("only an assigned role may leave a handoff")
                        item["notes"].append({"author": args.author, "text": clean(args.text, "note", 1000),
                                              "at": time.time()})
                    else:
                        merge_or_clean(args, current, repo)
                result = view(repo, items)[item["id"]]
        print(json.dumps(result, indent=None if args.json else 2, ensure_ascii=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        cli.exit(1, f"agent-team: {error}\n")
