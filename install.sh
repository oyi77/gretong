#!/usr/bin/env sh
# Install gretong from this checkout (or from GitHub when run standalone).
set -eu

REPO_URL="https://github.com/oyi77/gretong.git"
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PY="${PYTHON:-python3}"

if [ -f "$SCRIPT_DIR/pyproject.toml" ]; then
  SRC="$SCRIPT_DIR"
else
  SRC="git+$REPO_URL"
fi

echo "Installing gretong from: $SRC"
"$PY" -m pip install --user --upgrade "$SRC"
echo
"$PY" -m gretong --version
echo "Installed. Start with: gretong start   (or: $PY -m gretong start)"
