"""Find Markdown sections and other configured documents on this machine."""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

from . import code_graph, context_pack
from . import search as ss
from .decisions import archive
from .files import write_json
from .hooks import command_argv

LAST = ss.STATE / 'last.json'
ROW_MARK = '\u2063'


def busy_reason():
    reason = ss.SEARCH.get('busy_reason', 'busy mode')
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('search.busy_reason must be a nonempty string')
    return reason


def run_query(text, limit, *, save=True, sources=None):
    busy = ss.BusyWatch(ss.SEARCH.get('busy_command', []))()
    timeout = ss.EMBEDDING.get('query_timeout_saved_seconds', 15) if save else 15
    if type(timeout) not in (int, float) or not 0 < timeout < float('inf'):
        raise ValueError('embedding.query_timeout_saved_seconds must be finite and positive')
    try:
        with closing(ss.connect_readonly(immutable=not save, create=save)) as db:
            result = ss.search(db, text, None if busy else ss.configured_embedder(timeout), limit,
                               lexical_only=busy, sources=sources,
                               lexical_reason=busy_reason() if busy else 'keyword-only mode')
    except ss.sqlite3.DatabaseError as error:
        raise ValueError(f'could not read search index ({error}); retry after indexing finishes') from error
    if save:
        write_json(LAST, [item['path'] for item in result['results']], mode=0o600)
    return result


def open_path(path, *, detached=False):
    custom = command_argv(ss.SEARCH.get('open_command', []), 'search.open_command')
    origin = Path(path)
    command = [*custom, str(origin.absolute())] if custom else [
        'open' if sys.platform == 'darwin' else 'xdg-open', str(origin.resolve())]
    if detached or custom:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return 0
    return subprocess.run(command, stdin=subprocess.DEVNULL).returncode


def _rofi_text(value):
    return value.translate(str.maketrans({'\0': ' ', '\x1f': ' ', '\n': ' ', '\r': ' '}))


def rofi(text):
    """Script-mode protocol: Enter on typed text searches, a selected row opens."""
    retv = os.environ.get('ROFI_RETV', '0')
    info = os.environ.get('ROFI_INFO', '')
    print('\0prompt\x1fSearch')
    if retv == '1' and info:
        return open_path(info, detached=True)
    if retv != '2' or not text.strip():
        print('\0message\x1fType a question or words, then Enter. Notes, documents, project READMEs.')
        return 0
    text = text.strip()
    result = run_query(text, 15)
    reason = f" ({_rofi_text(result['reason'])}: keywords only)" if result['reason'] else ''
    shown = _rofi_text(text)
    print(f'\0message\x1fResults for “{shown}”{reason}   Up/Down + Enter: open   type to search again')
    rows = 0
    for item in result['results']:
        path = item['path']
        if _rofi_text(path) != path:
            continue
        label = item['title'] + (f" › {item['heading']}" if item['heading'] else '')
        display = _rofi_text(f"{label}   · {item['snippet'][:120]}")
        # A nonprinting filter mark keeps typed text from matching a result label.
        print(f'{ROW_MARK}\0display\x1f{display}\x1finfo\x1f{path}\x1ficon\x1ftext-x-generic')
        rows += 1
    if not rows:
        # Rofi closes the mode if the script returns no rows.
        print(f'{ROW_MARK}\0display\x1fNo results for “{shown}”. Type other words and press Enter.'
              '\x1fnonselectable\x1ftrue\x1ficon\x1fdialog-information')
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    index = sub.add_parser('index', help='update the local index')
    index.add_argument('--full', action='store_true')
    index.add_argument('--force', action='store_true')
    sub.add_parser('query', help='rank matching sections')
    query = argparse.ArgumentParser(prog=f'{parser.prog} query', description='Rank matching sections.')
    query.add_argument('text', nargs='+')
    query.add_argument('--json', action='store_true')
    query.add_argument('--no-save', action='store_true', help='no writes, including SQLite sidecars')
    query.add_argument('--source', help='comma-separated source names')
    query.add_argument('-n', type=int, default=10)
    status = sub.add_parser('status')
    status.add_argument('--json', action='store_true')
    decisions = sub.add_parser('decisions', help='browse effective and superseded decisions in the indexed vault')
    decisions.add_argument('--at', type=date.fromisoformat, default=date.today(), metavar='YYYY-MM-DD')
    decisions.add_argument('--scope')
    decisions.add_argument('--history', action='store_true')
    decisions.add_argument('--vault', type=Path, help='vault root when reading a companion search index')
    decisions.add_argument('--index-dir', type=Path, help='read index.sqlite from another local index directory')
    decisions.add_argument('--json', action='store_true')
    sub.add_parser('context', help='assemble provider-admitted excerpts from a local index')
    context = argparse.ArgumentParser(prog=f'{parser.prog} context', description='Assemble source-linked context.')
    context.add_argument('text', nargs='*', help='search terms, or omit to browse effective decisions')
    context.add_argument('--provider', choices=context_pack.DESTINATIONS, required=True)
    context.add_argument('--at', type=date.fromisoformat, default=date.today(), metavar='YYYY-MM-DD')
    context.add_argument('--scope', help='select decisions in this scope')
    context.add_argument('--source', help='comma-separated source names')
    context.add_argument('--index-dir', type=Path, help='read a companion index under the current source configuration')
    context.add_argument('-n', type=int, default=8, help='maximum excerpt count')
    context.add_argument('--max-bytes', type=int, default=context_pack.DEFAULT_BYTES, help='maximum UTF-8 output size')
    context.add_argument('--json', action='store_true')
    context.add_argument('--code-repo', type=Path, help='include code from this Git checkout')
    context.add_argument('--code-revision', help='use this full commit SHA instead of requiring a clean current checkout')
    context.add_argument('--code-only', action='store_true', help='omit document and decision results')
    context.add_argument('--code-mode', choices=('graph', 'lexical'), default='graph',
                         help='query the code graph or use Git keyword search for comparison')
    graph = sub.add_parser('graph', help='build a local Python code graph')
    graph_sub = graph.add_subparsers(dest='graph_command', required=True)
    graph_index = graph_sub.add_parser('index', help='index ordinary Python files from an immutable Git commit')
    graph_index.add_argument('--repo', type=Path, default=Path.cwd())
    graph_index.add_argument('--revision', help='full Git commit SHA (default: HEAD)')
    op = sub.add_parser('open', help='open a result from the last saved query')
    op.add_argument('number', type=int)
    rofi_parser = sub.add_parser('rofi', help='use local search as a rofi script mode')
    rofi_parser.add_argument('text', nargs='?', default='')
    if argv[:1] == ['query']:
        args = query.parse_intermixed_args(argv[1:])
        args.command = 'query'
    elif argv[:1] == ['context']:
        args = context.parse_intermixed_args(argv[1:])
        args.command = 'context'
    elif argv[:1] == ['rofi'] and os.environ.get('ROFI_RETV') in ('1', '2'):
        # Rofi sends raw input as one positional argument, which may start with a dash.
        return rofi(argv[1] if len(argv) > 1 else '')
    else:
        args = parser.parse_args(argv)
    if args.command == 'index':
        should_stop = ss.BusyWatch(ss.SEARCH.get('busy_command', []))
        if should_stop():
            print(f'{busy_reason().capitalize()} is on; indexing skipped.')
            return 0
        ss.lower_priority(ss.SEARCH.get('idle_io', False))
        with ss.index_lock() as locked:
            if not locked:
                print('Another index run is in progress.')
                return 0
            with closing(ss.connect()) as db:
                stats = ss.index(db, ss.default_sources(), ss.configured_embedder(120),
                                 full=args.full, force=args.force, should_stop=should_stop,
                                 log=lambda line: print(line, file=sys.stderr))
                stats.update(ss.status(db, ss.STATE))
                print(json.dumps(stats))
    elif args.command == 'query':
        sources = set(args.source.split(',')) if args.source is not None else None
        names = {source.name for source in ss.default_sources()}
        if sources is not None and (not sources or sources - names):
            parser.error('--source must use configured names: ' + ', '.join(sorted(names)))
        if args.n < 1:
            parser.error('-n must be positive')
        result = run_query(' '.join(args.text), args.n, save=not args.no_save, sources=sources)
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            if result['reason']:
                print(f"(keyword search only: {result['reason']})")
            if not result['results']:
                print('No results.')
            for item in result['results']:
                path = Path(item['path'])
                where = '~/' + str(path.relative_to(Path.home())) if path.is_relative_to(Path.home()) else str(path)
                heading = f" > {item['heading']}" if item['heading'] else ''
                print(f"{item['rank']:>2}. {where}:{item['line']}{heading}  [{item['score']:.2f}]")
                print(f"    {item['snippet']}")
    elif args.command == 'context':
        sources = set(args.source.split(',')) if args.source is not None else None
        pack = context_pack.build(' '.join(args.text), args.provider, args.at.isoformat(), scope=args.scope,
                                  sources=sources, limit=args.n, max_bytes=args.max_bytes, structured=args.json,
                                  index_dir=args.index_dir, code_repo=args.code_repo, code_revision=args.code_revision,
                                  code_only=args.code_only, code_mode=args.code_mode)
        print(context_pack.render(pack, structured=args.json), end='')
    elif args.command == 'graph':
        try:
            stats = code_graph.build(args.repo, args.revision)
        except (sqlite3.DatabaseError, subprocess.SubprocessError) as error:
            raise ValueError('could not finish the local code graph index') from error
        print(json.dumps(stats))
    elif args.command == 'decisions':
        at = args.at.isoformat()
        results = archive(at, history=args.history, scope=args.scope, vault=args.vault, index_dir=args.index_dir)
        if args.json:
            print(json.dumps({'at': at, 'results': results}, ensure_ascii=False))
        else:
            for item in results:
                status = 'active' if item['active'] else item['status']
                print(f"{item['effective']}  {status:<10}  {item['title']}  {item['path']}")
    elif args.command == 'open':
        try:
            paths = json.loads(LAST.read_text())
            if not 1 <= args.number <= len(paths):
                raise IndexError
            target = paths[args.number - 1]
            if not isinstance(target, str):
                raise TypeError
        except (OSError, ValueError, IndexError, TypeError):
            raise ValueError('No such result; run a saved query first.') from None
        return open_path(target)
    elif args.command == 'rofi':
        return rofi(args.text)
    else:
        with closing(ss.connect_readonly(immutable=True)) as db:
            result = ss.status(db, ss.STATE)
        if args.json:
            print(json.dumps(result))
        else:
            print(f"{result['files']} files, {result['chunks']} chunks, {result['vectors']} vectors, "
                  f"{result['bytes'] / 1e6:.1f} MB, model {result['model'] or 'none'}")
    return 0
