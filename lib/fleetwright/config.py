"""One optional XDG configuration file, shared by every CLI."""
from functools import lru_cache
import os
from pathlib import Path
import pwd
import tomllib

DEFAULT_AGENTS = dict.fromkeys(('claude', 'codex', 'agy', 'opencode'))
_plan_home = None


def path(value):
    value = Path(value).expanduser()
    return ((_plan_home / value) if _plan_home is not None else value).resolve()


def config_path():
    root = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return path(os.environ.get('FLEETWRIGHT_CONFIG') or root / 'fleetwright/config.toml')


@lru_cache(maxsize=1)
def settings():
    return read_settings(config_path())


def read_settings(filename):
    try:
        with filename.open('rb') as handle:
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


def prepare_plan_cli():
    """Bind the plan CLI to the account's config before importing its ledger."""
    prepare_owner_cli("plan")


def prepare_owner_cli(tool):
    """Use the real account config for an owner channel, except isolated fixtures."""
    global _plan_home
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    live_config = home / '.config/fleetwright/config.toml'
    os.environ.pop('AGENT_LEDGER_DB', None)
    if os.environ.get(f'FLEETWRIGHT_{tool.upper()}_TEST') != '1':
        _plan_home = home
        os.environ['HOME'] = str(home)
        os.environ['FLEETWRIGHT_CONFIG'] = str(live_config)
        os.environ.pop('XDG_CONFIG_HOME', None)
        os.environ.pop('XDG_STATE_HOME', None)
        settings.cache_clear()
        return

    raw = os.environ.get('FLEETWRIGHT_CONFIG')
    if not raw or not (test_config := path(raw)).is_file():
        raise ValueError(f'FLEETWRIGHT_{tool.upper()}_TEST=1 requires an explicit test FLEETWRIGHT_CONFIG file')
    os.environ['FLEETWRIGHT_CONFIG'] = str(test_config)
    settings.cache_clear()

    def account_path(value):
        value = str(value)
        if value == '~' or value.startswith('~/'):
            return (home / value[2:]).resolve()
        return (home / Path(value).expanduser()).resolve()

    live = read_settings(live_config)
    default_state = (home / '.local/state/fleetwright').resolve()
    live_state = account_path(live.get('state_dir', default_state))
    live_secret = account_path(live.get('plan', {}).get('secret_dir', live_state / 'plan-private'))
    live_ask_secret = account_path(live.get('ask', {}).get('secret_dir', live_state / 'ask-private'))
    protected = {live_state, live_secret, live_ask_secret, live_config.resolve(), default_state,
                 (home / '.config/agent-plan').resolve(), (home / '.config/agent-ask').resolve()}
    state = state_dir()
    secret = path(settings().get(tool, {}).get('secret_dir', state / f'{tool}-private'))
    test_root = test_config.parent
    # A fixture must not cover real work: no test root at or above the home directory, and none
    # that contains or sits inside the live projects root (an empty fixture policy would apply).
    live_projects = account_path(live.get('projects_root', '~/Projects'))
    if (home.is_relative_to(test_root) or live_projects.is_relative_to(test_root)
            or test_root.is_relative_to(live_projects)):
        raise ValueError(f'{tool} test config must live in an isolated directory outside the projects root')
    for candidate in (test_config, state, secret):
        if not candidate.is_relative_to(test_root) or any(
                candidate.is_relative_to(real) or real.is_relative_to(candidate) for real in protected):
            raise ValueError(f'{tool} test config, state and secret must be isolated under the test config directory')
    for candidate in (state / 'ledger.db', state / 'ledger.db-wal', state / 'ledger.db-shm',
                      state / 'ledger.db-journal', state / 'write.lock', secret / 'secret', secret / 'spent'):
        # A symlink or hard link into live state is not an isolated fixture.
        if candidate.is_symlink() or (candidate.exists() and candidate.stat().st_nlink != 1):
            raise ValueError(f'{tool} test ledger, secret and journal files must not be links')
