"""Local routing preferences for a machine or a canonical project."""

import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

from .files import atomic_write

WORKERS = ("claude", "codex", "agy")
FIELDS = {"profiles", "reserves", "reviewers", "timeout"}


def path(project=None):
    root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    folder = root / "fleetwright/routing"
    key = hashlib.sha256(os.fsencode(project)).hexdigest() if project is not None else "machine"
    target = folder / f"{key}.json"
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{target}: routing preference resolves outside the config directory")
    return target


def read(target):
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or data.keys() - FIELDS:
        raise ValueError(f"{target}: invalid routing preferences")
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict) or any(
        worker not in WORKERS or not isinstance(profile, str) or not profile.strip()
        or not profile.isprintable() for worker, profile in profiles.items()
    ):
        raise ValueError(f"{target}: invalid worker profiles")
    for name in ("reserves", "reviewers"):
        workers = data.get(name, [])
        if not isinstance(workers, list) or any(worker not in WORKERS for worker in workers):
            raise ValueError(f"{target}: invalid {name}")
        if len(set(workers)) != len(workers):
            raise ValueError(f"{target}: duplicate {name}")
    if "timeout" in data and (type(data["timeout"]) is not int or data["timeout"] < 1):
        raise ValueError(f"{target}: timeout must be a positive number of seconds")
    return data


def effective(project=None):
    machine = read(path())
    local = read(path(project)) if project is not None else {}
    config = {**machine, **local}
    config["profiles"] = {**machine.get("profiles", {}), **local.get("profiles", {})}
    sources = {key: "Project" if key in local else "Machine" for key in machine.keys() | local.keys()}
    if "profiles" in sources:
        sources["profiles"] = {worker: "Project" if worker in local.get("profiles", {}) else "Machine"
                               for worker in config["profiles"]}
    return {"settings": config, "sources": sources}


@contextmanager
def locked(target):
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(target.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def update(project, args):
    target = path(project)
    if args.reset:
        if args.dry_run:
            return {"target": str(target), "settings": {}}
        with locked(target):
            target.unlink(missing_ok=True)
        return effective(project)
    changes = {name: getattr(args, name) for name in ("reserves", "reviewers", "timeout")
               if getattr(args, name) is not None}
    reset_fields = set(args.clear or [])
    values = args.profile or []
    if not changes and not reset_fields and not values:
        return effective(project)
    if changes.keys() & reset_fields or (values and "profiles" in reset_fields):
        raise ValueError("a routing setting cannot be edited and cleared together")
    for name in ("reserves", "reviewers"):
        if name in changes and len(set(changes[name])) != len(changes[name]):
            raise ValueError(f"duplicate {name}")
    if "timeout" in changes and changes["timeout"] < 1:
        raise ValueError("timeout must be a positive number of seconds")
    profiles = {}
    for entry in values:
        worker, _, profile = entry.partition("=")
        if worker not in WORKERS or not profile.strip() or not profile.isprintable():
            raise ValueError("worker profiles use WORKER=PROFILE")
        profiles[worker] = profile

    def apply(current):
        changed = {key: value for key, value in current.items() if key not in reset_fields}
        if profiles:
            changed["profiles"] = {**changed.get("profiles", {}), **profiles}
        return {**changed, **changes}

    if args.dry_run:
        return {"target": str(target), "settings": apply(read(target))}
    with locked(target):
        atomic_write(target, json.dumps(apply(read(target)), indent=2) + "\n", mode=0o600)
    return effective(project)
