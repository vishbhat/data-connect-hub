#!/usr/bin/env bash
# Run the opt-in RHOAI DataScienceCluster integration suite.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv"
VENV_PYTHON="$VENV_DIR/bin/python3"
VENV_PYTEST="$VENV_DIR/bin/pytest"

if [[ ! -d "$VENV_DIR" ]]; then
    python3 -m venv "$VENV_DIR"
fi

"$VENV_PYTHON" -m pip install --quiet \
    -e "$REPO_ROOT/sdk/python[flight]" \
    -e "$SCRIPT_DIR"

cd "$SCRIPT_DIR"
exec "$VENV_PYTEST" tests/rhoai --rhoai -v "$@"
