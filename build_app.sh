#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# PyInstaller 默认把二进制缓存写到 ~/Library/Application Support/pyinstaller，
# --clean 会去删它。在受限环境（沙箱 / 非交互 agent）里那一步会 PermissionError，
# 整个构建直接失败且看不出原因。把缓存放进工程目录：构建可复现，也不污染家目录。
export PYINSTALLER_CONFIG_DIR="${PYINSTALLER_CONFIG_DIR:-$PWD/build/pyi-config}"

# 1) 深度 worker：onedir，捆绑 openni + OpenNI2 库（openni 只在 astra 专用 venv 里）。
# 用 onedir 而非 onefile：onefile 每次启动都重新解压到新 _MEI 并让 macOS 重新校验
# 签名 dylib，冷启动约 8 秒；onedir 的 dylib 落在固定路径、校验一次即缓存，启动快。
astra_depth/.venv/bin/pyinstaller --noconfirm --clean --onedir \
  --name astra_depth_worker \
  --collect-all openni \
  --add-data "$PWD/astra_depth/dist:dist" \
  --distpath build/worker --workpath build/worker-work --specpath build/worker-spec \
  "$PWD/astra_depth/astra_depth.py"

# 2) 主 App：worker 作为附加可执行一并塞进 bundle
.venv/bin/pyinstaller --noconfirm --clean build_app.spec

# 3) 可选：用固定自签名证书重签（证书见 tools/make_signing_cert.sh）。
#    不设 GG_SIGN_IDENTITY 就保持 PyInstaller 的 ad-hoc 签名（每次重打包会掉 TCC 授权）。
if [ -n "${GG_SIGN_IDENTITY:-}" ]; then
  echo "signing with: $GG_SIGN_IDENTITY"
  /usr/bin/codesign --force --deep --sign "$GG_SIGN_IDENTITY" dist/GestureGallery.app
  /usr/bin/codesign -dvvv dist/GestureGallery.app 2>&1 | /usr/bin/grep -E "CDHash=|Authority=|Identifier=" || true
fi
echo "built: dist/GestureGallery.app"
