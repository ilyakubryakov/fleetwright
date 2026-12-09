"""agent-ledger: a shared journal for local agents.

The SQLite database is <state>/ledger.db (override: AGENT_LEDGER_DB).
Read it with `query` or the built-in reports.

  agent-ledger import [--days N] [--usage-backfill]
  agent-ledger usage [--days N] [--by entry|agent|repo|model|day] [--top N] [--json]
  agent-ledger runs [--agent A] [--repo R] [--days N]
  agent-ledger calls [--decision denied|error|ok] [--repo R] [--days N] [--grep TEXT]
  agent-ledger query 'SELECT ...'      read-only SQL, JSON lines out
  agent-ledger finding add KIND REPO TEXT | list [--open] | resolve ID [--dismiss]
  agent-ledger eval record SUITE SCENARIO AGENT pass|fail [DETAIL]
  agent-ledger approval record KIND REF DECISION BY CHANNEL [NOTE]
  agent-ledger stats
"""
import argparse
import calendar
import fcntl
import glob
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from .config import settings, state_dir

HOME = Path.home()
DB = Path(os.environ.get("AGENT_LEDGER_DB", state_dir() / "ledger.db"))
# Main sessions and the subagent transcripts beside them (projects/<p>/<session>/subagents/*.jsonl).
CLAUDE_GLOB = os.environ.get("AGENT_LEDGER_CLAUDE", str(Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude") / "projects/*/**/*.jsonl"))
CODEX_GLOB = os.environ.get("AGENT_LEDGER_CODEX", str(Path(os.environ.get("CODEX_HOME") or HOME / ".codex") / "sessions/*/*/*/*.jsonl"))
AGY_HOME = Path(os.environ.get("AGY_HOME") or HOME / ".gemini" / "antigravity-cli")
AGY_GLOB = os.environ.get("AGENT_LEDGER_AGY", str(AGY_HOME / "brain/*/.system_generated/logs/transcript.jsonl"))
INPUT_LIMIT = 2000
TOKEN_COLUMNS = ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens")
# Integer twentieths keep the aggregation and ordering exact. Units are relative, not dollars.
UNIT_TICKS = "20*input_tokens + 25*cache_write_tokens + 2*cache_read_tokens + 100*output_tokens"
USAGE_GROUPS = {key: key for key in ("entry", "agent", "repo", "model")}
USAGE_GROUPS["day"] = "date(started, 'unixepoch', 'localtime')"
# A refusal is the tool result itself, not a command whose output mentions the word.
DENIED = re.compile(r"^\s*(<tool_use_error>)?\s*(Permission to use \S+ .{0,400}?has been denied|File is in a directory that is denied"
                    r"|The user doesn't want to proceed|The user rejected|This command requires approval|(PreToolUse:\S+ )?hook (error|blocked|denied)"
                    r"|exec command rejected|rejected by (the )?user|approval (was )?denied|sandbox denied"
                    r"|Permission denied for \S+|permission check failed|Blocked by hook)", re.I | re.S)
CODEX_FAILED = re.compile(r"^\s*(Exit code|Process exited with code)[: ]+[1-9]", re.I)
AGY_FAILED = re.compile(
    r"(?im)^(?:command exited with code [1-9]\d*\b|command failed to run:|encountered error in (?:tool|step) execution:|tool execution failed\b)")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY, agent TEXT NOT NULL, repo TEXT, session TEXT, model TEXT, entry TEXT,
        started REAL, ended REAL, calls INTEGER DEFAULT 0, denied INTEGER DEFAULT 0, source TEXT)""",
    """CREATE TABLE IF NOT EXISTS calls (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL, at REAL, tool TEXT, input TEXT,
        decision TEXT, detail TEXT, source TEXT)""",
    "CREATE INDEX IF NOT EXISTS calls_run ON calls(run_id)",
    "CREATE INDEX IF NOT EXISTS calls_at ON calls(at)",
    """CREATE TABLE IF NOT EXISTS approvals (
        id INTEGER PRIMARY KEY, at REAL, kind TEXT, ref TEXT, decision TEXT, by TEXT, channel TEXT, note TEXT, source TEXT)""",
    """CREATE TABLE IF NOT EXISTS asks (
        id TEXT PRIMARY KEY, created REAL NOT NULL, expires REAL NOT NULL,
        status TEXT NOT NULL, body TEXT NOT NULL, answer TEXT, answered_at REAL, delivery TEXT)""",
    """CREATE TABLE IF NOT EXISTS plans (
        id TEXT PRIMARY KEY, agent TEXT, repo TEXT, title TEXT, status TEXT, created REAL, updated REAL,
        hash TEXT, file TEXT, body TEXT)""",
    """CREATE TABLE IF NOT EXISTS plan_steps (
        plan_id TEXT, n INTEGER, command TEXT, hash TEXT, status TEXT, started REAL, ended REAL,
        output TEXT, verify TEXT, PRIMARY KEY (plan_id, n))""",
    """CREATE TABLE IF NOT EXISTS evals (
        id INTEGER PRIMARY KEY, at REAL, suite TEXT, scenario TEXT, agent TEXT, passed INTEGER, detail TEXT)""",
    """CREATE TABLE IF NOT EXISTS findings (
        id INTEGER PRIMARY KEY, at REAL, kind TEXT, repo TEXT, text TEXT, status TEXT DEFAULT 'open',
        key TEXT UNIQUE)""",
    "CREATE TABLE IF NOT EXISTS imports (path TEXT PRIMARY KEY, offset INTEGER, mtime REAL, mark TEXT)",
    # One row per Claude message id across all runs: resume and fork copy history into new
    # session files with the same message ids, so the first run that has it keeps its usage.
    """CREATE TABLE IF NOT EXISTS claude_usage_messages (
        message_id TEXT PRIMARY KEY, run_id TEXT NOT NULL) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS agy_usage_steps (
        run_id TEXT NOT NULL, step_index INTEGER NOT NULL,
        input_tokens INTEGER DEFAULT 0, cache_read_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
        PRIMARY KEY (run_id, step_index)) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS agy_pending (
        run_id TEXT PRIMARY KEY, calls TEXT NOT NULL) WITHOUT ROWID""",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)",
]
VERSION = "1"


def connect(readonly=False):
    if readonly:
        if not DB.exists():
            sys.exit("agent-ledger: no ledger yet (run agent-ledger import)")
        db = sqlite3.connect(f"{DB.resolve().as_uri()}?mode=ro", uri=True)
        db.execute("PRAGMA query_only=ON")
        # Readers may not attach (and so create) other database files.
        db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_PRAGMA)
                          else sqlite3.SQLITE_OK)
        return db
    if not DB.parent.exists():
        DB.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    db = sqlite3.connect(DB, timeout=30)
    os.chmod(DB, 0o600)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    for statement in SCHEMA:
        db.execute(statement)
    if "mark" not in {row[1] for row in db.execute("PRAGMA table_info(imports)")}:
        db.execute("ALTER TABLE imports ADD COLUMN mark TEXT")
    if "source" not in {row[1] for row in db.execute("PRAGMA table_info(approvals)")}:
        db.execute("ALTER TABLE approvals ADD COLUMN source TEXT")
    columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
    for column in TOKEN_COLUMNS:
        if column not in columns:
            db.execute(f"ALTER TABLE runs ADD COLUMN {column} INTEGER")
    agy_step_cols = {row[1] for row in db.execute("PRAGMA table_info(agy_usage_steps)")}
    for column in ("input_tokens", "cache_read_tokens", "output_tokens"):
        if column not in agy_step_cols:
            db.execute(f"ALTER TABLE agy_usage_steps ADD COLUMN {column} INTEGER DEFAULT 0")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='claude_usage_seen'").fetchone():
        # Recount Claude usage under the global message ids on the next import. The flag is
        # committed before the old table goes, and the recount itself clears the old totals,
        # so a stop anywhere in between still ends in one clean recount.
        db.execute("INSERT OR REPLACE INTO meta VALUES ('usage_recount', '1')")
        db.commit()
        db.execute("DROP TABLE claude_usage_seen")
    db.execute("INSERT OR IGNORE INTO meta VALUES ('version', ?)", (VERSION,))
    db.commit()
    return db


def stamp(value):
    if not value:
        return None
    try:
        return float(calendar.timegm(time.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return None


def clip(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:INPUT_LIMIT]


def result_text(content):
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content or "")


def exit_code(output):
    """Codex results carry exit codes as JSON: a whole result ({"exit_code": n} or its
    metadata) or, for exec scripts, one per command inside the text. The worst wins;
    a failed script counts as 1."""
    text = result_text(output) if isinstance(output, list) else output if isinstance(output, str) else json.dumps(output or {})
    if text.lstrip().startswith("Script failed"):
        return 1
    codes = [int(code) for code in re.findall(r'\\?"exit_code\\?"\s*:\s*(-?\d+)', text)]
    return max(codes, key=abs) if codes else None


def decision_of(text, is_error):
    if is_error and DENIED.match(text[:600]):
        return "denied"
    return "error" if is_error else "ok"


def token(usage, key):
    value = usage.get(key)
    return value if type(value) is int and value >= 0 else 0


def codex_usage(entry):
    payload = entry.get("payload") or {}
    if entry.get("type") != "event_msg" or payload.get("type") != "token_count":
        return None
    usage = (payload.get("info") or {}).get("total_token_usage")
    if not usage or "input_tokens" not in usage or "output_tokens" not in usage:
        return None
    input_tokens = token(usage, "input_tokens")
    cached = min(input_tokens, token(usage, "cached_input_tokens"))
    output = token(usage, "output_tokens")
    reasoning = token(usage, "reasoning_output_tokens")
    # Current logs include reasoning in output (total = input + output).
    # Add it only if the transcript explicitly accounts for it separately.
    if usage.get("total_tokens") == input_tokens + output + reasoning:
        output += reasoning
    return input_tokens - cached, 0, cached, output


def entries(lines):
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield entry


def complete_lines(path, cutoff):
    with open(path, "rb") as handle:
        if os.fstat(handle.fileno()).st_mtime >= cutoff:
            for line in handle:
                if line.endswith(b"\n"):
                    yield line.decode("utf-8", "replace")


def claude_run_id(session, subagent):
    return f"claude:{session}:subagent:{subagent}" if subagent else f"claude:{session}"


def codex_run_id(path):
    return f"codex:{Path(path).stem[-36:]}"


def agy_session_id(path):
    p = Path(path)
    if p.parent.name == "logs" and len(p.parents) >= 3:
        return p.parents[2].name
    return p.stem


def agy_run_id(path):
    return f"agy:{agy_session_id(path)}"


def file_uri_path(uri):
    if not isinstance(uri, str) or not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return unquote(parsed.path) or None
    return uri


def agy_metadata(paths):
    """Read conversation workspace/parent metadata from Antigravity's local SQLite summary DB and history."""
    meta = {}
    roots = set()
    for path in paths:
        p = Path(path)
        for parent in p.parents:
            if parent.name == "brain" and parent.parent.is_dir():
                roots.add(parent.parent)
                break
    if not roots and AGY_HOME.is_dir():
        roots.add(AGY_HOME)
    for root in sorted(roots):
        summary_db = root / "conversation_summaries.db"
        if summary_db.is_file():
            try:
                conn = sqlite3.connect(f"{summary_db.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
                try:
                    rows = conn.execute(
                        "SELECT conversation_id, workspace_uris, parent_conversation_id, app_data_dir FROM conversation_summaries"
                    ).fetchall()
                finally:
                    conn.close()
                for conv_id, uris_raw, parent_id, app_dir in rows:
                    repo = None
                    try:
                        uris = json.loads(uris_raw) if uris_raw else []
                        if isinstance(uris, list) and uris:
                            repo = file_uri_path(uris[0])
                    except ValueError:
                        pass
                    meta[conv_id] = {
                        "repo": repo,
                        "entry": "agy-subagent" if parent_id else (app_dir or "agy-cli"),
                    }
            except (OSError, sqlite3.Error):
                pass
        history = root / "history.jsonl"
        if history.is_file():
            try:
                for line in history.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    conv_id = item.get("conversationId")
                    workspace = item.get("workspace")
                    if conv_id and workspace:
                        current = meta.setdefault(conv_id, {"repo": None, "entry": "agy-cli"})
                        if not current.get("repo"):
                            current["repo"] = workspace
            except OSError:
                pass
    return meta


class Importer:
    def __init__(self, db):
        self.db = db

    def lines(self, path, cutoff, mark_suffix=""):
        stat = os.stat(path)
        if stat.st_mtime < cutoff:
            return None, None
        with open(path, "rb") as handle:
            head = hashlib.sha256(handle.read(4096)).hexdigest()[:16]
            # The file is the same one only if inode and first bytes match; a replaced or
            # rewritten transcript is read again from the start (call ids keep it idempotent).
            mark = f"{stat.st_ino}:{head}{mark_suffix}"
            row = self.db.execute("SELECT offset, mark FROM imports WHERE path=?", (path,)).fetchone()
            offset = row[0] if row and row[1] == mark and row[0] <= stat.st_size else 0
            if offset == stat.st_size:
                return None, None
            handle.seek(offset)
            data = handle.read()
        end = data.rfind(b"\n") + 1
        lines = [line for line in data[:end].decode("utf-8", "replace").split("\n") if line.strip()]
        return lines, (offset + end, stat.st_mtime, mark)

    def done(self, path, position):
        self.db.execute("INSERT OR REPLACE INTO imports (path, offset, mtime, mark) VALUES (?, ?, ?, ?)", (path, *position))

    def run(self, run_id, **fields):
        self.db.execute("INSERT OR IGNORE INTO runs (id, agent, source) VALUES (?, ?, 'import')", (run_id, fields["agent"]))
        for key in ("repo", "session", "model", "entry"):
            if fields.get(key):
                self.db.execute(f"UPDATE runs SET {key}=coalesce({key}, ?) WHERE id=?", (fields[key], run_id))
        if fields.get("at"):
            self.db.execute("UPDATE runs SET started=min(coalesce(started, ?), ?), ended=max(coalesce(ended, ?), ?) WHERE id=?",
                            (fields["at"],) * 4 + (run_id,))

    def call(self, call_id, run_id, at, tool, data, legacy_run=None):
        self.db.execute("INSERT OR IGNORE INTO calls (id, run_id, at, tool, input, decision, source) VALUES (?, ?, ?, ?, ?, 'pending', 'import')",
                        (call_id, run_id, at, tool, clip(data)))
        if legacy_run:
            self.db.execute("UPDATE calls SET run_id=? WHERE id=? AND run_id=?", (run_id, call_id, legacy_run))

    def result(self, call_id, text, is_error, decision=None):
        decision = decision or decision_of(text, is_error)
        self.db.execute("UPDATE calls SET decision=?, detail=? WHERE id=?", (decision, text[:300] if decision != "ok" else None, call_id))

    def claude_usage(self, run_id, message):
        usage, message_id = message.get("usage"), message.get("id")
        if not isinstance(usage, dict) or not usage or not message_id:
            return False
        new = self.db.execute("INSERT OR IGNORE INTO claude_usage_messages VALUES (?, ?)", (message_id, run_id)).rowcount
        if new:
            keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
            changes = ", ".join(f"{key}=coalesce({key}, 0)+?" for key in TOKEN_COLUMNS)
            self.db.execute(f"UPDATE runs SET {changes} WHERE id=?", (*[token(usage, key) for key in keys], run_id))
        return bool(new)

    def set_usage(self, run_id, usage):
        changes = ", ".join(f"{key}=?" for key in TOKEN_COLUMNS)
        self.db.execute(f"UPDATE runs SET {changes} WHERE id=?", (*usage, run_id))

    def agy_usage(self, run_id, step_index, entry):
        if type(step_index) is not int or step_index < 0:
            return False
        if not any(key in entry for key in ("input_tokens", "cache_read_tokens", "output_tokens")):
            return False
        values = (token(entry, "input_tokens"), token(entry, "cache_read_tokens"), token(entry, "output_tokens"))
        prev = self.db.execute(
            "SELECT input_tokens, cache_read_tokens, output_tokens FROM agy_usage_steps WHERE run_id=? AND step_index=?",
            (run_id, step_index)).fetchone()
        if prev is not None:
            old = tuple(int(v or 0) for v in prev)
            merged = tuple(max(o, n) for o, n in zip(old, values))
            if merged == old:
                return False
            self.db.execute(
                "UPDATE agy_usage_steps SET input_tokens=?, cache_read_tokens=?, output_tokens=? WHERE run_id=? AND step_index=?",
                (*merged, run_id, step_index))
        else:
            self.db.execute(
                "INSERT INTO agy_usage_steps (run_id, step_index, input_tokens, cache_read_tokens, output_tokens) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, step_index, *values))
        totals = self.db.execute(
            "SELECT coalesce(sum(input_tokens), 0), 0, coalesce(sum(cache_read_tokens), 0), coalesce(sum(output_tokens), 0) "
            "FROM agy_usage_steps WHERE run_id=?", (run_id,)).fetchone()
        self.set_usage(run_id, totals)
        return True

    def sync_agy_meta(self, run_id, conv_id, info):
        if info.get("repo"):
            self.db.execute("UPDATE runs SET repo=coalesce(repo, ?) WHERE id=?", (info["repo"], run_id))
        if conv_id:
            self.db.execute("UPDATE runs SET session=coalesce(session, ?) WHERE id=?", (conv_id, run_id))
        if info.get("entry") == "agy-subagent":
            self.db.execute("UPDATE runs SET entry='agy-subagent' WHERE id=?", (run_id,))

    def agy(self, path, cutoff, meta):
        conv_id = agy_session_id(path)
        run_id = agy_run_id(path)
        info = meta.get(conv_id) or {}
        prev_import = self.db.execute("SELECT offset, mark FROM imports WHERE path=?", (path,)).fetchone()
        lines, position = self.lines(path, cutoff)
        if lines is None:
            self.sync_agy_meta(run_id, conv_id, info)
            return 0
        count = 0
        resuming = bool(prev_import and prev_import[1] == position[2] and 0 < prev_import[0] <= position[0])
        pending, active_step = [], -1
        if resuming:
            row = self.db.execute("SELECT calls FROM agy_pending WHERE run_id=?", (run_id,)).fetchone()
            if row:
                try:
                    loaded = json.loads(row[0])
                    if isinstance(loaded, dict):
                        if type(loaded.get("step")) is int:
                            active_step = loaded["step"]
                        if isinstance(loaded.get("calls"), list):
                            pending = [cid for cid in loaded["calls"] if isinstance(cid, str)]
                    elif isinstance(loaded, list):
                        pending = [cid for cid in loaded if isinstance(cid, str)]
                except ValueError:
                    pending, active_step = [], -1
        for entry in entries(lines):
            at = stamp(entry.get("created_at"))
            kind = entry.get("type")
            step_index = entry.get("step_index")
            strictly_newer = type(step_index) is not int or step_index > active_step
            if kind == "PLANNER_RESPONSE":
                self.run(run_id, agent="agy", repo=info.get("repo"), session=conv_id,
                         model=entry.get("model"), entry=info.get("entry") or "agy-cli", at=at)
                self.agy_usage(run_id, step_index, entry)
                tcalls = [tc for tc in (entry.get("tool_calls") or []) if isinstance(tc, dict)]
                if strictly_newer:
                    if type(step_index) is int:
                        active_step = step_index
                    pending = []
                    for idx, tc in enumerate(tcalls):
                        call_id = f"{run_id}:s{step_index}:t{idx}"
                        self.call(call_id, run_id, at, tc.get("name"), tc.get("args"))
                        pending.append(call_id)
                        count += 1
                elif step_index == active_step and tcalls and not pending:
                    for idx, tc in enumerate(tcalls):
                        call_id = f"{run_id}:s{step_index}:t{idx}"
                        self.call(call_id, run_id, at, tc.get("name"), tc.get("args"))
                        pending.append(call_id)
                        count += 1
            elif kind == "USER_INPUT":
                self.run(run_id, agent="agy", repo=info.get("repo"), session=conv_id,
                         entry=info.get("entry") or "agy-cli", at=at)
                if strictly_newer:
                    if type(step_index) is int:
                        active_step = step_index
                    pending = []
            elif pending and entry.get("source") == "MODEL":
                call_id = pending.pop(0)
                content = str(entry.get("content") or "")
                body = re.sub(r"^(?:Created At|Completed At):[^\n]*\n", "", content, flags=re.M)
                status = str(entry.get("status") or "").upper()
                if DENIED.match(body[:600]):
                    decision = "denied"
                elif status in ("ERROR", "FAILED", "CANCELED") or entry.get("error") or AGY_FAILED.search(body[:2000]):
                    decision = "error"
                else:
                    decision = "ok"
                self.result(call_id, body, decision != "ok", decision)
        self.sync_agy_meta(run_id, conv_id, info)
        self.db.execute("INSERT OR REPLACE INTO agy_pending (run_id, calls) VALUES (?, ?)",
                        (run_id, json.dumps({"step": active_step, "calls": pending})))
        self.done(path, position)
        return count

    def claude(self, path, cutoff):
        subagent = Path(path).stem if Path(path).parent.name == "subagents" else None
        # Older imports attached subagent calls to the parent. Replay these files once.
        lines, position = self.lines(path, cutoff, ":subagent-v1" if subagent else "")
        if lines is None:
            return 0
        count = 0
        for entry in entries(lines):
            session = entry.get("sessionId")
            if not session or entry.get("type") not in ("assistant", "user"):
                continue
            run_id = claude_run_id(session, subagent)
            at = stamp(entry.get("timestamp"))
            message = entry.get("message") or {}
            self.run(run_id, agent="claude", repo=entry.get("cwd"), session=subagent or session, at=at,
                     model=message.get("model") if entry["type"] == "assistant" else None, entry=entry.get("entrypoint"))
            if entry["type"] == "assistant":
                self.claude_usage(run_id, message)
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    self.call(f"claude:{block.get('id')}", run_id, at, block.get("name"), block.get("input"),
                              claude_run_id(session, None) if subagent else None)
                    count += 1
                elif block.get("type") == "tool_result":
                    self.result(f"claude:{block.get('tool_use_id')}", result_text(block.get("content")), bool(block.get("is_error")))
        self.done(path, position)
        return count

    def codex(self, path, cutoff):
        lines, position = self.lines(path, cutoff)
        if lines is None:
            return 0
        run_id = codex_run_id(path)
        count = 0
        usage = None
        for entry in entries(lines):
            payload = entry.get("payload") or {}
            at = stamp(entry.get("timestamp"))
            kind = payload.get("type")
            if entry.get("type") == "session_meta":
                self.run(run_id, agent="codex", repo=payload.get("cwd"), session=payload.get("id"), at=at,
                         entry=payload.get("originator") or payload.get("source"))
            elif entry.get("type") == "turn_context":
                self.run(run_id, agent="codex", repo=payload.get("cwd"), model=payload.get("model"), at=at)
            elif kind == "thread_settings_applied":
                self.run(run_id, agent="codex", model=(payload.get("thread_settings") or {}).get("model"), at=at)
            elif kind == "token_count":
                latest = codex_usage(entry)
                if latest is not None:
                    usage = latest
                    self.run(run_id, agent="codex", at=at)
            elif kind in ("function_call", "custom_tool_call", "local_shell_call"):
                self.run(run_id, agent="codex", at=at)
                data = payload.get("arguments") or payload.get("input") or payload.get("action")
                self.call(f"{run_id}:{payload.get('call_id') or payload.get('id')}", run_id, at, payload.get("name") or kind, data)
                count += 1
            elif kind in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                output = payload.get("output")
                text = result_text(output) if not isinstance(output, dict) else json.dumps(output)[:2000]
                code = exit_code(output)
                decision = ("denied" if DENIED.match(text[:600]) else
                            "error" if (code not in (None, 0)) or (code is None and CODEX_FAILED.match(text)) else "ok")
                self.result(f"{run_id}:{payload.get('call_id')}", text, decision != "ok", decision)
        if usage is not None:
            self.set_usage(run_id, usage)
        self.done(path, position)
        return count

    def claude_run_ids(self, paths):
        found = set()
        for path in paths:
            subagent = Path(path).stem if Path(path).parent.name == "subagents" else None
            for entry in entries(complete_lines(path, 0)):
                if entry.get("type") == "assistant" and entry.get("sessionId"):
                    found.add(claude_run_id(entry["sessionId"], subagent))
        return found

    def usage_backfill(self, claude_paths, codex_paths, cutoff, agy_paths=()):
        """Only usage for existing runs; never advances the regular import offsets."""
        runs = {run_id for (run_id,) in self.db.execute("SELECT id FROM runs")}
        updated = {"claude_runs": set(), "codex_runs": set(), "agy_runs": set()}
        for path in claude_paths:
            subagent = Path(path).stem if Path(path).parent.name == "subagents" else None
            for entry in entries(complete_lines(path, cutoff)):
                if entry.get("type") == "assistant" and entry.get("sessionId"):
                    run_id = claude_run_id(entry["sessionId"], subagent)
                    if run_id in runs and self.claude_usage(run_id, entry.get("message") or {}):
                        updated["claude_runs"].add(run_id)
        for path in codex_paths:
            run_id = codex_run_id(path)
            if run_id not in runs:
                continue
            usage = None
            for entry in entries(complete_lines(path, cutoff)):
                latest = codex_usage(entry)
                if latest is not None:
                    usage = latest
            if usage is not None:
                self.set_usage(run_id, usage)
                updated["codex_runs"].add(run_id)
        for path in agy_paths:
            run_id = agy_run_id(path)
            if run_id not in runs:
                continue
            for entry in entries(complete_lines(path, cutoff)):
                if entry.get("type") == "PLANNER_RESPONSE" and self.agy_usage(run_id, entry.get("step_index"), entry):
                    updated["agy_runs"].add(run_id)
        return {key: len(value) for key, value in updated.items()}

    def totals(self):
        self.db.execute("""UPDATE runs SET calls=(SELECT count(*) FROM calls WHERE run_id=runs.id),
                           denied=(SELECT count(*) FROM calls WHERE run_id=runs.id AND decision='denied')""")


def writer_lock():
    """One writer at a time: importers would race on the saved offsets and migrations."""
    if not DB.parent.exists():
        DB.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = open(DB.with_name("write.lock"), "w", opener=lambda name, flags: os.open(name, flags, 0o600))
    os.fchmod(lock.fileno(), 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def started_of(path):
    """Sort key: originals before copies, then by first timestamp. A copy holds history
    of another session (a fork or resume: "forkedFrom", or lines whose sessionId is not
    the file's own; subagent transcripts too), and keeps the original's timestamps, so
    time alone cannot order them."""
    copy, first = Path(path).parent.name == "subagents", None
    try:
        with open(path, "rb") as handle:
            for _, line in zip(range(50), handle):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                if "forkedFrom" in entry or (entry.get("sessionId") and entry["sessionId"] != Path(path).stem):
                    copy = True
                first = first or stamp(entry.get("timestamp"))
        return (copy, first or os.stat(path).st_mtime)
    except OSError:
        return (copy, 0)


def cmd_import(args):
    lock = writer_lock()
    db = connect()
    importer = Importer(db)
    cutoff = time.time() - args.days * 86400
    # Oldest session first (by its first timestamp, not mtime: an original continued after a
    # fork is modified later), so copied messages stay with the original run.
    claude_paths = sorted(glob.glob(CLAUDE_GLOB, recursive=True), key=started_of)
    codex_paths = glob.glob(CODEX_GLOB)
    agy_paths = sorted(glob.glob(AGY_GLOB, recursive=True))
    if db.execute("SELECT 1 FROM meta WHERE key='usage_recount'").fetchone():
        # Only runs whose transcripts are still on disk are recounted: Claude Code prunes old
        # transcripts, and their earlier totals must stay.
        present = importer.claude_run_ids(claude_paths)
        clear = ", ".join(f"{c}=NULL" for c in TOKEN_COLUMNS)
        for run_id in present:
            db.execute("DELETE FROM claude_usage_messages WHERE run_id=?", (run_id,))
            db.execute(f"UPDATE runs SET {clear} WHERE id=?", (run_id,))
        importer.usage_backfill(claude_paths, [], 0)
        db.execute("DELETE FROM meta WHERE key='usage_recount'")
        db.commit()
    if args.usage_backfill:
        result = importer.usage_backfill(claude_paths, codex_paths, cutoff, agy_paths)
        db.commit()
        snapshot(db)
        print(json.dumps(result))
        return
    claude = sum(importer.claude(path, cutoff) for path in claude_paths)
    db.commit()
    codex = sum(importer.codex(path, cutoff) for path in codex_paths)
    db.commit()
    meta = agy_metadata(agy_paths) if agy_paths else {}
    agy = sum(importer.agy(path, cutoff, meta) for path in agy_paths)
    importer.totals()
    db.commit()
    snapshot(db)
    print(json.dumps({"claude_calls": claude, "codex_calls": codex, "agy_calls": agy}))


def snapshot(db):
    """Keep a consistent local copy of the live WAL database, at most once an hour."""
    target = DB.with_name(DB.stem + ".snapshot.db")
    now = time.time()
    prefix = f".{DB.stem}.snapshot-"
    # Callers hold the writer lock. Reap old partial copies left by killed writers
    # even when the last successful snapshot is still fresh.
    for partial in DB.parent.iterdir():
        if partial.name.startswith(prefix):
            try:
                info = partial.lstat()
                if stat.S_ISREG(info.st_mode) and now - info.st_mtime >= 3600:
                    partial.unlink()
            except FileNotFoundError:
                pass
    if target.exists():
        target.chmod(0o600)
        if now - target.stat().st_mtime < 3600:
            return
    # SQLite accepts an existing empty file. Make it private before it writes any data.
    fd, filename = tempfile.mkstemp(prefix=prefix, dir=DB.parent)
    partial = Path(filename)
    try:
        os.fchmod(fd, 0o600)
        os.close(fd)
        db.execute("VACUUM INTO ?", (str(partial),))
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def since(days):
    return time.time() - days * 86400


def table(rows, names):
    for row in rows:
        print(json.dumps(dict(zip(names, row)), ensure_ascii=False))


def has_usage(db):
    columns = db.execute("SELECT * FROM runs LIMIT 0").description
    return set(TOKEN_COLUMNS).issubset(col[0] for col in columns)


def usage_rows(db, cutoff, group, top=None):
    where = "WHERE started >= ? AND input_tokens IS NOT NULL"
    if top is None:
        key = USAGE_GROUPS[group]
        fields = ", ".join(f"SUM({column}) AS {column}" for column in TOKEN_COLUMNS)
        cursor = db.execute(f"""SELECT COALESCE({key}, '(unknown)') AS {group}, count(*) AS runs,
                               {fields}, SUM({UNIT_TICKS}) / 20.0 AS units
                               FROM runs {where} GROUP BY 1 ORDER BY SUM({UNIT_TICKS}) DESC, 1""", (cutoff,))
    else:
        cursor = db.execute(f"""SELECT id, agent, session, repo, model, entry,
                               datetime(started, 'unixepoch', 'localtime') AS started, {', '.join(TOKEN_COLUMNS)},
                               ({UNIT_TICKS}) / 20.0 AS units
                               FROM runs {where} ORDER BY ({UNIT_TICKS}) DESC, id LIMIT ?""", (cutoff, top))
    names = [col[0] for col in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def cmd_usage(args):
    db = connect(readonly=True)
    if not has_usage(db):
        sys.exit("agent-ledger: usage schema missing (run agent-ledger import --usage-backfill)")
    rows = usage_rows(db, since(args.days), args.by, args.top)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
    elif rows:
        names = list(rows[0])
        print("\t".join(names))
        for row in rows:
            print("\t".join(f"{row[key]:.2f}" if key == "units" else str(row[key] if row[key] is not None else "?")
                            for key in names))
    else:
        print("No usage recorded for this period.")


def cmd_runs(args):
    db = connect(readonly=True)
    sql = "SELECT id, agent, repo, model, datetime(started,'unixepoch','localtime'), calls, denied FROM runs WHERE started >= ?"
    params = [since(args.days)]
    if args.agent:
        sql += " AND agent=?"; params.append(args.agent)
    if args.repo:
        sql += " AND repo LIKE ?"; params.append(f"%{args.repo}%")
    table(db.execute(sql + " ORDER BY started DESC LIMIT ?", params + [args.limit]),
          ["id", "agent", "repo", "model", "started", "calls", "denied"])


def cmd_calls(args):
    db = connect(readonly=True)
    sql = """SELECT datetime(c.at,'unixepoch','localtime'), r.agent, r.repo, c.tool, c.decision, substr(c.input,1,300), c.detail
             FROM calls c JOIN runs r ON r.id=c.run_id WHERE c.at >= ?"""
    params = [since(args.days)]
    if args.decision:
        sql += " AND c.decision=?"; params.append(args.decision)
    if args.repo:
        sql += " AND r.repo LIKE ?"; params.append(f"%{args.repo}%")
    if args.grep:
        sql += " AND c.input LIKE ?"; params.append(f"%{args.grep}%")
    table(db.execute(sql + " ORDER BY c.at DESC LIMIT ?", params + [args.limit]),
          ["at", "agent", "repo", "tool", "decision", "input", "detail"])


def cmd_query(args):
    db = connect(readonly=True)
    cursor = db.execute(args.sql)
    table(cursor.fetchmany(args.limit), [d[0] for d in cursor.description or []])


def cmd_finding(args):
    lock = writer_lock()
    db = connect()
    if args.action == "add":
        kind, repo, text = args.rest[:3]
        key = f"{kind}|{repo}|{text}"
        db.execute("INSERT INTO findings (at, kind, repo, text, key) VALUES (?, ?, ?, ?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET at=excluded.at, "
                   "status=CASE WHEN status='resolved' THEN 'open' ELSE status END", (time.time(), kind, repo, text, key))
    elif args.action == "resolve":
        db.execute("UPDATE findings SET status=? WHERE id=?", ("dismissed" if args.dismiss else "resolved", int(args.rest[0])))
    else:
        rows = db.execute("SELECT id, datetime(at,'unixepoch','localtime'), kind, repo, text, status FROM findings"
                          + (" WHERE status='open'" if args.open else "") + " ORDER BY at DESC")
        table(rows, ["id", "at", "kind", "repo", "text", "status"])
    db.commit()
    if args.action != "list":
        snapshot(db)


def cmd_eval(args):
    lock = writer_lock()
    db = connect()
    suite, scenario, agent, verdict, *detail = args.rest
    if verdict not in ("pass", "fail"):
        sys.exit("agent-ledger: verdict is pass or fail")
    if detail == ["-"]:
        detail = [sys.stdin.read()]
    db.execute("INSERT INTO evals (at, suite, scenario, agent, passed, detail) VALUES (?, ?, ?, ?, ?, ?)",
               (time.time(), suite, scenario, agent, verdict == "pass", " ".join(detail)[:4000]))
    db.commit()
    snapshot(db)


def cmd_approval(args):
    kind, ref, decision, by, channel, *note = args.rest
    if kind.casefold() in {"plan", "ask"}:
        sys.exit(f"agent-ledger: use agent-{kind.casefold()} to record {kind.casefold()} decisions")
    lock = writer_lock()
    db = connect()
    db.execute("INSERT INTO approvals (at, kind, ref, decision, by, channel, note, source) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual')",
               (time.time(), kind, ref, decision, by, channel, " ".join(note)[:2000]))
    db.commit()
    snapshot(db)


def cmd_summary(args):
    """One JSON for the dashboard: open plans, recent approvals, refused
    calls this week, the last post-update scenario run and open findings. Read-only."""
    out = {"plans": [], "approvals": [], "denied": [], "findings": [], "smoke": None, "evals": None,
           "usage": {"days": 7, "by_agent": {}, "top": None}, "asks": []}
    try:
        out["smoke"] = json.loads(DB.with_name("smoke.json").read_text())
    except (OSError, ValueError):
        pass
    if not DB.exists():
        print(json.dumps(out)); return
    db = connect(readonly=True)
    def q(sql, *params):
        cursor = db.execute(sql, params)
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]
    week = time.time() - 7 * 86400
    db.execute("BEGIN")  # one snapshot: a plan and its approval are read from the same moment
    out["plans"] = q("""SELECT id, title, status, created FROM plans
                        WHERE status IN ('proposed', 'approved', 'running') OR updated >= ?
                        ORDER BY status IN ('proposed', 'approved', 'running') DESC, created DESC LIMIT 8""", week)
    # Summary is read-only and also supports ledgers not yet migrated by a writer.
    has_source = any(col[0] == "source" for col in db.execute("SELECT * FROM approvals LIMIT 0").description)
    source = "coalesce(source, 'unknown')" if has_source else "'unknown'"
    include = "kind = 'plan'"
    if has_source and not settings().get("ledger", {}).get("summary_plan_only", False):
        include += " OR source = 'manual'"
    out["approvals"] = q(f"""SELECT at, kind, ref, decision, channel, {source} AS source
                             FROM approvals WHERE {include} ORDER BY at DESC LIMIT 6""")
    if q("SELECT name FROM sqlite_master WHERE type='table' AND name='asks'"):
        out["asks"] = q("""SELECT id, created, status FROM asks WHERE status='open' AND expires>?
                          ORDER BY created DESC LIMIT 8""", time.time())
    out["denied"] = q("""SELECT r.repo AS repo, count(*) AS n FROM calls c JOIN runs r ON r.id = c.run_id
                         WHERE c.decision = 'denied' AND c.at >= ? GROUP BY r.repo ORDER BY n DESC LIMIT 6""", week)
    out["findings"] = q("SELECT id, kind, repo, text, at FROM findings WHERE status = 'open' ORDER BY at DESC LIMIT 8")
    out["findings_open"] = q("SELECT count(*) AS n FROM findings WHERE status = 'open'")[0]["n"]
    out["denied_repos"] = q("""SELECT count(DISTINCT coalesce(r.repo, '?')) AS n FROM calls c JOIN runs r ON r.id = c.run_id
                               WHERE c.decision = 'denied' AND c.at >= ?""", week)[0]["n"]
    latest = q("""SELECT suite, scenario, passed FROM evals e WHERE id = (SELECT max(id) FROM evals
                  WHERE suite = e.suite AND scenario = e.scenario)""")
    out["evals"] = {"total": len(latest), "failing": [f"{r['suite']}/{r['scenario']}" for r in latest if not r["passed"]]}
    if has_usage(db):
        top = usage_rows(db, week, "agent", 1)
        out["usage"]["by_agent"] = {row["agent"]: row["units"] for row in usage_rows(db, week, "agent")}
        out["usage"]["top"] = top[0] if top else None
    print(json.dumps(out, ensure_ascii=False))


def cmd_stats(args):
    db = connect(readonly=True)
    for name in ("runs", "calls", "approvals", "plans", "evals", "findings"):
        print(f"{name}: {db.execute(f'SELECT count(*) FROM {name}').fetchone()[0]}")
    for row in db.execute("SELECT decision, count(*) FROM calls GROUP BY decision"):
        print(f"calls {row[0]}: {row[1]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("import"); p.add_argument("--days", type=float, default=36500)
    p.add_argument("--usage-backfill", action="store_true", help="rescan usage for existing runs without changing calls or offsets")
    p.set_defaults(func=cmd_import)
    p = sub.add_parser("usage", description="Lifetime usage of runs started in the period, ranked by relative units (not dollars).")
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--by", choices=USAGE_GROUPS, default="entry")
    p.add_argument("--top", type=int, help="show this many sessions instead of grouped totals")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_usage)
    p = sub.add_parser("runs"); p.add_argument("--agent"); p.add_argument("--repo"); p.add_argument("--days", type=float, default=7)
    p.add_argument("--limit", type=int, default=50); p.set_defaults(func=cmd_runs)
    p = sub.add_parser("calls"); p.add_argument("--decision"); p.add_argument("--repo"); p.add_argument("--grep")
    p.add_argument("--days", type=float, default=7); p.add_argument("--limit", type=int, default=100); p.set_defaults(func=cmd_calls)
    p = sub.add_parser("query"); p.add_argument("sql"); p.add_argument("--limit", type=int, default=500); p.set_defaults(func=cmd_query)
    p = sub.add_parser("finding"); p.add_argument("action", choices=["add", "list", "resolve"]); p.add_argument("rest", nargs="*")
    p.add_argument("--open", action="store_true"); p.add_argument("--dismiss", action="store_true"); p.set_defaults(func=cmd_finding)
    p = sub.add_parser("eval"); p.add_argument("action", choices=["record"]); p.add_argument("rest", nargs="+"); p.set_defaults(func=cmd_eval)
    p = sub.add_parser("approval"); p.add_argument("action", choices=["record"]); p.add_argument("rest", nargs="+"); p.set_defaults(func=cmd_approval)
    p = sub.add_parser("stats"); p.set_defaults(func=cmd_stats)
    p = sub.add_parser("summary"); p.set_defaults(func=cmd_summary)
    args = parser.parse_args()
    if args.command == "usage" and args.top is not None and args.top < 1:
        parser.error("--top must be positive")
    args.func(args)


if __name__ == "__main__":
    main()
