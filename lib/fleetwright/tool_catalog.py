"""Draft project tools, inspect metadata and select reviewed Git versions."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from . import task
from .config import state_dir
from .files import atomic_write, write_json
from .routing import WORKERS

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Path('.fleetwright/tools')
TOOL_ID = re.compile(r'[a-z][a-z0-9-]{0,62}')
COMMIT = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?')
ENTRIES = {'skill': 'SKILL.md', 'cli': 'tool.py'}
MAX_METADATA = 65536
MAX_ENTRY = 1048576
ARRAY_FIELDS = ('permissions', 'inputs', 'outputs', 'examples', 'fixtures')
BUILTIN = {
    'id': 'installation-report', 'title': 'Fleetwright installation report', 'kind': 'builtin',
    'description': 'Check platform, Python, SQLite, configured paths, commands and user scheduling.',
    'owner': 'Fleetwright', 'version': '1', 'scope': 'local', 'permissions': [], 'inputs': [],
    'outputs': ['Read-only installer diagnostics'], 'examples': ['agent-tool report'],
    'fixtures': [], 'entry': None, 'status': 'available', 'commit': None,
}


def tool_id(value):
    if not TOOL_ID.fullmatch(value) or value == BUILTIN['id']:
        raise ValueError(f'{value!r} is not a project tool ID')
    return value


def repo_path(folder):
    return Path(task.line(folder, 'rev-parse', '--show-toplevel')).resolve()


def optional_repo():
    folder = Path.cwd()
    # Distinguish a normal directory from a checkout whose Git metadata cannot be opened.
    if any(os.path.lexists(parent / '.git') for parent in (folder, *folder.parents)):
        return repo_path(folder)
    return None


def registry_path(repo):
    common = task.line(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    key = hashlib.sha256(os.fsencode(Path(common).resolve())).hexdigest()
    return state_dir() / 'tool-catalog' / f'{key}.json'


def registry(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('history'), dict):
        raise ValueError('unsupported tool catalog selection format')
    histories = value['history']
    for ident, versions in histories.items():
        tool_id(ident)
        if not isinstance(versions, list) or not versions or any(
            not isinstance(revision, str) or not COMMIT.fullmatch(revision) for revision in versions
        ):
            raise ValueError(f'invalid tool selection history for {ident}')
    return histories


@contextmanager
def edit_registry(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        histories = registry(path)
        yield histories
        write_json(path, {'schema': 1, 'history': histories}, indent=2, newline=True,
                   mode=0o600, fsync=True, fsync_parent=True)


def bounded_read(path, limit):
    with path.open('rb') as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'{path.name} exceeds {limit} bytes')
    return data


def metadata(data, ident):
    value = json.loads(data)
    if not isinstance(value, dict) or value.get('id') != ident or value.get('kind') not in ('skill', 'cli'):
        raise ValueError(f'{ident} manifest must match its directory and specify skill or cli')
    required_fields = ('title', 'description', 'owner', 'version', 'scope')
    for field in required_fields:
        item = value.get(field)
        if not isinstance(item, str) or not item.strip() or not item.isprintable():
            raise ValueError(f'{ident} manifest requires printable {field}')
    for field in ARRAY_FIELDS:
        items = value.get(field)
        if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() or not item.isprintable()
                                             for item in items):
            raise ValueError(f'{ident} manifest {field} must be an array of printable strings')
    for item in value['fixtures']:
        path = PurePosixPath(item)
        if path.is_absolute() or '..' in path.parts or path.as_posix() != item or item == '.':
            raise ValueError(f'{ident} manifest fixture paths must be relative to the tool directory')
    return {key: value[key] for key in ('id', 'kind', *required_fields, *ARRAY_FIELDS)} | {'entry': ENTRIES[value['kind']]}


def local_file(repo, relative):
    candidate = repo / relative
    if candidate.resolve() != candidate or not candidate.is_file():
        raise ValueError(f'expected a regular file at {relative}')
    return candidate


def draft_version(repo, ident):
    folder = CATALOG / ident
    document = metadata(bounded_read(local_file(repo, folder / 'manifest.json'), MAX_METADATA), ident)
    for name in (document['entry'], *document['fixtures']):
        local_file(repo, folder / name)
    return {**document, 'status': 'draft', 'commit': None}


def git_bytes(repo, *args):
    return task.git(repo, '--no-replace-objects', '--no-optional-locks', *args).stdout


def blob_spec(repo, revision, path, limit):
    spec = f'{revision}:{path.as_posix()}'
    size = int(git_bytes(repo, 'cat-file', '-s', spec))
    if size > limit:
        raise ValueError(f'{path.name} exceeds {limit} bytes')
    return spec


def tracked_blob(repo, revision, path, limit):
    return git_bytes(repo, 'cat-file', 'blob', blob_spec(repo, revision, path, limit))


def clean_checkout(repo, folder, revision, files):
    diff_args = ('--name-only', '--no-ext-diff', '--no-textconv')
    if git_bytes(repo, 'diff', *diff_args, 'HEAD', revision, '--', str(folder)):
        raise ValueError(f'check out the reviewed version of {folder} before activating')
    if git_bytes(repo, 'diff', '--cached', *diff_args, revision, '--', str(folder)):
        raise ValueError(f'commit or remove local changes in {folder} before activating')
    root = repo / folder
    error = f'commit or remove local changes in {folder} before activating'
    if root.resolve() != root or not root.is_dir():
        raise ValueError(error)
    remaining = set(files)
    for current, directories, filenames in os.walk(root):
        directory = Path(current)
        if any((directory / name).is_symlink() for name in directories):
            raise ValueError(error)
        for name in filenames:
            item = directory / name
            relative = item.relative_to(repo).as_posix()
            if relative not in remaining or not item.is_file() or item.is_symlink():
                raise ValueError(error)
            mode, digest = files[relative]
            hashed = git_bytes(repo, 'hash-object', '--no-filters', '--', relative).decode().strip()
            executable = item.stat().st_mode & 0o100 != 0
            if hashed != digest or executable != (mode == b'100755'):
                raise ValueError(error)
            remaining.remove(relative)
    if remaining:
        raise ValueError(error)


def pinned_version(repo, ident, revision, *, require_clean=False):
    if not COMMIT.fullmatch(revision):
        raise ValueError('supply the full Git commit ID')
    resolved = git_bytes(repo, 'rev-parse', '--verify', '--end-of-options', revision + '^{commit}').decode().strip()
    if resolved != revision:
        raise ValueError('supply the full Git commit ID')
    folder = CATALOG / ident
    listing = git_bytes(repo, 'ls-tree', '-r', '-z', revision, '--', folder.as_posix())
    files = {}
    for item in listing.split(b'\0'):
        if not item:
            continue
        header, name = item.split(b'\t', 1)
        mode, _, digest = header.split()
        if mode not in {b'100644', b'100755'}:
            raise ValueError(f'{ident} version contains a symlink or submodule')
        files[os.fsdecode(name)] = (mode, digest.decode())
    manifest_path = folder / 'manifest.json'
    if manifest_path.as_posix() not in files:
        raise ValueError(f'{ident} has no tracked manifest at {revision}')
    document = metadata(tracked_blob(repo, revision, manifest_path, MAX_METADATA), ident)
    for name in (document['entry'], *document['fixtures']):
        if (folder / name).as_posix() not in files:
            raise ValueError(f'{ident} version must track {name}')
    blob_spec(repo, revision, folder / document['entry'], MAX_ENTRY)
    if require_clean:
        clean_checkout(repo, folder, revision, files)
    return {**document, 'status': 'active', 'commit': revision}


def get(repo, histories, ident):
    if ident == BUILTIN['id']:
        return BUILTIN
    tool_id(ident)
    if repo is None:
        raise ValueError('run this action from the project checkout or pass --repo')
    if ident in histories:
        return pinned_version(repo, ident, histories[ident][-1])
    return draft_version(repo, ident)


def rows(repo, histories):
    yield BUILTIN
    if repo is None:
        return
    folder = repo / CATALOG
    if folder.resolve() != folder:
        raise ValueError(f'{CATALOG} must stay in the project checkout')
    drafts = {item.name for item in folder.iterdir() if item.is_dir() and TOOL_ID.fullmatch(item.name)
              and item.name != BUILTIN['id']} if folder.is_dir() else set()
    for ident in sorted(drafts | histories.keys()):
        try:
            yield get(repo, histories, ident)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            yield {'id': ident, 'title': ident, 'kind': None, 'description': str(error), 'status': 'invalid',
                   'owner': None, 'scope': None, 'version': None, 'entry': None, 'commit': None,
                   **{field: [] for field in ARRAY_FIELDS}}


def draft(repo, args):
    ident = tool_id(args.id)
    title = args.title.strip()
    entry = ENTRIES[args.kind]
    path = repo / CATALOG / ident
    if path.resolve() != path:
        raise ValueError(f'{CATALOG} must stay in the project checkout')
    brief = (bounded_read(args.brief, MAX_METADATA).decode('utf-8') if args.brief else title + '\n')
    rules = ('Keep changes under this tool directory. Implement a Python entry point that reads one JSON value '
             'from stdin and writes one JSON value to stdout. Each fixture needs input and expected keys.'
             if args.kind == 'cli' else
             'Keep changes under this tool directory. Write the named procedure in SKILL.md and provide a '
             'contains array of expected procedure text in each JSON fixture.')
    record = {'id': ident, 'kind': args.kind, 'title': title,
              'description': f'Draft for {title}', 'owner': 'project', 'version': '0.1.0', 'scope': 'project',
              'permissions': [], 'inputs': [], 'outputs': [], 'examples': [], 'fixtures': ['fixtures/basic.json']}
    metadata(json.dumps(record).encode(), ident)
    path.mkdir(mode=0o700, parents=True)
    write_json(path / 'manifest.json', record, indent=2, newline=True, replace=False)
    fixture = {'input': {}, 'expected': {}} if args.kind == 'cli' else {'contains': []}
    write_json(path / 'fixtures/basic.json', fixture, indent=2, newline=True, replace=False)
    atomic_write(path / 'BRIEF.md', brief, replace=False)
    task_brief = f'Implement the committed draft in {path.relative_to(repo)}. Read its BRIEF.md.\n\n{rules}\n'
    atomic_write(path / 'TASK.md', task_brief, replace=False)
    body = (f'---\nname: {ident}\ndescription: "Draft for {ident}"\n---\n\n# {title}\n\n'
            'Complete this skill from `BRIEF.md` and validate it with the fixture.\n') if args.kind == 'skill' else (
            '#!/usr/bin/env python3\n\n'
            'raise SystemExit("Complete this draft from BRIEF.md before using it.")\n')
    atomic_write(path / entry, body, replace=False)
    print(path.relative_to(repo))


def activate(repo, args):
    ident, revision = tool_id(args.id), args.commit
    path = registry_path(repo)
    with edit_registry(path) as histories:
        document = pinned_version(repo, ident, revision, require_clean=True)
        versions = histories.setdefault(ident, [])
        if not versions or versions[-1] != revision:
            versions.append(revision)
    print(f"Activated {document['id']} at {revision}")


def rollback(repo, ident):
    tool_id(ident)
    with edit_registry(registry_path(repo)) as histories:
        versions = histories.get(ident)
        if not versions:
            raise ValueError(f'{ident} has no active selection')
        if len(versions) == 1:
            del histories[ident]
            result = f'Deactivated {ident}'
        else:
            previous = versions[-2]
            try:
                pinned_version(repo, ident, previous)
            except ValueError as error:
                raise ValueError(f'previous selection unavailable. Restore its commit or use agent-tool deactivate {ident}. '
                                 f'{error}') from None
            versions.pop()
            result = f'Rolled back {ident} to {previous}'
    print(result)


def deactivate(repo, ident):
    tool_id(ident)
    with edit_registry(registry_path(repo)) as histories:
        if ident not in histories:
            raise ValueError(f'{ident} has no active selection')
        del histories[ident]
    print(f'Deactivated {ident}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, help='project checkout (defaults to the current directory)')
    commands = parser.add_subparsers(dest='command', required=True)
    listing = commands.add_parser('list', help='list available, draft and active tools')
    listing.add_argument('--json', action='store_true')
    details = commands.add_parser('show', help='read tool metadata')
    details.add_argument('id')
    details.add_argument('--json', action='store_true')
    create = commands.add_parser('draft', help='create a project tool with a brief and fixture')
    create.add_argument('id')
    create.add_argument('--kind', required=True, choices=ENTRIES)
    create.add_argument('--title', required=True)
    create.add_argument('--brief', type=Path)
    select = commands.add_parser('activate', help='select a clean tracked tool at an exact commit')
    select.add_argument('id')
    select.add_argument('--commit', required=True)
    revert = commands.add_parser('rollback', help='restore the previous selection or deactivate the first')
    revert.add_argument('id')
    clear = commands.add_parser('deactivate', help='clear the project selection and rollback history for a tool')
    clear.add_argument('id')
    entry = commands.add_parser('entry', help='read the Git blob of an active tool')
    entry.add_argument('id')
    build = commands.add_parser('build', help='assign the committed draft to an explicitly permitted worker')
    build.add_argument('id')
    build.add_argument('--worker', required=True, choices=WORKERS)
    build.add_argument('--reviewer', required=True, choices=WORKERS)
    build.add_argument('--eligible', required=True, choices=WORKERS)
    build.add_argument('--timeout', type=int)
    build.add_argument('--permissions', choices=('native', 'workspace', 'isolated'))
    build.add_argument('--retry', action='store_true')
    check = commands.add_parser('check', help='verify the fixtures of a pinned tool version')
    check.add_argument('id')
    check.add_argument('--commit', required=True)
    release = commands.add_parser('release', help='activate a merged, independently approved and fixture-checked tool')
    release.add_argument('id')
    release.add_argument('--card', required=True)
    commands.add_parser('report', help='run the built-in read-only installation report')
    args = parser.parse_args(argv)
    if args.command == 'report':
        return subprocess.run([str(ROOT / 'install.sh'), '--doctor'], check=False, timeout=30).returncode
    if args.command == 'show' and args.id == BUILTIN['id']:
        result = BUILTIN
    else:
        repo = optional_repo() if args.repo is None and args.command == 'list' else repo_path(args.repo or Path.cwd())
        if args.command == 'draft':
            return draft(repo, args)
        if args.command == 'activate':
            return activate(repo, args)
        if args.command == 'rollback':
            return rollback(repo, args.id)
        if args.command == 'deactivate':
            return deactivate(repo, args.id)
        if args.command in ('build', 'check', 'release'):
            from . import tool_flow

            if args.command == 'release':
                return tool_flow.release(repo, args)
            data = tool_flow.commission(repo, args) if args.command == 'build' else tool_flow.verify(repo, args.id, args.commit)
            print(json.dumps(data, ensure_ascii=False))
            return 0
        histories = registry(registry_path(repo)) if repo is not None else {}
        if args.command == 'list':
            result = list(rows(repo, histories))
            if not args.json:
                for item in result:
                    print(f"{item['id']:<24} {item['status']:<10} {item['title']}")
                return 0
        else:
            result = get(repo, histories, args.id)
            if args.command == 'entry':
                if result['status'] != 'active':
                    raise ValueError('activate a tracked project tool before reading its pinned entry')
                path = CATALOG / args.id / result['entry']
                sys.stdout.buffer.write(tracked_blob(repo, result['commit'], path, MAX_ENTRY))
                return 0
    if args.command == 'show' and not args.json:
        for field, value in result.items():
            display = ', '.join(value) if isinstance(value, list) else value
            print(f'{field:<12} {display or "-"}')
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
