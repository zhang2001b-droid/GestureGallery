#!/usr/bin/env python3
"""一条命令跑完所有离线检查：配置校验、注入闸门、回放用例。

    .venv/bin/python tests/run_all.py

不依赖 pytest/cv2 之外的任何东西；退出码非 0 就表示有回归。
适合挂到 git pre-commit（见 tests/README.md）。
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# 本地跑用 .venv 里的解释器；CI（或任何没有 .venv 的环境）回退到当前解释器。
# 写死 .venv 路径会让 GitHub Actions 直接失败（实测）。
_venv_py = ROOT / ".venv" / "bin" / "python"
PY = str(_venv_py) if _venv_py.exists() else sys.executable

STEPS = [
    ("配置校验", [PY, str(HERE / "test_config.py")]),
    ("注入闸门", [PY, str(HERE / "test_injection.py")]),
    ("引擎生命周期", [PY, str(HERE / "test_engine_lifecycle.py")]),
    ("深度状态机", [PY, str(HERE / "test_depth_gate.py")]),
    ("录制标签", [PY, str(HERE / "test_recording.py")]),
    ("回放用例", [PY, str(HERE / "replay.py")] + sorted(str(p) for p in (HERE / "cases").glob("*.jsonl"))),
    ("动作矩阵", [PY, str(HERE / "action_matrix.py")]),
]


def main():
    failed = []
    for name, cmd in STEPS:
        print(f"== {name} ==")
        r = subprocess.run(cmd, capture_output=True, text=True)
        out = [l for l in (r.stdout + r.stderr).splitlines()
               if l.strip() and not l.startswith(("Matplotlib", "Fontconfig"))
               and "matplotlib" not in l.lower() and "font cache" not in l.lower()]
        print("\n".join(out[-12:]))
        if r.returncode != 0:
            failed.append(name)
    print()
    if failed:
        print("失败：", "、".join(failed))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
