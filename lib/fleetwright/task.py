"""Delegate one brief in a Git worktree and keep the result for the lead."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

from . import isolation, ledger
from .config import config_path, executable, settings, state_dir
from .files import write_json
from .permissions import MODES, describe, resolve
from .task_policy import Policy

TASK_ID = re.compile(r"[0-9a-f]{12}")
DEFAULT_TIMEOUT = 3600


def git(repo, *args, check=True, isolated=False, local_only=False):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    if local_only:
        env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "submodule.recurse=false", "-C", str(repo)]
    if isolated:
        configs = subprocess.run([*argv, "config", "--null", "--name-only", "--get-regexp", r"^filter\."],
                                 env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
        if configs.returncode not in (0, 1):
            raise ValueError("could not read Git filters for isolated task")
        filters = {name.rsplit(".", 1)[0] for name in os.fsdecode(configs.stdout).split("\0") if name}
        flags = [part for driver in sorted(filters) for setting in ("clean=", "smudge=", "process=", "required=false")
                 for part in ("-c", f"{driver}.{setting}")]
        argv[1:1] = flags
    result = subprocess.run([*argv, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=120)
    if check and result.returncode:
        message = result.stderr.decode(errors="replace").strip() or result.stdout.decode(errors="replace").strip()
        raise ValueError(message or f"git {args[0]} failed with status {result.returncode}")
    return result


def line(repo, *args):
    return os.fsdecode(git(repo, *args).stdout).rstrip("\n")


def changed(repo, *flags, isolated=False):
    raw = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", *flags,
              isolated=isolated).stdout
    return [{"status": os.fsdecode(field[:2]), "path": os.fsdecode(field[3:])} for field in raw.split(b"\0") if field]


def worktrees(repo):
    raw = git(repo, "worktree", "list", "--porcelain", "-z").stdout
    for block in raw.split(b"\0\0"):
        fields = dict(tuple(field.split(b" ", 1)) for field in block.split(b"\0") if b" " in field)
        if b"worktree" in fields:
            yield Path(os.fsdecode(fields[b"worktree"])), os.fsdecode(fields.get(b"branch", b""))


def tree(repo, base):
    raw = git(repo, "ls-tree", "-r", "-z", base).stdout
    for entry in raw.split(b"\0"):
        if entry:
            info, name = entry.split(b"\t", 1)
            yield info.split()[0].decode("ascii"), os.fsdecode(name)


def directory(task_id):
    if not TASK_ID.fullmatch(task_id):
        raise ValueError("invalid task ID")
    return state_dir() / "tasks" / task_id


def load(root):
    try:
        return json.loads((root / "task.json").read_text())
    except FileNotFoundError:
        raise ValueError("unknown task") from None


def save(root, record):
    write_json(root / "task.json", record, indent=2, newline=True, fsync=True)


@contextmanager
def lock(root):
    try:
        with (root / "lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("task is busy") from None
            yield
    except FileNotFoundError:
        raise ValueError("unknown task") from None


def invocation(agent, worktree, root, extra, profile, preset):
    binary = executable(agent)
    dirs = [part for directory in extra for part in ("--add-dir", str(directory))]
    flags = preset.for_task()
    if agent == "codex":
        return [binary, "exec", "--skip-git-repo-check", *flags, "-C", str(worktree),
                *dirs, *(["-p", profile] if profile else []), "-o", str(root / "final.md"), "-"]
    if agent == "claude":
        return [binary, "-p", *flags, "--output-format", "json",
                *(["--model", profile] if profile else []), *dirs]
    if agent == "agy":
        return [binary, "--input-format", "stream-json", "--output-format", "stream-json",
                *flags, "--disable-slash-commands",
                *(["--model", profile] if profile else []), *dirs]
    raise ValueError(f"unsupported agent {agent}")


def stop_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def process_identity(pid):
    if type(pid) is not int or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return "unknown"
    try:
        if sys.platform == "linux":
            proc = Path("/proc")
            fields = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
            boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
            return None if fields[0] == "Z" else f"{boot}:{fields[19]}"
        result = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2,
                                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
        fields = result.stdout.split(maxsplit=1)
        if len(fields) == 2:
            return None if fields[0].startswith("Z") else fields[1].strip()
    except FileNotFoundError:
        return None if sys.platform == "linux" and not Path(f"/proc/{pid}").exists() else "unknown"
    except (OSError, IndexError, subprocess.SubprocessError):
        pass
    return "unknown"


class TaskSignals:
    """Defer signals in the Popen/setup windows, but kill an assigned group immediately."""

    def __init__(self):
        self.received = None
        self.child = None
        self.previous = {}

    def handle(self, sig, _frame):
        self.received = self.received or sig
        if self.child is not None:
            stop_group(self.child, signal.SIGKILL)

    def check(self):
        if self.received:
            raise ValueError(f"interrupted by {signal.Signals(self.received).name}")

    def __enter__(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.previous[sig] = signal.signal(sig, self.handle)
        return self

    def __exit__(self, *_):
        for sig, previous in self.previous.items():
            signal.signal(sig, previous)


def run(agent, argv, brief, worktree, root, timeout, signals, record, *, env=None, scratch=()):
    if env is None:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("GIT_") and key not in {"TMUX", "TMUX_PANE"}}
    source_cm = (tempfile.TemporaryFile() if agent == "agy" else brief.open("rb"))
    with source_cm as source, (root / "stdout.log").open("wb") as out, (root / "stderr.log").open("wb") as err:
        if agent == "agy":
            payload = {"event": "user", "message": {"content": [{"type": "text", "text": brief.read_text(encoding="utf-8")}]}}
            source.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            source.seek(0)
        bounded = agent == "isolated"
        stdout, stderr = (subprocess.PIPE, subprocess.PIPE) if bounded else (out, err)
        limits = isolation.scratch_limits(*scratch) if scratch else None
        with subprocess.Popen(argv, cwd=worktree, env=env, stdin=source, stdout=stdout, stderr=stderr,
                              start_new_session=True, close_fds=True) as process:
            signals.child = process
            try:
                signals.check()
                record.update(child_pid=process.pid, child_identity=process_identity(process.pid))
                save(root, record)
                if bounded:
                    return isolation.wait_bounded(process, out, err, timeout, scratch=scratch, limits=limits)
                return process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return 124
            finally:
                # A child still in the process group must not keep writing after
                # we inspect and commit the worktree.
                stop_group(process, signal.SIGKILL)
                process.wait()
                signals.child = None


def final_text(agent, root):
    if agent == "codex":
        path = root / "final.md"
        if path.is_file() and not path.is_symlink():
            return path.read_text(encoding="utf-8").strip()
        return ""
    if agent == "agy":
        final = ""
        for line in (root / "stdout.log").read_text(encoding="utf-8", errors="replace").split("\n"):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
                res = event["result"]
                if str(res.get("status", "")).upper() == "SUCCESS" and isinstance(res.get("response"), str):
                    final = res["response"].strip()
                else:
                    final = ""
        return final
    try:
        result = json.loads((root / "stdout.log").read_text(encoding="utf-8"))
        final = result.get("result") if isinstance(result, dict) and not result.get("is_error") else None
        return final.strip() if isinstance(final, str) else ""
    except ValueError:
        return ""


def journal(record):
    with ledger.writer_lock(), closing(ledger.connect()) as db, db:
        db.execute("""INSERT OR REPLACE INTO runs (id, agent, repo, session, model, entry, started, ended, source)
                      VALUES (?, ?, ?, ?, ?, 'agent-task', ?, ?, 'agent-task')""",
                   ("task:" + record["id"], record["agent"], record["repo"], record["id"],
                    record["profile"], record["started"], record["ended"]))


def reap_isolated(root, record):
    if not (record.get("isolated_container") or record.get("isolated_scratch")):
        return
    try:
        if container := record.get("isolated_container"):
            isolation.remove(container)
            del record["isolated_container"]
        if record.get("isolated_scratch"):
            isolation.clean_scratch(root)
            del record["isolated_scratch"]
        record.pop("isolated_cleanup_error", None)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        record["isolated_cleanup_error"] = str(error)
    save(root, record)


def reap_tasks():
    for state in (state_dir() / "tasks").glob("*/task.json"):
        previous = load(state.parent)
        if (previous["status"] != "running" and not previous.get("isolated_container")
                and not previous.get("isolated_scratch")):
            continue
        try:
            with lock(state.parent):
                record = load(state.parent)
                if record["status"] != "running":
                    reap_isolated(state.parent, record)
                    continue
                identity = process_identity(record.get("pid"))
                if identity is not None and (identity == "unknown" or not record.get("pid_identity")
                                             or identity == record["pid_identity"]):
                    continue
                child = record.get("child_pid")
                child_identity = process_identity(child)
                if child_identity not in (None, "unknown") and child_identity == record.get("child_identity"):
                    try:
                        os.killpg(child, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                reap_isolated(state.parent, record)
                ended = time.time()
                record.update(status="failed", ended=ended, duration=round(ended - record["started"], 3),
                              errors=["task launcher exited without recording an outcome"])
                save(state.parent, record)
                journal(record)
        except ValueError as error:
            if str(error) != "task is busy":
                raise


def run_isolated(executor, args, brief, worktree, root, signals, record):
    name = f"fleetwright-task-{record['id']}-{secrets.token_hex(6)}"
    record["isolated_scratch"] = True
    save(root, record)
    def clean():
        return "isolated_container" not in record

    try:
        with isolation.snapshot(root, worktree, read_paths=executor.read_paths, cleanup=clean) as scratch:
            workspace, output, hooks, metadata, baseline = scratch
            record["isolated_container"] = name
            save(root, record)
            failure = None
            try:
                argv = executor.create(name, workspace, output, hooks, args.timeout + 5,
                                       agent=args.agent, profile=args.profile)
                signals.check()
                record["exit_code"] = run("isolated", argv, brief, root, root, args.timeout, signals, record,
                                          env=isolation.runtime_env(), scratch=(workspace, output))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failure = error
                raise
            finally:
                try:
                    isolation.remove(name, executor.binary)
                except (OSError, ValueError, subprocess.SubprocessError) as cleanup:
                    if failure is not None:
                        raise ValueError(f"{failure}; isolated container cleanup pending: {cleanup}") from failure
                    raise
                else:
                    del record["isolated_container"]
                    save(root, record)
            signals.check()
            if record["exit_code"] == 0:
                _, ignored = isolation.result(root, workspace, output, metadata, baseline, write_paths=executor.write_paths)
                record["isolated_ignored_outputs"] = ignored
    finally:
        # A marker must survive a failed scratch cleanup so later commands can retry.
        if clean() and all(not os.path.lexists(root / part) for part in isolation.SCRATCH_DIRS):
            del record["isolated_scratch"]
            save(root, record)
    patch = root / "isolated.patch"
    if patch.is_file() and patch.stat().st_size:
        # Import bytes without running a host-side checkout/clean filter.
        git(worktree, "apply", "--index", "--", str(patch), isolated=True)


def start(args):
    if args.timeout <= 0:
        raise ValueError("--timeout must be positive")
    preset = resolve(args.agent, args.permissions, task=True)
    if args.permissions in {"plan", "workspace", "isolated"} and args.add_dir:
        raise ValueError(f"the {args.permissions} preset uses one worktree and does not accept --add-dir")
    policy = Policy(settings(), args.agent)
    if not policy.configured:
        print("agent-task: no data policy configured; path admission is disabled.", file=sys.stderr)
    repo_arg = Path(os.path.abspath(Path(args.repo).expanduser()))
    brief_arg = Path(os.path.abspath(Path(args.brief).expanduser()))
    additions = [Path(os.path.abspath(Path(value).expanduser())) for value in args.add_dir]
    fixture = config_path().parent if os.environ.get("FLEETWRIGHT_TASK_TEST") == "1" else None

    def check_fixture(path, label):
        if fixture is not None and not path.resolve().is_relative_to(fixture):
            raise ValueError(f"{label} must stay under the test config directory in task test mode")

    check_fixture(repo_arg, "--repo")
    check_fixture(brief_arg, "--brief")
    for path in additions:
        check_fixture(path, "--add-dir")
    for path in [repo_arg, brief_arg, *additions]:
        policy.check(path)
    repo = Path(line(repo_arg, "rev-parse", "--show-toplevel")).resolve()
    check_fixture(repo, "--repo Git root")
    if fixture is not None:
        for flag in ("--absolute-git-dir", "--git-common-dir"):
            metadata = Path(line(repo, "rev-parse", "--path-format=absolute", flag))
            check_fixture(metadata, "--repo Git metadata")
    policy.check(repo)
    brief = brief_arg.resolve(strict=True)
    extra = [path.resolve(strict=True) for path in additions]
    if not brief.is_file() or any(not path.is_dir() for path in extra):
        raise ValueError("--brief must be a regular file and every --add-dir a directory")
    for path in additions:
        policy.walk(path)
    if not args.allow_dirty and changed(repo, isolated=args.permissions == "isolated"):
        raise ValueError("source repository is dirty; commit/stash or use --allow-dirty (HEAD only)")
    branch = line(repo, "symbolic-ref", "--short", "HEAD")
    base = line(repo, "rev-parse", "--verify", "HEAD")
    if args.expect_branch is not None and branch != args.expect_branch:
        raise ValueError("task checkout differs from the expected branch")
    if args.expect_base is not None and base != args.expect_base:
        raise ValueError("task checkout differs from the expected base commit")
    main_checkout = str(next(worktrees(repo))[0])
    task_id = args.task_id if args.task_id is not None else secrets.token_hex(6)
    worktree = repo.with_name(f"{repo.name}-task-{task_id}")
    check_fixture(worktree, "--repo task worktree")
    ref = f"task/{task_id}"
    root = directory(task_id)
    policy.worktree(repo, worktree, tree(repo, base) if policy.configured else (),
                    lambda name: os.fsdecode(git(repo, "cat-file", "blob", f"{base}:{name}").stdout))
    # Resolve before creating the worktree, since an executable can be missing.
    executor = isolation.Executor.load(settings(), args.agent) if args.permissions == "isolated" else None
    if not executor:
        argv = invocation(args.agent, worktree, root, extra, args.profile, preset)
    title = " ".join((args.title or f"Delegated task {task_id}").split())[:160]
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    record = dict(id=task_id, repo=str(repo), main_checkout=main_checkout, worktree=str(worktree),
                  branch=branch, task_branch=ref,
                  base=base, agent=args.agent, title=title, profile=args.profile, status="running",
                  permissions=args.permissions, permission_startup=preset.startup,
                  started=time.time(), ended=None, exit_code=None, changed_files=[], commit=None)
    if executor:
        record["isolated_image"] = executor.image
    with lock(root), TaskSignals() as signals:
        record.update(pid=os.getpid(), pid_identity=process_identity(os.getpid()))
        save(root, record)
        print(f"Task {task_id} started in {worktree}", flush=True)
        started = time.monotonic()
        failures = []
        ready = False
        try:
            signals.check()
            git(repo, "worktree", "add", "-b", ref, str(worktree), base, isolated=bool(executor))
            ready = True
            started = time.monotonic()
            signals.check()
            if executor:
                run_isolated(executor, args, brief, worktree, root, signals, record)
            else:
                record["exit_code"] = run(args.agent, argv, brief, worktree, root, args.timeout, signals, record)
            signals.check()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures.append(str(error))
        record["duration"] = round(time.monotonic() - started, 3)
        if record["exit_code"] not in (0, None):
            failures.append("agent timed out" if record["exit_code"] == 124 else f"agent exited {record['exit_code']}")
        if ready:
            try:
                final = final_text("codex" if executor else args.agent, root)
                if not final:
                    failures.append("agent produced no final message")
                elif not executor and args.agent in ("claude", "agy"):
                    (root / "final.md").write_text(final + "\n", encoding="utf-8")
            except (OSError, ValueError) as error:
                failures.append(f"could not read final message: {error}")
            try:
                if line(worktree, "symbolic-ref", "--short", "HEAD") != ref or line(worktree, "rev-parse", "HEAD") != base:
                    raise ValueError("agent changed the task branch or HEAD; leaving it for review")
                record["changed_files"] = changed(worktree, isolated=bool(executor))
                ignored = [item["path"] for item in changed(worktree, "--ignored=matching", isolated=bool(executor))
                           if item["status"] == "!!"]
                record["ignored_outputs"] = sorted(set(ignored + record.get("isolated_ignored_outputs", [])))
                if args.permissions == "plan" and (record["changed_files"] or record["ignored_outputs"]):
                    raise ValueError("the plan preset produced worktree changes; leaving them for inspection")
                if record["changed_files"] and not signals.received:
                    git(worktree, "add", "-A", "--", ".", isolated=bool(executor))
                    staged = git(worktree, "diff", "--cached", "--raw", "--no-renames", "-z").stdout
                    if any(meta.split()[1:2] == [b"160000"] for meta in staged.split(b"\0")[::2]):
                        raise ValueError("refusing to commit new or changed Git links (nested repositories)")
                    signals.check()
                    if staged:
                        git(worktree, "-c", "commit.gpgsign=false", "commit", "--no-status", "--no-signoff",
                            "--no-verify", "-m", title, isolated=bool(executor))
                record["commit"] = line(worktree, "rev-parse", "HEAD")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failures.append(f"could not commit worktree: {error}")
        if signals.received:
            record["exit_code"] = 128 + signals.received
            message = f"interrupted by {signal.Signals(signals.received).name}"
            if message not in failures:
                failures.append(message)
        record.update(ended=time.time(), status="failed" if failures else "succeeded", errors=failures)
        save(root, record)
        journal(record)
    print(f"Task {task_id} {record['status']}. Logs and final message: {root}")
    for error in failures:
        print(f"agent-task: {error}", file=sys.stderr)
    return int(bool(failures))


def list_tasks(_):
    for state in sorted((state_dir() / "tasks").glob("*/task.json")):
        print(json.dumps(load(state.parent)))


def manage(args):
    root = directory(args.id)
    if args.command == "show":
        print(json.dumps(load(root), indent=2))
        return 0
    if args.command == "handoff":
        record = load(root)
        title = " ".join(str(record["title"]).split())
        print(f"# {title}\n\n"
              f"- Task `{args.id}`\n"
              f"- State `{record['status']}`\n"
              f"- Worker `{record['agent']}`\n"
              f"- Permissions `{record.get('permissions') or 'native'}`\n"
              f"- Result `{record.get('commit') or 'pending'}`\n\n"
              "## Verified evidence\n\n"
              "## Follow-up")
        return 0
    with lock(root):
        record = load(root)
        worktree, repo = Path(record["worktree"]), Path(record["main_checkout"])
        if args.command == "diff":
            # Use the saved commit when possible so later worktree edits are not
            # mixed into the reviewed result.
            if record["commit"]:
                result = git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary",
                             record["base"], record["commit"], "--")
                sys.stdout.buffer.write(result.stdout)
            elif worktree.is_dir():
                result = git(worktree, "diff", "--no-ext-diff", "--no-textconv", "--binary", record["base"], "--")
                sys.stdout.buffer.write(result.stdout)
            else:
                raise ValueError("task has no available worktree or commit")
            return 0
        if args.command == "merge":
            if args.expect_commit is not None and record["commit"] != args.expect_commit:
                raise ValueError("task result differs from the expected commit")
            if record.get("permissions") == "plan":
                raise ValueError("plan tasks provide findings and are not mergeable")
            if record["status"] != "succeeded":
                raise ValueError("only a successful, unmerged task can be merged")
            checkout = Path(line(Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
            base_checkout = next((path.resolve() for path, ref in worktrees(repo)
                                  if ref == "refs/heads/" + record["branch"]), None)
            if base_checkout is None:
                raise ValueError(f"check out {record['branch']} before merging")
            if checkout != base_checkout:
                raise ValueError(f"run merge from the checkout of {record['branch']} at {base_checkout}")
            gitdir = Path(line(checkout, "rev-parse", "--absolute-git-dir"))
            in_progress = any((gitdir / name).exists() for name in
                              ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"))
            if in_progress or changed(checkout) or line(checkout, "symbolic-ref", "--short", "HEAD") != record["branch"]:
                raise ValueError(f"merge requires a clean checkout of {record['branch']}")
            if line(repo, "rev-parse", "--verify", record["task_branch"]) != record["commit"]:
                raise ValueError("task branch changed since the result was recorded")
            # An agent must not get an unattended editor in the lead checkout.
            try:
                git(checkout, "merge", "--no-edit", *(["--no-ff"] if args.no_ff else []), record["commit"])
            except ValueError as error:
                if not (gitdir / "MERGE_HEAD").exists():
                    raise
                try:
                    git(checkout, "merge", "--abort")
                except (OSError, ValueError, subprocess.SubprocessError) as abort_error:
                    raise ValueError(f"merge did not complete and merge --abort failed: {abort_error}") from error
                raise ValueError(f"merge did not complete; merge --abort restored the checkout. Task remains mergeable.\n{error}") from None
            record["status"] = "merged"
        else:
            if not args.yes:
                raise ValueError("discard deletes the worktree and branch; pass --yes")
            if record["status"] == "running":
                raise ValueError("cannot discard a running task")
            if record["status"] == "discarded":
                return 0
            if args.merged_only and record["status"] != "merged":
                raise ValueError("only a merged task can be cleaned up")
            ref = "refs/heads/" + record["task_branch"]
            branch = git(repo, "rev-parse", "--verify", ref, check=False)
            if branch.returncode == 0 and os.fsdecode(branch.stdout).strip() != (record["commit"] or record["base"]):
                raise ValueError("task branch changed; inspect it before removing it manually")
            if args.merged_only:
                if git(repo, "merge-base", "--is-ancestor", record["commit"],
                       "refs/heads/" + record["branch"], check=False).returncode:
                    raise ValueError("task result is no longer in the target branch")
                if any(path.resolve() != worktree.resolve() and name == ref for path, name in worktrees(repo)):
                    raise ValueError("the task branch is checked out in another worktree")
            if worktree.is_dir():
                if args.merged_only:
                    if changed(worktree, "--ignored"):
                        raise ValueError("the task worktree has local or ignored files")
                    git(repo, "worktree", "remove", str(worktree))
                else:
                    record["ignored_outputs"] = [item["path"] for item in changed(worktree, "--ignored=matching")
                                                 if item["status"] == "!!"]
                    save(root, record)
                    if record["ignored_outputs"]:
                        print("Ignored outputs being removed: " + json.dumps(record["ignored_outputs"]), flush=True)
                    git(repo, "worktree", "remove", "--force", str(worktree))
            if branch.returncode == 0:
                if args.merged_only:
                    git(repo, "update-ref", "-d", ref, record["commit"])
                else:
                    git(repo, "branch", "-D", "--", record["task_branch"])
            record["status"] = "discarded"
        save(root, record)
    print(f"Task {args.id} {record['status']}.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("start", help="run an agent in a new branch and worktree")
    launch.add_argument("--agent", choices=("codex", "claude", "agy"), required=True)
    launch.add_argument("--repo", required=True, metavar="PATH")
    launch.add_argument("--brief", required=True, metavar="FILE")
    launch.add_argument("--add-dir", action="append", default=[], metavar="DIR")
    launch.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, metavar="SEC")
    launch.add_argument("--profile", metavar="P", help="Codex profile, Claude model or Antigravity model")
    launch.add_argument("--permissions", choices=MODES, default="native", help="task permission preset")
    launch.add_argument("--title", metavar="T")
    launch.add_argument("--allow-dirty", action="store_true", help="start from HEAD without any dirty files")
    launch.add_argument("--task-id", help="use a reserved task ID and refuse to replace an existing task")
    launch.add_argument("--expect-branch", help="require this checked-out branch")
    launch.add_argument("--expect-base", metavar="SHA", help="require this base commit")
    preview = commands.add_parser("permissions", help="show adapter permission presets")
    preview.add_argument("--agent", choices=("codex", "claude", "agy", "opencode"), required=True)
    preview.add_argument("--mode", choices=MODES)
    preview.add_argument("--session", action="store_true", help="show interactive presets")
    preview.add_argument("--json", action="store_true")
    commands.add_parser("list", help="list task records as JSON lines")
    for name in ("show", "handoff", "diff", "merge", "discard"):
        child = commands.add_parser(name)
        child.add_argument("id", metavar="ID")
        if name == "merge":
            child.add_argument("--no-ff", action="store_true")
            child.add_argument("--expect-commit", metavar="SHA", help="merge only this recorded result")
        if name == "discard":
            child.add_argument("--yes", action="store_true")
            child.add_argument("--merged-only", action="store_true",
                               help="remove only a clean worktree whose recorded result is in the target branch")
    args = parser.parse_args()
    action = {"start": start, "list": list_tasks}.get(args.command, manage)
    try:
        if args.command == "permissions":
            return describe(args.agent, args.mode, task=not args.session, as_json=args.json)
        if args.command in {"start", "list", "show"}:
            reap_tasks()
        return action(args)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"agent-task: {error}\n")
