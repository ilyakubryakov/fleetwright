import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InstallerOptions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.config = self.home / "config.toml"
        self.bin = self.home / ".local/bin"
        self.units = self.home / ".config/systemd/user"
        self.env = {**os.environ, "HOME": str(self.home), "PATH": str(self.home),
                    "XDG_CONFIG_HOME": str(self.home / ".config"), "XDG_STATE_HOME": str(self.home / ".state"),
                    "FLEETWRIGHT_CONFIG": str(self.config)}

    def install(self, *args, check=True):
        result = subprocess.run([sys.executable, str(ROOT / "lib/fleetwright/installer.py"), *args],
                                env=self.env, capture_output=True, text=True, timeout=15)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_alias_and_skip_tool_without_scheduling(self):
        self.config.write_text('[install]\nschedule = false\nskip_tools = ["agent"]\n'
                               'aliases = { notes-search = "fleet-search" }\n')
        self.install("--dry-run")
        self.assertFalse(self.bin.exists())
        self.install()
        self.assertEqual((self.bin / "notes-search").resolve(), ROOT / "bin/fleet-search")
        self.assertFalse((self.bin / "agent").exists())
        self.assertTrue((self.bin / "agent-ledger").is_symlink())
        self.assertFalse(self.units.exists())
        self.assertFalse((self.home / "Library/LaunchAgents").exists())
        self.install("--uninstall")
        self.assertFalse((self.bin / "notes-search").is_symlink())

    def test_conflicting_alias_symlink_is_preserved(self):
        self.config.write_text('[install]\naliases = { notes-search = "fleet-search" }\n')
        self.bin.mkdir(parents=True)
        external = self.home / "external"
        external.touch()
        alias = self.bin / "notes-search"
        alias.symlink_to(external)
        result = self.install(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not replacing existing", result.stderr)
        self.assertEqual(alias.readlink(), external)

    def test_invalid_installer_settings_are_refused(self):
        fixtures = (
            'aliases = { "../escape" = "fleet-search" }',
            'aliases = { fleet-search = "agent-ledger" }',
            'aliases = { Fleet-Search = "agent-ledger" }',
            'aliases = { notes-search = "fleet-search", Notes-Search = "fleet-search" }',
            'aliases = { notes-search = "unknown" }',
            'aliases = { notes-search = true }',
            'skip_tools = ["unknown"]',
            'schedule = "false"',
        )
        for line in fixtures:
            with self.subTest(line=line):
                self.config.write_text(f"[install]\n{line}\n")
                result = self.install("--dry-run", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("install", result.stderr)
                self.assertFalse(self.bin.exists())

    def test_doctor_and_manual_install_need_no_scheduler(self):
        diagnostic = self.install("--doctor")
        self.assertIn("SQLite FTS5:", diagnostic.stdout)
        self.assertIn("User scheduler: unavailable", diagnostic.stdout)
        self.assertFalse(self.bin.exists())
        self.assertFalse(self.config.exists())
        installed = self.install()
        self.assertIn("User scheduler unavailable", installed.stderr)
        self.assertTrue((self.bin / "agent").is_symlink())
        self.assertFalse(self.units.exists())
        self.assertFalse((self.home / "Library/LaunchAgents").exists())
        self.install("--uninstall")
        self.assertFalse((self.bin / "agent").is_symlink())
        self.assertTrue(self.config.is_file())

    def test_existing_file_in_prefix_is_reported_before_installing(self):
        blocked = self.home / "occupied"
        blocked.write_text("existing")
        result = self.install("--prefix", str(blocked / "tools"), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a directory", result.stderr)
        self.assertEqual(blocked.read_text(), "existing")
        self.assertFalse(self.config.exists())

    def test_uninstall_preserves_existing_state_even_if_it_is_not_a_directory(self):
        self.install("--no-schedule")
        state = self.home / ".state/fleetwright"
        state.parent.mkdir()
        state.write_text("existing data")
        self.install("--uninstall")
        self.assertFalse((self.bin / "agent").is_symlink())
        self.assertEqual(state.read_text(), "existing data")

    def test_doctor_reports_bad_agent_configuration(self):
        for config in ('agents = 7\n', '[agents]\ncodex = 7\n'):
            with self.subTest(config=config):
                self.config.write_text(config)
                result = self.install("--doctor", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("agents configuration must map agent IDs", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(self.bin.exists())

    def test_macos_install_and_uninstall_with_fixture_launchctl(self):
        self.config.write_text("")
        driver = """
import runpy, sys
sys.platform = 'darwin'
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""
        env = {**self.env, "FLEETWRIGHT_CONTROL_LOG": str(self.home / "launchctl.log")}
        controller = self.home / "launchctl"
        controller.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$FLEETWRIGHT_CONTROL_LOG"\n'
                              'test "$1" != print\n')
        controller.chmod(0o700)
        launch_agents = self.home / "Library/LaunchAgents"
        for action in ((), ("--uninstall",)):
            result = subprocess.run([sys.executable, "-c", driver, str(ROOT / "lib/fleetwright/installer.py"), *action],
                                    env=env, capture_output=True, text=True, timeout=15, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            job = launch_agents / "io.fleetwright.search.plist"
            if not action:
                document = plistlib.loads(job.read_bytes())
                self.assertEqual(document["ProgramArguments"], [sys.executable, str(ROOT / "bin/fleet-search"), "index"])
                self.assertEqual(document["StartInterval"], 3600)
                self.assertIn("bootstrap gui/", (self.home / "launchctl.log").read_text())
            else:
                self.assertFalse(job.exists())
                self.assertIn("bootout gui/", (self.home / "launchctl.log").read_text())
        self.assertTrue(self.config.is_file())

    @unittest.skipUnless(sys.platform == "linux", "systemd unit paths")
    def test_disable_and_uninstall_clean_owned_units_only(self):
        controller = self.home / "systemctl"
        controller.write_text("#!/bin/sh\nexit 0\n")
        controller.chmod(0o700)
        for action in ((), ("--no-schedule",), ("--uninstall",)):
            with self.subTest(action=action):
                self.config.write_text("[install]\nschedule = true\n")
                self.install()
                old_job = self.units / "fleetwright-search.timer"
                old_link = self.units / "timers.target.wants" / old_job.name
                self.assertTrue(old_job.exists())
                self.assertTrue(old_link.is_symlink())
                external = self.units / "fleetwright-ledger.timer"
                external.write_text("[Timer]\nOnCalendar=daily\n")
                external_link = self.units / "timers.target.wants" / external.name
                if not action:
                    self.config.write_text("[install]\nschedule = false\n")
                self.install(*action)
                self.assertFalse(old_job.exists())
                self.assertFalse(old_link.is_symlink())
                self.assertFalse((self.units / "fleetwright-search.service").exists())
                self.assertEqual(external.read_text(), "[Timer]\nOnCalendar=daily\n")
                self.assertEqual(external_link.resolve(), external)
                self.assertEqual((self.bin / "fleet-search").is_symlink(), "--uninstall" not in action)
                external_link.unlink()
                external.unlink()
