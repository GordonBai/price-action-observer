#!/bin/sh
# Bootstrap this checkout on macOS or Linux.
set -eu
cd -- "$(dirname -- "$0")"

if [ "$#" -gt 1 ]; then
    echo 'Usage: ./setup-venv.sh [python-executable]' >&2
    exit 2
fi

if [ ! -f .venv/pyvenv.cfg ]; then
    base_python=${1:-python3}
    "$base_python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11 or newer is required.")'
    "$base_python" -m venv .venv
fi

.venv/bin/python -m pip --require-virtualenv install -r requirements.txt
echo 'Ready. Run .venv/bin/python -m pa_lens --help or activate with: . .venv/bin/activate'
