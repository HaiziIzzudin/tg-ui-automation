#!/bin/sh
# Copy the allowlisted cleanup-only Termux bundle from this checkout.
# It copies local files only; it never fetches or installs packages.
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if command -v python3 >/dev/null 2>&1; then
    python=python3
elif command -v python >/dev/null 2>&1; then
    python=python
else
    echo "Python is needed to copy the cleanup files. See the Termux setup guide." >&2
    exit 1
fi

if [ "$#" -eq 0 ]; then
    exec "$python" "$here/bundle.py" install
fi
exec "$python" "$here/bundle.py" install "$@"
