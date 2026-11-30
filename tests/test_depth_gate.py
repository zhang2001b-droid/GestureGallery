#!/usr/bin/env python3
"""深度门控的状态机测试（P0-7）：worker 崩了要看得见、要能重启。

用假的 worker 脚本，不碰 Astra 硬件，也不需要跑主程序。

    .venv/bin/python tests/test_depth_gate.py
"""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import depth_gate  # noqa: E402
from depth_gate import RETRY_DELAYS, DepthGate, retry_delay  # noqa: E402

BAD_WORKER = """#!/usr/bin/env python3
import json, sys, time
for _ in range(2):
    print(json.dumps({"near_pct": 40.0, "grid": [500] * 768,
                      "gcols": 32, "grows": 24}), flush=True)
    time.sleep(0.05)
sys.exit(3)
"""

GOOD_WORKER = """#!/usr/bin/env python3
import json, sys, time
while True:
    print(json.dumps({"near_pct": 42.0, "grid": [500] * 768,
                      "gcols": 32, "grows": 24}), flush=True)
    time.sleep(0.05)
"""


def _worker(tmp, body, name):
    p = Path(tmp) / name
    p.write_text(body, encoding="utf-8")
    return str(p)


def _wait(pred, timeout=4.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def _gate(tmp, script, logs, stderr=None):
    return DepthGate(logs.append, python=sys.executable, script=script,
                     interval=0.05, stale=0.5, stderr_path=stderr)


def test_crashed_worker_becomes_failed_with_reason():
    """worker 退出后必须进 failed 并记下 exit code —— 以前只是静默 _running=False。"""
    logs = []
    with tempfile.TemporaryDirectory() as tmp:
        g = _gate(tmp, _worker(tmp, BAD_WORKER, "bad.py"), logs)
        assert g.start() is True
        assert _wait(lambda: g.state() == depth_gate.FAILED), \
            f"没进入 failed，当前 {g.state()}"
        snap = g.snapshot()
        assert snap["ok"] is False
        assert snap["state"] == depth_gate.FAILED
        assert "3" in g.error, g.error
        assert any("深度子进程异常" in m for m in logs), logs
        g.stop()
        assert g.state() == depth_gate.OFF


def test_healthy_worker_reports_on_and_stops_clean():
    logs = []
    with tempfile.TemporaryDirectory() as tmp:
        err = str(Path(tmp) / "worker.log")
        g = _gate(tmp, _worker(tmp, GOOD_WORKER, "good.py"), logs, stderr=err)
        assert g.start() is True
        assert _wait(lambda: g.state() == depth_gate.ON), g.state()
        snap = g.snapshot()
        assert snap["ok"] is True and snap["state"] == depth_gate.ON
        assert snap["near_pct"] == 42.0
        g.stop()
        assert g.state() == depth_gate.OFF
        assert g._proc is None
        assert g._thread is None, "stop() 之后读线程必须收掉"


def test_missing_worker_is_failed_not_crash():
    logs = []
    g = DepthGate(logs.append, python=sys.executable, script="/nonexistent/x.py")
    assert g.start() is False
    assert g.state() == depth_gate.FAILED
    assert g.snapshot()["ok"] is False
    assert any("深度门控未启用" in m for m in logs), logs


def test_start_while_running_is_idempotent():
    logs = []
    with tempfile.TemporaryDirectory() as tmp:
        g = _gate(tmp, _worker(tmp, GOOD_WORKER, "good.py"), logs)
        assert g.start() is True
        assert _wait(lambda: g.state() == depth_gate.ON)
        proc = g._proc
        assert g.start() is True
        assert g._proc is proc, "重复 start 不该换掉还在跑的 worker"
        g.stop()


def test_retry_backoff_sequence():
    assert [retry_delay(i) for i in range(len(RETRY_DELAYS))] == list(RETRY_DELAYS)
    assert retry_delay(len(RETRY_DELAYS)) is None
    assert retry_delay(-1) is None
    assert list(RETRY_DELAYS) == sorted(RETRY_DELAYS), "退避间隔应当递增"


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
