import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "bin"


class AgentDrift(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        config = self.root / "config.toml"
        repo = self.root / "repo"
        (repo / "bin").mkdir(parents=True)
        (repo / "bin/real").write_text("")
        text = ("# CLAUDE.md - x\nLast updated: 2025-01-01.\n## Tools\nUse `bin/real` and `bin/gone`.\n"
                "See [the gone doc](./docs/gone.md) and [web](https://example.invalid/guide).\n@project-notes\n")
        (repo / "CLAUDE.md").write_text(text)
        (repo / "AGENTS.md").write_text(text.replace("CLAUDE.md", "AGENTS.md"))
        memory = self.root / "projects/p/memory"
        memory.mkdir(parents=True)
        (memory / "MEMORY.md").write_text("- line\n" * 190)
        self.env = {**os.environ, "FLEETWRIGHT_CONFIG": str(config), "AGENT_LEDGER_DB": str(self.root / "ledger.db"), "AGENT_DRIFT_REPOS": str(repo),
                    "XDG_STATE_HOME": str(self.root / "state"),
                    "AGENT_DRIFT_MEMORY": str(self.root / "projects"),
                    "AGENT_LEDGER_CLAUDE": str(self.root / "none/*.jsonl"), "AGENT_LEDGER_CODEX": str(self.root / "none/*.jsonl")}

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(BIN / "agent-drift"), *args], capture_output=True, text=True,
                              env=self.env, stdin=subprocess.DEVNULL, timeout=15)

    def test_default_discovery_failure_is_not_an_empty_scan(self):
        home = self.root / 'home'
        root = home / 'Projects'
        root.mkdir(parents=True)
        self.env.update(HOME=str(home), AGENT_DRIFT_MEMORY=str(home / 'memory'))
        self.env.pop('AGENT_DRIFT_REPOS')
        empty = self.run_tool('--gate')
        self.assertEqual((empty.returncode, empty.stdout, empty.stderr), (1, '', ''))
        root.rmdir()
        root.touch()
        for args in ((), ('--gate',)):
            with self.subTest(args=args):
                failed = self.run_tool(*args)
                self.assertEqual(failed.returncode, 2)
                self.assertIn(str(root), failed.stderr)
                self.assertEqual(failed.stdout, '')

    def test_discovers_two_level_projects_with_either_instruction_file(self):
        projects = self.root / "home/Projects"
        self.env["HOME"] = str(projects.parent)
        override = self.env.pop("AGENT_DRIFT_REPOS")
        Path(self.env["FLEETWRIGHT_CONFIG"]).write_text(
            'employer_groups = ["company-one", "company-two"]\n'
            'excluded_project_dirs = ["archive", "git_clone", "node_modules"]\n'
            'vault_path = "~/Projects/SharedVault"\n')

        for folder, name in (
                ("labs/assistant", "CLAUDE.md"), ("personal/hobby", "AGENTS.md"),
                ("company-two/client", "AGENTS.md"), ("creative/music", "CLAUDE.md"),
                ("company-one/service", "CLAUDE.md"), ("new-group/new-agent", "AGENTS.md"),
                ("archive/old", "AGENTS.md"), ("git_clone/clone", "AGENTS.md"),
                ("SharedVault/note", "CLAUDE.md"), (".worktrees/snapshot", "AGENTS.md"),
                ("personal/.hidden", "CLAUDE.md"), ("personal/node_modules", "CLAUDE.md"),
                ("node_modules/vendor", "CLAUDE.md"), ("personal/plain/nested", "AGENTS.md")):
            path = projects / folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Project\nUse `bin/absent`.\n")
        found = self.run_tool("--gate")
        self.assertEqual(found.returncode, 0, found.stderr)
        payload = json.loads(found.stdout.rsplit("#commit ", 1)[1])
        self.assertEqual({repo for kind, repo, detail in payload if kind == "drift"},
                         {"labs/assistant", "personal/hobby", "creative/music", "new-group/new-agent"})  # employer groups skipped
        self.assertIn("personal/hobby", {repo for kind, repo, detail in payload})  # group/name outside labs
        self.env["AGENT_DRIFT_REPOS"] = override
        self.assertNotIn("bin/absent", self.run_tool("--gate").stdout)

    def test_new_findings_once(self):
        first = self.run_tool("--gate")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self.run_tool("--gate").returncode, 0)  # not delivered yet: shown again
        payload = first.stdout.rsplit("#commit ", 1)[1]
        subprocess.run([sys.executable, str(BIN / "agent-drift"), "--commit"], input=payload, text=True, env=self.env,
                       check=True, timeout=15)
        self.assertIn("bin/gone", first.stdout)
        self.assertNotIn("bin/real", first.stdout)
        self.assertIn("docs/gone.md", first.stdout)
        self.assertIn("project-notes", first.stdout)
        self.assertNotIn("https", first.stdout)
        self.assertEqual(first.stdout.split("#commit")[0].count("CLAUDE.md names bin/gone"), 1)
        self.assertIn("2025-01-01", first.stdout)
        self.assertIn("MEMORY.md is over 180 lines", first.stdout)
        self.assertEqual(self.run_tool("--gate").returncode, 1)  # nothing new the second time
        self.assertIn("bin/gone", self.run_tool("--report").stdout)

    def test_style_findings_use_the_opt_in_policy(self):
        repo = self.root / "repo"
        with (repo / "CLAUDE.md").open("a") as out:
            out.write("One\u00a0two.\n")
        self.assertNotIn("configured forbidden character", self.run_tool("--gate").stdout)
        Path(self.env["FLEETWRIGHT_CONFIG"]).write_text('[hygiene]\nforbidden_chars = ["\\u00A0"]\n')
        result = self.run_tool("--gate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CLAUDE.md contains a configured forbidden character", result.stdout)
        self.assertNotIn("U+0451", result.stdout)

    def test_literal_extra_markers_and_group_specific_keys_preserve_findings(self):
        projects = self.root / "projects"
        repos = [projects / group / "tool" for group in ("labs", "sandbox")]
        for repo in repos:
            repo.mkdir(parents=True)
            (repo / "CLAUDE.md").write_text(
                "# Tool\nUse `ops+config/missing`.\nReviewed (on): 2001-01-01.\nOne\u00a0two.\n")
        self.env["AGENT_DRIFT_REPOS"] = ":".join(map(str, repos))
        config = Path(self.env["FLEETWRIGHT_CONFIG"])
        config.write_text(f'projects_root = "{projects}"\n')
        baseline = self.run_tool("--gate")
        self.assertNotIn("ops+config/missing", baseline.stdout)
        self.assertNotIn("2001-01-01", baseline.stdout)
        self.assertIn("labs/tool", baseline.stdout)
        config.write_text(config.read_text()
                          + '[drift]\nbare_repo_groups = ["labs"]\nextra_path_roots = ["ops+config"]\n'
                          + 'extra_date_markers = ["reviewed (on)"]\nstyle_finding_suffix = "contains old typography"\n'
                          + '[hygiene]\nforbidden_chars = ["\\u00A0"]\n')
        known = ("docs", "tool", f"style: {repos[0]}/CLAUDE.md contains old typography")
        subprocess.run([sys.executable, str(BIN / "agent-ledger"), "finding", "add", *known],
                       text=True, env=self.env, check=True, timeout=15, capture_output=True)
        result = self.run_tool("--gate")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout.rsplit("#commit ", 1)[1])
        self.assertNotIn(list(known), payload)
        self.assertIn(["docs", "sandbox/tool", f"style: {repos[1]}/CLAUDE.md contains old typography"], payload)
        for key in ("tool", "sandbox/tool"):
            self.assertIn(["drift", key, "CLAUDE.md names ops+config/missing, which does not exist"], payload)
            self.assertIn(["drift", key, 'CLAUDE.md: "Reviewed (on) 2001-01-01" is over 90 days old'], payload)

    def test_report_messages_do_not_change_machine_payload(self):
        first = self.run_tool("--gate")
        self.assertEqual(first.returncode, 0, first.stderr)
        with sqlite3.connect(self.env["AGENT_LEDGER_DB"]) as ledger:
            ledger.execute("INSERT INTO runs (id, agent, repo) VALUES ('run', 'codex', '/projects/tool')")
            ledger.execute("INSERT INTO calls (id, run_id, at, decision) VALUES ('call', 'run', ?, 'denied')",
                           (time.time(),))
            ledger.execute("INSERT INTO plans (id, status, created) VALUES ('plan', 'approved', ?)", (time.time(),))
        Path(self.env["FLEETWRIGHT_CONFIG"]).write_text(
            '[drift.messages]\nheading = "New report ({date:%m/%d})"\n'
            'denied = "Refusals:"\nplans = "Plan totals:"\n')
        result = self.run_tool("--gate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"^New report \(\d{2}/\d{2}\)\n")
        self.assertIn("Refusals: tool 1\n", result.stdout)
        self.assertIn("Plan totals: approved 1\n", result.stdout)
        self.assertEqual(result.stdout.rsplit("#commit ", 1)[1], first.stdout.rsplit("#commit ", 1)[1])

    @unittest.skipIf(os.geteuid() == 0, "root can traverse a directory without search permission")
    def test_inaccessible_project_is_not_an_empty_scan(self):
        home = self.root / "home"
        repo = home / "Projects/labs/blocked"
        repo.mkdir(parents=True)
        instruction = repo / "CLAUDE.md"
        instruction.write_text("# Project\n")
        self.env["HOME"] = str(home)
        self.env.pop("AGENT_DRIFT_REPOS")
        repo.chmod(0o600)
        try:
            for explicit in (False, True):
                with self.subTest(explicit=explicit):
                    if explicit:
                        self.env["AGENT_DRIFT_REPOS"] = str(repo)
                    failed = self.run_tool("--gate")
                    self.assertEqual(failed.returncode, 2)
                    self.assertIn(str(repo), failed.stderr)
                    self.assertEqual(failed.stdout, "")
        finally:
            repo.chmod(0o700)

    def test_eval_findings_close_when_the_scenario_passes(self):
        ledger = [sys.executable, str(BIN / "agent-ledger")]
        subprocess.run([*ledger, "eval", "record", "s", "x", "claude", "fail", "-"], input='{"problems": ["p"]}',
                       text=True, env=self.env, check=True, timeout=15)
        self.assertIn("scenario x fails", self.run_tool("--gate").stdout)
        subprocess.run([*ledger, "eval", "record", "s", "x", "claude", "pass", "-"], input="{}", text=True, env=self.env,
                       check=True, timeout=15)
        self.run_tool()
        self.assertNotIn("scenario x fails", self.run_tool("--report").stdout)
        subprocess.run([*ledger, "eval", "record", "s", "x", "claude", "fail", "-"], input="{}", text=True, env=self.env,
                       check=True, timeout=15)
        self.assertIn("scenario x fails", self.run_tool("--gate").stdout)  # failing again is news again


if __name__ == "__main__":
    unittest.main()
