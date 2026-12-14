#!/bin/sh
# Stable user-facing entrypoint for a user's local `flowmory` command.
#
# The editable .venv script can fail to import the package when the repo lives
# under iCloud paths with spaces. This wrapper runs from the repo root so the
# source tree is always importable.

set -eu

ROOT="${FLOWMORY_ROOT:-$HOME/Library/Application Support/flowmory-runtime/flowmory}"
PYTHON_BIN="${FLOWMORY_PYTHON:-$HOME/Library/Application Support/flowmory-runtime/app/venv/bin/python}"
if [ ! -x "$PYTHON_BIN" ]; then
  printf '%s\n' "flowmory runtime is not installed: $PYTHON_BIN" >&2
  exit 2
fi
exec env FLOWMORY_ROOT="$ROOT" "$PYTHON_BIN" -I -m flowmory.cli "$@"
