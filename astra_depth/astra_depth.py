#!/usr/bin/env python3
"""读取 Orbbec Astra Pro 深度（经 ./dist 里的 arm64 OpenNI2 构建）。

作为模块用：
    from astra_depth import DepthCamera
    with DepthCamera() as cam:
        d = cam.read_depth()     # (480,640) uint16 毫米，0=无效

命令行（测作用范围 / 看读数）：
    python astra_depth.py                 # 每 0.5s 打印一行统计
    python astra_depth.py --json          # 每行 JSON（便于记录/分析）
    python astra_depth.py --frames 30     # 读 30 帧后退出
"""
import argparse
import json
import os
import sys
import time

import numpy as np
from openni import openni2

DIST = os.environ.get(
    "ASTRA_DEPTH_DIST",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist"),
)


class DepthCamera:
    def __init__(self, width=640, height=480, fps=30):
        openni2.initialize(os.path.abspath(DIST))
        self.dev = openni2.Device.open_any()
        self.stream = self.dev.create_depth_stream()
        self.stream.set_video_mode(openni2.VideoMode(
            pixelFormat=openni2.PIXEL_FORMAT_DEPTH_1_MM,
            resolutionX=width, resolutionY=height, fps=fps))
        self.stream.start()
        self.ir = None

    def open_ir(self, width=640, height=480, fps=30):
        """同设备再开一路红外（GRAY16）。与深度共用镜头，内参与深度一致。"""
        self.ir = self.dev.create_ir_stream()
        self.ir.set_video_mode(openni2.VideoMode(
            pixelFormat=openni2.PIXEL_FORMAT_GRAY16,
            resolutionX=width, resolutionY=height, fps=fps))
        self.ir.start()

    def read_depth(self):
        f = self.stream.read_frame()
        return np.frombuffer(f.get_buffer_as_uint16(), dtype=np.uint16).reshape(
            f.height, f.width).copy()

    def read_ir(self):
        f = self.ir.read_frame()
        return np.frombuffer(f.get_buffer_as_uint16(), dtype=np.uint16).reshape(
            f.height, f.width).copy()

    def close(self):
        try:
            if self.ir is not None:
                self.ir.stop()
        except Exception:
            pass
        try:
            self.stream.stop()
        except Exception:
            pass
        try:
            self.dev.close()
        except Exception:
            pass
        # 注意：故意不调用 openni2.unload()——它在 macOS arm64 上会段错误。
        # 进程退出由系统回收 USB 资源即可。

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def depth_grid(d, cols=32, rows=24, pct=20):
    """把深度帧降成 cols×rows 的粗网格（每格取有效像素的 pct 分位，无效=0）。

    主程序用它在手部像素附近取真实距离；粗到几厘米一格，足以吸收
    彩色/深度的视场与基线偏移，不追求逐像素对齐。
    """
    h, w = d.shape
    ch, cw = h // rows, w // cols
    g = d[:rows * ch, :cols * cw].reshape(rows, ch, cols, cw)
    g = g.transpose(0, 2, 1, 3).reshape(rows, cols, ch * cw)
    valid = g > 0
    cnt = valid.sum(axis=2)
    # 只对有效像素取分位：无效填大值并排序，前 cnt 个即有效值
    gs = np.sort(np.where(valid, g, np.iinfo(np.uint16).max), axis=2)
    idx = np.clip((cnt * pct / 100.0).astype(np.int32), 0, np.maximum(cnt - 1, 0))
    p = np.take_along_axis(gs, idx[..., None], axis=2)[..., 0]
    out = np.where(cnt > 0, p, 0).astype(np.int32)
    return out.ravel().tolist()


def frame_stats(d, roi=120, band=(400, 1200)):
    h, w = d.shape
    cy, cx = h // 2, w // 2
    r = d[cy - roi // 2:cy + roi // 2, cx - roi // 2:cx + roi // 2]
    rv = r[r > 0]
    fv = d[d > 0]
    lo, hi = band
    # 工作区 [lo,hi] 像素占比；<lo 的近处像素占比（贴太近）。0 值天然不计入。
    near_pct = 100.0 * np.count_nonzero((d >= lo) & (d <= hi)) / d.size
    close_pct = 100.0 * np.count_nonzero((d > 0) & (d < lo)) / d.size
    return {
        "center": int(d[cy, cx]),
        "roi_med": int(np.median(rv)) if rv.size else 0,
        "roi_valid_pct": round(100.0 * rv.size / r.size, 1),
        "frame_med": int(np.median(fv)) if fv.size else 0,
        "frame_valid_pct": round(100.0 * fv.size / d.size, 1),
        "near_pct": round(near_pct, 1),
        "close_pct": round(close_pct, 1),
        "min": int(fv.min()) if fv.size else 0,
        "max": int(fv.max()) if fv.size else 0,
    }


def capture(cam, a):
    """把红外 / 深度帧按固定频率存成 .npy（Phase 0/2 标定用）。

    用 .npy 而不是 PNG：不依赖 cv2、不丢位深、离线脚本 numpy 直接读。
    每帧在 capture.jsonl 里记时间戳，便于和彩色采集对齐。
    """
    from pathlib import Path

    dirs = {}
    for key, d in (("ir", a.save_ir), ("depth", a.save_depth)):
        if d:
            p = Path(d)
            p.mkdir(parents=True, exist_ok=True)
            dirs[key] = p
    if "ir" in dirs:
        cam.open_ir()
        print("ir stream started", flush=True)
    meta = open(next(iter(dirs.values())) / "capture.jsonl", "w")
    n = 0
    t0 = time.time()
    period = 1.0 / max(a.save_hz, 0.5)
    try:
        while True:
            tick = time.time()
            rec = {"n": n}
            if "ir" in dirs:
                ir = cam.read_ir()
                ms = int(time.time() * 1000)
                fn = "ir_%05d_%d.npy" % (n, ms)
                np.save(dirs["ir"] / fn, ir)
                rec["ir"], rec["ir_ms"] = fn, ms
            if "depth" in dirs:
                d = cam.read_depth()
                ms = int(time.time() * 1000)
                fn = "depth_%05d_%d.npy" % (n, ms)
                np.save(dirs["depth"] / fn, d)
                rec["depth"], rec["depth_ms"] = fn, ms
            rec["t_ms"] = int((time.time() - t0) * 1000)
            meta.write(json.dumps(rec) + "\n")
            meta.flush()
            n += 1
            if a.seconds and time.time() - t0 >= a.seconds:
                break
            if a.frames and n >= a.frames:
                break
            dt = period - (time.time() - tick)
            if dt > 0:
                time.sleep(dt)
    except KeyboardInterrupt:
        pass
    finally:
        meta.close()
    print("captured %d frames -> %s" % (n, [str(p) for p in dirs.values()]), flush=True)
    sys.stdout.flush()
    os._exit(0)


def main():
    ap = argparse.ArgumentParser(description="Astra Pro 深度读数 / 作用范围测量")
    ap.add_argument("--json", action="store_true", help="每行输出 JSON")
    ap.add_argument("--interval", type=float, default=0.5, help="打印间隔秒")
    ap.add_argument("--frames", type=int, default=0, help="读多少帧后退出（0=一直）")
    ap.add_argument("--roi", type=int, default=120, help="中心 ROI 边长像素")
    ap.add_argument("--band", default="400,1200",
                    help="工作区近距离区间毫米 lo,hi（默认 400,1200）")
    ap.add_argument("--grid", default="32,24",
                    help="JSON 里附带深度网格尺寸 cols,rows（默认 32,24）")
    ap.add_argument("--out", default="",
                    help="把 JSON 行写到该文件（自开文件，绕开父进程管道 fd）")
    ap.add_argument("--save-ir", default="", help="把红外帧存成 .npy 到该目录（标定用）")
    ap.add_argument("--save-depth", default="", help="把深度帧存成 .npy 到该目录（标定用）")
    ap.add_argument("--save-hz", type=float, default=10.0, help="存帧频率（默认 10Hz）")
    ap.add_argument("--seconds", type=float, default=0.0, help="存帧持续秒数（0=一直）")
    a = ap.parse_args()
    gcols, grows = (int(x) for x in a.grid.split(","))
    band = tuple(float(x) for x in a.band.split(","))

    cam = DepthCamera()
    if a.save_ir or a.save_depth:
        capture(cam, a)
    out_file = open(a.out, "w") if a.out else None
    n = 0
    t0 = time.time()
    try:
        while True:
            d = cam.read_depth()
            s = frame_stats(d, a.roi, band)
            if a.json:
                s["t_ms"] = int((time.time() - t0) * 1000)
                s["gcols"] = gcols
                s["grows"] = grows
                s["grid"] = depth_grid(d, gcols, grows)
                line = json.dumps(s)
                if out_file is not None:
                    out_file.write(line + "\n")
                    out_file.flush()
                else:
                    print(line, flush=True)
            else:
                print(
                    f"center={s['center']:4d}  "
                    f"ROI med={s['roi_med']:4d} valid={s['roi_valid_pct']:4.0f}%  "
                    f"frame med={s['frame_med']:4d} valid={s['frame_valid_pct']:4.0f}%  "
                    f"near={s['near_pct']:.0f}% close={s['close_pct']:.0f}% "
                    f"min={s['min']} max={s['max']}",
                    flush=True,
                )
            n += 1
            if a.frames and n >= a.frames:
                break
            time.sleep(max(0.0, a.interval))
    except KeyboardInterrupt:
        pass

    # openni 的 ctypes 终结器在 macOS arm64 退出时会段错误；硬退出绕过收尾
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
