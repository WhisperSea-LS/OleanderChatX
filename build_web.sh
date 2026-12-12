#!/usr/bin/env bash
# 一键构建 OleanderChatX 网页端 (输出到 build/web/)
#   ./build_web.sh            构建静态网页
#   ./build_web.sh -s         构建后启动本地 HTTP 预览服务 (默认端口 8080，可用 PORT=9000 指定)
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FLUTTER_BIN="${FLUTTER_BIN:-$HOME/flutter/3.47.9/bin}"
export PATH="$FLUTTER_BIN:$PATH"

SERVE=0
EXTRA_ARGS=()
for arg in "$@"; do
  if [[ "$arg" == "-s" || "$arg" == "--serve" ]]; then
    SERVE=1
  else
    EXTRA_ARGS+=("$arg")
  fi
done

# 用项目的 .venv(没激活也行)
if [[ -z "${VIRTUAL_ENV:-}" && -f "$PROJECT_DIR/.venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source "$PROJECT_DIR/.venv/bin/activate"
fi
command -v flet >/dev/null || { echo "找不到 flet，请先 pip install flet"; exit 1; }
command -v flutter >/dev/null || { echo "找不到 flutter，检查 FLUTTER_BIN=$FLUTTER_BIN"; exit 1; }

cd "$PROJECT_DIR"

# dbus-fast 仅用于 Linux 桌面通知，Web/Pyodide 环境无对应轮子，构建期间临时移除并自动还原
cp pyproject.toml pyproject.toml.bak
trap 'mv -f pyproject.toml.bak pyproject.toml' EXIT
sed -i '/"dbus-fast/d' pyproject.toml

echo "==> 开始构建 OleanderChatX Web 版"
flet build web --yes -v "${EXTRA_ARGS[@]}"

echo
echo "构建完成: $PROJECT_DIR/build/web/"

if [[ $SERVE -eq 1 ]]; then
  PORT="${PORT:-8080}"
  echo "==> 启动本地预览: [suspicious link removed]:$PORT"
  python3 -m http.server "$PORT" --directory "$PROJECT_DIR/build/web"
fi
