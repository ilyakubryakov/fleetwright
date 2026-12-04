"""Pin owner replies to one tmux server, session and agent pane."""
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import time
import unicodedata

from .config import agents

PANE = re.compile(r"%[0-9]+")
NUMBER = re.compile(r"[0-9]+")
SGR = re.compile(r"\x1b\[[0-9;:]*m")
BUFFER_PREFIX = "fw-ask-"
BUFFER_NAME = re.compile(BUFFER_PREFIX + r"[0-9a-f]{24}")
_FIELDS = ("pid", "session_id", "session_name", "session_created", "pane_id",
           "pane_pid", "pane_dead", "pane_in_mode", "pane_current_command", "pane_start_command")
FORMAT = "\t".join("#{" + field + "}" for field in _FIELDS)


def call(socket, path, *argv, data=None, pass_fds=()):
    if os.environ.get("FLEETWRIGHT_ASK_TEST") == "1" and Path(socket).resolve().name != "fw-test":
        raise ValueError("ask tests may only use the fw-test tmux socket")
    source = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    return subprocess.run(["tmux", "-S", socket, *argv], **source, pass_fds=pass_fds,
                          capture_output=True, text=True, errors="replace", timeout=4,
                          env={"PATH": path, "LC_ALL": "C.UTF-8"})


def start_program(start):
    try:
        argv = shlex.split(start)
    except ValueError:
        return None
    if argv and Path(argv[0]).name == "env":
        argv = argv[1:]
        while argv[:1] == ["-u"] and len(argv) >= 2:
            argv = argv[2:]
    return Path(argv[0]).name if argv else None


WRAPPERS = {"claude": {".claude-wrapped"}, "codex": {".codex-wrapped"}}


def foreground_programs(agent, program, via_start):
    candidates = {agent, Path(agents().get(agent, agent)).name, program}
    if via_start:
        candidates |= WRAPPERS.get(agent, set()) | {"node", "nodejs", "bun"}
    return sorted(p for p in candidates if re.fullmatch(r"[\w.+-]+", p, flags=re.ASCII))


def is_ancestor(parent, path):
    pid = os.getppid()
    for _ in range(128):
        if pid == parent:
            return True
        if pid <= 1:
            break
        try:
            if Path("/proc/self/stat").exists():
                pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
            else:
                status = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                                        env={"PATH": path}, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=1, check=True)
                pid = int(status.stdout)
        except (OSError, IndexError, ValueError, subprocess.SubprocessError):
            return False
    return False


def detect(path):
    pane = os.environ.get("TMUX_PANE", "")
    if not pane:
        return None
    parts = os.environ.get("TMUX", "").rsplit(",", 2)
    if len(parts) != 3:
        return None
    socket, pid, session = parts
    if not (socket.startswith("/") and NUMBER.fullmatch(pid) and NUMBER.fullmatch(session)
            and PANE.fullmatch(pane)):
        return None
    try:
        result = call(socket, path, "list-panes", "-a", "-F", FORMAT)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    for line in result.stdout.split("\n"):
        fields = line.split("\t", len(_FIELDS) - 1)
        if len(fields) != len(_FIELDS):
            continue
        data = dict(zip(_FIELDS, fields))
        if (data["pid"], data["session_id"], data["pane_id"], data["pane_dead"]) != (pid, "$" + session, pane, "0"):
            continue
        if not (NUMBER.fullmatch(data["session_created"]) and NUMBER.fullmatch(data["pane_pid"])):
            continue
        if not is_ancestor(int(data["pane_pid"]), path):
            continue
        current = data["pane_current_command"]
        names = {Path(program).name: name for name, program in agents().items()}
        names.update({name: name for name in agents()})
        start = start_program(data["pane_start_command"])
        start_agent = names.get(start)
        name = start_agent or names.get(current)
        program = current if name and current in foreground_programs(name, start or "", bool(start_agent)) else start
        return dict(socket=socket, pane=pane, session_id=data["session_id"],
                    session_name=data["session_name"], generation=f"{pid}:{data['session_created']}",
                    pane_pid=data["pane_pid"], program=program if name else "",
                    agent=name, via_start=bool(start_agent))
    return None


def guard(target):
    if not target or not target["agent"] or not target["program"]:
        return None
    pane, sid = target["pane"], target["session_id"]
    # Recheck the target inside the server as part of the send command queue.
    # A renamed/moved window or a shell/copy-mode pane must not receive Enter.
    values = {"pane_id": pane, "session_id": sid, "pane_pid": target["pane_pid"], "pane_dead": "0"}
    if (not PANE.fullmatch(pane) or not re.fullmatch(r"\$[0-9]+", sid)
            or not NUMBER.fullmatch(target["pane_pid"])
            or not re.fullmatch(r"[0-9]+:[0-9]+", target["generation"])
            or not re.fullmatch(r"[\w.+-]+", target["program"], flags=re.ASCII)):
        return None
    return conditions("#{==:#{pid}:#{session_created}," + target["generation"] + "}", values)


def ready_guard(condition, target):
    programs = foreground_programs(target["agent"], target["program"], target.get("via_start", False))
    running_agent = "0"
    for program in programs:
        running_agent = "#{||:" + running_agent + ",#{==:#{pane_current_command}," + program + "}}"
    return conditions("#{&&:" + condition + "," + running_agent + "}",
                      {"pane_in_mode": "0", "pane_input_off": "0", "cursor_flag": "1"})


def conditions(condition, values):
    for field, value in values.items():
        condition = "#{&&:" + condition + ",#{==:#{" + field + "}," + value + "}}"
    return condition


MARK = "ask-matching"
# Quoted where used: tmux 3.8 rejects an unquoted #{...} inside an if-shell command ("syntax error").
POSITION = "#{cursor_x}:#{cursor_y}:#{bracket_paste_flag}"


def guarded(target, path, condition, command):
    return call(target["socket"], path, "if-shell", "-F", "-t", target["pane"], condition, command,
                "display-message -p ask-mismatch")


def snapshot(target, path, condition):
    pane = target["pane"]
    result = guarded(target, path, condition, f"display-message -p -t {pane} '{MARK}:{POSITION}' ; "
                                               f"capture-pane -p -e -t {pane}")
    head, _, screen = result.stdout.partition("\n")
    match = re.fullmatch(MARK + ":([0-9]+):([0-9]+):([01])", head)
    return (*match.groups(), screen) if result.returncode == 0 and match else None


def columns(text):
    return sum(0 if unicodedata.category(ch) in {"Mn", "Me"} else
               2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1 for ch in text)


def visible_draft(snapshot, column, text):
    rows = SGR.sub("", snapshot[3]).split("\n")
    cursor_x, cursor_y = map(int, snapshot[:2])
    if not 0 <= cursor_y < len(rows) or columns(rows[cursor_y].rstrip()) != cursor_x:
        return False
    for y in range(max(0, cursor_y - 10), cursor_y + 1):
        # A modal can leave the composer visible above it. Require the exact
        # draft through the current cursor row, not just a prefix somewhere.
        first = rows[y][column:].rstrip()
        if not first.startswith("Owner's answer to ") or not text.startswith(first):
            continue
        tail = rows[y + 1:cursor_y + 1]
        if any(not row.startswith(" " * column) or not row.strip() for row in tail):
            continue
        fragments = [first, *(row[column:].rstrip() for row in tail)]
        if "".join(fragments) == text or " ".join(fragments) == text:
            return True
    return False


def delete_buffer(socket, path, buffer):
    try:
        call(socket, path, "delete-buffer", "-b", buffer)
    except (OSError, subprocess.SubprocessError):
        pass


def clear_buffers(socket, path):
    """Remove only our named buffers while no delivery can be using them."""
    try:
        names = call(socket, path, "list-buffers", "-F", "#{buffer_name}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    if names.returncode == 0:
        for name in names.stdout.splitlines():
            if BUFFER_NAME.fullmatch(name):
                delete_buffer(socket, path, name)


def deliver(target, env, idle_command, ask_id, answer, claim, *, delivery_fd=None):
    """Return a delivery state. Call claim durably before any possible paste."""
    condition = guard(target)
    if not condition:
        return "not delivered"
    if not idle_command:
        return "pending"
    pane, socket, path = target["pane"], target["socket"], env["PATH"]
    buffer = BUFFER_PREFIX + secrets.token_hex(12)
    load_started = False
    attempted = False
    try:
        before = snapshot(target, path, condition)
        if before is None:
            return "not delivered"
        condition = ready_guard(condition, target)
        if snapshot(target, path, condition) != before:
            return "pending"
        if before[2] != "1":
            return "pending"
        hook = subprocess.run([*idle_command, pane], env={**env, "FLEETWRIGHT_ASK_TMUX_SOCKET": socket},
                              cwd=env["HOME"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        if hook.returncode:
            return "pending"
        prefix = f"Owner's answer to {ask_id}: [owner channel] "
        # A load can time out after reaching the server. Try to delete in
        # either case, and keep the lock in an in-flight load client if the
        # parent is killed so the next sweep cannot race that client.
        load_started = True
        loaded = call(socket, path, "load-buffer", "-b", buffer, "-", data=prefix + answer,
                      pass_fds=() if delivery_fd is None else (delivery_fd,)).returncode == 0
        if not loaded or snapshot(target, path, condition) != before:
            return "pending"
        claim()
        attempted = True
        # Check the cursor and bracketed-paste mode inside tmux. No answer
        # text is parsed as a tmux command.
        guarded_input = conditions(condition, dict(zip(("cursor_x", "cursor_y", "bracket_paste_flag"), before[:3])))
        result = guarded(target, path, guarded_input,
                         f"paste-buffer -p -b {buffer} -t {pane} ; display-message -p {MARK}")
        if result.returncode == 0 and result.stdout.strip() == "ask-mismatch":
            return "pending"
        if result.returncode == 0 and result.stdout.strip() == MARK:
            for _ in range(4):
                time.sleep(0.1)
                draft = snapshot(target, path, condition)
                # If a modal displaced the composer, or the UI didn't visibly
                # accept our paste, leave Enter alone. Never replay a paste.
                if draft is None or draft == before or not visible_draft(draft, int(before[0]), prefix + answer):
                    continue
                if snapshot(target, path, condition) != draft:
                    break
                submit = conditions(condition, dict(zip(("cursor_x", "cursor_y", "bracket_paste_flag"), draft[:3])))
                enter = guarded(target, path, submit, f"send-keys -t {pane} Enter ; display-message -p {MARK}")
                if enter.returncode or enter.stdout.strip() != MARK:
                    break
                for _ in range(4):
                    time.sleep(0.1)
                    after = snapshot(target, path, condition)
                    if after is not None and after[3] != draft[3]:
                        return "sent"
                break
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        if load_started:
            delete_buffer(socket, path, buffer)
    return "typed, unconfirmed" if attempted else "pending"
