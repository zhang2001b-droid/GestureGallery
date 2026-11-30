#!/usr/bin/env python3
"""config.py 的回归测试：坏配置不能打死引擎，好配置不能被改坏。

没有 pytest 也能跑：
    .venv/bin/python tests/test_config.py
装上 pytest 之后 pytest 会直接收集这里的 test_* 函数。
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import (  # noqa: E402
    ACTION_KEYS, FALLBACK_DEFAULT, GESTURE_SPECS, SWIPE_MODES, load_zone,
    validate_profiles,
)
from gesture_daemon import build_parser  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _good():
    return json.loads((ROOT / "profiles.json").read_text())


def test_real_profile_is_clean():
    """仓库里那份配置必须通过校验，一条问题都不能有。"""
    clean, problems = validate_profiles(_good())
    assert not problems, f"真实配置有问题：{problems}"
    assert len(clean["apps"]) >= 8
    for key in ACTION_KEYS:
        assert key in clean["default"], f"default 缺 {key}"
    assert clean["default"]["swipe_by"] in SWIPE_MODES
    # 必须保留 orient 模式：这是实际在跑的那套翻页
    assert clean["apps"]["com.apple.Preview"]["swipe_by"] == "orient"


def test_unknown_key_is_reported():
    """历史遗留的死键（swipe_invert 等）必须被点名，而不是静默生效。"""
    prof = {"default": {"next": {"type": "key", "key": "right"}, "swipe_invert": True}}
    _, problems = validate_profiles(prof)
    assert any("swipe_invert" in p for p in problems), problems


def test_bad_key_falls_back_to_none():
    """按键名写错 -> 该动作退化为 none，不抛异常，其它动作照常。"""
    prof = {"default": {"zoom_in": {"type": "key", "key": "+++"},
                        "zoom_out": {"type": "key", "key": "-", "mods": ["cmd"]}}}
    clean, problems = validate_profiles(prof)
    assert clean["default"]["zoom_in"] == {"type": "none"}
    assert clean["default"]["zoom_out"]["key"] == "-"
    assert any("+++" in p for p in problems)


def test_bad_mod_is_reported_not_raised():
    """未知修饰键：生成配置时最常手滑的地方（曾经会抛 KeyError 打死引擎）。"""
    prof = {"default": {"zoom_in": {"type": "key", "key": "=", "mods": ["super"]}}}
    clean, problems = validate_profiles(prof)
    assert clean["default"]["zoom_in"] == {"type": "none"}
    assert any("super" in p for p in problems)


def test_unknown_action_type():
    prof = {"default": {"next": {"type": "kez"}}}
    clean, problems = validate_profiles(prof)
    assert clean["default"]["next"] == {"type": "none"}
    assert any("kez" in p for p in problems)


def test_pan_drag_uses_keycodes_not_mods():
    """drag 的 mods 是按键名（space），查 KEYCODES；写成 cmd 会被拒。"""
    ok = {"default": {"pan": {"type": "drag", "mods": ["space"], "button": "left"}}}
    clean, problems = validate_profiles(ok)
    assert clean["default"]["pan"]["mods"] == ["space"], problems

    bad = {"default": {"pan": {"type": "drag", "mods": ["cmd"]}}}
    clean, problems = validate_profiles(bad)
    assert clean["default"]["pan"]["mods"] == []
    assert any("pan.mods" in p for p in problems)


def test_dangling_by_name_is_reported():
    prof = {"default": {}, "apps": {"a.b": {}}, "by_name": {"Foo": "c.d"}}
    clean, problems = validate_profiles(prof)
    assert "Foo" not in clean["by_name"]
    assert any("c.d" in p for p in problems)


def test_top_level_garbage_does_not_explode():
    for junk in (None, [], "x", 3):
        clean, problems = validate_profiles(junk)
        assert problems
        assert set(clean["default"]) == set(FALLBACK_DEFAULT)


def test_gestures_defaults_and_override():
    """手感参数三层合并：默认 < 文件 < 命令行显式。"""
    from config import default_gestures, resolve_gestures

    d = default_gestures()
    assert set(d) == set(GESTURE_SPECS)
    assert resolve_gestures(None, None) == d
    # 文件里的值覆盖默认
    r = resolve_gestures(None, {"gestures": {"zoom_open": 0.62}})
    assert r["zoom_open"] == 0.62
    # 没传的 CLI 参数（None）绝不能把文件里的值盖回默认
    args = build_parser().parse_args([])
    assert args.zoom_open is None, "CLI 默认值必须是 None，否则每次启动都覆盖文件"
    assert resolve_gestures(args, {"gestures": {"zoom_open": 0.62}})["zoom_open"] == 0.62
    # 显式传了才算覆盖
    args2 = build_parser().parse_args(["--zoom-open", "0.7"])
    assert resolve_gestures(args2, {"gestures": {"zoom_open": 0.62}})["zoom_open"] == 0.7


def test_gestures_out_of_range_falls_back():
    prof = {"default": {}, "gestures": {"zoom_open": 5.0, "bogus_key": 1}}
    clean, problems = validate_profiles(prof)
    assert clean["gestures"]["zoom_open"] == 0.50
    assert any("zoom_open" in p for p in problems)
    assert any("bogus_key" in p for p in problems)


def test_extends_inherits_and_overrides():
    prof = {
        "default": {},
        "presets": {"viewer": {"next": {"type": "key", "key": "pagedown"},
                               "pan": {"type": "scroll"}}},
        "apps": {
            "a.b": {"extends": "viewer"},
            "c.d": {"extends": "viewer", "pan": {"type": "drag", "mods": ["space"]}},
        },
    }
    clean, problems = validate_profiles(prof)
    assert not problems, problems
    assert clean["apps"]["a.b"]["next"]["key"] == "pagedown"
    assert clean["apps"]["a.b"]["pan"]["type"] == "scroll"
    # 子段覆盖父段的同名键
    assert clean["apps"]["c.d"]["pan"]["type"] == "drag"
    assert clean["apps"]["c.d"]["next"]["key"] == "pagedown"


def test_extends_cycle_is_reported_not_looped():
    prof = {"default": {}, "presets": {"a": {"extends": "b"}, "b": {"extends": "a"}},
            "apps": {"x.y": {"extends": "a"}}}
    clean, problems = validate_profiles(prof)
    assert any("成环" in p for p in problems), problems
    assert clean["apps"]["x.y"]["next"] if "next" in clean["apps"]["x.y"] else True


def test_extends_missing_parent_is_reported():
    prof = {"default": {}, "apps": {"a.b": {"extends": "nope"}}}
    clean, problems = validate_profiles(prof)
    assert any("nope" in p for p in problems), problems


def test_save_gestures_roundtrip():
    """菜单改完写回文件，重启还能读回来。"""
    import config

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "profiles.json"
        path.write_text(json.dumps({"default": {}, "apps": {"a.b": {}}}), encoding="utf-8")
        old = config.profile_path
        config.profile_path = lambda: path
        try:
            config.save_gestures({"zoom_open": 0.66, "pan_gain": 1.8})
            raw = json.loads(path.read_text(encoding="utf-8"))
            assert raw["gestures"]["zoom_open"] == 0.66
            assert raw["apps"] == {"a.b": {}}, "写回不能动别的键"
            back, problems = config.load_profiles_checked()
            assert not problems, problems
            assert back["gestures"]["zoom_open"] == 0.66
            assert back["gestures"]["pan_gain"] == 1.8
        finally:
            config.profile_path = old


def test_zone_loader():
    assert load_zone({"zone": {"x0": 0.1, "y0": 0.2, "x1": 0.5, "y1": 0.9}})["x1"] == 0.5
    assert load_zone({"zone": {"x0": 0.5, "y0": 0.2, "x1": 0.1, "y1": 0.9}}) is None
    assert load_zone({"zone": "junk"}) is None
    assert load_zone({}) is None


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
