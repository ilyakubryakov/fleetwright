"""JSON and atomic writes for per-user state shared by independent helpers."""
import json
import os
from pathlib import Path
import stat
import tempfile

from .config import state_dir


def initialize_cli():
    """Keep new files private and tighten existing state without creating it on reads."""
    os.umask(0o077)
    root = state_dir()
    try:
        mode = root.stat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(f"state path is not a directory: {root}")
    if stat.S_IMODE(mode) != 0o700:
        root.chmod(0o700)


def atomic_write(path, data, *, replace=True, mode=None, parent_mode=0o700,
                 fsync=False, fsync_parent=False, encoding='utf-8'):
    """Publish a complete file, private by default. None skips parent creation."""
    path = Path(path)
    if isinstance(data, str):
        data = data.encode(encoding)
    if parent_mode is not None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=parent_mode)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            if fsync or fsync_parent:
                stream.flush()
                os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
        if fsync_parent:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_json(path, default=None, *, value_type=None, encoding=None):
    """Return the caller's fallback on an unreadable or malformed state file."""
    try:
        value = json.loads(Path(path).read_text(encoding=encoding))
    except (OSError, ValueError):
        return default
    return value if value_type is None or isinstance(value, value_type) else default


def write_json(path, value, *, newline=False, ensure_ascii=True, indent=None,
               separators=None, allow_nan=True, **write_options):
    """Keep JSON formatting separate from file publication and durability."""
    text = json.dumps(value, ensure_ascii=ensure_ascii, indent=indent,
                      separators=separators, allow_nan=allow_nan)
    atomic_write(path, text + ('\n' if newline else ''), **write_options)
