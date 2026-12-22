"""Use temporary Git repositories and fake agent executables only."""
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class TaskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "config.toml"
        self.config.write_text(f'state_dir = "{self.state}"\n')
        self.brief = self.root / "brief.md"
        self.brief.write_text("Test brief\nSecond line\n")
        programs = self.root / "bin"
        programs.mkdir()
        fake = textwrap.dedent(r"""
            import json, os, subprocess, sys, time
            from pathlib import Path
            agent = Path(sys.argv[0]).name
            print("full stdout", file=sys.stderr if agent in ("claude", "agy") else sys.stdout, flush=True)
            raw = sys.stdin.read()
            if agent == "agy":
                event = json.loads(raw.strip())
                data = "".join(b.get("text", "") for b in (event.get("message") or {}).get("content", []))
            else:
                data = raw
            if "timeout" in data:
                if "timeout-with-output" in data:
                    Path("during-run").write_text("unfinished")
                time.sleep(20)
            if "hold-agent" in data:
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                Path("child-pid").write_text(str(child.pid))
                time.sleep(60)
            if "nested-repo" in data:
                Path("nested").mkdir()
                subprocess.run(["git", "init", "-q", "nested"], check=True)
                Path("nested/file").touch()
                subprocess.run(["git", "-C", "nested", "add", "."], check=True)
                subprocess.run(["git", "-C", "nested", "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                                "-c", "commit.gpgsign=false", "commit", "-qm", "Nested"], check=True)
            if "ignored-file" in data:
                Path(".gitignore").write_text("ignored.txt\n")
                Path("ignored.txt").write_text("ignored data")
            if "plan-fixture" not in data:
                Path("result.txt").write_text(data)
                Path("invocation.json").write_text(json.dumps(sys.argv[1:]))
            else:
                print(json.dumps(sys.argv[1:]), file=sys.stderr)
            if "no final" not in data:
                if agent == "codex":
                    Path(sys.argv[sys.argv.index("-o") + 1]).write_text("The final message.\n")
                elif agent == "agy":
                    print(json.dumps({"event": "init", "conversation_id": "conv-1"}))
                    print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "The final message."}}))
                else:
                    print(json.dumps({"type": "result", "result": "The final message.", "is_error": False}))
        """)
        for name in ("claude", "codex", "agy"):
            exe = programs / name
            exe.write_text(f"#!{sys.executable}\n" + fake)
            exe.chmod(0o700)
        self.env = {**os.environ, "FLEETWRIGHT_CONFIG": str(self.config), "FLEETWRIGHT_TASK_TEST": "1",
                    "PATH": str(programs) + os.pathsep + os.environ["PATH"]}
        self.env.pop("AGENT_LEDGER_DB", None)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test Operator")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        (self.repo / "original.txt").write_text("original\n")
        self.git("add", ".")
        self.git("commit", "-m", "Initial")

    def git(self, *args, cwd=None):
        out = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd or self.repo,
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def task(self, *args, ok=True, cwd=None):
        result = subprocess.run([sys.executable, "-I", str(ROOT / "bin/agent-task"), *args], env=self.env,
                                cwd=cwd or self.repo, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                timeout=12)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def launch(self, name="codex", *more, ok=True):
        return self.task("start", "--agent", name, "--repo", str(self.repo), "--brief", str(self.brief),
                         *more, ok=ok)

    def task_record(self, result):
        return json.loads(self.task("show", re.search(r"Task ([a-f0-9]{12}) started", result.stdout)[1]).stdout)

    def test_codex_from_head_review_merge_and_discard(self):
        side = self.root / "side"
        side.mkdir()
        result = self.launch("codex", "--profile", "light", "--title", "Test result", "--add-dir", str(side))
        self.assertIn("no data policy configured", result.stderr)
        record = self.task_record(result)
        ask_id = record["id"]
        worktree = Path(record["worktree"])
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual((worktree / "result.txt").read_text(), self.brief.read_text())
        argv = json.loads((worktree / "invocation.json").read_text())
        self.assertEqual(argv[:5], ["exec", "--skip-git-repo-check", "-s", "workspace-write", "-C"])
        self.assertEqual(argv[6:10], ["--add-dir", str(side.resolve()), "-p", "light"])
        self.assertEqual(argv[-1], "-")
        self.assertIn("+Second line", self.task("diff", ask_id).stdout)
        self.assertIn(ask_id, self.task("list").stdout)
        self.assertIn("Test Operator|Test result", self.git("log", "-1", "--format=%an|%B", cwd=worktree))
        self.assertNotEqual(self.task("merge", ask_id, cwd=worktree, ok=False).returncode, 0)
        (self.repo / "dirty").touch()
        self.assertNotEqual(self.task("merge", ask_id, ok=False).returncode, 0)
        (self.repo / "dirty").unlink()
        self.task("merge", ask_id, "--no-ff")
        self.assertEqual((self.repo / "result.txt").read_text(), self.brief.read_text())
        self.assertNotEqual(self.task("discard", ask_id, ok=False).returncode, 0)
        self.task("discard", ask_id, "--yes")
        self.assertFalse(worktree.exists())
        self.assertNotIn(record["task_branch"], self.git("branch", "--list"))
        self.assertTrue((self.state / "tasks" / ask_id / "final.md").is_file())
        with sqlite3.connect(self.state / "ledger.db") as db:
            self.assertEqual(db.execute("SELECT entry,agent FROM runs").fetchall(), [("agent-task", "codex")])

    def test_claude_json_final_and_allow_dirty(self):
        original = self.repo / "original.txt"
        original.write_text("dirty\n")
        self.assertIn("dirty", self.launch(ok=False).stderr)
        record = self.task_record(self.launch("claude", "--allow-dirty", "--profile", "example-model"))
        worktree = Path(record["worktree"])
        self.assertEqual((worktree / "original.txt").read_text(), "original\n")
        argv = json.loads((worktree / "invocation.json").read_text())
        self.assertEqual(argv, ["-p", "--permission-mode", "acceptEdits", "--output-format", "json",
                                "--model", "example-model"])
        self.assertEqual((self.state / "tasks" / record["id"] / "final.md").read_text(), "The final message.\n")

    def test_merged_only_cleanup_checks_ancestry_and_preserves_local_files(self):
        record = self.task_record(self.launch())
        ident = record["id"]
        worktree = Path(record["worktree"])
        args = ("discard", ident, "--yes", "--merged-only")
        self.assertIn("only a merged task", self.task(*args, ok=False).stderr)
        self.task("merge", ident)
        (worktree / "local.txt").touch()
        self.assertIn("local or ignored files", self.task(*args, ok=False).stderr)
        self.assertTrue((worktree / "local.txt").exists())
        (worktree / "local.txt").unlink()
        (Path(self.git("rev-parse", "--absolute-git-dir").strip()) / "info/exclude").write_text("ignored.txt\n")
        (worktree / "ignored.txt").touch()
        self.assertIn("local or ignored files", self.task(*args, ok=False).stderr)
        self.assertTrue((worktree / "ignored.txt").exists())
        (worktree / "ignored.txt").unlink()
        self.git("reset", "--hard", record["base"])
        self.assertIn("no longer in the target branch", self.task(*args, ok=False).stderr)
        self.assertTrue(worktree.is_dir())
        self.git("reset", "--hard", record["commit"])
        self.task(*args)
        self.task(*args)
        self.assertFalse(worktree.exists())
        self.assertNotIn(record["task_branch"], self.git("branch", "--list"))

    def test_permission_preview_lists_supported_launches_without_creating_state(self):
        state = self.task("permissions", "--agent", "claude", "--json")
        rows = json.loads(state.stdout)["permissions"]
        self.assertEqual([row["name"] for row in rows], ["native", "plan", "isolated"])
        self.assertIn("--strict-mcp-config", rows[1]["flags"])
        self.assertIn("isolated_executor.claude", rows[2]["requires"])
        self.assertFalse(self.state.exists())
        session = self.task("permissions", "--agent", "claude", "--session", "--mode", "confirm", "--json")
        self.assertEqual(json.loads(session.stdout)["permissions"][0]["flags"], ["--permission-mode", "manual"])
        unsupported = self.task("permissions", "--agent", "agy", "--mode", "workspace", ok=False)
        self.assertIn("does not support", unsupported.stderr)

    def test_incompatible_task_presets_fail_before_creating_a_worktree(self):
        for name, mode, args, expected in (
            ("codex", "confirm", [], "requires an interactive session"),
            ("claude", "workspace", [], "does not support"),
            ("codex", "workspace", ["--add-dir", str(self.root)], "does not accept --add-dir"),
            ("codex", "plan", ["--add-dir", str(self.root)], "does not accept --add-dir"),
            ("codex", "isolated", ["--add-dir", str(self.root)], "does not accept --add-dir"),
            ("codex", "isolated", [], "configure isolated_executor.codex"),
        ):
            with self.subTest(agent=name, mode=mode):
                result = self.launch(name, "--permissions", mode, *args, ok=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn(expected, result.stderr)
                self.assertFalse((self.state / "tasks").exists())
                self.assertEqual(list(self.root.glob("project-task-*")), [])

    def test_workspace_preset_sets_codex_flags_and_records_permission_mode(self):
        record = self.task_record(self.launch("codex", "--permissions", "workspace", "--profile", "light"))
        invocation = json.loads((Path(record["worktree"]) / "invocation.json").read_text())
        self.assertEqual(invocation[:10], [
            "exec", "--skip-git-repo-check", "--sandbox", "workspace-write",
            "-c", 'approval_policy="never"',
            "-c", "sandbox_workspace_write.network_access=false",
            "-c", "sandbox_workspace_write.writable_roots=[]",
        ])
        self.assertEqual(invocation.count("--sandbox"), 1)
        self.assertNotIn("-s", invocation)
        self.assertEqual(record["permissions"], "workspace")
        self.assertEqual(record["status"], "succeeded")

    def test_plan_result_cannot_merge_and_worktree_changes_are_left_uncommitted(self):
        with self.config.open("a") as stream:
            stream.write('data_classes = []\ndata_default_class = "own"\n'
                         '[providers]\nown = ["codex", "claude", "agy"]\n')
        for agent in ("codex", "claude", "agy"):
            with self.subTest(agent=agent):
                self.brief.write_text("plan-fixture")
                clean = self.task_record(self.launch(agent, "--permissions", "plan"))
                self.assertEqual(clean["status"], "succeeded")
                self.assertEqual(clean["permissions"], "plan")
                self.assertEqual(clean["commit"], clean["base"])
                args = json.loads((self.state / "tasks" / clean["id"] / "stderr.log").read_text().splitlines()[-1])
                if agent == "codex":
                    self.assertEqual(args[:6], ["exec", "--skip-git-repo-check", "--sandbox",
                                                "read-only", "-c", 'approval_policy="never"'])
                elif agent == "claude":
                    self.assertEqual(args[:3], ["-p", "--permission-mode", "plan"])
                    self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
                else:
                    self.assertEqual(args[args.index("--mode") + 1], "plan")
                    self.assertIn("--sandbox", args)
                self.assertIn("not mergeable", self.task("merge", clean["id"], ok=False).stderr)
                self.brief.write_text("ignored-file")
                attempted = self.launch(agent, "--permissions", "plan", ok=False)
                self.assertEqual(attempted.returncode, 1)
                dirty = self.task_record(attempted)
                self.assertEqual(dirty["status"], "failed")
                self.assertIn("ignored.txt", dirty["ignored_outputs"])
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=Path(dirty["worktree"])).strip(), dirty["base"])

    def test_plan_timeout_preserves_timeout_status_and_leaves_output_uncommitted(self):
        self.brief.write_text("timeout-with-output")
        result = self.launch("agy", "--permissions", "plan", "--timeout", "1", ok=False)
        self.assertEqual(result.returncode, 1)
        record = self.task_record(result)
        self.assertEqual(record["exit_code"], 124)
        self.assertIn("agent timed out", record["errors"])
        self.assertIn("the plan preset produced worktree changes", " ".join(record["errors"]))
        worktree = Path(record["worktree"])
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=worktree).strip(), record["base"])
        self.assertEqual((worktree / "during-run").read_text(), "unfinished")

    def test_timeout_and_final_required(self):
        self.brief.write_text("timeout")
        timeout = self.task_record(self.launch("codex", "--timeout", "1", ok=False))
        self.assertEqual((timeout["exit_code"], timeout["status"]), (124, "failed"))
        self.assertLess(timeout["duration"], 4)
        self.brief.write_text("no final")
        empty = self.task_record(self.launch(ok=False))
        self.assertEqual((empty["exit_code"], empty["status"]), (0, "failed"))
        self.assertIn("agent produced no final message", empty["errors"])

    def test_policy_rejects_repo_brief_extra_and_symlink_targets_before_launch(self):
        hidden = self.root / "restricted"
        hidden.mkdir()
        private = hidden / "secret.md"
        private.write_text("fake protected fixture")
        allowed = self.root / "extras"
        allowed.mkdir()
        (allowed / "sneaky").symlink_to(private)
        (self.repo / "sneaky").symlink_to(private)
        def config(*paths):
            rules = ",\n".join(f'{{glob={json.dumps(str(p))},class="secret"}}' for p in paths)
            self.config.write_text(f'state_dir = "{self.state}"\ndata_classes = [{rules}]\n[providers]\nsecret = []\n')
        for path in (self.repo, self.brief, hidden):
            config(path)
            extra = ["--add-dir", str(allowed)] if path == hidden else []
            denied = self.launch("codex", "--allow-dirty", *extra, ok=False)
            self.assertIn("data class secret", denied.stderr)
        self.git("add", "sneaky")
        self.git("commit", "-m", "tracked link")
        self.assertIn("data class secret", self.launch(ok=False).stderr)
        self.assertIn("data class secret", self.launch("agy", ok=False).stderr)
        self.assertFalse((self.state / "tasks").exists())

    def test_agy_runs_headless_stream_json_and_saves_final(self):
        side = self.root / "side"
        side.mkdir()
        result = self.launch("agy", "--profile", "Gemini 4 Neon (High)", "--add-dir", str(side))
        record = self.task_record(result)
        worktree = Path(record["worktree"])
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual((worktree / "result.txt").read_text(), self.brief.read_text())
        argv = json.loads((worktree / "invocation.json").read_text())
        self.assertEqual(argv[:6], ["--input-format", "stream-json", "--output-format", "stream-json",
                                    "--mode", "accept-edits"])
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("Gemini 4 Neon (High)", argv)
        self.assertIn(str(side.resolve()), argv)
        self.assertEqual((self.state / "tasks" / record["id"] / "final.md").read_text(), "The final message.\n")
        self.task("merge", record["id"], "--no-ff")
        self.task("discard", record["id"], "--yes")

    def test_test_mode_pins_explicit_paths_and_symlink_targets_to_the_fixture(self):
        with tempfile.TemporaryDirectory() as external:
            outside = Path(external)
            brief = outside / "brief.md"
            brief.touch()
            for flag, external_path in (("--repo", outside), ("--brief", brief), ("--add-dir", outside)):
                alias = self.root / "alias"
                alias.symlink_to(external_path)
                try:
                    for path in (external_path, alias):
                        with self.subTest(flag=flag, path=path):
                            args = {"--repo": self.repo, "--brief": self.brief, flag: path}
                            flags = [part for key, value in args.items() for part in (key, str(value))]
                            result = self.task("start", "--agent", "codex", *flags, ok=False)
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn(f"{flag} must stay under the test config directory", result.stderr)
                finally:
                    alias.unlink()
        self.assertFalse((self.state / "tasks").exists())

    def test_test_mode_refuses_git_roots_and_metadata_outside_the_fixture(self):
        nested_fixture = self.repo / "fixture"
        nested_fixture.mkdir()
        config = nested_fixture / "config.toml"
        config.write_text(f'state_dir = "{nested_fixture / "state"}"\n')
        (nested_fixture / "brief.md").touch()
        with patch.dict(self.env, {"FLEETWRIGHT_CONFIG": str(config)}):
            result = self.task("start", "--agent", "codex", "--repo", str(nested_fixture),
                               "--brief", str(nested_fixture / "brief.md"), ok=False)
        self.assertIn("--repo Git root must stay under the test config directory", result.stderr)
        linked = nested_fixture / "linked"
        self.git("worktree", "add", "-b", "fixture-branch", str(linked))
        with patch.dict(self.env, {"FLEETWRIGHT_CONFIG": str(config)}):
            result = self.task("start", "--agent", "codex", "--repo", str(linked),
                               "--brief", str(nested_fixture / "brief.md"), ok=False)
        self.assertIn("--repo Git metadata must stay under the test config directory", result.stderr)

    def test_merge_conflict_aborts_and_linked_checkout_is_supported(self):
        linked = self.root / "linked checkout"
        self.git("worktree", "add", "-b", "feature", str(linked))
        result = self.task("start", "--agent", "codex", "--repo", str(linked), "--brief", str(self.brief))
        record = self.task_record(result)
        ident = record["id"]
        self.assertIn(str(linked), self.task("merge", ident, ok=False).stderr)
        (linked / "result.txt").write_text("conflicting branch\n")
        self.git("add", ".", cwd=linked)
        self.git("commit", "-m", "Conflict", cwd=linked)
        before = self.git("rev-parse", "HEAD", cwd=linked)
        conflict = self.task("merge", ident, cwd=linked, ok=False)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("merge --abort restored", conflict.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=linked), before)
        self.assertEqual(self.git("status", "--porcelain", cwd=linked), "")
        self.assertEqual((linked / "result.txt").read_text(), "conflicting branch\n")
        self.assertEqual(self.task_record(result)["status"], "succeeded")
        self.git("revert", "--no-edit", "HEAD", cwd=linked)
        self.task("merge", ident, cwd=linked)
        self.assertEqual((linked / "result.txt").read_text(), self.brief.read_text())
        self.git("worktree", "remove", str(linked))
        self.task("discard", ident, "--yes")

    def test_refuses_gitlinks_and_reports_current_ignored_outputs_before_removal(self):
        self.brief.write_text("nested-repo")
        nested = self.task_record(self.launch(ok=False))
        self.assertEqual(nested["status"], "failed")
        self.assertIsNone(nested["commit"])
        self.assertIn("Git links", " ".join(nested["errors"]))
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=Path(nested["worktree"])).strip(), nested["base"])
        self.brief.write_text("ignored-file")
        completed = self.task_record(self.launch())
        self.assertEqual(completed["ignored_outputs"], ["ignored.txt"])
        worktree = Path(completed["worktree"])
        (worktree / ".gitignore").write_text("ignored.txt\nlate.txt\n")
        (worktree / "late.txt").touch()
        done = self.task("discard", completed["id"], "--yes")
        self.assertIn('Ignored outputs being removed: ["ignored.txt", "late.txt"]', done.stdout)
        self.assertEqual(json.loads(self.task("show", completed["id"]).stdout)["ignored_outputs"],
                         ["ignored.txt", "late.txt"])
        self.assertFalse(worktree.exists())

    def running_task(self):
        self.brief.write_text("hold-agent")
        process = subprocess.Popen([sys.executable, "-I", str(ROOT / "bin/agent-task"), "start",
                                    "--agent", "codex", "--repo", str(self.repo), "--brief", str(self.brief)],
                                   env=self.env, cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, text=True)
        self.addCleanup(process.communicate, timeout=5)
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        assert process.stdout is not None
        first = process.stdout.readline()
        ident = re.search(r"Task ([a-f0-9]{12}) started", first)[1]
        state = self.state / "tasks" / ident / "task.json"
        for _ in range(100):
            record = json.loads(state.read_text())
            handle = Path(record["worktree"]) / "child-pid"
            if record.get("child_pid") and handle.is_file() and handle.read_text():
                return process, ident, record["child_pid"], int(handle.read_text())
            time.sleep(.025)
        self.fail("fake agent did not start")

    def assert_process_stopped(self, pid):
        for _ in range(100):
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
            if state.returncode or state.stdout.startswith("Z"):
                return
            time.sleep(.025)
        self.fail(f"process {pid} survived")

    def test_signal_kills_child_group_and_marks_failed(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=sig):
                process, ident, leader, child = self.running_task()
                self.assertNotEqual(self.task("discard", ident, "--yes", ok=False).returncode, 0)
                self.assertEqual(json.loads(self.task("show", ident).stdout)["status"], "running")
                process.send_signal(sig)
                process.communicate(timeout=5)
                for pid in (leader, child):
                    self.assert_process_stopped(pid)
                record = json.loads(self.task("show", ident).stdout)
                self.assertEqual((record["status"], record["exit_code"]), ("failed", 128 + sig))
                self.assertIn(sig.name, " ".join(record["errors"]))

    def test_reaper_marks_dead_launchers_failed_on_list_show_and_start(self):
        process, ident, leader, child = self.running_task()
        process.kill()
        process.communicate(timeout=5)
        record = json.loads(self.task("show", ident).stdout)
        self.assertEqual(record["status"], "failed")
        for pid in (leader, child):
            self.assert_process_stopped(pid)
        state = self.state / "tasks" / ident / "task.json"
        record.update(status="running", pid=process.pid, pid_identity="dead", child_pid=None)
        state.write_text(json.dumps(record))
        self.assertEqual(json.loads(self.task("list").stdout)["status"], "failed")
        state.write_text(json.dumps(record))
        self.task("start", "--agent", "codex", "--repo", str(self.repo), "--brief", str(self.root / "missing.md"), ok=False)
        self.assertEqual(json.loads(state.read_text())["status"], "failed")

    def test_nonfixture_cli_uses_real_home_state_and_policy(self):
        real, fake = self.root / "account", self.root / "spoof"
        trusted = real / ".config/fleetwright"
        trusted.mkdir(parents=True)
        fake.mkdir()
        (trusted / "config.toml").write_text(
            'state_dir = "~/.state"\ndata_classes = [{glob="~/private",class="private"}]\n'
            '[providers]\nprivate = []\n')
        brief = real / "private/brief.md"
        brief.parent.mkdir()
        brief.touch()
        script = ("import pwd,runpy,sys,types; p,home,*args=sys.argv[1:]; "
                  "pwd.getpwuid=lambda uid:types.SimpleNamespace(pw_dir=home); "
                  "sys.argv=[p,*args]; runpy.run_path(p, run_name='__main__')")
        env = {**self.env, "HOME": str(fake), "XDG_STATE_HOME": str(fake), "XDG_CONFIG_HOME": str(fake),
               "AGENT_LEDGER_DB": str(fake / "injected.db")}
        env.pop("FLEETWRIGHT_TASK_TEST")
        result = subprocess.run([sys.executable, "-I", "-c", script, str(ROOT / "bin/agent-task"), str(real),
                                 "start", "--agent", "codex", "--repo", str(self.repo), "--brief", str(brief)],
                                env=env, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=5)
        self.assertIn("data class private", result.stderr)
        self.assertFalse(self.state.exists())
        self.assertFalse((real / ".state/tasks").exists())

    def test_policy_realpaths_glob_prefixes_and_case_insensitive_volumes(self):
        sys.path.insert(0, str(ROOT / "lib"))
        from fleetwright import task_policy
        private = self.root / "Private"
        private.mkdir()
        alias = self.root / "Alias"
        alias.symlink_to(private)
        for glob in (alias, alias / "**" / "Credential"):
            policy = task_policy.Policy(
                {"data_classes": [{"glob": str(glob), "class": "secret"}], "providers": {"secret": []}}, "claude")
            with self.assertRaisesRegex(ValueError, "secret"):
                policy.check(private / "Credential")
            with patch.object(task_policy, "ignores_case", return_value=True):
                with self.assertRaisesRegex(ValueError, "secret"):
                    policy.check(self.root / "private" / "credential")
            with patch.object(task_policy, "ignores_case", return_value=False):
                policy.check(self.root / "private" / "credential")


class TestModeRootTest(unittest.TestCase):
    def test_test_config_inside_projects_root_or_above_home_is_refused(self):
        import pwd
        from fleetwright import config as fw_config
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "Projects" / "work").mkdir(parents=True)
            fake = pwd.struct_passwd(("u", "x", os.getuid(), os.getgid(), "", str(home), "/bin/sh"))
            for test_config in (home / "Projects" / "t.toml", Path(tmp) / "t.toml"):
                test_config.write_text(f'state_dir = "{test_config.parent}/state"\n')
                with self.subTest(config=test_config), \
                        patch.dict(os.environ, {"FLEETWRIGHT_TASK_TEST": "1", "FLEETWRIGHT_CONFIG": str(test_config)}), \
                        patch.object(fw_config.pwd, "getpwuid", return_value=fake):
                    with self.assertRaisesRegex(ValueError, "outside the projects root"):
                        fw_config.prepare_owner_cli("task")
                fw_config.settings.cache_clear()
