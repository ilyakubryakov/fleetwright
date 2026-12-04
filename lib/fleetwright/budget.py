"""Report subscription windows from an optional adapter and local model listings."""
import argparse
import http.client
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import settings, state_dir
from .files import read_json, write_json
from .quota import codex_windows

BUDGET = settings().get('budget', {})
LOCAL = settings().get('local_models', {})
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
NAMES = {'claude': 'Claude', 'codex': 'Codex', 'google': 'Antigravity', 'gemini': 'Gemini'}
QUOTA_MAX_AGE = BUDGET.get('max_age_seconds', 300)


def cache_dir():
    return state_dir() / 'budget'


def cache_file(value):
    root = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
    return root / Path(value).expanduser()


def cached_providers():
    return read_json(cache_dir() / 'quota.json', {}, value_type=dict)


def provider_map(data):
    rows = data.get('providers') if isinstance(data, dict) else None
    return {row['id']: row for row in rows if isinstance(row, dict)
            and isinstance(row.get('id'), str) and row['id'] in NAMES} if isinstance(rows, list) else {}


def subscriptions(cached=False):
    stored = provider_map(cached_providers())
    providers = {}
    for provider_id, filename in BUDGET.get('provider_cache_files', {}).items():
        if provider_id in NAMES:
            row = read_json(cache_file(filename), value_type=dict)
            if row is not None:
                providers[provider_id] = {**row, 'id': provider_id}
    providers.update((key, row) for key, row in stored.items() if key not in providers)
    refreshed = False
    if not cached and (command := BUDGET.get('command')):
        try:
            argv = [os.path.expanduser(command[0]), *command[1:]]
            done = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                                  stdin=subprocess.DEVNULL, check=True)
            data = json.loads(done.stdout)
            if not isinstance(data, dict) or not isinstance(data.get('providers'), list):
                raise ValueError('invalid quota response')
            live = provider_map(data)
            providers = {**live, **{key: row for key, row in providers.items() if key not in live}}
            stored.update(live)
            refreshed = bool(live)
        except (OSError, ValueError, subprocess.SubprocessError):
            providers = {key: {**row, 'stale': True} for key, row in providers.items()}
    if not cached and BUDGET.get('codex'):
        try:
            windows = codex_windows()
            if windows:
                providers['codex'] = {'id': 'codex', 'updatedAt': time.time(), 'windows': windows}
                stored['codex'] = providers['codex']
                refreshed = True
            else:
                raise ValueError('no Codex windows')
        except (OSError, ValueError, subprocess.SubprocessError):
            if 'codex' in providers:
                providers['codex'] = {**providers['codex'], 'stale': True}
    if refreshed:
        try:
            write_json(cache_dir() / 'quota.json', {'providers': list(stored.values())}, parent_mode=0o700)
        except OSError:
            pass
    rows = []
    now = time.time()
    for provider in providers.values():
        history = provider.get('windows')
        windows = [window for window in (history if isinstance(history, list) else [])
                   if isinstance(window, dict) and type(window.get('usedPercent')) in (int, float)
                   and 0 <= window['usedPercent'] < float('inf')]
        tight = max(windows, key=lambda w: w.get('usedPercent', 0)) if windows else None
        week = max((w for w in windows if w.get('windowMinutes') == 10080),
                   key=lambda w: w.get('usedPercent', 0), default=None)
        updated = provider.get('updatedAt')
        fresh = type(updated) in (int, float) and 0 <= now - updated < QUOTA_MAX_AGE
        expired = any(type(reset) in (int, float) and reset <= now
                      for reset in (w.get('resetsAt') for w in windows))
        rows.append({'agent': NAMES[provider['id']],
                     'used': round(tight['usedPercent']) if tight else None,
                     'week': round(week['usedPercent']) if week else None,
                     'stale': bool(provider.get('stale') or provider.get('error') or not fresh or expired)})
    return rows


def local_models(cached=False):
    filename = BUDGET.get('local_cache_file')
    path = cache_file(filename) if filename else cache_dir() / 'agent-budget-local.json'
    if cached:
        try:
            saved = {row['node']: row for row in json.loads(path.read_text()) if isinstance(row, dict)
                     and isinstance(row.get('node'), str) and type(row.get('checkedAt')) is int
                     and row.get('status') in ('checked', 'auth', 'down', 'unavailable')
                     and isinstance(row.get('listed'), list)
                     and all(isinstance(model, str) for model in row['listed'])}
        except (OSError, TypeError, ValueError):
            saved = {}
        for row in saved.values():
            if row['status'] == 'unavailable':
                row['status'] = 'down'
        return [saved.get(node, {'node': node, 'status': 'not checked', 'listed': [], 'checkedAt': None})
                for node in LOCAL]
    out = []
    for node, endpoint in LOCAL.items():
        listed, status = [], 'down'
        url = endpoint.get('endpoint', '').rstrip('/')
        if not url.startswith(('http://', 'https://')):
            out.append({'node': node, 'status': 'not configured', 'listed': [], 'checkedAt': None})
            continue
        if not url.endswith('/models'):
            url += '/models'
        request = urllib.request.Request(url)
        key = os.environ.get(endpoint.get('key_env', ''))
        if not key and (key_file := endpoint.get('key_file')):
            try:
                key = Path(key_file).expanduser().read_text().strip()
            except (OSError, UnicodeError):
                pass
        if key:
            request.add_unredirected_header('Authorization', f'Bearer {key}')
        try:
            with LOCAL_OPENER.open(request, timeout=2) as reply:
                models = json.loads(reply.read(1024 * 1024))['data']
                if not isinstance(models, list):
                    raise ValueError('unexpected model list')
                ids = [model['id'] for model in models]
                if not all(isinstance(model, str) and model for model in ids):
                    raise ValueError('unexpected model ID')
                listed = sorted(set(ids))
                status = 'checked'
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                status = 'auth'
            error.close()
        except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
            pass
        out.append({'node': node, 'status': status, 'listed': listed, 'checkedAt': int(time.time())})
    try:
        write_json(path, out, parent_mode=0o700)
    except OSError:
        pass  # a cache write failure does not invalidate this probe
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    presentation = parser.add_mutually_exclusive_group()
    presentation.add_argument('--short', action='store_true')
    presentation.add_argument('--json', action='store_true')
    parser.add_argument('--cached', action='store_true')
    args = parser.parse_args()
    cached = args.cached
    subs, local = subscriptions(cached=cached), local_models(cached=cached)
    order = [s['agent'] for s in sorted((s for s in subs if s['used'] is not None and not s['stale']),
                                       key=lambda s: s['used'])]
    if args.json:
        print(json.dumps({'subscriptions': subs, 'local': local, 'least_used_first': order}))
        return
    parts = [f"{s['agent']} {s['used']}%" + (f" (week {s['week']}%)" if s['week'] is not None and s['week'] != s['used'] else '')
             + (' stale' if s['stale'] else '') for s in subs if s['used'] is not None]
    listings = []
    for row in local:
        detail = row['status']
        if detail == 'checked':
            detail = 'listed ' + ', '.join(row['listed']) if row['listed'] else 'no models listed'
        if cached and row['checkedAt'] is not None:
            detail += time.strftime(' (last check %Y-%m-%d %H:%M %Z)', time.localtime(row['checkedAt']))
        listings.append(f"{row['node']} {detail}")
    line = ('Agent budget: ' + ', '.join(parts or ['usage unavailable']) + '. Local LLM: '
            + (' | '.join(listings) or 'no endpoints configured') + '.')
    if order and (hint := BUDGET.get('preference_hint')):
        line += ' ' + hint.replace('{agent}', order[0])
    print(line)
    if not args.short:
        for line in BUDGET.get('hint_lines', []):
            print(line)


if __name__ == '__main__':
    main()
