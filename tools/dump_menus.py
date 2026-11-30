#!/usr/bin/env python3
"""打印当前最前台 App 的菜单快捷键，用来填 profiles.json。

需要先给运行本脚本的终端授予辅助功能权限。
"""
import sys
from pathlib import Path

from AppKit import NSWorkspace
from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    kAXChildrenAttribute,
    kAXMenuBarAttribute,
    kAXMenuItemCmdCharAttribute,
    kAXMenuItemCmdModifiersAttribute,
    kAXTitleAttribute,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from actions import is_trusted


def attr(el, name):
    err, value = AXUIElementCopyAttributeValue(el, name, None)
    return value if err == 0 else None


def mods(m):
    if not m:
        return "cmd"
    out = []
    if m & 2:
        out.append("alt")
    if m & 4:
        out.append("ctrl")
    if m & 1:
        out.append("shift")
    out.append("cmd")
    return "+".join(out)


def walk(el, depth=0, show_all=False):
    title = attr(el, kAXTitleAttribute) or ""
    char = attr(el, kAXMenuItemCmdCharAttribute)
    mod = attr(el, kAXMenuItemCmdModifiersAttribute)
    kids = attr(el, kAXChildrenAttribute) or []

    if title and (char or show_all):
        shortcut = f"    [{mods(mod)}+{char}]" if char else ""
        print("  " * depth + title + shortcut)
    for child in kids:
        walk(child, depth + (1 if title else 0), show_all)


def main():
    if not is_trusted():
        print("缺少辅助功能权限：系统设置 → 隐私与安全性 → 辅助功能，勾选终端。")
        return 2
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    print(f"{app.localizedName()} ({app.bundleIdentifier()})")
    print("-" * 50)
    ax_app = AXUIElementCreateApplication(app.processIdentifier())
    bar = attr(ax_app, kAXMenuBarAttribute)
    if bar is None:
        print("拿不到菜单栏（该 App 可能没有菜单或尚未激活）。")
        return 1
    walk(bar, show_all="--all" in sys.argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
