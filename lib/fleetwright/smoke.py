"""Run smoke-marked scenarios manually or when a relevant CLI version changes."""
import argparse
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time

from . import evals
from .config import executable, path, settings, state_dir
from .files import read_json, write_json

STATE = state_dir() / 'smoke.json'
RETRY_BASE, RETRY_MAX = 3600, 12 * 3600


def versions(suites):
    found = {}
    for name in sorted({suite.get('agent', 'claude') for suite in suites}):
        try:
            done = subprocess.run([executable(name), '--version'], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=30, check=True)
            found[name] = (done.stdout or done.stderr).strip().splitlines()[0][:120]
        except (OSError, subprocess.SubprocessError, IndexError):
            found[name] = 'unknown'
    return found


def state():
    return read_json(STATE, {}, value_type=dict)


@contextmanager
def lock():
    STATE.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with STATE.with_suffix('.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def retry_wait(failures):
    return min(RETRY_BASE * 2 ** min(4, max(0, failures - 1)), RETRY_MAX)


def run(suites, current, previous):
    expected = {(suite['name'], scenario['id']) for suite in suites
                for scenario in suite.get('scenario', []) if scenario.get('smoke')}
    args = [sys.executable, str(evals.SELF), 'run', '--smoke', '--json', '--jobs', '4',
            *(suite['path'] for suite in suites)]
    started = time.time()
    try:
        done = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3600)
    except subprocess.TimeoutExpired:
        done = subprocess.CompletedProcess(args, 124, '', 'the smoke run timed out')
    results = []
    for line in done.stdout.split('\n'):
        if not line:
            continue
        try:
            row = json.loads(line)
            if isinstance(row, dict) and {'suite', 'id', 'passed', 'problems'} <= row.keys():
                results.append(row)
        except ValueError:
            continue
    infrastructure = results and all(any(
        problem.startswith(('agent run failed', 'the eval hook did not run', 'timed out',
                            'codex exited', 'codex turn failed', 'could not run'))
        for problem in row['problems']) for row in results)
    complete = (done.returncode in (0, 1) and len(results) == len(expected)
                and {(row['suite'], row['id']) for row in results} == expected
                and not infrastructure)
    for row in results:
        print(f"{'PASS' if row['passed'] else 'FAIL'} {row['suite']}/{row['id']}"
              + (': ' + '; '.join(row['problems']) if row['problems'] else ''))
    if complete:
        passed = sum(bool(row['passed']) for row in results)
        write_json(STATE, {'versions': current, 'at': started, 'passed': passed, 'total': len(results)})
        return int(passed != len(results))
    failed = previous.get('failed') or {}
    same = failed.get('versions') == current
    write_json(STATE, {**previous, 'failed': {'versions': current, 'at': time.time(),
                                            'count': failed.get('count', 0) + 1 if same else 1}})
    print('Smoke run did not complete: ' + (done.stderr.strip()[-500:] or 'incomplete runner output'),
          file=sys.stderr)
    return 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--gate', action='store_true')
    mode.add_argument('--run', action='store_true')
    mode.add_argument('--status', action='store_true')
    parser.add_argument('--suite', action='append', help='override configured smoke_suites')
    args = parser.parse_args()
    suites = [evals.load(path(value)) for value in (args.suite or settings().get('smoke_suites', []))]
    suites = [suite for suite in suites if any(s.get('smoke') for s in suite.get('scenario', []))]
    if args.status:
        print(json.dumps({'installed': versions(suites), 'last': state()}))
        return 0
    if not suites:
        raise ValueError('configure smoke_suites or pass --suite with smoke-marked scenarios')
    with lock() as locked:
        if not locked:
            return 1
        current, previous = versions(suites), state()
        if 'unknown' in current.values():
            raise ValueError('a required agent version is unknown')
        if args.gate:
            if current == previous.get('versions'):
                return 1
            failed = previous.get('failed') or {}
            if failed.get('versions') == current and time.time() - failed.get('at', 0) < retry_wait(failed.get('count', 1)):
                return 1
        return run(suites, current, previous)
