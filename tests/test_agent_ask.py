"""Owner asks exercise only private fixtures and, where permitted, a throwaway tmux."""
import concurrent.futures
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from fleetwright import ask_tmux


class AskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.secret = self.root / "private"
        self.payload = self.root / "fixture-notification.json"
        notifier = self.root / "notify.py"
        notifier.write_text("import json,sys,pathlib\n"
                            "d=json.load(sys.stdin); pathlib.Path(sys.argv[1]).write_text(json.dumps(d))\n"
                            "print(d['token']); print(d['token'], file=sys.stderr)\n")
        config = self.root / "config.toml"
        config.write_text(f'state_dir = "{self.state}"\n[ask]\nsecret_dir = "{self.secret}"\n'
                          f'path = {json.dumps(os.environ["PATH"])}\n'
                          f'notify_command = {json.dumps([sys.executable, str(notifier), str(self.payload)])}\n')
        self.env = {**os.environ, "FLEETWRIGHT_ASK_TEST": "1", "FLEETWRIGHT_CONFIG": str(config)}
        for key in ("TMUX", "TMUX_PANE"):
            self.env.pop(key, None)

    def cli(self, *args, data="", ok=True):
        result = subprocess.run([sys.executable, "-I", str(ROOT / "bin/agent-ask"), *args],
                                input=data, text=True, capture_output=True, cwd=self.root, env=self.env)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def new(self, *args):
        process = self.cli("Which option?", *args)
        payload = json.loads(self.payload.read_text())
        self.assertIn("End your turn now", process.stdout)
        self.assertNotIn(payload["token"], process.stdout + process.stderr)
        self.assertEqual(self.secret.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.secret / payload["id"]).stat().st_mode & 0o777, 0o600)
        return payload["id"], payload["token"]

    def show(self, ask_id):
        return json.loads(self.cli("show", ask_id, "--json").stdout)

    def test_owner_token_does_not_leak_and_answer_is_one_use(self):
        ask_id, token = self.new("--option", "Green", "--option", "Blue")
        bad = self.cli("answer", ask_id, "--option", "1", "--token", "-", data="ab" * 24 + "\n", ok=False)
        self.assertIn("wrong answer token", bad.stderr)
        self.assertEqual(self.show(ask_id)["status"], "open")
        self.assertIn("options only", self.cli("answer", ask_id, "--text", "x", "--token", "-",
                                               data=token + "\n", ok=False).stderr)
        argv = self.cli("answer", ask_id, "--option", "2", "--token", token, ok=False)
        self.assertNotEqual(argv.returncode, 0)
        self.assertNotIn(token, argv.stderr)
        attempt = lambda: self.cli("answer", ask_id, "--option", "2", "--token", "-",
                                   data=token + "\n", ok=False)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sorted(job.returncode for job in outcomes), [0, 1])
        self.assertFalse((self.secret / ask_id).exists())
        self.assertEqual(json.loads(self.cli("list", "--open", "--json").stdout), [])
        result = self.show(ask_id)
        self.assertEqual((result["answer"], result["delivery"]), ("Blue", "not delivered"))
        self.assertNotIn(token, json.dumps(result))
        with sqlite3.connect(self.state / "ledger.db") as db:
            events = db.execute("SELECT kind,decision,note FROM approvals ORDER BY id").fetchall()
        self.assertEqual(events, [("ask", "asked", ""), ("ask", "answered", "")])

    def test_free_text_cleaning_cancel_and_expiry(self):
        ask_id, token = self.new()
        self.cli("answer", ask_id, "--text", "-", "--token", "-",
                 data=token + "\nFirst\x1b\x00\nsecond\u2029" + "é" * 1700)
        answer = self.show(ask_id)["answer"]
        self.assertTrue(answer.startswith("First second "))
        self.assertEqual(len(answer), 1500)
        ask_id, _ = self.new()
        self.cli("cancel", ask_id)
        self.assertEqual(self.show(ask_id)["status"], "cancelled")
        ask_id, _ = self.new()
        with sqlite3.connect(self.state / "ledger.db") as db:
            db.execute("UPDATE asks SET expires=0 WHERE id=?", (ask_id,))
        self.assertEqual(self.show(ask_id)["status"], "expired")
        self.assertFalse((self.secret / ask_id).exists())

    def test_ledger_edit_cannot_retarget_a_valid_token(self):
        ask_id, token = self.new("--option", "One")
        with sqlite3.connect(self.state / "ledger.db") as db:
            db.execute("UPDATE asks SET body=replace(body, 'One', 'Two') WHERE id=?", (ask_id,))
        result = self.cli("answer", ask_id, "--option", "1", "--token", "-", data=token + "\n", ok=False)
        self.assertIn("ask changed", result.stderr)

    def test_dispatch_reports_channel_failure_without_echoing_hook_output(self):
        notifier = self.root / "notify.py"
        notifier.write_text(notifier.read_text() + "\nsys.exit(10)\n")
        result = self.cli("Proceed?")
        self.assertIn("phone delivery failed", result.stderr)
        self.assertNotIn(json.loads(self.payload.read_text())["token"], result.stderr)

    def test_tmux_detect_requires_pane_ancestry(self):
        values = "999\t$3\tactive-claude\t1234\t%2\t4567\t0\t0\tclaude\t/usr/bin/env -u TMUX claude\n"
        with patch.dict(os.environ, {"TMUX": "/tmp/socket,999,3", "TMUX_PANE": "%2"}), \
                patch.object(ask_tmux, "call", return_value=subprocess.CompletedProcess([], 0, values, "")), \
                patch.object(ask_tmux, "is_ancestor", side_effect=[False, True]) as ancestor:
            self.assertIsNone(ask_tmux.detect("/bin"))
            target = ask_tmux.detect("/bin")
        ancestor.assert_called_with(4567, "/bin")
        self.assertTrue(ask_tmux.is_ancestor(os.getppid(), "/bin"))
        self.assertEqual(target["agent"], "claude")
        self.assertEqual(target["generation"], "999:1234")
        # A foreground tool is temporary and does not change the launch agent.
        with patch.dict(os.environ, {"TMUX": "/tmp/socket,999,3", "TMUX_PANE": "%2"}), \
                patch.object(ask_tmux, "call", return_value=subprocess.CompletedProcess(
                    [], 0, values.replace("\tclaude\t", "\tbash\t"), "")), \
                patch.object(ask_tmux, "is_ancestor", return_value=True):
            during_tool = ask_tmux.detect("/bin")
        self.assertEqual(during_tool["program"], "claude")
        self.assertNotIn("pane_current_command", ask_tmux.guard(during_tool))
        self.assertIn("pane_current_command", ask_tmux.ready_guard(ask_tmux.guard(during_tool), during_tool))

    def test_guard_paste_and_confirmation_outcomes(self):
        target = dict(socket="/tmp/fw-test", pane="%2", session_id="$3", pane_pid="4567",
                      generation="999:1234", program="claude", agent="claude")
        env = {"PATH": "/bin", "HOME": str(self.root)}
        mark = subprocess.CompletedProcess([], 0, ask_tmux.MARK, "")
        prefix = "Owner's answer to test: [owner channel] "
        answer = "é @mention ' \" ; $PATH #(bad);"
        before = ("2", "0", "1", "> \n")
        draft = (str(2 + len(prefix + answer)), "0", "1", "> " + prefix + answer + "\n")
        modal = ("8", "1", "1", draft[3] + "1. Allow\n")
        for reason, idle, snapshots, status, commands in [
            ("busy", 1, [before]*2, "pending", []),
            ("changed before paste", 0, [before]*2 + [draft], "pending", []),
            ("modal after paste", 0, [before]*3 + [modal]*4,
             "typed, unconfirmed", ["paste-buffer"]),
            ("no redraw after Enter", 0, [before]*3 + [draft]*6,
             "typed, unconfirmed", ["paste-buffer", "send-keys"]),
            ("redrew", 0, [before]*3 + [draft]*2 + [before], "sent", ["paste-buffer", "send-keys"]),
        ]:
            with self.subTest(reason=reason), patch.object(ask_tmux, "snapshot", side_effect=snapshots), \
                    patch.object(ask_tmux, "guarded", return_value=mark) as guarded, \
                    patch.object(ask_tmux, "call", return_value=mark) as tmux, \
                    patch.object(ask_tmux.time, "sleep"), \
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], idle)) as hook:
                claim = unittest.mock.Mock()
                self.assertEqual(ask_tmux.deliver(target, env, ["/idle", "check"], "test", answer, claim), status)
                self.assertEqual(hook.call_args.args[0], ["/idle", "check", "%2"])
                self.assertEqual([c.args[-1].split()[0] for c in guarded.call_args_list], commands)
                if commands:
                    claim.assert_called_once()
                    self.assertIn("paste-buffer -p", guarded.call_args_list[0].args[-1])
                    self.assertIn("cursor_x", guarded.call_args_list[0].args[-2])
                    self.assertEqual(tmux.call_args_list[0].kwargs["data"], prefix + answer)
                    self.assertNotIn(answer, str(guarded.call_args_list))
                else:
                    claim.assert_not_called()

    def test_partial_delivery_is_persisted_before_paste_and_never_retried(self):
        from fleetwright import ask, ledger
        ask_id, token = self.new()
        self.cli("answer", ask_id, "--text", "Yes", "--token", "-", data=token + "\n")
        database = self.state / "ledger.db"
        with sqlite3.connect(database) as db:
            db.execute("UPDATE asks SET delivery='pending' WHERE id=?", (ask_id,))

        def disconnected(target, env, hook, ident, answer, claim):
            claim()
            raise RuntimeError("interrupted during paste")

        with patch.object(ledger, "DB", database), patch.object(ask, "options", return_value={}), \
                patch.object(ask_tmux, "deliver", side_effect=disconnected) as tx:
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                ask.deliver_one(ask_id, {})
            self.assertEqual(ask.deliver_one(ask_id, {}), "typed, unconfirmed")
            tx.assert_called_once()
        self.assertEqual(self.show(ask_id)["delivery"], "typed, unconfirmed")

    @unittest.skipUnless(shutil.which("tmux"), "requires tmux")
    def test_throwaway_tmux_retry_and_bracketed_paste(self):
        env = {**self.env, "TMUX_TMPDIR": str(self.root)}
        tmux = lambda *args: subprocess.run(["tmux", "-L", "fw-test", "-f", "/dev/null", *args],
                                            capture_output=True, text=True, env=env)
        fixture = self.root / "pane.py"
        fixture.write_text(
            "import os, sys, time, tty, subprocess\n"
            "from pathlib import Path\n"
            "tty.setraw(0)\n"
            "os.write(1, b'\\x1b[?2004h> ')\n"
            "Path('pane-ready').touch()\n"
            "while not Path('ask-now').exists(): time.sleep(.025)\n"
            "subprocess.run([sys.executable, '-I', sys.argv[1], 'Which option?'], check=True, capture_output=True)\n"
            "wire = b''\n"
            "while b'\\r' not in wire:\n"
            "    chunk = os.read(0, 4096)\n"
            "    wire += chunk\n"
            "    os.write(1, chunk.replace(b'\\x1b[200~', b'').replace(b'\\x1b[201~', b'').replace(b'\\r', b'\\r\\nsubmitted'))\n"
            "Path('wire').write_bytes(wire)\n"
            "time.sleep(30)\n")
        created = tmux("new-session", "-d", "-x", "180", "-y", "16", "-c", str(self.root),
                       "-s", "test", "--", sys.executable, str(fixture), str(ROOT / "bin/agent-ask"))
        if "Operation not permitted" in created.stderr or "Permission denied" in created.stderr:
            self.skipTest("sandbox denies the isolated tmux socket")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.addCleanup(tmux, "kill-server")
        ready = self.root / "pane-ready"
        for _ in range(80):
            if ready.is_file():
                break
            time.sleep(.025)
        self.assertTrue(ready.is_file(), "fixture pane did not start")
        info = tmux("display-message", "-p", "#{pane_current_command}\t#{socket_path}\t#{pid}"
                    "\t#{session_id}\t#{pane_id}\t#{pane_start_command}")
        self.assertEqual(info.returncode, 0, info.stderr)
        program, socket, pid, sid, pane, start = info.stdout.rstrip("\n").split("\t", 5)
        agent = ask_tmux.start_program(start)
        self.assertTrue(agent, f"no launch program in {start!r}")
        idle = self.root / "idle.py"
        idle.write_text("import sys; from pathlib import Path; sys.exit(not Path(sys.argv[1]).exists())")
        config = Path(self.env["FLEETWRIGHT_CONFIG"])
        # Match the stable launch name at ask time and allow the ready pane's
        # foreground name at delivery time, even when Python is wrapped.
        config.write_text(config.read_text().replace("[ask]", f'[agents]\n{json.dumps(agent)}={json.dumps(program)}\n[ask]')
                          + f'idle_command = {json.dumps([sys.executable, str(idle), str(self.root / "idle")])}\n')
        (self.root / "ask-now").touch()
        for _ in range(80):
            if self.payload.is_file():
                break
            time.sleep(.025)
        payload = json.loads(self.payload.read_text())
        ask_id, token = payload["id"], payload["token"]
        self.assertEqual(payload["session"], "test")
        self.assertEqual(payload["agent"], agent)
        text = "@mention é ' \" ; $PATH #{pid} #(not a command) { }"
        done = self.cli("answer", ask_id, "--text", "-", "--token", "-", data=token + "\n" + text)
        self.assertIn("pending delivery", done.stdout)
        self.assertEqual(self.show(ask_id)["delivery"], "pending")
        self.assertIn("answered, pending delivery", self.cli("list").stdout)
        self.assertFalse((self.root / "wire").exists())
        self.cli("deliver", "--pending")
        self.assertEqual(self.show(ask_id)["delivery"], "pending")
        (self.root / "idle").touch()
        self.cli("deliver", "--pending")
        self.assertEqual(self.show(ask_id)["delivery"], "sent")
        self.cli("deliver", "--pending")
        wire = (self.root / "wire").read_bytes()
        self.assertEqual(wire, b"\x1b[200~" + f"Owner's answer to {ask_id}: [owner channel] {text}".encode()
                         + b"\x1b[201~\r")
        self.env.update(TMUX=f"{socket},{pid},{sid[1:]}", TMUX_PANE=pane)
        forged, _ = self.new()
        self.assertIsNone(self.show(forged)["target"])

    def test_shared_templates_require_matching_answer_text(self):
        for name in ("AGENTS.md", "CLAUDE.md"):
            template = (ROOT / "templates" / name).read_text()
            self.assertIn("agent-ask show <id> --json", template)
            self.assertIn("`answer` matches the reply text exactly", template)
