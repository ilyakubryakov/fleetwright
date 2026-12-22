"""Exercise the tool catalog using disposable checkouts and synthetic tools."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / 'bin/agent-tool'
RELATIVE = Path('.fleetwright/tools/export-report')


class ToolCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.repo = self.folder / 'example'
        self.repo.mkdir()
        self.home = self.folder / 'home'
        self.home.mkdir()
        self.state = self.folder / 'state'
        self.env = {**os.environ, 'HOME': str(self.home), 'XDG_CONFIG_HOME': str(self.home / '.config'),
                    'XDG_STATE_HOME': str(self.state), 'FLEETWRIGHT_CONFIG': str(self.home / 'fleetwright.toml'),
                    'PYTHONDONTWRITEBYTECODE': '1'}
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture User')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('commit', '--allow-empty', '-qm', 'Initial')

    def git(self, *args, cwd=None):
        result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *args], env=self.env,
                                cwd=cwd or self.repo, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def cli(self, *args, cwd=None, ok=True):
        result = subprocess.run([sys.executable, str(TOOL), *map(str, args)], env=self.env,
                                cwd=cwd or self.repo, capture_output=True, text=True, check=False, timeout=35)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def commit(self, title):
        self.git('add', '--all')
        self.git('commit', '-qm', title)
        return self.git('rev-parse', 'HEAD')

    def test_build_check_review_merge_and_release_the_same_skill(self):
        self.cli('draft', 'export-report', '--kind', 'skill', '--title', 'Export report')
        self.commit('Draft tool')
        stub = self.folder / 'fixture-worker'
        stub.write_text(f'#!{sys.executable}\n'
                        'import json, sys\nfrom pathlib import Path\n'
                        'root = Path(".fleetwright/tools/export-report")\n'
                        '(root / "SKILL.md").write_text("---\\nname: export-report\\n---\\n# Export\\nExport rows as CSV.\\n")\n'
                        '(root / "fixtures/basic.json").write_text(json.dumps({"contains":["Export rows as CSV."]}))\n'
                        'Path(sys.argv[sys.argv.index("-o") + 1]).write_text("Implemented the checked procedure.\\n")\n')
        stub.chmod(0o700)
        config = self.folder / 'fixture.toml'
        config.write_text(f'state_dir = {json.dumps(str(self.state))}\n[agents]\ncodex = {json.dumps(str(stub))}\n')
        self.env.update(FLEETWRIGHT_CONFIG=str(config), FLEETWRIGHT_TASK_TEST='1')

        def team(*args):
            result = subprocess.run([sys.executable, str(ROOT / 'bin/agent-team'), *args, '--json'], env=self.env,
                                    cwd=self.repo, capture_output=True, text=True, check=True, timeout=30)
            return json.loads(result.stdout)

        args = ('build', 'export-report', '--worker', 'codex', '--reviewer', 'claude', '--eligible', 'codex')
        item = json.loads(self.cli(*args).stdout)
        self.assertEqual(item['status'], 'awaiting-review')
        self.assertEqual(json.loads(self.cli(*args).stdout)['task_id'], item['task_id'])
        commit, card = item['commit'], item['id']
        denied = self.cli('release', 'export-report', '--card', card, ok=False)
        self.assertIn('merged team card', denied.stderr)
        team('review', card, '--reviewer', 'claude', '--commit', commit, '--verdict', 'approve')
        team('merge', card, '--yes')
        denied = self.cli('release', 'export-report', '--card', card, ok=False)
        self.assertIn('exact reviewed commit before releasing', denied.stderr)
        evidence = json.loads(self.cli('check', 'export-report', '--commit', commit).stdout)
        self.assertEqual((evidence['kind'], evidence['commit']), ('skill', commit))
        self.cli('release', 'export-report', '--card', card)
        self.assertIn('Export rows as CSV.', self.cli('entry', 'export-report').stdout)

    def test_failed_repeat_fixture_check_removes_the_previous_pass(self):
        self.cli('draft', 'export-report', '--kind', 'cli', '--title', 'Export report')
        revision = self.commit('Committed CLI draft')
        common = Path(self.git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
        key = hashlib.sha256(os.fsencode(common)).hexdigest()
        marker = self.state / 'fleetwright/tool-catalog/verification' / key / f'export-report-{revision}.json'
        marker.parent.mkdir(parents=True)
        marker.write_text('{}')
        result = self.cli('check', 'export-report', '--commit', revision, ok=False)
        self.assertIn('configure isolated_executor.tool', result.stderr)
        self.assertFalse(marker.exists())

    def test_create_two_revisions_activate_and_roll_back_exact_blob(self):
        brief = self.folder / 'brief.md'
        brief.write_text('Create a CSV report from one local fixture.\n')
        self.cli('draft', 'export-report', '--kind', 'cli', '--title', 'Export report', '--brief', brief)
        tool = self.repo / RELATIVE
        self.assertEqual((tool / 'BRIEF.md').read_text(), brief.read_text())
        self.assertEqual(json.loads((tool / 'fixtures/basic.json').read_text()), {'input': {}, 'expected': {}})
        initial = json.loads(self.cli('list', '--json').stdout)
        self.assertEqual([(row['id'], row['status']) for row in initial],
                         [('installation-report', 'available'), ('export-report', 'draft')])
        self.assertFalse(self.state.exists())
        self.cli('entry', 'export-report', ok=False)
        self.cli('draft', 'export-report', '--kind', 'skill', '--title', 'Other draft', ok=False)

        entry = tool / 'tool.py'
        marker = self.folder / 'unexpected-execution'
        first = f'from pathlib import Path\nPath({str(marker)!r}).touch()\nprint("first")\n'
        entry.write_text(first)
        revision_one = self.commit('First reviewed version')
        self.cli('activate', 'export-report', '--commit', revision_one)
        self.assertEqual(self.cli('entry', 'export-report').stdout, first)
        self.assertFalse(marker.exists())

        second = 'print("second")\n'
        entry.write_text(second)
        blocked = self.cli('activate', 'export-report', '--commit', revision_one, ok=False)
        self.assertIn('local changes', blocked.stderr)
        self.assertEqual(self.cli('entry', 'export-report').stdout, first)
        revision_two = self.commit('Second reviewed version')
        self.assertIn('reviewed version', self.cli('activate', 'export-report', '--commit', revision_one, ok=False).stderr)
        self.cli('activate', 'export-report', '--commit', revision_two)
        self.cli('activate', 'export-report', '--commit', revision_two)
        selected = json.loads(self.cli('show', 'export-report', '--json').stdout)
        self.assertEqual((selected['commit'], selected['status']), (revision_two, 'active'))
        self.assertEqual(self.cli('entry', 'export-report').stdout, second)

        worktree = self.folder / 'parallel'
        self.git('worktree', 'add', '--detach', str(worktree))
        self.assertEqual(self.cli('entry', 'export-report', cwd=worktree).stdout, second)
        self.cli('rollback', 'export-report', cwd=worktree)
        self.assertEqual(self.cli('entry', 'export-report').stdout, first)
        self.cli('rollback', 'export-report')
        self.cli('entry', 'export-report', ok=False)
        self.assertFalse(marker.exists())

    def test_manifest_validation_symlinks_and_revision_requirements(self):
        self.cli('draft', '../outside', '--kind', 'skill', '--title', 'Invalid ID', ok=False)
        self.cli('draft', 'export-report', '--kind', 'skill', '--title', 'Export report')
        folder = self.repo / RELATIVE
        self.assertIn('name: export-report', (folder / 'SKILL.md').read_text())
        manifest = folder / 'manifest.json'
        valid = json.loads(manifest.read_text())
        manifest.write_text(json.dumps({**valid, 'kind': []}))
        result = json.loads(self.cli('list', '--json').stdout)
        self.assertEqual(result[-1]['status'], 'invalid')
        manifest.write_text(json.dumps(valid))
        (folder / 'SKILL.md').unlink()
        (folder / 'SKILL.md').symlink_to('/fixture/elsewhere')
        revision = self.commit('Symlink fixture')
        self.assertIn('symlink', self.cli('activate', 'export-report', '--commit', revision, ok=False).stderr)
        self.assertIn('full Git commit', self.cli('activate', 'export-report', '--commit', 'HEAD', ok=False).stderr)
        outside = self.folder / 'outside'
        outside.mkdir()
        catalog = self.repo / '.fleetwright/tools'
        self.git('mv', str(catalog), '.fleetwright/old-tools')
        catalog.symlink_to(outside, target_is_directory=True)
        self.cli('draft', 'new-tool', '--kind', 'cli', '--title', 'Outside draft', ok=False)
        self.assertFalse((outside / 'new-tool').exists())

    def test_builtin_report_works_without_a_git_checkout_or_state(self):
        result = json.loads(self.cli('list', '--json', cwd=self.folder).stdout)
        self.assertEqual([row['id'] for row in result], ['installation-report'])
        self.assertIn('status       available', self.cli('show', 'installation-report', cwd=self.folder).stdout)
        report = self.cli('report', cwd=self.folder)
        self.assertIn('Platform:', report.stdout)
        self.assertIn('Configuration:', report.stdout)
        self.assertFalse(self.state.exists())

    def test_activation_does_not_invoke_checkout_filters(self):
        self.cli('draft', 'export-report', '--kind', 'cli', '--title', 'Export report')
        (self.repo / RELATIVE / '.gitattributes').write_text('tool.py filter=fixture\n')
        revision = self.commit('Tool with a configured filter')
        self.git('config', 'filter.fixture.clean', 'echo invoked > filter-marker; cat')
        self.git('config', 'filter.fixture.required', 'true')
        self.cli('activate', 'export-report', '--commit', revision)
        self.assertFalse((self.repo / 'filter-marker').exists())

    def test_listing_surfaces_broken_git_metadata(self):
        outside = self.folder / 'broken'
        outside.mkdir()
        (outside / '.git').write_text('gitdir: missing\n')
        self.cli('list', '--json', cwd=outside, ok=False)

    def test_unavailable_rollback_preserves_selection_until_deactivate(self):
        self.cli('draft', 'export-report', '--kind', 'cli', '--title', 'Export report')
        revision = self.commit('Tool fixture')
        self.cli('activate', 'export-report', '--commit', revision)
        selection, = (self.state / 'fleetwright/tool-catalog').glob('*.json')
        content = json.loads(selection.read_text())
        content['history']['export-report'].insert(0, '0' * 40)
        selection.write_text(json.dumps(content))
        denied = self.cli('rollback', 'export-report', ok=False)
        self.assertIn('previous selection unavailable', denied.stderr)
        self.assertEqual(json.loads(selection.read_text()), content)
        self.cli('deactivate', 'export-report')
        self.assertEqual(json.loads(selection.read_text())['history'], {})
        self.assertTrue((self.repo / RELATIVE / 'tool.py').exists())
