#!/usr/bin/env python3
"""注入出口（Engine._emit）的回归测试。

守的是三件事：
1. 轮询窗口（0.5s）内前台已经变了 —— 事件必须丢弃，绝不能打进终端；
2. 该 App 关掉了这个动作 —— 不能打一行假的 INJECT 让人以为发过了；
3. 动作配置有错 —— 记一行 FAIL，引擎不能死。

    .venv/bin/python tests/test_injection.py
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gesture_daemon as gd  # noqa: E402

PROFILE = {
    "zoom_in": {"type": "key", "key": "+", "mods": ["cmd"]},
    "next": {"type": "none"},
}


def make_engine(inject=True):
    args = argparse.Namespace(inject=inject)
    logs = []
    eng = gd.Engine(args, log=logs.append)
    eng.inject = inject
    eng._last_focus = ("com.apple.Preview", "预览")
    return eng, logs


class _Patch:
    """临时替换 gesture_daemon 里的两个网关函数。"""

    def __init__(self, focus=None, action=None):
        self.focus = focus or (lambda: ("com.apple.Preview", "预览"))
        self.action = action or (lambda a: None)
        self.sent = []

    def __enter__(self):
        self._f, self._a = gd.frontmost_app, gd.run_action
        gd.frontmost_app = self.focus
        if self.action is not None:
            gd.run_action = lambda a: self.sent.append(a) or self.action(a)
        return self

    def __exit__(self, *exc):
        gd.frontmost_app, gd.run_action = self._f, self._a
        return False


def test_normal_injection():
    eng, logs = make_engine()
    with _Patch() as p:
        assert eng._emit("zoom_in", PROFILE, "预览") is True
        assert p.sent == [PROFILE["zoom_in"]]
    assert any("INJECT" in l and "zoom_in" in l for l in logs)


def test_focus_changed_drops_event():
    """用户在这半秒里点了一下终端 —— 必须丢，这是防误伤的唯一一道闸。"""
    eng, logs = make_engine()
    with _Patch(focus=lambda: ("com.apple.Terminal", "终端")) as p:
        assert eng._emit("zoom_in", PROFILE, "预览") is False
        assert p.sent == [], "前台变了还在注入"
    assert any("DROP" in l for l in logs)


def test_none_action_is_not_reported_as_injected():
    eng, logs = make_engine()
    with _Patch() as p:
        assert eng._emit("next", PROFILE, "预览") is False
        assert p.sent == []
        assert not any("INJECT" in l for l in logs), "打了一行假的 INJECT"
        assert any("NOOP" in l for l in logs)
        # 3 秒内同一个事件不重复刷日志
        n = len([l for l in logs if "NOOP" in l])
        eng._emit("next", PROFILE, "预览")
        assert len([l for l in logs if "NOOP" in l]) == n


def test_injection_failure_does_not_raise():
    def boom(_action):
        raise KeyError("space")

    eng, logs = make_engine()
    with _Patch(action=boom) as p:
        assert eng._emit("zoom_in", PROFILE, "预览") is False
        assert len(p.sent) == 1
    assert any("FAIL" in l for l in logs)


def test_dry_run_skips_focus_check():
    """不注入时没必要为了日志去 fork 子进程查前台。"""
    eng, logs = make_engine(inject=False)
    calls = []

    def focus():
        calls.append(1)
        return ("com.apple.Preview", "预览")

    with _Patch(focus=focus) as p:
        assert eng._emit("zoom_in", PROFILE, "预览") is True
        assert p.sent == []
    assert calls == [], "DRY 模式不该查前台"
    assert any("DRY" in l for l in logs)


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
