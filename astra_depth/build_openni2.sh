#!/bin/bash
# 一键构建 OpenNI2(arm64) + PS1080 驱动，用于 Orbbec Astra Pro 深度 (2BC5:0403)。
# 产物：./dist，供 astra_depth.py 使用。
# 基于 2urn/orbbec-astra-apple-silicon，改动：
#   1) OpenNI2 源码走 codeload 抓指定 commit（本机 github.com 被墙，git clone 会挂）
#   2) libusb 用 Homebrew 的（不下载、不编译）
#   3) 设备表加入 2BC5:0403（Astra Pro；原仓库只加了 0401）
# 依赖：Xcode Command Line Tools + Homebrew libusb（brew install libusb）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
DIST="$ROOT/dist"
BUILD="${ASTRA_DEPTH_BUILD:-/tmp/astra_depth_build}"
PREFIX="$BUILD/prefix"
OPENNI2_COMMIT=3b787cc8b06e4129d1c5d7daf99e04413ac42266

LIBUSB_PREFIX="$(brew --prefix libusb 2>/dev/null || true)"
[ -z "$LIBUSB_PREFIX" ] && { echo "ERROR: 缺少 Homebrew libusb，请先 brew install libusb"; exit 1; }
[ "$(uname -m)" = "arm64" ] || { echo "ERROR: 仅支持 Apple Silicon (arm64)"; exit 1; }
xcode-select -p >/dev/null 2>&1 || { echo "ERROR: 先运行 xcode-select --install"; exit 1; }
case "$BUILD" in *" "*) echo "ERROR: 构建目录不能含空格: $BUILD"; exit 1;; esac

rm -rf "$BUILD"; mkdir -p "$PREFIX/include" "$PREFIX/lib" "$BUILD"
ln -sf "$LIBUSB_PREFIX/include/libusb-1.0" "$PREFIX/include/libusb-1.0"
ln -sf "$LIBUSB_PREFIX/include/libusb-1.0/libusb.h" "$PREFIX/include/libusb.h"
ln -sf "$LIBUSB_PREFIX/lib/libusb-1.0.0.dylib" "$PREFIX/lib/libusb-1.0.0.dylib"
ln -sf "$LIBUSB_PREFIX/lib/libusb-1.0.dylib" "$PREFIX/lib/libusb-1.0.dylib"

echo "==> 抓取 OpenNI2 $OPENNI2_COMMIT"
cd "$BUILD"
curl -fsSL "https://codeload.github.com/structureio/OpenNI2/tar.gz/$OPENNI2_COMMIT" -o openni2.tgz
mkdir OpenNI2 && tar xzf openni2.tgz -C OpenNI2 --strip-components=1
( cd OpenNI2 && patch -p1 --forward < "$ROOT/patches/openni2-apple-silicon-astra-0403.patch" )

echo "==> 构建 OpenNI2 (arm64)"
cd "$BUILD/OpenNI2"
make -j"$(sysctl -n hw.ncpu)" ALLOW_WARNINGS=1 LIBUSB_PREFIX="$PREFIX" \
  ThirdParty/PSCommon/XnLib/Source Source/DepthUtils Source/Core Source/Drivers/PS1080 \
  > "$BUILD/core.log" 2>&1 || { echo "核心构建失败，见 $BUILD/core.log"; tail -30 "$BUILD/core.log"; exit 1; }
make ALLOW_WARNINGS=1 LIBUSB_PREFIX="$PREFIX" Samples/SimpleRead \
  > "$BUILD/simple.log" 2>&1 || { echo "SimpleRead 构建失败，见 $BUILD/simple.log"; tail -30 "$BUILD/simple.log"; exit 1; }

echo "==> 组装 dist/"
OUT="$BUILD/OpenNI2/Bin/Arm64-Release"
rm -rf "$DIST"; mkdir -p "$DIST/OpenNI2/Drivers"
cp "$OUT/libOpenNI2.dylib" "$DIST/"
cp "$OUT/OpenNI2/Drivers/libPS1080.dylib" "$DIST/OpenNI2/Drivers/"
cp "$BUILD/OpenNI2/Config/OpenNI.ini" "$DIST/"
cp "$BUILD/OpenNI2/Config/OpenNI2/Drivers/PS1080.ini" "$DIST/OpenNI2/Drivers/"
cp -R "$BUILD/OpenNI2/Include" "$DIST/include"

# 打包 libusb，修正依赖路径使其可重定位
cp "$LIBUSB_PREFIX/lib/libusb-1.0.0.dylib" "$DIST/libusb-1.0.0.dylib"
install_name_tool -id @rpath/libusb-1.0.0.dylib "$DIST/libusb-1.0.0.dylib"
install_name_tool -id @rpath/libOpenNI2.dylib "$DIST/libOpenNI2.dylib"
fix_dep() {  # $1=dylib  $2=...到打包 libusb 的相对路径(@loader_path 起)
  local f="$1" rel="$2" d
  for d in $(otool -L "$f" | awk 'NR>1{print $1}' | grep -i 'libusb' || true); do
    install_name_tool -change "$d" "@loader_path/$rel" "$f"
  done
}
fix_dep "$DIST/OpenNI2/Drivers/libPS1080.dylib" "../../libusb-1.0.0.dylib"
fix_dep "$DIST/libOpenNI2.dylib" "libusb-1.0.0.dylib"

# 彩色输入格式（深度用不到，留作以后预览）
awk '/^\[/{s=$0} s=="[Image]" && /^;?InputFormat=/{$0="InputFormat=5"} {print}' \
  "$DIST/OpenNI2/Drivers/PS1080.ini" > "$DIST/PS1080.ini.tmp" && mv "$DIST/PS1080.ini.tmp" "$DIST/OpenNI2/Drivers/PS1080.ini"

# 改动 install_name 后签名失效，ad-hoc 重签
for f in "$DIST/libOpenNI2.dylib" "$DIST/libusb-1.0.0.dylib" "$DIST/OpenNI2/Drivers/libPS1080.dylib"; do
  codesign -f -s - "$f" 2>/dev/null || true
done

echo
echo "完成。dist: $DIST"
echo "自测： python3 $ROOT/astra_depth.py --frames 20"
