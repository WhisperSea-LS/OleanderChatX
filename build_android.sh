#!/usr/bin/env bash
# 一键构建 OleanderChatX 安卓 APK
#   ./build_android.sh            构建自有签名的 release APK
#   ./build_android.sh -i         构建并用 adb 安装到手机
#   ARCH=android-arm64,android-arm ./build_android.sh   指定架构(默认只编 arm64)
#   ANDROID_KEYSTORE_PATH=/path/to/release.jks 可指定签名文件
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FLUTTER_BIN="${FLUTTER_BIN:-$HOME/flutter/3.47.9/bin}"
ANDROID_PT="${ANDROID_PT:-$HOME/Android/Sdk/platform-tools}"
ARCH="${ARCH:-android-arm64}"
PY_VER="${SERIOUS_PYTHON_VERSION:-3.14}"
INSTALL=0
[[ "${1:-}" == "-i" ]] && INSTALL=1

export PATH="$FLUTTER_BIN:$ANDROID_PT:$HOME/Android/Sdk/build-tools/36.0.0:$PATH"

# 使用独立 keystore 为 release 签名。密码通过终端隐藏读取，不落入命令行参数或文件。
KEYSTORE_PATH="${ANDROID_KEYSTORE_PATH:-$PROJECT_DIR/my-release.jks}"
KEYSTORE_PATH="$(python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$KEYSTORE_PATH")"
KEY_ALIAS="${ANDROID_KEY_ALIAS:-my-key-alias}"
if [[ ! -f "$KEYSTORE_PATH" ]]; then
  echo "找不到 Android release keystore: $KEYSTORE_PATH" >&2
  echo "请设置 ANDROID_KEYSTORE_PATH，或将 keystore 放到项目根目录 my-release.jks。" >&2
  exit 1
fi
if [[ ! -r "$KEYSTORE_PATH" ]]; then
  echo "无法读取 Android release keystore: $KEYSTORE_PATH" >&2
  exit 1
fi
if [[ ! -t 0 || ! -t 2 ]]; then
  echo "签名构建需要交互式终端以安全读取密码。" >&2
  exit 1
fi

read -r -s -p "Keystore 密码: " KEYSTORE_PASSWORD </dev/tty
echo >/dev/tty
if [[ -z "$KEYSTORE_PASSWORD" ]]; then
  echo "Keystore 密码不能为空。" >&2
  exit 1
fi
read -r -s -p "Key 密码（与 keystore 密码相同请直接回车）: " KEY_PASSWORD </dev/tty
echo >/dev/tty
KEY_PASSWORD="${KEY_PASSWORD:-$KEYSTORE_PASSWORD}"

cleanup_signing() {
  unset KEYSTORE_PASSWORD KEY_PASSWORD
  if [[ -n "${SIGNING_FILE:-}" ]]; then
    rm -f -- "$SIGNING_FILE"
  fi
  if [[ -n "${GENERATED_KEY_PROPERTIES:-}" ]]; then
    rm -f -- "$GENERATED_KEY_PROPERTIES"
  fi
}
trap cleanup_signing EXIT HUP INT TERM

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
  if grep -Eqi "desugaring|Release signing is not configured|Release signing properties are missing" "$LOG"; then
    echo "==> 检测到签名/构建前置配置报错，继续生成 Flutter 工程并在下一步配置 release 签名"
  else
    echo "!! flet build 因其他原因失败，请先解决上面的报错"
    exit 1
  fi
fi

# 固定 Android applicationId，避免 Flet 重新生成工程时回退到默认包名。
APP_ID="${ANDROID_APPLICATION_ID:-ci.us.lsocean.oleander_chat_x}"
if [[ ! "$APP_ID" =~ ^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$ ]]; then
  echo "无效的 Android 包名（仅允许小写字母、数字、下划线，且分段以字母开头）：$APP_ID" >&2
  exit 1
fi

# 固定 namespace / applicationId，并将 MainActivity 移入对应 Kotlin 包目录。
python3 - "$PROJECT_DIR/build/flutter/android/app" "$APP_ID" <<'PY'
from pathlib import Path
import re
import sys

app_dir = Path(sys.argv[1])
app_id = sys.argv[2]
gradle = app_dir / "build.gradle.kts"
text = gradle.read_text()
text, namespace_count = re.subn(r'namespace\s*=\s*"[^"]+"', f'namespace = "{app_id}"', text, count=1)
text, appid_count = re.subn(r'applicationId\s*=\s*"[^"]+"', f'applicationId = "{app_id}"', text, count=1)
if namespace_count != 1 or appid_count != 1:
    raise SystemExit("无法定位生成工程中的 namespace / applicationId")
gradle.write_text(text)

activity = app_dir / "src/main/kotlin" / Path(*app_id.split(".")) / "MainActivity.kt"
activity.parent.mkdir(parents=True, exist_ok=True)
old_activities = list(app_dir.glob("src/main/kotlin/**/MainActivity.kt"))
if not old_activities:
    raise SystemExit("找不到生成工程的 MainActivity.kt")
source = old_activities[0]
activity.write_text(re.sub(r"^package\s+[^\n]+", f"package {app_id}", source.read_text(), count=1))
if source != activity:
    source.unlink()
PY

echo "==> [2/3] 给 Flutter 工程打通知插件补丁"
flet-android-notifications-patch --project-root build/flutter

# flet build apk 会重建 build/flutter/android/*，镜像补丁在工程生成后重打。
echo "==> [2.5/3] 重新打 Gradle 镜像补丁"
python3 "$PROJECT_DIR/extras/patch_gradle_mirrors.py"

echo "==> [3/3] 配置 release 签名并构建 APK ($ARCH)"
export SERIOUS_PYTHON_SITE_PACKAGES="$PROJECT_DIR/build/site-packages"
export SERIOUS_PYTHON_APP="$PROJECT_DIR/build/python-app"
export SERIOUS_PYTHON_VERSION="$PY_VER"
VERSION="$(sed -n 's/^version *= *"\(.*\)"/\1/p' pyproject.toml | head -1)"

# 写入临时签名 properties，并修改本次 Flet 生成的 Gradle 脚本。
SIGNING_FILE="$PROJECT_DIR/build/flutter/android/key.properties"
GENERATED_KEY_PROPERTIES="$SIGNING_FILE"
cat > "$SIGNING_FILE" <<EOF
storeFile=$KEYSTORE_PATH
storePassword=$KEYSTORE_PASSWORD
keyAlias=$KEY_ALIAS
keyPassword=$KEY_PASSWORD
EOF
chmod 600 "$SIGNING_FILE"

python3 - "$PROJECT_DIR/build/flutter/android/app/build.gradle.kts" <<'PY'
from pathlib import Path
import re
import sys

path = Path(sys.argv[1])
text = path.read_text()
anchor = 'val flutterVersionName = localProperties.getProperty("flutter.versionName") ?: "1.0"\n'
props = '''
val releaseSigningProperties = Properties().apply {
    val signingFile = rootProject.file("key.properties")
    if (signingFile.exists()) signingFile.inputStream().use { load(it) }
}
'''
if "val releaseSigningProperties = Properties()" not in text:
    if anchor not in text:
        raise SystemExit("无法定位 Gradle 版本配置，未应用签名补丁")
    text = text.replace(anchor, anchor + props, 1)
new = '''    signingConfigs {
        create("release") {
            val storePath = releaseSigningProperties.getProperty("storeFile")
            check(!storePath.isNullOrBlank()) { "Release signing properties are missing." }
            storeFile = file(storePath)
            storePassword = releaseSigningProperties.getProperty("storePassword")
            keyAlias = releaseSigningProperties.getProperty("keyAlias")
            keyPassword = releaseSigningProperties.getProperty("keyPassword")
        }
    }

    buildTypes {
        release {
            signingConfig = signingConfigs.getByName("release")
        }
    }
'''
pattern = r'(?ms)^    buildTypes\s*\{\s*release\s*\{.*?^    \}'
text, count = re.subn(pattern, lambda _: new.rstrip(), text, count=1)
if count != 1 and 'signingConfig = signingConfigs.getByName("release")' not in text:
    raise SystemExit("无法定位 release buildType，未应用签名补丁")
path.write_text(text)
PY

cd "$PROJECT_DIR/build/flutter"
flutter build apk --release --target-platform "$ARCH" \
  --build-name "${VERSION:-0.1.0}"

APK="$PROJECT_DIR/build/flutter/build/app/outputs/flutter-apk/app-release.apk"
echo
if [[ ! -f "$APK" ]]; then
  echo "构建命令结束，但未找到 APK: $APK" >&2
  exit 1
fi
if ! command -v apksigner >/dev/null 2>&1; then
  echo "找不到 apksigner，无法验证 APK 签名；Android build-tools 应已加入 PATH。" >&2
  exit 1
fi
apksigner verify --verbose "$APK"
echo "构建完成（release 签名已验证）: $APK"

if [[ $INSTALL -eq 1 ]]; then
  echo "==> adb install"
  adb devices
  adb install -r "$APK"
fi