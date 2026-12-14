#!/usr/bin/env bash
# Materialize the Flowmory runtime as a self-contained install.
#
# Builds a wheel from the current source, installs it *non-editable* into
# ``$RUNTIME_BASE/app/venv/`` so the installed ``flowmory`` module never imports
# code from the iCloud checkout. Then writes a manifest with the source
# revision and per-file SHA-256 hashes for migration rollback.

set -euo pipefail

# launchd and IDE hosts do not guarantee an interactive shell PATH.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

SCRIPT_PATH="${BASH_SOURCE[0]}"
SCRIPT_DIR="${SCRIPT_PATH%/*}"
if [[ "$SCRIPT_DIR" == "$SCRIPT_PATH" ]]; then
  SCRIPT_DIR="."
fi
SCRIPT_DIR="$(cd "$SCRIPT_DIR" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
RUNTIME_BASE="${RUNTIME_BASE:-$HOME/Library/Application Support/flowmory-runtime}"
APP_DIR="$RUNTIME_BASE/app"
VENV_DIR="$APP_DIR/venv"
WHEEL_ARCHIVE="$APP_DIR/.wheels"
RUNTIME_ID_FILE="$RUNTIME_BASE/runtime-id"
MANIFEST="$APP_DIR/runtime-manifest.json"
BACKUP_DIR="$APP_DIR/backups"

PYTHON_BIN="${PYTHON_BIN:-python3.11}"

echo "== Materialize Flowmory runtime =="
echo "Source : $ROOT_DIR"
echo "Runtime: $RUNTIME_BASE"
echo "Python : $PYTHON_BIN"
echo

if [[ ! -d "$ROOT_DIR" ]] || [[ ! -f "$ROOT_DIR/pyproject.toml" ]]; then
  echo "ERROR: source root must contain pyproject.toml: $ROOT_DIR" >&2
  exit 2
fi

# mkdir is atomic on the runtime filesystem. Do not remove an existing lock:
# it may belong to another installer (or require manual recovery after a kill).
mkdir -p "$APP_DIR"
LOCK_DIR="$APP_DIR/.materialize.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  echo "ERROR: runtime install lock unavailable: $LOCK_DIR" >&2
  exit 6
fi
STAGING_DIR=""
BACKUP_SLOT=""
OLD_VENV=""
WRITER_PATH="$RUNTIME_BASE/bin/flowmory-dream.sh"
WRITER_EXPECTED=""
WRITER_OWNED=""
old_writer=0; new_writer=0
old_venv=0; new_venv=0; old_wheels=0; new_wheels=0
old_manifest=0; new_manifest=0; old_id=0; new_id=0; committed=0
pending_signal=0
check_signal() {
  if [[ "$pending_signal" != 0 ]]; then
    committed=0
    exit "$pending_signal"
  fi
}
# A signal may arrive after mv has renamed a path but before it returns. Keep
# the trap deferred, inspect the two unique paths, then record the move before
# honoring the signal or reporting a failed mv.
move_tracked() {
  local source="$1" target="$2" flag="$3" move_status=0
  check_signal
  if [[ -e "$target" || -L "$target" ]]; then
    echo "ERROR: move destination already exists: $target" >&2
    return 1
  fi
  if mv "$source" "$target"; then :; else move_status=$?; fi
  if [[ ! -e "$source" && ! -L "$source" && ( -e "$target" || -L "$target" ) ]]; then
    printf -v "$flag" '%s' 1
  elif [[ "$move_status" == 0 ]]; then
    echo "ERROR: move did not complete: $source -> $target" >&2
    move_status=1
  fi
  check_signal
  return "$move_status"
}
cleanup() {
  local status=$? failed=0
  trap - EXIT
  trap '' INT TERM
  if [[ "$pending_signal" != 0 ]]; then status="$pending_signal"; committed=0; fi
  if [[ "$committed" == 0 && "$status" != 0 ]]; then
    echo "ERROR: install failed (exit $status); restoring previous runtime" >&2
    if [[ "$new_writer" == 1 ]]; then
      # Restore only the stub this transaction published. Preserve external
      # edits or path replacements and report that manual recovery is needed.
      if [[ -f "$WRITER_PATH" && ! -L "$WRITER_PATH" && "$WRITER_PATH" -ef "$WRITER_OWNED" ]] && cmp -s "$WRITER_PATH" "$WRITER_EXPECTED"; then
        mv "$WRITER_PATH" "$STAGING_DIR/failed-dream-writer" || failed=1
      else
        echo "ERROR: legacy writer changed during install; preserving $WRITER_PATH" >&2
        failed=1
      fi
    fi
    if [[ "$old_writer" == 1 ]]; then
      [[ ! -e "$WRITER_PATH" && ! -L "$WRITER_PATH" ]] && mv "$BACKUP_SLOT/dream-writer" "$WRITER_PATH" || failed=1
    fi
    if [[ "$new_id" == 1 ]]; then mv "$RUNTIME_ID_FILE" "$STAGING_DIR/failed-runtime-id" || failed=1; fi
    if [[ "$old_id" == 1 ]]; then [[ ! -e "$RUNTIME_ID_FILE" && ! -L "$RUNTIME_ID_FILE" ]] && mv "$BACKUP_SLOT/runtime-id" "$RUNTIME_ID_FILE" || failed=1; fi
    if [[ "$new_manifest" == 1 ]]; then mv "$MANIFEST" "$STAGING_DIR/failed-manifest.json" || failed=1; fi
    if [[ "$old_manifest" == 1 ]]; then [[ ! -e "$MANIFEST" && ! -L "$MANIFEST" ]] && mv "$BACKUP_SLOT/runtime-manifest.json" "$MANIFEST" || failed=1; fi
    if [[ "$new_wheels" == 1 ]]; then mv "$WHEEL_ARCHIVE" "$STAGING_DIR/failed-wheels" || failed=1; fi
    if [[ "$old_wheels" == 1 ]]; then [[ ! -e "$WHEEL_ARCHIVE" && ! -L "$WHEEL_ARCHIVE" ]] && mv "$BACKUP_SLOT/wheels" "$WHEEL_ARCHIVE" || failed=1; fi
    if [[ "$new_venv" == 1 ]]; then mv "$VENV_DIR" "$STAGING_DIR/failed-venv" || failed=1; fi
    if [[ "$old_venv" == 1 ]]; then [[ ! -e "$VENV_DIR" && ! -L "$VENV_DIR" ]] && mv "$OLD_VENV" "$VENV_DIR" || failed=1; fi
    if [[ "$failed" == 1 ]]; then
      echo "ERROR: rollback incomplete; inspect $STAGING_DIR and $BACKUP_SLOT" >&2
    elif [[ -n "$STAGING_DIR" ]]; then
      echo "Rollback completed; diagnostic files retained at $STAGING_DIR" >&2
    fi
  elif [[ "$committed" == 1 && -n "$STAGING_DIR" ]]; then
    rm -rf "$STAGING_DIR" || echo "WARNING: could not remove own staging directory: $STAGING_DIR" >&2
  fi
  rmdir "$LOCK_DIR" || echo "WARNING: could not remove own lock: $LOCK_DIR" >&2
  exit "$status"
}
trap cleanup EXIT
trap 'pending_signal=130' INT
trap 'pending_signal=143' TERM
STAGING_DIR="$(mktemp -d "$APP_DIR/.staging.XXXXXXXX")"
WHEEL_DIR="$STAGING_DIR/wheels"
mkdir -p "$WHEEL_DIR" "$BACKUP_DIR"
BACKUP_SLOT="$(mktemp -d "$BACKUP_DIR/install-XXXXXXXX")"
if [[ -d "$WHEEL_ARCHIVE" ]]; then
  cp -R "$WHEEL_ARCHIVE/." "$WHEEL_DIR/"
fi

# 1. Build a wheel from the source tree, or consume an already audited local
# wheel when the build environment is intentionally offline.
WHEEL_FILE="${FLOWMORY_WHEEL_FILE:-}"
if [[ -n "$WHEEL_FILE" ]]; then
  if [[ ! -f "$WHEEL_FILE" ]]; then
    echo "ERROR: FLOWMORY_WHEEL_FILE does not exist: $WHEEL_FILE" >&2
    exit 2
  fi
  AUDITED_WHEEL="$WHEEL_FILE"
  WHEEL_NAME="$(basename "$AUDITED_WHEEL")"
  WHEEL_TARGET="$WHEEL_DIR/$WHEEL_NAME"
  mkdir -p "$WHEEL_DIR"
  AUDITED_WHEEL_ABS="$(cd "$(dirname "$AUDITED_WHEEL")" && pwd)/$WHEEL_NAME"
  if [[ "$AUDITED_WHEEL_ABS" != "$WHEEL_TARGET" ]]; then
    cp "$AUDITED_WHEEL_ABS" "$WHEEL_TARGET"
  fi
  WHEEL_FILE="$WHEEL_TARGET"
  echo ">> using audited wheel: $AUDITED_WHEEL"
  echo ">> archived wheel on success: $WHEEL_ARCHIVE/$WHEEL_NAME"
else
  BUILD_DIR="$STAGING_DIR/build"
  mkdir -p "$BUILD_DIR"
  echo ">> building frontend"
  ( cd "$ROOT_DIR" && npm --prefix web ci && npm --prefix web run build )
  echo ">> building wheel"
  if command -v uv >/dev/null 2>&1; then
    ( cd "$ROOT_DIR" && uv build --wheel --out-dir "$BUILD_DIR" >/dev/null )
  else
    ( cd "$ROOT_DIR" && "$PYTHON_BIN" -m pip wheel --no-deps --no-build-isolation -w "$BUILD_DIR" . >/dev/null )
  fi
  WHEEL_FILE="$(ls -1 "$BUILD_DIR"/*.whl | head -n1)"
  cp "$WHEEL_FILE" "$WHEEL_DIR/"
  WHEEL_FILE="$WHEEL_DIR/$(basename "$WHEEL_FILE")"
fi
if [[ -z "$WHEEL_FILE" ]]; then
  echo "ERROR: wheel build produced no output" >&2
  exit 3
fi

# 2. Stage a fresh venv and install the wheel non-editable.
echo ">> creating fresh venv"
"$PYTHON_BIN" -m venv "$STAGING_DIR/venv"
echo ">> installing wheel and declared dependencies"
if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$STAGING_DIR/venv/bin/python" "$WHEEL_FILE[backup]"
else
  "$STAGING_DIR/venv/bin/python" -m pip install --quiet "$WHEEL_FILE[backup]"
fi

# 3. Sanity check: import must not bring iCloud on sys.path.
echo ">> import probe"
PROBE_JSON="$("$STAGING_DIR/venv/bin/python" -I -c '
import json, flowmory, sys
import flowmory.cli, cryptography, keyring
from importlib.resources import files
from flowmory.backup import encrypt_bytes, decrypt_bytes
web = files("flowmory.resources").joinpath("web")
assert web.joinpath("index.html").is_file(), "wheel is missing the built frontend"
assert web.joinpath("Flowmory-Recovery.html").is_file(), "wheel is missing offline recovery"
assert any(p.name.endswith(".js") for p in web.joinpath("assets").iterdir()), "wheel is missing frontend JavaScript"
key, sample = bytes(range(32)), b"flowmory-install-probe"
assert decrypt_bytes(encrypt_bytes(sample, key), key) == sample
print(json.dumps({
    "module": flowmory.__file__,
    "icloud_on_path": [p for p in sys.path if "Mobile Documents" in p],
    "web": str(web),
    "backup_roundtrip": True,
}))
')"
if echo "$PROBE_JSON" | grep -q "Mobile Documents"; then
  echo "ERROR: runtime still imports iCloud: $PROBE_JSON" >&2
  exit 4
fi
echo "$PROBE_JSON" | sed 's/^/   /'

# 4. Atomic swap into the real app/ directory.
mkdir -p "$RUNTIME_BASE"
if [[ -e "$VENV_DIR" || -L "$VENV_DIR" ]]; then
  OLD_VENV="$(mktemp -d "$BACKUP_DIR/venv-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX")"
  rmdir "$OLD_VENV"
  move_tracked "$VENV_DIR" "$OLD_VENV" old_venv
fi
move_tracked "$STAGING_DIR/venv" "$APP_DIR/venv" new_venv

# Console scripts generated inside the staging directory keep its absolute
# shebang. Reinstall the already-built local wheel from the final venv so
# ``bin/flowmory`` points at the runtime path that will actually be retained.
echo ">> rebinding console scripts to final venv"
"$APP_DIR/venv/bin/python" -m pip install --quiet --no-deps --force-reinstall "$WHEEL_FILE"

# The pre-swap probe proves the staged environment; this probe proves the
# retained environment and is the one recorded in the runtime manifest.
echo ">> final import probe"
PROBE_JSON="$("$APP_DIR/venv/bin/python" -I -c '
import json, flowmory, sys
import flowmory.cli, cryptography, keyring
from importlib.resources import files
from flowmory.backup import encrypt_bytes, decrypt_bytes
web = files("flowmory.resources").joinpath("web")
assert web.joinpath("index.html").is_file(), "wheel is missing the built frontend"
assert web.joinpath("Flowmory-Recovery.html").is_file(), "wheel is missing offline recovery"
assert any(p.name.endswith(".js") for p in web.joinpath("assets").iterdir()), "wheel is missing frontend JavaScript"
key, sample = bytes(range(32)), b"flowmory-install-probe"
assert decrypt_bytes(encrypt_bytes(sample, key), key) == sample
print(json.dumps({
    "module": flowmory.__file__,
    "icloud_on_path": [p for p in sys.path if "Mobile Documents" in p],
    "web": str(web),
    "backup_roundtrip": True,
}))
')"
if echo "$PROBE_JSON" | grep -q "Mobile Documents"; then
  echo "ERROR: final runtime still imports iCloud: $PROBE_JSON" >&2
  exit 5
fi

# 5. Compute SHA-256 manifest and source revision.
SOURCE_REV="$(git -C "$ROOT_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
SOURCE_DIRTY="$(git -C "$ROOT_DIR" status --porcelain 2>/dev/null | shasum -a 256 | awk '{print $1}' || echo unknown)"
RUNTIME_ID="runtime-$(date -u +%Y%m%dT%H%M%SZ)-$(printf '%s' "$SOURCE_REV" | head -c 8)"

# 6. Capture per-file SHA-256 for the canonical code set.
MANIFEST_HASHES="$(cd "$ROOT_DIR" && {
  find flowmory adapters -type f -name '*.py' -print0 2>/dev/null
  find flowmory adapters -type f -name '*.toml' -print0 2>/dev/null
  find flowmory adapters -type f -name '*.json' -print0 2>/dev/null
  find flowmory integrations -type f \( -name '*.js' -o -name '*.ts' -o -name '*.zsh' \) -print0 2>/dev/null
} | sort -z | xargs -0 shasum -a 256 | awk '{print $1"  "$2}')"

printf '%s\n' "$MANIFEST_HASHES" | "$PYTHON_BIN" "$ROOT_DIR/scripts/write-runtime-manifest.py" \
  --output "$STAGING_DIR/runtime-manifest.json" \
  --runtime-id "$RUNTIME_ID" \
  --source-revision "$SOURCE_REV" \
  --source-dirty-hash "$SOURCE_DIRTY" \
  --source-root "$ROOT_DIR" \
  --runtime-root "$APP_DIR" \
  --python "$(command -v "$PYTHON_BIN" || echo unknown)" \
  --wheel "$(basename "$WHEEL_FILE")" \
  --import-probe "$PROBE_JSON"

echo "$RUNTIME_ID" > "$STAGING_DIR/runtime-id"

# Publish only after all probes and manifest generation succeed. Each completed
# rename is tracked so a later failure can restore every previous component.
if [[ -e "$WHEEL_ARCHIVE" || -L "$WHEEL_ARCHIVE" ]]; then
  move_tracked "$WHEEL_ARCHIVE" "$BACKUP_SLOT/wheels" old_wheels
fi
move_tracked "$WHEEL_DIR" "$WHEEL_ARCHIVE" new_wheels
if [[ -e "$MANIFEST" || -L "$MANIFEST" ]]; then
  move_tracked "$MANIFEST" "$BACKUP_SLOT/runtime-manifest.json" old_manifest
fi
move_tracked "$STAGING_DIR/runtime-manifest.json" "$MANIFEST" new_manifest
if [[ -e "$RUNTIME_ID_FILE" || -L "$RUNTIME_ID_FILE" ]]; then
  move_tracked "$RUNTIME_ID_FILE" "$BACKUP_SLOT/runtime-id" old_id
fi
move_tracked "$STAGING_DIR/runtime-id" "$RUNTIME_ID_FILE" new_id

# Keep the historical dream LaunchAgent rollback-safe but unable to create a
# second writer if an old plist is ever loaded again. This changes only the
# local runtime script; it does not load, unload, or edit launchd plists.
if [[ "${FLOWMORY_RETIRE_LEGACY_DREAM_WRITER:-1}" == "1" ]]; then
  check_signal
  # Generate the compatibility entrypoint in our private staging directory.
  # The legacy helper must not mutate the active writer outside this transaction.
  RETIRE_ROOT="$STAGING_DIR/legacy-runtime"
  mkdir -p "$RETIRE_ROOT/bin"
  if [[ -e "$WRITER_PATH" || -L "$WRITER_PATH" ]]; then
    cp -p "$WRITER_PATH" "$RETIRE_ROOT/bin/flowmory-dream.sh"
    cp -p "$RETIRE_ROOT/bin/flowmory-dream.sh" "$RETIRE_ROOT/prior-writer"
  fi
  if ! "$ROOT_DIR/scripts/retire-legacy-dream-writer.sh" "$RETIRE_ROOT"; then
    echo "ERROR: retiring the legacy writer failed" >&2
    exit 7
  fi
  check_signal
  WRITER_EXPECTED="$RETIRE_ROOT/expected-writer"
  cp -p "$RETIRE_ROOT/bin/flowmory-dream.sh" "$WRITER_EXPECTED"
  WRITER_OWNED="$RETIRE_ROOT/owned-writer"
  ln "$RETIRE_ROOT/bin/flowmory-dream.sh" "$WRITER_OWNED"
  mkdir -p "$RUNTIME_BASE/bin"
  if [[ -f "$RETIRE_ROOT/prior-writer" ]]; then
    if ! cmp -s "$WRITER_PATH" "$RETIRE_ROOT/prior-writer"; then
      echo "ERROR: legacy writer changed during install; preserving $WRITER_PATH" >&2
      exit 7
    fi
    # Retain the historical backup location as well as the transaction snapshot.
    mkdir -p "$RUNTIME_BASE/backups/legacy-writers"
    WRITER_BACKUP="$(mktemp "$RUNTIME_BASE/backups/legacy-writers/flowmory-dream.sh.XXXXXXXX.bak")"
    cp -p "$RETIRE_ROOT/prior-writer" "$WRITER_BACKUP"
    move_tracked "$WRITER_PATH" "$BACKUP_SLOT/dream-writer" old_writer
  fi
  move_tracked "$RETIRE_ROOT/bin/flowmory-dream.sh" "$WRITER_PATH" new_writer
fi
check_signal
committed=1
check_signal

echo
echo "OK: runtime_id=$RUNTIME_ID"
echo "OK: manifest=$MANIFEST"
echo "OK: rollback_versions=$(find "$BACKUP_DIR" -maxdepth 1 -type d -name 'venv-*' 2>/dev/null | wc -l | tr -d ' ')"
echo "OK: flowmory=$(echo "$PROBE_JSON" | python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["module"])')"
