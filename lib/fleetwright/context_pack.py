"""Assemble small, destination-specific excerpts without calling a model."""

import json
import os
from contextlib import closing
from pathlib import Path

from . import code_graph, search
from .config import config_path, settings
from .decisions import has_decision_tag, parse_header, read_archive
from .task_policy import Policy

DESTINATIONS = code_graph.DESTINATIONS
SECRET_CLASSES = code_graph.SECRET_CLASSES
DEFAULT_BYTES = 8000
MAX_BYTES = 32000
MAX_ITEMS = 30


def source_relative(source, path):
    # Keep the current source boundaries even when the index predates a config change.
    if not path.is_relative_to(source.root) or path.resolve(strict=True) != path:
        return None
    relative = path.relative_to(source.root)
    if (not relative.parts or not relative.as_posix().isprintable()
            or any(part in search.PRUNE or part.startswith('.') for part in relative.parts[:-1])):
        return None
    if (source.max_depth is not None and len(relative.parts) - 1 > source.max_depth
            or any(relative.is_relative_to(excluded) for excluded in source.exclude)):
        return None
    if source.names is not None:
        return relative if source.names.match(path.name) else None
    return relative if path.suffix.lower().lstrip('.') in source.extensions else None


def live_source(db, indexed_path, source, policy):
    path = Path(indexed_path)
    try:
        relative = source_relative(source, path)
        if relative is None or not path.is_file() or search.secret_name(path):
            return None
        policy.check(path, require_class=True, denied_classes=SECRET_CLASSES)
    except (OSError, RuntimeError, ValueError):
        return None
    row = db.execute("SELECT size,mtime_ns,sha FROM files WHERE path=? AND source=? AND status='ok'",
                     (indexed_path, source.name)).fetchone()
    if row is None:
        return None
    try:
        before = path.stat()
        if before.st_nlink != 1 or (before.st_size, before.st_mtime_ns) != row[:2]:
            return None
        text = search.extract(path)
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            return None
        if after.st_nlink != 1 or path.resolve(strict=True) != path:
            return None
    except (OSError, RuntimeError):
        return None
    if (text is None or search._sha(text) != row[2] or search.secrets.CREDENTIAL_MARKER.search(text)
            or search.sensitive(relative.as_posix() + '\n' + text)):
        return None
    return relative, text


def item_for(db, hit, active, source, policy, scope):
    origin = live_source(db, hit['path'], source, policy)
    if origin is None:
        return None
    relative, text = origin
    decision = active.get(hit['path'])
    if decision is None and (scope or has_decision_tag(parse_header(text))):
        # A draft, future decision, or superseded note is not an ordinary search hit.
        return None
    clean, _ = search.drop_secret_tables(text)
    kind = relative.suffix.lower().lstrip('.')
    candidates = [(heading, line, excerpt) for heading, line, excerpt in search.chunk(clean, kind)
                  if excerpt and not search.sensitive(f'{heading}\n{excerpt}')]
    match = next(((heading, line, excerpt) for heading, line, excerpt in candidates
                  if (heading, line) == (hit.get('heading'), hit.get('line'))), None)
    if match is None and 'line' not in hit and candidates:
        match = candidates[0]
    if match is None:
        return None
    heading, line, excerpt = match
    item = {'source': source.name, 'path': relative.as_posix(), 'line': line,
            'heading': ''.join(char for char in heading if char.isprintable()),
            'excerpt': ''.join(char for char in excerpt if char.isprintable() or char in '\n\t')}
    if decision:
        item.update(effective=decision['effective'],
                    scope=''.join(char for char in decision['scope'] if char.isprintable()))
    return item


def render(pack, *, structured=False):
    if structured:
        return json.dumps(pack, ensure_ascii=False, separators=(',', ':')) + '\n'
    lines = [f"# Context for {pack['provider']} on {pack['at']}"]
    if pack.get('code_notice'):
        lines += ['', pack['code_notice']]
    if not pack['items']:
        lines += ['', 'No matching excerpts admitted by the current policy.']
    for item in pack['items']:
        heading = f" · {item['heading']}" if item['heading'] else ''
        effective = f" (effective {item['effective']})" if 'effective' in item else ''
        revision = f"@{item['revision']}" if 'revision' in item else ''
        lines += ['', f"## {item['source']}{revision}/{item['path']}:{item['line']}{heading}{effective}", '',
                  *(f'> {line}' for line in item['excerpt'].splitlines())]
    return '\n'.join(lines) + '\n'


def bytes_used(pack, structured):
    return len(render(pack, structured=structured).encode('utf-8'))


def append_bounded(pack, item, max_bytes, structured):
    excerpt = item['excerpt']
    pack['items'].append(item)
    if bytes_used(pack, structured) <= max_bytes:
        return True
    # JSON escaping and Markdown quoting cost bytes too. Fit the actual payload.
    low, high = 0, len(excerpt) - 1
    while low < high:
        middle = (low + high + 1) // 2
        item['excerpt'] = excerpt[:middle].rstrip() + '…'
        if bytes_used(pack, structured) <= max_bytes:
            low = middle
        else:
            high = middle - 1
    if low >= 24:
        item['excerpt'] = excerpt[:low].rstrip() + '…'
        return True
    pack['items'].pop()
    return False


def check_fixture(configured, index_dir):
    if os.environ.get('FLEETWRIGHT_CONTEXT_TEST') != '1':
        return
    fixture = config_path().parent.resolve()
    root = Path(index_dir or search.STATE).resolve()
    if not root.is_relative_to(fixture) or any(not item.root.is_relative_to(fixture) for item in configured.values()):
        raise ValueError('context test index and sources must stay under the isolated config directory')
    for name in ('index.sqlite', 'index.sqlite-wal', 'index.sqlite-shm'):
        path = root / name
        if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
            raise ValueError('context test index and sidecars must not be shared files or links')


def build(text, provider, at, *, scope=None, sources=None, limit=8, max_bytes=DEFAULT_BYTES,
          structured=False, index_dir=None, code_repo=None, code_revision=None, code_only=False, code_mode='graph'):
    if provider not in DESTINATIONS:
        raise ValueError('choose an explicit context provider: ' + ', '.join(DESTINATIONS))
    if not 1 <= limit <= MAX_ITEMS:
        raise ValueError(f'context item limit must be between 1 and {MAX_ITEMS}')
    if not 256 <= max_bytes <= MAX_BYTES:
        raise ValueError(f'context byte limit must be between 256 and {MAX_BYTES}')
    if (code_revision is not None or code_only or code_mode != 'graph') and code_repo is None:
        raise ValueError('code options require --code-repo')
    if code_repo is not None and (not text.strip() or scope or (code_only and sources is not None)):
        raise ValueError('code context requires search terms and cannot select a decision scope or code-only note sources')
    policy = Policy(settings(), provider)
    if not policy.configured or not any(provider in allow and label.casefold() not in SECRET_CLASSES
                                       for label, allow in policy.providers.items()):
        raise ValueError(f'configure a data admission class for {provider} in {config_path()} before exporting context')
    configured = {source.name: source for source in search.default_sources()}
    if sources is not None and (not sources or sources - configured.keys()):
        raise ValueError('choose configured context sources: ' + ', '.join(sorted(configured)))
    check_fixture(configured, index_dir)
    pack = {'provider': provider, 'at': at, 'items': []}
    if code_repo is not None:
        code_limit = limit if code_only else max(1, limit // 2)
        try:
            items, notice = code_graph.lookup(code_repo, text, policy, revision=code_revision, mode=code_mode,
                                             limit=code_limit)
        except code_graph.Unavailable as error:
            items, notice = [], str(error)
        if notice:
            pack['code_notice'] = notice
        for item in items:
            append_bounded(pack, item, max_bytes, structured)
        if code_only or len(pack['items']) >= limit:
            return pack
    try:
        with closing(search.connect_readonly(state=index_dir, immutable=True)) as db:
            before = db.stamp() if isinstance(db, search.ImmutableIndex) else None
            active = {}
            if sources is None or 'vault' in sources:
                active = {item['path']: item for item in read_archive(db, configured['vault'].root, at, scope=scope)}
            if text:
                hits = search.search(db, text, limit=search.CANDIDATES, lexical_only=True,
                                     sources=sources)['results']
                # Decisions take precedence within the matches, with lexical rank retained.
                hits.sort(key=lambda hit: hit['path'] not in active)
            else:
                hits = ({'path': path, 'source': 'vault'} for path in active)
            for hit in hits:
                source = configured.get(hit['source'])
                if source is not None and (item := item_for(db, hit, active, source, policy, scope)) is not None:
                    append_bounded(pack, item, max_bytes, structured)
                    if len(pack['items']) >= limit:
                        break
            if before is not None and db.stamp() != before:
                raise search.sqlite3.DatabaseError('index changed during the query')
    except search.sqlite3.DatabaseError:
        raise ValueError('could not read a stable search index; retry after indexing finishes') from None
    return pack
