"""One optional XDG configuration file, shared by every CLI."""
from functools import lru_cache
import os
from pathlib import Path
import tomllib

DEFAULT_AGENTS = dict.fromkeys(('claude', 'codex', 'agy', 'opencode'))


def path(value):
    return Path(value).expanduser().resolve()


def config_path():
    root = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return path(os.environ.get('FLEETWRIGHT_CONFIG') or root / 'fleetwright/config.toml')


@lru_cache(maxsize=1)
def settings():
    try:
        with config_path().open('rb') as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        return {}


def state_dir():
    root = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
    return path(settings().get('state_dir', root / 'fleetwright'))


def projects_root():
    return path(settings().get('projects_root', '~/Projects'))


def vault_path():
    return path(settings().get('vault_path', '~/Vault'))


def agents():
    entries = settings().get('agents', DEFAULT_AGENTS)
    return {name: os.path.expanduser(command or name) for name, command in entries.items()}


def executable(name):
    return agents().get(name, name)
