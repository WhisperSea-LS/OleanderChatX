#!/usr/bin/env bash
# 将现有 Flet Linux release bundle 打包为 Debian .deb，不执行应用构建。
#   ./build_deb.sh                         使用 build/linux，输出到 build/
#   ./build_deb.sh /path/to/linux/bundle   指定 release bundle
#   DEB_OUTPUT_DIR=/tmp ./build_deb.sh     指定输出目录
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUNDLE_DIR="${1:-$PROJECT_DIR/build/linux}"
OUTPUT_DIR="${DEB_OUTPUT_DIR:-$PROJECT_DIR/build}"
PACKAGE="oleander-chat-x"

BUNDLE_DIR="$(cd "$BUNDLE_DIR" 2>/dev/null && pwd)" || {
  echo "找不到 Linux bundle 目录: ${1:-$PROJECT_DIR/build/linux}" >&2
  echo "请先运行 ./build_linux.sh，或将 bundle 路径作为第一个参数传入。" >&2
  exit 1
}
[[ -x "$BUNDLE_DIR/$PACKAGE" ]] || {
  echo "bundle 中找不到可执行文件: $BUNDLE_DIR/$PACKAGE" >&2
  exit 1
}
[[ -f "$BUNDLE_DIR/share/applications/com.flet.$PACKAGE.desktop" ]] || {
  echo "bundle 中找不到 Flet 桌面启动器。" >&2
  exit 1
}
command -v dpkg-deb >/dev/null || { echo "缺少 dpkg-deb，请安装 dpkg。" >&2; exit 1; }
command -v dpkg >/dev/null || { echo "缺少 dpkg，请安装 dpkg。" >&2; exit 1; }
command -v python3 >/dev/null || { echo "缺少 python3。" >&2; exit 1; }

# 从项目配置读取版本，避免受调用时所在目录影响。
VERSION="$(cd "$PROJECT_DIR" && python3 -c 'import pathlib,tomllib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"]["version"])')"
ARCH="${DEB_ARCH:-$(dpkg --print-architecture)}"
[[ "$VERSION" =~ ^[0-9A-Za-z.+:~_-]+$ ]] || { echo "非法 Debian 版本号: $VERSION" >&2; exit 1; }
[[ "$ARCH" =~ ^[a-z0-9-]+$ ]] || { echo "非法 Debian 架构: $ARCH" >&2; exit 1; }

mkdir -p "$OUTPUT_DIR"
OUTPUT_DIR="$(cd "$OUTPUT_DIR" && pwd)"
OUTPUT="$OUTPUT_DIR/${PACKAGE}_${VERSION}_${ARCH}.deb"
STAGE="$(mktemp -d "$PROJECT_DIR/build/.deb-stage.XXXXXX")"
cleanup() { rm -rf -- "$STAGE"; }
trap cleanup EXIT HUP INT TERM

ROOT="$STAGE/root"
mkdir -p "$ROOT/DEBIAN" "$ROOT/opt/$PACKAGE" "$ROOT/usr/bin" "$ROOT/usr/share/applications" "$ROOT/usr/share/icons/hicolor"
cp -a "$BUNDLE_DIR/." "$ROOT/opt/$PACKAGE/"
# Some generated .pyc files in the source bundle are owner-only (0600).
# Debian packages are installed as root, so ordinary users must be able to read
# application data and traverse directories. Preserve executable bits, but add
# read access to files and read/traverse access to directories.
chmod -R a+rX "$ROOT/opt/$PACKAGE"
ln -s "/opt/$PACKAGE/$PACKAGE" "$ROOT/usr/bin/$PACKAGE"
cp "$BUNDLE_DIR/share/applications/com.flet.$PACKAGE.desktop" "$ROOT/usr/share/applications/$PACKAGE.desktop"
python3 - "$ROOT/usr/share/applications/$PACKAGE.desktop" <<'PY'
from pathlib import Path
import sys
path = Path(sys.argv[1])
text = path.read_text()
text = text.replace('Exec="oleander-chat-x" %U', 'Exec=/usr/bin/oleander-chat-x %U')
path.write_text(text)
PY
cp -a "$BUNDLE_DIR/share/icons/hicolor/." "$ROOT/usr/share/icons/hicolor/"
cat > "$ROOT/DEBIAN/control" <<EOF
Package: $PACKAGE
Version: $VERSION
Section: net
Priority: optional
Architecture: $ARCH
Maintainer: OleanderChatX
Description: OleanderChatX end-to-end encrypted messenger
 A cross-platform, end-to-end encrypted lightweight instant messaging client.
EOF

echo "==> 打包 $PACKAGE $VERSION ($ARCH)"
dpkg-deb --build --root-owner-group "$ROOT" "$OUTPUT"
dpkg-deb --field "$OUTPUT" Package Version Architecture
echo "完成: $OUTPUT"
