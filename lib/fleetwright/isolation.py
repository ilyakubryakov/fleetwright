"""Run a task in a locally provisioned, rootless Podman container."""

import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

IMAGE = re.compile(r"(?:sha256:[0-9a-f]{64}|[a-z0-9][a-z0-9.:/_-]*@sha256:[0-9a-f]{64})")
ENTRYPOINT = re.compile(r"/[A-Za-z0-9_][A-Za-z0-9_./-]*")
CONTAINER = re.compile(r"fleetwright-task-[0-9a-f]{12}-[0-9a-f]{12}")
MAX_RESULT = 256 * 1024 * 1024
MAX_FINAL = 256 * 1024
MAX_LOG = 32 * 1024 * 1024
MAX_ENTRIES = 50_000
SCRATCH_DIRS = ("isolated-source", "isolated-output", "isolated-git", "isolated-hooks")
PODMAN_LOCAL = ("--remote=false", "--default-mounts-file=/dev/null")
RUNTIME_ENV = ("HOME", "PATH", "LANG", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "DBUS_SESSION_BUS_ADDRESS")
GIT_METADATA = {".git", ".gitmodules", ".gitattributes"}


def runtime_env():
    return {key: os.environ[key] for key in RUNTIME_ENV if key in os.environ}


def podman():
    command = shutil.which("podman")
    if sys.platform != "linux" or os.getuid() == 0 or command is None:
        raise ValueError("isolated tasks require local rootless Podman on Linux or inside a Linux VM")
    return command


def call(binary, *args, check=True):
    result = subprocess.run([binary, *PODMAN_LOCAL, *args], env=runtime_env(),
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False,
                            close_fds=True)
    if check and result.returncode:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        raise ValueError(f"Podman {args[0]} failed: {detail[-1] if detail else result.returncode}")
    return result


def path_roots(config, key):
    if key not in config:
        return None
    entries = config[key]
    if not isinstance(entries, list):
        raise ValueError(f"isolated {key} must list literal repo-relative paths")  # noqa: TRY004
    roots = []
    for raw in entries:
        if not isinstance(raw, str) or any(ord(char) < 32 or ord(char) == 127 for char in raw):
            raise ValueError(f"isolated {key} must list literal repo-relative paths")
        path = PurePosixPath(raw)
        if (path.is_absolute() or path.as_posix() != raw or not path.parts
                or any(part == ".." or part.casefold() == ".git" for part in path.parts)):
            raise ValueError(f"isolated {key} must list normalized repo-relative paths")
        roots.append(path)
    return tuple(dict.fromkeys(roots))


@dataclass(frozen=True)
class Executor:
    binary: str
    image: str
    entrypoint: str
    read_paths: tuple[PurePosixPath, ...] | None = None
    write_paths: tuple[PurePosixPath, ...] | None = None

    @classmethod
    def load(cls, config, agent):
        profiles = config.get("isolated_executor", {})
        profile = profiles.get(agent) if isinstance(profiles, dict) else None
        required = {"image", "entrypoint"}
        if not isinstance(profile, dict) or not required <= set(profile) <= required | {"read_paths", "write_paths"}:
            raise ValueError(f"configure isolated_executor.{agent} with a pinned image and entrypoint")
        image, entrypoint = profile["image"], profile["entrypoint"]
        if not isinstance(image, str) or not IMAGE.fullmatch(image):
            raise ValueError("isolated image must use a full sha256 ID or repository digest")
        if (not isinstance(entrypoint, str) or not ENTRYPOINT.fullmatch(entrypoint)
                or ".." in Path(entrypoint).parts):
            raise ValueError("isolated entrypoint must be an absolute executable path inside the image")
        read_paths = path_roots(profile, "read_paths")
        write_paths = path_roots(profile, "write_paths")
        binary = podman()
        info = call(binary, "info", "--format", "{{.Host.Security.Rootless}}")
        if info.stdout.strip() != b"true":
            raise ValueError("isolated tasks require a rootless Podman runtime")
        call(binary, "image", "exists", image)
        return cls(binary, image, entrypoint, read_paths, write_paths)

    def create(self, name, workspace, output, hooks, timeout, *, agent, profile, args=()):
        mounts = {str(workspace.resolve()): "/work", str(output.resolve()): "/output"}
        if any(":" in source or any(ord(char) < 32 for char in source) for source in mounts):
            raise ValueError("unsupported characters in isolated scratch path")
        volumes = [part for source, target in mounts.items() for part in ("--volume", f"{source}:{target}:rw,Z")]
        call(self.binary, "create", "--name", name, "--pull=never", "--network=none", "--pid=private",
             "--ipc=private", "--uts=private", "--cgroupns=private", "--userns=keep-id",
             "--user", f"{os.getuid()}:{os.getgid()}", "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "--read-only", "--image-volume=ignore", "--no-healthcheck", "--http-proxy=false", "--systemd=false",
             "--unsetenv-all", "--env", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
             "--hooks-dir", str(hooks), "--log-driver=none", "--timeout", str(timeout),
             "--pids-limit=256", "--memory=4g", "--memory-swap=4g", "--cpus=2",
             "--ulimit", "fsize=268435456:268435456", "--interactive", "--workdir", "/work",
             "--tmpfs", "/home/worker:rw,nosuid,nodev,size=512m,mode=1777", *volumes,
             "--env", "HOME=/home/worker", "--env", f"FLEETWRIGHT_AGENT={agent}",
             "--env", "FLEETWRIGHT_FINAL=/output/final.md", "--env", f"FLEETWRIGHT_PROFILE={profile or ''}",
             "--entrypoint", self.entrypoint, self.image, *args)
        # Inspect the declared binds as well as disabling mounts.conf, which
        # Podman can apply later, when the container starts.
        raw = call(self.binary, "container", "inspect", "--format", "{{json .Mounts}}", name)
        actual = json.loads(raw.stdout)
        if not isinstance(actual, list) or any(not isinstance(mount, dict) for mount in actual):
            raise ValueError("isolated container has unexpected mounts; refusing to start it")
        bind_mounts = [(mount.get("Source"), mount.get("Destination")) for mount in actual
                       if mount.get("Type") == "bind"]
        extra_mounts = [mount for mount in actual if mount.get("Type") != "bind"]
        if (len(bind_mounts) != len(mounts) or dict(bind_mounts) != mounts
                or any(mount.get("Type") != "tmpfs" or mount.get("Destination") != "/home/worker"
                       for mount in extra_mounts)):
            raise ValueError("isolated container has unexpected mounts; refusing to start it")
        return [self.binary, *PODMAN_LOCAL, "start", "--attach", "--interactive", name]


def remove(name, binary=None):
    if not isinstance(name, str) or not CONTAINER.fullmatch(name):
        raise ValueError("invalid isolated container name")
    call(binary or podman(), "rm", "--force", "--ignore", name)


def scratch_usage(*folders, limits=None):
    """Measure live scratch without following links changed by the worker."""
    entries = size = 0
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def measure(folder, parent=None, depth=0):
        nonlocal entries, size
        if depth > 64:
            raise ValueError("isolated scratch exceeds the 64-directory nesting limit")
        try:
            fd = os.open(folder, flags, dir_fd=parent)
        except (FileNotFoundError, NotADirectoryError):
            return
        try:
            with os.scandir(fd) as children:
                for child in children:
                    entries += 1
                    try:
                        info = child.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    size += max(info.st_blocks * 512, info.st_size)
                    if limits and (entries > limits[0] or size > limits[1]):
                        raise ValueError(f"isolated scratch exceeds its {limits[1]}-byte or {limits[0]}-entry limit")
                    if stat.S_ISDIR(info.st_mode):
                        measure(child.name, fd, depth + 1)
        finally:
            os.close(fd)

    for folder in folders:
        measure(folder)
    return entries, size


def scratch_limits(*folders):
    entries, size = scratch_usage(*folders)
    # Transfer measures file contents; scratch also counts disk blocks and
    # directory entries. Leave working space for inputs near the transfer cap.
    return max(MAX_ENTRIES, entries + 1024), max(MAX_RESULT, size + 16 * 1024 * 1024)


def remove_scratch_folder(folder):
    try:
        mode = folder.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        folder.unlink()
        return
    pending = [folder]
    while pending:
        current = pending.pop()
        current.chmod(0o700)
        with os.scandir(current) as children:
            pending.extend(Path(child.path) for child in children if child.is_dir(follow_symlinks=False))
    shutil.rmtree(folder)


def clean_scratch(root):
    for name in SCRATCH_DIRS:
        remove_scratch_folder(root / name)


def wait_bounded(process, out, err, timeout, *, scratch=(), limits=None):
    deadline = time.monotonic() + timeout
    next_check = time.monotonic()
    counts = {}
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ, out)
        streams.register(process.stderr, selectors.EVENT_READ, err)
        while streams.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            if scratch and time.monotonic() >= next_check:
                scratch_usage(*scratch, limits=limits)
                next_check = time.monotonic() + 0.5
            wait = min(remaining, max(0.0, next_check - time.monotonic())) if scratch else remaining
            for key, _ in streams.select(wait):
                data = os.read(key.fd, 65536)
                if not data:
                    streams.unregister(key.fileobj)
                    continue
                counts[key.fd] = counts.get(key.fd, 0) + len(data)
                if counts[key.fd] > MAX_LOG:
                    raise ValueError("isolated worker exceeded the 32 MiB log limit")
                key.data.write(data)
    while True:
        if scratch:
            scratch_usage(*scratch, limits=limits)
        remaining = max(0.0, deadline - time.monotonic())
        try:
            code = process.wait(timeout=min(remaining, 0.5) if scratch else remaining)
        except subprocess.TimeoutExpired:
            if not scratch or remaining <= 0.5:
                raise
        else:
            if scratch:
                scratch_usage(*scratch, limits=limits)
            return code


def shadow_git(metadata, workspace, *args):
    env = {**runtime_env(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_ATTR_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Fleetwright", "GIT_AUTHOR_EMAIL": "worker@invalid",
           "GIT_COMMITTER_NAME": "Fleetwright", "GIT_COMMITTER_EMAIL": "worker@invalid"}
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                             "-c", "core.attributesFile=/dev/null", "--git-dir", str(metadata),
                             "--work-tree", str(workspace), *args], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=120, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"isolated snapshot git {args[0]} failed")
    return result.stdout


def scan(workspace, base=None):
    def fail(error):
        raise error

    entries = {}
    total = count = 0
    for folder, dirs, files in os.walk(workspace, onerror=fail):
        for name in dirs + files:
            count += 1
            if count > MAX_ENTRIES:
                raise ValueError("isolated workspace exceeds the 50,000-entry transfer limit")
            path = Path(folder) / name
            relative = path.relative_to(workspace)
            mode = path.lstat()
            if name.casefold() == ".git":
                raise ValueError("isolated result contains Git metadata")
            if stat.S_ISDIR(mode.st_mode):
                if base is not None and isinstance(base.get(relative), str):
                    raise ValueError("isolated result replaces a symbolic link with a directory")
                continue
            if stat.S_ISLNK(mode.st_mode):
                value = os.readlink(path)
                if base is not None and base.get(relative) != value:
                    raise ValueError("isolated result contains a new or changed symbolic link")
                entries[relative] = value
                if name in dirs:
                    dirs.remove(name)
                continue
            if not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1:
                raise ValueError("isolated result contains a special file or hard link")
            if base is not None and isinstance(base.get(relative), str):
                raise ValueError("isolated result replaces a symbolic link with a regular file")
            total += mode.st_size
            if total > MAX_RESULT:
                raise ValueError("isolated workspace exceeds the 256 MiB transfer limit")
            if name.casefold() in GIT_METADATA:
                value = path.read_bytes()
                if base is not None and base.get(relative) != value:
                    raise ValueError("isolated result changes Git attributes or submodule configuration")
                entries[relative] = value
    if base is not None and any(path.name.casefold() in GIT_METADATA and path not in entries for path in base):
        raise ValueError("isolated result removes Git attributes or submodule configuration")
    return entries


@contextmanager
def snapshot(root, worktree, *, read_paths=None, cleanup=lambda: True):
    workspace, output, metadata, hooks = (root / name for name in SCRATCH_DIRS)

    def exclude(folder, names):
        parent = Path(folder)
        ignored = {".git"} if parent == worktree else set()
        if read_paths is not None:
            for name in names:
                path = parent / name
                relative = path.relative_to(worktree)
                if any(relative.is_relative_to(prefix) for prefix in read_paths):
                    continue
                if (any(prefix.is_relative_to(relative) for prefix in read_paths)
                        and not path.is_symlink() and path.is_dir()):
                    continue
                ignored.add(name)
        return ignored

    try:
        output.mkdir(mode=0o700)
        hooks.mkdir(mode=0o700)
        shutil.copytree(worktree, workspace, symlinks=True, ignore=exclude)
        baseline = scan(workspace)
        shadow_git(metadata, workspace, "init", "--quiet", "--template=")
        shadow_git(metadata, workspace, "add", "--force", "--all", "--", ".")
        shadow_git(metadata, workspace, "commit", "--quiet", "--allow-empty", "-m", "Task input")
        yield workspace, output, hooks, metadata, baseline
    finally:
        if cleanup():
            clean_scratch(root)


def result(root, workspace, output, metadata, baseline, *, write_paths=None):
    scan(workspace, baseline)
    report = output / "final.md"
    try:
        mode = report.lstat()
    except FileNotFoundError:
        raise ValueError("isolated agent did not write /output/final.md") from None
    if not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1 or not 0 < mode.st_size <= MAX_FINAL:
        raise ValueError("isolated final.md must be a nonempty regular file no larger than 256 KiB")
    final = report.read_text(encoding="utf-8")
    if not final.strip():
        raise ValueError("isolated agent produced no final message")
    (root / "final.md").write_text(final, encoding="utf-8")
    shadow_git(metadata, workspace, "add", "--all", "--", ".")
    ignored = shadow_git(metadata, workspace, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    if write_paths is not None:
        paths = shadow_git(metadata, workspace, "diff", "--cached", "--name-only", "--no-renames", "-z")
        for raw in paths.split(b"\0"):
            if raw and not any(PurePosixPath(os.fsdecode(raw)).is_relative_to(prefix) for prefix in write_paths):
                raise ValueError(f"isolated result exceeds write_paths: {os.fsdecode(raw)!r}")
    patch = shadow_git(metadata, workspace, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames")
    if len(patch) > MAX_RESULT:
        raise ValueError("isolated patch exceeds the 256 MiB transfer limit")
    (root / "isolated.patch").write_bytes(patch)
    return patch, [os.fsdecode(name) for name in ignored.split(b"\0") if name]
