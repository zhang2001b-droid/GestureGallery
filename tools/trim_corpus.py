#!/usr/bin/env python3
"""把补录语料裁成回放用例：每个标签取一段，写成 tests/cases/real-<label>.jsonl。

真实语料是最值钱的资产：合成夹具只能证明判据自洽，真手数据才能拦住
"改阈值把某个动作改坏"。整份录制 6.8MB 不适合进仓库，所以按标签各取 1.2 秒。

注意：期望事件用**当前代码**重算（录制时那份 ev 是旧阈值的结果，直接拿来
当期望会让用例一上来就是红的），之后它才是"别改坏"的基线。

    .venv/bin/python tools/trim_corpus.py ~/gg-corpus/gestures-*.jsonl --force
"""
import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gesture_daemon as gd  # noqa: E402
from recording import events_key  # noqa: E402

CASES = Path(__file__).resolve().parent.parent / "tests" / "cases"
KEEP_SECONDS = 1.2


class _Lm:
    def __init__(self, pts):
        self.pts = [SimpleNamespace(x=p[0], y=p[1], z=p[2]) for p in pts]

    def __iter__(self):
        return iter(self.pts)

    def __getitem__(self, i):
        return self.pts[i]

    def __len__(self):
        return len(self.pts)


def recompute(profile, seg):
    ctrl = gd.Controller(profile or {})
    ctrl.swipe_active = True
    out = []
    for r in seg:
        lm = _Lm(r["lm"])
        wl = _Lm(r["wl"]) if r.get("wl") else None
        ev, _ratio, _state = ctrl.update(lm, r["t"], allow_pan=r.get("ap", True),
                                         wl=wl, hl=r.get("hl") or "")
        out.append(events_key(ev))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--force", action="store_true", help="覆盖已有用例")
    a = ap.parse_args()

    rows = [json.loads(l) for l in open(a.src, encoding="utf-8") if l.strip()]
    meta = next(r for r in rows if r.get("k") == "meta")
    frames = [r for r in rows if r.get("k") == "frame"]
    profile = gd.resolve(meta.get("profiles") or {}, "", "")

    by_label = {}
    for r in frames:
        by_label.setdefault(r.get("lb") or "-", []).append(r)

    made = 0
    for label, fr in sorted(by_label.items()):
        if label == "-" or len(fr) < 10:
            continue
        out = CASES / f"real-{label}.jsonl"
        if out.exists() and not a.force:
            print(f"  跳过（已存在）{out.name}")
            continue
        n = min(len(fr), int(KEEP_SECONDS * 30))
        seg = fr[:n]
        evs = recompute(profile, seg)
        fired = sum(1 for e in evs if e)
        with out.open("w", encoding="utf-8") as f:
            f.write(json.dumps({
                "k": "meta", "created": "trimmed",
                "note": f"真实语料 {label}（{Path(a.src).name}），ev 由当前代码生成",
                "profiles": meta.get("profiles"),
            }, ensure_ascii=False) + "\n")
            for r, ev in zip(seg, evs):
                f.write(json.dumps({
                    "k": "frame", "t": round(r["t"] - seg[0]["t"], 4),
                    "lm": r["lm"], "wl": r.get("wl"), "hl": r.get("hl", ""),
                    "sa": r.get("sa", True), "ap": r.get("ap", True),
                    # 不写前台 App：回归用例关心的是手型判据，不是当时在用哪个软件。
                    # （也避免把个人常用 App 带进公开仓库。）
                    "bundle": "", "name": "",
                    "ev": ev,
                }, ensure_ascii=False) + "\n")
        print(f"  {out.name}: {n} 帧，{fired} 帧有事件（{label}）")
        made += 1
    print(f"生成 {made} 个用例 -> {CASES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
