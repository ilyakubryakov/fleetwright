import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class CodeGraphTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.state = self.root / 'state'
        self.config = self.root / 'config.toml'
        self.env = {**os.environ, 'HOME': str(self.root), 'XDG_CONFIG_HOME': str(self.root / 'config'),
                    'XDG_STATE_HOME': str(self.state), 'FLEETWRIGHT_CONFIG': str(self.config),
                    'FLEETWRIGHT_CONTEXT_TEST': '1'}
        self.git('init', '-q')
        self.git('config', 'user.name', 'Graph fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.policy()

    def policy(self, extra=''):
        self.config.write_text(f"""
vault_path = {json.dumps(str(self.root / 'vault'))}
data_classes = [
    {{ glob = {json.dumps(str(self.repo))}, class = "own" }},
    {{ glob = {json.dumps(str(self.repo / 'pkg/private.py'))}, class = "private" }},
    {{ glob = {json.dumps(str(self.repo / 'reserved/*'))}, class = "secret" }},
    {extra}
]
[providers]
own = ["codex", "claude"]
private = ["claude"]
secret = ["codex", "claude"]
""")

    def git(self, *args, cwd=None):
        return subprocess.check_output(['git', '-C', str(cwd or self.repo), *args], env=self.env,
                                       stdin=subprocess.DEVNULL, timeout=15).decode().strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def commit(self):
        self.git('add', '--all')
        self.git('commit', '-qm', 'Graph fixture')
        return self.git('rev-parse', 'HEAD')

    def cli(self, *args, ok=True, cwd=None):
        result = subprocess.run([sys.executable, str(ROOT / 'bin/fleet-search'), *args],
                                cwd=cwd or self.repo, env=self.env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=20, check=False)
        self.assertEqual(result.returncode == 0, ok, result.stderr.decode())
        return result.stdout if ok else result.stderr

    def index(self, *args):
        return json.loads(self.cli('graph', 'index', '--repo', str(self.repo), *args))

    def pack(self, query, *args, provider='codex', repo=None):
        return json.loads(self.cli('context', '--provider', provider, '--code-repo', str(repo or self.repo),
                                   '--code-only', '--json', *args, '--', query))

    def fixture(self):
        self.write('pkg/routing.py', 'def send():\n    return "delivered"\n')
        self.write('pkg/worker.py', 'from .routing import send as dispatch\n\ndef worker():\n    return dispatch()\n')
        self.write('tests/test_worker.py', 'from pkg.worker import worker\n\ndef test_delivery():\n    worker()\n')
        self.write('pkg/other.py', 'def send():\n    return "elsewhere"\n')
        self.write('pkg/private.py', 'from .routing import send\n\ndef private_bridge():\n    send()\n')
        self.write('tests/test_private.py', 'from pkg.private import private_bridge\n\ndef test_private_route():\n    private_bridge()\n')
        return self.commit()

    def test_graph_disambiguates_and_crosses_only_admitted_nodes(self):
        revision = self.fixture()
        self.assertEqual(self.index()['revision'], revision)
        result = self.pack('pkg.routing.send')
        self.assertEqual([(i['path'], i['relation']) for i in result['items']], [
            ('pkg/routing.py', 'definition'), ('pkg/worker.py', 'caller'), ('tests/test_worker.py', 'test'),
        ])
        self.assertEqual([i['line'] for i in result['items']], [1, 3, 3])
        self.assertTrue(all(i['revision'] == revision for i in result['items']))
        self.assertIn('return "delivered"', result['items'][0]['excerpt'])
        paths = {i['path'] for i in self.pack('pkg.routing.send', provider='claude')['items']}
        self.assertIn('pkg/private.py', paths)
        self.assertIn('tests/test_private.py', paths)

    def test_dirty_head_never_reuses_graph_and_full_revision_can_be_requested(self):
        revision = self.fixture()
        self.index()
        self.write('pkg/routing.py', 'def send():\n    return "different"\n')
        result = self.pack('pkg.routing.send')
        self.assertIn('dirty', result['code_notice'])
        self.assertEqual(result['items'], [])
        frozen = self.pack('pkg.routing.send', '--code-revision', revision)['items']
        self.assertIn('delivered', frozen[0]['excerpt'])
        self.assertNotIn('different', frozen[0]['excerpt'])
        self.git('add', 'pkg/routing.py')
        self.assertEqual(self.pack('send')['items'], [])
        fresh = self.commit()
        fallback = self.pack('send')
        self.assertIn('Git keyword search', fallback['code_notice'])
        self.assertTrue(fallback['items'])
        self.assertTrue(all(i['revision'] == fresh and i['relation'] == 'keyword' for i in fallback['items']))

    def test_graph_avoids_edges_from_shadowed_imports(self):
        self.write('pkg/routing.py', 'def send():\n    return True\n')
        self.write('pkg/worker.py', '''
from .routing import send as dispatch

def genuine():
    return dispatch()

def parameter(dispatch):
    return dispatch()

def override():
    dispatch = lambda: False
    return dispatch()

def enclosing(dispatch):
    def closure():
        return dispatch()
    return closure()
''')
        self.commit()
        self.index()
        result = self.pack('pkg.routing.send')
        names = [entry['heading'].split(' [')[0] for entry in result['items']]
        self.assertEqual(names, ['pkg.routing.send', 'pkg.worker.genuine'])

    def test_graph_avoids_edges_to_module_symbols_after_rebinding(self):
        self.write('pkg/routing.py', '''
def send():
    return True

def other():
    return False

send = other

def consumer():
    return send()
''')
        self.write('pkg/worker.py', '''
def send():
    return "stale"

from .routing import other as send

def consumer():
    return send()
''')
        self.commit()
        self.index()
        for query in ('pkg.routing.send', 'pkg.worker.send'):
            with self.subTest(query=query):
                self.assertEqual([entry['relation'] for entry in self.pack(query)['items']], ['definition'])

    def test_tracked_regular_files_only_and_graph_reads_are_read_only(self):
        self.write('pkg/service.py', 'def deliver():\n    return "visible"\n')
        self.write('reserved/record.py', 'def deliver():\n    return "sealed"\n')
        self.write('pkg/settings_fixture.py', 'def deliver():\n    return "fixture"\n\n# Password: synthetic-demo-secret\n')
        actual = self.root / 'external.py'
        actual.write_text('def deliver():\n    return "outside Git"\n')
        (self.repo / 'linked.py').symlink_to(actual)
        self.commit()
        self.write('loose.py', 'def deliver():\n    return "untracked"\n')
        counts = self.index()
        self.assertEqual(counts['files'], 1)
        db, = (self.state / 'fleetwright/code-graph').glob('*/*.sqlite')
        before = (db.read_bytes(), db.stat().st_mtime_ns)
        result = self.pack('deliver', '--code-revision', counts['revision'])
        self.assertEqual([i['path'] for i in result['items']], ['pkg/service.py'])
        self.assertEqual(before, (db.read_bytes(), db.stat().st_mtime_ns))
        self.assertEqual(list(db.parent.iterdir()), [db])

    def test_worktree_uses_its_own_sha_and_the_main_checkout_admission(self):
        revision = self.fixture()
        self.index()
        sibling = self.root / 'sibling'
        self.git('worktree', 'add', '--detach', str(sibling), revision)
        self.policy(f'{{ glob = {json.dumps(str(sibling / "pkg/worker.py"))}, class = "secret" }}')
        self.cli('graph', 'index', '--repo', str(sibling))
        first = self.pack('pkg.routing.send', repo=sibling)
        self.assertEqual(first['items'][0]['revision'], revision)
        self.assertNotIn('pkg/private.py', {i['path'] for i in first['items']})
        self.assertNotIn('pkg/worker.py', {i['path'] for i in first['items']})
        self.assertIn('pkg/worker.py', {i['path'] for i in self.pack('pkg.routing.send')['items']})
        (sibling / 'pkg/routing.py').write_text('def send():\n    return "sibling"\n')
        self.git('commit', '-qam', 'Sibling update', cwd=sibling)
        self.assertNotEqual(self.git('rev-parse', 'HEAD', cwd=sibling), revision)
        second = self.pack('send', repo=sibling)
        self.assertIn('Git keyword search', second['code_notice'])
        self.assertTrue(any('sibling' in i['excerpt'] for i in second['items']))
        self.assertEqual(self.pack('pkg.routing.send')['items'][0]['revision'], revision)

    def test_policy_change_invalidates_graph_and_context_can_still_return_documents(self):
        revision = self.fixture()
        self.index()
        self.policy(f'{{ glob = {json.dumps(str(self.repo / "pkg/worker.py"))}, class = "secret" }}')
        changed = self.pack('pkg.routing.send', '--code-revision', revision)
        self.assertIn('Git keyword search', changed['code_notice'])
        self.assertNotIn('pkg/worker.py', {i['path'] for i in changed['items']})
        vault = self.root / 'vault'
        vault.mkdir()
        (vault / 'Release.md').write_text('# Release\n\nThe send API is ready.\n')
        self.policy(f'{{ glob = {json.dumps(str(vault))}, class = "own" }}')
        self.cli('index')
        self.write('untracked.py', 'def send(): pass\n')
        raw = self.cli('context', '--provider', 'codex', '--code-repo', str(self.repo),
                       '--json', '--max-bytes', '300', 'send')
        self.assertLessEqual(len(raw), 300)
        self.assertEqual([i['path'] for i in json.loads(raw)['items']], ['Release.md'])

    def test_both_modes_apply_a_shared_byte_limit(self):
        revision = self.fixture()
        self.index()
        for mode in ('graph', 'lexical'):
            with self.subTest(mode=mode):
                raw = self.cli('context', '--provider', 'codex', '--code-repo', str(self.repo),
                               '--code-only', '--code-mode', mode, '--code-revision', revision,
                               '--max-bytes', '380', '--json', '--', 'send')
                self.assertLessEqual(len(raw), 380)
                self.assertTrue(json.loads(raw)['items'])


if __name__ == '__main__':
    unittest.main()
