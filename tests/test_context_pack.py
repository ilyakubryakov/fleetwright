import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ContextPackaging(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.vault = self.root / 'Vault'
        self.vault.mkdir()
        self.config = self.root / 'config.toml'
        self.state = self.root / 'state'
        self.env = {**os.environ, 'HOME': str(self.root), 'XDG_CONFIG_HOME': str(self.root / 'xdg'),
                    'FLEETWRIGHT_CONFIG': str(self.config), 'XDG_STATE_HOME': str(self.state),
                    'FLEETWRIGHT_CONTEXT_TEST': '1'}

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(ROOT / 'bin/fleet-search'), *args], env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stderr.decode())
        return result.stdout if ok else result.stderr

    def text(self, relative, body):
        target = self.vault / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding='utf-8')
        return target

    def policy(self, *rules, sources=''):
        entries = ', '.join(f'{{ glob={json.dumps(str((self.vault / name).resolve()))}, class={json.dumps(label)} }}'
                            for name, label in rules)
        self.config.write_text(f'vault_path = {json.dumps(str(self.vault))}\ndata_classes = [{entries}]\n'
                               f'{sources}\n[providers]\nown = ["codex", "claude"]\nprivate = ["claude"]\n'
                               'secret = ["codex", "claude"]\n', encoding='utf-8')

    def pack(self, *args, provider='codex'):
        return json.loads(self.cli('context', '--provider', provider, '--json', *args))

    def test_destination_policy_blocks_unclassified_and_secrets(self):
        self.policy(('Team', 'own'), ('Team/Restricted', 'private'), ('Team/Sealed', 'secret'))
        self.text('Team/Design.md', '# Public routing\n\nRouting explains the approved transport.\n')
        self.text('Team/Restricted/Notes.md', '# Restricted routing\n\nRouting marker CONFIDENTIAL.\n')
        self.text('Team/Sealed/Notes.md', '# Sealed routing\n\nRouting marker SEALED.\n')
        self.text('Unclassified.md', '# Unclassified routing\n\nRouting marker UNCLASSIFIED.\n')
        self.text('Team/Credential note.md', '# Routing test\n\nPassword: a-test-value-not-for-context\n')
        self.text('Team/Unsafe content.md', '# Routing test\n\nRouting hosts.\n\nAPI key: a-mock-credential-value\n')
        os.link(self.vault / 'Team/Restricted/Notes.md', self.vault / 'Team/Linked.md')
        self.cli('index')
        codex = self.pack('--', 'routing')
        self.assertEqual([item['path'] for item in codex['items']], ['Team/Design.md'])
        self.assertEqual(codex['items'][0]['line'], 3)
        self.assertIn('approved transport', codex['items'][0]['excerpt'])
        claude = self.pack('routing', provider='claude')
        self.assertEqual({item['path'] for item in claude['items']}, {'Team/Design.md'})
        (self.vault / 'Team/Linked.md').unlink()
        claude = self.pack('routing', provider='claude')
        self.assertEqual({item['path'] for item in claude['items']}, {'Team/Design.md', 'Team/Restricted/Notes.md'})
        self.assertIn(b'invalid choice', self.cli('context', '--provider', 'opencode', 'routing', ok=False))
        self.assertIn(b'data admission class', self.cli('context', '--provider', 'local', 'routing', ok=False))

    def test_as_of_projection_excludes_drafts_and_future_notes_from_search(self):
        self.policy(('Decisions', 'own'))

        def decision(name, effective, status, extra='', body=''):
            self.text(f'Decisions/{name}.md', f'---\ncreated: {effective}\ntags: [type/decision]\n'
                      f'status: {status}\nscope: routing\n{extra}---\n# Link routing\n\n{body}\n')

        decision('Old', '2026-02-01', 'superseded', body='Routing uses the previous switch configuration.')
        decision('New', '2026-03-01', 'accepted', 'supersedes: "[[Decisions/Old]]"\n',
                 'Routing uses the updated switch configuration.')
        decision('Working draft', '2026-01-03', 'draft', body='Routing is an unfinished speculative proposal.')
        self.cli('index')
        february = self.pack('--at', '2026-02-20', 'routing')['items']
        later = self.pack('--scope', 'routing', '--at', '2026-03-05')['items']
        self.assertEqual([item['path'] for item in february], ['Decisions/Old.md'])
        self.assertEqual([item['path'] for item in later], ['Decisions/New.md'])
        self.assertEqual(later[0]['effective'], '2026-03-01')

    def test_current_roots_and_live_revision_are_checked_before_export(self):
        self.policy(('.', 'own'), ('../Old docs', 'own'), sources='extra_search_roots = { manuals = "~/Old docs" }')
        old = self.root / 'Old docs'
        old.mkdir()
        (old / 'Routing.md').write_text('# Routing manual\n\nRouting information from the former root.\n')
        original = self.text('Routing.md', '# Routing example\n\nRouting via gateway A is confirmed.\n')
        self.text('Kept.md', '# Routing control\n\nRouting through the allowed control network.\n')
        self.cli('index')
        self.assertIn('manuals', {item['source'] for item in self.pack('routing')['items']})
        self.policy(('.', 'own'), ('../Old docs', 'own'), sources='extra_search_roots = { manuals = "~/New docs" }')
        stat = original.stat()
        original.write_text(original.read_text().replace('gateway A', 'gateway B'))
        os.utime(original, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual([item['path'] for item in self.pack('routing')['items']], ['Kept.md'])
        original.unlink()
        original.symlink_to(old / 'Routing.md')
        self.assertEqual([item['path'] for item in self.pack('routing')['items']], ['Kept.md'])

    def test_budget_is_exact_and_export_creates_no_index_files(self):
        self.policy(('.', 'own'))
        self.text('Routing.md', '# Маршрутизация\n\n' + 32 * 'Маршрутизация проверена. Полезный фрагмент. ')
        self.cli('index')
        index_dir = self.state / 'fleetwright/search'
        fingerprints = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in index_dir.iterdir()}
        packed = self.cli('context', '--provider', 'codex', '--json', '--max-bytes', '300', 'маршрутизация')
        self.assertLessEqual(len(packed), 300)
        self.assertTrue(json.loads(packed)['items'][0]['excerpt'].endswith('…'))
        self.assertEqual(fingerprints, {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in index_dir.iterdir()})

    def test_isolated_context_fixture_refuses_foreign_index(self):
        self.policy(('.', 'own'))
        with tempfile.TemporaryDirectory() as external:
            result = self.cli('context', '--provider', 'codex', '--index-dir', external, ok=False)
            self.assertIn(b'isolated config directory', result)
        index_dir = self.root / 'index'
        index_dir.mkdir()
        (index_dir / 'index.sqlite').symlink_to('/dev/null')
        result = self.cli('context', '--provider', 'codex', '--index-dir', str(index_dir), ok=False)
        self.assertIn(b'must not be shared files or links', result)


if __name__ == '__main__':
    unittest.main()
