"""Private credentials for trusted owner-side relays. No token is returned to the CLI."""
import hashlib
import hmac
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import unicodedata

from .config import path, read_settings, settings, state_dir

ASK_ID = re.compile(r"[0-9a-f]{16}")
TOKEN = re.compile(r"[0-9a-f]{48}")
REF = re.compile(r"[0-9a-f]{16}")
MAX_TEXT = 1500


def clean(text, maximum):
    # Terminal line breaks must never submit a second input.
    return "".join(" " if char in "\n\r\t" or unicodedata.category(char) in {"Zl", "Zp"} else char
                   for char in text if char in "\n\r\t" or unicodedata.category(char)[0] != "C").strip()[:maximum]


def secret_dir():
    return path(settings().get("ask", {}).get("secret_dir", state_dir() / "ask-private"))


def credential(ask_id, *, create=False, directory=None):
    if not ASK_ID.fullmatch(ask_id):
        raise ValueError("invalid ask ID")
    root = directory if directory is not None else secret_dir()
    if create:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
    metadata = root.stat()
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o700 or metadata.st_uid != os.getuid():
        raise ValueError("ask secret directory must be owned by this account with mode 0700")
    return root / ask_id


def read_credential(ask_id, *, directory=None):
    fd = os.open(credential(ask_id, directory=directory), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="ascii") as handle:
        metadata = os.fstat(handle.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_uid != os.getuid()):
            raise ValueError("ask credential must be a private regular file")
        token, digest = handle.read(120).split()
    if not TOKEN.fullmatch(token) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid ask credential")
    return token, digest


def token_ref(token):
    """Opaque Telegram button reference. It is not accepted as a token by agent-ask."""
    return hashlib.sha256(("ask-ref:" + token).encode("ascii")).hexdigest()[:16]


def relay(executable, ask_id, *, option=None, text=None, ref=None, channel):
    """Trusted UI/daemon API, not an unauthenticated command-line transport."""
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    config = read_settings(home / ".config/fleetwright/config.toml")

    def account_path(value):
        value = str(value)
        if value == "~":
            return home
        if value.startswith("~/"):
            return (home / value[2:]).resolve()
        return (home / Path(value).expanduser()).resolve()

    state = account_path(config.get("state_dir", home / ".local/state/fleetwright"))
    directory = account_path(config.get("ask", {}).get("secret_dir", state / "ask-private"))
    token, _ = read_credential(ask_id, directory=directory)
    if ref is not None and (not REF.fullmatch(ref) or not hmac.compare_digest(token_ref(token), ref)):
        raise ValueError("stale ask button")
    choice = ["--option", str(option)] if option is not None else ["--text", "-"]
    return subprocess.run([sys.executable, "-I", str(executable), "answer", ask_id, *choice,
                           "--token", "-", "--channel", channel],
                          input=token + "\n" + (text or ""), text=True, capture_output=True,
                          timeout=45, cwd=home, env={k: v for k, v in os.environ.items() if k != "FLEETWRIGHT_ASK_TEST"})
