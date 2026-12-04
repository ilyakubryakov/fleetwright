"""Optional, argv-only hooks for local integrations."""
import json
import os
import subprocess


def command_argv(command, key):
    if not isinstance(command, list) or not all(isinstance(arg, str) and arg and '\0' not in arg for arg in command):
        raise ValueError(f"{key} must be an array of nonempty argument strings")
    return [os.path.expanduser(arg) if arg.startswith("~/") else arg for arg in command]


def is_busy(command, cwd=None):
    argv = command_argv(command, "busy_command")
    if not argv:
        return False
    try:
        result = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("could not run busy_command") from error
    if result.returncode not in (0, 1):
        raise ValueError(f"busy_command exited {result.returncode} (expected 0 or 1)")
    return result.returncode == 0


def deliver(argv, payload, *, timeout, env=None, cwd=None):
    """Keep payload and hook output out of argv and out of parent logs."""
    argv = command_argv(argv, "notification command")
    if not argv:
        return False
    try:
        return subprocess.run(argv, input=json.dumps(payload, ensure_ascii=False),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              text=True, timeout=timeout, env=env, cwd=cwd).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
