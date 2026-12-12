#!/usr/bin/env python3
"""给 Gradle 打国内 Maven 镜像补丁（幂等，可重复执行）。

背景: 国内网络访问 dl.google.com / repo.maven.apache.org 经常超时，导致
Android 构建在解析 AGP 等依赖时失败（"Read timed out"）。本脚本把阿里云 /
腾讯镜像仓库插到每个 repositories {} 块的最前面，Gradle 按声明顺序解析，
镜像优先命中后就不会再碰被墙的源站。

覆盖范围:
  1. pub-cache 里硬编码了 buildscript { repositories { google() ... } } 的插件
     （media_kit_libs_android_video、serious_python_android 等）。这类插件在
     自己的 buildscript 块里声明仓库，主工程的仓库配置对它们无效，必须直接
     改插件文件。flet build apk 内部会先跑一次 gradle，所以这一步要最先做。
  2. flet 生成的 build/flutter/android/{settings,build}.gradle.kts ——
     flet build apk 每次都会重建这个目录，因此本脚本需要在 flet build 之后
     再跑一遍（由 build_android.sh 保证）。

用法: python3 extras/patch_gradle_mirrors.py
"""
import re
import sys
from pathlib import Path

MARKER = "oleander-chat-x: cn maven mirrors"

MIRRORS_KTS = [
    'maven(url = "https://maven.aliyun.com/repository/google")',
    'maven(url = "https://maven.aliyun.com/repository/gradle-plugin")',
    'maven(url = "https://maven.aliyun.com/repository/public")',
    'maven(url = "https://mirrors.cloud.tencent.com/nexus/repository/maven-public/")',
]

MIRRORS_GROOVY = [
    "maven { url 'https://maven.aliyun.com/repository/google' }",
    "maven { url 'https://maven.aliyun.com/repository/gradle-plugin' }",
    "maven { url 'https://maven.aliyun.com/repository/public' }",
    "maven { url 'https://mirrors.cloud.tencent.com/nexus/repository/maven-public/' }",
]

RE_REPOS = re.compile(r"^(\s*)repositories\s*\{\s*$")


def patch_file(path: Path) -> bool:
    """往文件里所有 repositories {} 块插入镜像仓库；已打过补丁则跳过。"""
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    if MARKER in text:
        return False

    mirrors = MIRRORS_KTS if path.suffix == ".kts" else MIRRORS_GROOVY
    out: list[str] = []
    changed = False
    for line in text.splitlines():
        out.append(line)
        m = RE_REPOS.match(line)
        if m:
            pad = m.group(1) + "    "
            out.append(pad + "// " + MARKER)
            out.extend(pad + line_ for line_ in mirrors)
            out.append(pad + "// end " + MARKER)
            changed = True
    if changed:
        path.write_text("\n".join(out) + "\n", encoding="utf-8")
        print(f"  [patched] {path}")
    return changed


def main() -> int:
    project = Path(__file__).resolve().parent.parent
    pub_cache = Path.home() / ".pub-cache" / "hosted" / "pub.dev"
    targets: list[Path] = []

    # 1) pub-cache 里带硬编码仓库的插件（flet build apk 内部先跑 gradle，必须最先修）
    if pub_cache.is_dir():
        for pattern in ("media_kit*/android/build.gradle*",
                        "serious_python*/android/build.gradle*"):
            targets.extend(sorted(pub_cache.glob(pattern)))

    # 2) flet 生成的 flutter 工程（flet build apk 之后才存在）
    targets.append(project / "build" / "flutter" / "android" / "settings.gradle.kts")
    targets.append(project / "build" / "flutter" / "android" / "build.gradle.kts")

    patched = False
    for t in targets:
        if patch_file(t):
            patched = True
    if not patched:
        print("  全部目标已打过补丁或不存在，无需修改")
    return 0


if __name__ == "__main__":
    sys.exit(main())
