#!/usr/bin/env bash
# 构建 Linux 桌面版。构建期间临时把 dbus-fast 加进 pyproject.toml，结束后自动还原
# (dbus-fast 在安卓构建环境里装不上，所以不能常驻 pyproject.toml)
#   需要先: sudo apt install -y clang cmake ninja-build pkg-config libgtk-3-dev liblzma-dev build-essential
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FLUTTER_BIN="${FLUTTER_BIN:-$HOME/flutter/3.47.9/bin}"
export PATH="$FLUTTER_BIN:$PATH"

if [[ -z "${VIRTUAL_ENV:-}" && -f "$PROJECT_DIR/.venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source "$PROJECT_DIR/.venv/bin/activate"
fi
command -v flet >/dev/null || { echo "找不到 flet，请先 pip install flet"; exit 1; }

cd "$PROJECT_DIR"
cp pyproject.toml pyproject.toml.bak
trap 'mv -f pyproject.toml.bak pyproject.toml' EXIT

grep -q 'dbus-fast' pyproject.toml || sed -i 's/  "websockets",/  "websockets",\n  "dbus-fast>=4.0.0",/' pyproject.toml
grep -q 'dbus-fast' pyproject.toml || { echo "!! 没能把 dbus-fast 加进 pyproject.toml（找不到 \"websockets\" 那行）"; exit 1; }

flet build linux -v
echo
echo "构建完成: $PROJECT_DIR/build/linux/"
