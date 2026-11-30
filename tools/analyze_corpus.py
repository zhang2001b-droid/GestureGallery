#!/usr/bin/env python3
"""分析补录语料：每个姿势在真机上算出来是多少，卡在哪一条判据上。

这是"为什么没触发"的答案来源。合成夹具只能证明逻辑自洽；真实骨骼比例
和合成值差多少，只有补录数据知道。

    .venv/bin/python tools/analyze_corpus.py ~/gg-corpus/*.jsonl
    .venv/bin/python tools/analyze_corpus.py ~/gg-corpus/*.jsonl --label victory -v
"""
import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

# 各姿势"要触发"的事件
EXPECT = {
    "thumb_up": "fullscreen",
    "victory": "close",
    "pinch": "zoom_in/zoom_out",
    "index_up": "prev（需挥动）",
    "two": "next（需挥动）",
    "pan": "pan_begin",
    "palm_up": "prev",
    "palm_down": "next",
}

KEYS = ("curl", "idx", "d37", "thext", "thdy", "thax", "pinch", "gap", "spread", "fe", "pu")


def pct(vals, q):
    if not vals:
        return None
    vals = sorted(vals)
    i = min(len(vals) - 1, max(0, int(round((len(vals) - 1) * q))))
    return vals[i]


def fmt(v, nd=2):
    return "-" if v is None else f"{v:.{nd}f}"


def load(paths):
    frames, meta, others = [], None, []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                k = rec.get("k")
                if k == "meta":
                    meta = rec
                elif k == "frame":
                    frames.append(rec)
                else:
                    others.append(rec)
    return meta, frames, others


def diagnose(meta, frames, others):
    """0 帧的时候，把"为什么"直接说出来 —— 空文件本身不含线索。"""
    errors = [r for r in others if r.get("k") == "error"]
    idles = [r for r in others if r.get("k") == "idle"]
    if any("camera" in (e.get("why") or "") for e in errors):
        print("❌ 摄像头没打开（引擎记录了 camera-unavailable）。")
        print("   检查：① 菜单栏版是否已退出（它占着摄像头）② 终端是否有摄像头权限")
        print("   快速自检：.venv/bin/python tools/check_camera.py")
        return
    if not frames and not idles:
        print("❌ 引擎没有进入采集循环：既没有帧，也没有心跳。")
        print("   多半是启动即失败（摄像头/单实例锁/参数）。把终端 A 的输出看一下。")
        return
    if not frames and idles:
        from collections import Counter
        c = Counter(i.get("why") for i in idles)
        print(f"❌ 引擎在跑（{len(idles)} 秒心跳），但没有一帧手被送进状态机。原因：")
        names = {"no-hand": "画面里没检测到手（离太远/太暗/手不在画面）",
                 "out-of-range": "手超出距离范围（hand_min_m~hand_max_m）",
                 "cover": "手贴近镜头被判为遮挡",
                 "zone": "手在操作区之外",
                 "calib": "正在标定操作区",
                 "paused": "引擎被暂停"}
        for why, n in c.most_common():
            print(f"     {names.get(why, why)}  ×{n}s")
        print("   先跑一次 --verbose 看 hand= 字段有没有变过。")


def group(frames):
    g = defaultdict(list)
    for fr in frames:
        g[fr.get("lb") or "-"].append(fr)
    return g


def summarize(label, rows):
    m = [r.get("m") or {} for r in rows]
    n = len(rows)
    ev = Counter()
    for r in rows:
        for e in r.get("ev") or []:
            ev[e[0] if isinstance(e, list) else e] += 1
    print(f"\n=== {label}  ({n} 帧) ===")
    if n < 5:
        print("  帧数太少，跳过（手可能没被检测到）")
        return
    print("  事件:", dict(ev) or "（无）")
    print("  判据  " + "  ".join(f"{k:>6s}" for k in KEYS) + "   （min / 中位 / max）")
    for k in KEYS:
        vals = [x[k] for x in m if isinstance(x.get(k), (int, float))]
        if not vals:
            continue
        print(f"  {k:5s} " + "  ".join(
            f"{fmt(v):>6s}" for v in (min(vals), pct(vals, 0.5), max(vals))))

    # 静态手势逐条判据：告诉用户到底卡在哪一条
    exts = [x.get("ext") for x in m if isinstance(x.get("ext"), list) and len(x["ext"]) == 4]
    if exts:
        for j, name in enumerate(("食指", "中指", "无名指", "小指")):
            vals = [e[j] for e in exts]
            print(f"  ext-{name}: 中位 {fmt(pct(vals,0.5))}  min {fmt(min(vals))}  max {fmt(max(vals))}")

    if label in ("thumb_up", "thumb_down"):
        c1 = sum(1 for x in m if (x.get("curl") or 0) >= 3)
        c2 = sum(1 for x in m if (x.get("idx") or 0) < 1.15)
        c3 = sum(1 for x in m if (x.get("d37") or 0) >= 0.32)
        print(f"  闸门：curl>=3 {c1}/{n}   idx<1.15 {c2}/{n}   d37>=0.32 {c3}/{n}"
              f"   → 三条都过 {sum(1 for x in m if (x.get('curl') or 0)>=3 and (x.get('idx') or 0)<1.15 and (x.get('d37') or 0)>=0.32)}/{n}")
        print("  提示：三条全过还是没触发，就是拇指方向的 dy/轴比在挡（看下面的 ext 与实测 y）")
    if label == "victory":
        c = Counter()
        for x in m:
            e = x.get("ext") or [0, 0, 0, 0]
            c["食指伸直"] += e[0] >= 1.15
            c["中指伸直"] += e[1] >= 1.15
            c["无名指收"] += e[2] < 1.10
            c["小指收"] += e[3] < 1.10
            c["张够开"] += (x.get("gap") or 0) >= 0.55
            c["全过"] += (e[0] >= 1.15 and e[1] >= 1.15 and e[2] < 1.10
                         and e[3] < 1.10 and (x.get("gap") or 0) >= 0.55)
        for k, v in c.items():
            print(f"  闸门：{k:6s} {v}/{n}")


def main():
    ap = argparse.ArgumentParser(description="补录语料分析")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--label", default="", help="只看某个标签")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    meta, frames, others = load(a.files)
    if not frames:
        print(f"文件 {len(a.files)} 个，帧 0，其他记录 {len(others)}")
        diagnose(meta, frames, others)
        return 1
    print(f"文件 {len(a.files)} 个，帧 {len(frames)}")
    if meta:
        g = meta.get("gestures") or {}
        print("录制时的手感参数:", {k: g[k] for k in sorted(g)} if g else "（未记录）")
    g = group(frames)
    for label in sorted(g, key=lambda k: (k == "-", k)):
        if a.label and label != a.label:
            continue
        summarize(label, g[label])
    print("\n建议：先看 thumb_up / victory 两段哪条闸门没过，再决定调哪个阈值。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
