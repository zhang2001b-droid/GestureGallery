#!/usr/bin/env python3
"""引擎生命周期的契约测试（P0-4 / P0-5）。

守的是三件事：
1. 同一个 Engine 不会有两个引擎线程（两个线程抢同一个摄像头 = 画面卡死）；
2. stop() 停不下来时如实返回 False，并且保留线程引用 —— 不能默默丢掉引用、
   让下一次 start() 在旁边再起一个；
3. 退出路径能把按住的鼠标键/空格松开。

    .venv/bin/python tests/test_engine_lifecycle.py
"""
import argparse
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import actions  # noqa: E402
import gesture_daemon as gd  # noqa: E402


class SlowEngine(gd.Engine):
    """run() 只等 stop 事件：测 start/stop 契约，不碰摄像头。"""

    def run(self, stop=None):
        stop = stop or self._stop
        self.status["running"] = True
        stop.wait()
        self.status["running"] = False


class StuckEngine(gd.Engine):
    """模拟卡在 cap.read() 里：暂时不响应 stop。"""

    def __init__(self, args, log=None):
        super().__init__(args, log)
        self.release_ev = threading.Event()

    def run(self, stop=None):
        self.release_ev.wait(10)


def make(cls=SlowEngine):
    return cls(argparse.Namespace(), log=lambda s: None)


def test_start_stop_roundtrip():
    e = make()
    assert e.start() is True
    assert e.stop(timeout=2) is True
    assert e._thread is None
    # 停干净之后允许再起一次
    assert e.start() is True
    assert e.stop(timeout=2) is True


def test_second_start_is_refused():
    """已经在跑就返回 False —— 以前会直接再起一个线程。"""
    e = make()
    assert e.start() is True
    assert e.start() is False
    assert e._thread.is_alive(), "唯一那个线程应该还在跑"
    assert e.stop(timeout=2) is True


def test_stuck_stop_reports_false_and_keeps_reference():
    e = make(StuckEngine)
    e.start()
    assert e.stop(timeout=0.2) is False, "卡住的线程不该被判成已停止"
    assert e._thread is not None and e._thread.is_alive()
    # 这种状态下必须拒绝重启
    assert e.start() is False
    e.release_ev.set()
    assert e.stop(timeout=3) is True


def test_failed_stop_does_not_revive_old_thread():
    """核心回归：以前 start() 会 clear() 同一个 Event，把 join 超时的旧线程唤醒。

    现在每次 start() 用新 Event，且拒绝在旧线程还活着时启动，所以旧线程的
    Event 始终保持 set —— 它就算跑下去也会立刻看到"该停了"。
    """
    e = make(StuckEngine)
    e.start()
    old_event = e._stop
    assert e.stop(timeout=0.2) is False
    assert e.start() is False
    assert e._stop is old_event, "拒绝启动时不应该换掉旧的 Event"
    assert old_event.is_set(), "旧线程的停止信号被清掉了 —— 它会复活"
    e.release_ev.set()
    e.stop(timeout=3)


def test_release_input_ends_pan():
    """退出路径：先把按住的键松开，再谈退出。"""
    e = make()
    closed = []

    class FakePan:
        def end(self):
            closed.append(1)

    e._pan = FakePan()
    e.release_input()
    assert closed == [1]
    assert e._pan is None


def test_actions_release_all_covers_registered_drags():
    """atexit 兜底：登记过的会话在退出时一律松开（含按住空格的情况）。"""
    ended = []

    class FakeDrag:
        def end(self):
            ended.append(1)
            if self in actions._held:
                actions._held.remove(self)

    d = FakeDrag()
    actions._held.append(d)
    try:
        actions.release_all()
        assert ended == [1]
        assert d not in actions._held
    finally:
        if d in actions._held:
            actions._held.remove(d)


class FakeGate:
    """够用的假深度门控：只暴露 Engine 看护会用到的三个方法。"""

    def __init__(self, state="failed", error="worker 退出（exit code 3）"):
        self._state = state
        self.error = error
        self.starts = 0

    def state(self):
        return self._state

    def start(self):
        self.starts += 1
        self._state = "starting"
        return True

    def stop(self):
        self._state = "off"


def test_depth_supervisor_retries_with_backoff():
    """worker 崩了要按 5s→10s→30s 退避重启，而不是永远静默。"""
    e = make()
    e.depth_gate = True
    g = FakeGate()
    e._depth = g

    e._supervise_depth(0.0)
    assert g.starts == 0, "第一次只是排期，不该立刻重启"
    assert e._depth_retry_at == gd.RETRY_DELAYS[0]
    e._supervise_depth(gd.RETRY_DELAYS[0] - 0.01)
    assert g.starts == 0
    e._supervise_depth(gd.RETRY_DELAYS[0])
    assert g.starts == 1 and e._depth_fails == 1

    # 刚恢复不能立刻清零：一个"出帧就死"的 worker 会把计数反复清零，
    # 变成每 5 秒重启一次的死循环。
    g._state = "on"
    e._supervise_depth(100.0)
    e._supervise_depth(105.0)
    assert e._depth_fails == 1, "稳住不到 10 秒就清零 = 允许无限重启"
    # 稳住 10 秒以上才算真的恢复，计数清零（否则下次故障直接跳到 30 秒）
    e._supervise_depth(111.0)
    assert e._depth_fails == 0 and e._depth_retry_at == 0.0


def test_depth_supervisor_gives_up_after_retries():
    e = make()
    e.depth_gate = True
    g = FakeGate()
    e._depth = g
    e._depth_fails = len(gd.RETRY_DELAYS)
    e._supervise_depth(1e9)
    assert g.starts == 0, "重试次数用完之后不该再起"


def test_depth_supervisor_silent_when_gate_off():
    e = make()
    e.depth_gate = False
    g = FakeGate()
    e._depth = g
    e._supervise_depth(1e9)
    assert g.starts == 0 and e._depth_retry_at == 0.0


def test_hands_together_is_scale_invariant():
    """双手"靠近"必须按掌心尺寸归一化：同样的实际间距，离镜头远近都要判一致。"""
    import gesture_daemon as gd
    from types import SimpleNamespace

    def hand(cx, cy, scale):
        pts = [SimpleNamespace(x=cx, y=cy) for _ in range(21)]
        pts[0] = SimpleNamespace(x=cx, y=cy)
        pts[9] = SimpleNamespace(x=cx, y=cy + scale)
        return (SimpleNamespace(landmark=pts), scale)

    # 相距 1.5 个掌宽（近处、远处各一组）——都算凑在一起
    near = [hand(0.40, 0.40, 0.20), hand(0.70, 0.40, 0.20)]   # d=0.30 / 0.20 = 1.5
    far = [hand(0.40, 0.40, 0.06), hand(0.49, 0.40, 0.06)]    # d=0.09 / 0.06 = 1.5
    assert gd.hands_together(near, 2.5) is True
    assert gd.hands_together(far, 2.5) is True, "远处的两只手不该因为画面距离小而漏判"

    # 相距 5 个掌宽：扶桌面的另一只手，不该静默
    apart = [hand(0.20, 0.50, 0.12), hand(0.80, 0.50, 0.12)]
    assert gd.hands_together(apart, 2.5) is False

    # 只有一只手 / 空
    assert gd.hands_together([hand(0.4, 0.4, 0.2)], 2.5) is False
    assert gd.hands_together([], 2.5) is False
    assert gd.hands_together(None, 2.5) is False


def test_big_hands_counts_only_close_hands():
    """双手同框就静默 —— 但只数"够大"的手，远处误检的小手不能把功能关掉。"""
    import gesture_daemon as gd
    from types import SimpleNamespace

    def hl(scale):
        # 21 个点：用 wrist→middle_mcp 的纵向距离造出指定掌心尺度
        pts = [SimpleNamespace(x=0.5, y=0.5) for _ in range(21)]
        pts[0] = SimpleNamespace(x=0.5, y=0.5)
        pts[9] = SimpleNamespace(x=0.5, y=0.5 + scale)
        return SimpleNamespace(landmark=pts)

    one_big = [hl(0.12)]
    assert len(gd.big_hands(one_big, 0.08)) == 1
    # 一大一小：小的不算"参与的双手"
    assert len(gd.big_hands([hl(0.12), hl(0.03)], 0.08)) == 1
    # 两只都够大 = 双手
    assert len(gd.big_hands([hl(0.12), hl(0.11)], 0.08)) == 2
    # 没有手 / None 不能炸
    assert gd.big_hands([], 0.08) == []
    assert gd.big_hands(None, 0.08) == []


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
