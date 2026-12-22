"""Read effective decisions from indexed Markdown frontmatter."""

import re
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

from . import search

FIELDS = {'tags', 'created', 'effective', 'status', 'scope', 'supersedes', 'confirmed_by'}
ACTIVE = {'accepted', 'active'}
HISTORICAL = {'archived', 'superseded'}
FIELD = re.compile(r'^([a-z_]+):\s*(.*?)\s*$')
ITEM = re.compile(r'^\s*-\s+(\S.*)$')
WIKI_LINK = re.compile(r'\[\[([^#|\]]+)(?:[#|][^\]]*)?\]\]')


def header(path):
    with path.open(encoding='utf-8-sig', errors='replace') as stream:
        data = parse_header(stream.read(16384))
    if search.sensitive('\n'.join(value for group in data.values() for value in group)):
        return {}
    return data


def parse_header(text):
    text = text[:16384].removeprefix('\ufeff')
    lines = text.splitlines()
    if not lines or lines[0].strip() != '---':
        return {}
    try:
        end = next(i for i, line in enumerate(lines[1:], 1) if line in ('---', '...'))
    except StopIteration:
        return {}
    values = defaultdict(list)
    field = None
    for line in lines[1:end]:
        if match := FIELD.fullmatch(line):
            field, value = match.groups()
            if field in FIELDS and value:
                values[field].append(value.strip('"\''))
        elif field in FIELDS and (match := ITEM.fullmatch(line)):
            values[field].append(match[1].strip('"\''))
    return {key: items for key, items in values.items() if items}


def has_decision_tag(data):
    return any('type/decision' in re.findall(r'[\w/-]+', tag) for tag in data.get('tags', []))


def decision(root, path, title, size, mtime_ns):
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            return None
        stat = path.stat()
        if not path.is_file() or (stat.st_size, stat.st_mtime_ns) != (size, mtime_ns):
            return None
        data = header(path)
    except OSError:
        return None
    if not has_decision_tag(data):
        return None
    status = data.get('status', [''])[0].casefold()
    if status not in ACTIVE | HISTORICAL:
        return None
    dates = data.get('effective') or data.get('created') or ['']
    try:
        effective = date.fromisoformat(dates[0])
    except ValueError:
        return None
    key = path.resolve().relative_to(root).with_suffix('').as_posix()
    return {'path': str(path), 'title': title, 'key': key, 'status': status, 'effective': effective.isoformat(),
            'scope': data.get('scope', [''])[0], 'confirmed_by': data.get('confirmed_by', [''])[0],
            'supersedes': [match for value in data.get('supersedes', []) for match in WIKI_LINK.findall(value)]}


def archive(at, *, history=False, scope=None, vault=None, index_dir=None):
    root = (vault or search.vault_path()).resolve()
    with closing(search.connect_readonly(state=index_dir, immutable=True)) as db:
        return read_archive(db, root, at, history=history, scope=scope)


def read_archive(db, root, at, *, history=False, scope=None):
    indexed = db.execute("SELECT path,title,size,mtime_ns FROM files WHERE source='vault' AND status='ok' "
                         "AND lower(path) GLOB '*.md'").fetchall()
    notes = [item for name, title, size, mtime_ns in indexed
             if (item := decision(root, Path(name), title, size, mtime_ns)) is not None]
    by_key = {item['key']: item for item in notes}
    by_name = defaultdict(list)
    for item in notes:
        by_name[Path(item['key']).name].append(item)
    successors = defaultdict(list)
    for item in notes:
        for key in item['supersedes']:
            key = key.removesuffix('.md')
            candidates = by_name.get(key, [])
            target = by_key.get(key) if '/' in key else candidates[0] if len(candidates) == 1 else None
            if target and target['effective'] < item['effective']:
                successors[target['key']].append(item)
    results = []
    for item in notes:
        if item['effective'] > at or (scope and item['scope'].casefold() != scope.casefold()):
            continue
        replacements = sorted(successors[item['key']], key=lambda other: (other['effective'], other['key']))
        current = (not replacements or replacements[0]['effective'] > at) and (
            item['status'] in ACTIVE or bool(replacements))
        if history or current:
            results.append({**item, 'active': current,
                            'superseded_by': [other['key'] for other in replacements if other['effective'] <= at]})
    return sorted(results, key=lambda item: (item['effective'], item['key']), reverse=True)
