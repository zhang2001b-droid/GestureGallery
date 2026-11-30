# -*- mode: python ; coding: utf-8 -*-
import os
from PyInstaller.utils.hooks import collect_all

datas = [("profiles.json", ".")]
binaries = []
hiddenimports = []

# 深度 worker（onedir 目录，含 openni + OpenNI2 库 + 自己的 Python.framework）。
# 由 build_app.sh 先构建。整目录塞进 bundle 的 astra_depth_worker/ 下，
# 运行期路径 = sys._MEIPASS/astra_depth_worker/astra_depth_worker。
_worker_dir = os.path.join("build", "worker", "astra_depth_worker")
if not os.path.exists(os.path.join(_worker_dir, "astra_depth_worker")):
    raise SystemExit("缺少 build/worker/astra_depth_worker/astra_depth_worker，请先跑 build_app.sh")
datas.append((_worker_dir, "astra_depth_worker"))
hiddenimports.append("depth_gate")  # 运行期才 import，PyInstaller 静态分析看不到

for pkg in ("mediapipe",):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

a = Analysis(
    ["menubar_app.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # jax/scipy 等是 mediapipe 的 install_requires 拉进来的，手势路径不 import；
    # 实测排除后 577 MB → 281 MB，--selftest / --depth-probe 均通过。
    excludes=[
        "jax", "jaxlib", "scipy", "sentencepiece", "sounddevice",
        "torch", "torchvision",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="GestureGallery",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="GestureGallery",
)

app = BUNDLE(
    coll,
    name="GestureGallery.app",
    icon=None,
    bundle_identifier="com.leonquant.gesturegallery",
    info_plist={
        "LSUIElement": True,
        "NSCameraUsageDescription": "GestureGallery 需要摄像头识别手势。",
        "NSAppleEventsUsageDescription": "用于把目标 App 提到前台。",
        "NSHighResolutionCapable": True,
        "CFBundleShortVersionString": "0.1.0",
        "CFBundleDisplayName": "GestureGallery",
    },
)
