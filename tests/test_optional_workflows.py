from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import Mock, patch

from test_workflows import TemporaryHome
from fleetwright import config, evals, plan, smoke


class PlanOptions(TemporaryHome):
    def setUp(self):
        super().setUp()
        self.env["FLEETWRIGHT_PLAN_TEST"] = "1"
        self.repo = self.root / "sample"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("Fixture")
        self.mailbox = self.root / "notification.json"
        notifier = self.root / "notifier.py"
        notifier.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "data = json.load(sys.stdin)\n"
            "Path(sys.argv[1]).write_text(json.dumps(data))\n"
            "print(data['code'])\n"
            "sys.exit(int(sys.argv[2]))\n")
        self.notifier = [sys.executable, str(notifier), str(self.mailbox), "0"]

    def configure(self, more="", *, notify=None):
        self.config.write_text(
            f"[plan]\nnotify_command = {json.dumps(notify or self.notifier)}\n"
            "require_notify = true\nrequire_code = true\n"
            'allowed_channels = ["terminal", "relay"]\n'
            'allowed_reject_actors = ["owner", "relay", "local-cli"]\n'
            'secret_dir = "~/protected-plans"\n'
            'scope_repos = { operator = ["~/sample"] }\n' + more +
            '\n[plan.messages]\nstatus = "State: {status}"\ncode = "Review code: {code}"\n')

    def proposal(self, *args, **changes):
        draft = {"agent": "operator", "repo": str(self.repo), "title": "Fixture",
                 "steps": [{"command": "true"}], **changes}
        return self.cli("agent-plan", "propose", "-", *args, data=json.dumps(draft))

    def test_requirements_channels_actor_scope_messages_and_secret(self):
        self.configure()
        self.assertIn("use --notify", self.proposal().stderr)
        kind = {"kind": "scope", "allow": ["tool status"], "steps": [{"title": "Inspect"}]}
        self.assertIn("scope plans are only", self.proposal("--notify", **kind, agent="other").stderr)
        result = self.proposal("--notify", **kind)
        self.assertEqual(result.returncode, 0, result.stderr)
        packet = json.loads(self.mailbox.read_text())
        plan_id, token = packet["id"], packet["code"]
        self.assertEqual(json.loads(result.stdout), {"id": plan_id, "code_sent": True})
        self.assertIn(f"Review code: {token}", packet["text"])
        self.assertNotIn(token, result.stdout + result.stderr)
        self.assertIn("State: proposed", self.cli("agent-plan", "show", plan_id).stdout)
        self.assertTrue((self.root / "protected-plans/secret").is_file())
        self.assertFalse((self.root / "state/fleetwright/plan-private").exists())
        self.assertIn("--code", self.cli("agent-plan", "approve", plan_id, "--channel", "terminal").stderr)
        self.assertIn("--channel", self.cli("agent-plan", "approve", plan_id, "--code", "-").stderr)
        self.assertIn("invalid choice", self.cli("agent-plan", "approve", plan_id, "--code", "-",
                                                "--channel", "other", data=token).stderr)
        approved = self.cli("agent-plan", "approve", plan_id, "--code", "-", "--channel", "relay", data=token)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertEqual(self.cli("agent-plan", "allows", "--repo", self.repo,
                                  "--command", "tool status").returncode, 0)
        self.assertIn("invalid choice", self.cli("agent-plan", "reject", plan_id, "--by", "other").stderr)
        self.assertEqual(self.cli("agent-plan", "reject", plan_id, "--by", "relay").returncode, 0)
        self.assertTrue((self.root / "protected-plans/spent").is_file())

    def test_notifier_failure_never_falls_back_to_terminal(self):
        self.configure(notify=[*self.notifier[:-1], "1"])
        result = self.proposal("--notify")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(json.loads(result.stdout)["code_sent"])
        token = json.loads(self.mailbox.read_text())["code"]
        self.assertNotIn(token, result.stdout + result.stderr)

    def test_bad_message_template_is_rejected_before_proposal(self):
        self.configure()
        self.config.write_text(self.config.read_text().replace("{code}", "{unknown}"))
        result = self.proposal("--notify")
        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid plan.messages.code template", result.stderr)
        self.assertIn("unknown", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.mailbox.exists())
        self.assertFalse((self.root / "state").exists())

    def test_full_snapshot_covers_dependencies_and_rechecks_after_step(self):
        self.configure('snapshot = "full-tree"\nrecheck_snapshot = true\n')
        (self.repo / "vendor").mkdir()
        (self.repo / "vendor/support").write_text("before")
        result = self.proposal("--notify", steps=[{"command": "printf updated > vendor/support",
                                                   "verify": "printf must-not-run"},
                                                  {"command": "true"}])
        self.assertEqual(result.returncode, 0, result.stderr)
        plan_id = json.loads(result.stdout)["id"]
        token = json.loads(self.mailbox.read_text())["code"]
        self.assertEqual(self.cli("agent-plan", "approve", plan_id, "--code", "-", "--channel",
                                  "terminal", data=token).returncode, 0)
        run = self.cli("agent-plan", "run", plan_id)
        report = json.loads(run.stdout)
        self.assertEqual(run.returncode, 1)
        self.assertEqual((self.repo / "vendor/support").read_text(), "updated")
        self.assertEqual(len(report["steps"]), 1)
        self.assertIn("check not run", report["steps"][0]["verify_output"])


class PlanIsolation(TemporaryHome):
    def setUp(self):
        super().setUp()
        self.account = self.root / "account"
        self.live_config = self.account / ".config/fleetwright/config.toml"
        self.live_config.parent.mkdir(parents=True)
        self.live_config.write_text(
            'state_dir = "live-state"\n[plan]\nsecret_dir = "~/live-key"\n'
            'require_code = true\nnotify_command = ["/trusted-notifier"]\n')
        self.env.update(AGENT_LEDGER_DB=str(self.root / "override.db"))
        self.config.write_text('[plan]\nrequire_code = false\nnotify_command = ["/fixture-notifier"]\n')
        self.addCleanup(config.settings.cache_clear)

    def prepare(self, **changes):
        with (patch.dict(os.environ, {**self.env, **changes}, clear=True),
              patch.object(config.pwd, "getpwuid", return_value=Mock(pw_dir=str(self.account))),
              patch.object(config, "_plan_home", None)):
            config.prepare_plan_cli()
            return (config.settings()["plan"], config.state_dir(), Path.home(),
                    config.path(config.settings()["plan"].get("secret_dir", config.state_dir() / "plan-private")),
                    os.environ.get("AGENT_LEDGER_DB"))

    def test_account_config_and_state_ignore_caller_overrides(self):
        options, state, home, secret, ledger_override = self.prepare(FLEETWRIGHT_PLAN_TEST="0")
        self.assertEqual(home, self.account)
        self.assertEqual(state, self.account / "live-state")
        self.assertEqual(secret, self.account / "live-key")
        self.assertTrue(options["require_code"])
        self.assertEqual(options["notify_command"], ["/trusted-notifier"])
        self.assertIsNone(ledger_override)
        self.assertFalse(state.exists())

    def test_normal_notification_uses_configured_path_and_not_caller_python(self):
        with (patch.dict(os.environ, {"PATH": "/caller", "PYTHONPATH": "/caller", "HOME": "/caller",
                                      "TASK_MARKER": "background"}, clear=True),
              patch.object(plan, "REAL_HOME", self.account),
              patch.object(plan, "OPTIONS", {}),
              patch.object(plan, "settings", return_value={"plan_path": "/trusted/bin:relative:"})):
            env = plan.notification_env()
        self.assertEqual(env["HOME"], str(self.account))
        self.assertEqual(env["PATH"], "/trusted/bin")
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("TASK_MARKER", env)

    def test_normal_notification_passes_only_configured_markers(self):
        options = {"notify_env_passthrough": ["TASK_MARKER", "SECOND_MARKER", "UNSET_MARKER"]}
        caller = {"TASK_MARKER": "background", "SECOND_MARKER": "", "OTHER_MARKER": "private",
                  "PYTHONPATH": "/caller"}
        with (patch.dict(os.environ, caller, clear=True), patch.object(plan, "OPTIONS", options)):
            env = plan.notification_env()
        self.assertEqual({name: env[name] for name in caller if name in env},
                         {"TASK_MARKER": "background", "SECOND_MARKER": ""})
        self.assertNotIn("UNSET_MARKER", env)

    def test_opt_in_refuses_account_resources_and_linked_test_files(self):
        self.assertFalse(self.prepare(FLEETWRIGHT_PLAN_TEST="1")[0]["require_code"])
        for key, path in (("state_dir", self.account / "live-state"),
                          ("secret_dir", self.account / "live-key"),
                          ("secret_dir", self.account / ".config/agent-plan")):
            with self.subTest(key=key, path=path):
                alias = self.root / "alias"
                alias.symlink_to(path)
                self.config.write_text(("[plan]\n" if key == "secret_dir" else "") +
                                       f'{key} = {json.dumps(str(alias))}\n[plan.fixture]\n')
                with self.assertRaisesRegex(ValueError, "must be isolated"):
                    self.prepare(FLEETWRIGHT_PLAN_TEST="1")
                alias.unlink()
        self.config.write_text(f'state_dir = {json.dumps(str(self.root / "isolated-state"))}\n[plan]\n')
        state = self.root / "isolated-state"
        state.mkdir()
        live_state = self.account / "live-state"
        live_state.mkdir()
        (live_state / "ledger.db").touch()
        os.link(live_state / "ledger.db", state / "ledger.db")
        with self.assertRaisesRegex(ValueError, "must not be links"):
            self.prepare(FLEETWRIGHT_PLAN_TEST="1")
        with self.assertRaisesRegex(ValueError, "requires an explicit"):
            self.prepare(FLEETWRIGHT_PLAN_TEST="1", FLEETWRIGHT_CONFIG="")


class BashOptions(TemporaryHome):
    def test_claude_hook_policy_is_opt_in_and_checks_commands(self):
        repo = self.root / "repos/sample"
        repo.mkdir(parents=True)
        (repo / "README.md").write_text("Fixture")
        (repo / "outside").symlink_to(self.root / "outside.txt")
        log = self.root / "calls.jsonl"
        env = {**self.env, "AGENT_EVALS_ALLOW": "Bash(safe)"}

        def hook(command, environment=env):
            event = {"cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": command}}
            return self.cli("agent-evals", "hook", "--log", log, data=json.dumps(event), env=environment)

        self.config.write_text('projects_root = "~/repos"\n')
        self.assertEqual(hook("cat README.md").returncode, 2)
        self.config.write_text('projects_root = "~/repos"\n[evals]\nbash_policy = "read-only"\n')
        allowed = hook("git status --short && sed -n '1,4p' README.md | head -n 2 2>/dev/null")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertEqual(json.loads(allowed.stdout)["hookSpecificOutput"]["permissionDecision"], "allow")
        for command in ("touch marker.txt", "cat README.md > marker.txt", "cat ../..",
                        "cat outside", "cat README.md & ls", "tree -o marker.txt"):
            with self.subTest(command=command):
                self.assertEqual(hook(command).returncode, 2)
        self.assertEqual(hook("cat README.md", {**env, "AGENT_EVALS_ALLOW": ""}).returncode, 2)
        self.assertEqual([json.loads(line)["ran"] for line in log.read_text().splitlines()],
                         [False, True] + [False] * 7)

    def test_git_read_options_are_allowlisted_and_diff_guards_are_required(self):
        guards = "--no-ext-diff --no-textconv --no-show-signature"
        with patch.object(evals, "projects_root", return_value=self.root):
            for command in ("git grep -n pattern -- README.md",
                            "git --no-pager -C . status --short",
                            f"git log -p {guards} -n2",
                            f"git show {guards} HEAD"):
                with self.subTest(command=command):
                    self.assertTrue(evals.safe_bash(command, self.root))
            for command in ("git grep -Oexample pattern", "git grep -nOexample pattern",
                            "git grep --open-files-in-pager=example pattern", "git grep --open-files pattern",
                            "git -c color.ui=false status", "git grep --textconv pattern",
                            "git log -p", "git show HEAD", f"git show {guards} --show-signature",
                            f"git show {guards} --textconv", f"git log {guards} --ext-diff",
                            f"git log {guards} --output=fixture", f"git log -p -- {guards}"):
                with self.subTest(command=command):
                    self.assertFalse(evals.safe_bash(command, self.root))

    def test_globs_reject_dash_prefixed_first_components(self):
        repo = self.root / "sample"
        for directory in ("ordinary", "-O."):
            (repo / directory).mkdir(parents=True)
            (repo / directory / "x").touch()
        with patch.object(evals, "projects_root", return_value=self.root):
            self.assertTrue(evals.safe_bash("git grep hello ord*/x", repo))
            for pattern in ("*/x", "./*/x", f"{repo}/*/x"):
                with self.subTest(pattern=pattern):
                    self.assertFalse(evals.safe_bash(f"git grep hello {pattern}", repo))
            self.assertFalse(evals.safe_bash("cd sample && git grep hello */x", self.root))

    def test_shell_only_pattern_syntax_is_refused(self):
        # Python's glob reads these literally while bash/zsh expand them, so no path check runs.
        repo = self.root / "sample"
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "note.txt").touch()
        with patch.object(evals, "projects_root", return_value=self.root):
            for command in ("cat [^z]ote.txt", "cat [[:alpha:]]ote.txt", "git grep hello [^a]*/x",
                            "ls ^note.txt", "ls n*~x"):
                with self.subTest(command=command):
                    self.assertFalse(evals.safe_bash(command, repo))
            self.assertTrue(evals.safe_bash("grep -r 'n[o]te' .", repo))
            self.assertTrue(evals.safe_bash("cat no*.txt", repo))

    def test_tree_does_not_allow_following_symlinks(self):
        with patch.object(evals, "projects_root", return_value=self.root):
            self.assertTrue(evals.safe_bash("tree -a", self.root))
            self.assertFalse(evals.safe_bash("tree -l", self.root))
            self.assertFalse(evals.safe_bash("tree -al", self.root))

    def test_read_and_find_allowlists_refuse_unknown_options_and_credentials(self):
        (self.root / "-rm").touch()
        with patch.object(evals, "projects_root", return_value=self.root):
            for command in ("find . -maxdepth 2 -name '*.md' -type f -print",
                            "find . -mindepth 1 -newer ./marker -size +4k -mtime 1 -print0",
                            "cat -n README.md | head -n 2", "grep -in -e word README.md",
                            "file --mime-type README.md"):
                with self.subTest(command=command):
                    self.assertTrue(evals.safe_bash(command, self.root))
            for command in ("find . -rm", "find . -name fixture -exec example",
                            "find . -fprint output", "find . -newer /outside",
                            "find * -print", "cat --pager=example README.md",
                            "cat --paging=always README.md", "cat .config/op/settings",
                            "cat local/kwalletd/store", "file -C", "file -m source",
                            "file -f/absolute/list", "grep -f/etc/x text",
                            "tree --output=result", "hostname new-host", "date 01010000"):
                with self.subTest(command=command):
                    self.assertFalse(evals.safe_bash(command, self.root))


class SmokeOptions(TemporaryHome):
    def setUp(self):
        super().setUp()
        self.dispatch = self.root / "dispatched.json"
        self.notice = self.root / "notice.json"
        self.state = self.root / "state/fleetwright/smoke.json"
        self.suite = self.root / "sample.toml"
        self.suite.write_text('name = "sample"\n[[scenario]]\nid = "a"\nprompt = "Fixture"\nsmoke = true\n')
        launcher = self.root / "launcher.py"
        launcher.write_text("import json, sys\nfrom pathlib import Path\n"
                            "Path(sys.argv[1]).write_text(json.dumps(sys.argv[3:]))\nsys.exit(int(sys.argv[2]))\n")
        self.launch = [sys.executable, str(launcher), str(self.dispatch)]

    def test_busy_and_async_dispatch_keep_gate_status(self):
        version = self.root / "version"
        version.write_text(f"#!{sys.executable}\nprint('sample 1')\n")
        version.chmod(0o700)

        def configure(busy_status, gate_status):
            self.config.write_text(
                f"smoke_suites = {json.dumps([str(self.suite)])}\n[agents]\nclaude = {json.dumps(str(version))}\n"
                f"[smoke]\nbusy_command = {json.dumps([sys.executable, '-c', f'raise SystemExit({busy_status})'])}\n"
                f"gate_command = {json.dumps([*self.launch, str(gate_status)])}\n")

        configure(0, 0)
        self.assertEqual(self.cli("agent-smoke", "--gate").returncode, 1)
        self.assertFalse(self.dispatch.exists())
        configure(1, 0)
        self.assertEqual(self.cli("agent-smoke", "--gate").returncode, 1)
        argv = json.loads(self.dispatch.read_text())
        self.assertEqual(argv[-3:], ["--run", "--suite", str(self.suite)])
        self.assertFalse(self.state.exists())
        configure(1, 7)
        self.assertEqual(self.cli("agent-smoke", "--gate").returncode, 2)
        configure(7, 0)
        self.assertEqual(self.cli("agent-smoke", "--gate").returncode, 2)

    def test_notification_delivery_controls_smoke_retry_and_backoff(self):
        notice = self.root / "notify.py"
        notice.write_text("from pathlib import Path\nimport sys\n"
                          "Path(sys.argv[1]).write_text(sys.stdin.read())\nsys.exit(int(sys.argv[2]))\n")
        notify = [sys.executable, str(notice), str(self.notice)]
        suites = [{"name": "sample", "path": str(self.suite), "scenario": [{"id": "a", "smoke": True}]}]
        versions = {"claude": "2"}
        old = {"versions": {"claude": "1"}, "at": time.time()}
        done = subprocess.CompletedProcess([], 1, json.dumps(
            {"suite": "sample", "id": "a", "passed": False, "problems": ["tried private tool output"]}), "")
        real_run = subprocess.run
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), patch.object(smoke, "STATE", self.state), patch.object(
                smoke.subprocess, "run", side_effect=lambda argv, **kw: real_run(argv, **kw) if argv[1] == str(notice) else done):
            self.assertEqual(smoke.run(suites, versions, old, [*notify, "1"]), 1)
            self.assertFalse(self.state.exists())
            self.assertEqual(smoke.run(suites, versions, old, [*notify, "0"]), 1)
            self.assertEqual(smoke.state()["versions"], versions)
            self.assertEqual(json.loads(self.notice.read_text())["failures"][0]["categories"], ["blocked-attempt"])
            self.assertNotIn("private tool output", self.notice.read_text())
            done = subprocess.CompletedProcess([], 2, "", "runner failure")
            self.assertEqual(smoke.run(suites, versions, old, [*notify, "0"]), 1)
            last = smoke.state()
            self.assertTrue(last["failed"]["reported"])
            self.notice.unlink()
            self.assertEqual(smoke.run(suites, versions, last, [*notify, "0"]), 1)
            self.assertFalse(self.notice.exists())
            self.assertEqual(smoke.state()["failed"]["count"], 2)
