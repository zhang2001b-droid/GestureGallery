#!/usr/bin/env python3
"""摄像头自检：确认"这个终端"能不能打开相机。

补录失败最常见的原因就是它——菜单栏版还占着摄像头，或者终端没有摄像头权限。
两者在引擎日志里长得一样，所以单独给个 3 秒的判断。

    .venv/bin/python tools/check_camera.py
"""
import sys
import time

import cv2

CAM = int(sys.argv[1]) if len(sys.argv) > 1 else 0

print(f"尝试打开摄像头 {CAM} …")
cap = cv2.VideoCapture(CAM, cv2.CAP_AVFOUNDATION)
cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
if not cap.isOpened():
    print("❌ 打不开。按顺序检查：")
    print("   1) 菜单栏版 GestureGallery 是否还在跑（它独占总线）")
    print("      pgrep -fl 'MacOS/GestureGallery'")
    print("   2) 系统设置 → 隐私与安全性 → 摄像头，看这个终端有没有被勾上")
    print("   3) 深度 worker 是否残留：pgrep -fl astra_depth_worker")
    sys.exit(1)

ok = 0
t0 = time.time()
for _ in range(30):
    got, frame = cap.read()
    if got and frame is not None:
        ok += 1
    if time.time() - t0 > 3:
        break
cap.release()
w = int(frame.shape[1]) if ok else 0
h = int(frame.shape[0]) if ok else 0
print(f"{'✅' if ok else '⚠️'} 打开成功：{ok} 帧 / {time.time() - t0:.1f}s，分辨率 {w}x{h}")
if not ok:
    print("   相机句柄打开了但读不到帧：多半被别的进程占用（深度 worker / 另一个实例）")
    sys.exit(1)
print("可以开始补录了。")
