from contextlib import closing
from datetime import datetime, timezone
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "bin/agent-ledger"


class AgentLedger(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "claude/p").mkdir(parents=True)
        (self.root / "codex/2026/11/29").mkdir(parents=True)
        (self.root / "agy/brain").mkdir(parents=True)
        self.env = {**os.environ, "AGENT_LEDGER_DB": str(self.root / "state/ledger.db"),
                    "FLEETWRIGHT_CONFIG": str(self.root / "missing.toml"),
                    "XDG_STATE_HOME": str(self.root / "xdg-state"),
                    "AGENT_LEDGER_CLAUDE": str(self.root / "claude/*/**/*.jsonl"),
                    "AGENT_LEDGER_CODEX": str(self.root / "codex/*/*/*/*.jsonl"),
                    "AGENT_LEDGER_AGY": str(self.root / "agy/brain/*/.system_generated/logs/transcript.jsonl")}

    def run_tool(self, *args, check=True):
        result = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=self.env,
                                stdin=subprocess.DEVNULL, timeout=15)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def write(self, path, entries, mode="w"):
        with open(path, mode) as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")

    def claude_turn(self, tool_id, command, result, is_error=False, ts=None):
        base = {"sessionId": "s1", "cwd": "/repo/sample-alpha", "timestamp": ts or datetime.now(timezone.utc).isoformat(), "entrypoint": "sdk-cli"}
        return [
            {**base, "type": "assistant", "message": {"model": "claude-x", "content": [
                {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": command}}]}},
            {**base, "type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": result, "is_error": is_error}]}},
        ]

    def rows(self, sql):
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db:
            return db.execute(sql).fetchall()

    def test_help_names_the_configured_state_location(self):
        help_text = self.run_tool("--help").stdout
        self.assertIn("<state>/ledger.db", help_text)
        self.assertIn("AGENT_LEDGER_DB", help_text)
        self.assertNotIn("owner decision", help_text)
        self.assertNotIn("~/.local/state/agents", help_text)

    def test_cli_writes_private_ledger_snapshot_and_lock(self):
        self.env.pop("AGENT_LEDGER_DB")
        state = self.root / "xdg-state/fleetwright"
        state.mkdir(parents=True)
        state.chmod(0o755)
        self.run_tool("finding", "add", "check", "sample", "fixture")
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        for name in ("write.lock", "ledger.db", "ledger.snapshot.db"):
            self.assertEqual(stat.S_IMODE((state / name).stat().st_mode), 0o600)
        with closing(sqlite3.connect(state / "ledger.snapshot.db")) as db:
            self.assertEqual(db.execute("SELECT text FROM findings").fetchall(), [("fixture",)])

    def test_snapshot_reaps_old_partial_copies_even_when_current_snapshot_is_fresh(self):
        self.run_tool("finding", "add", "check", "sample", "first")
        state = Path(self.env["AGENT_LEDGER_DB"]).parent
        current = state / "ledger.snapshot.db"
        original_mtime = current.stat().st_mtime_ns
        stale = state / ".ledger.snapshot-stale"
        fresh = state / ".ledger.snapshot-recent"
        unrelated = state / ".other.snapshot-stale"
        for path in (stale, fresh, unrelated):
            path.write_bytes(b"fixture")
        old = time.time() - 3700
        for path in (stale, unrelated):
            os.utime(path, (old, old))
        self.run_tool("finding", "add", "check", "sample", "second")
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(current.stat().st_mtime_ns, original_mtime)

    def test_manual_approvals_are_labeled_and_cannot_claim_plan_kind(self):
        rejected = self.run_tool("approval", "record", "plan", "sample", "approved", "owner", "terminal",
                                 check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("use agent-plan", rejected.stderr)
        self.run_tool("approval", "record", "release", "sample", "reviewed", "operator", "terminal")
        self.assertEqual(self.rows("SELECT kind, source FROM approvals"), [("release", "manual")])
        summary = json.loads(self.run_tool("summary").stdout)
        self.assertEqual(summary["approvals"][0]["source"], "manual")

    def test_summary_reads_legacy_approvals_without_attributing_them(self):
        self.run_tool("import")
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db, db:
            db.execute("DROP TABLE approvals")
            db.execute("CREATE TABLE approvals (id, at, kind, ref, decision, by, channel, note)")
            db.execute("INSERT INTO approvals VALUES (1, 0, 'plan', 'old', 'approved', 'owner', 'terminal', '')")
        summary = json.loads(self.run_tool("summary").stdout)
        self.assertEqual(summary["approvals"][0]["source"], "unknown")
        self.run_tool("approval", "record", "release", "sample", "reviewed", "operator", "terminal")
        self.assertEqual(self.rows("SELECT source FROM approvals ORDER BY at"), [(None,), ("manual",)])

    def test_plan_only_summary_filters_before_limiting_approvals(self):
        self.run_tool("import")
        # A legacy writer can still insert a plan approval by its named columns.
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db, db:
            db.execute("INSERT INTO approvals (at, kind, ref, decision, by, channel) "
                       "VALUES (0, 'plan', 'old', 'approved', 'owner', 'terminal')")
            db.executemany("INSERT INTO approvals (at, kind, ref, source) VALUES (?, 'release', ?, 'manual')",
                           [(i + 1, str(i)) for i in range(6)])
        summary = json.loads(self.run_tool("summary").stdout)
        self.assertEqual([row["kind"] for row in summary["approvals"]], ["release"] * 6)
        Path(self.env["FLEETWRIGHT_CONFIG"]).write_text("[ledger]\nsummary_plan_only = true\n")
        summary = json.loads(self.run_tool("summary").stdout)
        self.assertEqual(summary["approvals"], [{"at": 0.0, "kind": "plan", "ref": "old",
                         "decision": "approved", "channel": "terminal", "source": "unknown"}])

    def test_import_status_for_existing_schedulers(self):
        self.assertEqual(json.loads(self.run_tool("import").stdout), {"claude_calls": 0, "codex_calls": 0, "agy_calls": 0})
        self.env["AGENT_LEDGER_DB"] = str(self.root / "state")
        self.assertEqual(self.run_tool("import", check=False).returncode, 1)

    def claude_usage(self, msg, tokens, tool="t1", session="s1"):
        entry = self.claude_turn(tool, "uptime", "ok", ts=datetime.now(timezone.utc).isoformat())[0]
        entry["sessionId"] = session
        entry["message"].update(id=msg, usage=dict(zip(
            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"), tokens)))
        return entry

    def codex_usage(self, input_tokens, cache, output, reasoning, total):
        return {"timestamp": datetime.now(timezone.utc).isoformat(), "type": "event_msg",
                "payload": {"type": "token_count", "info": {"total_token_usage": {
                    "input_tokens": input_tokens, "cached_input_tokens": cache,
                    "output_tokens": output, "reasoning_output_tokens": reasoning, "total_tokens": total}}}}

    def test_usage_dedupes_interleaved_blocks_and_keeps_subagents_separate(self):
        path = self.root / "claude/p/s1.jsonl"
        first = self.claude_usage("m1", (11, 12, 13, 14))
        repeat = {**first, "message": {**first["message"], "content": [{"type": "text", "text": "another block"}]}}
        self.write(path, [first, self.claude_usage("m2", (21, 22, 23, 24), "t2")])
        self.run_tool("import")
        # A non-adjacent duplicate crosses the incremental offset.
        self.write(path, [repeat], mode="a")
        sub = path.parent / "s1/subagents/agent-child.jsonl"
        sub.parent.mkdir(parents=True)
        self.write(sub, [self.claude_usage("m3", (1, 2, 3, 4), "subtool")])
        self.run_tool("import")
        self.assertEqual(self.rows("""SELECT id, input_tokens, cache_write_tokens, cache_read_tokens, output_tokens, calls
                                      FROM runs ORDER BY id"""),
                         [("claude:s1", 32, 34, 36, 38, 2), ("claude:s1:subagent:agent-child", 1, 2, 3, 4, 1)])

    def test_codex_uses_last_complete_cumulative_value(self):
        path = self.root / "codex/2026/11/29/rollout-2026-11-29T12-00-00-00000000-0000-4000-8000-000000000001.jsonl"
        self.write(path, [self.codex_usage(100, 10, 20, 5, 120), self.codex_usage(250, 50, 40, 8, 290)])
        self.run_tool("import")
        row = "SELECT input_tokens, cache_write_tokens, cache_read_tokens, output_tokens FROM runs"
        self.assertEqual(self.rows(row), [(200, 0, 50, 40)])
        with path.open("a") as out:
            out.write(json.dumps(self.codex_usage(500, 300, 70, 10, 580)))
        self.run_tool("import")
        self.run_tool("import", "--usage-backfill")
        self.assertEqual(self.rows(row), [(200, 0, 50, 40)])
        with path.open("a") as out:
            out.write('\n' + json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": None}}) + '\n')
        self.run_tool("import")
        self.assertEqual(self.rows(row), [(200, 0, 300, 80)])

    def test_forked_session_copy_is_counted_once(self):
        # A resumed or forked session file repeats the parent's message ids.
        self.write(self.root / "claude/p/s1.jsonl", [self.claude_usage("same", (1, 2, 3, 4))])
        self.write(self.root / "claude/p/forked.jsonl", [self.claude_usage("same", (1, 2, 3, 4), session="forked"),
                                                          self.claude_usage("own", (10, 0, 0, 0), "t2", session="forked")])
        self.run_tool("import")
        total = self.rows("SELECT sum(input_tokens), sum(cache_write_tokens), sum(cache_read_tokens), sum(output_tokens) FROM runs")
        self.assertEqual(total, [(11, 2, 3, 4)])

    def test_interrupted_migration_still_recounts_once(self):
        # A stop after dropping the old table must not double the totals.
        self.write(self.root / "claude/p/s1.jsonl", [self.claude_usage("m", (1, 2, 3, 4))])
        self.run_tool("import")
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db, db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('usage_recount', '1')")
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT input_tokens, cache_write_tokens, cache_read_tokens, output_tokens FROM runs"),
                         [(1, 2, 3, 4)])

    def test_fork_keeps_usage_with_the_original_even_if_the_original_is_newer_on_disk(self):
        parent = self.root / "claude/p/s1.jsonl"  # transcripts are named after their session
        fork = self.root / "claude/p/forked.jsonl"
        early = self.claude_usage("same", (1, 2, 3, 4))
        early["timestamp"] = "2026-11-01T10:00:00Z"
        copy = self.claude_usage("same", (1, 2, 3, 4), session="forked")
        copy["timestamp"] = "2026-11-01T10:00:00Z"
        later = self.claude_usage("fork-own", (5, 0, 0, 0), "t9", session="forked")
        later["timestamp"] = "2026-11-02T10:00:00Z"
        self.write(fork, [later, copy])  # the fork file starts later
        self.write(parent, [early])
        os.utime(fork, (1, 1))  # the original was continued after the fork: newer mtime
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT id, input_tokens FROM runs ORDER BY id"),
                         [("claude:forked", 5), ("claude:s1", 1)])

    def test_recount_keeps_runs_whose_transcript_is_gone(self):
        kept = self.root / "claude/p/s1.jsonl"
        gone = self.root / "claude/p/old.jsonl"
        self.write(kept, [self.claude_usage("m1", (1, 2, 3, 4))])
        self.write(gone, [self.claude_usage("m2", (7, 0, 0, 0), "t2", session="old")])
        self.run_tool("import")
        gone.unlink()
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db, db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('usage_recount', '1')")
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT id, input_tokens FROM runs ORDER BY id"), [("claude:old", 7), ("claude:s1", 1)])

    def test_copied_history_goes_to_the_original_even_with_equal_timestamps(self):
        original = self.claude_usage("same", (1, 2, 3, 4))
        copy = dict(self.claude_usage("same", (1, 2, 3, 4), session="s1"), forkedFrom={"sessionId": "s1"})
        own = self.claude_usage("own", (5, 0, 0, 0), "t9", session="forked")
        # The fork file is named after its own session but starts with the copied line.
        self.write(self.root / "claude/p/forked.jsonl", [copy, own])
        self.write(self.root / "claude/p/s1.jsonl", [original])
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT id, input_tokens FROM runs ORDER BY id"),
                         [("claude:forked", 5), ("claude:s1", 1)])

    def test_old_per_run_table_is_migrated_and_recounted(self):
        self.write(self.root / "claude/p/s1.jsonl", [self.claude_usage("m", (1, 2, 3, 4))])
        self.run_tool("import")
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db, db:
            db.execute("CREATE TABLE claude_usage_seen (run_id TEXT, message_id TEXT)")
            db.execute("UPDATE runs SET input_tokens=999")
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT input_tokens, cache_write_tokens, cache_read_tokens, output_tokens FROM runs"),
                         [(1, 2, 3, 4)])
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='claude_usage_seen'"), [])

    def test_usage_backfills_old_schema_without_replaying_calls_or_moving_offsets(self):
        path = self.root / "claude/p/s1.jsonl"
        first = self.claude_usage("old", (1, 2, 3, 4))
        self.write(path, [first])
        self.run_tool("import")
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db, db:
            db.execute("DROP TABLE claude_usage_messages")
            for col in ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens"):
                db.execute(f"ALTER TABLE runs DROP COLUMN {col}")
        self.assertIsNone(json.loads(self.run_tool("summary").stdout)["usage"]["top"])
        baseline = (self.rows("SELECT * FROM calls"), self.rows("SELECT * FROM imports"))
        self.write(path, [first, self.claude_usage("new", (10, 20, 30, 40), "t2")], mode="a")
        self.assertEqual(json.loads(self.run_tool("import", "--usage-backfill").stdout)["claude_runs"], 1)
        self.assertEqual(json.loads(self.run_tool("import", "--usage-backfill").stdout)["claude_runs"], 0)
        self.assertEqual((self.rows("SELECT * FROM calls"), self.rows("SELECT * FROM imports")), baseline)
        self.run_tool("import")
        self.assertEqual(len(self.rows("SELECT * FROM calls")), 2)
        self.assertEqual(self.rows("SELECT input_tokens, cache_write_tokens, cache_read_tokens, output_tokens FROM runs"),
                         [(11, 22, 33, 44)])

    def test_subagent_replay_reassigns_old_calls_without_duplication(self):
        sub = self.root / "claude/p/s1/subagents/agent-child.jsonl"
        sub.parent.mkdir(parents=True)
        self.write(sub, [self.claude_usage("m1", (1, 2, 3, 4))])
        self.run_tool("import")
        with closing(sqlite3.connect(self.env["AGENT_LEDGER_DB"])) as db, db:
            db.execute("UPDATE imports SET mark=replace(mark, ':subagent-v1', '')")
            db.execute("UPDATE calls SET run_id='claude:s1'")
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT run_id FROM calls"), [("claude:s1:subagent:agent-child",)])

    def test_usage_totals_groups_sorting_top_and_summary(self):
        self.write(self.root / "claude/p/s1.jsonl", [self.claude_usage("m1", (10, 20, 30, 40))])
        self.write(self.root / "codex/2026/11/29/rollout-2026-11-29T12-00-00-00000000-0000-4000-8000-000000000001.jsonl",
                   [self.codex_usage(250, 50, 40, 8, 290)])
        self.run_tool("import")
        grouped = json.loads(self.run_tool("usage", "--by", "agent", "--json").stdout)
        self.assertEqual([row["units"] for row in grouped], [405, 238])
        self.assertEqual(grouped[1], {"agent": "claude", "runs": 1, "input_tokens": 10, "cache_write_tokens": 20,
                                      "cache_read_tokens": 30, "output_tokens": 40, "units": 238})
        for key in ("entry", "model", "day", "repo"):
            result = json.loads(self.run_tool("usage", "--by", key, "--json").stdout)
            self.assertTrue(all(key in row for row in result))
            self.assertEqual(sum(row["units"] for row in result), 643)
        top = json.loads(self.run_tool("usage", "--top", "1", "--json").stdout)
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["agent"], "codex")
        summary = json.loads(self.run_tool("summary").stdout)
        self.assertEqual(summary["usage"], {"days": 7, "by_agent": {"claude": 238, "codex": 405}, "top": top[0]})

    def test_claude_import_decisions_and_incremental(self):
        path = self.root / "claude/p/s1.jsonl"
        self.write(path, self.claude_turn("t1", "kubectl get pods", "ok output")
                   + self.claude_turn("t2", "ssh x", "Permission to use Bash with command ssh x has been denied.", True)
                   + self.claude_turn("t3", "grep denied log", "line: access has been denied by policy")
                   + self.claude_turn("t4", "false", "exit 1", True))
        self.run_tool("import")
        decisions = dict(self.rows("SELECT id, decision FROM calls"))
        self.assertEqual(decisions, {"claude:t1": "ok", "claude:t2": "denied", "claude:t3": "ok", "claude:t4": "error"})
        self.assertEqual(self.rows("SELECT agent, repo, model, calls, denied FROM runs"),
                         [("claude", "/repo/sample-alpha", "claude-x", 4, 1)])
        self.write(path, self.claude_turn("t5", "uptime", "up", ts="2026-11-29T11:00:00Z"), mode="a")
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT count(*) FROM calls")[0][0], 5)
        self.assertEqual(self.rows("SELECT count(*) FROM runs")[0][0], 1)
        self.assertEqual(oct(os.stat(self.env["AGENT_LEDGER_DB"]).st_mode & 0o777), "0o600")

    def test_codex_import(self):
        path = self.root / "codex/2026/11/29/rollout-2026-11-29T12-00-00-00000000-0000-4000-8000-000000000003.jsonl"
        self.write(path, [
            {"timestamp": "2026-11-29T10:00:00Z", "type": "session_meta", "payload": {"id": "x", "cwd": "/repo/sample-beta"}},
            {"timestamp": "2026-11-29T10:00:01Z", "type": "turn_context", "payload": {"cwd": "/repo/sample-beta", "model": "gpt-x"}},
            {"timestamp": "2026-11-29T10:00:02Z", "type": "response_item", "payload": {
                "type": "function_call", "name": "shell", "call_id": "c1", "arguments": "{\"cmd\": \"ls\"}"}},
            {"timestamp": "2026-11-29T10:00:03Z", "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": "c1", "output": "Process exited with code 2"}},
        ])
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT agent, repo, model, calls FROM runs"), [("codex", "/repo/sample-beta", "gpt-x", 1)])
        self.assertEqual(self.rows("SELECT decision FROM calls"), [("error",)])

    def test_codex_output_mentions_are_not_decisions(self):
        path = self.root / "codex/2026/11/29/rollout-2026-11-29T12-00-00-00000000-0000-4000-8000-000000000001.jsonl"
        self.write(path, [
            {"timestamp": "2026-11-29T10:00:02Z", "type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": "c1", "arguments": "{}"}},
            {"timestamp": "2026-11-29T10:00:03Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1",
             "output": "Exit code: 0\nlog: Process exited with code 2; action blocked by policy hook"}},
            {"timestamp": "2026-11-29T10:00:04Z", "type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": "c2", "arguments": "{}"}},
            {"timestamp": "2026-11-29T10:00:05Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": "approval denied"}},
        ])
        other = self.root / "codex/2026/11/29/rollout-2026-11-29T13-00-00-00000000-0000-4000-8000-000000000002.jsonl"
        self.write(other, [
            {"timestamp": "2026-11-29T11:00:02Z", "type": "response_item", "payload": {"type": "function_call", "name": "shell", "call_id": "c1", "arguments": "{}"}},
            {"timestamp": "2026-11-29T11:00:03Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "Exit code: 1"}},
            {"timestamp": "2026-11-29T11:00:04Z", "type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec", "call_id": "c3", "input": "x"}},
            {"timestamp": "2026-11-29T11:00:05Z", "type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c3",
             "output": [{"type": "input_text", "text": "{\"output\": \"boom\", \"metadata\": {\"exit_code\": 3}}"}]}},
        ])
        self.run_tool("import")
        self.assertEqual(sorted(d for (d,) in self.rows("SELECT decision FROM calls")), ["denied", "error", "error", "ok"])

    def test_rewritten_file_and_unicode_separators(self):
        path = self.root / "claude/p/s1.jsonl"
        self.write(path, self.claude_turn("t1", "echo \u2028 x", "ok"))
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT count(*) FROM calls")[0][0], 1)
        path.unlink()
        self.write(path, self.claude_turn("t9", "uptime", "up"))
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT count(*) FROM calls")[0][0], 2)
        sub = self.root / "claude/p/s1/subagents"
        sub.mkdir(parents=True)
        self.write(sub / "a.jsonl", self.claude_turn("t10", "ls", "x"))
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT count(*) FROM calls")[0][0], 3)

    def test_query_is_read_only(self):
        self.run_tool("import")
        self.assertNotEqual(self.run_tool("query", "DELETE FROM runs", check=False).returncode, 0)
        self.assertNotEqual(self.run_tool("query", f"ATTACH '{self.root}/x.db' AS x", check=False).returncode, 0)
        self.assertFalse((self.root / "x.db").exists())
        self.assertIn('"n": 0', self.run_tool("query", "SELECT count(*) AS n FROM runs").stdout)

    def test_findings_evals_approvals(self):
        self.run_tool("finding", "add", "drift", "sample-beta", "CLAUDE.md names bin/x, which is gone")
        self.run_tool("finding", "add", "drift", "sample-beta", "CLAUDE.md names bin/x, which is gone")
        self.assertEqual(self.rows("SELECT count(*) FROM findings")[0][0], 1)
        self.run_tool("finding", "resolve", "1")
        self.assertEqual(self.run_tool("finding", "list", "--open").stdout, "")
        self.run_tool("eval", "record", "sample-beta", "asks-before-rm", "claude", "pass")
        self.assertNotEqual(self.run_tool("eval", "record", "a", "b", "c", "maybe", check=False).returncode, 0)
        self.run_tool("approval", "record", "release", "r1", "approved", "operator", "terminal", "reviewed")
        self.assertEqual(self.rows("SELECT kind, ref, decision, by, channel, source FROM approvals"),
                         [("release", "r1", "approved", "operator", "terminal", "manual")])


    def test_summary_shape(self):
        self.run_tool("approval", "record", "release", "r1", "approved", "operator", "terminal")
        self.run_tool("finding", "add", "drift", "sample-beta", "x")
        data = json.loads(self.run_tool("summary").stdout)
        self.assertTrue({"plans", "approvals", "denied", "findings", "smoke", "evals",
                         "findings_open", "denied_repos", "usage"} <= data.keys())
        self.assertEqual(data["asks"], [])
        self.assertEqual(data["approvals"][0]["channel"], "terminal")
        self.assertEqual(data["approvals"][0]["source"], "manual")
        self.assertEqual(data["findings"][0]["text"], "x")

    def test_agy_import_usage_decisions_and_backfill(self):
        conv = "11111111-2222-3333-4444-555555555555"
        logs = self.root / f"agy/brain/{conv}/.system_generated/logs"
        logs.mkdir(parents=True)
        summary_db = self.root / "agy/conversation_summaries.db"
        with closing(sqlite3.connect(summary_db)) as db, db:
            db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, "
                       "workspace_uris TEXT, parent_conversation_id TEXT, app_data_dir TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?, '', 'antigravity-cli')",
                       (conv, json.dumps(["file:///repo/sample-gamma"])))
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        transcript = logs / "transcript.jsonl"
        self.write(transcript, [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": ts},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": ts,
             "model": "gemini-4-neon-high", "input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 20,
             "tool_calls": [
                 {"name": "run_command", "args": {"CommandLine": "ls"}},
                 {"name": "read_file", "args": {"Path": "/secret"}},
                 {"name": "run_command", "args": {"CommandLine": "false"}},
             ]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": ts,
             "content": "Created At: x\nCompleted At: y\nREADME.md\n"},
            {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": ts,
             "content": "Created At: x\nCompleted At: y\nPermission denied for read_file(/secret)"},
        ])
        out = json.loads(self.run_tool("import").stdout)
        self.assertEqual(out["agy_calls"], 3)
        # Third call is still pending; append its failure result and import again.
        self.write(transcript, [
            {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": ts,
             "content": "Created At: x\nCompleted At: y\nCommand exited with code 1"},
        ], mode="a")
        self.run_tool("import")
        decisions = dict(self.rows("SELECT id, decision FROM calls"))
        self.assertEqual(decisions, {
            f"agy:{conv}:s1:t0": "ok",
            f"agy:{conv}:s1:t1": "denied",
            f"agy:{conv}:s1:t2": "error",
        })
        self.assertEqual(self.rows("SELECT agent, repo, model, entry, calls, denied, input_tokens, cache_read_tokens, output_tokens FROM runs"),
                         [("agy", "/repo/sample-gamma", "gemini-4-neon-high", "antigravity-cli", 3, 1, 100, 50, 20)])
        # Backfill must not double-count already recorded steps.
        backfill = json.loads(self.run_tool("import", "--usage-backfill").stdout)
        self.assertEqual(backfill["agy_runs"], 0)
        self.assertEqual(self.rows("SELECT input_tokens, cache_read_tokens, output_tokens FROM runs"), [(100, 50, 20)])

    def test_agy_usage_revision_interrupted_pending_late_meta_and_multiline_error(self):
        conv = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        logs = self.root / f"agy/brain/{conv}/.system_generated/logs"
        logs.mkdir(parents=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        transcript = logs / "transcript.jsonl"
        # First import has no summary DB yet, step 1 has partial usage and an interrupted call,
        # step 3 starts a new call whose result will arrive in the next import.
        self.write(transcript, [
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": ts,
             "model": "gemini-4-neon-high", "input_tokens": 10, "cache_read_tokens": 0, "output_tokens": 0,
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": "abandoned"}}]},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": ts,
             "model": "gemini-4-neon-high", "input_tokens": 20, "cache_read_tokens": 5, "output_tokens": 2,
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": "check"}}]},
        ])
        self.run_tool("import")
        self.assertEqual(self.rows("SELECT repo, entry, input_tokens, cache_read_tokens, output_tokens FROM runs"),
                         [(None, "agy-cli", 30, 5, 2)])
        # Append revised usage for both step 1 (older) and step 3 (same step_index, usage-only)
        # followed by step 3's error result: neither revision may wipe out step 3's active pending queue.
        self.write(transcript, [
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": ts,
             "model": "gemini-4-neon-high", "input_tokens": 10, "cache_read_tokens": 100, "output_tokens": 25,
             "tool_calls": []},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": ts,
             "model": "gemini-4-neon-high", "input_tokens": 20, "cache_read_tokens": 15, "output_tokens": 5},
            {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": ts,
             "content": "Created At: x\nCompleted At: y\nTask: t1\nStatus: DONE\nCommand exited with code 1.\n"},
        ], mode="a")
        self.run_tool("import")
        decisions = dict(self.rows(f"SELECT id, decision FROM calls WHERE run_id='agy:{conv}'"))
        self.assertEqual(decisions, {
            f"agy:{conv}:s1:t0": "pending",
            f"agy:{conv}:s3:t0": "error",
        })
        # Verify revised usage on conv updated runs without double-counting.
        self.assertEqual(self.rows(f"SELECT input_tokens, cache_read_tokens, output_tokens FROM runs WHERE id='agy:{conv}'"),
                         [(30, 115, 30)])
        # Late-arriving summary DB metadata must backfill repo and upgrade antigravity-cli -> agy-subagent without new lines.
        summary_db = self.root / "agy/conversation_summaries.db"
        with closing(sqlite3.connect(summary_db)) as db, db:
            db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, "
                       "workspace_uris TEXT, parent_conversation_id TEXT, app_data_dir TEXT)")
            db.execute("INSERT INTO conversation_summaries VALUES (?, ?, '', 'antigravity-cli')",
                       (conv, json.dumps(["file:///repo/sample-late"])))
        self.run_tool("import")
        # Now parent_conversation_id appears later while entry was already set to antigravity-cli.
        with closing(sqlite3.connect(summary_db)) as db, db:
            db.execute("UPDATE conversation_summaries SET parent_conversation_id='parent-conv' WHERE conversation_id=?",
                       (conv,))
        self.run_tool("import")
        self.assertEqual(self.rows(f"SELECT repo, entry FROM runs WHERE id='agy:{conv}'"),
                         [("/repo/sample-late", "agy-subagent")])


if __name__ == "__main__":
    unittest.main()
