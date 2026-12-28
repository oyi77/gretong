#!/usr/bin/env sh
# Install gretong from this checkout, a leaf file, or a remote one-liner:
#   curl -fsSL https://raw.githubusercontent.com/oyi77/gretong/main/install.sh | sh
set -eu

REPO_URL="https://github.com/oyi77/gretong.git"
SCRIPT_DIR=""
case "$0" in
  */*)
    SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || true)
    ;;
esac
PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  PY=python
fi

SRC="git+$REPO_URL"
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/pyproject.toml" ]; then
  SRC="$SCRIPT_DIR"
fi

echo "Installing gretong from: $SRC"
"$PY" -m pip install --user --upgrade "$SRC"
echo
"$PY" -m gretong --version
echo "Installed. Start with: gretong start   (or: $PY -m gretong start)"
