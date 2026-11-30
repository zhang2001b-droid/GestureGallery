#!/usr/bin/env python3
"""综合动作补录：逐个姿势引导你摆好，引擎按段打标签。

为什么要这么干：合成夹具只能验证"判据逻辑"，验证不了"你的手在真机上
算出来是多少"。上次拇指朝上时灵时不灵、V 完全没反应，就是因为阈值是
照合成姿势定的，和你真实的骨骼比例对不上。

用法（两个终端，或者一个终端跑引擎、这个脚本也行）：

    # 1) 启动引擎并补录（--record-labels 指向本脚本用的同一个文件）
    .venv/bin/python gesture_daemon.py --inject \
        --record-landmarks ~/gg-corpus --record-labels /tmp/gg_label

    # 2) 跑这个脚本，按提示摆姿势，每段按回车开始
    .venv/bin/python tools/record_gestures.py

    # 3) 分析（先别改任何阈值）
    .venv/bin/python tools/analyze_corpus.py ~/gg-corpus/*.jsonl
"""
import argparse
import os
import sys
import time
from pathlib import Path

# (标签, 中文说明, 保持秒数)
POSES = [
    ("idle",       "什么都不做，手自然放着", 2.5),
    ("thumb_up",   "👍 拇指朝上：其余四指蜷起，拇指竖直向上，手别动", 3.5),
    ("thumb_up",   "👍 再来一次，这次把手上抬到离镜头近一点（约 0.5m）", 3.5),
    ("victory",    "✌️ 食指中指伸直并尽量分开，其余两指收着", 3.5),
    ("victory",    "✌️ 再来一次，手离远一点（约 0.8m）", 3.5),
    ("thumb_down", "👎 拇指朝下（其余四指蜷起）", 3.0),
    ("fist",       "✊ 握拳，拇指横过掌心，钉在原位别动", 2.5),
    ("pan",        "✊ 握拳稳住后，慢慢向右移动约 10cm", 3.0),
    ("pinch",      "🤏 拇指食指捏住，保持", 2.5),
    ("pinch",      "🤏 捏住后张开到很大、停住（这是放大）", 2.5),
    ("index_up",   "☝️ 只竖食指，其余收着", 3.0),
    ("two",        "✌️ 食指和中指并拢（不要分开）", 3.0),
    ("palm_up",    "🖐 掌心朝上摊平，四指一起前后屈伸两次", 4.0),
    ("palm_down",  "🖐 掌心朝下摊平，四指一起前后屈伸两次", 4.0),
    ("raise",      "✊ 握拳，从桌面高度抬手到空中（正常速度）", 3.0),
    # 视频全屏的触发动作：先竖拇指，再把手腕转成水平（做 3 次看稳定性）
    ("rotate",     "👍 拇指朝上 → 手腕转成水平（像拧门把手），做 3 次", 8.0),
]


def set_label(path, name):
    Path(path).write_text(name + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="逐个姿势引导补录")
    ap.add_argument("--label-file", default="/tmp/gg_label",
                    help="与引擎 --record-labels 相同的路径")
    ap.add_argument("--gap", type=float, default=1.0, help="段与段之间的空白秒数")
    ap.add_argument("--hold", type=float, default=None, help="统一覆盖每段时长")
    ap.add_argument("--only", default="", help="只做某几个标签，逗号分隔")
    a = ap.parse_args()

    only = {s.strip() for s in a.only.split(",") if s.strip()}
    poses = [p for p in POSES if not only or p[0] in only]
    if not poses:
        print("没有匹配的姿势名。可选：", ", ".join(sorted({p[0] for p in POSES})))
        return 1

    set_label(a.label_file, "-")
    print(f"标签文件：{a.label_file}")
    print(f"共 {len(poses)} 段。每段先摆好姿势，再按回车开始计时。\n")
    try:
        for i, (name, hint, hold) in enumerate(poses, 1):
            hold = a.hold or hold
            print(f"[{i}/{len(poses)}] {hint}")
            input("      摆好后按回车开始…")
            set_label(a.label_file, name)
            for left in range(int(hold), 0, -1):
                print(f"      ● 保持… {left}s", end="\r", flush=True)
                time.sleep(1)
            set_label(a.label_file, "-")
            print(f"      ○ 完成（{name}，{hold:.1f}s）      ")
            time.sleep(a.gap)
    except KeyboardInterrupt:
        print("\n中断")
    finally:
        set_label(a.label_file, "-")
    print("\n补录结束。接下来跑分析：")
    print("  .venv/bin/python tools/analyze_corpus.py ~/gg-corpus/*.jsonl")
    return 0


if __name__ == "__main__":
    sys.exit(main())
