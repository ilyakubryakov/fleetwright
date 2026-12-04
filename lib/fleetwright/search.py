"""Incremental local FTS5 and vector search, fused by rank."""
from __future__ import annotations

import array
import contextlib
import fcntl
from functools import lru_cache
import hashlib
import json
import math
import operator
import os
from pathlib import Path
import re
import shutil

from . import search_privacy as secrets
from .config import path as config_path, projects_root, settings, state_dir, vault_path
from .hooks import is_busy
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SEARCH = settings().get('search', {})
STATE = config_path(SEARCH.get('state_dir', state_dir() / 'search'))
EMBEDDING = settings().get('embedding', {})
API = EMBEDDING.get('api', 'ollama')
DEFAULT_MODEL = 'text-embedding-3-small' if API == 'openai' else 'qwen3-embedding:0.6b'
MODEL = EMBEDDING.get('model', DEFAULT_MODEL) if EMBEDDING.get('endpoint') else None
DIMS = EMBEDDING.get('dims', 512) if MODEL else None
SCHEMA = 3
QUERY_INSTRUCTION = EMBEDDING.get('query_prefix', '')
CHUNK_CHARS = 1200
BATCH = 16
RRF_K = 60
CANDIDATES = 60
TEXT_LIMIT = 2 * 1024 * 1024
PDF_LIMIT = 50 * 1024 * 1024

# Directory names never walked anywhere: VCS, caches, build output, dependencies.
PRUNE = {'.git', '.obsidian', '.trash', '.stversions', 'node_modules', 'target', '.venv', 'venv',
         '__pycache__', 'dist', 'build', 'vendor', '.direnv', 'result', '.cache', '.terraform',
         '.idea', '.vscode', '.mypy_cache', '.pytest_cache', '.tox', '.gradle', '.cargo'}
README = re.compile(r'(?i)^(readme(\.(md|txt|rst))?|claude\.md|agents\.md)$')


class Source:
    """One tree to index. `exclude` holds paths relative to root, pruned as a whole."""

    def __init__(self, name, root, extensions, exclude=(), max_depth=None, names=None):
        self.name, self.root = name, Path(root)
        self.extensions, self.exclude = set(extensions), {Path(p) for p in exclude}
        self.max_depth, self.names = max_depth, names

    def files(self):
        if not self.root.is_dir():
            return
        root = str(self.root)
        for directory, dirs, files in os.walk(root):
            rel = Path(os.path.relpath(directory, root))
            depth = 0 if str(rel) == '.' else len(rel.parts)
            dirs[:] = sorted(d for d in dirs if d not in PRUNE and not d.startswith('.')
                             and (rel / d if depth else Path(d)) not in self.exclude
                             and (self.max_depth is None or depth < self.max_depth))
            for name in sorted(files):
                path = Path(directory) / name
                if path.is_symlink() or (rel / name if depth else Path(name)) in self.exclude:
                    continue
                if self.names is not None:
                    if self.names.match(name):
                        yield path
                elif path.suffix.lower().lstrip('.') in self.extensions:
                    yield path


def default_sources():
    vault, projects = vault_path(), projects_root()
    kinds = {'md', 'txt', 'pdf'}
    exclude = settings().get('search_excludes', {})
    project_excludes = set(exclude.get('projects', []))
    if vault.is_relative_to(projects):
        project_excludes.add(vault.relative_to(projects))
    out = [Source('vault', vault, {'md'}, exclude=exclude.get('vault', [])),
           Source('projects', projects, set(), max_depth=4, names=README, exclude=project_excludes)]
    for name, directory in settings().get('extra_search_roots', {}).items():
        if name in {'vault', 'projects'} or not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            raise ValueError(f'Invalid extra search source: {name}')
        out.append(Source(name, config_path(directory), kinds, exclude=exclude.get(name, [])))
    return out


# --- privacy -------------------------------------------------------------------

SECRET_NAME = re.compile(
    r'(?i)(secret|passw|credential|api[-_ ]?key|private[-_ ]?key|sops|token|--|'
    r'(^|\s)\.env$|^\.?env$|^keys?$)')
IBAN = re.compile(r'\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,32}\b')
CARD = re.compile(r'(?<![\d.])\d(?:[ -]?\d){12,18}(?![\d.])')


def _iban_valid(compact):
    moved = compact[4:] + compact[:4]
    try:
        return int(''.join(str(int(c, 36)) for c in moved)) % 97 == 1
    except ValueError:
        return False


def _luhn(digits):
    total = 0
    for i, d in enumerate(reversed(digits)):
        d = int(d)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def credential_options():
    options = []
    for key in ('credential_terms', 'credential_reference_patterns'):
        values = SEARCH.get(key, [])
        if not isinstance(values, list) or not all(isinstance(value, str) and value for value in values):
            raise ValueError(f'search.{key} must be an array of nonempty strings')
        options.append(tuple(values))
    return tuple(options)


def sensitive(text):
    """True when a chunk holds a credential value, an IBAN or a card number."""
    plain = re.sub(r'[*`#>~]', ' ', text)
    assignment, table_row = secrets.configurable_filters(*credential_options())
    if assignment.search(plain) or table_row.search(plain) or secrets.SEARCH_CLI_SECRET.search(plain):
        return True
    for match in IBAN.finditer(text):
        compact = match.group(0).replace(' ', '')
        if any(_iban_valid(compact[:n]) for n in range(min(len(compact), 34), 14, -1)):
            return True
    for match in CARD.finditer(text):
        digits = re.sub(r'\D', '', match.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return True
    return False


def drop_secret_tables(text):
    """Blank every table (a run of lines with '|') that mentions a secret word anywhere.

    Chunking splits long tables, so the header with "Password" and the rows with the
    values can land in different chunks; the decision is made for the whole table.
    Line numbers stay as they were. Returns (text, number of tables dropped).
    """
    _, table_row = secrets.configurable_filters(*credential_options())
    lines, dropped, start = text.split('\n'), 0, None
    for i in range(len(lines) + 1):
        in_table = i < len(lines) and '|' in lines[i]
        if in_table and start is None:
            start = i
        elif not in_table and start is not None:
            block = '\n'.join(lines[start:i])
            if table_row.search(re.sub(r'[*`#>~]', ' ', block)):
                lines[start:i] = [''] * (i - start)
                dropped += 1
            start = None
    return '\n'.join(lines), dropped


def secret_name(path):
    return bool(SECRET_NAME.search(path.stem)) or path.name.lower() in {'.env', 'id_rsa', 'id_ed25519'}


def hidden_key(path):
    """Rejected files are remembered only by a hash of their path."""
    return 'sha256:' + hashlib.sha256(str(path).encode('utf-8', 'surrogateescape')).hexdigest()


# --- text extraction and chunking ----------------------------------------------

FRONTMATTER = re.compile(r'\A---\n.*?\n---\n', re.S)
HEADING = re.compile(r'^(#{1,6})\s+(.+?)\s*#*\s*$')


def extract(path):
    """Text of a file, or None when it cannot or must not be read."""
    suffix = path.suffix.lower()
    size = path.stat().st_size
    if suffix == '.pdf':
        if size > PDF_LIMIT or not shutil.which('pdftotext'):
            return None
        try:
            result = subprocess.run(['pdftotext', '-q', '-enc', 'UTF-8', str(path), '-'],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout.decode('utf-8', 'replace') if result.returncode == 0 else None
    if size > TEXT_LIMIT:
        return None
    data = path.read_bytes()
    if b'\0' in data[:4096]:
        return None
    return data.decode('utf-8', 'replace')


def _pack(paragraphs, limit=CHUNK_CHARS):
    """Greedy paragraph packing; a paragraph over the limit is cut at whitespace."""
    out, current, start = [], [], None
    for line_no, text in paragraphs:
        while len(text) > limit:
            cut = text.rfind(' ', 0, limit)
            cut = cut if cut > limit // 2 else limit
            if current:
                out.append((start, '\n\n'.join(current)))
                current, start = [], None
            out.append((line_no, text[:cut].strip()))
            text = text[cut:].strip()
        if current and sum(len(p) + 2 for p in current) + len(text) > limit:
            out.append((start, '\n\n'.join(current)))
            current, start = [], None
        if text:
            if start is None:
                start = line_no
            current.append(text)
    if current:
        out.append((start, '\n\n'.join(current)))
    return out


def chunk(text, kind='md'):
    """[(heading, start_line, text)] for markdown (heading path) or plain/PDF (page)."""
    offset = 0
    if kind == 'md':
        match = FRONTMATTER.match(text)
        if match:
            offset = match.group(0).count('\n')
            text = text[match.end():]
    sections, path, para, para_line, in_code = [], [], [], None, False
    current = {'heading': '', 'paras': []}

    def flush_para():
        nonlocal para, para_line
        if para:
            current['paras'].append((para_line, '\n'.join(para).strip()))
        para, para_line = [], None

    if kind == 'pdf':
        out = []
        for page, body in enumerate(text.split('\f'), start=1):
            paras = [(page, p.strip()) for p in re.split(r'\n\s*\n', body) if p.strip()]
            out += [(f'Page {page}', page, b) for _, b in _pack(paras) if len(b) >= 20]
        return out
    for number, line in enumerate(text.split('\n'), start=1 + offset):
        if kind == 'md' and line.lstrip().startswith(('```', '~~~')):
            in_code = not in_code
        heading = HEADING.match(line) if kind == 'md' and not in_code else None
        if heading:
            flush_para()
            sections.append(current)
            level = len(heading.group(1))
            path = path[:level - 1] + [heading.group(2)]
            current = {'heading': ' > '.join(path), 'paras': []}
            continue
        if line.strip():
            if para_line is None:
                para_line = number
            para.append(line.rstrip())
        elif not in_code:
            flush_para()
    flush_para()
    sections.append(current)
    out = []
    for section in sections:
        for line_no, body in _pack([p for p in section['paras'] if p[1]]):
            if len(body) >= 20 or section['heading']:
                out.append((section['heading'], line_no or 1, body))
    return out


class BusyWatch:
    """Recheck a configured command during index work without spawning per file."""

    def __init__(self, command, log=None):
        self.command = command
        self.log = log or (lambda line: print(line, file=sys.stderr))
        self.checked = float('-inf')
        self.active = False

    def __call__(self):
        if self.command == []:
            return False
        if time.monotonic() - self.checked >= 0.25:
            try:
                self.active = is_busy(self.command)
            except ValueError as error:
                self.log(f'Ignoring search busy hook for this run: {error}')
                self.command = []
                self.active = False
            self.checked = time.monotonic()
        return self.active


def lower_priority(idle_io=False):
    with contextlib.suppress(OSError):
        os.nice(19 - os.nice(0))
    if idle_io and sys.platform == 'linux':
        try:
            subprocess.run(['ionice', '-c', '3', '-p', str(os.getpid())], check=True,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            print('Could not set idle I/O priority with ionice.', file=sys.stderr)


class Embedder:
    """Small Ollama or OpenAI-compatible client with optional bearer auth."""

    def __init__(self, endpoint, model, dims, api='ollama', key_env=None, timeout=15,
                 unload_after_index=False):
        if api not in {'ollama', 'openai'} or not model or type(dims) is not int or dims < 1:
            raise ValueError('Embedding requires api=ollama or openai, a model and positive dims')
        route = '/api/embed' if api == 'ollama' else '/embeddings'
        self.url = endpoint.rstrip('/')
        if not self.url.endswith(route):
            self.url += route
        if urllib.parse.urlsplit(self.url).scheme not in {'http', 'https'}:
            raise ValueError('The embedding endpoint must use HTTP or HTTPS')
        self.model, self.dims, self.api, self.timeout = model, dims, api, timeout
        self.key = os.environ.get(key_env) if key_env else None
        self.unload_after_index = unload_after_index
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def busy(self):
        if self.api != 'ollama':
            return False
        url = self.url.removesuffix('/api/embed') + '/api/ps'
        request = urllib.request.Request(url)
        if self.key:
            request.add_unredirected_header('Authorization', 'Bearer ' + self.key)
        try:
            with self.opener.open(request, timeout=3) as response:
                models = json.loads(response.read()).get('models', [])
            return any(row.get('name') != self.model and row.get('model') != self.model for row in models)
        except (OSError, ValueError, AttributeError, TypeError):
            return False

    def _post(self, payload, timeout):
        request = urllib.request.Request(self.url, data=json.dumps(payload).encode(),
                                         headers={'Content-Type': 'application/json'})
        if self.key:
            request.add_unredirected_header('Authorization', 'Bearer ' + self.key)
        with self.opener.open(request, timeout=timeout) as response:
            return json.loads(response.read())

    def unload(self):
        if self.api == 'ollama' and self.unload_after_index:
            with contextlib.suppress(OSError, ValueError):
                self._post({'model': self.model, 'input': [], 'keep_alive': 0}, timeout=15)

    def embed(self, texts, keep_alive='30s'):
        payload = {'model': self.model, 'input': list(texts), 'dimensions': self.dims}
        if self.api == 'ollama':
            payload.update(truncate=True, keep_alive=keep_alive)
        data = self._post(payload, self.timeout)
        try:
            if self.api == 'ollama':
                vectors = data['embeddings']
            else:
                items = sorted(data['data'], key=lambda row: row['index'])
                if [row['index'] for row in items] != list(range(len(texts))):
                    raise ValueError('Unexpected embedding indices')
                vectors = [row['embedding'] for row in items]
            if len(vectors) != len(texts) or any(
                    len(v) != self.dims or not all(type(x) in (float, int) and math.isfinite(x) for x in v)
                    for v in vectors):
                raise ValueError('Unexpected embedding dimensions or values')
            return [normalize(v) for v in vectors]
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise RuntimeError(f'Invalid embedding response: {error}') from error


def configured_embedder(timeout=15):
    if not EMBEDDING.get('endpoint'):
        return None
    return Embedder(EMBEDDING['endpoint'], MODEL, DIMS, API, EMBEDDING.get('key_env'), timeout,
                    unload_after_index=EMBEDDING.get('unload_after_index', False))


def _is_timeout(error):
    return isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError)


def normalize(vector):
    norm = sum(x * x for x in vector) ** 0.5 or 1.0
    return [x / norm for x in vector]


def pack_vec(vector):
    return array.array('f', vector).tobytes()


def unpack_vec(blob):
    values = array.array('f')
    values.frombytes(blob)
    return values


# --- database ------------------------------------------------------------------

FTS_TABLE = ("CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
             "title, heading, body, tokenize='unicode61 remove_diacritics 2')")


class ImmutableIndex(sqlite3.Connection):
    """An index opened without locks (read-only sandbox). search() compares the files'
    size and mtime before and after the query: a change means an index run or checkpoint
    raced it, and the result is refused instead of silently mixing two states."""
    watched = ()

    def stamp(self):
        out = []
        for path in self.watched:
            try:
                info = os.stat(path)
                out.append((info.st_size, info.st_mtime_ns))
            except FileNotFoundError:
                out.append(None)
        return out

    def embedding_signature(self):
        # A separate short read keeps pages from before embedding out of the
        # connection that will rank the results.
        with contextlib.closing(connect_readonly(self.watched[0].parent, immutable=True)) as db:
            return meta(db, 'signature')


def connect_readonly(state=None, *, immutable=False, create=False):
    """No state writes when immutable is set, even SQLite shared-memory setup."""
    path = Path(state or STATE) / 'index.sqlite'
    if not path.is_file():
        # A first saved query may initialize the index. Status and --no-save
        # use the same empty schema without creating any files or sidecars.
        if create:
            return connect(state)
        db = sqlite3.connect(':memory:')
        initialize_schema(db)
        return db
    uri = path.resolve().as_uri() + '?mode=ro'
    if not immutable:
        return sqlite3.connect(uri, uri=True)
    db = sqlite3.connect(uri + '&immutable=1', uri=True, factory=ImmutableIndex)
    db.watched = (path, Path(f'{path}-wal'))
    return db


def connect(state=None):
    state = Path(state or STATE)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)
    path = state / 'index.sqlite'
    db = sqlite3.connect(path)
    os.chmod(path, 0o600)
    db.execute('PRAGMA journal_mode=WAL')
    initialize_schema(db)
    for wal in ('index.sqlite-wal', 'index.sqlite-shm'):
        with contextlib.suppress(OSError):
            os.chmod(state / wal, 0o600)
    return db


def initialize_schema(db):
    db.execute('PRAGMA foreign_keys=ON')
    # Dropped rows (a file that turned out to hold a secret) must not linger in free pages.
    db.execute('PRAGMA secure_delete=ON')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
            title TEXT NOT NULL, mtime_ns INTEGER, size INTEGER, sha TEXT,
            status TEXT NOT NULL, indexed_at REAL);
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            ord INTEGER NOT NULL, heading TEXT NOT NULL, line INTEGER NOT NULL,
            body TEXT NOT NULL, sha TEXT NOT NULL, vec BLOB);
        CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id);
        CREATE INDEX IF NOT EXISTS chunks_sha ON chunks(sha);
    ''' + FTS_TABLE + ';')
    enable_fts_secure_delete(db)
    db.commit()


def enable_fts_secure_delete(db):
    # FTS5 secure deletion is available since SQLite 3.42. Older builds compact
    # changed indexes after ingest below instead of failing at startup.
    if sqlite3.sqlite_version_info >= (3, 42, 0):
        db.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES('secure-delete', 1)")


def meta(db, key, default=None):
    row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return row[0] if row else default


def set_meta(db, key, value):
    db.execute('INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)', (key, str(value)))


def _drop_chunks(db, file_id):
    db.execute('DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE file_id=?)', (file_id,))
    db.execute('DELETE FROM chunks WHERE file_id=?', (file_id,))


def _sha(data):
    return hashlib.sha256(data.encode('utf-8', 'replace')).hexdigest()


# --- indexing ------------------------------------------------------------------

def index_signature():
    signature = [SCHEMA, CHUNK_CHARS, API, EMBEDDING.get('endpoint'), MODEL, DIMS]
    credential_rules = credential_options()
    if any(credential_rules):
        secrets.configurable_filters(*credential_rules)  # validate before changing the index
        signature.append(credential_rules)
    return json.dumps(signature)


def index(db, sources, embedder=None, full=False, log=print, should_stop=None, force=False):
    """Incremental index. Returns stats; the embedder is only called for new chunks.

    should_stop is checked before every file and every embedding batch;
    a stopped walk keeps what it did and leaves removals for a complete run.
    """
    should_stop = should_stop or (lambda: False)
    signature = index_signature()
    if meta(db, 'signature') != signature:
        full = True
    pdf_available = shutil.which('pdftotext') is not None
    stats = dict(files=0, changed=0, removed=0, skipped_secret=0, chunks_new=0,
                 chunks_dropped=0, embedded=0, reused=0, errors=0, stopped=False, pdfs_deferred=0)
    started = time.monotonic()
    if full:
        if not pdf_available and db.execute(
                "SELECT 1 FROM files WHERE lower(path) GLOB '*.pdf' "
                "AND EXISTS (SELECT 1 FROM chunks WHERE file_id=files.id) LIMIT 1").fetchone():
            raise ValueError('pdftotext is unavailable; rebuild deferred to keep existing PDF chunks')
        # A fresh FTS table: no old segments survive into the rebuilt file (VACUUM at the end).
        db.execute('DROP TABLE IF EXISTS chunks_fts')
        db.execute(FTS_TABLE)
        enable_fts_secure_delete(db)
        db.execute('DELETE FROM chunks')
        db.execute('DELETE FROM files')
        set_meta(db, 'signature', signature)
        db.commit()
    seen = set()
    for source in sources:
        for path in source.files():
            if should_stop():
                stats['stopped'] = True
                log('Indexing stopped and can resume on the next run.')
                db.commit()
                stats['seconds'] = round(time.monotonic() - started, 2)
                return stats
            key, hidden = str(path), hidden_key(path)
            if key in seen:
                continue
            seen.update((key, hidden))
            stats['files'] += 1
            try:
                st = path.stat()
            except OSError:
                continue
            row = db.execute('SELECT id, mtime_ns, size, sha, status, source FROM files WHERE path IN (?, ?)',
                             (key, hidden)).fetchone()
            if row and row[5] != source.name:
                db.execute('UPDATE files SET source=? WHERE id=?', (source.name, row[0]))
            if not pdf_available and path.suffix.lower() == '.pdf':
                if not stats['pdfs_deferred']:
                    log('pdftotext is unavailable; PDF updates are deferred and existing chunks are kept.')
                stats['pdfs_deferred'] += 1
                continue
            # Skipped files are rechecked every run because filter rules can change.
            if row and row[1] == st.st_mtime_ns and row[2] == st.st_size and row[4] == 'ok':
                continue
            _index_file(db, source, path, st, row, stats)
    # Files gone from disk or now excluded.
    for file_id, key in db.execute('SELECT id, path FROM files').fetchall():
        if key not in seen:
            _drop_chunks(db, file_id)
            db.execute('DELETE FROM files WHERE id=?', (file_id,))
            stats['removed'] += 1
    db.commit()
    missing = db.execute('SELECT COUNT(*) FROM chunks WHERE vec IS NULL').fetchone()[0]
    if missing and embedder is not None:
        _embed_missing(db, embedder, stats, log, should_stop, force)
    stats['missing_vectors'] = db.execute('SELECT COUNT(*) FROM chunks WHERE vec IS NULL').fetchone()[0]
    stats['seconds'] = round(time.monotonic() - started, 2)
    if stats['changed'] or stats['removed'] or stats['embedded'] or full:
        set_meta(db, 'updated', time.time())
    set_meta(db, 'checked', time.time())
    db.commit()
    if full or (sqlite3.sqlite_version_info < (3, 42, 0)
                and (stats['changed'] or stats['removed'])):
        db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
        db.commit()
        db.execute('VACUUM')
    # Always leave an empty WAL: sandboxed agents read the index as immutable, which ignores
    # the WAL, so committed rows must be in the main file between runs.
    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return stats


def _index_file(db, source, path, st, row, stats):
    status, text = 'ok', None
    if secret_name(path):
        status = 'secret'
    else:
        try:
            text = extract(path)
        except OSError:
            text, status = None, 'error'
        if text is None and status == 'ok':
            status = 'unreadable'
        elif text is not None and secrets.CREDENTIAL_MARKER.search(text):
            status, text = 'secret', None
    digest = _sha(text) if text is not None else None
    stored, title = (str(path), path.stem) if status == 'ok' else (hidden_key(path), '')
    if row and ((digest is not None and row[3] == digest and row[4] == 'ok')
                or (status != 'ok' and row[4] == status)):
        db.execute('UPDATE files SET mtime_ns=?, size=? WHERE id=?', (st.st_mtime_ns, st.st_size, row[0]))
        return
    stats['changed'] += 1
    if status == 'secret':
        stats['skipped_secret'] += 1
    elif status != 'ok':
        stats['errors'] += 1
    # Vectors of unchanged chunks survive an edit elsewhere in the file.
    old = {}
    if row:
        old = {sha: vec for sha, vec in db.execute(
            'SELECT sha, vec FROM chunks WHERE file_id=? AND vec IS NOT NULL', (row[0],))}
        _drop_chunks(db, row[0])
        db.execute('UPDATE files SET path=?, title=?, mtime_ns=?, size=?, sha=?, status=?, indexed_at=? '
                   'WHERE id=?',
                   (stored, title, st.st_mtime_ns, st.st_size, digest, status, time.time(), row[0]))
        file_id = row[0]
    else:
        file_id = db.execute(
            'INSERT INTO files(path, source, title, mtime_ns, size, sha, status, indexed_at) '
            'VALUES(?,?,?,?,?,?,?,?)',
            (stored, source.name, title, st.st_mtime_ns, st.st_size, digest, status, time.time())).lastrowid
    if text is None:
        return
    kind = 'pdf' if path.suffix.lower() == '.pdf' else 'md' if path.suffix.lower() == '.md' else 'txt'
    text, tables = drop_secret_tables(text)
    stats['tables_dropped'] = stats.get('tables_dropped', 0) + tables
    for ordinal, (heading, line, body) in enumerate(chunk(text, kind)):
        if sensitive(f'{heading}\n{body}'):
            stats['chunks_dropped'] += 1
            continue
        sha = _sha(f'{title}\n{heading}\n{body}')
        vec = old.get(sha)
        if vec is None:
            vec = db.execute('SELECT vec FROM chunks WHERE sha=? AND vec IS NOT NULL LIMIT 1', (sha,)).fetchone()
            vec = vec[0] if vec else None
        if vec is not None:
            stats['reused'] += 1
        chunk_id = db.execute('INSERT INTO chunks(file_id, ord, heading, line, body, sha, vec) '
                              'VALUES(?,?,?,?,?,?,?)',
                              (file_id, ordinal, heading, line, body, sha, vec)).lastrowid
        db.execute('INSERT INTO chunks_fts(rowid, title, heading, body) VALUES(?,?,?,?)',
                   (chunk_id, title, heading, body))
        stats['chunks_new'] += 1


def _embed_missing(db, embedder, stats, log, should_stop, force=False):
    busy = getattr(embedder, 'busy', None)
    if not force and busy and busy():
        stats['busy'] = True
        log('Ollama has another model loaded; embeddings wait for the next run.')
        return
    rows = db.execute('SELECT c.id, f.title, c.heading, c.body FROM chunks c JOIN files f ON f.id=c.file_id '
                      'WHERE c.vec IS NULL ORDER BY c.id').fetchall()
    try:
        for start in range(0, len(rows), BATCH):
            if should_stop():
                stats['stopped'] = True
                log('Embedding stopped and can resume on the next run.')
                break
            if start and not force and busy and busy():
                stats['busy'] = True
                log('Another model was loaded meanwhile; embeddings wait for the next run.')
                break
            batch = rows[start:start + BATCH]
            try:
                vectors = embedder.embed([f'{t}\n{h}\n{b}' if h else f'{t}\n{b}' for _, t, h, b in batch])
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as error:
                log(f'Embeddings unavailable ({type(error).__name__}); lexical search still works.')
                stats['embed_error'] = True
                break
            db.executemany('UPDATE chunks SET vec=? WHERE id=?',
                           [(pack_vec(v), row[0]) for v, row in zip(vectors, batch)])
            db.commit()
            stats['embedded'] += len(batch)
    finally:
        unload = getattr(embedder, 'unload', None)
        if unload:
            unload()


# --- query ---------------------------------------------------------------------

WORD = re.compile(r'\w+', re.U)


@lru_cache(maxsize=8)
def _compile_prefix_rules(items):
    if any(type(trim) is not int or trim < 1 for _, trim in items):
        raise ValueError('search.prefix_rules values must be positive integers')
    try:
        return [(re.compile(pattern, re.I), trim) for pattern, trim in items]
    except re.error as error:
        raise ValueError(f'Invalid search.prefix_rules: {error}') from error


def fts_query(text):
    """OR of safely quoted, case-insensitive prefix terms."""
    setting = SEARCH.get('prefix_rules', {})
    if not isinstance(setting, dict) or any(type(trim) is not int for trim in setting.values()):
        raise ValueError('search.prefix_rules must map patterns to integer suffix lengths')
    rules = _compile_prefix_rules(tuple(setting.items()))
    terms = []
    for word in WORD.findall(text.lower()):
        if len(word) < 2:
            continue
        for pattern, trim in rules:
            if len(word) - trim >= 2 and pattern.search(word):
                word = word[:-trim]
                break
        terms.append('"' + word.replace('"', '') + '"*')
    return ' OR '.join(dict.fromkeys(terms))


def _clean(text, limit=220):
    text = re.sub(r'\s+', ' ', text).strip()
    return text if len(text) <= limit else text[:limit - 3].rstrip() + '...'


def _embed_query(text, embedder, lexical_only, lexical_reason='keyword-only mode'):
    """(vector or None, reason). A failed semantic probe falls back to keyword ranking."""
    if lexical_only:
        return None, lexical_reason
    if embedder is None:
        return None, 'no embedder'
    busy = getattr(embedder, 'busy', None)
    if busy and busy():
        return None, 'embeddings busy'
    try:
        return array.array('f', embedder.embed([QUERY_INSTRUCTION + text], keep_alive='60s')[0]), None
    except (OSError, urllib.error.URLError, RuntimeError, ValueError) as error:
        return None, 'embeddings busy' if _is_timeout(error) else 'embeddings unavailable'


def search(db, text, embedder=None, limit=10, lexical_only=False, sources=None,
           *, lexical_reason='keyword-only mode'):
    """Hybrid query. Returns the JSON contract (see fleet-search --help).
    sources: optional set of source names (vault, projects, or a configured extra source) to keep."""
    immutable = isinstance(db, ImmutableIndex)
    signature = None
    if not lexical_only and embedder is not None:
        signature = index_signature()
        indexed = db.embedding_signature() if immutable else meta(db, 'signature')
    if signature is not None and indexed != signature:
        qvec, reason = None, 'embedding configuration changed; run fleet-search index'
    else:
        qvec, reason = _embed_query(text, embedder, lexical_only, lexical_reason)
    # Embedding can wait on a remote service. Do not start the immutable read
    # window or load any pages into its cache until that wait is over.
    before = db.stamp() if immutable else None
    # One read transaction: a concurrent index run cannot mix old rows with new ones.
    db.execute('BEGIN')
    try:
        if immutable and signature is not None and meta(db, 'signature') != signature:
            qvec, reason = None, 'embedding configuration changed; run fleet-search index'
        result = _search_read(db, text, qvec, reason, limit, sources)
    finally:
        db.rollback()
    if before is not None and db.stamp() != before:
        raise sqlite3.DatabaseError('index changed during the query')
    return result


def _search_read(db, text, qvec, reason, limit, sources=None):
    lexical = []
    query = fts_query(text)
    # The source filter applies before the candidate cap in both rankings, so matches from
    # a large source cannot push the wanted source out of the candidates.
    names = sorted(sources) if sources else []
    only = (f"chunk_source.source IN ({','.join('?' * len(names))})" if names else '1')
    if query:
        lexical = db.execute(
            "SELECT chunks_fts.rowid, snippet(chunks_fts, 2, '[', ']', '…', 24) FROM chunks_fts "
            'JOIN chunks c ON c.id=chunks_fts.rowid JOIN files chunk_source ON chunk_source.id=c.file_id '
            f'WHERE chunks_fts MATCH ? AND {only} ORDER BY bm25(chunks_fts, 3.0, 2.0, 1.0) LIMIT ?',
            (query, *names, CANDIDATES)).fetchall()
    snippets = {rowid: snip for rowid, snip in lexical}
    lexical_rank = {rowid: rank for rank, (rowid, _) in enumerate(lexical, 1)}
    semantic_rank, cosine = {}, {}
    if qvec is not None:
        scored = []
        mul = operator.mul
        for chunk_id, blob in db.execute(
                'SELECT c.id, c.vec FROM chunks c JOIN files chunk_source ON chunk_source.id=c.file_id '
                f'WHERE c.vec IS NOT NULL AND {only}', names):
            vector = unpack_vec(blob)
            if len(vector) == len(qvec):
                scored.append((sum(map(mul, qvec, vector)), chunk_id))
        scored.sort(reverse=True)
        for rank, (score, chunk_id) in enumerate(scored[:CANDIDATES], 1):
            semantic_rank[chunk_id], cosine[chunk_id] = rank, score
    fused = {}
    for ranks in (lexical_rank, semantic_rank):
        for chunk_id, rank in ranks.items():
            fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    best = 2.0 / (RRF_K + 1) if semantic_rank and lexical_rank else 1.0 / (RRF_K + 1)
    results, files = [], set()
    for chunk_id, score in sorted(fused.items(), key=lambda item: -item[1]):
        row = db.execute('SELECT f.id, f.path, f.source, f.title, c.heading, c.line, c.body '
                         'FROM chunks c JOIN files f ON f.id=c.file_id WHERE c.id=?', (chunk_id,)).fetchone()
        if not row or row[0] in files:
            continue
        files.add(row[0])
        snippet = snippets.get(chunk_id)
        results.append({
            'rank': len(results) + 1, 'path': row[1], 'source': row[2], 'title': row[3],
            'heading': row[4], 'line': row[5],
            'snippet': _clean(snippet) if snippet else _clean(row[6]),
            'score': round(min(score / best, 1.0), 3),
            'lexical_rank': lexical_rank.get(chunk_id), 'semantic_rank': semantic_rank.get(chunk_id),
            'cosine': round(cosine[chunk_id], 4) if chunk_id in cosine else None,
        })
        if len(results) >= limit:
            break
    if qvec is not None and not semantic_rank:
        reason = 'no indexed vectors for these sources'
    return {'query': text, 'mode': 'hybrid' if semantic_rank else 'lexical', 'reason': reason,
            'results': results, 'index': status(db)}


def status(db, state=None):
    files = dict(db.execute('SELECT status, COUNT(*) FROM files GROUP BY status').fetchall())
    chunks, vectors = db.execute('SELECT COUNT(*), COUNT(vec) FROM chunks').fetchone()
    updated = meta(db, 'updated')
    result = {'files': sum(files.values()), 'by_status': files, 'chunks': chunks, 'vectors': vectors,
              'model': MODEL, 'dims': DIMS,
              'updated': float(updated) if updated else None}
    if state:
        result['bytes'] = sum(p.stat().st_size for p in Path(state).glob('index.sqlite*'))
    return result


@contextlib.contextmanager
def index_lock(state=None):
    state = Path(state or STATE)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state / 'index.lock', 'w') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
