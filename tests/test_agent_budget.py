import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from fleetwright import budget


def provider(used, *, updated=1000, resets=1250):
    return {'updatedAt': updated, 'windows': [{'usedPercent': used, 'resetsAt': resets}]}


class BudgetSources(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for manager in (
            patch.dict(os.environ, {'HOME': str(self.root), 'XDG_CACHE_HOME': str(self.root / 'cache')}),
            patch.object(budget, 'cache_dir', return_value=self.root / 'state/budget'),
            patch.object(budget, 'BUDGET', {}),
            patch.object(budget, 'LOCAL', {}),
            patch.object(budget.time, 'time', return_value=1100),
        ):
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)

    def data(self, filename, value):
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_text(json.dumps(value))

    def run_main(self, *args):
        with patch.object(sys, 'argv', ['agent-budget', *args]), contextlib.redirect_stdout(io.StringIO()) as out:
            budget.main()
        return out.getvalue()

    def test_external_cache_files_override_internal_and_are_read_each_time(self):
        relative = self.root / 'cache/panel/claude.json'
        absolute = self.root / 'codex.json'
        files = {'claude': 'panel/claude.json', 'codex': str(absolute), 'google': 'missing.json'}
        budget.BUDGET.update(provider_cache_files=files, command=['not-called'], codex=True)
        self.data(budget.cache_dir() / 'quota.json', {'providers': [{'id': 'claude', **provider(90)}]})
        self.data(relative, {'id': 'codex', **provider(31)})
        self.data(absolute, provider(24, resets=1050))
        with patch.object(budget.subprocess, 'run') as command, patch.object(budget, 'codex_windows') as codex:
            rows = budget.subscriptions(cached=True)
            self.assertEqual(rows, [
                {'agent': 'Claude', 'used': 31, 'week': None, 'stale': False},
                {'agent': 'Codex', 'used': 24, 'week': None, 'stale': True},
            ])
            self.data(relative, provider(107))
            self.assertEqual(budget.subscriptions(cached=True)[0]['used'], 107)
            command.assert_not_called()
            codex.assert_not_called()
        self.assertEqual(json.loads((budget.cache_dir() / 'quota.json').read_text())['providers'][0]['windows'][0]
                         ['usedPercent'], 90)

    def test_command_precedes_files_live_but_does_not_overwrite_them(self):
        filename = self.root / '.cache/panel/claude.json'
        budget.BUDGET.update(provider_cache_files={'claude': 'panel/claude.json'},
                             command=['~/bin/quota-adapter', '--json'])
        self.data(filename, provider(84))
        original = filename.read_bytes()
        live = {'providers': [{'id': 'google', **provider(47)}, {'id': 'claude', **provider(52)}]}
        with patch.dict(os.environ, {'XDG_CACHE_HOME': ''}), patch.object(
            budget.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(live), '')
        ) as command:
            self.assertEqual([row['used'] for row in budget.subscriptions()], [47, 52])
            self.assertEqual([row['used'] for row in budget.subscriptions(cached=True)], [84, 47])
            command.assert_called_once_with([str(self.root / 'bin/quota-adapter'), '--json'],
                                            capture_output=True, text=True, timeout=60,
                                            stdin=subprocess.DEVNULL)
        self.assertEqual(filename.read_bytes(), original)

    def test_nonzero_adapter_preserves_valid_partial_results(self):
        live = {'providers': [{'id': 'claude', **provider(47)}]}
        adapter = self.root / 'partial.py'
        adapter.write_text(f'print({json.dumps(live)!r})\nraise SystemExit(2)\n')
        budget.BUDGET['command'] = [sys.executable, str(adapter)]
        row, = budget.subscriptions()
        self.assertEqual((row['used'], row['stale']), (47, False))
        adapter.write_text('print("not JSON")\nraise SystemExit(2)\n')
        row, = budget.subscriptions()
        self.assertEqual((row['used'], row['stale']), (47, True))

    def test_key_file_fallback_probe_cache_reuse_and_chronology(self):
        budget.BUDGET['local_cache_file'] = 'panel/probes.json'
        budget.LOCAL['worker'] = {'endpoint': 'https://models.example/v1',
                                  'key_env': 'TEST_MODEL_TOKEN', 'key_file': '~/token'}
        (self.root / 'token').write_text(' fixture-token \n')
        filename = self.root / 'cache/panel/probes.json'
        self.data(filename, [{'node': 'worker', 'status': 'unavailable', 'listed': [], 'checkedAt': 1050}])
        body = b'{"data":[{"id":"sample-model"}]}'
        with patch.dict(os.environ, {'TEST_MODEL_TOKEN': ''}), patch.object(
                budget.LOCAL_OPENER, 'open', side_effect=lambda *args, **kwargs: io.BytesIO(body)) as fetch:
            self.assertEqual(budget.local_models(cached=True),
                             [{'node': 'worker', 'status': 'down', 'listed': [], 'checkedAt': 1050}])
            fetch.assert_not_called()
            checked = budget.local_models()
            request = fetch.call_args.args[0]
            self.assertEqual(request.full_url, 'https://models.example/v1/models')
            self.assertEqual(request.unredirected_hdrs.get('Authorization'), 'Bearer fixture-token')
            self.assertNotIn('Authorization', request.headers)
            self.assertEqual(json.loads(filename.read_text()), checked)
            self.assertEqual(budget.local_models(cached=True)[0]['listed'], ['sample-model'])
            with patch.dict(os.environ, {'TEST_MODEL_TOKEN': 'preferred'}):
                budget.local_models()
                self.assertEqual(fetch.call_args.args[0].get_header('Authorization'), 'Bearer preferred')
            (self.root / 'token').unlink()
            budget.local_models()
            self.assertFalse(fetch.call_args.args[0].has_header('Authorization'))

    def test_hints_in_full_and_short_reports_only_when_applicable(self):
        budget.BUDGET.update(preference_hint='Prefer {agent} for work.', hint_lines=['Rule.', 'Tiers.'])
        self.data(budget.cache_dir() / 'quota.json', {'providers': [
            {'id': 'claude', **provider(8, updated=0)}, {'id': 'codex', **provider(50)}
        ]})
        short = self.run_main('--cached', '--short')
        self.assertTrue(short.endswith('Prefer Codex for work.\n'))
        self.assertEqual(self.run_main('--cached'), short + 'Rule.\nTiers.\n')
        self.assertEqual(json.loads(self.run_main('--cached', '--json'))['least_used_first'], ['Codex'])
        (budget.cache_dir() / 'quota.json').unlink()
        self.assertNotIn('Prefer', self.run_main('--cached', '--short'))


if __name__ == '__main__':
    unittest.main()
