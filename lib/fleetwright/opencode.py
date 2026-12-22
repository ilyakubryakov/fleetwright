"""Model selection for the OpenCode interactive launcher."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .files import atomic_write

MODEL = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.:/@+~-]*')


def model_id(value):
    if not MODEL.fullmatch(value):
        raise ValueError('use an OpenCode model ID in provider/model format')
    return value


def model_path(folder):
    root = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    key = hashlib.sha256(os.fsencode(folder)).hexdigest()
    target = root / 'fleetwright/opencode-models' / key
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError('the OpenCode model preference resolves outside the config directory')
    return target


def preferred_model(folder):
    try:
        value = model_path(folder).read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        return None
    return model_id(value) if value else None


def executable(command):
    binary = shutil.which(command)
    if not binary:
        raise ValueError(f'{command} is not installed')
    return os.path.abspath(binary)


def output(command, args, folder):
    try:
        result = subprocess.run([executable(command), *args], cwd=folder, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, errors='replace', timeout=20, check=False)
    except subprocess.TimeoutExpired:
        raise ValueError(f'OpenCode {args[0]} timed out') from None
    if result.returncode:
        raise ValueError(f'OpenCode {args[0]} exited with status {result.returncode}')
    return result.stdout.strip()


def catalog(command, folder):
    return sorted({line.strip() for line in output(command, ['models'], folder).splitlines()
                   if MODEL.fullmatch(line.strip())})


def require_model(command, folder, model):
    model_id(model)
    if model not in catalog(command, folder):
        raise ValueError(f'{model} is absent from the OpenCode catalog for this project. '
                         'Connect its provider, choose another model, or use agent opencode-model reset.')


def launch_args(command, folder, model):
    require_model(command, folder, model)
    version = output(command, ['--version'], folder)
    match = re.search(r'^(?:opencode\s+)?v?([0-9]+)\.[^\s]+$', version, re.IGNORECASE | re.MULTILINE)
    if not match or match[1] not in {'1', '2'}:
        raise ValueError('OpenCode model selection supports version 1.x or 2.x')
    prefix = ['mini'] if match[1] == '2' else []
    return [*prefix, '--model', model]


def launch(command, model, flags):
    try:
        binary = executable(command)
        argv = [binary, *launch_args(binary, Path.cwd(), model), *flags]
        os.execv(binary, argv)
    except (OSError, ValueError) as error:
        print(f'agent: {error}', file=sys.stderr)
        if sys.stdin.isatty():
            try:
                input('Press Enter to close this session. ')
            except (EOFError, KeyboardInterrupt):
                pass
        return 1


def manage(argv, command, folder):
    parser = argparse.ArgumentParser(prog='agent opencode-model', description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('list', help='list available provider/model IDs in the current project')
    actions.add_parser('show', help='show the current project override')
    setter = actions.add_parser('set', help='use a model in new sessions for this project')
    setter.add_argument('model')
    actions.add_parser('reset', help='use the native OpenCode default in this project')
    actions.add_parser('connect', help='open the native OpenCode provider login')
    args = parser.parse_args(argv)
    if args.action == 'show':
        print(preferred_model(folder) or '')
    elif args.action == 'list':
        for model in catalog(command, folder):
            print(model)
    elif args.action == 'connect':
        binary = executable(command)
        os.chdir(folder)
        os.execv(binary, [binary, 'auth', 'login'])
    else:
        model = args.model if args.action == 'set' else None
        if model is not None:
            require_model(command, folder, model)
        target = model_path(folder)
        if model is None:
            target.unlink(missing_ok=True)
        else:
            atomic_write(target, model + '\n', mode=0o600)
        print(model or 'OpenCode default')
