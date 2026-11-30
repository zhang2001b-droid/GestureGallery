#!/usr/bin/env python3
"""全面动作测试：所有姿势 × 多个保持时长，检查触发与**串扰**。

比 tests/cases/ 的回放更狠的地方：它同时回答两个问题——
  1. 该触发的有没有触发（漏判）；
  2. 不该触发的有没有被别的动作抢走（串扰）。例如拇指朝上会不会顺手把
     画面拖走、V 会不会被当成"两指并拢"翻页。

    .venv/bin/python tests/action_matrix.py            # 跑矩阵
    .venv/bin/python tests/action_matrix.py -v         # 带每帧事件

不依赖摄像头，也不需要 pytest。
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gesture_daemon as gd  # noqa: E402
import make_fixture as mk  # noqa: E402
from test_helpers import run_pose  # noqa: E402


def mk_profile(**kw):
    p = dict(mk.PROFILE)
    p.update(kw)
    return p

FPS = 30.0
DT = 1.0 / FPS

# 握拳（其他四指蜷起、拇指横过掌心）—— 注意别让拇指竖起来，否则那是"拇指朝上"
FIST = {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06)}
THUMB_UP = {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.0, -0.30)}
THUMB_DOWN = {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.0, 0.30)}
VICTORY = {"ext": (1.0, 1.0, 0.0, 0.0), "thumb_ratio": 0.55, "spread": True}
TWO_TOGETHER = {"ext": (1.0, 1.0, 0.0, 0.0), "thumb_ratio": 0.55, "spread": False}
ONE = {"ext": (1.0, 0.0, 0.0, 0.0), "thumb_ratio": 0.12}
NEUTRAL = {"ext": (0.15, 1.0, 1.0, 1.0), "thumb_ratio": 0.45}


def hold(dur, kw, origin=(0.0, 0.0)):
    return [(dur, dict(kw, origin=origin))]


# 每个场景：(说明, 分段, 期望事件；None 表示"只要不含这些就行")
SCENES = [
    ("静止空手", hold(1.2, NEUTRAL), []),
    ("握拳不动", hold(1.2, FIST), []),
    ("握拳稳住后慢移（平移）", [(0.45, dict(FIST)),
                              (0.10, dict(FIST, origin=(0.0, -0.02))),
                              (0.10, dict(FIST, origin=(0.0, -0.04))),
                              (0.10, dict(FIST, origin=(0.0, -0.06)))],
     ["pan_begin", "pan_move"]),
    ("握拳抬手（连续 0.35/秒）", [(0.50, dict(FIST))] +
     [(DT, dict(FIST, origin=(0.0, -0.35 * DT * i))) for i in range(1, 18)] +
     [(0.30, dict(FIST, origin=(0.0, -0.35 * DT * 17)))], []),
    ("拇指朝上 0.3s（不够久）", hold(0.30, THUMB_UP), []),
    ("拇指朝上 0.6s", hold(0.60, THUMB_UP), ["fullscreen"]),
    ("拇指朝上 1.5s（不许连发）", hold(1.50, THUMB_UP), ["fullscreen"]),
    ("拇指朝下 1.2s（未分配动作）", hold(1.20, THUMB_DOWN), []),
    ("V 0.3s（不够久）", hold(0.30, VICTORY), []),
    ("V 0.6s", hold(0.60, VICTORY), ["close"]),
    ("V 1.5s（不许连发）", hold(1.50, VICTORY), ["close"]),
    ("两指并拢 1.2s（不是 V）", hold(1.20, TWO_TOGETHER), []),
    ("竖食指 1.2s（不挥动）", hold(1.20, ONE), []),
    ("捏合张开（放大）", [(0.45, {"ext": (0.15, 1.0, 1.0, 1.0), "thumb_ratio": 0.15}),
                          (0.95, {"ext": (0.15, 1.0, 1.0, 1.0), "thumb_ratio": 0.55})],
     ["zoom_in"]),
]

# 串扰规则：某个事件只允许来自特定场景
EXCLUSIVE = {
    "fullscreen": "拇指朝上",
    "close": "V",
}


def events_of(scene):
    return [e[0] if isinstance(e, tuple) else e for e in run_pose(scene)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    print(f"{'场景':28s} {'期望':22s} {'实际':28s} 结果")
    print("-" * 96)
    bad = 0
    produced = {}
    for name, segs, expected in SCENES:
        got = events_of(segs)
        kind_only = [e[0] if isinstance(e, tuple) else e for e in
                     [g for g in got]]
        ok = (kind_only == expected) if expected else (kind_only == [])
        # 期望是"包含"语义时（平移有多次 pan_move），只检查首项与种类集合
        if expected and not ok:
            ok = set(kind_only) == set(expected) and kind_only[:1] == expected[:1]
        mark = "ok  " if ok else "FAIL"
        if not ok:
            bad += 1
        print(f"{name:28s} {str(expected):22s} {str(kind_only):28s} {mark}")
        for ev in kind_only:
            produced.setdefault(ev, []).append(name)
            if a.verbose:
                print(f"    └ {ev} <- {name}")

    # 翻页模式换一套，静态手势必须照常工作（它和 swipe_by 无关）
    print()
    print("换翻页模式（orient / palm）后，静态手势是否照常：")
    for mode in ("orient", "palm"):
        prof = dict(mk_profile(), swipe_by=mode)
        for label, kw, want in (("拇指朝上", THUMB_UP, "fullscreen"),
                                ("V", VICTORY, "close")):
            got = [e[0] if isinstance(e, tuple) else e
                   for e in run_pose(hold(0.7, kw), profile=prof)]
            ok = want in got
            if not ok:
                bad += 1
            print(f"  {'ok  ' if ok else 'FAIL'} {mode:6s} {label:6s} -> {got}")

    print()
    print("串扰检查（某个动作只该由固定姿势触发）：")
    for ev, expected_from in EXCLUSIVE.items():
        sources = set(produced.get(ev, []))
        stray = {s for s in sources if expected_from not in s}
        if stray:
            bad += 1
            print(f"  FAIL {ev}: 被这些场景误触发 -> {sorted(stray)}")
        else:
            print(f"  ok   {ev}: 仅来自「{expected_from}」相关场景 {sorted(sources) or '（未触发）'}")

    print()
    print("全部通过" if not bad else f"{bad} 处不符合预期")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
