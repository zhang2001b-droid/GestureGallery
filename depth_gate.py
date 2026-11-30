#!/usr/bin/env python3
"""深度工作区门控：独立子进程读 Astra Pro 真深度，主进程只读它吐出的 JSON 行。

遵守解耦铁律——OpenNI2 只在子进程（astra_depth/.venv）里跑，绝不 import 进主业务进程。
子进程被打断即进程消失，不会把 USB 状态带进主进程。

状态机（2026-11-27 加）：off → starting → on，出错进 failed。
以前子进程静默死掉只置 `_running=False`，不打日志也不重启，主进程照常把
"深度不可用"混成"人不在工作区"显示 —— 用户看到"范围外"，实际是相机掉了。
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASTRA_DIR = HERE / "astra_depth"
FROZEN = bool(getattr(sys, "frozen", False))

# off / starting / on / failed
OFF, STARTING, ON, FAILED = "off", "starting", "on", "failed"

# 失败后的重启退避（秒）。用完就放弃，交给界面显示 failed。
RETRY_DELAYS = (5.0, 10.0, 30.0)


def retry_delay(attempt):
    """第 attempt 次（0 起）重启前等多久；None = 不再重试。"""
    if attempt < 0 or attempt >= len(RETRY_DELAYS):
        return None
    return RETRY_DELAYS[attempt]


def _frozen_worker():
    """打包版：bundle 里带了 onedir worker（目录/可执行同名，在 astra_depth_worker/ 下）。"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.join(base, "astra_depth_worker", "astra_depth_worker")


class DepthGate:
    """长期驻留的深度读数；snapshot() 返回最新一帧统计，过期/未起则 ok=False。"""

    def __init__(self, log=None, python=None, script=None, interval=0.1, stale=1.0,
                 stderr_path=None):
        self._log = log or (lambda s: None)
        if FROZEN:
            self._py = _frozen_worker()
            self._script = ""  # 单文件 worker，无需脚本
        else:
            self._py = str(python or (ASTRA_DIR / ".venv" / "bin" / "python"))
            self._script = str(script or (ASTRA_DIR / "astra_depth.py"))
        self._interval = interval
        self._stale = stale
        self._stderr_path = stderr_path
        self._proc = None
        self._thread = None
        self._running = False
        self._stopping = False
        self._lock = threading.Lock()
        self._latest = {}
        self._last_t = 0.0
        self._state = OFF
        self.error = ""

    # ---- 状态 ----
    def state(self):
        with self._lock:
            return self._state

    def _set_state(self, st, error=""):
        with self._lock:
            changed = self._state != st
            self._state = st
            if error:
                self.error = error
            elif st != FAILED:
                self.error = ""
        return changed

    def available(self):
        if FROZEN:
            return os.path.exists(self._py)
        return os.path.exists(self._py) and os.path.exists(self._script)

    # ---- 生命周期 ----
    def start(self):
        if self.state() in (ON, STARTING) and self._proc is not None \
                and self._proc.poll() is None:
            return True
        if self._proc is not None and self._proc.poll() is None:
            # 上一个进程还活着：先收掉，别让两个 worker 抢同一个 USB 设备
            self.stop()
        if not self.available():
            msg = f"找不到深度进程：{self._py} / {self._script}"
            self._set_state(FAILED, msg)
            self._log("深度门控未启用：" + msg)
            return False
        if FROZEN:
            # 单文件 worker 自解压到临时目录，其 dist 就在自身旁边；
            # 别用外层 _MEIPASS 覆盖，否则指向不存在的路径。
            cmd = [self._py, "--json", "--interval", str(self._interval)]
            # 清掉父进程（PyInstaller bundle）泄漏给子进程的运行期变量。onedir 父进程
            # 会带 _PYI_PARENT_PROCESS_LEVEL 等；onefile 子进程若继承，行为不可预期
            # （轻则用错 _MEIPASS，重则跳过自解压）。清掉最稳妥。
            env = dict(os.environ)
            for k in ("_PYI_PARENT_PROCESS_LEVEL", "_PYI_APPLICATION_HOME_DIR",
                      "_PYI_ARCHIVE_FILE", "_MEIPASS2", "ASTRA_DEPTH_DIST",
                      "PYTHONHOME", "PYTHONPATH"):
                env.pop(k, None)
        else:
            cmd = [self._py, self._script, "--json", "--interval", str(self._interval)]
            env = None
        err = subprocess.DEVNULL
        if self._stderr_path:
            try:
                Path(self._stderr_path).parent.mkdir(parents=True, exist_ok=True)
                err = open(self._stderr_path, "a")
            except Exception:
                err = subprocess.DEVNULL
        self._stopping = False
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=err,
                text=True, bufsize=1, env=env,
            )
        except Exception as exc:
            self._set_state(FAILED, str(exc))
            self._log("深度进程启动失败：" + str(exc))
            if err not in (subprocess.DEVNULL, None):
                try:
                    err.close()
                except Exception:
                    pass
            return False
        self._running = True
        self._set_state(STARTING)
        self._thread = threading.Thread(target=self._read, args=(self._proc, err),
                                        daemon=True)
        self._thread.start()
        self._log("深度门控已启动（人不在工作区会自动暂停注入）")
        return True

    def _read(self, proc, err):
        """读 worker 的 stdout。进程退出时把原因记下来，交给上层决定要不要重启。"""
        rc = None
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        data = json.loads(line)
                    except Exception:
                        continue
                    with self._lock:
                        self._latest = data
                        self._last_t = time.monotonic()
                        if self._state == STARTING:
                            self._state = ON
        except Exception as exc:  # 管道被关等
            self._set_state(FAILED, str(exc))
        finally:
            try:
                rc = proc.wait(timeout=1.0)
            except Exception:
                rc = None
            for f in (proc.stdout, err):
                try:
                    if f is not None and f is not subprocess.DEVNULL:
                        f.close()
                except Exception:
                    pass
            self._running = False
            if not self._stopping and self.state() != OFF:
                msg = f"worker 退出（exit code {rc}）"
                self._set_state(FAILED, msg)
                self._log(f"深度子进程异常：{msg}")
        self._thread = None

    def snapshot(self):
        with self._lock:
            data = dict(self._latest)
            last = self._last_t
            st = self._state
            err = self.error
        if st == FAILED:
            # 明确区别于"没数据"：调用方据此分开显示，别再把相机故障说成"人不在"
            return {"ok": False, "state": FAILED, "error": err}
        if not data or time.monotonic() - last > self._stale:
            return {"ok": False, "state": st, "error": err}
        data["ok"] = True
        data["state"] = st
        data["age"] = round(time.monotonic() - last, 2)
        return data

    def stop(self):
        self._stopping = True
        self._set_state(OFF)
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)
        self._thread = None
        self._running = False
        self._stopping = False
