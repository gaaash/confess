#!/usr/bin/env sh
# Install confess so it can be run with:
#   confess          - start the game finder
#   confess config   - select and edit config files
#   confess test     - check domains, APIs, and main config
#
# Works in Termux (Android) and on regular Linux/macOS.
# Can be run from the repo (sh install.sh) or piped directly:
#   curl -fsSL https://raw.githubusercontent.com/gaaash/confess/master/install.sh | sh

set -eu
if (set -o pipefail) 2>/dev/null; then
  set -o pipefail
fi

log() {
  printf '[confess] %s\n' "$*"
}

die() {
  printf '[confess] error: %s\n' "$*" >&2
  exit 1
}

IS_TERMUX=false
case "${PREFIX:-}:${TERMUX_VERSION:-}" in
  *com.termux*|*termux*)
    IS_TERMUX=true
    ;;
esac

# Locate this script's directory even when piped into sh/bash.
if [ -n "${BASH_SOURCE:-}" ]; then
  script_path="$BASH_SOURCE"
else
  script_path="$0"
fi
if [ -f "$script_path" ]; then
  SCRIPT_DIR="$(cd -- "$(dirname -- "$script_path")" >/dev/null 2>&1 && pwd -P)"
else
  SCRIPT_DIR="$(pwd -P)"
fi
APP_DIR="$SCRIPT_DIR"

# --- Bootstrap source files when run via curl | sh --------------------------
if [ ! -f "$APP_DIR/src/main.py" ] \
  || [ ! -f "$APP_DIR/sample-config.json" ] \
  || [ ! -f "$APP_DIR/requirements.txt" ] \
  || [ ! -f "$APP_DIR/src/config_cli.py" ]; then
  CONFESS_DIR="${CONFESS_HOME:-$HOME/confess}"
  log "Source files not found; downloading confess into $CONFESS_DIR..."

  if $IS_TERMUX; then
    boot_packages=""
    add_boot_pkg() {
      case " $boot_packages " in
        *" $1 "*) ;;
        *) boot_packages="${boot_packages:+$boot_packages }$1" ;;
      esac
    }
    if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
      add_boot_pkg curl
    fi
    if ! command -v tar >/dev/null 2>&1; then
      add_boot_pkg tar
    fi
    if [ -n "$boot_packages" ]; then
      command -v pkg >/dev/null 2>&1 || die "pkg command not found; run this inside Termux."
      # shellcheck disable=SC2086
      pkg update -y || true
      # shellcheck disable=SC2086
      pkg install -y $boot_packages
    fi
  fi

  if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    die "curl or wget is required to download confess."
  fi
  command -v tar >/dev/null 2>&1 || die "tar is required to extract confess."

  tmpdir="$(mktemp -d)"
  trap 'rm -rf "$tmpdir"' EXIT HUP INT TERM
  archive="$tmpdir/confess.tar.gz"
  archive_url="https://github.com/gaaash/confess/archive/refs/heads/master.tar.gz"

  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$archive_url" -o "$archive" || die "Failed to download confess."
  else
    wget -qO "$archive" "$archive_url" || die "Failed to download confess."
  fi

  mkdir -p "$CONFESS_DIR"
  tar -xzf "$archive" --strip-components=1 -C "$CONFESS_DIR" \
    || die "Failed to extract confess."
  rm -f "$CONFESS_DIR/src/prod.py"
  rm -rf "$tmpdir"
  APP_DIR="$CONFESS_DIR"
  log "Downloaded confess source to $APP_DIR"
fi

find_python() {
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
  elif command -v python >/dev/null 2>&1; then
    command -v python
  else
    return 1
  fi
}

# --- Ensure Python (and an editor in Termux) -------------------------------
if $IS_TERMUX; then
  command -v pkg >/dev/null 2>&1 || die "pkg command not found; run this inside Termux."

  packages=""
  add_pkg() {
    case " $packages " in
      *" $1 "*) ;;
      *) packages="${packages:+$packages }$1" ;;
    esac
  }
  if ! find_python >/dev/null 2>&1; then
    add_pkg python
  fi
  if ! command -v nano >/dev/null 2>&1 \
    && ! command -v vim >/dev/null 2>&1 \
    && ! command -v vi >/dev/null 2>&1; then
    add_pkg nano
  fi

  if [ -n "$packages" ]; then
    log "Installing Termux packages: $packages"
    pkg update -y || true
    # shellcheck disable=SC2086
    pkg install -y $packages
  fi
fi

if ! PYTHON_BIN="$(find_python)"; then
  if $IS_TERMUX; then
    die "Python is still not available. Run: pkg install python"
  fi
  die "Python 3.10+ is required. Install Python and run this script again."
fi

"$PYTHON_BIN" - <<'PY' || die "confess requires Python 3.10 or newer."
import sys
if sys.version_info < (3, 10):
    sys.stderr.write(
        f"confess requires Python 3.10 or newer (found {sys.version.split()[0]}).\n"
    )
    raise SystemExit(1)
PY

log "Using Python: $("$PYTHON_BIN" --version 2>&1) at $PYTHON_BIN"

# --- Python environment and dependencies -----------------------------------
VENV_DIR="$APP_DIR/.venv"
VENV_PY="$VENV_DIR/bin/python"

if [ -e "$VENV_DIR" ] && ! "$VENV_PY" -c 'import sys' >/dev/null 2>&1; then
  log "Removing unusable existing virtual environment"
  rm -rf "$VENV_DIR"
fi

APP_PYTHON=""
if [ ! -x "$VENV_PY" ]; then
  log "Creating virtual environment in $VENV_DIR"
  if "$PYTHON_BIN" -m venv "$VENV_DIR" >/dev/null 2>&1 && [ -x "$VENV_PY" ]; then
    APP_PYTHON="$VENV_PY"
  else
    rm -rf "$VENV_DIR"
    if $IS_TERMUX; then
      log "Virtual environment unavailable; using Termux Python directly"
      APP_PYTHON="$PYTHON_BIN"
    else
      die "Could not create a virtual environment in $VENV_DIR"
    fi
  fi
else
  APP_PYTHON="$VENV_PY"
fi

log "Installing Python dependencies..."
if [ "$APP_PYTHON" = "$VENV_PY" ]; then
  "$APP_PYTHON" -m pip install --upgrade pip >/dev/null 2>&1 || true
fi
"$APP_PYTHON" -m pip install -r "$APP_DIR/requirements.txt"

"$APP_PYTHON" - <<'PY' || die "Dependencies did not install correctly."
import requests
import socks  # noqa: F401  (provided by requests[socks])
PY

# --- Initial config ---------------------------------------------------------
if [ ! -f "$APP_DIR/config.json" ]; then
  if [ -f "$APP_DIR/sample-config.json" ]; then
    cp "$APP_DIR/sample-config.json" "$APP_DIR/config.json"
    log "Created config.json from sample-config.json"
  fi
fi

# --- Install the `confess` launcher -----------------------------------------
if $IS_TERMUX; then
  BIN_DIR="${PREFIX:-/data/data/com.termux/files/usr}/bin"
else
  BIN_DIR="$HOME/.local/bin"
fi
mkdir -p "$BIN_DIR"

quote_sh() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

APP_DIR_Q="$(quote_sh "$APP_DIR")"
APP_PYTHON_Q="$(quote_sh "$APP_PYTHON")"
LAUNCHER="$BIN_DIR/confess"

cat > "$LAUNCHER" <<EOF
#!/usr/bin/env sh
set -eu

APP_DIR=$APP_DIR_Q
PY=$APP_PYTHON_Q

if [ ! -x "\$PY" ]; then
  echo "confess: Python interpreter not found at \$PY. Re-run install.sh." >&2
  exit 1
fi

if [ "\${1:-}" = "config" ]; then
  shift
  exec "\$PY" "\$APP_DIR/src/config_cli.py" "\$@"
fi

cd "\$APP_DIR"
exec "\$PY" "\$APP_DIR/src/main.py" "\$@"
EOF
chmod +x "$LAUNCHER"

log "Installed launcher: $LAUNCHER"

if ! $IS_TERMUX; then
  case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
      log "Note: $BIN_DIR is not on your PATH."
      log "Add this to your shell profile: export PATH=\"$BIN_DIR:\$PATH\""
      ;;
  esac
fi

if [ ! -f "$APP_DIR/src/config_cli.py" ]; then
  log "Warning: src/config_cli.py is missing; 'confess config' will not work."
fi

cat <<EOF

Installation complete.

  confess          start the game finder
  confess config   select and edit a config file
  confess test     check domains, APIs, and main config

Your main config is:
  $APP_DIR/config.json
EOF
