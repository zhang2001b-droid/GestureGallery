#!/usr/bin/env python3
"""离线回放：把录下的手部关键点序列喂回 Controller，比对事件流。

为什么这件事值得做：Controller.update() 的时间是**参数**而不是 time.time()，
整个状态机对墙钟零依赖（我用 AST 扫过，321-1050 行没有一处 time.*）。所以
只要有 (t, 21×3 关键点, 手标签) 的序列，就能离线重放出完全一样的事件序列——
42 条注释里的「实测」结论可以从自然语言搬进可执行的回归集。

    # 录制（跑一次真机手势，边用手边录）
    .venv/bin/python gesture_daemon.py --inject --record-landmarks /tmp/gg-corpus

    # 回放（比对文件里记录的事件流）
    .venv/bin/python tests/replay.py /tmp/gg-corpus/*.jsonl
    .venv/bin/python tests/replay.py tests/cases/*.jsonl -v

退出码 0 = 全部一致；1 = 有差异（用于 CI / git hook）。
"""
import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gesture_daemon as gd  # noqa: E402
from recording import events_key  # noqa: E402


class Landmarks:
    """把 [[x,y,z], ...] 还原成 update() 要的形状（只要 .x/.y/.z）。"""

    def __init__(self, pts):
        self.pts = [SimpleNamespace(x=p[0], y=p[1], z=p[2]) for p in pts]

    def __iter__(self):
        return iter(self.pts)

    def __getitem__(self, i):
        return self.pts[i]

    def __len__(self):
        return len(self.pts)


def load(path):
    meta, records = {}, []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("k") == "meta":
                meta = rec
            else:
                records.append(rec)
    return meta, records


def replay(path, verbose=False):
    """返回 (帧数, 差异列表)。差异项形如 (t, 期望, 实际)。"""
    meta, records = load(path)
    if not meta:
        return 0, [(None, "缺少 meta 记录", "文件不是 --record-landmarks 写的？")]
    profiles = meta.get("profiles") or {}
    # 真实录制会把当时的手感参数钉在 meta 里（重放要等价）；合成用例故意不钉，
    # 这样"改默认值"这件事本身也会被这套用例抓住。默认值只从 config 取一份，
    # 这里不再抄任何数字。
    args = gd.build_parser().parse_args([])
    gestures = gd.resolve_gestures(args, {"gestures": meta.get("gestures") or {}})
    ctrl = gd.Controller(
        gd.resolve(profiles, "", "") if profiles else {},
        open_at=gestures["zoom_open"],
        out_peak_delta=gestures["zoom_out_peak"],
        zoom_gap=gestures["zoom_gap"],
        pan_smooth=gestures["pan_smooth"],
        pan_deadzone=gestures["pan_deadzone"],
    )
    diffs, frames, cur_profile_for = [], 0, ""
    for rec in records:
        t = rec.get("t", 0.0)
        if rec.get("k") == "reset":
            ctrl.reset(rec.get("reason", "replay"))
            continue
        if rec.get("k") != "frame":
            continue
        frames += 1
        bundle, name = rec.get("bundle", ""), rec.get("name", "")
        if (bundle, name) != cur_profile_for:
            ctrl.set_profile(gd.resolve(profiles, bundle, name) if profiles else {})
            cur_profile_for = (bundle, name)
        # 引擎每帧写进 Controller 的两个外部闸门也要还原，否则回放不等价
        ctrl.swipe_active = rec.get("sa", True)
        lm = Landmarks(rec["lm"])
        wl = Landmarks(rec["wl"]) if rec.get("wl") else None
        events, _ratio, _state = ctrl.update(
            lm, t, allow_pan=rec.get("ap", True), wl=wl, hl=rec.get("hl") or "")
        got, want = events_key(events), rec.get("ev") or []
        if got != want:
            diffs.append((t, want, got))
            if verbose:
                print(f"  t={t:7.2f} 期望 {want}  实际 {got}")
    return frames, diffs


def main():
    ap = argparse.ArgumentParser(description="回放录制的手部关键点，比对事件流")
    ap.add_argument("files", nargs="+")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印每处差异")
    a = ap.parse_args()

    bad = 0
    total_frames = 0
    for path in a.files:
        frames, diffs = replay(path, a.verbose)
        total_frames += frames
        name = Path(path).name
        if diffs:
            bad += 1
            print(f"  FAIL {name}: {len(diffs)} 处差异 / {frames} 帧")
            if not a.verbose:
                for t, want, got in diffs[:3]:
                    print(f"        t={t} 期望 {want} 实际 {got}")
        else:
            print(f"  ok   {name}: {frames} 帧，事件流一致")
    print(f"{len(a.files) - bad}/{len(a.files)} 个用例通过，共 {total_frames} 帧")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
