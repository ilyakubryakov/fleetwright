"""Local code navigation for a single immutable Git snapshot."""

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections import defaultdict, deque
from contextlib import closing
from functools import cached_property
from pathlib import Path, PurePosixPath

from . import search
from .config import config_path, settings, state_dir
from .python_symbols import Symbols
from .task import git
from .task_policy import Policy

VERSION = f'1-py{sys.version_info.major}.{sys.version_info.minor}'
SHA = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
TERM = re.compile(r'[\w.]+')
MAX_FILE = 256 * 1024
MAX_CORPUS = 16 * 1024 * 1024
MAX_FILES = 2000
MAX_SEEDS = 96
MAX_NEIGHBORS = 24
MAX_VISITED = 200
MAX_GRAPH_ITEMS = 4
SECRET_CLASSES = {'secret', 'secrets', 'credential', 'credentials'}
DESTINATIONS = ('claude', 'codex', 'agy', 'local')

SCHEMA = """
CREATE TABLE metadata (version TEXT, revision TEXT, manifest TEXT);
CREATE TABLE symbols (
    id INTEGER PRIMARY KEY, path TEXT, name TEXT, qualified TEXT,
    line INTEGER, end INTEGER, kind TEXT
);
CREATE INDEX symbols_name ON symbols(name);
CREATE INDEX symbols_qualified ON symbols(qualified);
CREATE TABLE calls (caller INTEGER, callee INTEGER, line INTEGER, PRIMARY KEY(caller, callee));
CREATE INDEX incoming_calls ON calls(callee, caller);
"""


class Unavailable(ValueError):
    """The graph may be skipped while other context stays available."""


def read_git(repo, *args, isolated=False):
    return git(repo, '--no-optional-locks', '--no-replace-objects', *args, isolated=isolated, local_only=True).stdout


def git_path(repo, *args):
    return Path(os.fsdecode(read_git(repo, *args).rstrip(b'\n'))).resolve()


def check_fixture(*paths):
    if os.environ.get('FLEETWRIGHT_CONTEXT_TEST') == '1':
        fixture = config_path().parent.resolve()
        if any(not path.is_relative_to(fixture) for path in paths):
            raise ValueError('code graph test repositories and cache must stay under the isolated config directory')


def clean_source(path, data):
    try:
        text = data.decode('utf-8-sig')
    except UnicodeError:
        return None
    if ('\0' in text or search.secrets.CREDENTIAL_MARKER.search(text)
            or search.sensitive(path + '\n' + text)):
        return None
    return text


class Snapshot:
    def __init__(self, path, revision=None):
        requested = Path(path).expanduser().resolve()
        check_fixture(requested, state_dir())
        self.repo = git_path(requested, 'rev-parse', '--show-toplevel')
        metadata = git_path(self.repo, 'rev-parse', '--path-format=absolute', '--absolute-git-dir')
        common = git_path(self.repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        worktrees = read_git(self.repo, 'worktree', 'list', '--porcelain', '-z')
        anchor = worktrees.split(b'\0', 1)[0].removeprefix(b'worktree ')
        self.anchor = Path(os.fsdecode(anchor)).resolve() if anchor else self.repo
        check_fixture(self.repo, metadata, common, self.anchor)
        if revision is not None and not SHA.fullmatch(revision):
            raise ValueError('use a full Git commit SHA for the code revision')
        self.pinned = revision is not None
        self.revision = self.commit(revision or 'HEAD')
        if revision is not None and self.revision != revision:
            raise ValueError('the code revision must name a Git commit')
        key = hashlib.sha256(os.fsencode(common)).hexdigest()
        cache = state_dir() / 'code-graph'
        self.index = cache / key / f'{self.revision}-{VERSION}.sqlite'
        if cache.is_symlink() or self.index.parent.is_symlink():
            raise ValueError('code graph cache directories must not be symbolic links')

    def commit(self, ref):
        return read_git(self.repo, 'rev-parse', '--verify', f'{ref}^{{commit}}').strip().decode('ascii')

    def require_current(self):
        if self.pinned:
            return
        dirty = read_git(self.repo, 'status', '--porcelain=v1', '-z', '--untracked-files=normal',
                         '--ignore-submodules=none', isolated=True)
        bypass = read_git(self.repo, 'ls-files', '-v', '-z')
        if (dirty or any(row[:1] == b'S' or row[:1].islower() for row in bypass.split(b'\0'))
                or self.commit('HEAD') != self.revision):
            raise Unavailable('checkout changed or is dirty; use ordinary search for current code')

    @cached_property
    def manifest(self):
        raw = read_git(self.repo, 'ls-tree', '-r', '-l', '-z', self.revision)
        files = {}
        total = skipped = 0
        for entry in raw.split(b'\0'):
            if not entry:
                continue
            info, name = entry.split(b'\t', 1)
            mode, kind, oid, size = info.split()
            if not name.endswith(b'.py') or mode not in (b'100644', b'100755') or kind != b'blob':
                continue
            path = PurePosixPath(os.fsdecode(name))
            if (not path.as_posix().isprintable() or path.is_absolute()
                    or any(part.startswith('.') or part in search.PRUNE for part in path.parts)
                    or search.secret_name(path)):
                skipped += 1
                continue
            if not size.isdigit():
                skipped += 1
                continue
            size = int(size)
            if len(files) == MAX_FILES or size > MAX_FILE or total + size > MAX_CORPUS:
                skipped += 1
                continue
            files[path.as_posix()] = (oid.decode('ascii'), size)
            total += size
        return files, skipped

    def permits(self, path, policy, *, checkout=True):
        try:
            policy.check(self.anchor / path, resolve=False, require_class=True, denied_classes=SECRET_CLASSES)
            if checkout and self.repo != self.anchor:
                policy.check(self.repo / path, resolve=False, denied_classes=SECRET_CLASSES)
        except ValueError:
            return False
        return True

    def source(self, path):
        if path not in self.manifest[0]:
            return None
        oid, size = self.manifest[0][path]
        try:
            data = read_git(self.repo, 'cat-file', 'blob', oid)
        except ValueError:
            # A partial clone may not have this blob. Keep the explicit local
            # boundary and leave it out of the index or context pack.
            return None
        return clean_source(path, data) if len(data) == size else None

    def identity(self):
        digest = hashlib.sha256()
        for path, (oid, _) in self.manifest[0].items():
            digest.update(f'{path}\0{oid}\n'.encode())
        config = {key: settings().get(key) for key in ('data_classes', 'data_default_class', 'providers')}
        digest.update(json.dumps(config, sort_keys=True).encode())
        digest.update(json.dumps(search.credential_options()).encode())
        return VERSION, self.revision, digest.hexdigest()


def build(repo, revision=None):
    snapshot = Snapshot(repo, revision)
    policies = [Policy(settings(), provider) for provider in DESTINATIONS]
    if not any(policy.configured and any(
        policy.agent in allow and label.casefold() not in SECRET_CLASSES
        for label, allow in policy.providers.items()
    ) for policy in policies):
        raise ValueError('configure a data admission class before building the code graph')
    definitions, calls = [], []
    files, skipped = snapshot.manifest
    indexed = 0
    for path in files:
        # Linked worktrees share this cache. Build the corpus under the main
        # checkout's policy and apply the requesting checkout rules at lookup.
        if not any(snapshot.permits(path, policy, checkout=False) for policy in policies) or (text := snapshot.source(path)) is None:
            skipped += 1
            continue
        try:
            found, outgoing = Symbols(path).scan(text)
        except (SyntaxError, ValueError, RecursionError):
            skipped += 1
            continue
        definitions.extend(found)
        calls.extend(outgoing)
        indexed += 1
    snapshot.index.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix='.index-', dir=snapshot.index.parent, delete=False) as handle:
        pending = Path(handle.name)
    try:
        with closing(sqlite3.connect(pending)) as db, db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO metadata VALUES (?, ?, ?)', snapshot.identity())
            keys, ids = defaultdict(list), {}
            for number, item in enumerate(definitions, 1):
                db.execute('INSERT INTO symbols VALUES (?, ?, ?, ?, ?, ?, ?)',
                           (number, item.path, item.name, item.qualified, item.line, item.end, item.kind))
                ids[item] = number
                keys[item.qualified].append(number)
            edges = {}
            for caller, target, line in calls:
                if len(keys.get(target, ())) == 1:
                    edges.setdefault((ids[caller], keys[target][0]), line)
            db.executemany('INSERT INTO calls VALUES (?, ?, ?)',
                           ((caller, callee, line) for (caller, callee), line in edges.items()))
        pending.replace(snapshot.index)
    finally:
        pending.unlink(missing_ok=True)
    return {'revision': snapshot.revision, 'files': indexed, 'skipped': skipped,
            'symbols': len(definitions), 'calls': len(edges), 'indexer': VERSION}


def terms(text):
    return list(dict.fromkeys(word.strip('.') for word in TERM.findall(text) if word.strip('.')))[:12]


def item(snapshot, path, line, end, title, source, relation):
    fragment = '\n'.join(source.split('\n')[line - 1:min(end, line + 3)])
    fragment = ''.join(char for char in fragment[:600] if char.isprintable() or char in '\n\t')
    return {
        'source': 'code', 'path': path, 'line': line, 'heading': title, 'excerpt': fragment,
        'revision': snapshot.revision, 'relation': relation,
    }


def lookup_graph(snapshot, query, admitted, limit):
    db_path = snapshot.index
    if db_path.is_symlink() or not db_path.is_file() or db_path.stat().st_nlink != 1:
        raise Unavailable('this revision has no local code graph')
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        if db.execute('SELECT * FROM metadata').fetchone() != snapshot.identity():
            raise Unavailable('the graph does not match this Git snapshot')
        tokens = terms(query)
        placeholders = ','.join('?' for _ in tokens)
        if not tokens:
            return []
        seeds = db.execute(
            f'SELECT id FROM symbols WHERE qualified IN ({placeholders}) OR name IN ({placeholders}) '
            f'ORDER BY qualified IN ({placeholders}) DESC, kind = ? ASC, path, line LIMIT ?',
            (*tokens, *tokens, *tokens, 'test', MAX_SEEDS),
        )
        pending = deque((ident, 'definition', 0, None, None) for ident, in seeds)
        downstream = deque()
        results, seen = [], set()
        while (pending or downstream) and len(results) < min(limit, MAX_GRAPH_ITEMS) and len(seen) < MAX_VISITED:
            ident, relation, depth, origin, site = (pending or downstream).popleft()
            if ident in seen:
                continue
            seen.add(ident)
            row = db.execute(
                'SELECT path, qualified, line, end, kind FROM symbols WHERE id=?', (ident,)
            ).fetchone()
            if row is None:
                raise Unavailable('graph has a missing symbol')
            path, label, line, end, kind = row
            text = admitted(path)
            if text is None:
                continue
            if relation == 'caller' and kind == 'test':
                relation = 'test'
            title = f'{label} [{relation}]' if origin is None else f'{label} [{relation} of {origin}, static estimate]'
            start = max(line, site - 1) if site else line
            results.append(item(snapshot, path, start, end, title, text, relation))
            if depth >= 2 or relation == 'callee':
                continue
            callers = db.execute(
                "SELECT caller, calls.line FROM calls JOIN symbols ON id=caller WHERE callee=? "
                "ORDER BY kind = 'test' DESC, path, calls.line LIMIT ?", (ident, MAX_NEIGHBORS)
            )
            pending.extend((caller, 'caller', depth + 1, label, site) for caller, site in callers)
            if depth == 0:
                targets = db.execute('SELECT callee FROM calls WHERE caller=? ORDER BY callee LIMIT ?',
                                     (ident, MAX_NEIGHBORS))
                downstream.extend((callee, 'callee', depth + 1, label, None) for callee, in targets)
        return results


def lookup_lexical(snapshot, query, admitted, limit):
    words = [word.rsplit('.', 1)[-1] for word in terms(query)]
    if not words:
        return []
    expression = re.compile(r'\b(?:' + '|'.join(map(re.escape, words)) + r')\b')
    results = []
    for path in snapshot.manifest[0]:
        if (text := admitted(path)) is None:
            continue
        for line, value in enumerate(text.split('\n'), 1):
            if expression.search(value):
                results.append(item(snapshot, path, line, line + 2, 'identifier match', text, 'keyword'))
                if len(results) == limit:
                    return results
    return results


def lookup(repo, query, policy, *, revision=None, mode='graph', limit=8):
    snapshot = Snapshot(repo, revision)
    source_cache = {}

    def admitted(path):
        if path not in source_cache:
            source_cache[path] = snapshot.source(path) if path in snapshot.manifest[0] and snapshot.permits(path, policy) else None
        return source_cache[path]

    snapshot.require_current()
    reason = None
    if mode == 'graph':
        try:
            results = lookup_graph(snapshot, query, admitted, limit)
            if not results:
                raise Unavailable('no matching definitions in the admitted graph')
        except (Unavailable, sqlite3.DatabaseError, OSError):
            reason = 'graph unavailable or no admitted definitions; used Git keyword search'
            mode = 'lexical'
    if mode == 'lexical':
        results = lookup_lexical(snapshot, query, admitted, limit)
    snapshot.require_current()
    return results, reason
