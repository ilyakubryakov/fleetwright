#!/usr/bin/env python3
"""Model-free gate and post-success commit for a small append-only JSONL feed."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile


def cursor(path):
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return 0
    if type(value) is not int or value < 0:
        raise ValueError('cursor must be a nonnegative integer')
    return value


def read_batch(feed, start, limit):
    items, last = [], 0
    with feed.open() as handle:
        for line in handle:
            if not line.endswith('\n'):
                break  # Ignore an incomplete appending write.
            item = json.loads(line)
            if not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] <= last:
                raise ValueError('feed IDs must be positive and strictly increasing')
            last = item['id']
            if last > start:
                items.append(item)
                if len(items) >= limit:
                    break
    return {'from': start, 'through': items[-1]['id'] if items else start, 'items': items}


def commit(path, feed, batch):
    if (not isinstance(batch, dict) or type(batch.get('from')) is not int
            or not isinstance(batch.get('items'), list) or not batch['items']):
        raise ValueError('expected a nonempty gate batch on stdin')
    lock = path.with_name(path.name + '.lock')
    with lock.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        start = cursor(path)
        if batch['from'] != start or batch != read_batch(feed, start, len(batch['items'])):
            raise ValueError('batch is stale or no longer matches feed')
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.cursor-')
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(batch['through'], stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['gate', 'commit'])
    parser.add_argument('feed', type=Path)
    parser.add_argument('cursor', type=Path)
    parser.add_argument('--limit', type=int, default=20)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error('--limit must be positive')
    try:
        if args.action == 'commit':
            commit(args.cursor, args.feed, json.load(sys.stdin))
            return 0
        batch = read_batch(args.feed, cursor(args.cursor), args.limit)
        if not batch['items']:
            return 1
        print(json.dumps(batch))
        return 0
    except (OSError, ValueError) as error:
        print(f'gate: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
