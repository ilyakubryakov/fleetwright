import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "bin/agent-docs-check"


def run(*args, config=None):
    root = Path(args[-1])
    target = root / 'style.toml'
    if config is not None:
        target.write_text(config)
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=15,
                          env={**os.environ, 'FLEETWRIGHT_CONFIG': str(target),
                               'XDG_STATE_HOME': str(root / 'state')})


STYLE = r'''
[hygiene]
forbidden_chars = ["\u0451", "\u2014"]
[hygiene.replacements]
"\u0451" = "\u0435"
"\u2014" = "-"
'''


class AgentDocsCheck(unittest.TestCase):
    def test_antigravity_global_source_is_checked_without_pairing_different_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / 'CLAUDE.md').write_text('# Project\n## Shared\n')
            (repo / 'AGENTS.md').write_text('# Project\n## Shared\n')
            gemini = repo / 'dotfiles/.gemini/GEMINI.md'
            gemini.parent.mkdir(parents=True)
            gemini.write_text('## Antigravity only\nNeeds replacement \u2014 here.\n')
            result = run('--json', repo, config=STYLE)
        self.assertEqual(result.returncode, 1)
        self.assertEqual([f['check'] for f in json.loads(result.stdout)], ['style'])
        self.assertIn('GEMINI.md', result.stdout)

    def test_default_scope_skips_employer_repos_and_fix_style_needs_repos(self):
        with tempfile.TemporaryDirectory() as home:
            home = str(Path(home).resolve())
            for group in ('personal', 'company-one', 'company-two'):
                repo = Path(home) / 'Projects' / group / 'app'
                repo.mkdir(parents=True)
                (repo / 'CLAUDE.md').write_text('# App\nLong dash \u2014 here.\n')
            env = {**os.environ, 'HOME': home, 'FLEETWRIGHT_CONFIG': str(Path(home) / 'config.toml')}
            (Path(home) / 'config.toml').write_text('employer_groups = ["company-one", "company-two"]\n' + STYLE)

            result = subprocess.run([sys.executable, str(TOOL), '--json'], env=env, capture_output=True,
                                    text=True, stdin=subprocess.DEVNULL, timeout=15)
            paths = {f.get('file', '') for f in json.loads(result.stdout)}
            self.assertTrue(any('/personal/app/' in p for p in paths), paths)
            self.assertFalse(any('/company-one/' in p or '/company-two/' in p for p in paths), paths)
            result = subprocess.run([sys.executable, str(TOOL), '--fix-style'], env=env, capture_output=True,
                                    text=True, stdin=subprocess.DEVNULL, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('\u2014', (Path(home) / 'Projects/company-one/app/CLAUDE.md').read_text())
            self.assertIn('\u2014', (Path(home) / 'Projects/personal/app/CLAUDE.md').read_text())

    def test_default_discovery_distinguishes_empty_and_unreadable_roots(self):
        with tempfile.TemporaryDirectory() as home:
            home = str(Path(home).resolve())
            root = Path(home) / 'Projects'
            root.mkdir(parents=True)
            command = [sys.executable, str(TOOL)]
            env = {**os.environ, 'HOME': home, 'FLEETWRIGHT_CONFIG': str(Path(home) / 'missing.toml')}
            result = subprocess.run(command, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
            self.assertEqual((result.returncode, result.stdout.strip()), (0, 'clean'))
            root.rmdir()
            root.touch()  # a failed listing without depending on the test process's uid
            result = subprocess.run(command, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
            self.assertEqual(result.returncode, 2)
            self.assertIn(str(root), result.stderr)
            self.assertEqual(result.stdout, '')

    @unittest.skipIf(os.geteuid() == 0, "root can traverse a directory without search permission")
    def test_inaccessible_project_is_not_clean(self):
        with tempfile.TemporaryDirectory() as home:
            home = str(Path(home).resolve())
            repo = Path(home) / "Projects/labs/blocked"
            repo.mkdir(parents=True)
            instruction = repo / "CLAUDE.md"
            instruction.write_text("# Project\n")
            repo.chmod(0o600)
            try:
                for args in ([], [str(repo)]):
                    with self.subTest(args=args):
                        result = subprocess.run([sys.executable, str(TOOL), *args],
                                                env={**os.environ, "HOME": home, "FLEETWRIGHT_CONFIG": str(Path(home) / "missing.toml")}, capture_output=True, text=True,
                                                stdin=subprocess.DEVNULL, timeout=15)
                        self.assertEqual(result.returncode, 2)
                        self.assertIn(str(repo), result.stderr)
                        self.assertEqual(result.stdout, "")
            finally:
                repo.chmod(0o700)

    def repo(self, claude, agents=None, extra=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "CLAUDE.md").write_text(claude)
        if agents is not None:
            (root / "AGENTS.md").write_text(agents)
        for name, text in (extra or {}).items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        return root

    def test_clean_pair_passes(self):
        root = self.repo("# CLAUDE.md - x\n## Rules\nUse Claude hooks.\n", "# AGENTS.md - x\n## Rules\nUse Codex hooks.\n")
        self.assertEqual(run(root).returncode, 0)

    def test_style_found_and_fixed(self):
        root = self.repo("# T\n\u0435\u0451 \u2014 x\n", "# T\n\u0435\u0451 \u2014 x\n",
                         {".claude/agents/a.md": "\u2014"})
        default = run(root)
        self.assertEqual(default.returncode, 0)
        self.assertNotIn("style", default.stdout)
        result = run(root, config=STYLE)
        self.assertEqual(result.returncode, 1)
        self.assertIn("style", result.stdout)
        self.assertEqual(run("--fix-style", root).returncode, 0)
        self.assertEqual((root / "CLAUDE.md").read_text(), "# T\n\u0435\u0435 - x\n")
        self.assertEqual((root / ".claude/agents/a.md").read_text(), "-")

    def test_fix_preserves_fenced_bytes_and_crlf(self):
        prose = "# T\r\nReplace \u2014 here.\r\n"
        fenced = ("````lang\r\n```\r\n\u2014\r\n````\r\n"
                  "> ~~~lang\r\n> \u2014\r\n> ~~~\r\n"
                  "1. ```lang\r\n   \u2014\r\n   ```\r\n")
        tail = "Replace \u2014 here, too.\r\n"
        root = self.repo(prose + fenced + tail, "# T\r\n")
        result = run("--fix-style", root, config=STYLE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((root / "CLAUDE.md").read_bytes(),
                         (prose.replace("\u2014", "-") + fenced + tail.replace("\u2014", "-")).encode())

    def test_unmapped_configured_character_remains_a_finding(self):
        root = self.repo("# T\nOne\u00a0two.\n", "# T\n")
        result = run("--fix-style", root, config='[hygiene]\nforbidden_chars = ["\\u00A0"]\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn("\u00a0", (root / "CLAUDE.md").read_text())

    def test_opt_in_fenced_scan_and_leading_relocation_match_compatibility_policy(self):
        root = self.repo(
            "\u2014 First line\r\n# T\r\n\u2014 After heading\r\nPrevious prose\r\n"
            "  \u2014 Continuation\r\n\r\n\u2014 After blank\r\n"
            "```text\r\n\u0451\r\n\u2014 Sample\r\n```\r\n\u2014 After fence\r\n",
            "# T\r\n",
        )
        options = STYLE.replace("[hygiene]\n",
                                '[hygiene]\nscan_fenced_code = true\nmove_leading_chars = ["\\u2014"]\n')
        found = run("--json", root, config=options)
        self.assertEqual(found.returncode, 1, found.stderr)
        self.assertTrue(any(f.get("text") == "... 2 more lines" for f in json.loads(found.stdout)))
        fixed = run("--fix-style", "--json", root, config=options)
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        self.assertEqual(json.loads(fixed.stdout)[0]["fixed"], 7)
        self.assertEqual((root / "CLAUDE.md").read_bytes(),
                         ("- First line\r\n# T\r\nAfter heading\r\nPrevious prose -\r\n"
                          "  Continuation\r\n\r\nAfter blank\r\n"
                          "```text\r\n\u0435\r\n- Sample\r\n```\r\nAfter fence\r\n").encode())

    def test_normalize_pairs_treats_configured_replacements_as_equivalent(self):
        root = self.repo("# T\n## Caf\u00e9 menu\n", "# T\n## Cafe menu\n")
        options = ('[hygiene]\nforbidden_chars = ["\\u00E9"]\n'
                   '[hygiene.replacements]\n"\\u00E9" = "e"\n')
        before = run("--json", root, config=options)
        self.assertIn("pair", {f["check"] for f in json.loads(before.stdout)})
        after = run("--json", root, config=options.replace("[hygiene]\n", "[hygiene]\nnormalize_pairs = true\n"))
        self.assertEqual(after.returncode, 1, after.stderr)
        self.assertEqual([f["check"] for f in json.loads(after.stdout)], ["style"])

    def test_heading_in_code_block_ignored_and_missing_dir(self):
        root = self.repo("# x\n## A\n```\n## not a heading\n```\n", "# x\n## A\n")
        self.assertEqual(run(root).returncode, 0)
        self.assertNotEqual(run(root / "nope").returncode, 0)

    def test_fence_and_heading_edge_cases(self):
        root = self.repo("# x\n## A ##\n````\n```\n## inside\n```\n````\n##tag\n", "# x\n## A\n")
        self.assertEqual(run(root).returncode, 0)
        root = self.repo("# T\n```\n\u2014 after fence\n", "# T\n")
        run("--fix-style", root, config=STYLE)
        self.assertEqual((root / "CLAUDE.md").read_text(), "# T\n```\n\u2014 after fence\n")

    def test_missing_section_is_a_finding(self):
        root = self.repo("# x\n## A\n## B\n", "# x\n## A\n")
        result = run(root)
        self.assertEqual(result.returncode, 1)
        self.assertIn("section only here: ## B", result.stdout)

    def test_missing_pair_file(self):
        self.assertEqual(run(self.repo("# x\n## A\n")).returncode, 1)

    def test_agent_specific_lines_are_info(self):
        root = self.repo("# x\n## A\nThe Stop hook commits.\n", "# x\n## A\nRun bin/autosave yourself.\n")
        result = run(root)
        self.assertEqual(result.returncode, 0)
        self.assertIn("info", result.stdout)


if __name__ == "__main__":
    unittest.main()
