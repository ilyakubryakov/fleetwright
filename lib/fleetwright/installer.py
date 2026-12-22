"""Install Fleetwright entry points and per-user background jobs."""
import argparse
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import closing

if sys.version_info < (3, 11):
    sys.exit(f'Python 3.11+ is required. Put a newer python3 before {sys.executable} on PATH.')

try:
    import sqlite3
except ImportError:
    sqlite3 = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fleetwright.config import DEFAULT_AGENTS, agents, config_path, path, settings, state_dir
from fleetwright.files import atomic_write, initialize_cli

ROOT = Path(__file__).resolve().parents[2]
JOBS = {'ledger': ('agent-ledger', 'import'), 'search': ('fleet-search', 'index')}
MARKER = '# Managed by Fleetwright'
HOME = Path.home()


def ft_available():
    if sqlite3 is None:
        return False
    try:
        with closing(sqlite3.connect(':memory:')) as conn:
            conn.execute('CREATE VIRTUAL TABLE check_fts USING fts5(body)')
    except sqlite3.Error:
        return False
    return True


def curses_available():
    try:
        import curses
    except ImportError:
        return False
    return callable(curses.wrapper)


def quote_systemd(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('\n', '\\n') + '"'


def linked_to(link, target):
    return link.is_symlink() and (link.parent / os.readlink(link)).resolve() == target.resolve()


def file_owned(file, label):
    if file.is_symlink() or not file.is_file():
        return False
    try:
        if file.suffix == '.plist':
            with file.open('rb') as handle:
                plist = plistlib.load(handle)
            return (plist.get('Label') == label and
                    any(Path(arg).name in {command for command, _ in JOBS.values()}
                        for arg in plist.get('ProgramArguments', [])))
        return file.read_text().startswith(MARKER + '\n')
    except (OSError, ValueError):
        return False


def job_path():
    commands = {*agents().values(), *DEFAULT_AGENTS}
    executables = [shutil.which(command) for command in sorted(commands)]
    executables.append(shutil.which('pdftotext'))
    dirs = [os.path.dirname(os.path.abspath(exe)) for exe in [sys.executable, *executables] if exe]
    system = ['/usr/bin', '/bin', '/usr/sbin', '/sbin']
    if sys.platform == 'linux' and Path('/run/current-system/sw/bin').is_dir():
        system.insert(0, '/run/current-system/sw/bin')
    return os.pathsep.join(dict.fromkeys(dirs + system))


def schedule():
    env = {'HOME': str(HOME), 'FLEETWRIGHT_CONFIG': str(config_path()), 'PATH': job_path()}
    for key in ('XDG_STATE_HOME', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'AGY_HOME'):
        if os.environ.get(key):
            env[key] = str(path(os.environ[key]))
    if sys.platform == 'darwin':
        prefix = HOME / 'Library/LaunchAgents'
        logs = state_dir() / 'logs'
        for name, command in JOBS.items():
            label = f'io.fleetwright.{name}'
            argv = [sys.executable, str(ROOT / 'bin' / command[0]), command[1]]
            data = plistlib.dumps({
                'Label': label, 'ProgramArguments': argv, 'StartInterval': 3600,
                'RunAtLoad': True, 'EnvironmentVariables': env, 'Umask': 0o077,
                'StandardOutPath': str(logs / f'{label}.stdout.log'),
                'StandardErrorPath': str(logs / f'{label}.stderr.log'),
            })
            yield label, {prefix / (label + '.plist'): data}, {}
    elif sys.platform == 'linux':
        root = Path(os.environ.get('XDG_CONFIG_HOME') or HOME / '.config') / 'systemd/user'
        for name, command in JOBS.items():
            label = f'fleetwright-{name}'
            service, timer = root / (label + '.service'), root / (label + '.timer')
            argv = [sys.executable, str(ROOT / 'bin' / command[0]), command[1]]
            # The ":" command prefix disables systemd's dollar-variable substitution.
            start = 'ExecStart=:' + ' '.join(map(quote_systemd, argv))
            service_data = [MARKER, '[Unit]', f'Description=Fleetwright {name}', '',
                            '[Service]', 'Type=oneshot', 'UMask=0077', 'Nice=10',
                            'StandardOutput=journal', 'StandardError=journal', start]
            service_data += ['Environment=' + quote_systemd(f'{key}={value}') for key, value in env.items()]
            timer_data = [MARKER, '[Unit]', f'Description=Hourly Fleetwright {name}', '',
                          '[Timer]', 'OnCalendar=hourly', 'Persistent=true',
                          'RandomizedDelaySec=60', '', '[Install]', 'WantedBy=timers.target']
            files = {service: '\n'.join(service_data) + '\n', timer: '\n'.join(timer_data) + '\n'}
            yield label, files, {root / 'timers.target.wants' / timer.name: timer}


def tool_targets(prefix, options, *, uninstall):
    tools = {item.name: item for item in (ROOT / 'bin').iterdir() if item.is_file()}
    skipped = options.get('skip_tools', [])
    if not isinstance(skipped, list) or any(not isinstance(tool, str) or tool not in tools for tool in skipped):
        raise ValueError('install.skip_tools must list existing Fleetwright tool names')
    aliases = options.get('aliases', {})
    if not isinstance(aliases, dict):
        raise ValueError('install.aliases must map alias names to Fleetwright tool names')
    names = {name.casefold() for name in tools}
    for alias, target in aliases.items():
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', alias) or alias.casefold() in names
                or not isinstance(target, str) or target not in tools):
            raise ValueError(f'invalid install alias {alias!r}: use a new command name and an existing tool name')
        names.add(alias.casefold())
    targets = {prefix / 'bin' / name: tool for name, tool in tools.items() if uninstall or name not in skipped}
    targets.update({prefix / 'bin' / alias: tools[target] for alias, target in aliases.items()})
    return targets


def scheduler_name():
    return {'linux': 'systemctl', 'darwin': 'launchctl'}.get(sys.platform)


def scheduler_available():
    return bool((command := scheduler_name()) and shutil.which(command))


def check_parents(file):
    for parent in file.parents:
        if (parent.exists() or parent.is_symlink()) and not parent.is_dir():
            raise ValueError(f'not a directory: {parent}')


def doctor(args):
    supported = sys.platform in ('linux', 'darwin')
    print(f'Platform: {sys.platform}' + ('' if supported else ' (unsupported)'))
    print(f'Python: {sys.version.split()[0]} ({sys.executable})')
    fts = ft_available()
    print(f'SQLite FTS5: {sqlite3.sqlite_version}' if fts else 'SQLite FTS5: missing')
    print('Python curses: available' if curses_available() else 'Python curses: missing (terminal console)')
    print(f'Configuration: {config_path()}')
    print(f'Executables: {args.prefix / "bin"}')
    print(f'User scheduler: {scheduler_name()}' if scheduler_available() else 'User scheduler: unavailable; run jobs manually')
    try:
        configured_agents = agents()
    except (AttributeError, TypeError):
        raise ValueError('agents configuration must map agent IDs to executable names') from None
    for name in ('git', 'tmux', *DEFAULT_AGENTS, 'pdftotext'):
        command = configured_agents.get(name, name) if name in DEFAULT_AGENTS else name
        print(f'{name}: {shutil.which(command) or "not on PATH"}')
    return 0 if supported and fts else 1


def manage(args):
    options = settings().get('install', {})
    if not isinstance(options, dict) or not isinstance(options.get('schedule', True), bool):
        raise ValueError('install configuration must be a table with a boolean schedule option')
    schedule_requested = not (args.uninstall or args.no_schedule) and options.get('schedule', True)
    enable_jobs = schedule_requested and scheduler_available()
    targets = tool_targets(args.prefix, options, uninstall=args.uninstall)
    jobs = list(schedule()) if enable_jobs or not schedule_requested else []
    if schedule_requested and not enable_jobs:
        print('User scheduler unavailable. Run agent-ledger import and fleet-search index manually.', file=sys.stderr)
    if enable_jobs:
        for _, _, links in jobs:
            targets.update(links)
    if not args.uninstall:
        for link, target in list(targets.items()):
            check_parents(link)
            if (link.exists() or link.is_symlink()) and not linked_to(link, target):
                if link == args.prefix / 'bin/agent':
                    print(f'Skipping {link}: already exists. Use --prefix to install the Fleetwright launcher elsewhere.',
                          file=sys.stderr)
                    del targets[link]
                    continue
                raise ValueError(f'not replacing existing {link}')
        if enable_jobs:
            for label, files, _ in jobs:
                for file in files:
                    check_parents(file)
                    if (file.exists() or file.is_symlink()) and not file_owned(file, label):
                        raise ValueError(f'not replacing existing {file}')
            if sys.platform == 'darwin':
                check_parents(state_dir() / 'logs' / 'fleetwright.log')
        check_parents(config_path())
    if not (args.dry_run or args.uninstall):
        initialize_cli()
    changed_jobs, removed_units = set(), []
    for label, files, links in jobs:
        if not enable_jobs:
            owned = [file for file in files if file_owned(file, label)]
            for link, target in links.items():
                if target in owned and linked_to(link, target):
                    print(f'Remove link {link}')
                    if not args.dry_run:
                        link.unlink()
            for file in owned:
                print(f'Remove {file}')
                if not args.dry_run:
                    if sys.platform == 'darwin':
                        control('launchctl', 'bootout', f'gui/{os.getuid()}', str(file))
                    file.unlink()
                removed_units.append(file.name)
            continue
        for file, content in files.items():
            print(f'Install job {file}')
            data = content.encode() if isinstance(content, str) else content
            if not file.exists() or file.read_bytes() != data:
                if not args.dry_run:
                    atomic_write(file, data, mode=0o644)
                changed_jobs.add(label)
    for link, target in targets.items():
        if args.uninstall:
            if linked_to(link, target):
                print(f'Remove link {link}')
                if not args.dry_run:
                    link.unlink()
        else:
            print(f'Link {link} -> {target}')
            if not args.dry_run and not linked_to(link, target):
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target)
    target = config_path()
    if not args.uninstall and not target.exists():
        print(f'Create config {target}')
        if not args.dry_run:
            atomic_write(target, (ROOT / 'config.example.toml').read_bytes(), replace=False,
                         mode=0o600, parent_mode=0o700)
    if args.dry_run:
        return
    if sys.platform == 'linux' and (enable_jobs or removed_units):
        if removed_units:
            control('systemctl', '--user', 'stop', *removed_units)
        if control('systemctl', '--user', 'daemon-reload'):
            if enable_jobs:
                activated = control('systemctl', '--user', 'start', *(label + '.timer' for label, _, _ in jobs))
                if not activated:
                    print('Timers are installed but could not start. See docs/install.md.', file=sys.stderr)
        elif enable_jobs:
            print('Timers are installed but the systemd user manager is unavailable.', file=sys.stderr)
    elif sys.platform == 'darwin' and enable_jobs:
        domain = f'gui/{os.getuid()}'
        logs = state_dir() / 'logs'
        logs.mkdir(parents=True, mode=0o700, exist_ok=True)
        logs.parent.chmod(0o700)
        logs.chmod(0o700)
        for label, files, _ in jobs:
            file = next(iter(files))
            for kind in ('stdout', 'stderr'):
                log = logs / f'{label}.{kind}.log'
                log.touch(mode=0o600, exist_ok=True)
                log.chmod(0o600)
            activate_launch_agent(domain, label, file, changed=label in changed_jobs)


def activate_launch_agent(domain, label, file, *, changed):
    service = f'{domain}/{label}'
    if control('launchctl', 'print', service):
        if not changed:
            if not control('launchctl', 'kickstart', '-k', service):
                print(f'{label} loaded but could not restart. See docs/macos.md.', file=sys.stderr)
            return
        control('launchctl', 'bootout', service)
        deadline = time.monotonic() + 5
        while control('launchctl', 'print', service, timeout=1):
            if time.monotonic() >= deadline:
                print(f'{label} did not unload. See docs/macos.md before retrying.', file=sys.stderr)
                return
            time.sleep(0.1)
    if not control('launchctl', 'bootstrap', domain, str(file)):
        print(f'{label} installed but not loaded. See docs/macos.md.', file=sys.stderr)


def control(*argv, timeout=30):
    try:
        done = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=path, default=HOME / '.local', help='install entry points under PREFIX/bin')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--uninstall', action='store_true', help='remove links and jobs, keep config and state')
    action.add_argument('--doctor', action='store_true', help='check dependencies and resolved paths without changes')
    parser.add_argument('--no-schedule', action='store_true', help='install tools without Fleetwright scheduled jobs')
    parser.add_argument('--dry-run', action='store_true', help='show changes without applying them')
    args = parser.parse_args()
    if args.doctor:
        try:
            return doctor(args)
        except (OSError, ValueError) as error:
            sys.exit(f'install.sh: {error}')
    if sys.platform not in ('linux', 'darwin'):
        sys.exit('Fleetwright installation supports Linux and macOS.')
    if not args.uninstall:
        if not ft_available():
            sys.exit('Missing: Python sqlite3 with FTS5 support.')
        if not shutil.which('tmux'):
            print('Missing: tmux (required by the agent launcher).', file=sys.stderr)
        if not shutil.which('git'):
            print('Missing: git (required by task and review workflows).', file=sys.stderr)
        if not shutil.which('ollama'):
            print('Optional: ollama not found. Keyword search and configured HTTP clients still work.', file=sys.stderr)
    try:
        manage(args)
    except (OSError, ValueError) as error:
        sys.exit(f'install.sh: {error}')
    if args.uninstall:
        print('Configuration and state retained.')
    else:
        print(f'Put {shlex.quote(str(args.prefix / "bin"))} on PATH.')


if __name__ == '__main__':
    sys.exit(main())
