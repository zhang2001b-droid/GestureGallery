#!/usr/bin/env python3
"""彩色 / 深度离线标定与核对（不碰摄像头，只读采集好的文件）。

采集（两路可同时跑）：

    # 深度 + 红外（worker，10Hz）
    astra_depth/.venv/bin/python astra_depth/astra_depth.py \
        --save-ir /tmp/calib/ir --save-depth /tmp/calib/depth --save-hz 10 --seconds 20

    # 彩色（必须经 App 跑，终端拿不到摄像头权限）
    open -a /Applications/GestureGallery.app --args \
        --capture-color /tmp/calib/color --seconds 20

然后用本脚本：

    # 1) 时间上最近邻配对，看看两路是否都采到
    .venv/bin/python tools/calib_rgbd.py pair --color /tmp/calib/color --depth /tmp/calib/depth

    # 2) 生成彩色+深度叠加图（默认按归一化坐标直接拉伸，用于粗略看基线偏移）
    .venv/bin/python tools/calib_rgbd.py overlay --color /tmp/calib/color --depth /tmp/calib/depth

    # 3) 用棋盘格标定彩色内参（需要用户举板子采的彩色帧）
    .venv/bin/python tools/calib_rgbd.py chess --color /tmp/calib/board --cols 9 --rows 6

颜色约定：深度单位毫米，0=无效；叠加图里 TURBO 色标 300~1500mm。
"""
import argparse
import glob
import json
import os
import sys

import cv2
import numpy as np

DEPTH_MM = (300, 1500)


def load_color_dir(path):
    """返回 [(ms, filepath, w, h)]，按时间排序。"""
    rows = []
    jl = os.path.join(path, "capture.jsonl")
    if os.path.exists(jl):
        for line in open(jl):
            r = json.loads(line)
            rows.append((r["ms"], os.path.join(path, r["file"]), r.get("w", 0), r.get("h", 0)))
        return sorted(rows)
    for p in glob.glob(os.path.join(path, "color_*.png")):
        ms = int(p.rsplit("_", 1)[1].split(".")[0])
        rows.append((ms, p, 0, 0))
    return sorted(rows)


def load_npy_dir(path):
    """返回 [(ms, filepath)]，从文件名 `depth_00025_<ms>.npy` 取时间戳。"""
    rows = []
    for p in glob.glob(os.path.join(path, "*.npy")):
        ms = int(os.path.basename(p).rsplit("_", 1)[1].split(".")[0])
        rows.append((ms, p))
    return sorted(rows)


def nearest(rows, ms):
    """按时间戳找最近的一行（rows 已按 ms 排序）。"""
    if not rows:
        return None
    lo, hi = 0, len(rows) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if rows[mid][0] < ms:
            lo = mid + 1
        else:
            hi = mid
    best = lo
    if lo > 0 and abs(rows[lo - 1][0] - ms) <= abs(rows[lo][0] - ms):
        best = lo - 1
    return rows[best]


def cmd_pair(a):
    colors = load_color_dir(a.color)
    depths = load_npy_dir(a.depth)
    irs = load_npy_dir(a.ir) if a.ir else []
    print(f"color={len(colors)}  depth={len(depths)}  ir={len(irs)}")
    if not colors or not depths:
        print("FAIL 至少一路没有帧")
        return 1
    # 两路各自起止时间不同（App 启动慢），只在**重叠窗口**内评估时间错位
    lo = max(colors[0][0], depths[0][0])
    hi = min(colors[-1][0], depths[-1][0])
    span = (hi - lo) / 1000.0
    print(f"重叠窗口: {span:.1f} s")
    if span < 2.0:
        print("FAIL 两路几乎没重叠，先起彩色流、就绪后再起深度")
        return 1
    worst = 0
    npair = 0
    valid_hist = []
    center_hist = []
    for ms, cp, _, _ in colors:
        if ms < lo or ms > hi:
            continue
        d = nearest(depths, ms)
        gap = abs(d[0] - ms)
        worst = max(worst, gap)
        npair += 1
        if len(valid_hist) < 50:
            arr = np.load(d[1])
            v = arr[arr > 0]
            valid_hist.append(100.0 * v.size / arr.size)
            h, w = arr.shape
            c = arr[h // 2 - 60:h // 2 + 60, w // 2 - 60:w // 2 + 60]
            cv = c[c > 0]
            center_hist.append(int(np.median(cv)) if cv.size else 0)
    print(f"配对帧数: {npair}，最大时间错位: {worst} ms")
    print(f"深度有效率: 中位 {np.median(valid_hist):.1f}%")
    print(f"中心 120px 深度: 中位 {int(np.median(center_hist))} mm "
          f"(区间 {min(center_hist)}~{max(center_hist)})")
    ok = worst <= a.max_gap_ms
    print("配对判据:", "PASS" if ok else f"FAIL（错位 > {a.max_gap_ms}ms）")
    return 0 if ok else 1


def cmd_overlay(a):
    colors = load_color_dir(a.color)
    depths = load_npy_dir(a.depth)
    if not colors or not depths:
        print("FAIL 缺帧")
        return 1
    H = None
    if a.homography:
        H = np.loadtxt(a.homography).reshape(3, 3)
        print(f"用给定 homography {a.homography}")
    os.makedirs(a.out, exist_ok=True)
    n = 0
    for ms, cp, _, _ in colors[:: max(1, len(colors) // max(a.limit, 1))][:a.limit]:
        d = nearest(depths, ms)[1]
        color = cv2.imread(cp)
        depth = np.load(d).astype(np.float32)
        lo, hi = DEPTH_MM
        vis = np.clip((depth - lo) / (hi - lo), 0, 1)
        vis = np.where(depth > 0, vis, 0)
        vis8 = (vis * 255).astype(np.uint8)
        vis8 = cv2.applyColorMap(vis8, cv2.COLORMAP_TURBO)
        vis8[depth <= 0] = (0, 0, 0)
        # 深度图 640x480 已与彩色同尺寸；有 homography 则按它重采样
        src = vis8
        if H is not None:
            src = cv2.warpPerspective(vis8, np.linalg.inv(H),
                                      (color.shape[1], color.shape[0]))
        elif src.shape[:2] != color.shape[:2]:
            src = cv2.resize(src, (color.shape[1], color.shape[0]),
                             interpolation=cv2.INTER_NEAREST)
        blend = cv2.addWeighted(color, 0.55, src, 0.45, 0)
        side = np.hstack([color, src, blend])
        fn = os.path.join(a.out, "overlay_%05d.png" % n)
        cv2.imwrite(fn, side)
        n += 1
    print(f"写出 {n} 张叠加图 -> {a.out}（左：彩色 中：深度 右：混合）")
    return 0


def find_corners(gray, cols, rows):
    """棋盘格内角点（cols x rows 是内角点数）。"""
    flags = (cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE
             | cv2.CALIB_CB_FAST_CHECK)
    ok, corners = cv2.findChessboardCorners(gray, (cols, rows), flags)
    if not ok:
        return None
    crit = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 40, 1e-3)
    return cv2.cornerSubPix(gray, corners, (11, 11), (-1, -1), crit)


def line_dev(c, rows, cols):
    """图像里每行/列角点拟合直线的最大偏差（px）。

    与相机模型无关：纸板不平、运动模糊、局部反光都会让这些"直线"弯掉。
    实测把偏差 >1px 的视图去掉，RMS 从 1.0 掉到 0.45。
    """
    p = c.reshape(-1, 2)
    m = 0.0
    for grp in (p.reshape(rows, cols, 2), p.reshape(rows, cols, 2).transpose(1, 0, 2)):
        for line in grp:
            v = line - line.mean(0)
            _, _, vt = np.linalg.svd(v)
            m = max(m, float(np.abs(v @ vt[1]).max()))
    return m


def cmd_chess(a):
    files = sorted(glob.glob(os.path.join(a.color, "color_*.png")))
    if not files:
        print("FAIL 没有彩色帧")
        return 1
    objp = np.zeros((a.rows * a.cols, 3), np.float32)
    objp[:, :2] = np.mgrid[0:a.cols, 0:a.rows].T.reshape(-1, 2) * a.square
    obj_pts, img_pts = [], []
    size = None
    found = kept = dropped_dev = 0
    last = None
    for p in files:
        img = cv2.imread(p)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        size = gray.shape[::-1]
        c = find_corners(gray, a.cols, a.rows)
        if c is None:
            continue
        found += 1
        # 去重：姿态没动时角点几乎不变（30fps 下同一姿势有几十帧），
        # 全塞进去只会让畸变项过拟合（k3 会被推到 -2 这种离谱值）。
        if last is not None and np.abs(c - last).mean() < a.min_move_px:
            continue
        last = c.copy()
        if line_dev(c, a.rows, a.cols) > a.max_line_dev:
            dropped_dev += 1
            continue
        kept += 1
        obj_pts.append(objp)
        img_pts.append(c)
    print(f"检出 {found}/{len(files)}，去重后 {kept + dropped_dev}，"
          f"再剔除直线度 >{a.max_line_dev}px 的 {dropped_dev} 帧 → 参与标定 {kept}")
    if kept < a.min_frames:
        print(f"FAIL 可用帧不足（{kept} < {a.min_frames}），多换角度重采")
        return 1
    flags = 0 if a.full_dist else (cv2.CALIB_ZERO_TANGENT_DIST | cv2.CALIB_FIX_K3)
    rms, K, dist, _, _ = cv2.calibrateCamera(obj_pts, img_pts, size, None, None, flags=flags)
    print(f"重投影 RMS: {rms:.3f} px  模型: {'k1k2k3+p' if a.full_dist else 'k1k2 only'}")
    print("K =\n", K)
    print("dist =", dist.ravel())
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        json.dump({"image_size": list(size), "K": K.tolist(),
                   "dist": dist.ravel().tolist(), "rms": rms,
                   "views": kept, "model": "k1k2" if not a.full_dist else "k1k2k3+p",
                   "square_mm": a.square}, open(a.out, "w"), indent=2)
        print("->", a.out)
    return 0


def main():
    ap = argparse.ArgumentParser(description="彩色/深度离线标定与核对")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pair", help="最近邻配对与深度统计")
    p.add_argument("--color", required=True)
    p.add_argument("--depth", required=True)
    p.add_argument("--ir", default="")
    p.add_argument("--max-gap-ms", type=int, default=150)
    p.set_defaults(func=cmd_pair)

    p = sub.add_parser("overlay", help="彩色+深度叠加图")
    p.add_argument("--color", required=True)
    p.add_argument("--depth", required=True)
    p.add_argument("--homography", default="", help="3x3 文本，把彩色像素映射到深度像素")
    p.add_argument("--out", default="/tmp/calib/overlay")
    p.add_argument("--limit", type=int, default=6)
    p.set_defaults(func=cmd_overlay)

    p = sub.add_parser("chess", help="棋盘格标定彩色内参")
    p.add_argument("--color", required=True)
    p.add_argument("--cols", type=int, default=9, help="内角点列数")
    p.add_argument("--rows", type=int, default=6, help="内角点行数")
    p.add_argument("--square", type=float, default=25.0, help="方格边长 mm")
    p.add_argument("--min-frames", type=int, default=8)
    p.add_argument("--min-move-px", type=float, default=4.0,
                   help="与上一张相比角点平均位移小于此值就跳过（去重）")
    p.add_argument("--max-line-dev", type=float, default=0.6,
                   help="棋盘行/列直线度最大偏差（px），超过即弃用该帧")
    p.add_argument("--full-dist", action="store_true",
                   help="用完整 k1k2k3+p 模型（默认只 k1k2，更稳）")
    p.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "calib", "color_intrinsics.json"))
    p.set_defaults(func=cmd_chess)

    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
