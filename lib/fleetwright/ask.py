"""Record an owner decision and relay it once to the session that asked."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import pwd
import secrets
import sqlite3
import stat
import subprocess
import sys
import time

from . import ask_tmux, ledger
from .ask_auth import ASK_ID, MAX_TEXT, TOKEN, clean, credential, read_credential
from .config import settings
from .files import atomic_write
from .hooks import command_argv

MAX_OPTIONS = 10
MAX_QUESTION = 1000
MAX_OPTION = 150
DELIVERY_MESSAGES = {
    "sent": "Answer delivered.",
    "pending": "Answer saved, pending delivery.",
    "typed, unconfirmed": "Answer typed, unconfirmed. Verify with agent-ask show {id}.",
    "not delivered": "Answer saved. No matching agent pane; use agent-ask show {id}.",
    "expired": "Answer saved, but automatic delivery expired. Use agent-ask show {id}.",
}


def options():
    value = settings().get("ask", {})
    if not isinstance(value, dict):
        raise ValueError("ask must be a TOML table")
    return value


def owner_env():
    account = pwd.getpwuid(os.getuid())
    config = settings()
    paths = options().get("path", config.get("plan_path", os.defpath))
    if not isinstance(paths, str):
        raise ValueError("ask.path must be a PATH string")
    path = os.pathsep.join(p for p in paths.split(os.pathsep) if os.path.isabs(p)) or os.defpath
    env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "DISPLAY", "WAYLAND_DISPLAY",
                                     "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if k in os.environ}
    env.update(HOME=account.pw_dir, USER=account.pw_name, LOGNAME=account.pw_name, PATH=path)
    if Path("/etc/ssl/certs/ca-certificates.crt").is_file():
        env["SSL_CERT_FILE"] = "/etc/ssl/certs/ca-certificates.crt"
    return env


def expire(db):
    expired = db.execute("SELECT id FROM asks WHERE status='open' AND expires<=?", (time.time(),)).fetchall()
    for (ask_id,) in expired:
        db.execute("UPDATE asks SET status='expired' WHERE id=?", (ask_id,))
        forget(ask_id)


@contextmanager
def locked():
    with ledger.writer_lock(), closing(ledger.connect()) as db:
        db.row_factory = sqlite3.Row
        expire(db)
        db.commit()
        with db:
            yield db


@contextmanager
def delivery_lock():
    # Keep buffer cleanup and live deliveries from racing without blocking
    # other ledger operations or a concurrent owner answer.
    fd = os.open(ledger.DB.with_name("ask-delivery.lock"),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("ask delivery lock must be a regular file without hard links")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        os.close(fd)


def delivery_command():
    command = command_argv(options().get("idle_command", []), "ask.idle_command")
    if not command:
        print("agent-ask: automatic delivery disabled because ask.idle_command is not configured.", file=sys.stderr)
    return command


def forget(ask_id):
    try:
        credential(ask_id).unlink(missing_ok=True)
    except FileNotFoundError:
        pass


def journal(db, ask_id, decision, actor, channel):
    db.execute("""INSERT INTO approvals (at, kind, ref, decision, by, channel, note, source)
                  VALUES (?, 'ask', ?, ?, ?, ?, '', 'agent-ask')""", (time.time(), ask_id, decision, actor, channel))


def notify(command, payload, env):
    status = 1
    if command:
        test = os.environ.get("FLEETWRIGHT_ASK_TEST") == "1"
        try:
            status = subprocess.run(command, input=json.dumps(payload, ensure_ascii=False), text=True, timeout=35,
                                    env=None if test else env, cwd=None if test else env["HOME"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        except (OSError, subprocess.SubprocessError):
            pass
    # Only the fixed status protocol is surfaced. Hook output can contain the token.
    if status in {10, 12}:
        print("Owner notifier: phone delivery failed.", file=sys.stderr)
    if status in {11, 12}:
        print("Owner notifier: desktop delivery failed.", file=sys.stderr)
    if status not in {0, 10, 11}:
        print("Owner notifier unavailable. The question is still in agent-ask list.", file=sys.stderr)


def fetch(db, ask_id):
    if not ASK_ID.fullmatch(ask_id):
        raise ValueError("invalid ask ID")
    row = db.execute("SELECT * FROM asks WHERE id=?", (ask_id,)).fetchone()
    if row is None:
        raise ValueError("unknown ask")
    return row


def public(row):
    fields = dict(row)
    body = json.loads(fields.pop("body"))
    return {**body, **fields}


def bound_digest(ask_id, created, expires, body):
    return hashlib.sha256(json.dumps([ask_id, created, expires, body]).encode("utf-8")).hexdigest()


def new(args):
    opts = [clean(option, MAX_OPTION) for option in args.option]
    question = clean(args.question, MAX_QUESTION)
    if not question or len(opts) > MAX_OPTIONS or any(not option for option in opts):
        raise ValueError("give a question and up to 10 nonempty options")
    if len(set(opts)) != len(opts):
        raise ValueError("options must be distinct")
    ttl = options().get("ttl_hours", 24)
    if type(ttl) not in {int, float} or not math.isfinite(ttl) or ttl <= 0 or ttl > 8760:
        raise ValueError("ask.ttl_hours must be positive (at most one year)")
    command = command_argv(options().get("notify_command", []), "ask.notify_command")
    env = owner_env()
    target = ask_tmux.detect(env["PATH"])
    cwd = str(Path.cwd())
    try:
        git = subprocess.run(["git", "rev-parse", "--show-toplevel"], env=env, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=3)
        repo = git.stdout.rstrip("\n") if git.returncode == 0 else cwd
    except (OSError, subprocess.SubprocessError):
        repo = cwd
    created = time.time()
    expires = created + ttl * 3600
    ask_id, token = secrets.token_hex(8), secrets.token_hex(24)
    agent = (target or {}).get("agent") or settings().get("default_agent", "unknown")
    body = dict(question=question, options=opts, free_text=args.free_text or not opts,
                target=target, cwd=cwd, repo=repo, agent=agent)
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True)
    private = credential(ask_id, create=True)
    digest = bound_digest(ask_id, created, expires, raw)
    with locked() as db:
        atomic_write(private, f"{token}\n{digest}\n", replace=False, parent_mode=None, fsync_parent=True)
        try:
            db.execute("INSERT INTO asks (id, created, expires, status, body) VALUES (?, ?, ?, 'open', ?)",
                       (ask_id, created, expires, raw))
            journal(db, ask_id, "asked", agent, "session")
            db.commit()
        except BaseException:
            private.unlink()
            raise
    notify(command, {"id": ask_id, "question": question, "options": opts, "free_text": body["free_text"],
                     "token": token, "repo": repo, "agent": agent, "session": (target or {}).get("session_name")}, env)
    print(f"Asked {ask_id}. End your turn now; the owner's answer will arrive as your next message."
          if target and target["agent"] else
          f"Asked {ask_id}. End your turn now; without an agent pane, check agent-ask show {ask_id} for the answer.")


def answer(args):
    if args.token != "-":
        raise ValueError("use --token - and supply the token on stdin, never on the command line")
    supplied = sys.stdin.readline(128).rstrip("\r\n")
    if not TOKEN.fullmatch(supplied):
        raise ValueError("invalid answer token")
    with locked() as db:
        row = fetch(db, args.id)
        if row["status"] != "open":
            raise ValueError(f"ask is {row['status']}")
        try:
            token, digest = read_credential(args.id)
        except (OSError, ValueError):
            raise ValueError("ask credential is missing or invalid") from None
        if not hmac.compare_digest(token, supplied):
            raise ValueError("wrong answer token")
        if not hmac.compare_digest(digest, bound_digest(args.id, row["created"], row["expires"], row["body"])):
            raise ValueError("ask changed since it was sent")
        body = json.loads(row["body"])
        if args.option is not None:
            if not 1 <= args.option <= len(body["options"]):
                raise ValueError("no such option")
            text = body["options"][args.option - 1]
        else:
            if not body["free_text"]:
                raise ValueError("this ask accepts options only")
            text = clean(sys.stdin.read(MAX_TEXT * 4) if args.text == "-" else args.text, MAX_TEXT)
            if not text:
                raise ValueError("empty answer")
        # Spend the credential before trying to deliver. The answer remains
        # available even when delivery must wait for an empty prompt.
        db.execute("UPDATE asks SET status='answered', answer=?, answered_at=?, delivery='pending' WHERE id=?",
                   (text, time.time(), args.id))
        journal(db, args.id, "answered", "owner", args.channel)
        db.commit()
        forget(args.id)
    idle_command = delivery_command()
    with delivery_lock() as fd:
        result = deliver_one(args.id, owner_env(), idle_command, fd) if fd is not None else "pending"
    print(DELIVERY_MESSAGES[result].format(id=args.id))


def deliver_one(ask_id, env, idle_command, delivery_fd):
    """Deliver under the ask-only lock, never holding the ledger lock across I/O."""
    with locked() as db:
        row = fetch(db, ask_id)
        if row["delivery"] != "pending":
            return row["delivery"]

    def claim():
        # A crash or timeout after this point must never replay the paste or
        # Enter. Commit this claim before returning control to tmux.
        with locked() as db:
            db.execute("UPDATE asks SET delivery='typed, unconfirmed' WHERE id=?", (ask_id,))

    if row["expires"] <= time.time():
        result = "expired"
    else:
        result = ask_tmux.deliver(json.loads(row["body"])["target"], env, idle_command, ask_id,
                                  row["answer"], claim, delivery_fd=delivery_fd)
    with locked() as db:
        db.execute("UPDATE asks SET delivery=? WHERE id=?", (result, ask_id))
    return result


def deliver_pending(_):
    idle_command = delivery_command()
    if not ledger.DB.exists():
        return
    env = owner_env()
    with delivery_lock() as fd:
        if fd is None:
            return
        with locked() as db:
            pending = db.execute("SELECT id FROM asks WHERE status='answered' AND delivery='pending' ORDER BY answered_at").fetchall()
            # A killed pass may already have marked its answer unconfirmed.
            answered = db.execute("SELECT body FROM asks WHERE status='answered'").fetchall()
        sockets = {(json.loads(body)["target"] or {}).get("socket") for (body,) in answered}
        for socket in sockets:
            if isinstance(socket, str) and os.path.isabs(socket):
                try:
                    if Path(socket).is_socket():
                        ask_tmux.clear_buffers(socket, env["PATH"])
                except OSError:
                    pass
        for (ask_id,) in pending:
            result = deliver_one(ask_id, env, idle_command, fd)
            if result != "pending":
                print(f"{ask_id}  {DELIVERY_MESSAGES[result].format(id=ask_id)}")


def cancel(args):
    with locked() as db:
        row = fetch(db, args.id)
        if row["status"] != "open":
            raise ValueError(f"ask is {row['status']}")
        db.execute("UPDATE asks SET status='cancelled' WHERE id=?", (args.id,))
        journal(db, args.id, "cancelled", json.loads(row["body"])["agent"], "session")
        db.commit()
        forget(args.id)
    print(f"Cancelled {args.id}.")


def report(args):
    if not ledger.DB.exists():
        if args.command == "show":
            raise ValueError("unknown ask")
        if args.json:
            print("[]")
        return
    with locked() as db:
        if args.command == "show":
            records = [public(fetch(db, args.id))]
        else:
            where = "WHERE status='open'" if args.open else ""
            records = [public(row) for row in db.execute(f"SELECT * FROM asks {where} ORDER BY created DESC")]
    if args.json:
        print(json.dumps(records[0] if args.command == "show" else records, ensure_ascii=False))
    elif args.command == "show":
        print(json.dumps(records[0], ensure_ascii=False, indent=2))
    else:
        for record in records:
            status = record["status"]
            if status == "answered" and record["delivery"] == "pending":
                status += ", pending delivery"
            print(f"{record['id']}  {status:10}  {record['question']}")


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] not in (["new"], ["answer"], ["deliver"], ["list"], ["show"], ["cancel"], ["--help"], ["-h"]):
        raw.insert(0, "new")
    parser = argparse.ArgumentParser(description=__doc__,
                                     usage="agent-ask QUESTION [--option TEXT]... [--free-text] | {answer,deliver,list,show,cancel} ...")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    propose = commands.add_parser("new", help="ask a question (the 'new' keyword is optional)")
    propose.add_argument("question")
    propose.add_argument("--option", action="append", default=[], help="one choice, numbered from 1")
    propose.add_argument("--free-text", action="store_true", help="also accept text (default with no options)")
    resolve = commands.add_parser("answer", help="record an owner answer using the token on stdin")
    resolve.add_argument("id")
    choice = resolve.add_mutually_exclusive_group(required=True)
    choice.add_argument("--option", type=int, metavar="N")
    choice.add_argument("--text", help="answer text, or - to read after the token line")
    resolve.add_argument("--token", required=True, metavar="-", help="read the token from stdin, never argv")
    resolve.add_argument("--channel", choices=("terminal", "telegram", "desktop"), default="terminal")
    retry = commands.add_parser("deliver", help="retry undelivered answers at an empty agent prompt")
    retry.add_argument("--pending", action="store_true", required=True)
    listing = commands.add_parser("list", help="list recorded asks")
    listing.add_argument("--open", action="store_true")
    listing.add_argument("--json", action="store_true")
    show = commands.add_parser("show", help="show a question and its outcome")
    show.add_argument("id")
    show.add_argument("--json", action="store_true")
    commands.add_parser("cancel", help="cancel an open question").add_argument("id")
    args = parser.parse_args(raw)
    try:
        {"new": new, "answer": answer, "deliver": deliver_pending, "cancel": cancel,
         "list": report, "show": report}[args.command](args)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"agent-ask: {error}\n")
