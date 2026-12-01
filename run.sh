#!/usr/bin/env bash
# Start the Lokingual GUI. Creates the virtual environment on first run.
#   ./run.sh          start the GUI
#   ./run.sh --cli …  run the command line tool instead, e.g. ./run.sh --cli status rimworld
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

if [[ ! -x .venv/bin/python ]]; then
  echo "First start: setting up the virtual environment (needs ~700 MB, one time only)…"
  if command -v uv >/dev/null 2>&1; then
    uv venv -q .venv
    uv pip install -q -p .venv -e ".[gui]"
  else
    python3 -m venv .venv
    .venv/bin/pip install -q -e ".[gui]"
  fi
fi

if [[ "${1:-}" == "--cli" ]]; then
  shift
  exec .venv/bin/lokingual "$@"
fi
exec .venv/bin/lokingual-gui "$@"
