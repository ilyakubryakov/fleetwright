"""Exercise the team CLI with real Git and an offline task worker."""

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TeamTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = Path(scratch.name)
        self.repo = folder / "project"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Team Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("commit", "--allow-empty", "-m", "Initial project")
        worker = folder / "fixture-codex"
        worker.write_text(f"#!{sys.executable}\n"
                          "from pathlib import Path\n"
                          "import os, sys, time\n"
                          "text = sys.stdin.read()\n"
                          "if text.startswith('wait for release'):\n"
                          "    Path(os.environ['TEAM_TEST_READY']).touch()\n"
                          "    end = time.monotonic() + 10\n"
                          "    while not Path(os.environ['TEAM_TEST_RELEASE']).exists() and time.monotonic() < end:\n"
                          "        time.sleep(0.02)\n"
                          "if not text.startswith('no changes'):\n"
                          "    Path('result.txt').write_text(text)\n"
                          "Path(sys.argv[sys.argv.index('-o') + 1]).write_text('Done\\n')\n")
        worker.chmod(0o700)
        self.brief = folder / "brief.md"
        self.brief.write_text("Fixture task result\n")
        self.state = folder / "state"
        self.ready = folder / "ready"
        self.release = folder / "release"
        config = folder / "config.toml"
        config.write_text(f'state_dir = "{self.state}"\n[agents]\ncodex = "{worker}"\n')
        self.env = {**os.environ, "FLEETWRIGHT_CONFIG": str(config), "FLEETWRIGHT_TASK_TEST": "1",
                    "TEAM_TEST_READY": str(self.ready), "TEAM_TEST_RELEASE": str(self.release),
                    "XDG_CONFIG_HOME": str(folder / "config")}
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)

    def git(self, *args, cwd=None):
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd or self.repo,
                                capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def cli(self, name, *args, ok=True, cwd=None):
        result = subprocess.run([sys.executable, str(ROOT / "bin" / name), *args], cwd=cwd or self.repo,
                                env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=20, check=False)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def board(self, *args, **kwargs):
        result = self.cli("agent-team", *args, "--json", **kwargs)
        return json.loads(result.stdout) if result.returncode == 0 else result.stderr

    def task(self):
        run = self.cli("agent-task", "start", "--agent", "codex", "--repo", str(self.repo),
                       "--brief", str(self.brief))
        ident = re.search(r"Task ([0-9a-f]{12}) started", run.stdout)[1]
        return json.loads(self.cli("agent-task", "show", ident).stdout)

    def add(self, title, *args):
        return self.board("add", "--title", title, "--worker", "codex", "--reviewer", "claude", *args)["id"]

    def approve(self, item, result):
        return self.board("review", item, "--reviewer", "claude", "--commit", result["commit"],
                          "--verdict", "approve")

    def test_board_checks_exact_review_before_merging_and_unblocking(self):
        first = self.add("Set up project")
        dependent = self.add("Use setup", "--depends-on", first)
        self.assertEqual(self.board("show", dependent)["status"], "blocked")
        record = self.task()
        self.assertIn("blocked", self.board("bind", dependent, record["id"], ok=False))
        bound = self.board("bind", first, record["id"])
        self.assertEqual(bound["status"], "awaiting-review")
        self.assertEqual(self.board("bind", first, record["id"])["attempts"], [record["id"]])
        self.assertIn("cannot merge", self.board("merge", first, "--yes", ok=False))
        note = self.board("note", first, "--author", "codex", "--text", "Ready for review")
        self.assertEqual(note["notes"][0]["text"], "Ready for review")
        self.assertIn("independent reviewer", self.board("review", first, "--reviewer", "codex", "--commit",
                                                        record["commit"], "--verdict", "approve", ok=False))
        self.assertIn("exact current commit", self.board("review", first, "--reviewer", "claude", "--commit",
                                                        record["base"], "--verdict", "approve", ok=False))
        self.assertEqual(self.approve(first, record)["status"], "approved")
        mismatch = self.cli("agent-task", "merge", record["id"], "--expect-commit", record["base"], ok=False)
        self.assertIn("expected commit", mismatch.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), record["base"])
        self.assertEqual(self.board("merge", first, "--yes")["status"], "merged")
        self.assertEqual(self.board("cleanup", first, "--yes")["status"], "merged")
        self.assertFalse(Path(record["worktree"]).exists())
        self.assertEqual(self.board("show", dependent)["status"], "ready")

    def test_revision_change_makes_review_ineffective_and_board_spans_worktrees(self):
        ident = self.add("Implement change")
        record = self.task()
        worktree = Path(record["worktree"])
        self.board("bind", ident, record["id"])
        self.assertEqual(self.board("list", cwd=worktree)["items"][0]["id"], ident)
        self.approve(ident, record)
        self.git("commit", "--allow-empty", "-m", "New revision", cwd=worktree)
        self.assertEqual(self.board("show", ident)["status"], "invalid-result")
        self.assertIn("cannot merge", self.board("merge", ident, "--yes", ok=False))
        self.assertEqual(self.git("rev-parse", "HEAD"), record["base"])

    def test_changes_requested_allows_new_attempt_without_reusing_old_review(self):
        ident = self.add("Implement change")
        before = self.task()
        self.board("bind", ident, before["id"])
        rejected = self.board("review", ident, "--reviewer", "claude", "--commit", before["commit"],
                              "--verdict", "changes-requested", "--note", "Please add a test")
        self.assertEqual(rejected["status"], "changes-requested")
        self.brief.write_text("Revised fixture task result\n")
        after = self.task()
        revised = self.board("bind", ident, after["id"])
        self.assertEqual(revised["status"], "awaiting-review")
        self.assertIsNone(revised["review"])
        self.assertEqual(revised["attempts"], [before["id"], after["id"]])
        self.assertEqual(revised["reviews"], rejected["reviews"])

    def test_reserved_start_resumes_and_never_duplicates_a_completed_attempt(self):
        ident = self.add("Implement change")
        start = ("start", ident, "--brief", str(self.brief))
        denied = self.board(*start, "--eligible", "claude", ok=False)
        self.assertIn("assigned worker", denied)
        self.assertEqual(self.board("show", ident)["attempts"], [])
        saved = self.brief.read_text()
        self.brief.unlink()
        self.board(*start, "--eligible", "codex", ok=False)
        reserved = self.board("show", ident)
        self.assertEqual(reserved["status"], "starting")
        self.assertEqual(reserved["attempts"], [reserved["task_id"]])
        self.brief.write_text(saved)
        finished = self.board(*start, "--eligible", "codex")
        self.assertEqual(finished["status"], "awaiting-review")
        self.assertEqual(finished["task_id"], reserved["task_id"])
        replay = self.board(*start, "--eligible", "codex")
        self.assertEqual(replay, finished)
        records = [json.loads(row) for row in self.cli("agent-task", "list").stdout.splitlines()]
        self.assertEqual([record["id"] for record in records], [finished["task_id"]])

    def test_reserved_start_checks_original_base_before_explicit_retry(self):
        ident = self.add("Implement change")
        start = ("start", ident, "--eligible", "codex", "--brief", str(self.brief))
        self.brief.unlink()
        self.board(*start, ok=False)
        reserved = self.board("show", ident)
        self.git("commit", "--allow-empty", "-m", "Change target HEAD")
        self.brief.write_text("Fixture task result\n")
        self.assertIn("expected base commit", self.board(*start, ok=False))
        self.assertEqual(self.board("show", ident)["task_id"], reserved["task_id"])
        retry = self.board(*start, "--retry")
        self.assertEqual(retry["status"], "awaiting-review")
        self.assertEqual(retry["attempts"], [reserved["task_id"], retry["task_id"]])

    def test_explicit_base_checks_fresh_and_existing_reservations_before_spending_budget(self):
        ident = self.add("Begin from a verified draft")
        args = ("start", ident, "--eligible", "codex", "--brief", str(self.brief))
        original = self.git("rev-parse", "HEAD")
        self.board("limits", "--starts", "2")
        self.assertIn("expected base commit", self.board(*args, "--expect-base", "0" * len(original), ok=False))
        self.assertEqual(self.board("limits")["usage"]["starts_reserved"], 0)
        self.assertEqual(self.board("show", ident)["attempts"], [])

        self.brief.unlink()
        self.board(*args, "--expect-base", original, ok=False)
        reserved = self.board("show", ident)
        self.assertEqual(reserved["base"], original)
        self.brief.write_text("Fixture task result\n")
        self.git("commit", "--allow-empty", "-m", "New target base")
        updated = self.git("rev-parse", "HEAD")
        self.assertIn("reserved attempt", self.board(*args, "--expect-base", updated, ok=False))
        self.assertIn("target checkout", self.board(*args, "--expect-base", original, ok=False))
        self.assertEqual(self.board("show", ident)["attempts"], [reserved["task_id"]])
        self.assertEqual(self.board("limits")["usage"]["starts_reserved"], 1)

        finished = self.board(*args, "--expect-base", updated, "--retry")
        self.assertEqual(finished["status"], "awaiting-review")
        self.assertEqual(finished["base"], updated)
        self.assertIn("existing attempt", self.board(*args, "--expect-base", original, ok=False))
        self.assertEqual(self.board("limits")["usage"]["starts_reserved"], 2)

    def test_worker_profile_uses_project_routing_unless_explicit(self):
        first = self.add("Set up project profile")
        second = self.add("Override project profile")
        self.cli("agent-console", "routing", "--profile", "codex=machine")
        self.cli("agent-console", "routing", "--project", ".", "--profile", "codex=project")
        for card, expected, extra in ((first, "project", ()), (second, "explicit", ("--profile", "explicit"))):
            result = self.board("start", card, "--eligible", "codex", "--brief", str(self.brief), *extra)
            task_record = json.loads(self.cli("agent-task", "show", result["task_id"]).stdout)
            self.assertEqual(task_record["profile"], expected)

    def test_worker_profile_follows_the_target_linked_checkout(self):
        linked = self.repo.parent / "release-worktree"
        self.git("worktree", "add", "-b", "release", str(linked))
        self.cli("agent-console", "routing", "--project", ".", "--profile", "codex=main-checkout")
        self.cli("agent-console", "routing", "--project", ".", "--profile", "codex=target-checkout", cwd=linked)
        card = self.board("add", "--title", "Implement in release", "--worker", "codex",
                          "--reviewer", "claude", cwd=linked)["id"]
        result = self.board("start", card, "--eligible", "codex", "--brief", str(self.brief))
        record = json.loads(self.cli("agent-task", "show", result["task_id"]).stdout)
        self.assertEqual((record["branch"], record["profile"]), ("release", "target-checkout"))

    def test_unsupported_implementation_mode_does_not_spend_budget(self):
        ident = self.board("add", "--title", "Implement", "--worker", "claude", "--reviewer", "codex")["id"]
        self.board("limits", "--starts", "1")
        error = self.board("start", ident, "--eligible", "claude", "--brief", str(self.brief),
                           "--permissions", "workspace", ok=False)
        self.assertIn("does not support", error)
        self.assertEqual(self.board("show", ident)["attempts"], [])
        self.assertEqual(self.board("limits")["usage"]["starts_reserved"], 0)
        error = self.board("start", ident, "--eligible", "claude", "--brief", str(self.brief),
                           "--profile", " ", ok=False)
        self.assertIn("profile must be nonempty", error)
        self.assertEqual(self.board("limits")["usage"]["starts_reserved"], 0)

    def test_project_budget_counts_reservations_once_including_an_interrupted_launch(self):
        first = self.add("Implement primary change")
        second = self.add("Implement follow-up")
        self.board("limits", "--starts", "1", "--worker-seconds", "20")
        command = ("start", first, "--eligible", "codex", "--brief", str(self.brief))
        saved = self.brief.read_text()
        self.brief.unlink()
        self.board(*command, "--timeout", "9", ok=False)
        reservation = self.board("show", first)
        self.assertIn("already has run limits", self.board(*command, "--timeout", "8", ok=False))
        self.brief.write_text(saved)
        completed = self.board(*command)
        self.assertEqual(completed["task_id"], reservation["task_id"])
        self.assertEqual(self.board("limits")["usage"], {"active": 0, "starts_reserved": 1,
                                                       "worker_seconds_reserved": 9, "effective_parallel": 0})

        command = ("start", second, "--eligible", "codex", "--brief", str(self.brief))
        self.assertIn("start budget exhausted", self.board(*command, "--timeout", "11", ok=False))
        self.board("limits", "--starts", "2")
        self.assertIn("11 seconds left", self.board(*command, "--timeout", "12", ok=False))
        self.assertEqual(self.board("show", second)["attempts"], [])
        self.board(*command, "--timeout", "11")
        self.assertEqual(self.board("list")["usage"]["worker_seconds_reserved"], 20)
        self.assertEqual(self.board("limits", "--starts", "0")["usage"]["starts_reserved"], 2)

    def test_existing_board_migrates_on_edit_and_keeps_cards(self):
        ident = self.add("Existing card")
        path = next((self.state / "teams").glob("*.json"))
        raw = json.loads(path.read_text())
        raw["version"] = 1
        raw.pop("limits")
        path.write_text(json.dumps(raw))
        self.assertEqual(self.board("limits")["limits"], {"parallel": 0, "starts": 0, "worker_seconds": 0})
        self.assertEqual(json.loads(path.read_text())["version"], 1)
        self.board("limits", "--parallel", "2")
        migrated = json.loads(path.read_text())
        self.assertEqual(migrated["version"], 2)
        self.assertEqual(migrated["items"][0]["id"], ident)
        self.assertEqual(migrated["limits"]["parallel"], 2)

    def test_live_run_can_tighten_the_project_parallel_limit(self):
        first = self.add("First worker")
        second = self.add("Second worker")
        self.board("limits", "--parallel", "2")
        self.brief.write_text("wait for release\n")
        args = ("start", first, "--eligible", "codex", "--brief", str(self.brief), "--parallel", "1")
        with subprocess.Popen([sys.executable, str(ROOT / "bin/agent-team"), *args], cwd=self.repo,
                              env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as worker:
            try:
                deadline = time.monotonic() + 5
                while not self.ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.ready.exists())
                usage = self.board("list")["usage"]
                self.assertEqual((usage["active"], usage["effective_parallel"]), (1, 1))
                denied = self.board("start", second, "--eligible", "codex", "--brief", str(self.brief), ok=False)
                self.assertIn("parallel limit 1", denied)
                self.assertEqual(self.board("show", second)["attempts"], [])
            finally:
                self.release.touch()
            self.assertEqual(worker.wait(timeout=10), 0, worker.stderr.read())
        self.assertEqual(self.board("list")["usage"]["effective_parallel"], 2)
        self.assertEqual(self.board("start", second, "--eligible", "codex", "--brief", str(self.brief))["status"],
                         "awaiting-review")

    def test_start_rejects_a_transient_lock_on_an_unlaunched_reservation(self):
        ident = self.add("Launch retry")
        args = ("start", ident, "--eligible", "codex", "--brief", str(self.brief))
        saved = self.brief.read_text()
        self.brief.unlink()
        self.board(*args, ok=False)
        lock_path = next((self.state / "teams").glob(f"*.{ident}.launch"))
        self.brief.write_text(saved)
        with lock_path.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            self.assertIn("lock is busy", self.board(*args, ok=False))
            self.assertEqual(self.board("show", ident)["status"], "starting")
            reserved = self.state / "tasks" / self.board("show", ident)["task_id"]
            reserved.mkdir(parents=True)
            self.assertEqual(self.board("show", ident)["status"], "invalid-result")
            self.assertIn("lock is busy", self.board(*args, ok=False))
            fcntl.flock(handle, fcntl.LOCK_EX)
            existing = self.task()
            self.assertIn("active launch", self.board("bind", ident, existing["id"], ok=False))
            reserved.rmdir()
        self.assertEqual(self.board(*args)["status"], "awaiting-review")

    def test_owner_escalation_is_explicit_and_recovers_an_already_submitted_question(self):
        first = self.add("Prerequisite")
        blocked = self.add("Blocked change", "--depends-on", first)
        self.env["FLEETWRIGHT_ASK_TEST"] = "1"
        result = self.board("escalate", blocked, "--question", "Can the prerequisite be dropped?", ok=False)
        self.assertIn("--notify", result)
        self.assertEqual(json.loads(self.cli("agent-ask", "list", "--json").stdout), [])
        self.assertIn("blocked, failed, or unresolved",
                      self.board("escalate", first, "--question", "Check this", "--notify", ok=False))
        command = ("escalate", blocked, "--question", "Can the prerequisite be dropped?", "--notify")
        escalated = self.board(*command)
        question_id = escalated["escalations"][0]["ask_id"]
        record = json.loads(self.cli("agent-ask", "show", question_id, "--json").stdout)
        self.assertIn(blocked, record["question"])
        self.assertNotIn("token", record)
        self.assertEqual(self.board(*command), escalated)

        path = next((self.state / "teams").glob("*.json"))
        raw = json.loads(path.read_text())
        raw["items"][1]["escalations"][0]["ask_id"] = None
        path.write_text(json.dumps(raw))
        self.assertEqual(self.board(*command), escalated)
        self.assertEqual(len(json.loads(self.cli("agent-ask", "list", "--json").stdout)), 1)

    def test_explicit_notification_on_blocked_start_is_generic_and_idempotent(self):
        first = self.add("Prerequisite")
        blocked = self.add("Blocked change", "--depends-on", first)
        self.env["FLEETWRIGHT_ASK_TEST"] = "1"
        command = ("start", blocked, "--eligible", "codex", "--brief", str(self.brief))
        self.assertIn("reviewed dependencies", self.board(*command, ok=False))
        self.assertEqual(json.loads(self.cli("agent-ask", "list", "--json").stdout), [])
        for _ in range(2):
            self.assertIn("reviewed dependencies", self.board(*command, "--notify-on-failure", ok=False))
        asks = json.loads(self.cli("agent-ask", "list", "--json").stdout)
        self.assertEqual(len(asks), 1)
        self.assertIn("needs a decision", asks[0]["question"])
        self.assertEqual(self.board("show", blocked)["escalations"][0]["ask_id"], asks[0]["id"])

    def test_discarded_no_change_task_cannot_be_approved_as_merged(self):
        ident = self.add("Implement change")
        dependent = self.add("Document result", "--depends-on", ident)
        self.brief.write_text("no changes\n")
        record = self.task()
        self.assertEqual(self.board("bind", ident, record["id"])["status"], "no-change")
        self.cli("agent-task", "discard", record["id"], "--yes")
        self.assertEqual(self.board("show", ident)["status"], "no-change")
        error = self.board("review", ident, "--reviewer", "claude", "--commit", record["base"],
                           "--verdict", "approve", ok=False)
        self.assertIn("no valid result", error)
        self.assertEqual(self.board("show", dependent)["status"], "blocked")

    def test_explicit_eligibility_does_not_override_native_path_admission(self):
        ident = self.add("Implement change")
        config = Path(self.env["FLEETWRIGHT_CONFIG"])
        previous = config.read_text()
        config.write_text(f'data_classes = [{{ glob = "{self.repo}", class = "internal" }}]\n'
                          + previous + '\n[providers]\ninternal = ["claude"]\n')
        result = self.board("start", ident, "--eligible", "codex", "--brief", str(self.brief), ok=False)
        self.assertIn("data class internal", result)
        self.assertEqual(self.cli("agent-task", "list").stdout.strip(), "")

    def test_native_task_holds_the_reservation_lock_after_coordinator_exit(self):
        ident = self.add("Implement change")
        self.brief.write_text("wait for release\n")
        args = ("start", ident, "--eligible", "codex", "--brief", str(self.brief))
        first = subprocess.Popen([sys.executable, str(ROOT / "bin/agent-team"), *args], cwd=self.repo,
                                 env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 5
            while not self.ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(self.ready.exists())
            first.terminate()
            first.wait(timeout=3)
            lock_path = next((self.state / "teams").glob(f"*.{ident}.launch"))
            with lock_path.open("r+b") as handle, self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            replay = self.board(*args, "--retry")
            self.assertEqual(replay["status"], "running")
            self.assertEqual(len(replay["attempts"]), 1)
        finally:
            self.release.touch()
            if first.poll() is None:
                first.terminate()
                first.wait(timeout=3)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            card = self.board("show", ident)
            if card["status"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual(card["status"], "awaiting-review")
