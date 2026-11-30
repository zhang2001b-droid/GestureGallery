#!/usr/bin/env python3
"""profiles.json 的路径、加载、校验与写回。

单独成模块的理由：它要能脱离 cv2 / mediapipe 被单测覆盖 —— 一 import
`gesture_daemon` 就会拉起整个识别栈（约 1.5s，且依赖模型文件）。

校验的目标不是"配置写得漂亮"，而是**不让一个错字打掉引擎线程**：
改之前 `run_action` 遇到未知键名会抛 ValueError，异常一路冒到 Engine.run 的
broad except，整个手势引擎直接退出，只能去菜单点重启。
"""
import json
import shutil
import sys
from pathlib import Path

from actions import BUTTONS, KEYCODES, MODS

HERE = Path(__file__).resolve().parent

# profiles.json 里允许出现的键。多出来的键（历史遗留的 swipe_invert 之类）
# 会被点名告警 —— 它们不会生效，但会让人以为改了有用。
ACTION_KEYS = ("zoom_in", "zoom_out", "next", "prev", "fullscreen", "close",
                "video_fullscreen")
PROFILE_KEYS = set(ACTION_KEYS) | {"pan", "swipe_by", "swipe_orient_invert"}
ACTION_TYPES = {"key", "scroll", "click", "none"}
PAN_TYPES = {"scroll", "drag", "none"}
SWIPE_MODES = {"palm", "fingers", "orient"}

FALLBACK_DEFAULT = {
    "zoom_in": {"type": "key", "key": "+", "mods": ["cmd"]},
    "zoom_out": {"type": "key", "key": "-", "mods": ["cmd"]},
    "next": {"type": "key", "key": "right"},
    "prev": {"type": "key", "key": "left"},
    "fullscreen": {"type": "key", "key": "f", "mods": ["ctrl", "cmd"]},
    "close": {"type": "key", "key": "w", "mods": ["cmd"]},
    "pan": {"type": "scroll", "gain": 1.2},
}

# 手感参数的唯一真相：范围、显示精度、默认值都在这一张表里。
# 以前同一个参数有三处默认值、且菜单调完不落盘 —— 平移增益在 PanSession
# 是 1.5、菜单是 1.2、9 个 App 段各写一遍 1.2，改一次要改 11 处。
# 现在：菜单滑杆的范围/精度、CLI 的默认值、消失后回落的值，全部读这里。
GESTURE_SPECS = {
    # name: (中文名, 下限, 上限, 小数位, 默认值, 是否出现在设置窗)
    "zoom_open": ("放大阈值", 0.30, 0.90, 2, 0.50, True),
    "zoom_out_peak": ("捏回幅度", 0.05, 0.30, 2, 0.10, True),
    "zoom_gap": ("缩放间隔 s", 0.10, 1.00, 2, 0.35, True),
    "pan_gain": ("平移增益", 0.40, 3.00, 2, 1.20, True),
    "pan_smooth": ("平移平滑", 0.03, 0.40, 2, 0.12, True),
    "pan_deadzone": ("平移死区", 0.0005, 0.010, 4, 0.0025, True),
    "min_hand": ("距离门控", 0.02, 0.30, 3, 0.08, True),
    # 没有滑杆，但同样可以在 profiles.json 的 gestures 节里改
    "hand_min_m": ("手距下限 m", 0.05, 2.00, 2, 0.35, False),
    "hand_max_m": ("手距上限 m", 0.20, 5.00, 2, 1.00, False),
    "cover_pause_m": ("遮挡距离 m", 0.05, 1.00, 2, 0.30, False),
    "depth_present_min": ("在场占比 %", 5.0, 80.0, 1, 30.0, False),
    "depth_hysteresis": ("在场滞回 %", 0.0, 30.0, 1, 5.0, False),
    # 静态手势（全屏/关闭）的两个手感旋钮：真机误触时最先调它们
    "static_hold": ("静态手势持握 s", 0.20, 2.00, 2, 0.50, False),
    # 真机语料：V 的 gap 中位 0.51（最小 0.24），两指并拢最大 0.15
    "victory_gap": ("V 张开阈值", 0.10, 1.20, 2, 0.22, False),
    # 双手"凑多近"才算互相干扰：按掌心尺寸归一化（相距几个手掌宽）
    "two_hand_gap": ("双手靠近阈值", 0.5, 8.0, 1, 2.5, False),
}

SLIDER_NAMES = tuple(n for n, spec in GESTURE_SPECS.items() if spec[5])


def default_gestures():
    return {name: spec[4] for name, spec in GESTURE_SPECS.items()}


def _check_gestures(where, g, problems):
    """把手感参数收成干净的一份。越界或类型不对 -> 回落到默认值并记一条。"""
    out = default_gestures()
    if g is None:
        return out
    if not isinstance(g, dict):
        problems.append(f"{where}: gestures 不是对象，已用默认值")
        return out
    for key in sorted(set(g) - set(GESTURE_SPECS)):
        problems.append(f"{where}.{key}: 不是已知的手感参数，已忽略（不会生效）")
    for key, (label, lo, hi, digits, default, _slider) in GESTURE_SPECS.items():
        if key not in g:
            continue
        v = g[key]
        if not _num(v) or not lo <= float(v) <= hi:
            problems.append(
                f"{where}.{key}: {v!r} 不在 {lo}..{hi}，按默认 {default} 处理")
            continue
        out[key] = round(float(v), digits)
    return out


def resolve_gestures(args=None, prof=None):
    """合并三层：默认值 < profiles.json 的 gestures < 命令行显式指定的。

    命令行参数默认值都是 None，"没传"和"传了默认值"能区分开 —— 否则
    每次启动都会把你写在文件里的调参覆盖掉。
    """
    out = default_gestures()
    if isinstance(prof, dict):
        out.update(prof.get("gestures") or {})
    if args is not None:
        for name in GESTURE_SPECS:
            v = getattr(args, name, None)
            if v is not None:
                out[name] = float(v)
    return out


def profile_path():
    """打包成 App 后配置放用户目录，方便直接编辑；源码运行仍用项目里的文件。"""
    if getattr(sys, "frozen", False):
        d = Path.home() / "Library" / "Application Support" / "GestureGallery"
        d.mkdir(parents=True, exist_ok=True)
        p = d / "profiles.json"
        if not p.exists():
            base = Path(getattr(sys, "_MEIPASS", HERE))
            shutil.copyfile(base / "profiles.json", p)
        return p
    return HERE / "profiles.json"


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_action(where, act, problems):
    """返回一个干净的动作；不合法就退化成 none，并记一条问题。"""
    if not isinstance(act, dict):
        problems.append(f"{where}: 不是对象，按 none 处理")
        return {"type": "none"}
    kind = act.get("type", "none")
    if kind not in ACTION_TYPES:
        problems.append(
            f"{where}: type={kind!r} 不认识（只支持 {'/'.join(sorted(ACTION_TYPES))}），按 none 处理")
        return {"type": "none"}
    if kind == "key":
        key = act.get("key")
        if key not in KEYCODES:
            problems.append(
                f"{where}: key={key!r} 不在按键表里（见 actions.py KEYCODES），按 none 处理")
            return {"type": "none"}
        mods = act.get("mods", [])
        if not isinstance(mods, list) or any(m not in MODS for m in mods):
            problems.append(
                f"{where}: mods={mods!r} 里有不认识的修饰键（只有 {'/'.join(sorted(MODS))}），"
                "按 none 处理")
            return {"type": "none"}
        count = act.get("count", 1)
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 20:
            problems.append(f"{where}: count={count!r} 不在 1..20，按 1 处理")
            count = 1
        return {"type": "key", "key": key, "mods": list(mods), "count": count}
    if kind == "click":
        count = act.get("count", 1)
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 3:
            problems.append(f"{where}: click.count={count!r} 不在 1..3，按 1 处理")
            count = 1
        button = act.get("button", "left")
        if button not in BUTTONS:
            problems.append(f"{where}: click.button={button!r} 不认识，按 left 处理")
            button = "left"
        return {"type": "click", "count": count, "button": button}
    if kind == "scroll":
        lines = act.get("lines")
        if not isinstance(lines, int) or isinstance(lines, bool) or not -50 <= lines <= 50:
            problems.append(f"{where}: lines={lines!r} 不合法（-50..50 的整数），按 none 处理")
            return {"type": "none"}
        return {"type": "scroll", "lines": lines}
    return {"type": "none"}


def _check_pan(where, pan, problems):
    if pan is None:
        return None
    if not isinstance(pan, dict):
        problems.append(f"{where}: pan 不是对象，按 none 处理")
        return {"type": "none"}
    kind = pan.get("type", "none")
    if kind not in PAN_TYPES:
        problems.append(
            f"{where}: pan.type={kind!r} 不认识（只支持 {'/'.join(sorted(PAN_TYPES))}），按 none 处理")
        return {"type": "none"}
    out = {"type": kind}
    gain = pan.get("gain", 1.5)
    if not _num(gain) or not 0.05 <= float(gain) <= 20:
        problems.append(f"{where}: pan.gain={gain!r} 不在 0.05..20，按 1.5 处理")
        gain = 1.5
    out["gain"] = float(gain)
    if pan.get("invert"):
        out["invert"] = True
    if kind == "drag":
        # 注意：drag 的 mods 是**按键名**（space 等），查 KEYCODES，不是 MODS
        mods = pan.get("mods", [])
        if not isinstance(mods, list) or any(m not in KEYCODES for m in mods):
            problems.append(f"{where}: pan.mods={mods!r} 里有不认识的按键名，按空处理")
            mods = []
        out["mods"] = list(mods)
        button = pan.get("button", "left")
        if button not in BUTTONS:
            problems.append(
                f"{where}: pan.button={button!r} 不认识（只有 {'/'.join(sorted(BUTTONS))}），按 left 处理")
            button = "left"
        out["button"] = button
    return out


def _check_profile(where, prof, problems):
    if not isinstance(prof, dict):
        problems.append(f"{where}: 不是对象，整段作废（回落到 default）")
        return dict(FALLBACK_DEFAULT)
    for key in sorted(set(prof) - PROFILE_KEYS):
        problems.append(f"{where}.{key}: 不是已知配置项，已忽略（不会生效）")
    out = {}
    for key in ACTION_KEYS:
        if key in prof:
            out[key] = _check_action(f"{where}.{key}", prof[key], problems)
    pan = _check_pan(where, prof.get("pan"), problems)
    if pan is not None:
        out["pan"] = pan
    mode = prof.get("swipe_by", "fingers")
    if mode not in SWIPE_MODES:
        problems.append(
            f"{where}.swipe_by={mode!r} 不认识（只支持 {'/'.join(sorted(SWIPE_MODES))}），按 fingers 处理")
        mode = "fingers"
    out["swipe_by"] = mode
    if prof.get("swipe_orient_invert"):
        out["swipe_orient_invert"] = True
    return out


def _resolve_extends(apps, presets, problems):
    """把 "extends" 一层层拼平；成环就报错并当作没有父段。"""
    resolved = {}

    def build(name, stack):
        if name in resolved:
            return resolved[name]
        if name in stack:
            problems.append(f"extends 成环：{' -> '.join(stack + [name])}，该段已忽略继承")
            return {}
        src = apps.get(name, presets.get(name))
        if not isinstance(src, dict):
            return {}
        parent = src.get("extends")
        base = {}
        if parent:
            if parent in apps or parent in presets:
                base = dict(build(parent, stack + [name]))
            else:
                problems.append(f"{name}.extends 指向不存在的 {parent!r}，已忽略继承")
        merged = dict(base)
        merged.update({k: v for k, v in src.items() if k != "extends"})
        resolved[name] = merged
        return merged

    for name in list(apps) + list(presets):
        build(name, [])
    return resolved


def validate_profiles(prof):
    """返回 (可用的 profile, 问题列表)。问题列表非空时仍返回可用的对象。

    原则：坏的那一段退化成安全值，其它段照常用 —— 不让一处手滑废掉整份配置。
    """
    problems = []
    if not isinstance(prof, dict):
        return {"default": dict(FALLBACK_DEFAULT), "apps": {}, "by_name": {}}, \
               ["顶层不是 JSON 对象，已用内置兜底"]
    default = prof.get("default")
    if not isinstance(default, dict):
        problems.append("缺少 default 段，已用内置兜底")
        default = dict(FALLBACK_DEFAULT)
    out = {
        "default": _check_profile("default", default, problems),
        "gestures": _check_gestures("gestures", prof.get("gestures"), problems),
        "apps": {},
        "by_name": {},
    }
    apps = prof.get("apps", {})
    if not isinstance(apps, dict):
        problems.append("apps 不是对象，已忽略")
        apps = {}
    presets = prof.get("presets", {})
    if not isinstance(presets, dict):
        problems.append("presets 不是对象，已忽略")
        presets = {}
    # extends 先把原始段拼好再校验：8 个浏览器段原本一字不差地复制，
    # 改一次要改 8 处；现在它们各自只有一行 "extends": "viewer"。
    merged = _resolve_extends(apps, presets, problems)
    for bid in apps:
        out["apps"][bid] = _check_profile(f"apps.{bid}", merged.get(bid, {}), problems)
    by_name = prof.get("by_name", {})
    if not isinstance(by_name, dict):
        problems.append("by_name 不是对象，已忽略")
        by_name = {}
    for label, bid in by_name.items():
        if bid not in out["apps"]:
            problems.append(f"by_name.{label} 指向的 {bid!r} 在 apps 里不存在，会回落到 default")
            continue
        out["by_name"][label] = bid
    return out, problems


def load_profiles_raw():
    """不做校验地读出来 —— 写回文件时用它，避免把用户的配置改写成清理版。"""
    return json.loads(profile_path().read_text())


def load_profiles_checked():
    """读 + 校验，返回 (可用的 profile, 问题列表)。日志由调用方决定怎么写 ——
    启动时要打一份，热加载失败时也要打一份。"""
    return validate_profiles(load_profiles_raw())


def load_profiles():
    """读 + 校验，永远返回可用的配置（坏段落级降级，不抛异常）。"""
    return load_profiles_checked()[0]


def _write_profiles(prof):
    profile_path().write_text(json.dumps(prof, ensure_ascii=False, indent=2))


def load_zone(prof):
    """操作区矩形（归一化、未镜像坐标，与 MediaPipe 原始 landmark 一致）。"""
    z = prof.get("zone") if isinstance(prof, dict) else None
    if not isinstance(z, dict):
        return None
    try:
        x0, y0, x1, y1 = (float(z[k]) for k in ("x0", "y0", "x1", "y1"))
    except (KeyError, TypeError, ValueError):
        return None
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        return None
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


def save_gestures(updates):
    """把菜单里改的手感参数写回 profiles.json，返回真正落盘的一份。

    以前菜单只 set_params() 不写文件 —— 调好的手感重启就没了（说明书里
    还写着"不会保存"）。现在写回文件，且只动 gestures 这一节，别的键原样保留。
    """
    prof = {}
    try:
        prof = load_profiles_raw()
    except Exception:
        prof = {}
    if not isinstance(prof, dict):
        prof = {}
    current = prof.get("gestures")
    if not isinstance(current, dict):
        current = {}
    merged = dict(current)
    for key, value in (updates or {}).items():
        if key in GESTURE_SPECS:
            merged[key] = float(value)
    prof["gestures"] = merged
    _write_profiles(prof)
    return merged


def save_zone(zone):
    try:
        prof = load_profiles_raw()
    except Exception:
        prof = {}
    prof["zone"] = zone
    _write_profiles(prof)


def clear_saved_zone():
    try:
        prof = load_profiles_raw()
    except Exception:
        return
    if "zone" in prof:
        prof.pop("zone", None)
        _write_profiles(prof)


def zone_text(zone):
    if not zone:
        return ""
    return (f'{zone["x0"]:.2f},{zone["y0"]:.2f},'
            f'{zone["x1"]:.2f},{zone["y1"]:.2f}')
