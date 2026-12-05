#!/bin/sh
# Launch from this checkout without embedding a user's computer path.
cd -- "$(dirname -- "$0")" || exit 1
if [ -n "${PA_OBSERVER_PYTHON:-}" ]; then
    PYTHON="$PA_OBSERVER_PYTHON"
elif [ -x .venv/bin/python ]; then
    PYTHON=.venv/bin/python
else
    echo 'Project .venv is missing. Run ./setup-venv.sh in the checkout, then reopen this launcher.' >&2
    exit 1
fi
exec "$PYTHON" -m pa_lens wizard
