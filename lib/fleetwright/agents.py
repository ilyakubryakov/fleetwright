"""Project discovery and interactive launch recipes."""
import json
import os
from pathlib import Path
import re
import shutil
import stat

from .config import DEFAULT_AGENTS, agents, config_path, read_settings, settings, vault_path
from .files import atomic_write


def path_is(path, kind):
    try:
        return kind(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def agent_folders(projects, *, strict=True, skip_groups=None):
    """Find instruction-bearing projects directly or one group below the root."""
    if skip_groups is None:
        skip_groups = set(settings().get('employer_groups', []))
    excluded = set(settings().get('excluded_project_dirs', ['archive', 'node_modules']))

    def visible(path):
        return (not path.name.startswith('.') and path.name not in excluded
                and path.resolve() != vault_path()
                and not any(ord(ch) < 32 or ord(ch) == 127 for ch in path.name))

    def children(path):
        try:
            return list(path.iterdir())
        except FileNotFoundError:
            if path == projects:
                return []
            if strict:
                raise
            return []
        except OSError:
            if strict:
                raise
            return []

    def matches(path, kind):
        try:
            return path_is(path, kind)
        except OSError:
            if strict:
                raise
            return False

    found = []
    for group in children(projects):
        if group.is_symlink() or group.name in skip_groups or not visible(group) or not matches(group, stat.S_ISDIR):
            continue
        candidates = [group, *children(group)]
        for folder in candidates:
            if not folder.is_symlink() and visible(folder) and matches(folder, stat.S_ISDIR) and any(
                matches(folder / name, stat.S_ISREG) for name in ('CLAUDE.md', 'AGENTS.md')
            ):
                found.append(folder)
    return sorted(found, key=lambda folder: (folder.name.casefold(), str(folder).casefold(), str(folder)))


def default_agent_file():
    home_config = Path.home() / '.config'
    root = Path(os.environ.get('XDG_CONFIG_HOME') or home_config)
    value = read_settings(root / 'fleetwright/roles.toml').get('default_agent_file')
    if value is None and root != home_config:
        value = read_settings(home_config / 'fleetwright/roles.toml').get('default_agent_file')
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError('roles.toml default_agent_file must be a nonempty path')
    relative = Path(value.strip())
    target = root / relative
    if relative.is_absolute() or '..' in relative.parts or relative == Path('.'):
        raise ValueError('roles.toml default_agent_file must be relative to the configuration directory')
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f'{target}: symlink resolves outside the configuration directory')
    return target


def launcher_agents():
    known = agents()
    if default_agent_file() is not None:
        # A shared preference can select any standard launcher. Keep executable
        # overrides from a local agents table, which may list only some of them.
        return {**known, **{name: command or name for name, command in DEFAULT_AGENTS.items() if name not in known}}
    return known


def default_agent():
    configured = settings().get('default_agent')
    known = launcher_agents()
    if preference := default_agent_file():
        try:
            configured = preference.read_text(encoding='utf-8').strip()
        except FileNotFoundError:
            pass
        else:
            if configured not in DEFAULT_AGENTS:
                raise ValueError(f'{preference}: expected a standard shared agent ID')
    if configured is not None:
        if configured not in known:
            raise ValueError(f'Unknown default_agent: {configured}')
        return configured
    installed = [name for name, command in known.items() if shutil.which(command)]
    return next(iter(installed or known), 'claude')


def set_default(name):
    if preference := default_agent_file():
        if name not in DEFAULT_AGENTS:
            raise ValueError(f'{preference}: unknown shared agent {name!r}')
        atomic_write(preference, (name + '\n').encode('utf-8'), mode=0o600, parent_mode=0o700)
        return
    if name not in agents():
        raise ValueError(f'Unknown agent: {name}')
    target = config_path()
    try:
        original = target.read_text()
    except FileNotFoundError:
        original = ''
    # Use a table-independent TOML key without touching the rest of the file.
    line = 'default_agent = ' + json.dumps(name) + '\n'
    key = re.compile(r'^\s*(?:default_agent|"default_agent"|\'default_agent\')\s*=')
    lines = original.splitlines(keepends=True)
    for i, old in enumerate(lines):
        if old.lstrip().startswith('['):
            break
        if key.match(old):
            lines[i] = line
            break
    else:
        old = ''
    if not key.match(old):
        lines.insert(0, line)
    import tomllib
    edited = ''.join(lines)
    if {**settings(), 'default_agent': name} != tomllib.loads(edited):
        raise ValueError('Could not update default_agent without changing other settings')
    atomic_write(target, edited, mode=0o600, parent_mode=0o700)
    settings.cache_clear()


def interactive_prompt(name, text):
    # Used by maintenance without changing the configured permission policy.
    if name == 'agy':
        return ['--prompt-interactive', text]
    if name == 'opencode':
        return ['--prompt=' + text]
    return ['--', text]


def extra_agent_mode(tool, args):
    """Classify interactive CLI launches, batch jobs and administrative commands."""
    admin = {
        'opencode': {'acp', 'agent', 'api', 'attach', 'auth', 'completion', 'debug', 'help', 'install',
                     'machine', 'mcp', 'models', 'pair', 'plugin', 'plugins', 'reload', 'serve',
                     'service', 'session', 'stats', 'uninstall', 'update', 'upgrade', 'web'},
        'agy': {'acp', 'agent', 'agents', 'api', 'changelog', 'completion', 'debug', 'help', 'install',
                'mcp', 'mic-serve', 'models', 'plugin', 'plugins', 'remote-control', 'update', 'upgrade'},
    }[tool]
    with_value = {
        'opencode': {'--server', '--log-level', '-m', '--model', '-s', '--session', '--prompt', '--agent',
                     '--hostname', '--port'},
        'agy': {'--add-dir', '--agent', '--conversation', '--effort', '-i', '--prompt-interactive',
                '--input-format', '--json-schema', '--log-file', '--mode', '--model', '--output-format',
                '--print-timeout', '--project', '--settings'},
    }[tool]
    mode, first_positional = 'interactive', True
    tokens = iter(args)
    for arg in tokens:
        opt, equals, value = arg.partition('=')
        if opt == '--':
            break
        if opt in {'--help', '-h', '--version', '-v', '--completions', '--wizard'}:
            return 'admin'
        if tool == 'agy' and opt in {'-p', '--print', '--prompt'}:
            value = value if equals else next(tokens, '')
            mode = 'admin' if value.strip() == '/usage' else 'headless'
        elif opt in with_value and not equals:
            next(tokens, None)
        elif not arg.startswith('-') and first_positional:
            first_positional = False
            if arg in admin:
                return 'admin'
            if tool == 'opencode' and arg == 'run':
                mode = 'headless'
    return mode
