#!/usr/bin/env bash
# 一键构建 OleanderChatX 安卓 APK
#   ./build_android.sh            构建
#   ./build_android.sh -i         构建并用 adb 安装到手机
#   ARCH=android-arm64,android-arm ./build_android.sh   指定架构(默认只编 arm64)
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FLUTTER_BIN="${FLUTTER_BIN:-$HOME/flutter/3.47.9/bin}"
ANDROID_PT="${ANDROID_PT:-$HOME/Android/Sdk/platform-tools}"
ARCH="${ARCH:-android-arm64}"
PY_VER="${SERIOUS_PYTHON_VERSION:-3.14}"
INSTALL=0
[[ "${1:-}" == "-i" ]] && INSTALL=1

export PATH="$FLUTTER_BIN:$ANDROID_PT:$PATH"

# 用项目的 .venv(没激活也行)
if [[ -z "${VIRTUAL_ENV:-}" && -f "$PROJECT_DIR/.venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source "$PROJECT_DIR/.venv/bin/activate"
fi
command -v flet >/dev/null || { echo "找不到 flet，请先 pip install flet"; exit 1; }
command -v flet-android-notifications-patch >/dev/null \
  || { echo "找不到补丁命令，请先: pip install flet-android-notifications"; exit 1; }
command -v flutter >/dev/null || { echo "找不到 flutter，检查 FLUTTER_BIN=$FLUTTER_BIN"; exit 1; }

cd "$PROJECT_DIR"
LOG="$(mktemp)"

# 国内网络访问 dl.google.com / repo.maven.apache.org 经常超时（Read timed out），
# 导致 media_kit_libs_android_video 等插件解析 AGP 失败。flet build apk 内部会先
# 跑一次 gradle，所以镜像补丁必须在此之前打到 pub-cache 里的插件上。
echo "==> [0/3] 给 Gradle 打国内镜像补丁"
python3 "$PROJECT_DIR/extras/patch_gradle_mirrors.py"

# flet build apk 的 --arch 接受 arm64-v8a / armeabi-v7a / x86_64（空格分隔）
if [[ -z "${FLET_ARCH:-}" ]]; then
  FLET_ARCH="${ARCH//android-arm64/arm64-v8a}"
  FLET_ARCH="${FLET_ARCH//android-arm/armeabi-v7a}"
  FLET_ARCH="${FLET_ARCH//android-x64/x86_64}"
  FLET_ARCH="${FLET_ARCH//,/ }"
fi

echo "==> [1/3] flet build apk --arch $FLET_ARCH (打包 Python 应用并生成 Flutter 工程)"
# 第一次必然因为缺 desugaring 失败，这是预期的；别的错误则直接停下
# shellcheck disable=SC2086
if ! flet build apk --arch $FLET_ARCH -v 2>&1 | tee "$LOG"; then
  if grep -qi "desugaring" "$LOG"; then
    echo "==> 检测到 desugaring 报错，属预期，继续打补丁"
  else
    echo "!! flet build 因其他原因失败，请先解决上面的报错"
    exit 1
  fi
fi

echo "==> [2/3] 给 Flutter 工程打通知插件补丁"
flet-android-notifications-patch --project-root build/flutter

# flet build apk 会重建 build/flutter/android/*，把镜像补丁重新打一遍
echo "==> [2.5/3] 重新打国内镜像补丁(flet build 已重建 android 目录)"
python3 "$PROJECT_DIR/extras/patch_gradle_mirrors.py"

echo "==> [3/3] flutter build apk ($ARCH)"
export SERIOUS_PYTHON_SITE_PACKAGES="$PROJECT_DIR/build/site-packages"
export SERIOUS_PYTHON_APP="$PROJECT_DIR/build/python-app"
export SERIOUS_PYTHON_VERSION="$PY_VER"
VERSION="$(sed -n 's/^version *= *"\(.*\)"/\1/p' pyproject.toml | head -1)"
cd build/flutter
flutter build apk --release --target-platform "$ARCH" --build-name "${VERSION:-0.1.0}"

APK="$PROJECT_DIR/build/flutter/build/app/outputs/flutter-apk/app-release.apk"
echo
echo "构建完成: $APK"

if [[ $INSTALL -eq 1 ]]; then
  echo "==> adb install"
  adb devices
  adb install -r "$APK"
fi