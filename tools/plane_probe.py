#!/usr/bin/env python3
"""静止平面探针：判断"桌面上 5mm 变化"在这台 Astra Pro 上是否可行。

为什么要拍静止平面：拿"人在打字"的场景帧算噪声，量到的是呼吸和手的运动（实测时间
SD 7.4mm），不是传感器噪声。必须在真正静止的平面上测，才分得清系统误差与随机噪声。

    # 1) 采集（深度 worker 不需要 TCC 权限；采集时人不要入画、物体不要动）
    .venv/bin/python tools/plane_probe.py capture --dir /tmp/plane --seconds 10

    # 2) 分析
    .venv/bin/python tools/plane_probe.py analyze --dir /tmp/plane
    .venv/bin/python tools/plane_probe.py analyze --dir /tmp/plane --range 500,800   # 只看棋盘板

判定口径（Phase 3 的 d>5mm 阈值）分两层，因为它们回答的是不同问题：

- **单像素阈值**：看平面内残差 SD。SD 2mm 就意味着 5mm 只有 2.5σ，整幅图会冒出
  成千上万个假"变化点"——单像素 5mm 几乎必然不可用。
- **补丁级检测**（真正要用的统计量）：取 32×32 或 64×64 补丁的深度中位数，
  看它在静止时的时间 SD。深度量化是 1mm，中位数一秒钟内极稳，所以补丁级
  5mm 通常远远可分。

还要看**整幅平面的绝对漂移**（帧间平面常量项）：传感器随温度/曝光会整体偏零点几
毫米到几毫米。若基线存的是"昨天量到的绝对深度"，这个漂移会吃掉你的阈值；
正确的比法是同一次会话内的相对变化。
"""
import argparse
import glob
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
WORKER_PY = ROOT / "astra_depth/.venv/bin/python"
WORKER = ROOT / "astra_depth/astra_depth.py"


def cmd_capture(a):
    out = Path(a.dir)
    out.mkdir(parents=True, exist_ok=True)
    cmd = [str(WORKER_PY), str(WORKER), "--save-depth", str(out),
           "--save-hz", str(a.hz), "--seconds", str(a.seconds)]
    if a.ir:
        cmd += ["--save-ir", str(out / "ir")]
    print("采集 %.0fs 到 %s —— 保持平面静止、人不要入画" % (a.seconds, out), flush=True)
    return subprocess.call(cmd)


def fit_plane_ransac(u, v, invz, tol_mm, iters=1500, seed=0):
    """拟合 1/z = a*u + b*v + c（针孔模型下任意平面精确成立，不需要内参）。"""
    rng = np.random.default_rng(seed)
    n = u.size
    A = np.stack([u, v, np.ones(n)], axis=1)
    best = (0, None)
    with np.errstate(divide="ignore", invalid="ignore"):
        for _ in range(iters):
            i = rng.choice(n, 3, replace=False)
            try:
                p = np.linalg.lstsq(A[i], invz[i], rcond=None)[0]
            except np.linalg.LinAlgError:
                continue
            res = np.abs(1.0 / invz - 1.0 / (A @ p)) * 1000.0
            k = int(np.sum(np.isfinite(res) & (res < tol_mm)))
            if k > best[0]:
                best = (k, p)
    if best[1] is None or best[0] < 200:
        return None
    return best[1]


def refine_plane(u, v, invz, p, tol_mm, rounds=5):
    """内点重估 + 按 MAD 收紧，直到收敛。返回 p 与内点掩码。"""
    z = 1.0 / invz
    m = np.ones(u.size, bool)
    for _ in range(rounds):
        A = np.stack([u[m], v[m], np.ones(m.sum())], axis=1)
        p = np.linalg.lstsq(A, invz[m], rcond=None)[0]
        res = z - 1.0 / (p[0] * u + p[1] * v + p[2])
        med = np.median(res[m])
        s = 1.4826 * np.median(np.abs(res[m] - med))
        # 阈值上限必须封顶：画面里混进别的表面时 MAD 会被撑大，
        # 不封顶的话"收紧"这一步会把它们全收进来，残差统计就失效了
        m_new = np.abs(res - med) < min(3.0 * tol_mm, max(tol_mm, 3.0 * s))
        if np.array_equal(m_new, m):
            break
        m = m_new
    return p, m


def load_frames(d, step):
    files = sorted(glob.glob(str(Path(d) / "depth_*.npy")))
    return [np.load(f) for f in files[::step]]


def cmd_analyze(a):
    frames = load_frames(a.dir, a.step)
    if len(frames) < 3:
        print("FAIL 帧数不足，先跑 capture")
        return 1

    lo, hi = (a.range.split(",") if a.range else ("0", "20000"))
    lo, hi = float(lo), float(hi)
    H, W = frames[0].shape

    ps, masks, zs = [], [], []
    for d in frames:
        ys, xs = np.nonzero((d > lo) & (d < hi))
        if xs.size < 5000:
            continue
        u, v = xs.astype(np.float64), ys.astype(np.float64)
        z = d[ys, xs].astype(np.float64)
        p = fit_plane_ransac(u, v, 1.0 / z, a.find_tol)
        if p is None:
            continue
        p, m = refine_plane(u, v, 1.0 / z, p, a.tol)
        if m.sum() < 3000:
            continue
        ps.append(p)
        masks.append((ys, xs, z, m))
        zs.append(float(np.median(z[m])))
    if len(ps) < 3:
        print("FAIL 拟合不到稳定的平面（画面里没有够大的平整表面，或用 --range 限定）")
        return 1

    print(f"帧数 {len(ps)}，平面深度 中位 {np.median(zs):.0f} mm")
    # 选 Z 最接近中位的帧作为代表
    k = int(np.argmin(np.abs(np.array(zs) - np.median(zs))))
    ys, xs, z, m = masks[k]

    # --- 1) 空间（单帧内）残差 ---
    # 平面参数只用内点拟合（抗飞点/小遮挡），但**评估必须在全部带内像素上做**：
    # 真正的平面若有系统性弯曲，按内点裁剪会正好把弯曲当离群点扔掉，
    # 于是"完美平面"——静默成功。弯曲必须留在统计里，所以只在这个统计里用稳健量
    # （MAD 不受边缘飞点影响，却照样看得见弯曲）。
    # 评估掩码用**宽容差**：6mm 的弯曲要留在统计里，别的物体（往往几十上百 mm）要排除
    rsds, p99s, biases, inl_pct, drop_pct = [], [], [], [], []
    for p, (yy, xx, zz, mm) in zip(ps, masks):
        res = zz - 1.0 / (p[0] * xx + p[1] * yy + p[2])
        me = np.abs(res) < a.eval_tol
        if me.sum() < 2000:
            continue
        rsds.append(1.4826 * np.median(np.abs(res[me] - np.median(res[me]))))
        p99s.append(np.percentile(np.abs(res[me]), 99))
        inl_pct.append(100.0 * mm.mean())
        drop_pct.append(100.0 * (1.0 - me.mean()))
        bias = np.full((a.grid, a.grid), np.nan)
        for gy in range(a.grid):
            for gx in range(a.grid):
                c = (yy * a.grid // H == gy) & (xx * a.grid // W == gx) & me
                if c.sum() > 100:
                    bias[gy, gx] = np.median(res[c])
        biases.append(bias)
    rsds, p99s = np.array(rsds), np.array(p99s)
    bias_absmax = np.array([np.nanmax(np.abs(b)) for b in biases])

    if np.median(rsds) > 20.0 or np.median(inl_pct) < 30.0:
        print(f"WARN 带内内点占比 {np.median(inl_pct):.0f}%、残差 SD {np.median(rsds):.0f} mm —— "
              f"画面里不止一个表面，统计量没有意义。用 --range 限定一块真正平整的区域再跑。")
    print(f"带内内点占比: 中位 {np.median(inl_pct):.0f}%，"
          f"超出 ±{a.eval_tol:.0f}mm 被排除: 中位 {np.median(drop_pct):.0f}%")
    print(f"单帧平面残差 SD(稳健): 中位 {np.median(rsds):.2f} mm，p90 {np.percentile(rsds, 90):.2f} mm")
    print(f"单帧残差 |p99|（含边缘飞点）: 中位 {np.median(p99s):.2f} mm")
    print(f"{a.grid}x{a.grid} 分区中位偏差 |max|: 中位 {np.median(bias_absmax):.2f} mm，"
          f"p90 {np.percentile(bias_absmax, 90):.2f} mm")
    print("\n典型帧分区中位偏差（mm，行=上到下，列=左到右）：")
    print(np.array2string(biases[k], precision=1, suppress_small=True))

    # --- 2) 整幅平面的绝对漂移 ---
    offs = np.array([1.0 / p[2] for p in ps])
    print(f"\n整幅平面常量项漂移: SD {np.std(offs):.2f} mm，峰峰 {np.ptp(offs):.2f} mm")

    # --- 3) 补丁级时间噪声（真正的检测统计量） ---
    D = np.stack([np.asarray(f, np.float32) for f in frames])
    y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
    verdict_patch = float("nan")
    for ps_px in (32, 64):
        vals = []
        for yy in range(y0, y1 - ps_px + 2, ps_px):
            for xx in range(x0, x1 - ps_px + 2, ps_px):
                patch = D[:, yy:yy + ps_px, xx:xx + ps_px]
                # 逐帧取中位（跳过空洞）；只要大多数帧该补丁够满就能统计
                med = np.array([np.median(pp[pp > 0]) if (pp > 0).mean() > 0.9 else np.nan
                                for pp in patch])
                if np.isnan(med).mean() > 0.1:
                    continue
                vals.append(np.nanstd(med))
        if vals:
            v = np.array(vals)
            print(f"{ps_px}x{ps_px} 补丁中位深度时间 SD: n={len(v)} 中位 {np.median(v):.2f} "
                  f"p90 {np.percentile(v, 90):.2f} mm")
            if ps_px == 32:
                verdict_patch = float(np.percentile(v, 90))   # 取 p90 做保守判定

    # --- 4) 结论 ---
    single_ok = np.median(rsds) <= 1.5 and np.median(bias_absmax) <= 2.0
    patch_ok = verdict_patch <= 1.5
    print()
    print("结论：")
    print(f"  - 单像素阈值 5mm：{'可用' if single_ok else '不可用'}"
          f"（残差 SD {np.median(rsds):.2f} mm，分区偏差 {np.median(bias_absmax):.2f} mm）")
    if np.isnan(verdict_patch):
        print("  - 补丁级(32px) 5mm：无法评估（补丁太少或空洞太多）")
    else:
        print(f"  - 补丁级(32px) 5mm：{'可用' if patch_ok else '偏紧'}（时间 SD {verdict_patch:.2f} mm）")
    print(f"  - 整幅绝对漂移 {np.ptp(offs):.1f} mm 峰峰 → 基线必须是本次会话内的相对量")
    if np.median(bias_absmax) > 1.0:
        print(f"  - 表面有静态弯曲 ±{np.median(bias_absmax):.1f} mm：它不随时间变，"
              f"但必须按分区存基线才能消掉")
    return 0


def main():
    ap = argparse.ArgumentParser(description="静止平面探针（5mm 可行性）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("capture")
    p.add_argument("--dir", required=True)
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--hz", type=float, default=10.0)
    p.add_argument("--ir", action="store_true")
    p.set_defaults(func=cmd_capture)
    p = sub.add_parser("analyze")
    p.add_argument("--dir", required=True)
    p.add_argument("--step", type=int, default=1, help="每隔几帧取一帧")
    p.add_argument("--range", default="", help="只看这个深度带，如 500,800")
    p.add_argument("--tol", type=float, default=4.0, help="内点精修的残差阈值（mm）")
    p.add_argument("--find-tol", type=float, default=8.0, help="RANSAC 找平面的容差（mm）")
    p.add_argument("--eval-tol", type=float, default=15.0,
                   help="评估残差的容差（mm）；要比要发现的弯曲大，比别的物体小")
    p.add_argument("--grid", type=int, default=4)
    p.set_defaults(func=cmd_analyze)
    a = ap.parse_args()
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
