#!/usr/bin/env python3
"""生成合成用例：不接摄像头也能验证状态机（含"这里不许触发"的负例）。

真实语料请用 recording 录（gesture_daemon.py --record-landmarks），这里只负责
把"判据的骨架"钉住：如果哪天有人改阈值把放大改坏了，这几个用例会先红。

    .venv/bin/python tests/make_fixture.py        # 生成 tests/cases/*.jsonl
    .venv/bin/python tests/replay.py tests/cases/*.jsonl

坐标是按 MediaPipe 的 21 点布局手搓的，只保证"判据该看的比值"，不代表真实手型。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gesture_daemon as gd  # noqa: E402
from recording import events_key  # noqa: E402
from replay import Landmarks  # noqa: E402

OUT = Path(__file__).resolve().parent / "cases"
FPS = 30.0
DT = 1.0 / FPS
S = 0.18  # 掌心尺度：|wrist(0) - middle_mcp(9)|

PROFILE = {
    "zoom_in": {"type": "key", "key": "+", "mods": ["cmd"]},
    "zoom_out": {"type": "key", "key": "-", "mods": ["cmd"]},
    "next": {"type": "key", "key": "right"},
    "prev": {"type": "key", "key": "left"},
    "pan": {"type": "scroll", "gain": 1.2},
    "swipe_by": "fingers",
}
PROFILES = {"default": PROFILE, "apps": {}, "by_name": {}}
ARGS = {"zoom_open": 0.50, "zoom_out_peak": gd.OUT_PEAK_DELTA,
        "zoom_gap": 0.35, "pan_smooth": 0.12, "pan_deadzone": 0.0025}


def hand(origin=(0.0, 0.0), ext=(0.15, 1.0, 1.0, 1.0), thumb_ratio=0.15,
         thumb_tip=None, spread=False):
    """搭一只 21 点的手。

    ext = (食指, 中指, 无名指, 小指) 的伸展度 0..1（0=全蜷、1=伸直）；
    thumb_ratio = 拇指尖到食指尖的距离 / 掌心尺度，也就是 pinch 判据本身。
    origin 平移的是手腕，用来造挥动的位移。
    """
    ox, oy = origin
    wrist = (0.50 + ox, 0.80 + oy)
    p = [None] * 21
    p[0] = wrist
    # 手指：MCP 固定，PIP 固定，TIP 按伸展度沿手指方向伸出去
    # spread=True 才是 V（食指中指分开）；默认并拢，对应"两指并拢 = 下一页"
    if spread:
        mcps = {5: (0.40, 0.63), 9: (0.63, 0.63), 13: (0.53, 0.62), 17: (0.56, 0.63)}
    else:
        mcps = {5: (0.47, 0.62), 9: (0.50, 0.62), 13: (0.53, 0.62), 17: (0.56, 0.63)}
    for idx, mcp_key in enumerate((5, 9, 13, 17)):
        mx, my = mcps[mcp_key]
        mx, my = mx + ox, my + oy
        e = ext[idx]
        p[mcp_key] = (mx, my)
        p[mcp_key + 1] = (mx, my - 0.09)          # PIP
        p[mcp_key + 2] = (mx, my - 0.09 - 0.06 * e)
        # TIP：伸展时沿手指方向伸出去；蜷起时折回掌心方向（真实握拳是这样，
        # 否则指尖仍然离手腕很远，idx 掉不到 1.15 以下，握拳永远判不出来）。
        # 注意 0.35 处是分段的，只用于搭静态姿势，别拿它做连续插值。
        if e >= 0.35:
            p[mcp_key + 3] = (mx, my - 0.05 - 0.17 * e)
        else:
            p[mcp_key + 3] = (mx, my + 0.05 - 0.15 * e)
    # 拇指：1 靠近手腕，2/3 往外，4（指尖）由 thumb_ratio 决定
    p[1] = (0.44 + ox, 0.76 + oy)
    p[2] = (0.41 + ox, 0.71 + oy)
    p[3] = (0.40 + ox, 0.66 + oy)
    tip8 = p[8]
    vx, vy = p[3][0] - tip8[0], p[3][1] - tip8[1]
    norm = (vx * vx + vy * vy) ** 0.5 or 1e-9
    d = thumb_ratio * S
    if thumb_tip is None:
        p[4] = (tip8[0] + vx / norm * d, tip8[1] + vy / norm * d)
    else:
        # 显式指定拇指尖（相对手腕），用来摆"拇指朝上/朝下"
        p[4] = (wrist[0] + thumb_tip[0], wrist[1] + thumb_tip[1])
    return [[x, y, 0.0] for x, y in p]


def static_pose_hand(kind, origin=(0.0, 0.0)):
    """摆一个静态手势：thumb_up / thumb_down / victory。"""
    if kind == "victory":
        # 食指、中指伸直且张开；无名指、小指收着
        return hand(origin=origin, ext=(1.0, 1.0, 0.0, 0.0), thumb_ratio=0.55,
                    spread=True)
    sign = -1.0 if kind == "thumb_up" else 1.0
    # 四指全蜷 + 拇指竖直伸出（远离食指）
    # 拇指基本竖直、且要"伸出去"：真机实测 thext（拇指尖到拇指根/掌宽）
    # 竖拇指 1.08~1.50、握拳 0.54~0.69，所以这里放到 ~1.27。
    return hand(origin=origin, ext=(0.0, 0.0, 0.0, 0.0),
                thumb_tip=(0.0, sign * 0.30))


def frames_from(segments):
    """segments: [(秒数, 关键字参数 dict)] -> 逐帧 [(t, lm)]"""
    out, t = [], 0.0
    for dur, kw in segments:
        n = max(1, int(round(dur / DT)))
        for _ in range(n):
            out.append((round(t, 4), hand(**kw)))
            t += DT
    return out


def smooth(dur, speed, base=None):
    """逐帧匀速竖直移动（每帧 1/30 秒），比 stepwise 更接近真实运动。"""
    base = base or {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06)}
    n = max(1, int(round(dur / DT)))
    out, y = [], 0.0
    for _ in range(n):
        out.append(dict(base, origin=(0.0, y)))
        y -= speed * DT
    return out


def _raise_then_hold(speed, lift_for=0.55, hold=0.30):
    """握拳静止 → 匀速上抬 → 停住。抬手误起拖就发生在这个"停住"的瞬间。"""
    F = {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06)}
    out = frames_from([(0.50, dict(F))])
    t0 = out[-1][0] + DT
    n = max(1, int(round(lift_for / DT)))
    for i in range(1, n + 1):
        out.append((round(t0 + (i - 1) * DT, 4),
                    hand(**dict(F, origin=(0.0, -speed * DT * i)))))
    top = -speed * DT * n
    out += frames_from([(hold, dict(F, origin=(0.0, top)))])
    return out


def pinch_closed(dur):
    return (dur, {"ext": (0.15, 1.0, 1.0, 1.0), "thumb_ratio": 0.15})


def pinch_mid(dur):
    return (dur, {"ext": (0.15, 1.0, 1.0, 1.0), "thumb_ratio": 0.32})


def pinch_open(dur):
    # 0.55 而不是 0.51：捏合比是 EMA 平滑过的（α=0.35），要几帧才越过 open_at；
    # 也不能到 0.60 以上，那样会被判成"松手"（palm and ratio > 0.60 退出捏合）。
    return (dur, {"ext": (0.15, 1.0, 1.0, 1.0), "thumb_ratio": 0.55})


def pointing(dur, dy=0.0):
    """竖食指（fingers 模式的上一页），中间三指收起。"""
    return (dur, {"ext": (1.0, 0.0, 0.0, 0.0), "thumb_ratio": 0.12,
                  "origin": (0.0, dy)})


def neutral(dur):
    return (dur, {"ext": (0.15, 1.0, 1.0, 1.0), "thumb_ratio": 0.45})


CASES = {
    # 捏住 -> 大幅张开并保持 = 放大一步
    "zoom_in": (frames_from([pinch_closed(0.45), pinch_open(0.95)]), ["zoom_in"]),
    # 捏住 -> 小幅张开 -> 再捏回 = 缩小一步
    "zoom_out": (frames_from([pinch_closed(0.45), pinch_mid(0.20),
                              pinch_closed(0.30)]), ["zoom_out"]),
    # 静态手：什么都不许发生（挡住"静止也算一次"的回归）
    "idle_still": (frames_from([neutral(1.6)]), []),
    # 竖食指 + 快速向上挥 = 上一页（fingers 模式方向由手型定，不看挥动方向）
    "swipe_prev": (frames_from([pointing(0.40, dy=0.0),
                                pointing(0.10, dy=-0.03),
                                pointing(0.10, dy=-0.06),
                                pointing(0.10, dy=-0.09),
                                pointing(0.10, dy=-0.12)]), ["prev"]),
    # 握拳但手一直在动（没有先静止 0.2s 上膛）：不许起拖。
    # 覆盖"上膛计时被复位"这条路径。
    # 注意：如果先握拳静止 0.5s 再抬手，现在的实现**会**起拖（已知缺陷，见
    # tests/README.md 的"已知未覆盖"一节），所以这里刻意不先静止。
    "fist_moving_no_pan": (frames_from([
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, 0.0)}),
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, -0.03)}),
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, -0.06)}),
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, -0.09)}),
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, -0.12)}),
    ]), []),
    # 握拳先在原位稳住（上膛），再慢速移动 = 平移开始。
    # 这条是正向用例：钉住 pan_begin/pan_move 这条链路还在。
    "pan_slow_start": (frames_from([
        (0.45, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, 0.0)}),
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, -0.02)}),
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, -0.04)}),
        (0.10, {"ext": (0.0, 0.0, 0.0, 0.0), "thumb_tip": (0.06, -0.06), "origin": (0.0, -0.06)}),
    ]), [("pan_begin",), ("pan_move",)]),
    # 握拳稳住后"抬手"：以 0.35 画面高/秒匀速上抬，不许起拖。
    # 这是 P0-10 的回归——抬手到顶会停住，那一刻瞬时速度为 0，
    # 所以判据必须看"上膛以来的峰值速度"，不能看按下那一瞬。
    "raise_hand_fist": (_raise_then_hold(0.35), []),
    # 拇指朝上保持 0.8s = 全屏；保持再久也只发一次
    "fullscreen_thumb_up": (frames_from([(0.80, {"ext": (0, 0, 0, 0),
                                                "thumb_tip": (0.0, -0.30)})]),
                            ["fullscreen"]),
    # V 保持 0.8s = 关闭窗口（V 张开，不等于"两指并拢"的下一页）
    "close_victory": (frames_from([(0.80, {"ext": (1.0, 1.0, 0.0, 0.0),
                                          "thumb_ratio": 0.55, "spread": True})]),
                      ["close"]),
    # 负例：拇指朝下没有分配动作，且不许被当成握拳去平移
    "thumb_down_noop": (frames_from([(0.80, {"ext": (0, 0, 0, 0),
                                            "thumb_tip": (0.0, 0.30)})]), []),
    # 拇指朝上（进窗口全屏）→ 手腕旋转成水平（拇指仍伸着）= 视频全屏
    "video_fullscreen_rotate": (frames_from([
        (0.70, {"ext": (0, 0, 0, 0), "thumb_tip": (0.0, -0.30)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.10, -0.28)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.20, -0.22)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.30, -0.10)}),
        (0.60, {"ext": (0, 0, 0, 0), "thumb_tip": (0.34, 0.00)}),
    ]), ["fullscreen", "video_fullscreen"]),
    # 旋转途中拇指被手掌挡住（外伸量中途塌到 ~0.6）：仍要触发，且不许起拖。
    # 这是真机日志里最常见的形态（d37 从 2.5 掉到 0.13、state=FIST）。
    "video_fullscreen_occluded": (frames_from([
        (0.70, {"ext": (0, 0, 0, 0), "thumb_tip": (0.0, -0.30)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.06, -0.20)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.08, -0.10)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.09, -0.04)}),
        (0.60, {"ext": (0, 0, 0, 0), "thumb_tip": (0.10, 0.00)}),
    ]), ["fullscreen", "video_fullscreen"]),
    # 旋转了但整只手同时往右移太多：当收手/换姿势，不触发
    "thumb_rotate_with_drag": (frames_from([
        (0.70, {"ext": (0, 0, 0, 0), "thumb_tip": (0.0, -0.30)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.10, -0.28), "origin": (0.10, 0.0)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.20, -0.22), "origin": (0.20, 0.0)}),
        (0.06, {"ext": (0, 0, 0, 0), "thumb_tip": (0.30, -0.10), "origin": (0.30, 0.0)}),
        (0.60, {"ext": (0, 0, 0, 0), "thumb_tip": (0.34, 0.00), "origin": (0.40, 0.0)}),
    ]), ["fullscreen"]),
    # 拇指横着收回掌心：终点和"旋转到水平"同形，真机上分不开，接受它也算触发。
    # 兜底是另外两条：手腕不能平移、必须在拇指朝上之后 6 秒内。
    "thumb_tuck_horizontal_counts": (frames_from([
        (0.70, {"ext": (0, 0, 0, 0), "thumb_tip": (0.0, -0.30)}),
        (0.10, {"ext": (0, 0, 0, 0), "thumb_tip": (0.06, -0.06)}),
        (0.60, {"ext": (0, 0, 0, 0), "thumb_tip": (0.06, -0.06)}),
    ]), ["fullscreen"]),
    # 慢速漂移不是挥动：同样手型慢慢挪，不许翻页
    "idle_slow_drift": (frames_from([pointing(0.40, dy=0.0),
                                     pointing(0.40, dy=-0.02),
                                     pointing(0.40, dy=-0.04)]), []),
}


def run_case(frames):
    ctrl = gd.Controller(
        PROFILE,
        open_at=ARGS["zoom_open"],
        out_peak_delta=ARGS["zoom_out_peak"],
        zoom_gap=ARGS["zoom_gap"],
        pan_smooth=ARGS["pan_smooth"],
        pan_deadzone=ARGS["pan_deadzone"],
    )
    ctrl.swipe_active = True
    events = []
    for t, pts in frames:
        ev, _ratio, _state = ctrl.update(Landmarks(pts), t, allow_pan=True,
                                         wl=Landmarks(pts), hl="Right")
        events.extend(ev)
    return events


def write_case(name, frames, expected):
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{name}.jsonl"
    with path.open("w", encoding="utf-8") as f:
        # 故意不带 args：让回放走当前代码的默认值，这样"改默认阈值"也会被抓住
        meta = {"k": "meta", "created": "synthetic", "note": f"synthetic: {name}",
                "profiles": PROFILES}
        f.write(json.dumps(meta, ensure_ascii=False) + "\n")
        for t, pts in frames:
            f.write(json.dumps({
                "k": "frame", "t": t, "lm": pts, "wl": pts, "hl": "Right",
                "sa": True, "ap": True, "bundle": "", "name": "",
                "ev": [],  # 由下面按期望回填，见 fill_events
            }) + "\n")
    return path


def fill_events(path, expected):
    """把预期事件挂到它实际触发的那个帧上（回放时逐帧比对）。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    meta = json.loads(lines[0])
    recs = [json.loads(l) for l in lines[1:]]
    ctrl = gd.Controller(
        PROFILE, open_at=ARGS["zoom_open"], out_peak_delta=ARGS["zoom_out_peak"],
        zoom_gap=ARGS["zoom_gap"], pan_smooth=ARGS["pan_smooth"],
        pan_deadzone=ARGS["pan_deadzone"])
    ctrl.swipe_active = True
    got = []
    for rec in recs:
        ev, _r, _s = ctrl.update(Landmarks(rec["lm"]), rec["t"], allow_pan=True,
                                 wl=Landmarks(rec["wl"]), hl=rec["hl"])
        rec["ev"] = events_key(ev)
        got.extend(ev)
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps(meta, ensure_ascii=False) + "\n")
        for rec in recs:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return got


def main():
    bad = 0
    for name, (frames, expected) in CASES.items():
        got = run_case(frames)
        # 和回放用同一套归一化：元组事件只比种类（pan_move 的增量是手感参数）
        ok = events_key(got) == events_key(expected)
        mark = "ok  " if ok else "FAIL"
        if not ok:
            bad += 1
        print(f"  {mark} {name:16s} 期望 {expected} 实际 {got}  ({len(frames)} 帧)")
        if ok:
            path = write_case(name, frames, expected)
            fill_events(path, expected)
    print(f"{len(CASES) - bad}/{len(CASES)} 个用例符合预期，写到 {OUT}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
