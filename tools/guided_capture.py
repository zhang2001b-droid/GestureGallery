#!/usr/bin/env python3
"""分段引导式采集：一次提示一个动作，按回车才开始录那一段。

为什么不用固定时长：固定 40 秒里用户要一边听提示一边摆姿势，容易漏动作、漏角度，
标定结果就靠运气。这里每段只在**确认到位后**录 1.6 秒，动作一个不少。

本脚本在**你的终端**里跑（只负责提示和写控制文件），摄像头仍由 GestureGallery.app
打开——终端没有摄像头权限。跑之前会自动退出正在运行的 App，跑完再拉起来。

    .venv/bin/python tools/guided_capture.py                 # 采到 /tmp/calib_guided
    .venv/bin/python tools/guided_capture.py --out ~/calib_run1 --hold 2.0
    .venv/bin/python tools/guided_capture.py --no-calib      # 只采，不自动标定
"""
import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

APP = "/Applications/GestureGallery.app"
BUNDLE_ID = "GestureGallery"

# 方位一律按"你在屏幕/录屏里看到的方向"描述：摄像头画面是镜像的，raw 帧左右相反，
# 但标定只看覆盖，不关心标签，按屏幕做不会错。
POSES = [
    ("正中央 · 约 60cm · 板面正对镜头", "板子摆正，别歪"),
    ("画面左上角 · 正对", "板子完整入画，别贴边"),
    ("画面右上角 · 正对", ""),
    ("画面左下角 · 正对", ""),
    ("画面右下角 · 正对", ""),
    ("正中央 · 靠近到约 40cm", "别更近，深度近端会失效"),
    ("正中央 · 退到约 90cm", ""),
    ("正中央 · 绕竖轴左转约 30°", "像开门一样转，直到板子在画面里明显变窄"),
    ("正中央 · 绕竖轴右转约 30°", "同上，往另一边"),
    ("正中央 · 上仰约 30°（板面朝下）", "板子在画面里明显变扁"),
    ("正中央 · 下俯约 30°（板面朝上）", "同上，往另一边"),
    ("正中央 · 顺时针转约 30°（变菱形）", "在画面内旋转，不是转身"),
    ("正中央 · 逆时针转约 45°", "转成明显的菱形"),
    ("左上角 · 左转约 20°", "位置和角度一起偏"),
    ("右下角 · 上仰约 20°", ""),
    ("约 40cm · 右转约 25°", ""),
    ("约 90cm · 下俯约 20°", ""),
    ("正中央 · 板面与镜头成 45°（侧倾）", "让板子明显斜过来"),
]


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)


def quit_app():
    if sh(f'pgrep -f "{APP}/Contents/MacOS"').returncode == 0:
        print("退出正在运行的 GestureGallery…")
        sh(f'osascript -e \'quit app "{BUNDLE_ID}"\'')
        for _ in range(20):
            if sh(f'pgrep -f "{APP}/Contents/MacOS"').returncode != 0:
                break
            time.sleep(0.3)


def start_app(out_dir, ctl, max_seconds):
    args = (f"open -a {APP} --args --capture-color {out_dir} "
            f"--control {ctl} --seconds 0 --max-seconds {max_seconds}")
    sh(args)


def app_running():
    return sh(f'pgrep -f "{APP}/Contents/MacOS"').returncode == 0


def wait_opened(log, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if log.exists():
            txt = log.read_text()
            if "color opened" in txt:
                return True
            if "FAIL" in txt:
                print("App 报错：\n" + txt)
                return False
        time.sleep(0.5)
    return False


def count_take(jsonl, take):
    if not jsonl.exists():
        return 0
    n = 0
    for line in jsonl.read_text().splitlines():
        if f'"take": {take}' in line:
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser(description="分段引导式棋盘格采集")
    ap.add_argument("--out", default="/tmp/calib_guided", help="输出目录")
    ap.add_argument("--hold", type=float, default=1.6, help="每段录制秒数")
    ap.add_argument("--limit", type=int, default=0, help="只做前 N 个动作（0=全部）")
    ap.add_argument("--max-seconds", type=float, default=1800, help="App 总时长上限（兜底）")
    ap.add_argument("--no-calib", action="store_true", help="采完不自动标定")
    ap.add_argument("--no-relaunch", action="store_true", help="结束后不重新拉起 App")
    a = ap.parse_args()

    out = Path(a.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    ctl = out / "control.txt"
    log = out / "capture.log"
    jsonl = out / "capture.jsonl"

    poses = POSES[: a.limit] if a.limit > 0 else POSES

    print(f"输出目录: {out}")
    print("提示：板子全程要完整入画；每段开始后保持不动；光照别变。")
    print(f"共 {len(poses)} 个动作，每段录 {a.hold:.1f}s。\n")

    quit_app()
    start_app(out, ctl, a.max_seconds)
    print("等待 App 打开摄像头…")
    if not wait_opened(log):
        print("FAIL App 没能开始采集，看", log)
        return 1
    print("摄像头就绪。\n")

    failed = []
    try:
        for i, (title, hint) in enumerate(poses, 1):
            print(f"[{i:2d}/{len(poses)}] {title}")
            if hint:
                print(f"        {hint}")
            try:
                input("        → 摆好后按回车开始录制 ")
            except EOFError:
                raise KeyboardInterrupt
            ctl.write_text(f"rec {i}\n")
            time.sleep(a.hold)
            ctl.write_text(f"pause {i}\n")
            k = count_take(jsonl, i)
            print(f"        已录 {k} 帧\n")
            if k < 20:
                failed.append((i, title, k))
    except KeyboardInterrupt:
        print("\n中断，正在收尾…")
    finally:
        ctl.write_text("quit\n")
        for _ in range(40):
            if not app_running():
                break
            time.sleep(0.5)
        total = sum(count_take(jsonl, i) for i in range(1, len(poses) + 1))
        print(f"\n采集结束：{total} 帧 -> {out}")
        if failed:
            print("以下动作帧数偏少，可能需要补采：")
            for i, title, k in failed:
                print(f"  [{i}] {title} -> {k} 帧")

    rc = 0
    if not a.no_calib:
        print("\n开始标定…")
        rc = subprocess.call([sys.executable,
                              str(Path(__file__).with_name("calib_rgbd.py")),
                              "chess", "--color", str(out)])

    if not a.no_relaunch:
        print("\n重新拉起 GestureGallery…")
        sh(f"open -a {APP}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
