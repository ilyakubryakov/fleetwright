#!/bin/sh
# Install user-local symlinks and hourly jobs without elevated privileges.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
if ! command -v python3 >/dev/null 2>&1; then
    echo 'Missing: Python 3.11+ (python3).' >&2
    exit 1
fi
exec python3 "$root/lib/fleetwright/installer.py" "$@"
