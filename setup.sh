#!/usr/bin/env bash
# One-command SideChat Studio setup & launcher for macOS and Linux laptops.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/srinath200888-create/sidechat-widget/main/setup.sh | bash
set -euo pipefail

REPO_URL="https://github.com/srinath200888-create/sidechat-widget.git"
ZIP_URL="https://github.com/srinath200888-create/sidechat-widget/archive/refs/heads/main.zip"
TARGET_DIR="${SIDECHAT_DIR:-sidechat-widget}"
PORT="${SIDECHAT_PORT:-8000}"

find_python() {
  for bin in python3.13 python3.12 python3.11 python3 python; do
    if command -v "$bin" >/dev/null 2>&1; then
      if "$bin" -c 'import sys; exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        echo "$bin"
        return 0
      fi
    fi
  done
  echo "Error: Python 3.11+ is required. Install Python 3.11 or 3.12 first." >&2
  exit 1
}

echo "==> Checking Python 3.11+..."
PY_BIN="$(find_python)"

if [ -f "pyproject.toml" ] && [ -f "src/sidechat/app.py" ]; then
  echo "==> Using existing repository at $(pwd)"
else
  if [ -d "$TARGET_DIR/.git" ]; then
    echo "==> Updating existing repository at $TARGET_DIR..."
    git -C "$TARGET_DIR" pull --ff-only
  elif command -v git >/dev/null 2>&1; then
    if [ ! -d "$TARGET_DIR" ]; then
      echo "==> Cloning SideChat Studio into $TARGET_DIR..."
      git clone "$REPO_URL" "$TARGET_DIR"
    fi
  elif [ ! -f "$TARGET_DIR/pyproject.toml" ]; then
    echo "==> Git not found; downloading repository archive..."
    TMP_ZIP="$(mktemp -t sidechat-XXXXXX.zip)"
    TMP_DIR="$(mktemp -d)"
    curl -fsSL "$ZIP_URL" -o "$TMP_ZIP"
    unzip -q "$TMP_ZIP" -d "$TMP_DIR"
    mv "$TMP_DIR/sidechat-widget-main" "$TARGET_DIR"
    rm -rf "$TMP_ZIP" "$TMP_DIR"
  fi
  cd "$TARGET_DIR"
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "==> Creating virtual environment (.venv)..."
  "$PY_BIN" -m venv .venv
fi

echo "==> Installing SideChat Studio dependencies..."
.venv/bin/python -m pip install --upgrade pip --quiet
.venv/bin/python -m pip install -e . --quiet

if [ -f ".env.example" ] && [ ! -f ".env" ]; then
  cp .env.example .env
  echo "==> Created default .env from .env.example"
fi

echo ""
echo "Setup complete! Start SideChat anytime with:"
echo "  cd \"$(pwd)\" && .venv/bin/python run.py"
echo ""

if [ "${SIDECHAT_NO_LAUNCH:-0}" != "1" ]; then
  echo "==> Starting SideChat Studio on http://127.0.0.1:${PORT} ..."
  exec .venv/bin/python run.py --port "$PORT"
fi
