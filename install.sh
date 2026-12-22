#!/bin/sh
# Install user-local symlinks and hourly jobs without elevated privileges.
set -eu
root=$(CDPATH='' cd "$(dirname "$0")" && pwd -P)
if ! command -v python3 >/dev/null 2>&1; then
    echo 'Missing: Python 3.11+ (python3).' >&2
    exit 1
fi
python3 -c 'import sys; sys.version_info >= (3, 11) or sys.exit("Python 3.11+ is required. Put a newer python3 on PATH.")'
exec python3 -B "$root/lib/fleetwright/installer.py" "$@"
