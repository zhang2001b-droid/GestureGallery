"""把动作注入到当前最前台 App。"""
import atexit
import ctypes
import subprocess
import time

import Quartz
from AppKit import NSScreen, NSWorkspace

MODS = {
    "cmd": Quartz.kCGEventFlagMaskCommand,
    "alt": Quartz.kCGEventFlagMaskAlternate,
    "ctrl": Quartz.kCGEventFlagMaskControl,
    "shift": Quartz.kCGEventFlagMaskShift,
}

# Apple 虚拟键码。字母补全是为了让新增动作（关闭 ⌘W、全屏 ⌃⌘F）能直接写进
# profiles.json —— 以前只有 a~f，写 "w" 会被校验判成非法按键并退化成 none。
KEYCODES = {
    "=": 24, "+": 24, "-": 27, "_": 27,
    "0": 29, "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26,
    "8": 28, "9": 25,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "space": 49, "esc": 53, "tab": 48, "return": 36,
    "pageup": 116, "pagedown": 121, "home": 115, "end": 119,
    "a": 0, "b": 11, "c": 8, "d": 2, "e": 14, "f": 3, "g": 5, "h": 4,
    "i": 34, "j": 38, "k": 40, "l": 37, "m": 46, "n": 45, "o": 31, "p": 35,
    "q": 12, "r": 15, "s": 1, "t": 17, "u": 32, "v": 9, "w": 13, "x": 7,
    "y": 16, "z": 6,
}


_front_cache = {"asn": None, "bid": "", "name": ""}

# 所有"按住某个键/鼠标"的会话都登记在这里。进程退出（包括异常退出、被 Ctrl+C、
# App 被关掉）时兜底松开 —— 否则系统会一直认为空格或鼠标左键处于按下状态，
# 比程序没退出还难受，而且只能重启或手工点一下才能恢复。
_held = []


def _release_all():
    for session in list(_held):
        try:
            session.end()
        except Exception:
            pass


atexit.register(_release_all)


def release_all():
    """给退出路径显式调用（幂等）。"""
    _release_all()


def _lsappinfo(*args):
    r = subprocess.run(
        ["/usr/bin/lsappinfo", *args], capture_output=True, text=True, timeout=2
    )
    return r.stdout if r.returncode == 0 else ""


def frontmost_app():
    # 用 lsappinfo 子进程查询：某些 Python 进程里 NSWorkspace 会一直返回过期值。
    try:
        asn = _lsappinfo("front").strip().splitlines()[0].strip()
        if asn:
            if _front_cache["asn"] != asn:
                info = _lsappinfo("info", asn)
                bid = ""
                for line in info.splitlines():
                    s = line.strip()
                    if s.startswith('bundleID="'):
                        bid = s.split('"', 2)[1]
                        break
                name = ""
                head = _lsappinfo("info", "-only", "name", asn).strip().splitlines()
                if head and head[0].startswith('"'):
                    name = head[0].split('"', 2)[1]
                _front_cache.update(asn=asn, bid=bid, name=name)
            if _front_cache["bid"]:
                return _front_cache["bid"], _front_cache["name"]
            # bid 为空 = 这次 lsappinfo 没问出来。以前把 asn 也缓存了，于是同一个
            # asn 之后永远不再重查，永久落到下面的 NSWorkspace 回退 —— 而那条
            # 路径正是注释里说的"会返回过期值"。清掉 asn，下一帧重试。
            _front_cache["asn"] = None
    except Exception:
        pass

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return (app.bundleIdentifier() or ""), (app.localizedName() or "")


def is_trusted():
    try:
        lib = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(lib.AXIsProcessTrusted())
    except Exception:
        return False


def _source():
    return Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)


def press(key, mods=(), count=1, interval=0.06):
    code = KEYCODES.get(key)
    if code is None:
        raise ValueError(f"unknown key: {key}")
    flags = 0
    for m in mods:
        flags |= MODS[m]
    if key == "+":
        flags |= MODS["shift"]
    src = _source()
    for i in range(count):
        for is_down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(src, code, is_down)
            Quartz.CGEventSetFlags(ev, flags)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        if i + 1 < count:
            time.sleep(interval)


def scroll(lines):
    src = _source()
    ev = Quartz.CGEventCreateScrollWheelEvent(
        src, Quartz.kCGScrollEventUnitLine, 1, int(lines)
    )
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def screen_size():
    f = NSScreen.mainScreen().frame()
    return f.size.width, f.size.height


def mouse_location():
    return Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))


def scroll_px(dx, dy):
    """像素级两轴滚轮：手掌下移 = 内容下移（自然滚动）。"""
    src = _source()
    ev = Quartz.CGEventCreateScrollWheelEvent(
        src, Quartz.kCGScrollEventUnitPixel, 2, int(dy), int(-dx)
    )
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


BUTTONS = {
    "left": (
        Quartz.kCGEventLeftMouseDown,
        Quartz.kCGEventLeftMouseDragged,
        Quartz.kCGEventLeftMouseUp,
        Quartz.kCGMouseButtonLeft,
    ),
    "middle": (
        Quartz.kCGEventOtherMouseDown,
        Quartz.kCGEventOtherMouseDragged,
        Quartz.kCGEventOtherMouseUp,
        Quartz.kCGMouseButtonCenter,
    ),
}


class Drag:
    """按住鼠标（可先按下并按住一个键，如空格 Hand 工具）拖动画面。"""

    def __init__(self, mods=(), button="left", gain=1.5):
        self.mods = list(dict.fromkeys(mods))
        self.button = BUTTONS.get(button, BUTTONS["left"])
        self.gain = gain
        self.active = False
        self.cursor = (0.0, 0.0)

    def _hold_mods(self, down):
        src = _source()
        for m in self.mods:
            code = KEYCODES.get(m)
            if code is None:
                continue
            ev = Quartz.CGEventCreateKeyboardEvent(src, code, down)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def begin(self):
        if self.active:
            return
        self.cursor = mouse_location()
        if self not in _held:
            _held.append(self)   # 先登记再按键：万一 _hold_mods 抛异常也松得掉
        self._hold_mods(True)
        time.sleep(0.03)
        down = self.button[0]
        ev = Quartz.CGEventCreateMouseEvent(_source(), down, self.cursor, self.button[3])
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        self.active = True

    def move(self, dx, dy):
        if not self.active:
            return
        w, h = screen_size()
        px = dx * w * self.gain
        py = dy * h * self.gain
        if abs(px) < 1.0 and abs(py) < 1.0:  # 亚像素抖动不发事件
            return
        x = min(max(self.cursor[0] + px, 0), w - 1)
        y = min(max(self.cursor[1] + py, 0), h - 1)
        self.cursor = (x, y)
        ev = Quartz.CGEventCreateMouseEvent(
            _source(), self.button[1], self.cursor, self.button[3]
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def end(self):
        # 先松修饰键、再清登记：任何一步失败都不能让"按住空格"留在系统里。
        try:
            if self.active:
                ev = Quartz.CGEventCreateMouseEvent(
                    _source(), self.button[2], self.cursor, self.button[3]
                )
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        finally:
            self.active = False
            if self in _held:
                _held.remove(self)
            self._hold_mods(False)


class PanSession:
    """一次握拳平移会话。cfg 来自 profiles.json 的 pan 字段。

    {"type": "scroll", "gain": 1.2}                 滚轮平移（预览）
    {"type": "drag", "mods": ["space"], "button": "left", "gain": 1.2}   空格+拖动（PS/CAD）
    """

    def __init__(self):
        self.cfg = {}
        self.kind = "none"
        self.gain = 1.5
        self.invert = False
        self.drag = None
        self.active = False

    def begin(self, cfg, gain=None):
        self.end()
        self.cfg = cfg or {}
        self.kind = self.cfg.get("type", "none")
        self.gain = float(gain if gain is not None else self.cfg.get("gain", 1.5))
        self.invert = bool(self.cfg.get("invert", False))
        if self.kind == "none":
            return False
        if self.kind == "drag":
            self.drag = Drag(
                mods=self.cfg.get("mods", ()),
                button=self.cfg.get("button", "left"),
                gain=self.gain,
            )
            self.drag.begin()
        self.active = True
        return True

    def move(self, dx, dy):
        if not self.active:
            return
        if self.invert:
            dx, dy = -dx, -dy
        if self.drag is not None:
            self.drag.move(dx, dy)
        elif self.kind == "scroll":
            w, h = screen_size()
            scroll_px(dx * w * self.gain, dy * h * self.gain)

    def end(self):
        if not self.active:
            return
        if self.drag is not None:
            self.drag.end()
            self.drag = None
        self.active = False


def click(count=1, button="left"):
    """在**当前光标位置**点击若干次。

    视频全屏没有统一的系统快捷键：YouTube/Vimeo/B 站用 f，而通用 HTML5
    视频是"双击画面"。所以留一个 click 动作，让配置去选。
    """
    spec = BUTTONS.get(button, BUTTONS["left"])
    pos = mouse_location()
    for i in range(max(1, int(count))):
        for ev_type in (spec[0], spec[2]):   # down / up
            ev = Quartz.CGEventCreateMouseEvent(_source(), ev_type, pos, spec[3])
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        if i + 1 < count:
            time.sleep(0.08)


def run_action(action):
    if not action or action.get("type") == "none":
        return False
    kind = action["type"]
    if kind == "key":
        press(action["key"], action.get("mods", ()), action.get("count", 1))
        return True
    if kind == "scroll":
        scroll(action["lines"])
        return True
    if kind == "click":
        click(action.get("count", 1), action.get("button", "left"))
        return True
    raise ValueError(f"unknown action: {kind}")
