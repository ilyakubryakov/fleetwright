"""Start or reattach an interactive agent on a dedicated tmux server."""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import opencode
from .agents import (
    default_agent,
    extra_agent_mode,
    interactive_prompt,
    launcher_agents,
    set_default,
)
from .config import agents, projects_root
from .permissions import MODES, resolve

TMUX = ['tmux', '-L', 'agents']
FORWARD = ('PATH', 'DISPLAY', 'WAYLAND_DISPLAY', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME',
           'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR',
           'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'SSH_AUTH_SOCK',
           'COLORTERM', 'TERM_PROGRAM', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'FLEETWRIGHT_CONFIG')


def in_agent_server():
    current = os.environ.get('TMUX', '').split(',', 1)[0]
    if not current:
        return False
    result = subprocess.run([*TMUX, 'display-message', '-p', '#{socket_path}'],
                            capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() == current


def session_base(name, folder, permissions='native', *, model=None):
    identity = os.fsencode(folder)
    if permissions != 'native':
        name = f'{name}-{permissions}'
        identity += b'\0' + permissions.encode()
    if model is not None:
        identity += b'\0' + model.encode()
    label = f'{name}-{folder.name}'
    if model is not None:
        provider, _, variant = model.partition('/')
        label = f'{name}-{folder.name[:14]}-{provider[:11]}-{variant}'
    label = re.sub(r'[^A-Za-z0-9_-]', '_', label)[:52]
    return label + '-' + hashlib.sha256(identity).hexdigest()[:10]


def project_dir(folder):
    folder = folder.resolve()
    parents = (folder, *folder.parents)
    # Nested instruction files refine rules without creating a second project session.
    git_root = next((path for path in parents if (path / '.git').exists()), None)
    if git_root is not None:
        return git_root
    return next((path for path in parents if any(
        (path / name).is_file() for name in ('CLAUDE.md', 'AGENTS.md'))), folder)


def run_in_tmux(name, command, folder, *, new=False, permissions='native', model=None):
    executable = shutil.which(command[0])
    if not executable:
        raise ValueError(f'{command[0]} is not installed')
    command = [executable, *command[1:]]
    nested = in_agent_server()
    base = session_base(name, folder, permissions, model=model)
    listing = subprocess.run([*TMUX, 'list-sessions', '-F', '#{session_name}'],
                             capture_output=True, text=True)
    existing = set(listing.stdout.splitlines())
    numbered = sorted((name for name in existing if re.fullmatch(re.escape(base) + r'-[0-9]+', name)),
                      key=lambda name: int(name.rsplit('-', 1)[-1]))
    session = base if base in existing or not numbered else numbered[0]
    if new or session not in existing:
        if model is not None:
            launcher = Path(__file__).resolve().parents[2] / 'bin/agent'
            command = [sys.executable, str(launcher), '--launch-opencode-model', executable, model, *command[1:]]
        env, unset = [], []
        for key in FORWARD:
            if key in os.environ:
                env += ['-e', f'{key}={os.environ[key]}']
            else:
                unset += ['-u', key]
        n = 1
        while True:
            session = base if n == 1 else f'{base}-{n}'
            n += 1
            if session in existing:
                continue
            argv = [*TMUX, 'new-session', '-d', '-s', session, '-c', str(folder), *env,
                    '--', '/usr/bin/env', *unset, *command]
            result = None
            if listing.returncode and sys.platform == 'linux' and shutil.which('systemd-run'):
                # Keep the new server outside a desktop session scope where available.
                result = subprocess.run(['systemd-run', '--user', '--scope', '--quiet', '--collect',
                                         '--', *argv], capture_output=True, text=True)
            if result is None or result.returncode:
                result = subprocess.run(argv, capture_output=True, text=True)
            if not result.returncode:
                break
            if f'duplicate session: {session}' not in result.stderr.splitlines():
                raise ValueError(result.stderr.strip() or 'could not start tmux')
            if not new:
                break
    if nested:
        return subprocess.run([*TMUX, 'switch-client', '-t', f'={session}']).returncode
    os.environ.pop('TMUX', None)
    os.environ.pop('TMUX_PANE', None)
    os.execvp('tmux', [*TMUX, 'attach-session', '-t', f'={session}'])


def main():
    argv = sys.argv[1:]
    if len(argv) >= 3 and argv[0] == '--launch-opencode-model':
        return opencode.launch(argv[1], argv[2], argv[3:])
    if len(argv) >= 2 and argv[0] == '--interactive-tool' and argv[1] in {'agy', 'opencode'}:
        return int(extra_agent_mode(argv[1], argv[2:]) != 'interactive')
    if len(argv) >= 3 and argv[0] == '--tmux' and argv[1] in agents():
        return run_in_tmux(argv[1], argv[2:], Path.cwd(), new=True)
    known = launcher_agents()
    if argv[:1] == ['opencode-model']:
        return opencode.manage(argv[1:], known.get('opencode', 'opencode'), current_project())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inline', action='store_true', help='attach in the current terminal (default)')
    access = parser.add_mutually_exclusive_group()
    access.add_argument('--diagnostic', action='store_true', help='start a new diagnostic session')
    access.add_argument('--permissions', choices=MODES, help='choose a separate session permission preset')
    parser.add_argument('--prompt', help='seed a new session')
    model_selection = parser.add_mutually_exclusive_group()
    model_selection.add_argument('--model', help='select an OpenCode provider/model for this session')
    model_selection.add_argument('--native-model', action='store_true', help='use the OpenCode default for this session')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--set', choices=known, help='choose the default agent')
    selection.add_argument('--once', choices=known, help='choose the agent for this launch')
    parser.add_argument('--which', action='store_true', help='print the effective default')
    parser.add_argument('--list', action='store_true', help='show available agents')
    parser.add_argument('--new', action='store_true', help='start another session for this project')
    normalized = []
    tokens = iter(argv)
    for token in tokens:
        if token == '--prompt':
            value = next(tokens, None)
            if value is not None:
                token += '=' + value
        normalized.append(token)
    args = parser.parse_args(normalized)
    if args.set is not None:
        if not shutil.which(known[args.set]):
            raise ValueError(f'{known[args.set]} is not installed')
        set_default(args.set)
        print(f'default agent: {args.set}')
        return 0
    chosen = args.once or default_agent()
    if args.which:
        print(chosen)
        return 0
    if args.list:
        for name, executable in known.items():
            print(f'{"=>" if name == chosen else "  "} {name:8} {shutil.which(executable) or "not installed"}')
        return 0
    if chosen not in known:
        raise ValueError('No agents configured')
    permissions = args.permissions or 'native'
    flags = resolve(chosen, permissions, task=False).flags
    if args.diagnostic:
        flags = {
            'claude': ['--permission-mode', 'plan', '--disallowedTools', 'ExitPlanMode,Edit,Write,NotebookEdit'],
            'codex': ['--ask-for-approval', 'on-request', '--sandbox', 'read-only'],
        }.get(chosen)
        if flags is None:
            raise ValueError('Choose Claude or Codex for diagnostics')
    if (args.model is not None or args.native_model) and chosen != 'opencode':
        raise ValueError('--model and --native-model require OpenCode')
    folder = current_project()
    model = None
    if chosen == 'opencode' and not args.native_model:
        model = args.model if args.model is not None else opencode.preferred_model(folder)
        if model is not None:
            opencode.model_id(model)
    command = [known[chosen], *flags, *(interactive_prompt(chosen, args.prompt) if args.prompt else [])]
    return run_in_tmux(chosen, command, folder, model=model,
                       new=args.new or args.prompt is not None or args.diagnostic,
                       permissions='diagnostic' if args.diagnostic else permissions)


def current_project():
    folder = Path.cwd()
    if folder == Path.home() and projects_root().is_dir():
        folder = projects_root()
    return project_dir(folder)
