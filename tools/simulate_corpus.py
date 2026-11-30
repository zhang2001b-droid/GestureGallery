#!/usr/bin/env python3
"""用当前代码重放补录语料：每个姿势"认得出吗 / 触发了吗"。

合成夹具只能证明判据逻辑；真机语料才能回答"我这只手现在认不认得出"。
两个指标分开看，因为它们是两件事：

  识别率 = 标签窗口内，状态机把这一帧判成对应姿势的比例（判据够不够宽）
  触发   = 窗口内是否真的发出了对应事件（持握时长、去抖、互斥是否卡住）

    .venv/bin/python tools/simulate_corpus.py ~/gg-corpus/*.jsonl
"""
import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gesture_daemon as gd  # noqa: E402


class Landmarks:
    def __init__(self, pts):
        self.pts = [SimpleNamespace(x=p[0], y=p[1], z=p[2]) for p in pts]

    def __iter__(self):
        return iter(self.pts)

    def __getitem__(self, i):
        return self.pts[i]

    def __len__(self):
        return len(self.pts)


# 标签 -> (期望的静态姿势名, 期望事件)
STATIC = {"thumb_up": ("thumb_up", "fullscreen"),
          "thumb_down": ("thumb_down", None),
          "victory": ("victory", "close")}
EXPECT_EVENT = {"pan": "pan_begin", "palm_up": "prev", "palm_down": "next",
                "pinch": "zoom_in"}


def load(paths):
    meta, recs = None, []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if r.get("k") == "meta":
                    meta = r
                elif r.get("k") in ("frame", "reset", "label"):
                    recs.append(r)
    return meta, recs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()

    meta, recs = load(a.files)
    profiles = (meta or {}).get("profiles") or {}
    # 用**当前代码的默认阈值**重放：meta 里钉的是录制当时的旧参数
    args = gd.build_parser().parse_args([])
    g = gd.resolve_gestures(args, None)
    ctrl = gd.Controller(gd.resolve(profiles, "", "") if profiles else {},
                         open_at=g["zoom_open"], out_peak_delta=g["zoom_out_peak"],
                         zoom_gap=g["zoom_gap"], pan_smooth=g["pan_smooth"],
                         pan_deadzone=g["pan_deadzone"],
                         static_hold=g["static_hold"],
                         victory_gap=g["victory_gap"])
    ctrl.swipe_active = True

    frames_by_label = Counter()
    recognized = defaultdict(Counter)
    events_by_label = defaultdict(Counter)
    cur = "-"
    for r in recs:
        k = r.get("k")
        if k == "label":
            cur = r.get("name") or "-"
            continue
        if k == "reset":
            ctrl.reset(r.get("reason", "replay"))
            continue
        lb = r.get("lb") or cur
        lm = Landmarks(r["lm"])
        wl = Landmarks(r["wl"]) if r.get("wl") else None
        ev, _ratio, _state = ctrl.update(lm, r["t"], allow_pan=r.get("ap", True),
                                         wl=wl, hl=r.get("hl") or "")
        # 事件按"当前标签"记（识别率看的是帧本身属于哪一段）
        for e in ev:
            events_by_label[lb][e[0] if isinstance(e, tuple) else e] += 1
        if lb != "-":
            frames_by_label[lb] += 1
            if lb in STATIC:
                recognized[lb][ctrl.static_pose == STATIC[lb][0]] += 1

    print(f"文件 {len(a.files)} 个，重放帧 {sum(frames_by_label.values())}（未标注段不计入表格）\n")
    print(f"{'标签':11s} {'帧':>5s} {'识别率':>8s}  触发事件")
    print("-" * 66)
    bad = 0
    for lb in sorted(frames_by_label):
        n = frames_by_label[lb]
        rec = "-"
        if lb in STATIC:
            hit = recognized[lb].get(True, 0)
            rec = f"{100.0 * hit / n:5.1f}%"
            if hit / n < 0.30:
                bad += 1
                rec += " ❌"
        ev = ", ".join(f"{k}×{v}" for k, v in events_by_label[lb].most_common()) or "（无）"
        want = STATIC[lb][1] if lb in STATIC else EXPECT_EVENT.get(lb)
        flag = ""
        if want and want not in events_by_label[lb]:
            # 触发可能落在上一段（手先摆好再按回车），所以只提示、不算失败
            flag = "  ⚠️ 本段未见（可能在段间触发）"
        print(f"{lb:11s} {n:5d} {rec:>8s}  {ev}{flag}")

    print()
    print("识别率 = 该段里被判成对应姿势的帧占比（判据够不够宽）")
    print("触发   = 本段内是否出现对应事件；没出现也可能是在段间就触发了（不会重复发）")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
