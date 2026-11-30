#!/usr/bin/env python3
"""Phase 0 一键验收：设备 → 彩色/深度/红外三路采集 → 时间配对 → 深度统计。

不需要棋盘格，也不需要特意摆姿势；人坐在桌前正常场景即可（中央要有东西，比如显示器/墙）。

    .venv/bin/python tools/check_device.py
    .venv/bin/python tools/check_device.py --seconds 10 --out /tmp/gg_check

会自动退出正在运行的 App，采完后重新拉起。结果打印成 PASS/WARN/FAIL，
并写 `report.json` / `report.txt` 到输出目录；有 FAIL 时退出码为 1。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
APP = "/Applications/GestureGallery.app"
BIN = APP + "/Contents/MacOS/GestureGallery"
WORKER_PY = ROOT / "astra_depth/.venv/bin/python"
WORKER = ROOT / "astra_depth/astra_depth.py"
DIST = ROOT / "astra_depth/dist"
INTR = ROOT / "calib/color_intrinsics.json"

sys.path.insert(0, str(Path(__file__).resolve().parent))
from calib_rgbd import load_color_dir, load_npy_dir, nearest  # noqa: E402

CHECKS = []


def add(name, ok, detail="", warn=False):
    status = "PASS" if ok else ("WARN" if warn else "FAIL")
    CHECKS.append({"name": name, "status": status, "detail": detail})
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    return ok


def sh(cmd, **kw):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, **kw)


def app_running():
    return sh(f'pgrep -f "{BIN}"').returncode == 0


def quit_app():
    if not app_running():
        return
    sh('osascript -e \'quit app "GestureGallery"\'')
    for _ in range(30):
        if not app_running():
            return
        time.sleep(0.3)


def wait_file_text(path, needle, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if path.exists():
            txt = path.read_text(errors="replace")
            if needle in txt:
                return txt
            if "FAIL" in txt:
                return txt
        time.sleep(0.4)
    return path.read_text(errors="replace") if path.exists() else ""


def main():
    ap = argparse.ArgumentParser(description="Phase 0 设备验收")
    ap.add_argument("--seconds", type=float, default=8.0, help="采集时长（默认 8s）")
    ap.add_argument("--out", default="/tmp/gg_check", help="输出目录")
    ap.add_argument("--no-relaunch", action="store_true", help="跑完不重新拉起 App")
    a = ap.parse_args()

    out = Path(a.out).expanduser().resolve()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    ctl = out / "control.txt"
    clog, wlog = out / "capture.log", out / "worker.log"

    print("== 静态检查 ==", flush=True)
    add("App 包存在", Path(BIN).exists(), APP)
    add("棋盘外参无关：内参文件存在", INTR.exists(), str(INTR.relative_to(ROOT)))
    if INTR.exists():
        k = json.load(open(INTR))
        add("内参重投影 RMS < 1px", k.get("rms", 9) < 1.0, f"rms={k.get('rms'):.3f} views={k.get('views')}")
    add("深度 worker venv", WORKER_PY.exists(), str(WORKER_PY.relative_to(ROOT)))
    add("OpenNI2 构建产物", DIST.exists(), str(DIST.relative_to(ROOT)))
    if WORKER_PY.exists():
        r = sh(f'{WORKER_PY} -c "import openni, numpy; print(openni.__file__)"')
        add("worker 可 import openni", r.returncode == 0, r.stdout.strip() or r.stderr.strip()[:80])
    bundled = Path(APP) / "Contents/Resources/astra_depth_worker/astra_depth_worker"
    add("bundle 内深度 worker", bundled.exists(), str(bundled), warn=True)

    if any(c["status"] == "FAIL" for c in CHECKS):
        print("\n静态检查未通过，后续采集跳过。")
        report(out, a)
        return 1

    print("\n== 采集 ==", flush=True)
    quit_app()
    start = time.time()
    sh(f"open -a {APP} --args --capture-color {out} --control {ctl} "
       f"--seconds 0 --max-seconds 180")
    txt = wait_file_text(clog, "color opened", 90)
    add("彩色流打开", "color opened" in txt, next((l for l in txt.splitlines() if "color" in l), ""))
    if "color opened" not in txt:
        report(out, a)
        return 1

    wp = subprocess.Popen(
        [str(WORKER_PY), str(WORKER), "--save-ir", str(out / "ir"),
         "--save-depth", str(out / "depth"), "--save-hz", "10",
         "--seconds", str(a.seconds + 2)],
        stdout=open(wlog, "w"), stderr=subprocess.STDOUT)
    wtxt = wait_file_text(wlog, "ir stream started", 20)
    add("深度/红外子进程启动", "ir stream started" in wtxt, wtxt.strip().splitlines()[-1] if wtxt.strip() else "")

    ctl.write_text("rec 1\n")
    time.sleep(max(2.0, a.seconds))
    ctl.write_text("pause 1\n")
    ctl.write_text("quit\n")
    for _ in range(40):
        if not app_running():
            break
        time.sleep(0.5)
    try:
        wp.wait(timeout=20)
    except subprocess.TimeoutExpired:
        wp.kill()

    print(f"\n== 分析（耗时 {time.time() - start:.0f}s）==", flush=True)
    colors = load_color_dir(str(out))
    depths = load_npy_dir(str(out / "depth"))
    irs = load_npy_dir(str(out / "ir"))
    add("彩色帧 > 0", len(colors) > 0, f"{len(colors)} 帧")
    add("深度帧 > 0", len(depths) > 0, f"{len(depths)} 帧")
    add("红外帧 > 0", len(irs) > 0, f"{len(irs)} 帧")
    if not (colors and depths and irs):
        report(out, a)
        return 1

    lo = max(colors[0][0], depths[0][0])
    hi = min(colors[-1][0], depths[-1][0])
    span = (hi - lo) / 1000.0
    add("三路时间重叠 ≥ 2s", span >= 2.0, f"{span:.1f}s")

    worst, npair = 0, 0
    for ms, *_ in colors:
        if lo <= ms <= hi:
            worst = max(worst, abs(nearest(depths, ms)[0] - ms))
            npair += 1
    add("彩色/深度配对 ≤150ms", worst <= 150, f"最大错位 {worst}ms（{npair} 对）")

    valid, centers = [], []
    step = max(1, len(depths) // 20)
    for _, p in depths[::step]:
        d = np.load(p)
        v = d[d > 0]
        valid.append(100.0 * v.size / d.size)
        h, w = d.shape
        c = d[h // 2 - 60:h // 2 + 60, w // 2 - 60:w // 2 + 60]
        cv = c[c > 0]
        if cv.size:
            centers.append(int(np.median(cv)))
    vmed = float(np.median(valid))
    add("深度有效率 ≥20%", vmed >= 20.0, f"中位 {vmed:.1f}%")
    if centers:
        cmed = int(np.median(centers))
        add("中央深度在 200–3000mm", 200 <= cmed <= 3000, f"中位 {cmed}mm")
    else:
        add("中央深度在 200–3000mm", False, "中央 120px 全无效")

    irv = [np.load(p) for _, p in irs[:3]]
    spread = max(int(x.max() - x.min()) for x in irv)
    add("红外帧有信号", spread > 50, f"动态范围 {spread}")

    return report(out, a)


def report(out, a):
    fails = [c for c in CHECKS if c["status"] == "FAIL"]
    warns = [c for c in CHECKS if c["status"] == "WARN"]
    verdict = "FAIL" if fails else "PASS"
    lines = [f"Phase 0 验收: {verdict}  ({len(CHECKS)} 项，FAIL {len(fails)}，WARN {len(warns)})",
             time.strftime("%Y-%m-%d %H:%M:%S")]
    lines += [f"  [{c['status']:4s}] {c['name']}" + (f" — {c['detail']}" if c["detail"] else "")
              for c in CHECKS]
    text = "\n".join(lines)
    (out / "report.txt").write_text(text + "\n")
    json.dump({"verdict": verdict, "checks": CHECKS},
              open(out / "report.json", "w"), ensure_ascii=False, indent=2)
    print("\n" + text)
    print(f"\n报告: {out/'report.txt'}")

    if not a.no_relaunch:
        sh(f"open -a {APP}")
        print("已重新拉起 GestureGallery。")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
