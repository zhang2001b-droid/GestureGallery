#!/usr/bin/env python3
"""交互式测量 Astra Pro 真实作用范围。

把一块平整目标（白纸/课本/硬纸板，正对镜头、占满画面中心）按提示依次放到
一串距离上，每次按回车采集。对每个距离输出：上报中位深度、有效率、稳定性、误差，
并存 CSV。

用法（在 astra_depth/ 目录下，用本项目 venv）：
    .venv/bin/python measure_range.py
    .venv/bin/python measure_range.py --distances 40,50,60,80,100,120,150,200,300
    .venv/bin/python measure_range.py --capture 2.0 --roi 160
"""
import argparse
import csv
import os
import statistics
import sys
import time

import numpy as np

from astra_depth import DepthCamera

DEFAULT_CM = [30, 40, 50, 60, 70, 80, 100, 120, 150, 200, 250, 300, 400]


def capture(cam, seconds, roi):
    t0 = time.time()
    frame_meds, valids, roi_meds = [], [], []
    while time.time() - t0 < seconds:
        d = cam.read_depth()
        h, w = d.shape
        fv = d[d > 0]
        valids.append(100.0 * fv.size / d.size)
        if fv.size:
            frame_meds.append(float(np.median(fv)))
        cy, cx = h // 2, w // 2
        r = d[cy - roi // 2:cy + roi // 2, cx - roi // 2:cx + roi // 2]
        rv = r[r > 0]
        if rv.size > roi * roi * 0.1:
            roi_meds.append(float(np.median(rv)))
        time.sleep(0.05)
    return {
        "roi_med": statistics.median(roi_meds) if roi_meds else 0.0,
        "frame_med": statistics.median(frame_meds) if frame_meds else 0.0,
        "frame_valid": statistics.mean(valids) if valids else 0.0,
        "roi_sd": statistics.pstdev(roi_meds) if len(roi_meds) > 1 else 0.0,
    }


def main():
    ap = argparse.ArgumentParser(description="Astra Pro 作用范围测量")
    ap.add_argument("--distances", default="", help="逗号分隔厘米；留空用默认序列")
    ap.add_argument("--capture", type=float, default=2.0, help="每个距离采集秒数")
    ap.add_argument("--roi", type=int, default=160, help="中心 ROI 边长像素")
    ap.add_argument("--out", default="range_measure.csv")
    a = ap.parse_args()

    dists = ([float(x) for x in a.distances.split(",") if x.strip()]
             if a.distances else [float(x) for x in DEFAULT_CM])

    fields = ["true_cm", "true_mm", "roi_med_mm", "frame_med_mm",
              "frame_valid_pct", "roi_sd_mm", "err_mm"]
    rows = []
    fh = open(a.out, "w", newline="")
    wr = csv.DictWriter(fh, fieldnames=fields)
    wr.writeheader()
    fh.flush()

    cam = DepthCamera()
    for _ in range(10):
        cam.read_depth()  # 预热
    try:
        for cm in dists:
            input(f"\n>>> 把平整目标放到 {cm:.0f} cm（正对镜头、占满画面中心），就绪按回车采集 {a.capture:.0f}s ...")
            r = capture(cam, a.capture, a.roi)
            true_mm = cm * 10.0
            err = (r["roi_med"] - true_mm) if r["roi_med"] else None
            err_s = f"{err:+.0f}mm" if err is not None else "n/a"
            print(f"    ROI中位={r['roi_med']:.0f}mm  帧中位={r['frame_med']:.0f}mm  "
                  f"有效率={r['frame_valid']:.0f}%  ROIsd={r['roi_sd']:.1f}mm  误差={err_s}")
            if not r["roi_med"]:
                print("    (中心无有效读数：目标太小/太远，或没对准中心)")
            row = {
                "true_cm": cm, "true_mm": true_mm,
                "roi_med_mm": round(r["roi_med"], 1),
                "frame_med_mm": round(r["frame_med"], 1),
                "frame_valid_pct": round(r["frame_valid"], 1),
                "roi_sd_mm": round(r["roi_sd"], 2),
                "err_mm": round(err, 1) if err is not None else "",
            }
            wr.writerow(row)
            fh.flush()  # 每个距离立即落盘，崩了也不丢
            rows.append(row)
    except KeyboardInterrupt:
        print("\n已中断，已采集的数据均已保存。")
    fh.close()

    if rows:
        print(f"\n已保存 {a.out}")
        good = [x for x in rows
                if x["roi_med_mm"] and isinstance(x["err_mm"], (int, float))
                and abs(x["err_mm"]) < x["true_mm"] * 0.10
                and x["frame_valid_pct"] >= 30]
        if good:
            lo = min(g["true_cm"] for g in good)
            hi = max(g["true_cm"] for g in good)
            print(f"误差<10% 且有效率≥30% 的可靠区间：{lo:.0f}–{hi:.0f} cm")
        else:
            print("没有采集到满足(误差<10% 且有效率≥30%)的距离点。")

    # openni2.unload() 在 macOS arm64 上会段错误；直接结束进程让系统回收 USB
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
