#!/usr/bin/env python3
"""测试用的小工具：把"分段姿势"喂给状态机，收事件。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gesture_daemon as gd  # noqa: E402
import make_fixture as mk  # noqa: E402
from replay import Landmarks  # noqa: E402


def run_pose(segments, profile=None, gestures=None, t0=0.0):
    """segments: [(秒数, 姿势参数)] -> 事件列表（原样，含元组）。"""
    frames = mk.frames_from(segments)
    ctrl = gd.Controller(profile or mk.PROFILE,
                         open_at=0.5,
                         out_peak_delta=0.1,
                         zoom_gap=0.35,
                         pan_smooth=0.12,
                         pan_deadzone=0.0025)
    ctrl.swipe_active = True
    events = []
    for t, pts in frames:
        ev, _r, _s = ctrl.update(Landmarks(pts), t + t0, allow_pan=True,
                                 wl=Landmarks(pts), hl="Right")
        events.extend(ev)
    return events
