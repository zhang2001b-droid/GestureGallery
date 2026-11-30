#!/usr/bin/env python3
"""把喂给手势状态机的输入（关键点 / 手标签 / 外部闸门）和它吐出的事件落盘。

产出的 JSONL 就是 tests/replay.py 的输入 —— 一条录制既是语料也是断言：
重放时状态机应该吐出完全一样的事件序列，多一个或少一个都算回归。

    .venv/bin/python gesture_daemon.py --inject --record-landmarks /tmp/gg-corpus

只有真正送进 Controller.update 的帧才会被记录（被门控丢掉的那些不记，
否则回放时会把"当时没喂进去"的帧当成喂进去过）。

记录格式（每行一条 JSON）：

    {"k": "meta",  "profiles": {...}, "args": {...}, "note": "..."}
    {"k": "frame", "t": 12.34, "lm": [[x,y,z]×21], "wl": ...|null,
     "hl": "Right", "sa": true, "ap": true, "bundle": "...", "name": "...",
     "ev": ["zoom_in"]}
    {"k": "reset", "t": 12.40, "reason": "gone"}

ev 是这个帧实际产生的事件，也是回放时要对上的期望值。误触那次录下来之后
把 ev 改成 [] 再存，它就变成一条"这里不许触发"的用例。
"""
import json
import threading
import time
from pathlib import Path

# 录制时把手感参数一起钉住：回放要等价，改阈值不该改历史录制的含义。
_REC_ARGS = ("zoom_open", "zoom_out_peak", "zoom_gap", "pan_smooth", "pan_deadzone")


def events_key(events):
    """把事件归一化成可比较、可落盘的形状。

    元组事件（pan_begin / pan_move / pan_end）只保留种类：pan_move 的浮点增量
    来自 EMA 平滑，是手感参数不是契约，钉住它会让每个微调都变成"回归"。
    """
    out = []
    for e in events:
        if isinstance(e, tuple):
            out.append([e[0]])
        else:
            out.append(e)
    return out


class LandmarkRecorder:
    def __init__(self, directory, profiles, gestures, note=""):
        d = Path(directory).expanduser()
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.path = d / f"gestures-{stamp}.jsonl"
        self.fh = self.path.open("w", encoding="utf-8")
        # 引擎线程写帧、GUI 主线程写 pause/reset，行不能交错
        self._lock = threading.Lock()
        self._write({
            "k": "meta",
            "created": stamp,
            "note": note,
            "profiles": profiles,
            "gestures": {k: gestures.get(k) for k in _REC_ARGS if k in gestures},
        })
        self.frames = 0
        self.events = 0
        self.current_label = "-"
        self._last_flush = time.monotonic()

    def _write(self, rec, flush=True):
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            if self.fh.closed:
                return
            self.fh.write(line)
            if flush:
                try:
                    self.fh.flush()
                except Exception:
                    pass

    def label(self, t, name):
        """补录时打的段标签（每摆一个姿势打一次）。分析脚本按它分组。"""
        with self._lock:
            self.current_label = name or "-"
        self._write({"k": "label", "t": round(float(t), 4),
                     "name": self.current_label})

    def frame(self, t, lm, wl, hl, swipe_active, allow_pan, bundle, name, events,
              metrics=None):
        self.frames += 1
        self.events += len(events)
        self._write({
            "k": "frame",
            "t": round(float(t), 4),
            "lb": self.current_label,
            "m": metrics or {},
            "lm": [[round(p.x, 6), round(p.y, 6), round(p.z, 6)] for p in lm],
            "wl": ([[round(p.x, 6), round(p.y, 6), round(p.z, 6)] for p in wl]
                   if wl is not None else None),
            "hl": hl or "",
            "sa": bool(swipe_active),
            "ap": bool(allow_pan),
            "bundle": bundle or "",
            "name": name or "",
            "ev": events_key(events),
        },
            # 帧很密（30fps），不全量 flush；但没有 flush 的话，外部工具
            # 3 秒内读到的会是空文件（实测踩过），所以每 0.5 秒刷一次。
            flush=(time.monotonic() - self._last_flush >= 0.5))
        self._last_flush = time.monotonic()

    def info(self, t, kind, reason=""):
        """非帧记录：心跳 / 错误。让"0 帧"这种结果自带解释。

        以前只有帧记录：摄像头打不开、手一直没被检测到，产出的都是一个只有
        meta 的空文件，事后完全看不出是哪一种（实测踩过）。
        """
        self._write({"k": kind, "t": round(float(t), 4), "why": reason})

    def reset(self, t, reason):
        """状态机的另一个输入是"被外部复位"（手丢了 / 换焦点 / 碰脸 / 出区）。
        不记录它，回放就少了一半输入。"""
        self._write({"k": "reset", "t": round(float(t), 4), "reason": reason})

    def flush(self):
        try:
            self.fh.flush()
        except Exception:
            pass

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass
