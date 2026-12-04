import os
from pathlib import Path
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

    @unittest.skipUnless(sys.platform == "linux", "systemd unit paths")
    def test_disable_and_uninstall_clean_owned_units_only(self):
        for action in ((), ("--uninstall",)):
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
                self.config.write_text("[install]\nschedule = false\n")
                self.install(*action)
                self.assertFalse(old_job.exists())
                self.assertFalse(old_link.is_symlink())
                self.assertFalse((self.units / "fleetwright-search.service").exists())
                self.assertEqual(external.read_text(), "[Timer]\nOnCalendar=daily\n")
                self.assertEqual(external_link.resolve(), external)
                self.assertEqual((self.bin / "fleet-search").is_symlink(), not action)
                external_link.unlink()
                external.unlink()
