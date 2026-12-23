#!/usr/bin/env bash
# Start the Lokingual GUI. Creates the virtual environment on first run.
#   ./run.sh          start the GUI
#   ./run.sh --cli …  run the command line tool instead, e.g. ./run.sh --cli status rimworld
set -euo pipefail
SCRIPT_PATH="$(readlink -f "$0")"
cd "$(dirname "$SCRIPT_PATH")"

# Written only after a successful install so interrupted setups and pyproject updates retry.
STAMP=".venv/.lokingual-installed"

install_packages() {
  if command -v uv >/dev/null 2>&1; then
    uv pip install -q -p .venv -e ".[gui]"
    return $?
  fi
  if .venv/bin/python -m pip install -q -e ".[gui]"; then
    return 0
  fi
  if [[ ! -x .venv/bin/pip ]] && ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    echo "Error: .venv has no pip (created with uv) and uv was not found. Install uv or run '.venv/bin/python -m ensurepip'." >&2
  fi
  return 1
}

if [[ ! -x .venv/bin/python || ! -f "$STAMP" || pyproject.toml -nt "$STAMP" ]]; then
  had_app=0
  if [[ -f .venv/bin/lokingual-gui ]]; then
    had_app=1
  fi
  if [[ ! -x .venv/bin/python ]]; then
    echo "First start: setting up the virtual environment (needs ~700 MB, one time only)…"
    if command -v uv >/dev/null 2>&1; then
      uv venv -q .venv
    else
      python3 -m venv .venv
    fi
  elif [[ "$had_app" -eq 1 ]]; then
    echo "Updating the virtual environment…" >&2
  else
    echo "Finishing virtual environment setup…" >&2
  fi
  if install_packages; then
    : >"$STAMP"
  elif [[ "$had_app" -eq 1 ]]; then
    echo "Warning: could not update the virtual environment; starting the existing installation." >&2
  else
    exit 1
  fi
fi

if [[ "${1:-}" == "--cli" ]]; then
  shift
  exec .venv/bin/lokingual "$@"
fi

quote_desktop_exec() {
  local path="$1" out="" ch i
  if [[ ! "$path" =~ [^A-Za-z0-9_./:@+-] ]]; then
    printf '%s' "$path"
    return
  fi
  for (( i = 0; i < ${#path}; i++ )); do
    ch="${path:i:1}"
    case "$ch" in
      '\') out+='\\\\' ;;
      '"') out+='\\"' ;;
      '`') out+='\\`' ;;
      '$') out+='\\$' ;;
      '%') out+='%%' ;;
      *)   out+="$ch" ;;
    esac
  done
  printf '"%s"' "$out"
}

install_desktop_entry() {
  [[ "$(uname -s 2>/dev/null || true)" == "Linux" ]] || return 0
  [[ -n "${HOME:-}" && -w "$HOME" ]] || return 0
  [[ "$SCRIPT_PATH" != *$'\n'* ]] || return 0
  local icon_src="src/lokingual/gui/resources/lokingual.svg"
  [[ -f "$icon_src" ]] || return 0

  local data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
  local hicolor_dir="$data_home/icons/hicolor"
  local icon_dir="$hicolor_dir/scalable/apps"
  local icon_dest="$icon_dir/lokingual.svg"
  local apps_dir="$data_home/applications"
  local desktop_dest="$apps_dir/lokingual.desktop"

  local tmp_desktop=""
  tmp_desktop="$(mktemp 2>/dev/null)" || return 0
  local exec_cmd
  exec_cmd="$(quote_desktop_exec "$SCRIPT_PATH")"
  if ! printf '%s\n' \
    "[Desktop Entry]" \
    "Type=Application" \
    "Name=Lokingual" \
    "Comment=Translate game mods with LLMs" \
    "Exec=$exec_cmd" \
    "Icon=lokingual" \
    "Terminal=false" \
    "Categories=Utility;Development;" \
    "StartupWMClass=lokingual" \
    "StartupNotify=true" >"$tmp_desktop" 2>/dev/null; then
    rm -f "$tmp_desktop" 2>/dev/null || true
    return 0
  fi

  local tmp_icon=""
  tmp_icon="$(mktemp 2>/dev/null)" || { rm -f "$tmp_desktop" 2>/dev/null || true; return 0; }
  if ! cp "$icon_src" "$tmp_icon" 2>/dev/null; then
    rm -f "$tmp_desktop" "$tmp_icon" 2>/dev/null || true
    return 0
  fi

  local updated=0
  if ! cmp -s "$tmp_icon" "$icon_dest" 2>/dev/null; then
    if mkdir -p "$icon_dir" 2>/dev/null && cp "$tmp_icon" "$icon_dest" 2>/dev/null; then
      chmod 0644 "$icon_dest" 2>/dev/null || true
      updated=1
    fi
  fi
  if ! cmp -s "$tmp_desktop" "$desktop_dest" 2>/dev/null; then
    if mkdir -p "$apps_dir" 2>/dev/null && cp "$tmp_desktop" "$desktop_dest" 2>/dev/null; then
      chmod 0644 "$desktop_dest" 2>/dev/null || true
      updated=1
    fi
  fi

  rm -f "$tmp_desktop" "$tmp_icon" 2>/dev/null || true

  if [[ "$updated" -eq 1 ]]; then
    if command -v update-desktop-database >/dev/null 2>&1; then
      update-desktop-database "$apps_dir" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
      gtk-update-icon-cache -q -t "$hicolor_dir" >/dev/null 2>&1 || true
    fi
    echo "Installed launcher entry: $desktop_dest"
  fi
}

install_desktop_entry
exec .venv/bin/lokingual-gui "$@"
