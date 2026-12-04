"""Find Markdown sections and other configured documents on this machine."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys

from . import search as ss
from .files import write_json

LAST = ss.STATE / 'last.json'


def main():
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
    op = sub.add_parser('open', help='open a result from the last saved query')
    op.add_argument('number', type=int)
    if sys.argv[1:2] == ['query']:
        args = query.parse_intermixed_args(sys.argv[2:])
        args.command = 'query'
    else:
        args = parser.parse_args()
    if args.command == 'index':
        ss.lower_priority()
        with ss.index_lock() as locked:
            if not locked:
                print('Another index run is in progress.')
                return 0
            with closing(ss.connect()) as db:
                stats = ss.index(db, ss.default_sources(), ss.configured_embedder(120),
                                 full=args.full, force=args.force, log=lambda line: print(line, file=sys.stderr))
                stats.update(ss.status(db, ss.STATE))
                print(json.dumps(stats))
    elif args.command == 'query':
        sources = set(args.source.split(',')) if args.source is not None else None
        names = {source.name for source in ss.default_sources()}
        if sources is not None and (not sources or sources - names):
            parser.error('--source must use configured names: ' + ', '.join(sorted(names)))
        if args.n < 1:
            parser.error('-n must be positive')
        try:
            with closing(ss.connect_readonly(immutable=args.no_save)) as db:
                result = ss.search(db, ' '.join(args.text), ss.configured_embedder(), args.n, sources=sources)
        except ss.sqlite3.DatabaseError as error:
            raise ValueError(f'could not read search index ({error}); retry after indexing finishes') from error
        if not args.no_save:
            write_json(LAST, [item['path'] for item in result['results']], mode=0o600)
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
    elif args.command == 'open':
        try:
            paths = json.loads(LAST.read_text())
            if not 1 <= args.number <= len(paths):
                raise IndexError
            target = Path(paths[args.number - 1]).resolve()
        except (OSError, ValueError, IndexError, TypeError):
            raise ValueError('No such result; run a saved query first.') from None
        opener = 'open' if sys.platform == 'darwin' else 'xdg-open'
        return subprocess.run([opener, str(target)], stdin=subprocess.DEVNULL).returncode
    else:
        with closing(ss.connect_readonly(immutable=True)) as db:
            result = ss.status(db, ss.STATE)
        if args.json:
            print(json.dumps(result))
        else:
            print(f"{result['files']} files, {result['chunks']} chunks, {result['vectors']} vectors, "
                  f"{result['bytes'] / 1e6:.1f} MB, model {result['model'] or 'none'}")
    return 0
