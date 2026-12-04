from contextlib import redirect_stderr, redirect_stdout
import io
import json
import subprocess
import sys
import time
from unittest.mock import patch

from test_workflows import TemporaryHome
from fleetwright import smoke


class PlanOptions(TemporaryHome):
    def setUp(self):
        super().setUp()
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
