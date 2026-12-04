"""Read Codex quota windows through a short-lived app-server RPC session."""
import contextlib
import json
import os
import selectors
import signal
import subprocess
import time

from .config import executable

TIMEOUT = 20
MAX_BYTES = 4 * 1024 * 1024


def exchange(process):
    def send(message):
        process.stdin.write((json.dumps(message) + '\n').encode())
        process.stdin.flush()

    send({'id': 1, 'method': 'initialize', 'params': {
        'clientInfo': {'name': 'fleetwright', 'title': 'Fleetwright', 'version': '1.0'}}})
    deadline, pending, total = time.monotonic() + TIMEOUT, b'', 0
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while (remaining := deadline - time.monotonic()) > 0:
            if not selector.select(remaining):
                break
            block = os.read(process.stdout.fileno(), 65536)
            total += len(block)
            if not block or total > MAX_BYTES:
                break
            pending += block
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                if row.get('id') == 1 and 'result' in row:
                    send({'method': 'initialized', 'params': {}})
                    send({'id': 2, 'method': 'account/rateLimits/read', 'params': {}})
                elif row.get('id') == 2 and isinstance(row.get('result'), dict):
                    return row['result']
                elif row.get('id') in (1, 2):
                    raise ValueError('Codex rate limits were not returned')
    raise ValueError('Codex quota response was missing, too large or late')


def codex_windows():
    with subprocess.Popen([executable('codex'), 'app-server'],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            limits = exchange(process)
        finally:
            # Only the app-server process group launched by this request.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    buckets = limits.get('rateLimitsByLimitId') or {'codex': limits.get('rateLimits')}
    if not isinstance(buckets, dict):
        return []
    windows = []
    for bucket in buckets.values():
        if not isinstance(bucket, dict):
            continue
        for slot in ('primary', 'secondary'):
            value = bucket.get(slot)
            if isinstance(value, dict):
                windows.append({'usedPercent': value.get('usedPercent'),
                                'windowMinutes': value.get('windowDurationMins'),
                                'resetsAt': value.get('resetsAt')})
    return windows
