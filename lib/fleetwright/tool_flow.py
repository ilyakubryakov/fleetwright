"""Commission, check and select a tool through a reviewed team result."""

import json
import os
import secrets
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from . import isolation
from .config import settings
from .files import write_json
from .routing import locked
from .tool_catalog import (
    CATALOG,
    COMMIT,
    MAX_ENTRY,
    MAX_METADATA,
    ROOT,
    activate,
    bounded_read,
    git_bytes,
    local_file,
    pinned_version,
    registry_path,
    tool_id,
    tracked_blob,
)

MAX_FIXTURES = 16
MAX_BUNDLE = 8 * MAX_ENTRY


def board(repo, *args, timeout=30):
    result = subprocess.run([sys.executable, str(ROOT / 'bin/agent-team'), '--repo', str(repo),
                             *args, '--json'], cwd=repo, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=timeout, check=False)
    if result.returncode:
        raise ValueError(result.stderr.strip() or 'agent-team command failed')
    return json.loads(result.stdout)


def commission(repo, args):
    ident = tool_id(args.id)
    if args.worker != args.eligible or args.worker == args.reviewer:
        raise ValueError('explicitly allow the assigned worker and choose an independent reviewer')
    if args.timeout is not None and args.timeout < 1:
        raise ValueError('worker timeout must be at least one second')
    tip = git_bytes(repo, 'rev-parse', '--verify', 'HEAD').decode().strip()
    pinned_version(repo, ident, tip, require_clean=True)
    brief_name = 'TASK.md' if (repo / CATALOG / ident / 'TASK.md').is_file() else 'BRIEF.md'
    brief = local_file(repo, CATALOG / ident / brief_name)
    title = f'Tool {ident} from {tip[:12]}'
    branch = git_bytes(repo, 'symbolic-ref', '--short', 'HEAD').decode().strip()
    marker = registry_path(repo).with_name(f'{registry_path(repo).stem}-{ident}.commission')
    with locked(marker):
        cards = [item for item in board(repo, 'list')['items']
                 if item['title'] == title and item['branch'] == branch]
        if len(cards) > 1:
            raise ValueError('more than one team card matches this tool revision')
        card = cards[0] if cards else board(repo, 'add', '--title', title, '--worker', args.worker,
                                             '--reviewer', args.reviewer)
    if (card['worker'], card['reviewer']) != (args.worker, args.reviewer):
        raise ValueError('this tool revision already has a card with a different team assignment')
    flags = ['--retry'] if args.retry else []
    if args.timeout is not None:
        flags.extend(('--timeout', str(args.timeout)))
    if args.permissions is not None:
        flags.extend(('--permissions', args.permissions))
    return board(repo, 'start', card['id'], '--eligible', args.worker, '--brief', str(brief), '--expect-base', tip, *flags,
                 timeout=None)


def verification_path(repo, ident, commit):
    project = registry_path(repo).stem
    return registry_path(repo).parent / 'verification' / project / f'{ident}-{commit}.json'


def fixture_input(repo, revision, folder, name):
    data = json.loads(tracked_blob(repo, revision, folder / name, MAX_METADATA))
    if not isinstance(data, dict):
        raise TypeError(f'{name} must be a JSON fixture object')
    return data


def check_skill(repo, folder, record, fixtures):
    source = tracked_blob(repo, record['commit'], folder / record['entry'], MAX_ENTRY).decode('utf-8')
    lines = source.splitlines()
    if not lines or lines[0] != '---' or '---' not in lines[1:]:
        raise ValueError('SKILL.md needs frontmatter and a procedure')
    boundary = lines[1:].index('---') + 1
    if (f"name: {record['id']}" not in lines[1:boundary] or not any(lines[boundary + 1:])
            or 'Complete this skill from `BRIEF.md`' in source):
        raise ValueError('SKILL.md still needs the named procedure')
    content = '\n'.join(lines[boundary + 1:])
    for name, fixture in fixtures:
        required = fixture.get('contains')
        if not isinstance(required, list) or not required or not all(isinstance(item, str) and item for item in required):
            raise ValueError(f'{name} needs a nonempty contains array of expected procedure text')
        if any(item not in content for item in required):
            raise ValueError(f'{name}: expected procedure text absent')


def source_bundle(repo, folder, record):
    tree = git_bytes(repo, 'ls-tree', '-r', '-z', record['commit'], '--', folder.as_posix())
    files = {}
    size = 0
    ignored = {'manifest.json', 'BRIEF.md', 'TASK.md', *record['fixtures']}
    for item in tree.split(b'\0'):
        if not item:
            continue
        _, name = item.split(b'\t', 1)
        path = PurePosixPath(os.fsdecode(name))
        relative = path.relative_to(folder.as_posix())
        if relative.as_posix() in ignored or 'fixtures' in relative.parts[:1]:
            continue
        if '..' in relative.parts:
            raise ValueError('invalid tracked tool path')
        data = tracked_blob(repo, record['commit'], path, MAX_ENTRY)
        size += len(data)
        if size > MAX_BUNDLE:
            raise ValueError('tool source exceeds the isolated fixture bundle limit')
        files[relative] = data
    return files


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode('utf-8')


def run_fixture(executor, files, sample):
    with tempfile.TemporaryDirectory(prefix='fleetwright-tool-fixture-') as name:
        root = Path(name)
        work, output, hooks = (root / part for part in ('work', 'output', 'hooks'))
        for path in (work, output, hooks):
            path.mkdir(mode=0o700)
        for relative, data in files.items():
            file = work / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        container = f'fleetwright-task-{secrets.token_hex(6)}-{secrets.token_hex(6)}'
        try:
            argv = executor.create(container, work, output, hooks, 20, agent='tool', profile=None,
                                   args=('-I', '/work/tool.py'))
            limits = isolation.scratch_limits(work, output)
            with tempfile.TemporaryFile() as prompt, (root / 'stdout').open('wb') as stdout, (root / 'stderr').open('wb') as stderr:
                prompt.write(canonical(sample) + b'\n')
                prompt.seek(0)
                with subprocess.Popen(argv, env=isolation.runtime_env(), stdin=prompt,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                    try:
                        code = isolation.wait_bounded(process, stdout, stderr, 24, scratch=(work, output), limits=limits)
                    finally:
                        if process.poll() is None:
                            process.kill()
            if code:
                raise ValueError(f'entry exited with status {code}')
            return canonical(json.loads(bounded_read(root / 'stdout', MAX_ENTRY)))
        finally:
            isolation.remove(container, executor.binary)
            for path in (work, output):
                isolation.remove_scratch_folder(path)


def verify(repo, ident, commit):
    ident = tool_id(ident)
    if not COMMIT.fullmatch(commit):
        raise ValueError('supply the full Git commit ID')
    path = verification_path(repo, ident, commit)
    with locked(path):
        path.unlink(missing_ok=True)
        evidence = check_version(repo, ident, commit)
        write_json(path, evidence, indent=2, newline=True, mode=0o600)
    return evidence


def check_version(repo, ident, commit):
    record = pinned_version(repo, ident, commit)
    folder = CATALOG / ident
    if not 1 <= len(record['fixtures']) <= MAX_FIXTURES:
        raise ValueError(f'declare between 1 and {MAX_FIXTURES} JSON fixtures')
    fixtures = [(name, fixture_input(repo, commit, folder, name)) for name in record['fixtures']]
    if record['kind'] == 'skill':
        check_skill(repo, folder, record, fixtures)
    else:
        files = source_bundle(repo, folder, record)
        executor = isolation.Executor.load(settings(), 'tool')
        for name, fixture in fixtures:
            if set(fixture) != {'input', 'expected'}:
                raise ValueError(f'{name} must declare input and expected JSON values')
            try:
                result = run_fixture(executor, files, fixture['input'])
                if result != canonical(fixture['expected']):
                    raise ValueError('output differs from expected JSON')
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                raise ValueError(f'{name}: {error}') from error
    return {'id': ident, 'commit': commit, 'kind': record['kind'], 'fixtures': record['fixtures'],
            'checked_at': datetime.now(UTC).isoformat()}


def release(repo, args):
    ident = tool_id(args.id)
    card = board(repo, 'show', args.card)
    commit = card['commit']
    review = card.get('review') or {}
    base = review.get('base') or ''
    if (card['status'] != 'merged' or review.get('verdict') != 'approve' or review.get('commit') != commit
            or not COMMIT.fullmatch(base)):
        raise ValueError('release requires a merged team card with an approval on the exact commit')
    if not card['title'].startswith(f'Tool {ident} from '):
        raise ValueError('this card does not belong to the requested tool')
    record = pinned_version(repo, ident, commit, require_clean=True)
    paths = git_bytes(repo, 'diff', '--name-only', '--no-renames', '-z', base, commit).split(b'\0')
    folder = (CATALOG / ident).as_posix() + '/'
    changed = [os.fsdecode(name) for name in paths if name]
    if not changed or any(not name.startswith(folder) for name in changed):
        raise ValueError('the reviewed change must update only this tool directory')
    path = verification_path(repo, ident, commit)
    with locked(path):
        try:
            evidence = json.loads(bounded_read(path, MAX_METADATA))
        except FileNotFoundError:
            raise ValueError('run agent-tool check on the exact reviewed commit before releasing') from None
        if not isinstance(evidence, dict) or any(evidence.get(key) != record[key] for key in ('id', 'commit', 'kind', 'fixtures')):
            raise ValueError('fixture evidence does not match the reviewed tool version')
        args.commit = commit
        return activate(repo, args)
