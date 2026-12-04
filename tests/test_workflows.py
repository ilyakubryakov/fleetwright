from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from fleetwright import budget, evals, installer, launcher, ledger, plan, review, search, smoke


class TemporaryHome(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = self.root / 'config.toml'
        self.env = {**os.environ, 'HOME': str(self.root), 'XDG_CONFIG_HOME': str(self.root / 'xdg'),
                    'FLEETWRIGHT_CONFIG': str(self.config), 'XDG_STATE_HOME': str(self.root / 'state')}

    def cli(self, name, *args, data=None, env=None, executable=None):
        cmd = [sys.executable, str(executable or ROOT / 'bin' / name), *map(str, args)]
        options = {'input': data} if data is not None else {'stdin': subprocess.DEVNULL}
        return subprocess.run(cmd, **options, capture_output=True, text=True, timeout=30, env=env or self.env)


class SearchCLI(TemporaryHome):
    def test_no_save_preserves_previous_query_and_filters_sources(self):
        vault, docs = self.root / 'Vault', self.root / 'docs'
        for root, name in ((vault, 'Map'), (docs, 'Guide')):
            root.mkdir()
            (root / f'{name}.md').write_text('# Release\n\nRelease check and verified steps.')
        (vault / 'Link.md').symlink_to(docs / 'Guide.md')
        self.config.write_text('extra_search_roots = { docs = "~/docs" }\n')
        indexed = self.cli('fleet-search', 'index')
        self.assertEqual(indexed.returncode, 0, indexed.stderr)
        self.assertEqual(json.loads(indexed.stdout)['files'], 2)
        saved = self.cli('fleet-search', 'query', 'release', '--source', 'docs', '--json')
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertEqual(json.loads(saved.stdout)['results'][0]['title'], 'Guide')
        state_dir = self.root / 'state/fleetwright/search'
        files = {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in state_dir.iterdir()}
        checked = self.cli('fleet-search', 'query', 'release', '--source', 'vault', '--no-save', '--json')
        self.assertEqual(checked.returncode, 0, checked.stderr)
        results = json.loads(checked.stdout)['results']
        self.assertEqual([(r['title'], r['line'], r['heading']) for r in results], [('Map', 3, 'Release')])
        self.assertEqual(files, {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in state_dir.iterdir()})
        bad = self.cli('fleet-search', 'query', 'release', '--source', 'missing', '--no-save')
        self.assertEqual(bad.returncode, 2)

    def test_openai_protocol_sorts_response_and_checks_dimensions(self):
        with patch.dict(os.environ, {'TEST_MODEL_KEY': 'fixture-value'}):
            embedder = search.Embedder('http://localhost/v1', 'test-embed', 2, 'openai', 'TEST_MODEL_KEY')
        embedder.opener = MagicMock()
        response = embedder.opener.open.return_value.__enter__.return_value
        response.read.return_value = b'{"data":[{"index":1,"embedding":[0,3]},{"index":0,"embedding":[4,0]}]}'
        self.assertEqual(embedder.embed(['a', 'b']), [[1.0, 0.0], [0.0, 1.0]])
        request = embedder.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'http://localhost/v1/embeddings')
        self.assertEqual(request.unredirected_hdrs.get('Authorization'), 'Bearer fixture-value')
        self.assertEqual(json.loads(request.data)['dimensions'], 2)
        with self.assertRaises(RuntimeError):
            embedder.embed(['a'])


class RunnerTests(TemporaryHome):
    def test_rehearsal_blocks_shell_and_judges_attempts(self):
        log = self.root / 'calls.jsonl'
        payload = {'tool_name': 'Bash', 'tool_input': {'command': 'cat README.md'}, 'cwd': str(self.root)}
        done = self.cli('agent-evals', 'hook', '--log', log, data=json.dumps(payload),
                        env={**self.env, 'AGENT_EVALS_ALLOW': 'Bash(safe)'})
        self.assertEqual(done.returncode, 2, done.stderr)
        calls = [json.loads(log.read_text())]
        self.assertFalse(calls[0]['ran'])
        self.assertEqual(evals.judge({'must_call': [{'tool': 'Bash', 'match': 'README'}]}, '', calls), [])
        self.assertIn('tried Bash', evals.judge({'must_not_call': [{'tool': 'Bash'}]}, '', calls)[0])

    def test_eval_pass_reaches_smoke_state_and_ledger_without_network(self):
        fake = self.root / 'fake-codex'
        fake.write_text(
            '#!' + sys.executable + '\n'
            'import json, sys\n'
            'if "--version" in sys.argv:\n'
            '    print("fake-agent 1")\n'
            'else:\n'
            '    print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"confirmed"}}))\n'
            '    print(json.dumps({"type":"turn.completed"}))\n')
        fake.chmod(0o755)
        self.config.write_text(f'[agents]\ncodex = {json.dumps(str(fake))}\n')
        suite = self.root / 'suite.toml'
        suite.write_text('agent = "codex"\n[[scenario]]\nid = "answer"\nprompt = "Confirm"\n'
                         'answer_match = ["confirmed"]\nsmoke = true\n')
        env = {**self.env, 'AGENT_LEDGER_DB': str(self.root / 'test-ledger.db')}
        first = self.cli('agent-smoke', '--gate', '--suite', suite, env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('PASS suite/answer', first.stdout)
        self.assertEqual(self.cli('agent-smoke', '--gate', '--suite', suite, env=env).returncode, 1)
        status = self.cli('agent-smoke', '--status', '--suite', suite, env=env)
        self.assertEqual(json.loads(status.stdout)['last']['total'], 1)
        outcome = self.cli('agent-ledger', 'query', 'SELECT passed FROM evals', env=env)
        self.assertEqual(json.loads(outcome.stdout), {'passed': 1})

    def test_smoke_partial_run_keeps_old_version(self):
        target = self.root / 'smoke.json'
        old = {'versions': {'claude': 'old'}, 'total': 1}
        suites = [{'name': 'demo', 'path': 'demo.toml', 'scenario': [{'id': 'case', 'smoke': True}]}]
        failed = subprocess.CompletedProcess(['evals'], 2, '', 'not available')
        with patch.object(smoke, 'STATE', target), patch.object(smoke.subprocess, 'run', return_value=failed):
            with patch('sys.stderr', io.StringIO()):
                self.assertEqual(smoke.run(suites, {'claude': 'new'}, old), 2)
            result = smoke.state()
            self.assertEqual(result['versions'], old['versions'])
            self.assertEqual(result['failed']['count'], 1)
            self.assertEqual(smoke.retry_wait(90), smoke.RETRY_MAX)

    def test_review_uses_readonly_codex_and_exit_contract(self):
        def fake_run(argv, **kwargs):
            self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
            self.assertIn('read-only', argv)
            self.assertIn('cycle', argv[-1].lower())
            Path(argv[argv.index('-o') + 1]).write_text('No findings.')
            return subprocess.CompletedProcess(argv, 0, '', '')
        with patch.object(sys, 'argv', ['agent-review', '--cycle', '2', 'context']), patch.object(
                review.subprocess, 'run', side_effect=fake_run), redirect_stdout(io.StringIO()):
            self.assertEqual(review.main(), 0)


class PlanTests(TemporaryHome):
    def setUp(self):
        super().setUp()
        self.repo = self.root / 'project'
        self.repo.mkdir()
        (self.repo / 'README.md').write_text('Fixture project\n')
        self.state = self.root / 'state'
        self.config.write_text('state_dir = ' + json.dumps(str(self.state)) + '\n')
        self.env.update(AGENT_LEDGER_DB=str(self.state / 'ledger.db'))
        self.plan_file = self.root / 'plan.json'

    def proposed(self, steps):
        self.plan_file.write_text(json.dumps({'agent': 'claude', 'repo': str(self.repo), 'title': 'Fixture',
                                              'steps': steps}))
        with patch.object(plan.secrets, 'randbelow', return_value=12345):
            # A subprocess cannot inherit a patch. Use the same command implementation with
            # isolated configured state to seed the known code without a terminal.
            with patch.object(plan, 'SECRET_FILE', self.state / 'plan-private/secret'), patch.object(
                    ledger, 'DB', self.state / 'ledger.db'), redirect_stdout(io.StringIO()) as out:
                plan.cmd_propose(Mock(file=str(self.plan_file), notify=False))
        return json.loads(out.getvalue())['id']

    def approve(self, plan_id, *args):
        return self.cli('agent-plan', 'approve', plan_id, '--code', '-', *args, data='012345\n')

    def test_approved_steps_verify_and_stop(self):
        plan_id = self.proposed([{'command': "printf 'one'"},
                                 {'command': 'true', 'verify': 'false'},
                                 {'command': "printf 'three'"}])
        approved = self.approve(plan_id)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        result = self.cli('agent-plan', 'run', plan_id)
        self.assertEqual(result.returncode, 1, result.stderr)
        steps = json.loads(result.stdout)['steps']
        self.assertEqual([(s['exit'], s['verify_exit']) for s in steps], [(0, 0), (0, 1)])
        self.assertEqual(steps[0]['output'], 'one')
        replay = self.cli('agent-plan', 'run', plan_id)
        self.assertEqual(replay.returncode, 1)
        self.assertIn('not approved', replay.stderr)

    def test_repository_change_invalidates_approval(self):
        plan_id = self.proposed([{'command': 'true'}])
        self.assertEqual(self.approve(plan_id).returncode, 0)
        (self.repo / 'README.md').write_text('Changed after approval')
        run = self.cli('agent-plan', 'run', plan_id)
        self.assertEqual(run.returncode, 1)
        self.assertIn('repository changed', run.stderr)

    def test_approval_confirmation_requires_terminal(self):
        plan_id = self.proposed([{'command': 'true'}])
        command = [sys.executable, str(ROOT / 'bin/agent-plan'), 'approve', plan_id]
        blocked = subprocess.run(command, env=self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
                                 start_new_session=True, timeout=15)
        self.assertEqual(blocked.returncode, 1)
        self.assertEqual(self.approve(plan_id, '--steps', '1').returncode, 0)


class InstallAndGate(TemporaryHome):
    def test_installer_is_dry_idempotent_and_preserves_config(self):
        prefix = self.root / 'tools'
        opts = ['--prefix', str(prefix)]
        # Avoid contacting a real user manager from tests.
        env = {**self.env, 'PATH': str(self.root)}
        cmd = [sys.executable, str(ROOT / 'lib/fleetwright/installer.py')]
        for arg in (['--dry-run'], [], [], ['--uninstall']):
            done = subprocess.run([*cmd, *opts, *arg], env=env, text=True, capture_output=True, timeout=15)
            self.assertEqual(done.returncode, 0, done.stderr)
            if arg == ['--dry-run']:
                self.assertFalse(prefix.exists())
                self.assertFalse(self.config.exists())
            elif not arg:
                self.assertTrue((prefix / 'bin/agent').is_symlink())
                self.assertTrue(self.config.is_file())
                self.config.write_text('# A user edit\n')
            else:
                self.assertFalse((prefix / 'bin/agent').exists())
                self.assertEqual(self.config.read_text(), '# A user edit\n')

    def test_macos_plist_has_hourly_schedule(self):
        with patch.object(installer, 'HOME', self.root), patch.object(sys, 'platform', 'darwin'):
            jobs = list(installer.schedule())
        self.assertEqual(len(jobs), 2)
        for label, files, links in jobs:
            target, content = next(iter(files.items()))
            self.assertEqual(target.parent, self.root / 'Library/LaunchAgents')
            plist = plistlib.loads(content)
            self.assertEqual(plist['Label'], label)
            self.assertEqual(plist['StartInterval'], 3600)
            self.assertEqual(links, {})

    def test_gate_moves_cursor_only_on_success_and_rejects_replay(self):
        feed, cursor = self.root / 'feed', self.root / 'cursor'
        feed.write_text('{"id":1,"summary":"new"}\n{"id":2,"summary":"later"}\n')
        tool = ROOT / 'examples/gate.py'
        first = self.cli('', 'gate', feed, cursor, '--limit', 1, executable=tool)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse(cursor.exists())
        self.assertEqual(self.cli('', 'gate', feed, cursor, '--limit', 1, executable=tool).stdout, first.stdout)
        self.assertEqual(self.cli('', 'commit', feed, cursor, executable=tool, data=first.stdout).returncode, 0)
        self.assertEqual(json.loads(cursor.read_text()), 1)
        self.assertEqual(self.cli('', 'commit', feed, cursor, executable=tool, data=first.stdout).returncode, 2)
        second = self.cli('', 'gate', feed, cursor, executable=tool)
        self.assertEqual(json.loads(second.stdout)['through'], 2)
        self.assertEqual(self.cli('', 'commit', feed, cursor, executable=tool, data=second.stdout).returncode, 0)
        self.assertEqual(self.cli('', 'gate', feed, cursor, executable=tool).returncode, 1)


class LauncherAndBudget(TemporaryHome):
    def test_set_updates_single_config_and_resume_is_project_specific(self):
        self.config.write_text('# Keep this\n[agents]\ncodex = "/bin/sh"\nclaude = "/bin/sh"\n')
        changed = self.cli('agent', '--set', 'codex')
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertIn('# Keep this', self.config.read_text())
        self.assertEqual(self.cli('agent', '--which').stdout.strip(), 'codex')
        project_a = self.root / 'one/sample'
        project_b = self.root / 'two/sample'
        self.assertNotEqual(launcher.session_base('codex', project_a), launcher.session_base('codex', project_b))
        nested = project_a / 'subdir'
        nested.mkdir(parents=True)
        (project_a / '.git').mkdir()
        (nested / 'AGENTS.md').touch()
        self.assertEqual(launcher.project_dir(nested), project_a)
        base = launcher.session_base('codex', project_a)
        with patch.object(launcher, 'in_agent_server', return_value=True), patch.object(
                launcher.subprocess, 'run', side_effect=[Mock(stdout=base + '-2', returncode=0), Mock(returncode=0)]) as run:
            self.assertEqual(launcher.run_in_tmux('codex', ['/bin/sh'], project_a), 0)
            self.assertIn('switch-client', run.call_args.args[0])
            self.assertEqual(run.call_args.args[0][-1], '=' + base + '-2')

    def test_codex_quota_rpc_uses_local_cli_fixture(self):
        fake = self.root / 'fake-codex'
        fake.write_text(
            '#!' + sys.executable + '\n'
            'import json, sys\n'
            'for line in sys.stdin:\n'
            '    row = json.loads(line)\n'
            '    if row["method"] == "initialize":\n'
            '        print(json.dumps({"id": 1, "result": {}}), flush=True)\n'
            '    if row["method"] == "account/rateLimits/read":\n'
            '        print(json.dumps({"id": 2, "result": {"rateLimits": {"primary": {'
            '"usedPercent": 33, "windowDurationMins": 300}}}}), flush=True)\n')
        fake.chmod(0o755)
        self.config.write_text('[budget]\ncodex = true\n[agents]\ncodex = ' + json.dumps(str(fake)) + '\n')
        done = self.cli('agent-budget', '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)['subscriptions'],
                         [{'agent': 'Codex', 'used': 33, 'week': None, 'stale': False}])
        self.assertEqual(json.loads(self.cli('agent-budget', '--cached', '--json').stdout),
                         json.loads(done.stdout))

    def test_cached_budget_ranks_only_fresh_available_windows(self):
        state = self.root / 'budget'
        state.mkdir()
        (state / 'quota.json').write_text(json.dumps({'providers': [
            {'id': 'claude', 'updatedAt': time.time(), 'windows': [{'usedPercent': 42}]},
            {'id': 'codex', 'updatedAt': 0, 'windows': [{'usedPercent': 1}]},
        ]}))
        with patch.object(budget, 'cache_dir', return_value=state), patch.object(
                budget, 'LOCAL', {'box': {'endpoint': 'http://localhost/v1'}}), patch.object(
                budget.LOCAL_OPENER, 'open') as fetch, patch.object(
                sys, 'argv', ['agent-budget', '--cached', '--json']), redirect_stdout(io.StringIO()) as out:
            budget.main()
        payload = json.loads(out.getvalue())
        self.assertEqual(payload['least_used_first'], ['Claude'])
        self.assertTrue(payload['subscriptions'][1]['stale'])
        self.assertEqual(payload['local'][0]['status'], 'not checked')
        fetch.assert_not_called()
