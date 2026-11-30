#!/usr/bin/env python3
"""菜单栏控制面板：查看状态、暂停注入、调参、重启引擎。

摄像头与辅助功能权限都归属启动它的终端，所以仍然从终端运行：
    .venv/bin/python menubar_app.py
"""
import argparse
import json
import sys
import time
from pathlib import Path

import objc
from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSButton,
    NSFont,
    NSMakeRect,
    NSMenu,
    NSMenuItem,
    NSEvent,
    NSEventMaskKeyDown,
    NSEventModifierFlagCommand,
    NSEventModifierFlagShift,
    NSObject,
    NSSlider,
    NSStatusBar,
    NSTextField,
    NSTimer,
    NSVariableStatusItemLength,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskTitled,
)

from config import GESTURE_SPECS, SLIDER_NAMES, save_gestures
from gesture_daemon import Engine, acquire_single_instance, build_parser

ROW_H = 34
# 滑杆的范围与精度来自 config.GESTURE_SPECS —— 以前这里和 argparse 各有一份
# 默认值，改一处忘一处就会"界面显示 0.50、实际跑 0.60"。
SPECS = [(n, GESTURE_SPECS[n][0], GESTURE_SPECS[n][1],
          GESTURE_SPECS[n][2], GESTURE_SPECS[n][3]) for n in SLIDER_NAMES]


def make_label(text, rect, size=12):
    f = NSTextField.alloc().initWithFrame_(rect)
    f.setStringValue_(text)
    f.setBezeled_(False)
    f.setDrawsBackground_(False)
    f.setEditable_(False)
    f.setSelectable_(False)
    f.setFont_(NSFont.systemFontOfSize_(size))
    return f


class AppController(NSObject):
    def initWithEngine_(self, engine):
        self = objc.super(AppController, self).init()
        if self is None:
            return None
        self.engine = engine
        self.rows = []
        self.value_labels = {}
        self.window = None
        return self

    # ---- 菜单栏 ----
    def install(self):
        bar = NSStatusBar.systemStatusBar()
        self.status_item = bar.statusItemWithLength_(NSVariableStatusItemLength)
        self.status_item.button().setTitle_("手势")
        self.status_item.button().setFont_(NSFont.systemFontOfSize_(12))

        menu = NSMenu.alloc().init()
        self.front_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("前台：—", None, "")
        self.front_item.setEnabled_(False)
        self.hand_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("手势：—", None, "")
        self.hand_item.setEnabled_(False)
        self.state_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("状态：—", None, "")
        self.state_item.setEnabled_(False)
        menu.addItem_(self.front_item)
        menu.addItem_(self.hand_item)
        menu.addItem_(self.state_item)
        menu.addItem_(NSMenuItem.separatorItem())

        self.pause_item = self._action_item(menu, "暂停", "togglePause:")
        self.inject_item = self._action_item(menu, "注入屏幕", "toggleInject:")
        # 按实际状态初始化：--dry 启动时原来也勾着，用户点一下"关掉"反而把
        # 本来就关着的开关按成关（第一次点击失效，之后一直看起来"没反应"）。
        self.inject_item.setState_(1 if self.engine.inject else 0)
        self.depth_item = self._action_item(menu, "深度门控（手距/在场）", "toggleDepth:")
        self.depth_item.setState_(1 if self.engine.depth_gate else 0)
        self.swipe_gate_item = self._action_item(menu, "翻页激活层（手需抬起）", "toggleSwipeGate:")
        self.swipe_gate_item.setState_(1 if self.engine.swipe_gate else 0)

        self.zone_cal_item = self._action_item(menu, "标定操作区（8 秒）…", "calibrateZone:")
        self.zone_clear_item = self._action_item(menu, "清除操作区", "clearZone:")

        hand_menu = NSMenu.alloc().init()
        self.hand_items = []
        for title, want, tag in (("自动", "any", 0), ("左手", "left", 1), ("右手", "right", 2)):
            it = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, "setHand:", "")
            it.setTarget_(self)
            it.setTag_(tag)
            hand_menu.addItem_(it)
            self.hand_items.append((want, it))
        hand_menu.addItem_(NSMenuItem.separatorItem())
        self.swap_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "翻转左右手标记", "toggleHandSwap:", "")
        self.swap_item.setTarget_(self)
        self.swap_item.setState_(1 if self.engine.hand_swap else 0)
        hand_menu.addItem_(self.swap_item)
        hand_sub = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("用哪只手", None, "")
        hand_sub.setSubmenu_(hand_menu)
        menu.addItem_(hand_sub)

        self._action_item(menu, "手势速查…", "showGestureHelp:")
        self._action_item(menu, "打开设置…", "openSettings:")
        self._action_item(menu, "重新启动引擎", "restartEngine:")
        menu.addItem_(NSMenuItem.separatorItem())
        self._action_item(menu, "退出", "quitApp:")

        self.status_item.setMenu_(menu)
        self.menu = menu
        self.menu_open = False
        menu.setDelegate_(self)  # 菜单跟踪期间改标题会让 AppKit 崩溃，见 menuWillOpen_
        self._install_pause_hotkey()
        self.timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.5, self, "tick:", None, True
        )

    # ---- 全局快捷键 Cmd+Shift+G：一键暂停/恢复注入 ----
    def _is_pause_hotkey(self, ev):
        mods = ev.modifierFlags() & (
            NSEventModifierFlagCommand | NSEventModifierFlagShift)
        if mods != (NSEventModifierFlagCommand | NSEventModifierFlagShift):
            return False
        return (ev.charactersIgnoringModifiers() or "").lower() == "g"

    def _on_hotkey(self, ev):
        if self._is_pause_hotkey(ev):
            self.togglePause_(None)

    def _on_local_hotkey(self, ev):
        if self._is_pause_hotkey(ev):
            self.togglePause_(None)
            return None
        return ev

    def _install_pause_hotkey(self):
        # 全局监听需要辅助功能权限（注入本来就要）；未授权则静默无效，不影响其它功能。
        self._hk_global = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            NSEventMaskKeyDown, self._on_hotkey)
        self._hk_local = NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            NSEventMaskKeyDown, self._on_local_hotkey)

    # ---- NSMenuDelegate：菜单展开期间冻结标题更新 ----
    def menuWillOpen_(self, menu):
        self.menu_open = True
        self._refresh_items(self.engine.status_snapshot())

    def menuDidClose_(self, menu):
        self.menu_open = False

    def _action_item(self, menu, title, action):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
        item.setTarget_(self)
        menu.addItem_(item)
        return item

    def tick_(self, timer):
        s = self.engine.status_snapshot()
        hm = s.get("hm", 0.0)
        gate = s.get("gate", "")
        dist = f"{hm:.2f}m" if hm else "-"
        # 状态栏按钮实时可见；菜单展开时冻结菜单项标题（跟踪期改标题会崩 AppKit）
        if s["error"]:
            title = "手势!"
        elif s["paused"]:
            title = f"手势 {dist} 暂停"
        elif s.get("calib"):
            title = f"手势 标定 {s['calib']}s"
        elif gate == "ZONE":
            title = f"手势 {dist} 区域外"
        elif gate == "ABSENT":
            title = f"手势 {dist} 范围外"
        elif gate == "TWO-HANDS":
            title = "手势 双手"
        elif gate == "DEPTH-FAIL":
            title = "手势 无深度"
        elif gate == "COVER":
            title = f"手势 {dist} 遮挡"
        elif s["running"]:
            title = f"手势 {dist}"
        else:
            title = "手势!"
        self.status_item.button().setTitle_(title)
        if not self.menu_open:
            self._refresh_items(s)

    def _refresh_items(self, s):
        hm = s.get("hm", 0.0)
        gate = s.get("gate", "")
        dist = f"{hm:.2f}m" if hm else "-"
        self.front_item.setTitle_(f'前台：{s["front"] or "—"}')
        sw = ""
        if s.get("swon"):
            sw = "  翻页就绪" if s.get("sa") else "  翻页待抬手"
        zt = "  区✓" if s.get("zone") else "  无区"
        self.hand_item.setTitle_(
            f'手势：{s["hand"]}  d {dist}  抬 {s.get("lift", 0.0):.2f}  '
            f'pinch {s["pinch"]:.2f}{sw}{zt}'
        )
        if s["error"]:
            self.state_item.setTitle_(f'状态：错误 — {s["error"][:42]}')
        elif s["paused"]:
            self.state_item.setTitle_("状态：已暂停")
        elif s.get("calib"):
            self.state_item.setTitle_(f"状态：标定操作区中，剩 {s['calib']} 秒")
        elif gate == "ZONE":
            self.state_item.setTitle_("状态：手在操作区外，暂停注入")
        elif gate == "ABSENT":
            self.state_item.setTitle_("状态：手不在范围/无人，暂停注入")
        elif gate == "TWO-HANDS":
            self.state_item.setTitle_("状态：双手靠近，所有手势已暂停（分开或拿开一只手即恢复）")
        elif gate == "DEPTH-FAIL":
            # 相机故障 ≠ 人不在范围，别再把用户引到"是不是坐太远"上
            self.state_item.setTitle_(
                f'状态：深度相机不可用（{s.get("derror") or "worker 已退出"}）')
        elif gate == "COVER":
            self.state_item.setTitle_("状态：手贴近镜头遮挡，暂停注入")
        elif s["running"]:
            extra = "（前台是终端，已拦截）" if s["blocked"] else ""
            self.state_item.setTitle_(f"状态：运行中{extra}")
        else:
            self.state_item.setTitle_("状态：未运行")
        self.pause_item.setTitle_("恢复" if s["paused"] else "暂停")
        self.inject_item.setState_(1 if s["inject"] else 0)
        self.depth_item.setState_(1 if s.get("dg") else 0)
        self.swipe_gate_item.setState_(1 if s.get("sg") else 0)
        for want, it in self.hand_items:
            it.setState_(1 if self.engine.hand_want == want else 0)
        self.swap_item.setState_(1 if self.engine.hand_swap else 0)
        self.zone_clear_item.setEnabled_(bool(s.get("zone")))
        self.zone_cal_item.setTitle_(
            f"标定操作区（剩 {s['calib']} 秒）…" if s.get("calib")
            else "标定操作区（8 秒）…")

    def togglePause_(self, sender):
        if self.engine.paused:
            self.engine.resume()
        else:
            self.engine.pause()

    def setHand_(self, sender):
        want = ("any", "left", "right")[sender.tag()]
        self.engine.set_hand(want)
        for w, it in self.hand_items:
            it.setState_(1 if w == want else 0)

    def toggleHandSwap_(self, sender):
        on = 0 if sender.state() == 1 else 1
        self.engine.set_hand_swap(on == 1)
        sender.setState_(on)

    def toggleDepth_(self, sender):
        on = 0 if sender.state() == 1 else 1
        self.engine.set_depth(on == 1)
        sender.setState_(on)

    def toggleSwipeGate_(self, sender):
        on = 0 if sender.state() == 1 else 1
        self.engine.set_swipe_gate(on == 1)
        sender.setState_(on)

    def calibrateZone_(self, sender):
        self.engine.start_calibration(8.0)

    def clearZone_(self, sender):
        self.engine.clear_zone()

    def toggleInject_(self, sender):
        new = 0 if sender.state() == 1 else 1
        self.engine.set_params(inject=new == 1)
        sender.setState_(new)

    def restartEngine_(self, sender):
        # stop() 可能失败（引擎卡在摄像头 read 里）。失败就别再起：两个引擎线程
        # 抢同一个摄像头会直接卡死，比现在这个状态更难恢复。
        if not self.engine.stop():
            self.engine.note("重启取消：引擎线程没能在 3 秒内退出")
            self._set_state_line("引擎没停下，已取消重启（退出 App 再打开）")
            return
        if not self.engine.start():
            self._set_state_line("引擎已在运行，未重复启动")

    def quitApp_(self, sender):
        NSApplication.sharedApplication().terminate_(None)

    def applicationShouldTerminate_(self, app):
        stopped = self.engine.stop()
        # 不管停没停干净，先把按住的键松开。退出后系统一直"按着鼠标/空格"
        # 比程序不退出更难受，而且只能重启或手工点一下鼠标才能恢复。
        self.engine.release_input()
        if stopped:
            self.engine.shutdown()
        else:
            # 线程还活着时别从主线程去 release 摄像头（会撞上它正在用的句柄），
            # 至少把深度子进程收掉，别留孤儿占着 USB。
            self.engine.stop_depth()
        return 1  # NSTerminateNow

    def showGestureHelp_(self, sender):
        """按当前 swipe_by 生成说明 —— 以前要翻 README，而 README 写的是另一套手势。"""
        from AppKit import NSAlert
        try:
            text = self.engine.gesture_help()
        except Exception as exc:
            text = f"读不到当前配置：{exc}"
        alert = NSAlert.alloc().init()
        alert.setMessageText_("手势速查")
        alert.setInformativeText_(text)
        alert.addButtonWithTitle_("知道了")
        alert.runModal()

    # ---- 设置窗 ----
    def openSettings_(self, sender):
        if self.window is None:
            self.window = self._build_window()
        self.window.makeKeyAndOrderFront_(None)
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)

    def _build_window(self):
        height = 110 + ROW_H * len(SPECS)
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 430, height),
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable,
            NSBackingStoreBuffered,
            False,
        )
        win.setTitle_("GestureGallery 设置")
        win.setReleasedWhenClosed_(False)
        win.center()

        view = win.contentView()
        view.addSubview_(make_label("参数改动即时生效；阈值越小越容易触发。", NSMakeRect(20, height - 38, 390, 20), 11))

        # 取引擎当前实际生效的值（已经合并了文件与命令行），不是 argparse 的默认值
        defaults = dict(self.engine.gestures)

        y = height - 70
        for key, label, lo, hi, digits in SPECS:
            view.addSubview_(make_label(label, NSMakeRect(20, y + 4, 96, 20)))
            sl = NSSlider.alloc().initWithFrame_(NSMakeRect(118, y + 2, 210, 24))
            sl.setMinValue_(lo)
            sl.setMaxValue_(hi)
            sl.setDoubleValue_(float(defaults[key]))
            sl.setTarget_(self)
            sl.setAction_("sliderChanged:")
            sl.setContinuous_(False)
            view.addSubview_(sl)
            val = make_label(f"{defaults[key]:.{digits}f}", NSMakeRect(338, y + 4, 70, 20), 11)
            view.addSubview_(val)
            self.rows.append((key, sl, digits))
            self.value_labels[sl] = val
            y -= ROW_H

        apply_btn = NSButton.alloc().initWithFrame_(NSMakeRect(230, 18, 90, 28))
        apply_btn.setTitle_("应用")
        apply_btn.setBezelStyle_(1)
        apply_btn.setTarget_(self)
        apply_btn.setAction_("applySettings:")
        view.addSubview_(apply_btn)

        close_btn = NSButton.alloc().initWithFrame_(NSMakeRect(330, 18, 80, 28))
        close_btn.setTitle_("关闭")
        close_btn.setBezelStyle_(1)
        close_btn.setTarget_(self)
        close_btn.setAction_("closeSettings:")
        view.addSubview_(close_btn)
        return win

    def sliderChanged_(self, sender):
        for key, sl, digits in self.rows:
            if sl is sender:
                self.value_labels[sender].setStringValue_(f"{sender.doubleValue():.{digits}f}")
                break

    def applySettings_(self, sender):
        params = {}
        for key, sl, digits in self.rows:
            params[key] = round(sl.doubleValue(), digits)
        applied = self.engine.set_params(**params)
        # 写回 profiles.json：以前只 set_params 不落盘，调好的手感重启就没了。
        try:
            save_gestures(params)
        except Exception as exc:
            self._set_state_line(f"已生效，但写回文件失败：{exc}")
            return
        self._set_state_line(
            f"已应用 {len(applied)}/{len(params)} 项并保存" if len(applied) < len(params)
            else f"已应用并保存 {len(applied)} 项")

    def closeSettings_(self, sender):
        if self.window is not None:
            self.window.orderOut_(None)

    def _set_state_line(self, text):
        self.state_item.setTitle_(f"状态：{text}")


def make_logger():
    """打包后没有终端可看，统一写 ~/Library/Logs/GestureGallery.log。"""
    path = Path.home() / "Library" / "Logs" / "GestureGallery.log"

    def log(msg):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 1_000_000:
                # 以前是 write_text("") 直接清空：与引擎线程并发追加时会截掉
                # 刚写的行，而且现场证据当场消失。改成改名保留一份。
                try:
                    path.replace(path.with_suffix(".log.1"))
                except Exception:
                    pass
            with path.open("a") as f:
                f.write(time.strftime("%H:%M:%S ") + msg + "\n")
        except Exception:
            pass

    return log


def selftest():
    import cv2
    import mediapipe as mp
    from gesture_daemon import load_profiles

    hands = mp.solutions.hands.Hands(
        static_image_mode=True, max_num_hands=1, model_complexity=0
    )
    hands.close()
    prof = load_profiles()
    print(f"selftest ok: cv2={cv2.__version__} profiles={sorted(prof)}")
    return 0


def depth_probe():
    """像正式运行那样用 DepthGate 读深度，验证打包接线（不需要摄像头）。

    打包版 worker 是 onedir：dylib 落在 bundle 固定路径，macOS 签名校验一次即缓存，
    通常 0.5s 就出第一帧；仅**该路径下第一次**运行时可能要重做一次校验（会慢些）。
    这里最多等 25 秒兜底。
    """
    from depth_gate import DepthGate

    time.sleep(1.0)  # 让上一次的 USB 释放干净
    t0 = time.time()
    gate = DepthGate()
    if not gate.start():
        print("FAIL 深度子进程起不来：", gate.error)
        return 1
    ok_frames = 0
    first_t = None
    for _ in range(50):  # 最多 25s
        time.sleep(0.5)
        s = gate.snapshot()
        if s.get("ok"):
            ok_frames += 1
            if first_t is None:
                first_t = time.time() - t0
            print(f"ok +{time.time() - t0:.1f}s near={s.get('near_pct')}%", flush=True)
            if ok_frames >= 3:
                break
    gate.stop()
    if ok_frames:
        print(f"depth probe: OK（首帧 {first_t:.1f}s，onedir 热启动）")
        return 0
    print("depth probe: FAIL 无数据（设备被占用或未连接）")
    return 1


def capture_color(a):
    """采彩色帧落盘（相位 0 标定用），不启动引擎、不碰单实例锁。

    必须经 `open -a GestureGallery.app --args --capture-color ...` 运行：
    摄像头的 TCC 授权绑在 App 包身份上，从终端跑拿不到画面。
    `open` 会丢弃 stdout/stderr，所以进度同时写进输出目录的 capture.log。
    """
    import cv2

    out = Path(a.capture_color)
    out.mkdir(parents=True, exist_ok=True)
    log = open(out / "capture.log", "w", buffering=1)

    def say(msg):
        log.write(time.strftime("%H:%M:%S ") + msg + "\n")
        print(msg, flush=True)

    cap = cv2.VideoCapture(a.camera)
    if not cap.isOpened():
        say(f"FAIL 打不开摄像头 {a.camera}（权限？或被占用）")
        log.close()
        return 1
    # 必须和引擎运行时一致（640x480），否则标定出的内参对不上
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, a.width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, a.height)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    say(f"color opened camera={a.camera} {w}x{h} fps={fps:g}")

    meta = open(out / "capture.jsonl", "w", buffering=1)
    # 分段采集：终端里的提示脚本往控制文件写 "rec <段号>" / "pause" / "quit"，
    # 只在该段录帧。这样每个动作都是确认后才录，不会因为顾着听提示错过姿势。
    ctl = Path(a.control) if a.control else None
    if ctl is not None:
        ctl.write_text("pause\n")
    recording = ctl is None
    take = -1
    last_state = None
    t0 = time.time()
    n = 0
    try:
        while True:
            if ctl is not None:
                try:
                    fields = ctl.read_text().split()
                except Exception:
                    fields = []
                if fields:
                    cmd = fields[0]
                    if cmd == "quit":
                        say("收到 quit，结束采集")
                        break
                    if len(fields) > 1 and fields[1].lstrip("-").isdigit():
                        take = int(fields[1])
                    recording = cmd == "rec"
                    if (cmd, take) != last_state:
                        say(f"state={cmd} take={take}")
                        last_state = (cmd, take)
            ok, frame = cap.read()
            if not ok:
                say(f"FAIL 读帧失败（已读 {n} 帧）")
                break
            if not recording:
                continue
            ms = int(time.time() * 1000)
            fn = "color_%05d_%d.png" % (n, ms)
            cv2.imwrite(str(out / fn), frame)
            meta.write(json.dumps({
                "n": n, "file": fn, "ms": ms,
                "t_ms": int((time.time() - t0) * 1000),
                "w": w, "h": h, "take": take,
            }) + "\n")
            n += 1
            if a.seconds and time.time() - t0 >= a.seconds:
                break
            if a.max_seconds and time.time() - t0 >= a.max_seconds:
                say("到达 --max-seconds 上限，结束")
                break
    except KeyboardInterrupt:
        pass
    finally:
        meta.close()
        cap.release()
    say(f"captured {n} frames -> {out}")
    log.close()
    return 0


def main():
    import faulthandler
    faulthandler.enable()  # 原生崩溃（如 bus error）时把 Python 栈打到 stderr
    ap = argparse.ArgumentParser(description="GestureGallery 菜单栏 App")
    ap.add_argument("--dry", action="store_true", help="只识别不注入")
    ap.add_argument("--camera", type=int, default=0)
    ap.add_argument("--activate", default=None, help="启动时把指定 App 提到前台")
    ap.add_argument("--allow-terminal", action="store_true")
    ap.add_argument("--pan-gain", type=float, default=None)
    ap.add_argument("--depth-gate", action="store_true", help="用 Astra Pro 真深度做在场门控（默认已开）")
    ap.add_argument("--no-depth", action="store_true", help="不启用深度门控")
    ap.add_argument("--depth-present-min", type=float, default=None, help="工作区占比阈值(%%)，低于则判人不在场")
    ap.add_argument("--hand", choices=["any", "left", "right"], default=None, help="只用哪只手")
    ap.add_argument("--hand-swap", action="store_true", help="翻转左右标记（镜像反标时用）")
    ap.add_argument("--hand-min-m", type=float, default=None, help="手距下限（米）")
    ap.add_argument("--hand-max-m", type=float, default=None, help="手距上限（米）")
    ap.add_argument("--debug", action="store_true", help="显示调试窗口（会抢焦点）")
    ap.add_argument("--verbose", action="store_true", help="每 2 秒打印状态日志")
    ap.add_argument("--trace-hand", action="store_true", help="诊断：打印手部关键点比例")
    ap.add_argument("--depth-probe", action="store_true", help="只验证深度子进程可读，不开界面/摄像头")
    ap.add_argument("--selftest", action="store_true", help="只验证打包依赖，不开界面")
    ap.add_argument("--record-landmarks", default="", metavar="DIR",
                    help="补录：把关键点与事件录成 JSONL 到 DIR（配合 tools/record_gestures.py）")
    ap.add_argument("--record-labels", default="", metavar="FILE",
                    help="补录：姿势标签文件（tools/record_gestures.py 写它）")
    ap.add_argument("--capture-color", default="", metavar="DIR",
                    help="采彩色帧到 DIR 后退出（标定用；经 open -a 运行以继承摄像头权限）")
    ap.add_argument("--seconds", type=float, default=15.0, help="采彩色的持续秒数")
    ap.add_argument("--width", type=int, default=640, help="采集宽（须与引擎一致）")
    ap.add_argument("--height", type=int, default=480, help="采集高（须与引擎一致）")
    ap.add_argument("--control", default="",
                    help="控制文件路径：写入 'rec <段号>' 录帧、'pause' 停、'quit' 退出（分段采集）")
    ap.add_argument("--max-seconds", type=float, default=0.0,
                    help="总时长硬上限（秒，0=不限），防止忘了退出占着摄像头")
    a = ap.parse_args()

    if a.selftest:
        return selftest()
    if a.depth_probe:
        return depth_probe()
    if a.capture_color:
        return capture_color(a)

    ok, why = acquire_single_instance()
    if not ok:
        logger = make_logger()
        logger("已有实例在运行，退出：" + why)
        print("已有 GestureGallery 实例在运行：", why, flush=True)
        return 3

    argv = ["--camera", str(a.camera)]
    if not a.dry:
        argv.append("--inject")
    if a.activate:
        argv += ["--activate", a.activate]
    if a.allow_terminal:
        argv.append("--allow-terminal")
    if a.pan_gain is not None:
        argv += ["--pan-gain", str(a.pan_gain)]
    if not a.no_depth:  # 菜单栏版默认开深度门控，可在菜单里随时关
        argv.append("--depth-gate")
    if a.depth_present_min is not None:
        argv += ["--depth-present-min", str(a.depth_present_min)]
    if a.hand:
        argv += ["--hand", a.hand]
    if a.hand_swap:
        argv.append("--hand-swap")
    if a.hand_min_m is not None:
        argv += ["--hand-min-m", str(a.hand_min_m)]
    if a.hand_max_m is not None:
        argv += ["--hand-max-m", str(a.hand_max_m)]
    if a.debug:
        argv.append("--debug")
    if a.verbose:
        argv.append("--verbose")
    if a.trace_hand:
        argv.append("--trace-hand")
    if a.record_landmarks:
        argv += ["--record-landmarks", a.record_landmarks]
    if a.record_labels:
        argv += ["--record-labels", a.record_labels]
    args = build_parser().parse_args(argv)

    engine = Engine(args, log=make_logger())
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    controller = AppController.alloc().initWithEngine_(engine)
    app.setDelegate_(controller)
    controller.install()
    engine.start()
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
