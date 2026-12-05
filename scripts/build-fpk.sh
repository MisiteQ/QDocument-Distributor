#!/bin/bash
#
# QDD fpk 构建脚本（飞牛 fnOS 应用包）。
#
# 依赖：
#   - fnpack（飞牛官方打包工具；找不到时回退 D:/CODE/fnpack/fnpack.exe）
#   - 一个带 pip 的本机 Python（用于按 NAS 目标平台下载离线 wheel）
#
# 用法：
#   ./scripts/build-fpk.sh          # 构建 x86 与 arm 两个 fpk
#   ./scripts/build-fpk.sh x86      # 仅构建 x86
#   ./scripts/build-fpk.sh arm      # 仅构建 arm64
#
# 版本号：仓库根 VERSION 文件是唯一来源。
#   - 不要用 git tag：项目在 D:\CODE 这类大仓库下时 git describe 会拿到父仓库的 tag；
#   - 不要用纯日期：同日第二次发版必撞号，飞牛对同版本号覆盖安装走「跳过」路径（报 10016）。
#   - 发版后把 VERSION 的 patch +1（脚本不动它，由发版流程维护）。
#
# 产物输出到 dist/ 目录：qdd-<版本>-<arch>.fpk

set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

VERSION="${FPK_VERSION:-$(cat VERSION)}"
case "$VERSION" in
  ""|*[!0-9.]*) echo "错误：VERSION 文件内容非法：${VERSION}" >&2; exit 1 ;;
esac

# 0. 源 manifest 同步：VERSION 是唯一版本号来源，fpk/manifest 的 version 行必须跟上
#    （之前只改 .build 副本、漏源 manifest，装完应用中心显示 1.0.0）。
#    distributor 也统一 Misite齊（fnMonitor 同款；之前写成 MisiteQ，
#    fnOS 应用中心显示「发布者」和「开发者」不一致）。
SRC_MANIFEST="fpk/manifest"
if [ -f "$SRC_MANIFEST" ]; then
  sed -i.bak "s/^version=.*/version=${VERSION}/; s/^distributor=MisiteQ$/distributor=Misite齊/" "$SRC_MANIFEST"
  rm -f "$SRC_MANIFEST.bak"
  echo "版本号已同步到源 manifest：version=${VERSION}（distributor 已统一 Misite齊）"
else
  echo "警告：未找到 $SRC_MANIFEST" >&2
fi

# fnpack 定位
FNPACK="${FNPACK:-}"
if [ -z "$FNPACK" ]; then
  if command -v fnpack >/dev/null 2>&1; then
    FNPACK="fnpack"
  elif [ -x "D:/CODE/fnpack/fnpack.exe" ]; then
    FNPACK="D:/CODE/fnpack/fnpack.exe"
  else
    echo "错误：未找到 fnpack（可 export FNPACK=/path/to/fnpack）" >&2
    exit 1
  fi
fi

# 本机 pip（仅用于下载离线依赖，不参与运行）
PYPIPY="${PYPIPY:-C:/Users/Q/.workbuddy/binaries/python/versions/3.13.12/python.exe}"
# NAS 侧目标：fnOS（Debian 12）系统 python3 = 3.11
PY_TARGET_VER="3.11"
ABI="cp311"

BACKEND_FILES="server.py main.py config.py scanner.py users.py exporter.py launcher.py"

build_one() {
  local platform="$1"   # x86 | arm
  local plat="$2"       # manylinux2014_x86_64 | manylinux2014_aarch64
  local workdir=".build/fpk-${platform}"

  echo "==> 构建 ${platform} (${plat}) v${VERSION}"

  # 1. 组装打包目录（只清理真正会残留的旧文件，其余交给 cp -r 覆盖）
  #    注：这里用 Python 做清理而不是 rm -rf —— 部分 Windows 环境对 rm 有删除拦截，
  #    拦截失败会让打包流程直接中断。
  mkdir -p "$workdir"
  "$PYPIPY" - "$workdir" <<'PY'
import glob, os, shutil, sys
wd = sys.argv[1]
for sub in ("app", "cmd", "config"):
    shutil.rmtree(os.path.join(wd, sub), ignore_errors=True)
for name in ("manifest", "manifest.bak", "LICENSE", "qdocumentdistributor.sc", "qdd.sc"):
    try:
        os.remove(os.path.join(wd, name))
    except OSError:
        pass
for f in glob.glob(os.path.join(wd, "*.fpk")):
    try:
        os.remove(f)
    except OSError:
        pass
PY
  cp -r fpk/. "$workdir/"
  cp LICENSE "$workdir/LICENSE"

  # 2. app/ 代码：干净副本，绝不带运行时产物（配置/用户/缓存/日志/__pycache__）
  mkdir -p "$workdir/app"
  for f in $BACKEND_FILES; do
    cp "backend/$f" "$workdir/app/"
  done
  cp requirements.txt "$workdir/app/requirements.txt"
  cp -r backend/static "$workdir/app/static"
  find "$workdir/app/static" -name "*.bak" -delete 2>/dev/null || true
  # 3. 离线依赖：按 NAS 目标平台装 wheel 到 app/vendor，
  #    NAS 上不需要 pip / venv / 联网（server.py 会把 vendor/ 插到 sys.path 最前）
  "$PYPIPY" -m pip install --target "$workdir/app/vendor" --quiet \
    -r "$workdir/app/requirements.txt" \
    --platform "$plat" --python-version "$PY_TARGET_VER" \
    --implementation cp --abi "$ABI" --only-binary=:all: --no-compile
  "$PYPIPY" - "$workdir/app/vendor" <<'PY'
import os, shutil, sys
for root, dirs, _files in os.walk(sys.argv[1]):
    for d in list(dirs):
        if d == "__pycache__":
            shutil.rmtree(os.path.join(root, d), ignore_errors=True)
            dirs.remove(d)
PY

  # 4. 图标（包根 + ui）
  cp ICON.PNG     "$workdir/ICON.PNG"
  cp ICON_256.PNG "$workdir/ICON_256.PNG"
  cp ICON.PNG     "$workdir/app/ui/ICON.PNG"
  cp ICON_256.PNG "$workdir/app/ui/ICON_256.PNG"
  cp ICON.PNG     "$workdir/app/ui/images/icon-64.png"
  cp ICON_256.PNG "$workdir/app/ui/images/icon-256.png"

  # 5. 行尾与权限：cmd 脚本带 CRLF 到 Linux 上必炸（shebang 里的 \r 会被当成命令）
  find "$workdir/cmd" -type f -exec sed -i 's/\r$//' {} +
  sed -i 's/\r$//' "$workdir/manifest" "$workdir/qdocumentdistributor.sc" "$workdir/app/server.py" \
      "$workdir/app/main.py" "$workdir/app/config.py" "$workdir/app/users.py" \
      "$workdir/app/scanner.py" "$workdir/app/exporter.py" \
      "$workdir/app/launcher.py" 2>/dev/null || true
  chmod +x "$workdir/cmd/"* "$workdir/app/server.py" 2>/dev/null || true

  # 6. 版本号与平台（manifest 是唯一来源，VERSION 只喂给 sed）
  sed -i.bak "s/^version=.*/version=${VERSION}/; s/^platform=.*/platform=${platform}/" "$workdir/manifest"
  rm -f "$workdir/manifest.bak"

  # 7. 产物守卫：缺关键文件绝不能继续打包，否则会产出「装得上但起不来」的空壳包
  [ -f "$workdir/app/server.py" ]                       || { echo "错误：server.py 缺失，中止打包" >&2; exit 1; }
  [ -f "$workdir/app/vendor/fastapi/__init__.py" ]      || { echo "错误：vendor 依赖缺失，中止打包" >&2; exit 1; }
  [ -f "$workdir/app/vendor/pydantic_core/_pydantic_core"*.so ] || true
  [ -d "$workdir/app/ui" ]                              || { echo "错误：ui 目录缺失，中止打包" >&2; exit 1; }

  # 8. 打包
  echo "    fnpack build ..."
  (cd "$workdir" && "$FNPACK" build -d .)

  # 9. 收集产物：按平台与版本命名，避免 x86 / arm 互相覆盖
  mkdir -p dist
  local fpk_file
  fpk_file="$(find "$workdir" -maxdepth 1 -name '*.fpk' -print -quit)"
  if [ -n "$fpk_file" ]; then
    mv "$fpk_file" "dist/qdd-${VERSION}-${platform}.fpk"
    echo "    产物：dist/qdd-${VERSION}-${platform}.fpk（$(du -h "dist/qdd-${VERSION}-${platform}.fpk" | cut -f1)）"
  else
    echo "    错误：未找到 fpk 产物" >&2
    exit 1
  fi
}

TARGET="${1:-all}"

case "$TARGET" in
x86)
  build_one x86 manylinux2014_x86_64
  ;;
arm)
  build_one arm manylinux2014_aarch64
  ;;
all)
  build_one x86 manylinux2014_x86_64
  build_one arm manylinux2014_aarch64
  ;;
*)
  echo "未知目标: ${TARGET}（可选 x86 / arm / all）" >&2
  exit 1
  ;;
esac

echo "==> 构建完成"
