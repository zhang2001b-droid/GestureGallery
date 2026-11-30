#!/usr/bin/env python3
"""录制器与补录标签的回归测试。

守的是"补录数据能不能用"：标签要落在正确的帧区间上、指标要跟着帧走，
否则分析脚本给出的分布是错的，据此调阈值就是二次伤害。

    .venv/bin/python tests/test_recording.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import recording  # noqa: E402


class _P:
    """最小的 landmark 替身。"""

    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


def _lm():
    return [_P(0.5, 0.5, 0.0) for _ in range(21)]


def test_labels_attach_and_persist():
    with tempfile.TemporaryDirectory() as tmp:
        rec = recording.LandmarkRecorder(tmp, {"default": {}}, {"zoom_open": 0.5})
        rec.label(0.0, "idle")
        rec.frame(0.1, _lm(), _lm(), "Right", True, True, "a.b", "A", [],
                  metrics={"curl": 4, "pose": "thumb_up"})
        rec.label(0.5, "thumb_up")
        rec.frame(0.6, _lm(), _lm(), "Right", True, True, "a.b", "A", ["fullscreen"],
                  metrics={"curl": 4, "pose": "thumb_up"})
        rec.label(1.0, "-")
        rec.close()

        rows = [json.loads(l) for l in rec.path.read_text(encoding="utf-8").splitlines()]
        meta = rows[0]
        assert meta["k"] == "meta"
        assert "gestures" in meta
        frames = [r for r in rows if r["k"] == "frame"]
        assert [r["lb"] for r in frames] == ["idle", "thumb_up"], \
            f"标签没落在正确的帧上：{[r['lb'] for r in frames]}"
        assert frames[1]["m"]["pose"] == "thumb_up"
        assert frames[1]["ev"] == ["fullscreen"]
        labels = [r for r in rows if r["k"] == "label"]
        assert [r["name"] for r in labels] == ["idle", "thumb_up", "-"]


def test_metrics_default_empty():
    """老调用方（不传 metrics）不能炸。"""
    with tempfile.TemporaryDirectory() as tmp:
        rec = recording.LandmarkRecorder(tmp, {}, {})
        rec.frame(0.1, _lm(), None, "", True, True, "", "", [])
        rec.close()
        rows = [json.loads(l) for l in rec.path.read_text(encoding="utf-8").splitlines()]
        fr = [r for r in rows if r["k"] == "frame"][0]
        assert fr["m"] == {} and fr["lb"] == "-"


def test_events_key_normalizes_tuples():
    """元组事件只留种类：平移增益不该让整段录制失效。"""
    assert recording.events_key([("pan_move", 0.1, 0.2), "zoom_in"]) == [["pan_move"], "zoom_in"]


def test_frame_metrics_does_not_explode():
    """曾经的致命 bug：指标代码引用了 Controller 内部的 pts/scale，
    引擎作用域没有它，检测到手的第一帧就 NameError，整个引擎退出。

    这里用真实的关键点结构跑一遍 frame_metrics —— 它必须能算，且键齐全。"""
    import argparse
    import gesture_daemon as gd
    import make_fixture as mk
    from replay import Landmarks

    lm = Landmarks(mk.static_pose_hand("victory"))
    ctrl = gd.Controller(mk.PROFILE)
    ctrl.swipe_active = True
    _ev, ratio, _st = ctrl.update(lm, 0.0, allow_pan=True, wl=lm, hl="Right")
    m = gd.frame_metrics(ctrl, lm, lm, ratio)
    for key in ("curl", "idx", "d37", "pinch", "gap", "ext", "thext", "thdy",
                "thax", "pose"):
        assert key in m, f"指标缺 {key}"
    assert len(m["ext"]) == 4
    assert isinstance(m["thext"], float) and m["thext"] > 0
    # 引擎里拿到的 lm 是 mediapipe 的 landmark 列表（有 .x/.y/.z），不能假设是元组
    assert m["pose"] == "victory", m["pose"]


def main():
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  ok   {name}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {name}: {exc}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
