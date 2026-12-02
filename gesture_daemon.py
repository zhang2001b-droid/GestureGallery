#!/usr/bin/env python3
"""摄像头手势 -> 当前最前台 App 的缩放 / 翻页。

默认只打印不注入；加 --inject 才真正发送按键或滚轮。
"""
import argparse
import fcntl
import math
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import cv2
import mediapipe as mp
from AppKit import (
    NSApplicationActivateAllWindows,
    NSApplicationActivateIgnoringOtherApps,
    NSWorkspace,
)

from actions import PanSession, frontmost_app, is_trusted, release_all, run_action
from depth_gate import (
    FAILED as DEPTH_FAILED,
    OFF as DEPTH_OFF,
    ON as DEPTH_ON,
    RETRY_DELAYS,
    DepthGate,
    retry_delay,
)
from config import (
    GESTURE_SPECS,
    clear_saved_zone,
    resolve_gestures,
    load_profiles,  # noqa: F401  对 menubar 的 selftest 保持 re-export
    load_profiles_checked,
    load_zone,
    profile_path,
    save_zone,
    validate_profiles,
    zone_text,
)

TERMINALS = {
    "com.apple.Terminal",
    "com.googlecode.iterm2",
    "com.microsoft.VSCode",
    "com.apple.dt.Xcode",
}

MP_HANDS = mp.solutions.hands
MP_FACE = mp.solutions.face_detection

# 手离开脸后，MediaPipe 的 ROI 追踪框会残留脸部，把脸强行拟合为手。
# 人脸框外扩这个比例作为屏蔽区，手中心落进去的帧直接丢弃。
FACE_GUARD_MARGIN = 0.15
FACE_GUARD_EVERY = 10      # 每 N 帧跑一次人脸检测（很轻，但没必要逐帧）

# 食指指尖到手腕 / 掌心尺寸。握拳 ≈0.8，捏合 ≈1.6，张开掌 ≈1.8。
# 用它而不是蜷指数来区分握拳和捏合：捏合时其余手指常是收着的，蜷指数会误判成拳。
FIST_IDX = 1.15

# 捏合距离的平滑系数。原始值逐帧在 0.06~0.38 间跳，直接比阈值会连发缩放。
PINCH_ALPHA = 0.35

# 缩放按"一次完整的开合周期"识别，而不是看某一帧的姿势：
#   zoom_in  = 捏住 → 拇指食指大幅张开（越过 --zoom-open）并保持
#   zoom_out = 捏住 → 小幅张开（不越过 --zoom-open）→ 再捏回去
# 大幅张开后把手指收回去是"收手"，不是缩小。旧实现把每次收回都当成缩小，
# 于是日志里 zoom_in / zoom_out 同秒连发。
CYCLE_IN_HOLD = 0.35    # 大幅张开持续这么久才放大一步
OUT_PEAK_DELTA = 0.10   # 小幅张开：比捏住时最低点至少再张开这么多（相对量）
OUT_PEAK_HOLD = 0.12    # 并且在这个幅度上停留这么久，挡掉保持时的抖动
OUT_MIN_DUR = 0.20      # 一整轮小幅开合的最短时长，挡掉抖动往返
OUT_LOW_HOLD = 0.10     # 捏回低区后要稳住这么久才缩小一步
# 捏住后，要连续这么久都不是捏合姿态才退出捏合。th/d37 在保持阶段会在阈值附近
# 抖（实测 0.55~0.60 来回跳），不设这个黏滞，刚进捏合下一帧就被判回握拳、清掉周期。
PINCH_EXIT_HOLD = 0.60
# 捏合"起手"去抖：单帧掠过（投影重叠）不能算捏住，要连续这么久才算。
# 以前一帧命中就直接进 pinching，左手竖食指时被投影骗到，缩放/翻页互相打架。
PINCH_ENTER_HOLD = 0.10

# 垂直运动闸：手明显上下动（抬离桌面、放到空中、放回来）时，MediaPipe 会把手指
# 糊成捏合或握拳，误触发放大/缩小和平移。腕部 y 速度超过这个值就暂停判定，
# 只让挥动翻页通过。单位：画高/秒；0.30 ≈ 每秒近 1/3 画面高度，抬手一般 0.3~0.6，
# 打字/捏着缩放时的轻微漂移 <0.15，不会误伤。
VERT_MOVE_SPEED = 0.30
FIST_STILL_HOLD = 0.20  # 握拳要在原位稳住这么久才允许起拖，避免抬手时就平移
# 单帧位移超过这么多算手还在动。原来 0.006（≈0.18/秒）太严：手在 0.75m 处
# 关键点抖动就有 0.008~0.02，稳住计时被反复清零，平移永远起不来（实测）。
PAN_STILL_STEP = 0.020
FIST_HOLD_GRACE = 0.25  # 拳形短暂丢失（误判成掌/空帧）这么久内不断拖
PAN_START_DIST = 0.03  # 稳住之后要移这么远才真正按下，避免轻微抖动起拖
# 曾经试过在这里加"起步速度上限"来挡抬手误起拖，结论是**不需要**：
# 竖直运动闸（VERT_MOVE_SPEED）在连续运动下已经挡得住，真实 MediaPipe 输出
# 是逐帧连续的；之前看到的误起拖是分步夹具（每 0.05s 跳一格、中间夹静止帧）
# 造出来的假象。加这道闸反而会让"起手快一点"的真实平移起不来。
# 回归用例见 tests/cases/raise_hand_fist.jsonl。

# 静态手势（2026-11-28 新增）：拇指朝上 = 全屏，V（食指中指分开）= 关闭窗口。
# 与现有动作不冲突：V 本来被 _finger_pose 当"含糊"拒绝（并拢才算 two），
# 拇指朝上现在会被误判成握拳去平移，所以要先判静态手势再判握拳。
# 触发沿用同类项目的共识：持握 ~0.5s + 手要稳，松开后要过一小段才能再来一次。
STATIC_EVENTS = {"thumb_up": "fullscreen", "victory": "close"}  # thumb_down 暂不分配
STATIC_HOLD = 0.50      # 同一姿势连续保持这么久才触发一次
STATIC_RELEASE = 1.00   # 姿势要"真的消失"这么久才算重新开始（防追踪抖动连发）
# 触发后的硬冷却：全屏/关闭都是"做一次就够"的动作，而且 close 会真的关窗口。
# 实测保持 V 的十几秒里，手型偶发丢失 >0.35s 又摆回来，close 连发了 5 次——
# 冷却放到 2.5 秒，保证一次"摆好"最多关一个窗口。
STATIC_COOLDOWN = 2.5
# 拇指回扣 = 视频全屏：拇指朝上之后把拇指扣回掌心。
# 难点：这个动作和"做完手势自然收手"在骨骼上几乎同形（thext 都是往下掉）。
# 唯一可靠的区分是**手腕稳不稳**：刻意扣拇指时手掌悬空不动，收手时整只手下落。
# 所以这里要求腕部相对"拇指朝上"那一刻的位移 < THUMB_TRIGGER_DRIFT。
# 第二层全屏用**手腕旋转**而不是"扣拇指"：扣拇指时 thext 只掉到 0.66~1.08，
# 和"自然收手"完全重叠（实测），而旋转时拇指始终伸着、只有方向变。
THUMB_HORIZ_AXIS = 0.75  # 拇指方向 `|dy|/|dx|` 掉到这个以下 = 转成水平
# 窗口放宽到 6 秒：实测用户会"先看到窗口全屏 → 愣一下 → 再转手腕"，
# 1.8 秒经常不够，表现就是"时灵时不灵"。真正防误触靠的是下面两条连续性
# 要求（拇指必须一直伸着、手腕不能平移），而不是时间窗。
THUMB_TRIGGER_WINDOW = 6.0
# 真机日志里旋转时 drift 达到过 0.148 —— 5% 画高太严，转手腕本来就会带一点位移。
# 放到 12%：仍然挡得住"整只手横着挪走"（那种通常 >20%）。
THUMB_TRIGGER_DRIFT = 0.12
# 旋转过程中拇指会被手掌挡掉一部分，外伸量瞬间塌到 0.6 左右（实测 d37 从 2.5
# 掉到 0.13），所以不能在"转到水平那一刻"同时要求外伸量还很高 —— 那会把动作
# 正好否掉。判据改成"刚才竖过 + 现在方向已经转平"，外伸量只做宽松下限。
THUMB_ROTATE_EXT_MIN = 0.85   # 旋转时的宽松下限（真机日志里旋转全程 e≥0.91）
THUMB_VERT_RECENT = 6.0       # "刚才竖着"的有效期
PAN_SUPPRESS_AFTER_THUMB = 2.0  # 竖拇指后这么久内不许起拖（转手途中会被读成拳）
STATIC_MAX_DRIFT = 0.05 # 保持期间掌心位移超过这个 = 手在动，不算"摆好了"
THUMB_UP_MIN_DY = 0.06  # 拇指尖比拇指根高/低这么多（归一化画高）才算竖起/朝下
                        # 实测竖拇指 |dy| 0.09~0.15，握拳 0.04~0.06
THUMB_UP_AXIS = 1.5     # 拇指要基本竖直：|dy| > |dx| * 这个系数（实测 2.2~4.9）
THUMB_EXT_MIN = 0.95    # 拇指外伸长度 / 掌心尺度：竖拇指 1.08~1.50，握拳 0.54~0.69
THUMB_DOWN_EXT_MIN = 0.62   # 朝下时拇指伸得没那么远（实测 0.66~1.08）
THUMB_DOWN_MIN_DY = 0.04    # 朝下的竖直位移比朝上小（实测 0.04~0.09）
CURL_EXT = 0.92         # 四指"蜷起"的 3D 伸展度上限（实测握拳 0.68~0.79）
VICTORY_GAP = 0.22      # 张开程度：V 中位 0.51（min 0.24），两指并拢 max 0.15

# 翻页（开掌挥动）：实测用户挥幅只有 0.05~0.06/0.3s（≈0.17/秒），旧阈值
# 「位移≥0.10 且速度≥0.5/秒」几乎永远够不着，日志里 sw 全是 0.03~0.06。
# 放宽到 0.06 且速度 0.20/秒，同时用最长 0.5s 的窗口累积位移；
# 慢速漂移（<0.2/秒）仍被速度门槛挡住，不会误翻页。
SWIPE_WIN = 0.50        # 取最近这么久的点算一次挥动的位移
# 2026-11-25 再调：实测成功的挥动只有 dy 0.065~0.099，失败的快挥更小（0.03 出头），
# 卡在 0.06 门槛上；降到 0.035 并用速度门槛挡慢速漂移（0.10/秒 < 0.15 不触发）。
# 2026-11-25 三调：实测用户"快挥"在画面里只有 0.03~0.04（手腕小幅甩动），
# 老是压在 0.035 门槛上；幅度降到 0.025，靠速度挡慢漂。速度判据要求样本跨度
# ≥0.12s，否则两帧噪声也能算出高速。
SWIPE_MIN_DIST = 0.018
SWIPE_MIN_SPEED = 0.12  # 且平均速度不低于这个（画高/秒）
# 静息时关键点抖动路径长、净位移小（往返不单调）；真挥动基本是一条直线。
# 用"净位移/路径长度"把抖手和挥动分开，才能把阈值压到用户实际挥幅。
SWIPE_MIN_STRAIGHT = 0.65
SWIPE_PALM_GAP = 0.25   # 挥动中短暂不是开掌（运动糊）容忍这么久，别清历史
SWIPE_COOLDOWN = 0.60   # 连续挥动的间隔（原 1.0 太快的一串挥会被吞）
SWIPE_FLAT_HOLD = 0.40  # 最近这么久内是平掌即算手型成立
# 竖手指手型（2026-11-25 用户改版，默认）：竖食指=上一页、竖食指+中指(V)=下一页，
# 与挥手方向无关。快速挥动时手指会被糊掉，所以"最近这么久内见过该手型"即算成立。
SWIPE_POSE_HOLD = 0.60
# "两指"要求食指和中指并拢（用户 2026-11-25 定稿）：V 形状太别扭。
# 用两指尖距 / 两指平均长度衡量，并拢约 0.1~0.35，张开成 V 约 0.6+。
SWIPE_TWO_GAP_MAX = 0.45
# 平掌朝下时 2D 投影会让指尖缩回、一半帧被判成握拳/捏合（实测交替出现），
# 有效期放宽到 0.4s 跨越这种抖动；触发时再看"当前帧是否捏合"。
SWIPE_SETTLE = 0.20     # 刚进入激活态先稳一下，避免"抬手"本身被当成挥动

# 翻页手型（2026-11-25 用户定稿）：平掌、四指并拢；向上挥=上一页、向下挥=下一页。
# 四指并拢 = 相邻指尖间距之和 / 四指平均长度。实测旧口径（除以掌心尺寸）抖动很大
# （同一只手 0.8~2.5 来回跳），换成按手指长度归一后约 0.35（并拢）~1.2（张开）。
SWIPE_TOGETHER_MAX = 0.85
# 快速挥动时 MediaPipe 会把手指糊成拳/捏合，开掌几乎判不出来（实测整段都是
# FIST/PINCH）。所以触发门放宽成"四指没明显张开"就算，不再要求每帧都是开掌：
# 实测真实并拢挥动 sp 在 0.55~1.10，明显张开的手在 1.2 以上。
SWIPE_SPREAD_HARD = 1.15
SWIPE_AXIS_RATIO = 1.0  # 竖直位移至少要大于横向，横向走位不翻页
# fingers 模式实测用户挥动带明显横向分量（dx≈dy），严格 1:1 会把食指挥手全挡掉；
# 手型本身已经是强限制，放宽到 0.6 仍能挡住纯横向走位。
SWIPE_AXIS_FINGERS = 0.6
# 向上挥必然把手带出操作区上边界；出区后继续收挥动轨迹这么久，
# 否则一出去就 reset，向上挥永远攒不够位移（实测只有向下能翻页）。
# 只放行翻页，其他动作出区仍严格抑制。
SWIPE_OOB_GRACE = 0.80

# orient 模式（2026-11-25 用户定稿）：手掌摊平且基本不动，四根手指一起前后屈伸。
# 往返至少 ORIENT_MIN_CYCLES 次后停住 = 一次完整动作、翻一页。
# 方向由**掌心法向的 z 分量**定，与挥动方向无关：
#   掌心朝向镜头（手背朝自己）→ nz ≈ +1 → 上一页
#   手背朝向镜头（掌心朝桌面）→ nz ≈ -1 → 下一页
# 注意：这里说的是"掌心的法线指向镜头"，不是"掌心朝天花板"。后者在相机看来是
# 侧对镜头的，nz 只在 0.1~0.2 徘徊，过不了门槛（2026-12-02 实测：这样理解时
# 上一页 2 次 / 下一页 62 次，差 31 倍）。
# 朝向用"掌心法向的 z 分量"（2026-11-26 实测：n_y 在两种姿势下都是 ≈-0.5，不可用）。
# 屈伸用"手指伸展度"（指尖到手腕 / 近节指骨到手腕，3D 骨骼、以手腕为原点），
# 手掌不动也能捕捉屈伸，且不受整只手平移影响。
ORIENT_UP_ON = 0.45     # 掌心法向 z 分量（朝镜头为正），超过这个才算掌心上/下
ORIENT_UP_HOLD = 0.80   # 屈伸时法向会抖，最近这么久内见过该朝向即算成立
ORIENT_FOUR_HOLD = 0.90  # 四指伸展状态的有效期（蜷起那半程要靠它撑住）
ORIENT_EXC = 0.12       # 伸展度相对参考值先摆出这么多才算"摆出去"（伸直≈1.6、蜷起≈1.0）
ORIENT_BACK = 0.05      # 摆回参考值 ±0.05 内算一次往返（一个来回）
ORIENT_FREEZE = 0.08    # 偏离超过这个就别再追参考点，否则参考跟着手跑
ORIENT_MIN_CYCLES = 2   # 至少往返这么多次 + 停住才翻页（用户定稿）
ORIENT_STILL_RANGE = 0.03   # 0.3s 内伸展度变化小于这个 = 手停住了
ORIENT_STOP = 0.30      # 停稳这么久才结算
ORIENT_ABANDON = 2.50   # 次数不够又停了这么久：这次不算（自然挥动两次间隔可超 1.2s）
ORIENT_STALE = 4.00     # 手长时间丢失后作废：实测挥动中整只手会消失 3~4s
ORIENT_TIMEOUT = 2.5    # 单次摆出去这么久没回来就作废
ORIENT_COOLDOWN = 0.70  # 两次完整动作之间的间隔
ORIENT_WAG_RANGE = 0.15 # 0.4s 内其余三指伸展度变化超过这个 = 正在做四指屈伸
ORIENT_WAG_WIN = 0.40


def dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


class Controller:
    def __init__(
        self,
        profile,
        open_at=0.50,
        out_peak_delta=OUT_PEAK_DELTA,
        zoom_gap=0.35,
        pan_smooth=0.12,
        pan_deadzone=0.0025,
        static_hold=STATIC_HOLD,
        victory_gap=VICTORY_GAP,
    ):
        self.profile = profile
        self.static_hold = static_hold
        self.victory_gap = victory_gap
        self.open_at = open_at
        # 缩小的判据是"相对捏住时最低点再张开多少"，不是绝对比值：
        # 实测用户小幅捏合只张到 0.18~0.28，绝对阈值几乎够不着（见 OUT_PEAK_DELTA）。
        self.out_peak_delta = out_peak_delta
        self.zoom_gap = zoom_gap
        self.pan_alpha = pan_smooth
        self.pan_deadzone = pan_deadzone
        self.pinching = False
        self.pinch_lost = None
        self.last_zoom = 0.0
        self.hist = deque()
        self.wy_hist = deque()
        self.last_swipe = 0.0
        self.sw_diag = None
        self.swipe_last_ok = 0.0   # 最近一次满足手型+激活+非捏合的帧
        self.swipe_ready = 0.0     # 早于这个时刻不放行翻页（激活后的稳定期）
        self.sw_spread = None      # 四指间距/掌心尺寸，调试用
        self.flat_until = 0.0      # 平掌有效截止时刻（palm 模式）
        # fingers 模式：竖食指=上一页、竖食指+中指=下一页（与挥动方向无关）。
        # 快挥时手型会糊，用"最近见过"的有效期跨越抖动。
        self.one_until = 0.0
        self.two_until = 0.0
        self.one_t = 0.0           # 最近一次真看到"竖食指"的时刻（决定优先级）
        self.two_t = 0.0           # 最近一次真看到"竖食指+中指"的时刻
        self.sw_pose = None
        self.sw_gap = None         # 食指/中指并拢度（调试用）
        # orient 模式：四指伸直 + 掌心朝向 + 前后往返
        self.four_until = 0.0
        self.orient_state = 0      # +1 掌心朝镜头 / -1 手背朝镜头 / 0 未定
        self.orient_until = 0.0
        self.palm_up = None        # 掌心朝向（法向 z 分量，已乘 hand_bias）
        self.finger_ext = None     # 四指平均伸展度（orient 的挥动信号）
        self.depth_s = None        # 平滑后的伸展度
        self.depth_ref = None      # 伸展度参考点
        self.depth_armed = False
        self.depth_dir = 1
        self.depth_max = 0.0
        self.depth_t0 = 0.0
        self.depth_orient = 0
        self.orient_votes = deque()  # 本次动作内"手掌张开"帧的掌心朝向（多数票定方向）
        self.orient_vote_dbg = (0, 0)  # 最近一次投票计数 (掌上, 掌下)，只供日志
        self.depth_cycles = 0      # 本次动作已完成的往返次数
        self.depth_tail_ok = True  # 回程尾巴没归零前不许重新起算（否则一次往返被计成两次）
        self.depth_still_since = None
        self.ext_hist = deque()    # (t, 伸展度) 最近 0.3s，用来判停
        self.orient_dev = None     # 相对参考点的伸展度偏差（调试用）
        self.orient_still = False  # 当前是否判定手停住（调试用）
        self.pu_hist = deque()     # 掌心朝向的 0.6s 窗口（取中位数滤掉单帧镜像翻转）
        self.fe_peak = 0.0         # 近期四指伸展度峰值（缓降），用于挑可信帧
        self.thumb_side = 0.0      # 2D 拇指侧（仅 TRACE 诊断，不参与判向）
        self.hand_bias = 1         # 锚定用的手：+1 右手 / -1 左手（Engine 按设置覆盖）
        self.hand_auto = False     # 自动模式：靠左右手标签多数票决定 hand_bias
        self.hand_hist = deque()   # (t, ±1) 最近 1.2s 的左右手标签
        self.palm_sign = 0         # 最近一次确定的掌心朝向（+1 上 / -1 下）
        self.palm_flip_t = None    # 最近一次翻掌时刻
        self.ext4_hist = deque()   # (t, 四指伸展度) 最近 0.4s，判断"四指是否在同步屈伸"
        self.wagging = False
        self.orient_clear_reason = ""  # 最近一次清空动作的原因（排障用）
        self.orient_last_t = 0.0       # orient 上次真正算过一帧的时刻
        # 空间激活层：手要比桌面/躯干基准更近才允许翻页，由 Engine 每帧写入
        self.swipe_active = True
        self.fist_seen = 0.0
        self.fist_start = None
        self.pan_still_since = 0.0
        self.pan_anchor = None
        self.pan_last = None
        self.pan_smooth = None
        self.pan_started = False
        self.pan_armed = False
        self.last_pan = 0.0
        self.static_pose = None    # 当前静态手势（thumb_up/thumb_down/victory）
        self.static_since = None   # 它是从什么时候开始保持的
        self.static_anchor = None  # 保持期间用于判"手有没有乱动"的掌心位置
        self.static_fired = False  # 本次保持已经触发过
        self.static_absent_since = None  # 姿势消失的时刻（判断"真的松开了"）
        # 拇指回扣（视频全屏）的状态
        self.thumb_up_t = None        # 最近一次"拇指朝上"的时刻
        self.thumb_anchor = None      # 那一刻的腕部位置（判断手腕稳不稳）
        self.thumb_fired_t = -1e9     # 最近一次回扣触发的时刻（冷却；初值不能用 0）
        self.static_action_t = -1e9   # 最近一次静态动作触发的时刻（用来压掉平移）
        self.thumb_armed = True       # 重新伸出拇指后才允许下一次
        self.rot_diag = "-"           # 旋转触发的诊断串（日志用）
        self.static_hold_until = 0.0  # 这个时刻前不允许下一次（松开后的静默期）
        self.curled = 0
        self.idx = 0.0
        self.pinch_s = None
        self.pinch_since = None
        self.pinch3 = None
        self._clear_cycle()

    def _clear_cycle(self):
        """丢掉当前开合周期的记录（退出捏合、换手势时调用）。"""
        self.exc_t0 = None
        self.exc_low = None
        self.exc_peak = 0.0
        self.exc_peak_since = None
        self.exc_peak_last = None
        self.exc_fired = False
        self.low_since = None
        self.hi_since = None

    def set_profile(self, profile):
        self.profile = profile

    def reset(self, reason="user"):
        events = []
        or_keep = None
        if (reason in ("gone", "zone", "scale", "face")
                and self.profile.get("swipe_by") == "orient"
                and (self.depth_cycles > 0 or self.depth_armed)):
            # 四指屈伸时 MediaPipe 经常整只手消失半秒以上；手一丢就清，
            # 刚攒的往返全作废（实测 nc 到 2 后立刻被 reset）。短暂丢失先留着。
            or_keep = (self.depth_armed, self.depth_dir, self.depth_max,
                       self.depth_t0, self.depth_orient, self.depth_cycles,
                       self.depth_ref, self.depth_s, self.depth_still_since,
                       self.depth_tail_ok, self.orient_state, self.orient_until)
        if self.pan_started:
            events.append(("pan_end",))
        self.pinching = False
        self.hist.clear()
        self.swipe_last_ok = 0.0
        self.flat_until = 0.0
        self.one_until = 0.0
        self.two_until = 0.0
        self.one_t = 0.0
        self.two_t = 0.0
        self.sw_gap = None
        self.four_until = 0.0
        self.orient_state = 0
        self.orient_until = 0.0
        self.palm_up = None
        self.palm_n = None
        self.finger_ext = None
        self.depth_s = None
        self.depth_ref = None
        self.depth_armed = False
        self.depth_cycles = 0
        self.depth_tail_ok = True
        self.depth_still_since = None
        self.orient_clear_reason = f"reset:{reason}"
        if or_keep is None:
            self.orient_votes.clear()
        self.ext_hist.clear()
        self.depth_max = 0.0
        self.orient_dev = None
        self.orient_still = False
        self.palm_sign = 0
        self.palm_flip_t = None
        self.ext4_hist.clear()
        self.wagging = False
        self.wy_hist.clear()
        self.fist_start = None
        self.fist_seen = 0.0
        self.pinch_lost = None
        self.pan_still_since = 0.0
        self.pan_anchor = None
        self.pan_last = None
        self.pan_smooth = None
        self.pan_started = False
        self.pan_armed = False
        self.pinch_s = None
        self.pinch_since = None
        self.pinch3 = None
        if or_keep is not None:
            (self.depth_armed, self.depth_dir, self.depth_max, self.depth_t0,
             self.depth_orient, self.depth_cycles, self.depth_ref, self.depth_s,
             self.depth_still_since, self.depth_tail_ok,
             self.orient_state, self.orient_until) = or_keep
            self.orient_clear_reason = f"reset:{reason}-keep"
        self._clear_cycle()
        return events

    def update(self, lm, t, allow_pan=True, wl=None, hl=None):
        events = []
        sw_mode = self.profile.get("swipe_by", "fingers")
        pts = [(1.0 - p.x, p.y) for p in lm]  # 镜像，手向右移时 x 增大
        scale = dist(pts[0], pts[9]) or 1e-6
        # 3D 骨骼距离（米）：与朝向无关，用来判手指"伸没伸/并没并拢"。
        # 2D 投影在手指朝镜头时会把手掌压扁，伸展度整个失真（左手实测）。
        w3 = (lambda a, b: math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2
                                    + (a.z - b.z) ** 2)) if wl is not None else None
        raw_pinch = dist(pts[4], pts[8]) / scale
        if self.pinch_s is None:
            self.pinch_s = raw_pinch
        else:
            self.pinch_s += (raw_pinch - self.pinch_s) * PINCH_ALPHA
        pinch_ratio = self.pinch_s
        palm = self._open_palm(pts)
        # 翻页手型：平掌且四指并拢（张开的手指不翻页，避免随手一挥就翻）
        spread = self._finger_spread(pts, scale)
        self.sw_spread = spread
        flat = palm and spread <= SWIPE_TOGETHER_MAX
        if flat:
            self.flat_until = t + SWIPE_FLAT_HOLD
        # 2026-11-25 用户改版：用"竖几根手指"区分上/下页，不再看挥动方向
        if w3 is not None:
            self.sw_gap = (w3(wl[8], wl[12])
                           / (((w3(wl[0], wl[8]) + w3(wl[0], wl[12])) / 2) or 1e-9))
        else:
            self.sw_gap = (dist(pts[8], pts[12])
                           / (((dist(pts[0], pts[8]) + dist(pts[0], pts[12])) / 2)
                              or 1e-6))
        pose = self._finger_pose(pts, self.sw_gap, wl)
        self.sw_pose = pose
        if pose == "one":
            self.one_until = t + SWIPE_POSE_HOLD
            self.one_t = t
        elif pose == "two":
            self.two_until = t + SWIPE_POSE_HOLD
            self.two_t = t
        # orient 模式的手型：四指伸展度当挥动信号；掌心朝向用 3D 法向判（左手翻符号）。
        exts = self._finger_exts(pts, wl)
        self.finger_ext = sum(exts) / 4.0
        self.fe_peak = max(self.finger_ext, self.fe_peak - 0.02)
        if all(e >= 1.15 for e in exts):
            self.four_until = t + ORIENT_FOUR_HOLD
        # 四指屈伸 vs 捏合：捏合时基本只有食指在动，其余三指保持；四指屈伸时
        # 中指/无名指/小指会同步大幅变化。用它把两者区分开（真捏合不许被压掉）。
        self.ext4_hist.append((t, exts))
        while self.ext4_hist and t - self.ext4_hist[0][0] > ORIENT_WAG_WIN:
            self.ext4_hist.popleft()
        if len(self.ext4_hist) >= 3:
            self.wagging = any(
                (max(e[j] for _, e in self.ext4_hist)
                 - min(e[j] for _, e in self.ext4_hist)) >= ORIENT_WAG_RANGE
                for j in (1, 2, 3)
            )
        else:
            self.wagging = False
        # 正在屈伸时法向估计会失真（实测 o 掉到 0），别让朝向有效期过期：
        # 沿用起手时的朝向，直到这次动作结束。
        if self.wagging and self.orient_state != 0:
            self.orient_until = max(self.orient_until, t + ORIENT_UP_HOLD)
        self.palm_up = None
        self.palm_n = None
        # 四指蜷起时 3D 骨架的法向估计会整体失真甚至翻符号（掌心其实没动）。
        # 因此只在手掌张开时采信朝向，蜷指阶段沿用张开时确定的值。
        open_hand = self._curled(pts) <= 1
        # 自动模式下按标签多数票认手（标签会偶尔乱跳，取 1.2s 内的稳定多数）
        if self.hand_auto and hl in ("Left", "Right"):
            self.hand_hist.append((t, -1 if hl == "Left" else 1))
            while self.hand_hist and t - self.hand_hist[0][0] > 1.2:
                self.hand_hist.popleft()
            if len(self.hand_hist) >= 15:
                s = sum(v for _, v in self.hand_hist)
                if abs(s) / len(self.hand_hist) > 0.6:
                    self.hand_bias = 1 if s > 0 else -1
        if wl is not None:
            pu = self._palm_facing(wl)
            self.palm_n = self._palm_normal(wl)
            # 左手是右手的镜像，法向符号相反；hand_bias 把它掰回"掌心朝镜头 = 正"。
            if pu is not None:
                pu *= self.hand_bias
            # 2D 拇指侧只留作诊断（实测它与法向互为镜像，锚定不出新信息，已停用）。
            v1x, v1y = pts[17][0] - pts[5][0], pts[17][1] - pts[5][1]
            v2x, v2y = pts[4][0] - pts[5][0], pts[4][1] - pts[5][1]
            self.thumb_side = (v1x * v2y - v1y * v2x) / (scale * scale)
            if open_hand and pu is not None:
                self.pu_hist.append((t, pu))
                while self.pu_hist and t - self.pu_hist[0][0] > 0.6:
                    self.pu_hist.popleft()
                if len(self.pu_hist) >= 10:
                    vals = sorted(v for _, v in self.pu_hist)
                    pu = vals[len(vals) // 2]
            self.palm_up = pu
            # 方向不再只看起手那一帧：骨架法向会零星翻符号（实测约两成），
            # 起手帧恰好翻过去就整次动作反向。改成攒张开帧的朝向，结算时投多数票。
            if open_hand and pu is not None:
                self.orient_votes.append((t, pu))
                while self.orient_votes and t - self.orient_votes[0][0] > 6.0:
                    self.orient_votes.popleft()
            if t > self.orient_until:
                self.orient_state = 0
            if pu is not None and open_hand:
                if pu >= ORIENT_UP_ON:
                    self.orient_state = 1
                    self.orient_until = t + ORIENT_UP_HOLD
                elif pu <= -ORIENT_UP_ON:
                    self.orient_state = -1
                    self.orient_until = t + ORIENT_UP_HOLD
                # 记录翻掌时刻：翻掌途中拇指会扫过食指，2D 捏合比骤降（实测误触缩放）。
                sign = 1 if pu >= ORIENT_UP_ON else (-1 if pu <= -ORIENT_UP_ON else 0)
                if sign and self.palm_sign and sign != self.palm_sign:
                    self.palm_flip_t = t
                if sign:
                    self.palm_sign = sign

        # 垂直运动闸：跟踪腕部 y 的短时变化，判断手是否在明显上下移动。
        self.wy_hist.append((t, pts[0][1]))
        while self.wy_hist and t - self.wy_hist[0][0] > 0.25:
            self.wy_hist.popleft()
        moving_vert = False
        if len(self.wy_hist) >= 3:
            ty0, wy0 = self.wy_hist[0]
            span = t - ty0
            if span >= 0.12:
                moving_vert = abs(pts[0][1] - wy0) / span >= VERT_MOVE_SPEED

        curled = self._curled(pts)
        self.curled = curled
        # 食指伸直程度：指尖到手腕 / 掌心尺寸。捏合时朝前伸，握拳时缩回掌根
        self.idx = dist(pts[8], pts[0]) / scale
        # 捏合辨识（实测补强）：本机捏合时 idx 只有 0.9 上下，和握拳重叠，
        # 单看 idx 会把捏合误判成拳。真正的差别在拇指：
        #   捏合=拇指尖离食指中节(7)和手腕都远；握拳=拇指压在食指上，两者都缩得很近。
        self.d37 = dist(pts[3], pts[7]) / scale
        self.thb = dist(pts[4], pts[0]) / scale
        # d37 是干净的分水岭：实测握拳 0.11~0.13，捏合 0.35~0.45。
        # th 在捏合保持时会掉到 0.63，旧阈值 0.72 会把保持中的捏合打回握拳、
        # 进而清掉开合周期（导致开手后既不放大也不缩小）。故 th 下限降到 0.60。
        thumb_open = self.d37 >= 0.32
        # 静态手势（全屏 / 关闭）：先认，因为它会和"握拳""两指并拢"的判据重叠。
        # 放在 idx/d37/sw_gap 都算完之后，判据只读这些现成比值。
        pose = self._static_pose(pts, wl)
        if pose != self.static_pose:
            if pose is None:
                self.static_absent_since = t
            elif self.static_pose is None:
                # 只有"从没有 → 有"且确实离开够久，才算新的一次。
                # 注意必须判断上一个姿势是 None：姿势之间切换（victory↔two）
                # 不算重新开始，否则那个陈旧的 absent_since 会让它立刻重新上膛
                # —— 实测保持 V 时 close 因此每 2.5 秒连发一次。
                if (self.static_absent_since is None
                        or t - self.static_absent_since >= STATIC_RELEASE):
                    self.static_fired = False
            self.static_pose = pose
            self.static_since = t if pose else None
            self.static_anchor = pts[9] if pose else None
        elif pose is not None:
            # 保持期间乱动就不算"摆好了"：重新计时 —— 但**不能**重置 static_fired。
            # 手在 3 秒保持里必然漂移超过 5% 画高，一重置就会在冷却结束后再发一次，
            # 表现为"一直举着 V，窗口一个接一个被关掉"（实测 5 次）。
            if (self.static_anchor is not None
                    and dist(pts[9], self.static_anchor) > STATIC_MAX_DRIFT):
                self.static_since = t
                self.static_anchor = pts[9]
        # 握拳形状：四指 3D 伸展度都低 + 拇指不外伸。
        # 不再用 idx < 1.15：真机语料里拳头 idx 是 1.23~1.37（0/61 通过），
        # 于是"握拳平移"整条链路失效，拳头反而被当成捏合触发 zoom_out。
        th_ext_now = dist(pts[4], pts[2]) / (scale or 1e-6)
        # 静态动作后 1 秒内不算握拳：做完全屏/关闭再收手，手型就是拳头，
        # 会顺手把画面拖走（实测：拇指扣回后整只手放下 → pan_begin）。
        # 竖拇指之后的 2 秒内也不能算握拳：转手腕时拇指会被挡住，手型正好是拳，
        # 这时起拖就会把页面滚走（实测 17:57:47 真的 INJECT pan 了）。
        fist_shape = (curled >= 3 and all(e < CURL_EXT for e in exts)
                      and th_ext_now < THUMB_EXT_MIN
                      and t - self.static_action_t > 1.0
                      and (self.thumb_up_t is None
                           or t - self.thumb_up_t > PAN_SUPPRESS_AFTER_THUMB))
        pinch_pose = (pinch_ratio < 0.30 and not fist_shape
                      and (self.idx >= FIST_IDX
                           or (thumb_open and self.thb >= 0.60)))
        # 2D 捏合判定的假阳性主要来自投影：拇指和食指在画面里重叠，3D 里其实分开。
        # 用 3D 指尖距离否决（真捏合指尖是贴着的，比例 <0.4；指点手势通常 >0.55）。
        # 2026-11-25 左手实测：竖食指时频繁被判成 PINCH，翻页全被 `not pinch_pose` 挡掉。
        if pinch_pose and w3 is not None:
            pinch3 = w3(wl[4], wl[8]) / (w3(wl[0], wl[9]) or 1e-9)
            self.pinch3 = pinch3
            if pinch3 > 0.60:
                pinch_pose = False
        # 翻页手型压倒捏合（2026-11-25 左手实测）：竖食指时拇指尖本来就贴着食指
        # （p3 0.09~0.31），2D 捏合比也一直 <0.30，于是捏合判定在 idx 跨 1.15 时
        # 来回翻，翻页刷得满屏 zoom_in/zoom_out。竖食指/两指并拢期间一律不打缩放。
        # 翻页手势优先，压掉捏合：
        # - fingers 模式：竖食指/两指并拢与"拇指贴食指"的 2D 形状相同，不压就刷缩放。
        # - orient 模式（2026-11-25 实测）：四指一起蜷起时拇指扫过食指，2D 捏合比
        #   跌到 0.08~0.24，捏合锁存后连发 zoom_in/zoom_out。只在"其余三指正跟着
        #   同步屈伸"或"刚翻过掌"时压掉；真捏合（其余三指不动）照常可用。
        pose_gate = (
            sw_mode == "fingers" and (t <= self.one_until or t <= self.two_until)
        ) or (
            sw_mode == "orient"
            and (self.wagging
                 or (self.palm_flip_t is not None and t - self.palm_flip_t < 0.5))
        )
        if pose_gate:
            pinch_pose = False
            if self.pinching:
                self.pinching = False
                self.pinch_since = None
                self._clear_cycle()
        if not pinch_pose:
            self.pinch_since = None
        # 握拳手型（只看形状，不看是否在动）。
        # 已经起拖后放宽：拖动途中拇指会自然松开（d37 变大、d48 变小）看起来像捏合，
        # 若仍用 pinch_pose 排除，拖动会被一秒内打断（实测 pan 只出一次就没了）。
        # 静态手势期间不算握拳：拇指朝上/朝下、V 都是"四指蜷起"的形状，
        # 不压掉就会一边翻页/全屏一边把画面拖走。
        if self.static_pose is not None:
            pinch_pose = False
            fistish = False
        elif self.pan_started:
            fistish = fist_shape
        else:
            fistish = (fist_shape and not pinch_pose
                       and not (self.pinching and thumb_open))
        # 竖手指手型绝不能当握拳：指点手势天然是"三指蜷 + 食指伸"，
        # 手指朝镜头一缩 idx 就低于 1.15，会被当成拳起拖（实测只出 pan、
        # 翻页轨迹被 pan_begin 清空，表现为"食指怎么挥都没反应"）。
        if t <= self.one_until or t <= self.two_until:
            fistish = False
        # 垂直运动时不算握拳：抬手途中手指常被糊成拳，会误起平移。
        fist = fistish and not moving_vert

        # 捏合黏滞：一旦捏住，判定抖动时不立刻退出，要连续 PINCH_EXIT_HOLD 秒
        # 都不是捏合姿态才放手；否则"捏住→张开"的张开那一两帧会被判成握拳，
        # 周期被清掉，后续既不放也不缩（实测大区域标定后集中出现）。
        if self.pinching and not pinch_pose and not palm:
            if self.pinch_lost is None:
                self.pinch_lost = t
            if t - self.pinch_lost < PINCH_EXIT_HOLD:
                fist = False
        else:
            self.pinch_lost = None
        # ---- 拇指朝上 + 手腕旋转 = 视频全屏 ----
        # 顺序：先"拇指朝上"（thext 大、方向竖直）→ 手腕整体转成水平
        # （thext 仍大，但 |dy|/|dx| 掉到 0.75 以下）；旋转期间手掌不能平移。
        th_axis = abs(pts[4][1] - pts[2][1]) / (abs(pts[4][0] - pts[2][0]) + 1e-6)
        if (th_ext_now >= THUMB_EXT_MIN and th_axis >= THUMB_UP_AXIS
                and all(e < CURL_EXT for e in exts)):
            self.thumb_up_t = t
            self.thumb_anchor = pts[9]
            self.thumb_armed = True
        # 诊断：把"离触发还差什么"记下来，--trace-hand 时能直接看到原因
        if self.thumb_up_t is not None and th_ext_now >= THUMB_ROTATE_EXT_MIN:
            self.rot_diag = (
                f"ax={th_axis:.2f}/{THUMB_HORIZ_AXIS:.2f} "
                f"e={th_ext_now:.2f} "
                f"drift={dist(pts[9], self.thumb_anchor):.3f}/{THUMB_TRIGGER_DRIFT:.2f} "
                f"age={t - self.thumb_up_t:.1f}/{THUMB_TRIGGER_WINDOW:.0f} "
                f"arm={int(self.thumb_armed)} "
                f"cd={t - self.thumb_fired_t:.1f}")
        if (self.thumb_armed and self.thumb_up_t is not None
                and t - self.thumb_up_t <= THUMB_TRIGGER_WINDOW
                and th_ext_now >= THUMB_ROTATE_EXT_MIN  # 没缩回掌心（宽松）
                and th_axis <= THUMB_HORIZ_AXIS      # 但方向已经转平
                and all(e < CURL_EXT for e in exts)
                and self.thumb_anchor is not None
                and dist(pts[9], self.thumb_anchor) <= THUMB_TRIGGER_DRIFT
                and t - self.thumb_fired_t >= STATIC_COOLDOWN
                and not self.pan_started):
            events.append("video_fullscreen")
            self.thumb_fired_t = t
            self.static_action_t = t
            self.thumb_armed = False

        # 静态手势到点了就发一次；松开（姿势消失）后要过静默期才能再来一次。
        if (self.static_pose is not None and not self.static_fired
                and self.static_since is not None
                and t - self.static_since >= self.static_hold
                and t >= self.static_hold_until
                and not self.pan_started):
            action = STATIC_EVENTS.get(self.static_pose)
            if action:
                events.append(action)
                self.static_hold_until = t + STATIC_COOLDOWN
                self.static_action_t = t
            self.static_fired = True

        if fist and self.fist_start is None:
            self.fist_start = t
            self.fist_seen = t
            self.pan_still_since = t
            self.pan_anchor = pts[9]
            self.pan_last = pts[9]
            self.pan_smooth = pts[9]
            self.pan_started = False
            self.pan_armed = False
            self.pinching = False
            self._clear_cycle()
            # 注意：这里不要清 hist。平掌朝下时 2D 投影会每隔几帧被判成握拳，
            # 一清就把正在累积的挥动轨迹截断（实测巨幅挥动只剩 0.02~0.03 位移）。
        elif fist or (self.pan_started and fistish):
            # 已起拖后即使手在上下移动（moving_vert）也保持，否则拖到一半会被判"不是拳"而中断
            self.fist_seen = t
        elif self.fist_start is not None and t - self.fist_seen > FIST_HOLD_GRACE:
            if self.pan_started:
                events.append(("pan_end",))
                self.pan_started = False
                self.pan_armed = False
                self.last_pan = t
                self.hist.clear()  # 拖动那一段别算成挥动
            self.fist_start = None
            self.pan_anchor = None
            self.pan_last = None

        fist_hold = self.fist_start is not None and t - self.fist_seen <= FIST_HOLD_GRACE

        if fist_hold:
            if (fist or (self.pan_started and fistish)) and self.pan_last is not None:
                raw = pts[9]
                # 先低通平滑，再用平滑后的位置判"稳不稳/移了多远"：
                # 用原始关键点判会被逐帧抖动骗到，手明明没动也可能起拖。
                if self.pan_smooth is None:
                    self.pan_smooth = raw
                else:
                    sx = self.pan_smooth[0] + (raw[0] - self.pan_smooth[0]) * self.pan_alpha
                    sy = self.pan_smooth[1] + (raw[1] - self.pan_smooth[1]) * self.pan_alpha
                    self.pan_smooth = (sx, sy)
                sm = self.pan_smooth
                # 起拖规则：先在原位稳住 FIST_STILL_HOLD，再移动 >=0.03 才按下。
                # 还没稳住时若手在动（抬起来、找位置），锚点跟着走并重新计时——
                # 否则抬手途中手指糊成拳就会直接开始拖动。
                if not self.pan_started:
                    step = dist(sm, self.pan_last)
                    if not self.pan_armed:
                        if step > PAN_STILL_STEP:
                            # 手还在动（抬起、找位置）：锚点跟到当前位置并重新计时
                            self.pan_still_since = t
                            self.pan_anchor = sm
                        elif t - self.pan_still_since >= FIST_STILL_HOLD:
                            # 原位稳住够久：锁存锚点，之后移开即成拖
                            self.pan_armed = True
                            self.pan_anchor = sm
                    if (
                        allow_pan
                        and self.pan_armed
                        and t - self.last_pan >= 0.5
                        and dist(sm, self.pan_anchor) >= PAN_START_DIST
                    ):
                        self.pan_started = True
                        # 起拖那一段位移不能算进翻页轨迹
                        self.hist.clear()
                        events.append(("pan_begin",))
                dx = self.pan_smooth[0] - self.pan_last[0]
                dy = self.pan_smooth[1] - self.pan_last[1]
                self.pan_last = self.pan_smooth
                if self.pan_started:
                    # 跳变（关键点飘了）直接丢弃，避免画面猛跳；死区滤掉逐帧抖动
                    if (
                        math.hypot(dx, dy) <= 0.03
                        and (abs(dx) >= self.pan_deadzone or abs(dy) >= self.pan_deadzone)
                    ):
                        events.append(("pan_move", dx, dy))
        elif moving_vert:
            # 手在明显上下移动（抬起/放下）时不判捏合起手：运动模糊会把手指糊成捏合。
            # 但已经开始捏合/正在开合时不要清周期——腕部轻微上下抖动会把缩小节奏打断。
            pass
        else:
            if not self.pinching:
                # 捏合判定见 pinch_pose：idx 大（伸直）或拇指张开（d37/th 大）都算，
                # 把手收成拳不会误进；捏合时其余手指收着也无妨。
                if pinch_pose:
                    if self.pinch_since is None:
                        self.pinch_since = t
                    if t - self.pinch_since >= PINCH_ENTER_HOLD:
                        self.pinching = True
                        self._clear_cycle()
                        # 同握拳分支：投影抖动会短暂判成捏合，不能借机清掉挥动轨迹
                else:
                    self.pinch_since = None
            else:
                # 一次开合周期：捏住 → 小幅张开 → 再捏回 = 缩小一步。
                # 用"相对捏住时最低点的张开量"判定，而不是绝对比值：
                # 用户的小幅捏合只张到 0.18~0.28，绝对阈值（旧 0.30）几乎够不着，
                # 缩小就表现为"没反应"。
                self.exc_low = (pinch_ratio if self.exc_low is None
                                else min(self.exc_low, pinch_ratio))
                out_peak_th = self.exc_low + self.out_peak_delta
                if pinch_ratio < out_peak_th:
                    if self.low_since is None:
                        self.low_since = t
                    # 捏稳后结算：离开过（exc_t0）且峰值达相对阈值，再捏回稳住 = 缩小。
                    # 同一轮里已经因长按张开放过 zoom_in 的（exc_fired）不再结算缩小，
                    # 避免"pinch→张→捏回"一次动作连发 zoom_in+zoom_out（早期踩过的坑）。
                    if (
                        self.exc_t0 is not None
                        and t - self.low_since >= OUT_LOW_HOLD
                    ):
                        if (
                            not self.exc_fired
                            and self.exc_peak >= out_peak_th
                            and self.exc_peak_since is not None
                            and self.exc_peak_last - self.exc_peak_since >= OUT_PEAK_HOLD
                            and t - self.exc_t0 >= OUT_MIN_DUR
                            and t - self.last_zoom >= self.zoom_gap
                        ):
                            events.append("zoom_out")
                            self.last_zoom = t
                        low = self.exc_low
                        self._clear_cycle()
                        self.exc_low = low   # 保值：下一帧别重新按当前(偏高)比例初始化
                        self.low_since = t
                else:
                    self.low_since = None
                    if self.exc_t0 is None:
                        self.exc_t0 = t
                        self.exc_peak = pinch_ratio
                    elif pinch_ratio > self.exc_peak:
                        self.exc_peak = pinch_ratio
                    if pinch_ratio >= out_peak_th:
                        if self.exc_peak_since is None:
                            self.exc_peak_since = t
                        self.exc_peak_last = t
                    # 放大：大幅张开并保持
                    if pinch_ratio >= self.open_at:
                        if self.hi_since is None:
                            self.hi_since = t
                        if (
                            not self.exc_fired
                            and t - self.hi_since >= CYCLE_IN_HOLD
                            and t - self.last_zoom >= self.zoom_gap
                        ):
                            events.append("zoom_in")
                            self.exc_fired = True
                            self.last_zoom = t
                    else:
                        self.hi_since = None
                # 只有"手指真的张开"才退出捏合；幅度大不算退出——
                # 把拇指食指张到 0.9 仍是捏合，否则放大后立刻失去缩小的上膛资格。
                if palm and pinch_ratio > 0.60:
                    self.pinching = False
                    self._clear_cycle()

        # 只在配置了翻页动作的 App 里识别挥动：映射都是 none 时整段跳过，白降误判
        swipe_on = any(
            (self.profile.get(k) or {}).get("type", "none") != "none"
            for k in ("next", "prev")
        )
        # 轨迹持续记录（只要在激活态），触发时才要求"平掌并拢"。
        # 之前要求每帧都是平掌才记历史：挥动中手型会频繁被误判成拳/捏合，
        # 历史被反复清空，位移永远攒不够（2026-11-25 实测"有的能激发有的不能"）。
        # 默认按"竖了几根手指"（fingers），旧平掌方向版留作备用
        # （profiles.json 里写 "swipe_by": "palm"），orient 是按掌心朝向翻页。
        mode = sw_mode
        if swipe_on and self.swipe_active:
            self.swipe_last_ok = t
            self.hist.append((t, pts[9][0], pts[9][1]))
            while self.hist and t - self.hist[0][0] > SWIPE_WIN:
                self.hist.popleft()
            recent = [p for p in self.hist if t - p[0] <= SWIPE_WIN]
            # 不再用 fist_hold 压制：平掌投影抖成握拳时它几乎常亮，翻页永远出不来。
            # 只有真的已在拖动（pan_started）才让位给平移；当前帧是捏合才让位给缩放。
            # 手型：最近 0.4s 判过平掌，或当前帧四指没明显张开（快速挥动时
            # 开掌判不出来，但 sp 通常仍在 1.2 以下）。
            # 手型门：fingers = 竖手指；palm = 平掌方向；orient = 掌心朝向 + 前后往返
            # （orient 的翻页由 _orient_round_trip 判，不走这里的平面轨迹）。
            if mode == "palm":
                pose_ok = t <= self.flat_until or spread <= SWIPE_SPREAD_HARD
            else:
                pose_ok = t <= self.one_until or t <= self.two_until
            if (mode != "orient"
                    and pose_ok and not pinch_pose and not self.pan_started
                    and t - self.last_swipe > SWIPE_COOLDOWN
                    and t >= self.swipe_ready and len(recent) >= 3):
                t0, x0, y0 = recent[0]
                dt = t - t0
                dx = pts[9][0] - x0
                dy = pts[9][1] - y0
                self.sw_diag = (round(dx, 3), round(dy, 3), round(dt, 2),
                                round(spread, 2))
                if dt >= 0.12:
                    dom = max(abs(dx), abs(dy))
                    # 速度取最近 0.25s：用整段 0.5s 会把挥动前的静止时间平均进去，
                    # 快速小幅挥（0.04/0.17s）会被稀释到 0.08/s 而漏判（实测）。
                    quick = [p for p in recent if t - p[0] <= 0.25]
                    if quick and t - quick[0][0] >= 0.12:
                        qt, qx, qy = quick[0]
                        qdt = t - qt
                        qdx = pts[9][0] - qx
                        qdy = pts[9][1] - qy
                        qdom = max(abs(qdx), abs(qdy))
                        # 沿 quick 采样点累计路径，判断是不是直线挥动
                        path = 0.0
                        for pa, pb in zip(quick, quick[1:]):
                            path += math.hypot(pb[1] - pa[1], pb[2] - pa[2])
                        straight = (math.hypot(qdx, qdy) / path) if path > 1e-6 else 0.0
                    else:
                        qdx, qdy, qdom, qdt = dx, dy, dom, dt
                        straight = 0.0
                    # 幅度也用最近 0.25s：整段位移会被"先漂后挥"的反向漂移抵消
                    # （实测下漂 0.035 再上挥 0.05，整段只剩 0.015，永远够不着阈值）。
                    if (qdom >= SWIPE_MIN_DIST
                            and qdom / qdt >= SWIPE_MIN_SPEED
                            and straight >= SWIPE_MIN_STRAIGHT):
                        # 方向只看挥动（2026-11-25 用户定稿）：向上挥=上一页、向下挥=下一页。
                        # 判断方向和轴优先用最近 0.25s：整段位移会被挥动前的缓慢漂移
                        # 带偏（实测向上快挥被前面的下漂抵消成 dy>0，直接判反）。
                        # 竖直位移必须压过横向，横向走位不算翻页。
                        axis = SWIPE_AXIS_RATIO if mode == "palm" else SWIPE_AXIS_FINGERS
                        if abs(qdy) >= abs(qdx) * axis:
                            if mode == "palm":
                                nxt = qdy > 0
                                if self.profile.get("swipe_orient_invert"):
                                    nxt = not nxt
                                action = "next" if nxt else "prev"
                            else:
                                # fingers 模式不看方向，是上页还是下页由手型定。
                                # 两种手型取"最近真正看到的那一种"：上/下页方向相反，
                                # 一次误判就翻错，比速度慢更难受。
                                action = ("next" if self.two_t > self.one_t
                                          else "prev")
                            self.sw_diag = (round(dx, 3), round(dy, 3), round(dt, 2),
                                            round(spread, 2),
                                            "N!" if action == "next" else "P!")
                            events.append(action)
                            self.last_swipe = t
                            self.hist.clear()
                        else:
                            self.sw_diag = (round(dx, 3), round(dy, 3), round(dt, 2),
                                            round(spread, 2), "Hx")
        else:
            # 未激活（手没抬起/离开了）不攒轨迹，免得抬手动作本身被当成挥动
            self.hist.clear()

        if mode == "orient":
            self._orient_repeat(events, t, spread, swipe_on)

        if fist_hold:
            state = "FIST"
        elif self.pinching:
            state = "PINCH"
        elif palm:
            state = "PALM"
        else:
            state = "-"
        return events, pinch_ratio, state

    def _static_pose(self, pts, wl=None):
        """认"摆好不动"的静态手势：thumb_up / thumb_down / victory / None。

        判据全部用**3D 手指伸展度**和拇指的外伸长度，不用 2D 的 idx：
        2026-11-29 用真机语料（3882 帧）实测，竖大拇指时手掌转为侧向，
        2D 的 idx 被投影放大到 1.48~2.03（阈值 1.15 通过 0/180 帧），
        而 3D 伸展度四指稳定在 0.53~0.82 —— 这才是"蜷起来了"的可靠信号。
        """
        exts = self._finger_exts(pts, wl)
        scale = dist(pts[0], pts[9]) or 1e-6
        # 拇指外伸程度 = 拇指尖到拇指根 / 掌心尺度。实测：竖拇指 1.08~1.50，
        # 握拳 0.54~0.69，捏合 0.45~0.58 —— 三者分得很开。
        th_ext = dist(pts[4], pts[2]) / scale
        curled4 = all(e < CURL_EXT for e in exts)
        # ---- 拇指朝上 / 朝下：四指全蜷 + 拇指明显伸出 + 基本竖直 ----
        if curled4:
            dx = pts[4][0] - pts[2][0]
            dy = pts[4][1] - pts[2][1]
            # 朝上/朝下的"拇指向外伸多远"标准不同（朝下时拇指被手掌挡掉一截），
            # 所以阈值放在各自分支里，不能共用一个外层门槛。
            if abs(dy) >= abs(dx) * THUMB_UP_AXIS:
                if dy <= -THUMB_UP_MIN_DY and th_ext >= THUMB_EXT_MIN:
                    return "thumb_up"
                if dy >= THUMB_DOWN_MIN_DY and th_ext >= THUMB_DOWN_EXT_MIN:
                    return "thumb_down"
        # ---- V：食指和中指伸直并张开，无名指、小指收着，拇指随意 ----
        # 实测 gap：V 中位 0.51（最小 0.24），两指并拢中位 0.13（最大 0.15），
        # 所以分界线可以压到 0.22 —— 原值 0.55 让 V 只有 26/181 帧能过。
        if (exts[0] >= 1.15 and exts[1] >= 1.15
                and exts[2] < 1.10 and exts[3] < 1.10
                and self.sw_gap is not None and self.sw_gap >= self.victory_gap):
            return "victory"
        return None

    @staticmethod
    def _open_palm(pts):
        n = 0
        for tip, pip in ((8, 6), (12, 10), (16, 14), (20, 18)):
            if dist(pts[tip], pts[0]) > dist(pts[pip], pts[0]) * 1.15:
                n += 1
        return n >= 3

    @staticmethod
    def _finger_spread(pts, scale):
        """相邻指尖间距之和 / 四指平均长度：并拢≈0.3~0.5，张开≈0.9~1.3。
        不用掌心尺寸做分母：手在画面里远近/朝向变化时它抖得更厉害（实测）。"""
        gaps = (dist(pts[8], pts[12]) + dist(pts[12], pts[16])
                + dist(pts[16], pts[20]))
        flen = (dist(pts[0], pts[8]) + dist(pts[0], pts[12])
                + dist(pts[0], pts[16]) + dist(pts[0], pts[20])) / 4.0
        return gaps / (flen or 1e-6)

    @staticmethod
    def _finger_pose(pts, gap=None, wl=None):
        """竖食指 = "one"，食指+中指并拢 = "two"，其余或含糊返回 None。
        伸展度 = 指尖到手腕 / 近节指骨到手腕。
        有 3D 骨骼时优先用 3D：2D 投影在手指朝镜头时会把手掌压扁，伸展度失真。
        中指设"含糊带"（伸展度 1.10~1.20 之间不判）：一根手指微动就可能跨过阈值，
        没有死区的话上下页会来回抖，而这两个动作方向相反，误判代价最大。
        "two" 还要求两指并拢（gap≤SWIPE_TWO_GAP_MAX）：张开的 V 手势不算。"""
        if wl is not None:
            def _d(a, b):
                return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2
                                 + (a.z - b.z) ** 2)
            w = wl[0]

            def ext(tip, pip):
                return _d(wl[tip], w) / (_d(wl[pip], w) or 1e-9)
        else:
            w = pts[0]

            def ext(tip, pip):
                return dist(pts[tip], w) / (dist(pts[pip], w) or 1e-6)

        if ext(8, 6) < 1.15:
            return None                      # 食指都没竖起来
        if ext(16, 14) >= 1.10:
            return None                      # 无名指也竖着，不是这套手势
        mid = ext(12, 10)
        if mid >= 1.20:
            if gap is None:
                if wl is not None:
                    gap = (_d(wl[8], wl[12])
                           / (((_d(w, wl[8]) + _d(w, wl[12])) / 2) or 1e-9))
                else:
                    gap = (dist(pts[8], pts[12])
                           / (((dist(w, pts[8]) + dist(w, pts[12])) / 2) or 1e-6))
            return "two" if gap <= SWIPE_TWO_GAP_MAX else None
        if mid <= 1.10:
            return "one"
        return None

    def _orient_repeat(self, events, t, spread, swipe_on):
        """掌心朝镜头 / 手背朝镜头 + 手掌基本不动、四指一起屈伸：往返至少 2 次、停住 = 翻一页。
        信号 = 四指平均伸展度（相对手腕），手掌不动也能捕捉屈伸。"""
        if not swipe_on or not self.swipe_active:
            self._orient_clear_motion(("sw" if not swipe_on else "lift"), t)
            return
        # 注意：不要要求"四指都伸直"才算数——实测用户自然的屈伸幅度到不了
        # ext 1.15（fe 只在 0.6~1.1 之间），一旦四指不伸直就整段作废，永远凑不满两次。
        # 掌心朝向不能要求每帧都成立：实测挥动时法向经常回落到阈值内（o=0），
        # 那样刚攒的往返每次都被清空。方向改为结算时对本次动作的张开帧投多数票。
        in_motion = self.depth_armed or self.depth_cycles > 0
        if self.finger_ext is None or (self.orient_state == 0 and self._orient_vote() == 0
                                       and not in_motion):
            # 手型/朝向不成立：本次动作作废，参考点慢慢跟手
            self._orient_clear_motion(("fe0" if self.finger_ext is None else "o0"), t)
            if self.finger_ext is not None and self.depth_ref is not None:
                self.depth_ref += (self.finger_ext - self.depth_ref) * 0.02
            return
        # 手丢了超过作废时限：状态作废。手只是短暂丢失时靠 reset("gone") 保住了往返次数。
        if ((self.depth_cycles > 0 or self.depth_armed) and self.orient_last_t
                and t - self.orient_last_t > ORIENT_STALE):
            self._orient_clear_motion("stale", t)
            self.orient_last_t = t
            return
        self.orient_last_t = t
        if self.pinching or self.pan_started or t < self.swipe_ready:
            return
        s = self.finger_ext
        if self.depth_s is None:
            self.depth_s = s
        else:
            self.depth_s += (s - self.depth_s) * 0.35
        s = self.depth_s
        self.ext_hist.append((t, s))
        while self.ext_hist and t - self.ext_hist[0][0] > 0.30:
            self.ext_hist.popleft()
        if self.depth_ref is None:
            self.depth_ref = s
            return
        dev = s - self.depth_ref
        self.orient_dev = dev
        still = (len(self.ext_hist) >= 3
                 and max(v for _, v in self.ext_hist)
                 - min(v for _, v in self.ext_hist) <= ORIENT_STILL_RANGE)
        self.orient_still = still
        if not self.depth_armed:
            if abs(dev) < ORIENT_FREEZE and self.depth_cycles == 0:
                # 只在贴近参考点时追参考，否则手指一动参考就跟着跑，攒不出偏差。
                # 动作进行中（已计过往返）一律冻结参考：实测第一下之后再深屈
                # （fe 1.55→0.57），参考已被拖到 0.68，第二下只剩 0.11 的偏差，
                # 够不到起算门槛，永远凑不满两次。
                self.depth_ref += (s - self.depth_ref) * 0.05
            if abs(dev) < ORIENT_FREEZE:
                self.depth_tail_ok = True
            if still:
                if self.depth_still_since is None:
                    self.depth_still_since = t
                self._orient_settle(events, t, spread)
            else:
                self.depth_still_since = None
            if (abs(dev) >= ORIENT_EXC and self.depth_tail_ok
                    and (self.orient_state != 0 or self._orient_vote() != 0)):
                # 朝向拿不准就不开始：方向错了翻错页，代价比漏判大
                self.depth_armed = True
                self.depth_dir = 1 if dev > 0 else -1
                self.depth_max = abs(dev)
                self.depth_t0 = t
                # 方向不在这里定：结算时对本次动作的张开帧投多数票（见 _orient_vote）。
                self.depth_still_since = None
            return
        self.depth_max = max(self.depth_max, abs(dev))
        if t - self.depth_t0 > ORIENT_TIMEOUT:
            self.depth_armed = False
            self.depth_ref = s
            return
        # 摆回参考值附近 = 完成一个来回。死区按本次摆幅的 40% 算：
        # 实测手指收回不到起点（1.67→0.89，相对参考仍差 0.22），固定 0.05 永远计不上。
        back_tol = max(ORIENT_BACK, self.depth_max * 0.4)
        if dev * self.depth_dir <= back_tol and t - self.depth_t0 >= 0.20:
            self.depth_armed = False
            # 参考点不能挪到"刚回到死区"的位置：那样剩下半程会被当成反向摆出，
            # 一次往返就凑成两次（实测 wag(1) 直接翻页）。保持原参考，交给慢跟踪漂移。
            self.depth_tail_ok = False
            self.depth_cycles += 1
            self.depth_still_since = t
            return
        # 停在摆出的那一端（没有摆回参考值）也算这次往返结束：用户经常停在对侧，
        # 例如起始时手指伸着，挥两下后停在蜷起的位置——旧的"必须回到参考点"会漏计。
        if still:
            if self.depth_still_since is None:
                self.depth_still_since = t
            self._orient_settle(events, t, spread)
        else:
            self.depth_still_since = None

    def _orient_vote(self):
        """本次动作里手掌张开帧的掌心朝向多数票：+1 上 / -1 下 / 0 拿不准。"""
        # 手掌侧对镜头（法向≈水平）时 pu≈0，既不算朝上也不算朝下：弃权。
        vals = [v for _, v in self.orient_votes if abs(v) >= 0.20]
        up = sum(1 for v in vals if v > 0)
        self.orient_vote_dbg = (up, len(vals) - up)
        if len(vals) < 6:
            return 0
        s = sum(1 if v > 0 else -1 for v in vals)
        return 0 if s == 0 else (1 if s > 0 else -1)

    def _orient_settle(self, events, t, spread):
        """手停稳：往返次数够就结算翻页；不够就等一会儿作废。"""
        still_for = t - (self.depth_still_since or t)
        # 停在摆出去的那一端时，这次未回程的摆出也算一次（用户常停在对侧）
        eff = self.depth_cycles + (
            1 if self.depth_armed and self.depth_max >= ORIENT_EXC else 0)
        if eff >= ORIENT_MIN_CYCLES:
            if still_for >= ORIENT_STOP and t - self.last_swipe >= ORIENT_COOLDOWN:
                d = self._orient_vote()
                if d == 0:
                    return
                action = "prev" if d > 0 else "next"
                if self.profile.get("swipe_orient_invert"):
                    action = "next" if action == "prev" else "prev"
                self.last_swipe = t
                self.sw_diag = (eff, round(self.depth_max, 2),
                                round(still_for, 2), round(spread, 2),
                                "N!" if action == "next" else "P!")
                events.append(action)
                self._orient_clear_motion("done", t)
        elif eff > 0 and still_for >= ORIENT_ABANDON:
            self._orient_clear_motion("abandon", t)

    def orient_seal(self):
        """手离开画面/操作区时的收尾：往返次数已经够，就当作"停止"结算。
        实测用户挥两下就把手放下，来不及等 0.3s 停稳判定。"""
        if self.profile.get("swipe_by") != "orient":
            return None
        if self.depth_cycles < ORIENT_MIN_CYCLES:
            return None
        d = self._orient_vote()
        if d == 0:
            return None
        action = "prev" if d > 0 else "next"
        if self.profile.get("swipe_orient_invert"):
            action = "next" if action == "prev" else "prev"
        self.sw_diag = (self.depth_cycles, round(self.depth_max, 2), -1.0, -1.0,
                        "N!" if action == "next" else "P!")
        self._orient_clear_motion("seal")
        return action

    def _orient_clear_motion(self, reason="?", t=0.0):
        self.orient_clear_reason = f"{reason}@{t:.2f}"
        self.depth_armed = False
        self.depth_cycles = 0
        self.depth_tail_ok = True
        self.depth_still_since = None
        self.depth_orient = 0
        if reason in ("done", "abandon", "stale", "sw", "lift", "seal"):
            self.orient_votes.clear()
        self.orient_dev = None
        self.orient_still = False

    @staticmethod
    def _finger_exts(pts, wl=None):
        """四指伸展度（指尖到手腕 / 近节指骨到手腕）。伸直≈1.6，蜷起≈1.0。
        以手腕为原点，与镜头方位、整只手平移无关；3D 骨骼优先。"""
        if wl is not None:
            w = wl[0]

            def _d(a, b):
                return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2
                                 + (a.z - b.z) ** 2)

            def ext(tip, pip):
                return _d(wl[tip], w) / (_d(wl[pip], w) or 1e-9)
        else:
            def ext(tip, pip):
                return dist(pts[tip], pts[0]) / (dist(pts[pip], pts[0]) or 1e-6)
        return [ext(tip, pip) for tip, pip in
                ((8, 6), (12, 10), (16, 14), (20, 18))]

    @staticmethod
    def _four_fingers(pts, wl=None):
        """四指全伸直（拇指随意）：orient 模式的手型门。3D 优先，躲开透视压缩。"""
        return all(e >= 1.15 for e in Controller._finger_exts(pts, wl))

    @staticmethod
    def _palm_normal(wl):
        """单位掌心法向（叉积：腕->食指根 × 腕->小指根），异常返回 None。"""
        ax, ay, az = wl[5].x - wl[0].x, wl[5].y - wl[0].y, wl[5].z - wl[0].z
        bx, by, bz = wl[17].x - wl[0].x, wl[17].y - wl[0].y, wl[17].z - wl[0].z
        nx = ay * bz - az * by
        ny = az * bx - ax * bz
        nz = ax * by - ay * bx
        n = math.sqrt(nx * nx + ny * ny + nz * nz)
        if n < 1e-9:
            return None
        return (nx / n, ny / n, nz / n)

    @staticmethod
    def _palm_facing(wl):
        """掌心法向的 z 分量（右手约定）：≈+1 掌心朝向镜头，≈-1 手背朝向镜头。
        2026-11-26 实测：n_y 在两种姿势下都是 ≈-0.5，完全分不开；n_z 才是干净的判别量。

        2026-12-02 补测（这是"上一页难触发"的根因）：把"掌心朝上"理解成"掌心朝
        天花板"时，手掌在相机看来是**侧对**镜头的，nz 中位只有 +0.15（范围
        0.02~0.97），经常过不了 0.45；而"掌心朝下"天然就是手背正对镜头，
        nz 中位 -0.74（全部 ≤ -0.46）。两者不是对称的姿势。
        正确做法是**把掌心转向镜头**（像要按手印），此时 nz 接近 +1，与朝下对称。
        立起手掌（侧对镜头）时 nz≈0，不作为方向依据。"""
        nv = Controller._palm_normal(wl)
        return None if nv is None else nv[2]

    @staticmethod
    def _curled(pts):
        """蜷起的手指数（指尖比近节指骨更靠近手腕）。"""
        n = 0
        for tip, pip in ((8, 6), (12, 10), (16, 14), (20, 18)):
            if dist(pts[tip], pts[0]) < dist(pts[pip], pts[0]) * 1.02:
                n += 1
        return n


# 配置文件的路径 / 加载 / 校验 / 写回都在 config.py（可脱离 cv2/mediapipe 单测）。


_LOCK_FH = None


def acquire_single_instance():
    """用 flock 保证只有一个实例；返回 (成功, 说明)。锁随进程退出自动释放。"""
    global _LOCK_FH
    try:
        d = Path.home() / "Library" / "Application Support" / "GestureGallery"
        d.mkdir(parents=True, exist_ok=True)
        fh = open(d / "app.lock", "w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        _LOCK_FH = fh
        return True, ""
    except Exception as exc:
        return False, str(exc)


APP_ALIASES = {
    "preview": "com.apple.Preview",
    "预览": "com.apple.Preview",
    "photoshop": "com.adobe.Photoshop",
    "ps": "com.adobe.Photoshop",
    "cad": "com.glodonyuntu.cadreadermac",
    "cad快速看图": "com.glodonyuntu.cadreadermac",
}


def resolve_target(target):
    return APP_ALIASES.get(target.strip().lower(), target)


def is_front(bid, target):
    bundle, name = frontmost_app()
    return bundle == bid or (bool(target) and name == target)


def wait_front(bid, target, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if is_front(bid, target):
            return True
        time.sleep(0.1)
    return is_front(bid, target)


def activate_app(target):
    """把 App 提到前台；返回是否成功（以真实前台为准，不信 API 返回值）。"""
    bid = resolve_target(target)
    ws = NSWorkspace.sharedWorkspace()
    app = next((a for a in ws.runningApplications() if (a.bundleIdentifier() or "") == bid), None)
    if app is not None:
        app.activateWithOptions_(
            NSApplicationActivateIgnoringOtherApps | NSApplicationActivateAllWindows
        )
        if wait_front(bid, target, 1.5):
            return True

    script = (
        f'tell application id "{bid}" to activate'
        if "." in bid
        else f'tell application "{target}" to activate'
    )
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
        if r.returncode == 0 and wait_front(bid, target, 3.0):
            return True
    except Exception:
        pass

    cmd = ["open", "-b", bid] if "." in bid else ["open", "-a", target]
    try:
        if subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0:
            if wait_front(bid, target, 3.0):
                return True
    except Exception:
        pass
    return False


SWIPE_HELP = {
    "palm": "捏合开/合 = 缩放；平掌四指并拢、指尖朝上挥 = 上一页，指尖朝下挥 = 下一页；"
            "握拳移动 = 平移。",
    "fingers": "捏合开/合 = 缩放；竖食指挥 = 上一页，竖食指+中指并拢挥 = 下一页；"
               "握拳移动 = 平移。",
    "orient": "捏合开/合 = 缩放；掌心转向镜头（手背朝自己）、四指前后屈伸往返两次再停住 = 上一页，"
              "手背转向镜头（掌心朝桌面）同样做 = 下一页；握拳移动 = 平移。",
}


STATIC_HELP = ("静态手势：拇指朝上 = 全屏，V（食指中指分开）= 关闭窗口；"
               "各需保持约半秒、手要稳，松开后才算下一次。")


def static_help(profile):
    """只列出这个 App 真的配了的静态手势，没配就别提示。"""
    bits = []
    if ((profile or {}).get("fullscreen") or {}).get("type", "none") != "none":
        bits.append("拇指朝上 = 全屏")
    if ((profile or {}).get("close") or {}).get("type", "none") != "none":
        bits.append("V（食指中指分开）= 关闭窗口")
    if not bits:
        return ""
    return "静态手势：" + "，".join(bits) + "；各需保持约半秒、手要稳，松开后才算下一次。"


def swipe_help(profile):
    """当前这套翻页模式怎么比划 —— 启动日志和菜单「手势速查」共用一份文案。"""
    mode = (profile or {}).get("swipe_by", "fingers")
    return SWIPE_HELP.get(mode, SWIPE_HELP["fingers"])


def load_and_log(log, keep=None):
    """读 + 校验配置，问题逐条打日志。

    坏段落级降级：某一段写错只让那一段退化成 none，不让整个引擎起不来
    （旧行为是一个错字抛异常 -> 引擎线程退出，只能去菜单点重启）。
    keep 给热加载用：读不出来时返回它，保持旧配置继续跑。
    """
    try:
        prof, problems = load_profiles_checked()
    except Exception as exc:
        log(f"配置读取失败（{'沿用旧配置' if keep is not None else '用内置兜底'}）：{exc}")
        return keep if keep is not None else validate_profiles({})[0]
    for p in problems[:3]:
        log(f"配置问题：{p}")
    if len(problems) > 3:
        log(f"配置问题：另有 {len(problems) - 3} 处（共 {len(problems)} 处），"
            "改好 profiles.json 会自动热加载")
    return prof


def resolve(prof, bundle, name):
    if bundle in prof.get("apps", {}):
        return prof["apps"][bundle]
    for label, bid in prof.get("by_name", {}).items():
        if label and label in (name or ""):
            return prof["apps"].get(bid, prof["default"])
    return prof["default"]


def palm_scale(landmark):
    return dist((landmark[0].x, landmark[0].y), (landmark[9].x, landmark[9].y))


def _in_zone(lm, zone):
    x, y = lm[9].x, lm[9].y
    return zone["x0"] <= x <= zone["x1"] and zone["y0"] <= y <= zone["y1"]


def _expanded_zone(zone, margin=0.02):
    """滞回：已经在操作时把边界外扩一点，避免手贴着边界来回抖。"""
    return {
        "x0": max(0.0, zone["x0"] - margin),
        "y0": max(0.0, zone["y0"] - margin),
        "x1": min(1.0, zone["x1"] + margin),
        "y1": min(1.0, zone["y1"] + margin),
    }


def big_hands(lms, min_scale):
    """按"掌心够大"筛出真正在画面里的手（远处的路人手不算）。

    用于"双手同框就静默"：只数够大的手，避免背景里被误检的小手把功能关掉。
    """
    out = []
    for hl in lms or []:
        s = palm_scale(hl.landmark)
        if s >= min_scale:
            out.append((hl, s))
    return out


def hands_together(hands, max_ratio=2.5):
    """两只手是不是"凑在一起"（会互相干扰）。

    用**掌心尺寸归一化**距离，而不是画面像素：手离镜头越近，同样的实际间距
    在画面里越大；除以掌心尺寸后，"相距几个手掌宽"才是尺度无关的量。
    实测 0.6m 处掌宽约 0.12（归一化），两只手相距 15cm ≈ 1.25 个掌宽；
    一手扶桌面、一手操作时通常 >4 个掌宽。

    hands: [(hand_landmarks, palm_scale), ...]
    """
    if not hands or len(hands) < 2:
        return False
    best = None
    for i in range(len(hands)):
        for j in range(i + 1, len(hands)):
            a, sa = hands[i]
            b, sb = hands[j]
            d = dist((a.landmark[9].x, a.landmark[9].y),
                     (b.landmark[9].x, b.landmark[9].y))
            ratio = d / (max(sa, sb) or 1e-6)
            best = ratio if best is None else min(best, ratio)
    return best is not None and best <= max_ratio


def pick_hand(result, min_scale, want="any", swap=False, zone=None, hint=None):
    """按左右手筛选出一只手；太小说明太远，返回 None。

    want: any / left / right（按 MediaPipe 标注；swap=True 时翻正，应对镜像反标）。
    zone: 操作区；设了就优先取区域内的手，全在区外则返回 outside=True。
    hint: 上一帧选中手的掌心位置。多只手都在区内时按"离 hint 最近"锁定同一只，
          避免休息的手一进区就把正在操作的手顶掉（按最大选会这样）。
    返回 (landmark|None, palm_scale, 原始label, 是否在区域外, world_landmark|None)。
    world_landmark 是 MediaPipe 的 3D 手部骨骼（米、以手掌中心为原点），
    手指伸展/并拢判定用它才不受"手指朝镜头"的投影欺骗。
    """
    lms = result.multi_hand_landmarks
    if not lms:
        return None, 0.0, "", False, None
    handed = result.multi_handedness or []
    worlds = getattr(result, "multi_hand_world_landmarks", None) or []
    cands = []  # (landmark, scale, raw_label, eff_side, world_landmark)
    for i, hl in enumerate(lms):
        raw = ""
        if i < len(handed) and handed[i].classification:
            raw = handed[i].classification[0].label  # 'Left' / 'Right'
        eff = raw
        if swap and raw in ("Left", "Right"):
            eff = "Right" if raw == "Left" else "Left"
        world = worlds[i].landmark if i < len(worlds) else None
        cands.append((hl.landmark, palm_scale(hl.landmark), raw, eff, world))
    if want in ("left", "right"):
        want_label = "Right" if want == "right" else "Left"
        # 严格按标签过滤，不给"附近的手顶替"的余地：那只手多半是另一只手，
        # 放进来就是误触发。标签偶发跳变宁可丢几帧（reset 会保住动作状态）。
        cands = [c for c in cands if c[3] == want_label]
        if not cands:
            return None, 0.0, "", False, None
    if zone is not None:
        inside = [c for c in cands if _in_zone(c[0], zone)]
        if inside:
            if hint is not None:
                # 锁定上一帧那只手：多只手都在区内时，优先延续，而不是重新挑最大的
                lm, s, raw, _, wl = min(
                    inside,
                    key=lambda c: (c[0][9].x - hint[0]) ** 2 + (c[0][9].y - hint[1]) ** 2)
            else:
                # 首帧：取离操作区中心最近的手（操作区是按操作手标定的）
                cx = (zone["x0"] + zone["x1"]) / 2
                cy = (zone["y0"] + zone["y1"]) / 2
                lm, s, raw, _, wl = min(
                    inside,
                    key=lambda c: (c[0][9].x - cx) ** 2 + (c[0][9].y - cy) ** 2)
            if s >= min_scale:
                return lm, s, raw, False, wl
            return None, s, raw, False, wl
        # 区外的手仍返回，用于测距显示；outside=True 时上层不拿它做手势
        lm, s, raw, _, wl = max(cands, key=lambda c: c[1])
        if s >= min_scale:
            return lm, s, raw, True, wl
        return None, s, raw, False, wl
    lm, s, raw, _, wl = max(cands, key=lambda c: c[1])
    return (lm if s >= min_scale else None), s, raw, False, wl


def hand_distance_m(lm, depth, radius=2):
    """用手部像素查深度粗网格，返回真实距离（米）；拿不到有效值返回 0。

    网格是 32×24，比彩色/深度的视场与基线偏移都粗，取邻域偏近端（20 分位）
    即可稳定落在手上，无需逐像素配准。
    """
    if not depth:
        return 0.0
    grid = depth.get("grid")
    cols, rows = depth.get("gcols"), depth.get("grows")
    if not grid or not cols or not rows:
        return 0.0
    gx = sum(p.x for p in lm) / len(lm)
    gy = sum(p.y for p in lm) / len(lm)
    return _grid_depth_m(depth, gx, gy, radius)


def _grid_depth_m(depth, gx, gy, radius):
    grid = depth.get("grid")
    cols, rows = depth.get("gcols"), depth.get("grows")
    if not grid or not cols or not rows:
        return 0.0
    c0 = min(cols - 1, max(0, int(gx * cols)))
    r0 = min(rows - 1, max(0, int(gy * rows)))
    cand = []
    for dr in range(-radius, radius + 1):
        for dc in range(-radius, radius + 1):
            r, c = r0 + dr, c0 + dc
            if 0 <= r < rows and 0 <= c < cols:
                v = grid[r * cols + c]
                if v > 0:
                    cand.append(v)
    if not cand:
        return 0.0
    cand.sort()
    return cand[len(cand) // 5] / 1000.0


def background_distance_m(depth, pct=0.5):
    """粗网格的中位深度（米），当作桌面/躯干基准。

    手只占少数格子，中位数不会被拉偏；远处墙面用 [0.2, 2.0] m 截掉。
    """
    if not depth:
        return 0.0
    grid = depth.get("grid")
    if not grid:
        return 0.0
    vals = sorted(v for v in grid if 200 <= v <= 2000)
    if len(vals) < 20:
        return 0.0
    return vals[int(len(vals) * pct)] / 1000.0


def frame_metrics(ctrl, lm, wl, ratio):
    """把当帧判据打包成录制备注。纯函数，方便单测。

    注意：pts 是 Controller.update 内部镜像后的坐标，引擎作用域里没有它 ——
    之前直接引用 pts/scale 导致首帧 NameError、引擎当场退出（实测）。
    """
    pts = [(1.0 - p.x, p.y) for p in lm]
    sc = dist(pts[0], pts[9]) or 1e-6
    return {
        "curl": ctrl.curled,
        "idx": round(ctrl.idx, 3),
        "d37": round(getattr(ctrl, "d37", 0.0), 3),
        "pinch": round(ratio, 3),
        "gap": None if ctrl.sw_gap is None else round(ctrl.sw_gap, 3),
        "spread": None if ctrl.sw_spread is None else round(ctrl.sw_spread, 3),
        "fe": None if ctrl.finger_ext is None else round(ctrl.finger_ext, 3),
        "ext": [round(e, 3) for e in ctrl._finger_exts(pts, wl)],
        "pu": None if ctrl.palm_up is None else round(ctrl.palm_up, 3),
        # 拇指"伸没伸 / 竖没竖"：静态手势成败主要看这几个
        "thext": round(dist(pts[4], pts[2]) / sc, 3),
        "thdy": round(pts[4][1] - pts[2][1], 3),
        "thax": round(abs(pts[4][1] - pts[2][1])
                      / (abs(pts[4][0] - pts[2][0]) + 1e-6), 2),
        "pose": ctrl.static_pose,
    }


def draw_hand(frame, lm):
    h, w = frame.shape[:2]
    pts = [(int((1 - p.x) * w), int(p.y * h)) for p in lm]
    for a, b in MP_HANDS.HAND_CONNECTIONS:
        cv2.line(frame, pts[a], pts[b], (255, 255, 255), 2, cv2.LINE_AA)
    for i, (x, y) in enumerate(pts):
        color = (0, 0, 255) if i in (4, 8) else (0, 255, 0)
        cv2.circle(frame, (x, y), 4, color, -1, cv2.LINE_AA)


class Engine:
    """CLI 与菜单栏 App 共用的一套循环。线程安全的最小控制面：暂停、改参数、读状态。"""

    def __init__(self, args, log=None):
        self.args = args
        self.log = log or (lambda s: print(s, flush=True))
        self.inject = bool(getattr(args, "inject", False))
        # 手感参数三层合并：默认值 < profiles.json 的 gestures < 命令行显式传入。
        # CLI 的默认值改成 None 了，所以"没传"不会覆盖你在文件里调好的值。
        self.gestures = resolve_gestures(args, load_profiles())
        g = self.gestures
        self.min_hand = float(g["min_hand"])
        self.pan_gain = g.get("pan_gain")
        self.depth_gate = bool(getattr(args, "depth_gate", False))
        # 在场门控：工作区(40–120cm)有效像素占比 near_pct，在场≈43%、空场≈18%（实测）
        self.depth_present_min = float(g["depth_present_min"])
        self.depth_hyst = float(g["depth_hysteresis"])
        # 双手"凑多近"才算互相干扰（按掌心尺寸归一化）
        self.two_hand_gap = float(g["two_hand_gap"])
        # 真实手距范围（米）：超出的手不参与操作；同时在有深度网格时充当在场判定
        self.hand_min_m = float(g["hand_min_m"])
        self.hand_max_m = float(g["hand_max_m"])
        self.cover_pause_m = float(g["cover_pause_m"])
        # 空间激活层：手比背景基准近这么多米，才允许翻页
        # 2026-11-25：默认关闭抬手激活层。实测手一直放在操作区里时，静息基准会被
        # 慢慢抬到当前手高，lift 恒为 0，翻页永远激活不了（日志里 sa=0、lift=0.00）。
        # 操作区 + 竖手指手型 + 竖直快挥已足够防误触；需要时菜单里可重新打开。
        self.swipe_gate = bool(getattr(args, "swipe_gate", False))
        self.swipe_lift = float(getattr(args, "swipe_lift", 0.10))
        self.hand_want = getattr(args, "hand", "right")
        self.hand_swap = bool(getattr(args, "hand_swap", False))
        self.paused = False
        self.status = {
            "front": "", "bundle": "", "hand": "-", "pinch": 0.0, "scale": 0.0,
            "blocked": False, "paused": False, "inject": self.inject,
            "fps": 0.0, "event": "", "error": "", "running": False,
            "dn": 0.0, "dc": 0.0, "cv": 100.0, "gate": "", "hl": "", "hm": 0.0,
            "bg": 0.0, "sa": False, "lift": 0.0, "swon": False, "sg": self.swipe_gate,
            "dg": self.depth_gate, "zone": "", "calib": 0, "msg": "",
            "dstate": "off", "derror": "", "both": False,
        }
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._ctrl = None
        self._zone = None
        self._calib = None
        self._hand_hint = None  # 上一帧选中手的掌心位置，用于多手时锁定同一只手
        self._last_focus = ("", "")  # 最近一次轮询到的前台 (bundle, name)，注入前拿它比对
        self._noop_at = {}           # 每个事件最近一次"该 App 未配置此动作"的日志时刻
        self._rec = None             # --record-landmarks 的录制器
        self._depth_fails = 0        # 深度 worker 连续失败次数（决定退避间隔）
        self._depth_retry_at = 0.0   # 下次重启的时刻；0 = 未排期
        self._depth_on_since = 0.0   # 本次进入 on 的时刻（用来判断"真的稳住了"）
        self._pan = None
        self._cap = None
        self._hands = None
        self._face = None
        self._depth = None

    # ---- 控制面（GUI 主线程调用） ----
    def start(self):
        """起引擎线程；已经在跑就返回 False，绝不并行起第二个。"""
        if self._thread is not None and self._thread.is_alive():
            return False
        # 每次运行用**新的** Event，不当共用开关：旧行为是 stop() 里 set()、
        # start() 里 clear() 复用同一个对象，于是 join 超时后旧线程会被 clear()
        # 唤醒继续跑 —— 两个引擎线程抢同一个摄像头，画面卡死、句柄错乱。
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self.run, args=(self._stop,), daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=3.0):
        """停下引擎，返回**是否真的停了**。

        摄像头 read 阻塞时 join 可能超时。以前超时后无条件把引用丢掉，下一
        start() 就会在旁边再起一个；现在超时则保留引用、返回 False，调用方
        据此拒绝重启。
        """
        ev = self._stop
        if ev is not None:
            ev.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)
        if t is not None and t.is_alive():
            self._log(f"引擎线程 {timeout:.0f} 秒内没退出（可能卡在摄像头读取），"
                      "保留引用，暂不重启")
            return False
        self._thread = None
        return True

    def release_input(self):
        """松开所有按住的东西（鼠标键、空格）。任意线程可调，退出路径专用。

        进程没了但系统还认为鼠标/空格按着，是最难受的一种"退出失败"。
        """
        with self._lock:
            pan = self._pan
            self._pan = None
            if pan is not None:
                try:
                    pan.end()
                except Exception:
                    pass
        release_all()

    def gesture_help(self):
        """当前生效的那套手势怎么比划（菜单「手势速查」用）。"""
        ctrl = self._ctrl
        prof = getattr(ctrl, "profile", None)
        if not isinstance(prof, dict):
            prof = resolve(load_profiles(), "", "")
        mode = prof.get("swipe_by", "fingers")
        text = f"当前翻页模式：{mode}\n\n" + swipe_help(prof)
        sh = static_help(prof)
        return text + ("\n\n" + sh if sh else "")

    def note(self, msg):
        """写一行日志（菜单栏等外部调用方用，不必碰 _log）。"""
        self._log(msg)

    def _supervise_depth(self, now):
        """深度 worker 崩了就退避重启，别再"静默降级"。

        改之前：子进程 EOF 后只置 _running=False，不打日志、不重启；界面照旧
        显示"深度门控"开着，还把"没深度"混报成"人不在工作区（范围外）"。
        """
        gate = self._depth
        if gate is None or not self.depth_gate:
            return
        if gate.state() == DEPTH_FAILED:
            if self._depth_fails >= len(RETRY_DELAYS):
                return
            delay = retry_delay(self._depth_fails)
            if delay is None:
                return
            if self._depth_retry_at == 0.0:
                self._depth_retry_at = now + delay
                self._log(f"深度子进程不可用（{gate.error or '未知原因'}），"
                          f"{delay:.0f} 秒后第 {self._depth_fails + 1} 次重试")
            elif now >= self._depth_retry_at:
                self._depth_retry_at = 0.0
                self._depth_fails += 1
                gate.start()
        elif gate.state() == DEPTH_ON:
            if self._depth_on_since == 0.0:
                self._depth_on_since = now
            # 只有"稳住 10 秒"才算恢复。否则一个"出帧就死"的 worker 会把计数
            # 反复清零，变成每 5 秒重启一次的死循环（日志也会被刷爆）。
            if (self._depth_fails or self._depth_retry_at) \
                    and now - self._depth_on_since >= 10.0:
                self._log("深度子进程已恢复")
                self._depth_fails = 0
                self._depth_retry_at = 0.0
        else:
            self._depth_on_since = 0.0

    def stop_depth(self):
        depth = self._depth
        self._depth = None
        if depth is not None:
            try:
                depth.stop()
            except Exception:
                pass

    def pause(self):
        self.paused = True
        rec = self._rec
        if rec is not None:
            rec.reset(time.monotonic(), "user")
        with self._lock:
            if self._pan is not None:
                self._pan.end()
            if self._ctrl is not None:
                self._ctrl.reset()
            self.status["paused"] = True

    def resume(self):
        self.paused = False
        with self._lock:
            self.status["paused"] = False

    def _apply_gestures_locked(self):
        """把手感参数铺到 Engine 自己的字段和 Controller 上（调用方持锁）。"""
        g = self.gestures
        self.min_hand = float(g["min_hand"])
        self.pan_gain = g.get("pan_gain")
        self.depth_present_min = float(g["depth_present_min"])
        self.depth_hyst = float(g["depth_hysteresis"])
        self.two_hand_gap = float(g["two_hand_gap"])
        self.hand_min_m = float(g["hand_min_m"])
        self.hand_max_m = float(g["hand_max_m"])
        self.cover_pause_m = float(g["cover_pause_m"])
        ctrl = self._ctrl
        if ctrl is not None:
            ctrl.open_at = float(g["zoom_open"])
            ctrl.out_peak_delta = float(g["zoom_out_peak"])
            ctrl.zoom_gap = float(g["zoom_gap"])
            ctrl.pan_alpha = float(g["pan_smooth"])
            ctrl.pan_deadzone = float(g["pan_deadzone"])
            ctrl.static_hold = float(g["static_hold"])
            ctrl.victory_gap = float(g["victory_gap"])

    def set_params(self, **kw):
        """返回**真正被采纳**的参数名 —— 让界面能说"应用了 6/7"，
        而不是在引擎没跑起来时也报"已应用"（那时 ctrl 还是 None）。"""
        applied = []
        with self._lock:
            if "inject" in kw:
                self.inject = bool(kw["inject"])
                self.status["inject"] = self.inject
                applied.append("inject")
            for key, value in kw.items():
                if key in GESTURE_SPECS:
                    self.gestures[key] = float(value)
                    applied.append(key)
            if applied:
                self._apply_gestures_locked()
        return sorted(applied)

    def set_depth(self, on):
        """运行中开关深度门控；引擎未跑时只记下，下次 run 生效。"""
        on = bool(on)
        self.depth_gate = on
        gate = self._depth
        if gate is not None:
            if on and gate.state() in (DEPTH_OFF, DEPTH_FAILED):
                gate.start()
            elif not on and gate.state() != DEPTH_OFF:
                gate.stop()
        with self._lock:
            self.status["dg"] = on

    def set_swipe_gate(self, on):
        """运行中开关翻页的空间激活层。"""
        self.swipe_gate = bool(on)
        with self._lock:
            self.status["sg"] = bool(on)

    def set_hand(self, want):
        """运行中切换只认哪只手；不在选项内则忽略。另一只手从此不参与距离与手势。"""
        if want not in ("any", "left", "right"):
            return
        self.hand_want = want
        with self._lock:
            if self._ctrl is not None:
                self._ctrl.hand_bias = -1 if want == "left" else 1
                self._ctrl.hand_auto = (want == "any")
                self._ctrl.reset()
            self.status["hw"] = want

    def set_hand_swap(self, on):
        self.hand_swap = bool(on)
        with self._lock:
            if self._ctrl is not None:
                self._ctrl.reset()
            self.status["hs"] = bool(on)

    def start_calibration(self, seconds=8.0):
        """引导把手停在操作区里缓慢移动若干秒，用轨迹包围盒定出区域。"""
        with self._lock:
            self._calib = {"until": time.monotonic() + seconds, "samples": []}
            self._hand_hint = None  # 新区域重新锁定选中的手
            if self._pan is not None:
                self._pan.end()
            if self._ctrl is not None:
                self._ctrl.reset()
            self.status["calib"] = int(seconds)
            self.status["msg"] = "标定中：把手停在操作区里缓慢移动"
        self._log(f"开始标定操作区：{seconds:.0f} 秒内把手放进操作区缓慢移动")

    def clear_zone(self):
        with self._lock:
            self._calib = None
            self._zone = None
            self._hand_hint = None
            self.status.update(zone="", calib=0, msg="")
        clear_saved_zone()
        self._log("操作区已清除，手势恢复全画面生效")

    def _finish_calibration(self):
        with self._lock:
            calib = self._calib
            self._calib = None
            self.status["calib"] = 0
        if calib is None:
            return  # 已被清除
        pts = calib.get("samples") or []
        if len(pts) < 10:
            with self._lock:
                self.status["msg"] = ""
            self._log(f"标定失败：只采到 {len(pts)} 个手位置，请把手放进操作区再试一次")
            return
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        padx = max((x1 - x0) * 0.10, 0.03)
        pady = max((y1 - y0) * 0.10, 0.03)
        x0, x1, y0, y1 = x0 - padx, x1 + padx, y0 - pady, y1 + pady
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        w, h = max(x1 - x0, 0.20), max(y1 - y0, 0.20)
        zone = {
            "x0": round(max(0.0, cx - w / 2.0), 3),
            "y0": round(max(0.0, cy - h / 2.0), 3),
            "x1": round(min(1.0, cx + w / 2.0), 3),
            "y1": round(min(1.0, cy + h / 2.0), 3),
        }
        try:
            save_zone(zone)
        except Exception as exc:
            self._log(f"操作区保存失败（本次仅内存生效）：{exc}")
        with self._lock:
            self._zone = zone
            self.status.update(zone=zone_text(zone), msg="")
        self._log(f"操作区已标定：x {zone['x0']:.2f}–{zone['x1']:.2f}，"
                  f"y {zone['y0']:.2f}–{zone['y1']:.2f}（{len(pts)} 个样本）")

    def status_snapshot(self):
        with self._lock:
            return dict(self.status)

    def shutdown(self):
        self._stop.set()
        with self._lock:
            if self._pan is not None:
                self._pan.end()
                self._pan = None
            self._ctrl = None
        for obj, name in ((self._cap, "release"), (self._hands, "close"),
                          (self._face, "close")):
            if obj is not None:
                try:
                    getattr(obj, name)()
                except Exception:
                    pass
        self._cap = None
        self._hands = None
        self._face = None
        self.stop_depth()
        rec = self._rec
        self._rec = None
        if rec is not None:
            rec.close()
            self._log(f"录制结束：{rec.frames} 帧 / {rec.events} 个事件 -> {rec.path}")
        if getattr(self.args, "debug", False):
            try:
                cv2.destroyAllWindows()
            except Exception:
                pass
        self.status["running"] = False

    # ---- 运行 ----
    def run(self, stop=None):
        """引擎主循环。stop 是本次运行专用的 Event（start() 每次新建）。"""
        stop = stop or self._stop
        args = self.args
        for flag, why in (
            ("zoom_close", "--zoom-close 已废弃（缩小按相对幅度判定），"
                           "改用 --zoom-out-peak 或设置窗的「捏回幅度」"),
            ("no_swipe_gate", "--no-swipe-gate 已废弃：翻页激活层本来就默认关闭，"
                              "要开请在菜单里点「翻页激活层（手需抬起）」"),
            ("depth_center_min", "--depth-center-min 已废弃，不再生效"),
            ("depth_close", "--depth-close 已废弃，不再生效"),
        ):
            if getattr(args, flag, None) not in (None, False):
                self._log(f"注意：{why}")
        if self.inject and not is_trusted():
            msg = "缺少辅助功能权限：系统设置 → 隐私与安全性 → 辅助功能，勾选运行本程序的终端。"
            self._log(msg)
            with self._lock:
                self.status["error"] = msg
            return 2

        prof = load_and_log(self._log)
        try:
            prof_mtime = profile_path().stat().st_mtime
        except Exception:
            prof_mtime = 0.0
        bundle, name = frontmost_app()
        self._last_focus = (bundle or "", name or "")
        profile = resolve(prof, bundle, name)
        ctrl = Controller(
            profile,
            open_at=self.gestures["zoom_open"],
            out_peak_delta=self.gestures["zoom_out_peak"],
            zoom_gap=self.gestures["zoom_gap"],
            pan_smooth=self.gestures["pan_smooth"],
            pan_deadzone=self.gestures["pan_deadzone"],
            static_hold=self.gestures["static_hold"],
            victory_gap=self.gestures["victory_gap"],
        )
        ctrl.hand_bias = -1 if getattr(self, "hand_want", "right") == "left" else 1
        ctrl.hand_auto = (getattr(self, "hand_want", "right") == "any")
        pan = PanSession()
        zone = load_zone(prof)
        with self._lock:
            self._ctrl = ctrl
            self._pan = pan
            self._zone = zone
            self.status.update(running=True, error="", front=name or "",
                               bundle=bundle or "", zone=zone_text(zone))
        if zone:
            self._log(f"操作区已启用：x {zone['x0']:.2f}–{zone['x1']:.2f}，"
                      f"y {zone['y0']:.2f}–{zone['y1']:.2f}")

        if getattr(args, "record_landmarks", ""):
            try:
                from recording import LandmarkRecorder
                self._rec = LandmarkRecorder(
                    args.record_landmarks, prof, self.gestures,
                    note=f"swipe_by={profile.get('swipe_by', 'fingers')}")
                self._log(f"录制中 -> {self._rec.path}（Ctrl+C 结束后可直接回放）")
            except Exception as exc:
                self._rec = None
                self._log(f"录制器不可用：{exc}")

        if args.activate:
            ok = activate_app(args.activate)
            bundle, name = frontmost_app()
            self._last_focus = (bundle or "", name or "")
            state = "已激活" if ok else "未能切到前台，请手动点一下目标 App"
            self._log(f"{state}: {name or '-'} ({bundle or '-'})")

        cap = cv2.VideoCapture(args.camera, cv2.CAP_AVFOUNDATION)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
        cap.set(cv2.CAP_PROP_FPS, args.fps)
        with self._lock:
            self._cap = cap
        if not cap.isOpened():
            msg = "打不开摄像头。请确认终端已获摄像头权限，且没有其他 App 独占。"
            self._log(msg)
            if self._rec is not None:
                self._rec.info(time.monotonic(), "error", "camera-unavailable")
            with self._lock:
                self.status.update(error=msg, running=False)
            self.shutdown()
            return 3

        hands = MP_HANDS.Hands(
            static_image_mode=False,
            max_num_hands=2,  # 两只手都检测，只取最近（画面里最大）的那只
            model_complexity=args.complexity,
            # 调高追踪置信度：手离开脸时更果断地放弃错误拟合、重置 ROI
            min_detection_confidence=0.7,
            min_tracking_confidence=0.75,
        )
        with self._lock:
            self._hands = hands

        face_det = None
        if not getattr(args, "no_face_guard", False):
            try:
                face_det = MP_FACE.FaceDetection(
                    model_selection=0, min_detection_confidence=0.5)
            except Exception as exc:
                self._log(f"人脸屏蔽不可用，跳过：{exc}")
                face_det = None
        with self._lock:
            self._face = face_det

        self._log(f"camera={args.camera}  inject={self.inject}  debug={args.debug}")
        self._log(f"frontmost: {name or '-'} ({bundle or '-'})")
        self._log("手势：" + swipe_help(profile))
        sh = static_help(profile)
        if sh:
            self._log(sh)

        # 深度门控对象总建好，运行中可随时开关。起不来不再是"静默降级"：
        # 状态进 failed，由 _supervise_depth 退避重启，界面显示"深度不可用"。
        try:
            self._depth = DepthGate(
                self._log,
                python=getattr(args, "depth_py", "") or None,
                script=getattr(args, "depth_script", "") or None,
                stderr_path=str(Path.home() / "Library" / "Logs"
                                / "GestureGallery-depth.log"),
            )
            if self.depth_gate:
                self._depth.start()
        except Exception as exc:
            self._depth = None
            self._log(f"深度门控不可用：{exc}")

        last_check = 0.0
        last_prof_check = 0.0
        last_hand = 0.0
        last_seen = 0.0
        last_skip = 0.0
        last_echo = 0.0
        last_trace = 0.0
        prev_absent = False
        prev_zone_out = False
        zone_state = False       # 去抖后的区外状态（仅供显示/日志）
        zone_since = None
        present_state = False
        shown = (bundle, name)
        fails = 0
        fps_txt = 0.0
        p_lo, p_hi = 1e9, 0.0
        hand_m = 0.0
        bg_m = 0.0
        swipe_active = False
        swipe_change_since = None
        prev_swipe_active = None
        swipe_grace_until = 0.0   # 平掌挥动出区后的翻页宽限截止时刻
        last_swmove = 0.0
        hand_y_rest = None
        lift = 0.0
        last_swipe_log = 0.0
        prev_scale = 0.0
        face_box = None
        frame_idx = 0
        prev_cover = False
        debug_ok = True
        prev_t = time.monotonic()
        prev_or = None  # (armed, cycles, dir) 上一次，动作状态一变就打一行
        last_label_mtime = None
        prev_both = False
        last_beat = 0.0
        last_beat_frames = 0

        try:
            while not stop.is_set():
                if self.paused:
                    cap.grab()
                    if self._rec is not None and now - last_beat >= 1.0:
                        self._rec.info(now, "idle", "paused")
                        last_beat = now
                        last_beat_frames = self._rec.frames
                    time.sleep(0.02)
                    continue

                ok, frame = cap.read()
                now = time.monotonic()
                if not ok:
                    fails += 1
                    if fails > 100:
                        self._log("持续读不到画面：检查摄像头权限或设备占用。")
                        break
                    time.sleep(0.05)
                    continue
                fails = 0

                if now - last_check > 0.5:
                    bundle, name = frontmost_app()
                    profile = resolve(prof, bundle, name)
                    ctrl.set_profile(profile)
                    last_check = now
                    self._last_focus = (bundle or "", name or "")
                    if (bundle, name) != shown:
                        self._log(f"[{time.strftime('%H:%M:%S')}] focus -> {name} ({bundle})")
                        shown = (bundle, name)
                        pan.end()  # 换 App 时收尾，别把拖动带到新窗口

                # 配置热加载：每 2s 看一次 mtime；解析失败保留旧配置，别让手写错一处就崩
                if now - last_prof_check > 2.0:
                    last_prof_check = now
                    try:
                        m = profile_path().stat().st_mtime
                    except Exception:
                        m = prof_mtime
                    if m != prof_mtime:
                        prof_mtime = m  # 无论成败都记下，避免同一份坏文件每 2s 刷日志
                        try:
                            prof = load_and_log(self._log, keep=prof)
                            profile = resolve(prof, bundle, name)
                            ctrl.set_profile(profile)
                            # 手感参数也跟着文件走：改了 gestures 节无需重启
                            with self._lock:
                                self.gestures = resolve_gestures(args, prof)
                                self._apply_gestures_locked()
                            with self._lock:
                                self._zone = load_zone(prof)
                                self.status["zone"] = zone_text(self._zone)
                            self._log(f"[{time.strftime('%H:%M:%S')}] 配置已热加载")
                        except Exception as exc:
                            self._log(
                                f"[{time.strftime('%H:%M:%S')}] 配置热加载失败，沿用旧配置：{exc}"
                            )

                # 补录标签：mtime 变了才读，开销可以忽略
                labels_path = getattr(args, "record_labels", "")
                if labels_path and self._rec is not None:
                    try:
                        mt = os.stat(labels_path).st_mtime
                    except OSError:
                        mt = None
                    if mt is not None and mt != last_label_mtime:
                        last_label_mtime = mt
                        # 注意别用 name 这个名字：它是上面的"前台 App 名"，
                        # 覆盖掉之后录制里的 name 字段会全变成标签名（踩过）。
                        label_name = "-"
                        try:
                            with open(labels_path, encoding="utf-8") as fh:
                                label_name = fh.read().strip().splitlines()[0] or "-"
                        except Exception:
                            pass
                        self._rec.label(now, label_name)

                self._supervise_depth(now)
                depth = self._depth.snapshot() if self._depth is not None else None
                ok = bool(depth and depth.get("ok"))
                dn = depth.get("near_pct", 0.0) if ok else 0.0
                dc = depth.get("close_pct", 0.0) if ok else 0.0
                cv = depth.get("roi_valid_pct", 0.0) if ok else 0.0
                have_grid = bool(ok and depth.get("grid"))
                raw_bg = background_distance_m(depth if ok else None)
                if raw_bg > 0:
                    # 慢速跟随；避免手在画面里时基准被拉近
                    bg_m = raw_bg if bg_m == 0 else bg_m * 0.97 + raw_bg * 0.03

                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                frame_idx += 1

                # 人脸屏蔽：每 N 帧更新一次人脸框（外扩 15%），手中心落进去就丢帧
                if face_det is not None and frame_idx % FACE_GUARD_EVERY == 1:
                    try:
                        fdet = face_det.process(rgb)
                        face_box = None
                        if fdet.detections:
                            h, w = frame.shape[:2]
                            b = fdet.detections[0].location
                            mx, my = b.width * FACE_GUARD_MARGIN, b.height * FACE_GUARD_MARGIN
                            face_box = (
                                max(0.0, (b.xmin - mx) * w), max(0.0, (b.ymin - my) * h),
                                min(w, (b.xmin + b.width + mx) * w),
                                min(h, (b.ymin + b.height + my) * h),
                            )
                    except Exception:
                        face_box = None

                res = hands.process(rgb)
                ratio, state = 0.0, "-"
                # 掌心越大 = 离摄像头越近。握拳时掌心尺度比开掌小约 40%，
                # 有深度网格时放宽尺度门控，距离交给 hand_m 把关。
                calib = self._calib
                calib_on = calib is not None
                zone = self._zone
                min_scale = 0.05 if have_grid else self.min_hand
                # 已在操作中时用外扩边界判定，避免手贴边来回抖动
                zq = zone
                if zone is not None and not calib_on and last_hand > 0.0:
                    zq = _expanded_zone(zone)
                # 双手同框 = 全部静默。用户明确要求：两只手都在画面里时不做任何事，
                # 避免"一只手操作、另一只手扶眼镜"这类场景误触。
                big = big_hands(res.multi_hand_landmarks, min_scale)
                both_hands = hands_together(big, self.two_hand_gap)
                if both_hands != prev_both:
                    if both_hands:
                        self._log(f"[{time.strftime('%H:%M:%S')}] "
                                  "检测到双手靠近，暂停所有手势（分开或拿开一只手即恢复）")
                        for event in ctrl.reset("two-hands"):
                            if isinstance(event, tuple) and event[0] == "pan_end":
                                pan.end()
                        if pan.active:
                            pan.end()
                    else:
                        self._log(f"[{time.strftime('%H:%M:%S')}] 回到单手势")
                    prev_both = both_hands

                lm, hand_scale, hand_label, zone_out, wl = pick_hand(
                    res, min_scale, self.hand_want, self.hand_swap,
                    zone=None if calib_on else zq, hint=self._hand_hint)
                if both_hands:
                    # 双手都在：不喂给状态机（也就不会产生任何事件）
                    lm = None
                    hand_label = ""
                    zone_out = False
                if lm is not None:
                    # 记住这只手，下一帧多手时优先延续，别被休息的手顶掉
                    self._hand_hint = (lm[9].x, lm[9].y)
                else:
                    self._hand_hint = None
                seen = lm is not None or zone_out  # 区外的手也算"看得到"，用于测距显示

                # 区内外去抖（只影响显示/日志）；收尾抑制仍按即时 zone_out，保证安全。
                # 没检测到手时不改变状态——否则检测一丢就误报"进入操作区"。
                if not seen:
                    zone_since = None
                elif zone_out != zone_state:
                    if zone_since is None:
                        zone_since = now
                    elif now - zone_since >= 0.3:
                        zone_state = zone_out
                        zone_since = None
                else:
                    zone_since = None

                # 操作区标定：先把手的轨迹都收下来（不受已有区域限制）
                if calib_on:
                    if lm is not None:
                        calib["samples"].append((lm[9].x, lm[9].y))
                    with self._lock:
                        self.status["calib"] = max(0, int(calib["until"] - now + 0.999))
                    if now >= calib["until"]:
                        self._finish_calibration()
                        zone = self._zone  # 本帧仍按"标定中"处理，下一帧再启用手势

                # 掌心尺度单帧突变 = 追踪串到别的物体上，直接丢这一帧并复位状态
                if lm is not None and prev_scale > 0 and hand_scale > 0:
                    if abs(hand_scale - prev_scale) / prev_scale > 0.40:
                        if self._rec is not None:
                            self._rec.reset(now, "scale")
                        for event in ctrl.reset("scale"):
                            if isinstance(event, tuple) and event[0] == "pan_end":
                                pan.end()
                        lm = None
                        prev_scale = 0.0
                if lm is not None:
                    prev_scale = hand_scale

                # 手中心落进人脸框：脸被当成手，丢弃
                if lm is not None and face_box is not None:
                    cx, cy = lm[9].x * frame.shape[1], lm[9].y * frame.shape[0]
                    if face_box[0] <= cx <= face_box[2] and face_box[1] <= cy <= face_box[3]:
                        if self._rec is not None:
                            self._rec.reset(now, "face")
                        for event in ctrl.reset("face"):
                            if isinstance(event, tuple) and event[0] == "pan_end":
                                pan.end()
                        lm = None
                        prev_scale = 0.0

                if calib_on:
                    lm = None  # 标定期间只采样，不跑手势

                hand_out = False  # 手超出真实距离范围，被忽略
                cover = False     # 手贴近镜头遮挡 = 静默
                if lm is not None:
                    raw_m = hand_distance_m(lm, depth if ok else None)
                    if raw_m > 0:
                        hand_m = raw_m if hand_m == 0 else hand_m * 0.8 + raw_m * 0.2
                    if have_grid and hand_m > 0:
                        if hand_m < self.cover_pause_m:
                            cover = True
                            lm = None  # 近场遮挡：挂起所有注入
                        elif not (self.hand_min_m <= hand_m <= self.hand_max_m):
                            hand_out = True
                            lm = None  # 太远/太近：不参与操作
                    elif hand_scale < self.min_hand:
                        # 深度网格没覆盖到这只手、掌心又很小：退回原尺度门控
                        hand_out = True
                        lm = None

                # 正在拖动时不受操作区限制：上下平移必然把手带出这块只有 0.2 高的区域，
                # 一出区就 reset 会让拖动走两下就断。
                panning = pan.active or bool(getattr(ctrl, "pan_started", False))
                swipe_on = any(
                    (profile.get(k) or {}).get("type", "none") != "none"
                    for k in ("next", "prev"))
                # 向上挥会把平掌带出区上边界；刚看到过平掌时留一个短宽限，
                # 让轨迹能继续累积到触发（只放行翻页，其余动作仍按出区抑制）。
                swipe_grace = swipe_on and swipe_active and now < swipe_grace_until
                # 手在操作区外：只保留测距显示，立刻收尾（与"范围外"一致）
                if zone_out and not panning and not swipe_grace:
                    lm = None
                    if last_hand > 0.0:
                        sealed = ctrl.orient_seal()
                        if sealed and not (blocked or absent or cover or calib_on):
                            self._emit(sealed, profile, name or bundle, "（出操作区后结算）")
                        if self._rec is not None:
                            self._rec.reset(now, "zone")
                        ctrl.reset("zone")
                        if pan.active:
                            pan.end()
                        last_hand = 0.0
                        prev_scale = 0.0
                        hand_y_rest = None
                        lift = 0.0
                        # 激活层关着时别在这顺手把翻页关掉：会让出区后空转 0.3s 才恢复
                        swipe_active = False if self.swipe_gate else True
                        swipe_change_since = None
                        swipe_grace_until = 0.0
                if seen:
                    last_seen = now
                elif last_seen and now - last_seen > 0.5:
                    # 手彻底离开画面后才清空距离显示，避免旧读数一直挂着
                    last_seen = 0.0
                    hand_m = 0.0
                hand_recent = last_seen > 0.0
                if zone_state != prev_zone_out:
                    if zone_state:
                        why = ("手挥出操作区（翻页宽限中）" if swipe_grace
                               else "手在操作区外，暂停注入")
                    else:
                        why = "手进入操作区，恢复注入"
                    self._log(f"[{time.strftime('%H:%M:%S')}] {why}")
                    prev_zone_out = zone_state

                # 在场判定：有深度网格时用「手」的真实距离，否则退回 near_pct 面积占比
                if have_grid:
                    absent = hand_out
                elif ok:
                    if not present_state and dn >= self.depth_present_min:
                        present_state = True
                    elif present_state and dn <= self.depth_present_min - self.depth_hyst:
                        present_state = False
                    absent = not present_state
                else:
                    absent = False  # 深度数据断了就放行，别把人卡住

                if self._depth is not None and absent != prev_absent:
                    if hand_out:
                        why = f"手超出距离范围（{hand_m:.2f}m，允许 {self.hand_min_m:.2f}–{self.hand_max_m:.2f}m）"
                    else:
                        why = f"人不在工作区（near={dn:.0f}%，阈值={self.depth_present_min:.0f}%）"
                    self._log(f"[{time.strftime('%H:%M:%S')}] "
                              + (f"深度：{why}，暂停注入" if absent else "深度：恢复注入"))
                    prev_absent = absent

                if cover != prev_cover:
                    self._log(f"[{time.strftime('%H:%M:%S')}] "
                              + (f"手贴近镜头遮挡（{hand_m:.2f}m），暂停注入" if cover
                                 else "遮挡解除，恢复注入"))
                    prev_cover = cover

                # 空间激活层：手要抬离静息位置才允许翻页（打字时手在键鼠上，抬不起来）
                desired = swipe_active  # 手离开画面时保持原状态，别在手势中途关闸
                if not self.swipe_gate:
                    desired = True
                elif lm is not None:
                    hy = lm[9].y
                    if hand_y_rest is None:
                        hand_y_rest = hy
                    elif not swipe_active:
                        # 只在“未激活”时跟静息位置，且很慢，挥手那 1~2 秒追不上
                        hand_y_rest += (hy - hand_y_rest) * 0.005
                    lift = hand_y_rest - hy
                    # 滞回：已激活时要等手基本落回才关，避免向下挥到一半关闸
                    need = self.swipe_lift * 0.4 if swipe_active else self.swipe_lift
                    desired = lift >= need
                # 去抖：状态要稳定 0.3s 才切换
                if desired != swipe_active:
                    if swipe_change_since is None:
                        swipe_change_since = now
                    elif now - swipe_change_since >= 0.3:
                        swipe_active = desired
                        swipe_change_since = None
                else:
                    swipe_change_since = None
                ctrl.swipe_active = swipe_active
                if swipe_active != prev_swipe_active:
                    # 刚抬起手那一下的位移不算挥动：清历史并要求短暂稳定，
                    # 否则"抬手"本身就会被识别成一次翻页。
                    ctrl.hist.clear()
                    ctrl.swipe_ready = now + SWIPE_SETTLE
                    if swipe_on and hand_m > 0 and now - last_swipe_log >= 5.0:
                        why = (f"手已抬起（抬升 {lift:.2f}，手距 {hand_m:.2f}m），可翻页"
                               if swipe_active else
                               f"手已放回（抬升 {lift:.2f}），翻页关闭")
                        self._log(f"[{time.strftime('%H:%M:%S')}] {why}")
                        last_swipe_log = now
                    prev_swipe_active = swipe_active

                blocked = self.inject and not args.allow_terminal and bundle in TERMINALS
                # 终端拦截 / 手不在距离范围 / 人不在工作区 / 近场遮挡 / 操作区外 / 标定中，都不注入
                zone_suppress = zone_out and not panning
                suppress = blocked or absent or cover or calib_on or zone_suppress
                if (blocked or absent or cover or calib_on) and pan.active:
                    pan.end()  # 焦点进终端 / 手离开：别把鼠标键留成按下状态

                if lm is not None:
                    last_hand = now
                    # 出区宽限期间不再起拖：平移保持原状态，只让翻页继续判
                    allow_pan = not (zone_out and not panning)
                    events, ratio, state = ctrl.update(
                        lm, now, allow_pan=allow_pan, wl=wl, hl=hand_label)
                    if self._rec is not None:
                        # 录制是旁路：任何异常都只能降级，绝不能把引擎带走。
                        # 之前这里引用了不存在的 pts，首帧就 NameError 打死引擎。
                        try:
                            self._rec.frame(
                                now, lm, wl, hand_label, swipe_active, allow_pan,
                                bundle, name, events,
                                metrics=frame_metrics(ctrl, lm, wl, ratio))
                        except Exception as exc:
                            self._log(f"录制写入失败，已停止录制：{exc}")
                            rec = self._rec
                            self._rec = None
                            try:
                                rec.close()
                            except Exception:
                                pass
                    # 只在区内看到像平掌的手型时才续宽限；手已在区外就让它自然到期
                    pose_live = (ctrl.flat_until > now
                                 or ctrl.one_until > now
                                 or ctrl.two_until > now
                                 or ctrl.four_until > now
                                 or (ctrl.sw_spread is not None
                                     and ctrl.sw_spread <= SWIPE_SPREAD_HARD))
                    if not zone_out and swipe_on and swipe_active and pose_live:
                        swipe_grace_until = now + SWIPE_OOB_GRACE
                    # 排障：只在手明显在动时记录，平时不刷屏
                    if (args.trace_hand and swipe_on and ctrl.hist
                            and now - last_swmove > 0.12):
                        t0h, x0h, y0h = ctrl.hist[0]
                        dyh = lm[9].y - y0h
                        dxh = (1.0 - lm[9].x) - x0h
                        if abs(dyh) > 0.02 or abs(dxh) > 0.02:
                            fl = 1 if ctrl.flat_until > now else 0
                            ps = ctrl.sw_pose or "-"
                            self._log(
                                f"SWM dy={dyh:+.3f} dx={dxh:+.3f} "
                                f"span={now - t0h:.2f} sp={ctrl.sw_spread or -1:.2f} "
                                f"gp={ctrl.sw_gap or -1:.2f} "
                                f"p={ps} 1={int(ctrl.one_until > now)} "
                                f"2={int(ctrl.two_until > now)} flat={fl} "
                                f"in={0 if zone_out else 1} "
                                f"gy={lm[9].y:.2f} gr={now < swipe_grace_until:d}")
                            last_swmove = now
                    if state != "FIST":
                        p_lo = min(p_lo, ratio)
                        p_hi = max(p_hi, ratio)
                    for event in events:
                        if isinstance(event, tuple):
                            kind = event[0]
                            if kind == "pan_end":
                                pan.end()
                                continue
                            if suppress:
                                continue
                            # 四指屈伸做翻页时，MediaPipe 常把手型读成 FIST，
                            # 手一移动就会误起平移，页面跟着被滚动。翻页动作
                            # 进行中一律不接平移。
                            if (profile.get("swipe_by") == "orient"
                                    and (ctrl.depth_cycles > 0 or ctrl.depth_armed)):
                                continue
                            if kind == "pan_begin":
                                cfg = profile.get("pan")
                                ready_pan = (
                                    pan.begin(cfg, gain=self.pan_gain)
                                    if self.inject
                                    else bool(cfg and cfg.get("type", "none") != "none")
                                )
                                if ready_pan:
                                    tag = "INJECT" if self.inject else "DRY"
                                    self._log(f"[{time.strftime('%H:%M:%S')}] {tag:6s} pan      -> {name or bundle}")
                            elif kind == "pan_move":
                                pan.move(event[1], event[2])
                            continue

                        # 出区宽限只对翻页开口子；终端/遮挡/人不在/标定仍一律拦
                        if suppress and not (
                                zone_suppress and swipe_grace
                                and event in ("next", "prev")):
                            if now - last_skip > 3.0:
                                if cover:
                                    why = "手贴近镜头遮挡，已暂停注入"
                                elif absent:
                                    why = "人不在工作区，深度门控已暂停注入"
                                else:
                                    why = f"前台={name or '-'}({bundle})，请切到预览/PS/CAD"
                                self._log(f"[{time.strftime('%H:%M:%S')}] SKIP {why}")
                                last_skip = now
                            continue
                        self._emit(event, profile, name or bundle)
                elif last_hand > 0.0 and now - last_hand > 0.5:
                    # 只复位一次：避免手消失期间每帧反复 reset / 松开鼠标键
                    hand_m = 0.0
                    last_hand = 0.0
                    prev_scale = 0.0
                    # 手离开后重新校准静息高度，避免换姿势后旧基准误判
                    hand_y_rest = None
                    lift = 0.0
                    swipe_active = False if self.swipe_gate else True
                    swipe_change_since = None
                    swipe_grace_until = 0.0
                    sealed = ctrl.orient_seal()
                    if sealed and not (blocked or absent or cover or calib_on):
                        self._emit(sealed, profile, name or bundle, "（手离开后结算）")
                    if self._rec is not None:
                        self._rec.reset(now, "gone")
                    for event in ctrl.reset("gone"):
                        if isinstance(event, tuple) and event[0] == "pan_end":
                            pan.end()

                dt = max(now - prev_t, 1e-6)
                fps_txt = fps_txt * 0.9 + (1.0 / dt) * 0.1 if fps_txt else 1.0 / dt

                # 录制心跳：这一秒没有新帧就写一条，说明卡在哪个门控上。
                # 没有它，失败录制的产物就只是一个只有 meta 的空文件。
                if self._rec is not None and now - last_beat >= 1.0:
                    if self._rec.frames == last_beat_frames:
                        if calib_on:
                            why = "calib"
                        elif cover:
                            why = "cover"
                        elif hand_out:
                            why = "out-of-range"
                        elif zone_out:
                            why = "zone"
                        else:
                            why = "no-hand"
                        self._rec.info(now, "idle", why)
                    last_beat = now
                    last_beat_frames = self._rec.frames

                if both_hands:
                    gate_txt = "TWO-HANDS"
                elif calib_on:
                    gate_txt = "CALIB"
                elif cover:
                    gate_txt = "COVER"
                elif zone_state and hand_recent and not panning and not swipe_grace:
                    gate_txt = "ZONE"
                elif self._depth is None or not self.depth_gate:
                    gate_txt = "off"
                elif self._depth.state() == DEPTH_FAILED:
                    # 相机故障 ≠ 人不在。以前两者都显示"范围外"，把人引到
                    # "是不是坐太远了"这条错路上。
                    gate_txt = "DEPTH-FAIL"
                elif not depth or not depth.get("ok"):
                    gate_txt = "no-data"
                elif absent:
                    gate_txt = "ABSENT"
                else:
                    gate_txt = "OK"

                with self._lock:
                    self.status.update(
                        front=name or "", bundle=bundle or "", hand=state,
                        pinch=round(ratio, 3), scale=round(hand_scale, 3),
                        blocked=bool(suppress), inject=self.inject,
                        fps=round(fps_txt, 1),
                        dn=round(dn, 1), dc=round(dc, 1), cv=round(cv, 1), gate=gate_txt,
                        hl=hand_label, hm=round(hand_m, 2), dg=self.depth_gate,
                        bg=round(bg_m, 2), sa=swipe_active, lift=round(lift, 2),
                        swon=swipe_on, zone=zone_text(self._zone),
                        both=both_hands,
                        dstate=(self._depth.state() if self._depth is not None else "off"),
                        derror=(self._depth.error if self._depth is not None else ""),
                    )

                # orient 动作状态一变就记一行：0.5s 一条的 TRACE 看不到起算/回程
                or_state = (int(ctrl.depth_armed), ctrl.depth_cycles,
                            ctrl.depth_orient, ctrl.depth_dir)
                if or_state != prev_or:
                    if prev_or is not None or or_state != (0, 0, 0, 1):
                        self._log(
                            f"ORIENT ar={or_state[0]} nc={or_state[1]} "
                            f"dir={or_state[3]:+d} o={ctrl.orient_state:+d} "
                            f"fe={(ctrl.finger_ext if ctrl.finger_ext is not None else -1):.2f} "
                            f"dev={(ctrl.orient_dev if ctrl.orient_dev is not None else 0):+.2f} "
                            f"mx={ctrl.depth_max:.2f} st={int(ctrl.orient_still)} "
                            f"wg={int(ctrl.wagging)} "
                            f"v={ctrl.orient_vote_dbg[0]}/{ctrl.orient_vote_dbg[1]} "
                            f"age={now - ctrl.depth_t0:.2f} "
                            f"why={ctrl.orient_clear_reason or '-'}")
                    prev_or = or_state

                if args.trace_hand and lm is not None and now - last_trace > 0.5:
                    p = [(q.x, q.y) for q in lm]
                    sc = hand_scale or 1e-6
                    self._log(
                        f"TRACE state={state} pinch={ratio:.2f} "
                        f"d48={dist(p[4], p[8]) / sc:.2f} d47={dist(p[4], p[7]) / sc:.2f} "
                        f"d45={dist(p[4], p[5]) / sc:.2f} d37={dist(p[3], p[7]) / sc:.2f} "
                        f"d34={dist(p[3], p[4]) / sc:.2f} d58={dist(p[5], p[8]) / sc:.2f} "
                        f"d46={dist(p[4], p[6]) / sc:.2f} "
                        f"idx={dist(p[8], p[0]) / sc:.2f} th={dist(p[4], p[0]) / sc:.2f} "
                        f"m={dist(p[12], p[0]) / sc:.2f} curl={ctrl.curled} "
                        f"pu={(ctrl.palm_up if ctrl.palm_up is not None else 0.0):+.2f} "
                        f"pn={(('%+.2f,%+.2f,%+.2f' % ctrl.palm_n) if ctrl.palm_n else '-')} "
                        f"hl={hand_label or '-'} c2={ctrl.thumb_side:+.2f} "
                        f"o={ctrl.orient_state:+d} "
                        f"p3={(ctrl.pinch3 if ctrl.pinch3 is not None else -1.0):.2f} "
                        f"fe={(ctrl.finger_ext if ctrl.finger_ext is not None else -1.0):.2f} "
                        f"nc={ctrl.depth_cycles} ar={int(ctrl.depth_armed)} "
                        f"st={int(ctrl.orient_still)} wg={int(ctrl.wagging)} "
                        f"dv={(ctrl.orient_dev if ctrl.orient_dev is not None else 0.0):+.2f} "
                        f"sp={ctrl.sw_spread if ctrl.sw_spread is not None else -1:.2f} "
                        f"pose={ctrl.static_pose or '-'} "
                        f"rot={ctrl.rot_diag} "
                        f"thext={dist(p[4], p[2]) / sc:.2f} "
                        f"thdy={p[4][1] - p[2][1]:+.3f} "
                        f"thax={abs(p[4][1] - p[2][1]) / (abs(p[4][0] - p[2][0]) + 1e-6):.2f} "
                        f"lo={(ctrl.exc_low or 0.0):.2f} hm={hand_m:.2f}"
                    )
                    last_trace = now

                if args.verbose and now - last_echo > 2.0:
                    span = f"{p_lo:.2f}~{p_hi:.2f}" if p_hi > 0 else "-"
                    self._log(
                        f"[{time.strftime('%H:%M:%S')}] front={name or '-'}({bundle}) "
                        f"blocked={suppress} hand={state} pinch={ratio:.2f} range={span} "
                        f"scale={hand_scale:.3f} hand={hand_label or '-'} hm={'%.2fm' % hand_m if hand_m else '-'} "
                        f"curl={ctrl.curled} idx={ctrl.idx:.2f} "
                        f"p3={(ctrl.pinch3 if ctrl.pinch3 is not None else -1):.2f} "
                        f"pu={(ctrl.palm_up if ctrl.palm_up is not None else 0.0):+.2f} "
                        f"o={ctrl.orient_state:+d} "
                        f"f4={int(ctrl.four_until > now)} "
                        f"fe={(ctrl.finger_ext if ctrl.finger_ext is not None else -1):.2f} "
                        f"nc={ctrl.depth_cycles} "
                        f"dv={(ctrl.orient_dev if ctrl.orient_dev is not None else 0.0):+.2f} "
                        f"sp={(ctrl.sw_spread if ctrl.sw_spread is not None else -1):.2f} "
                        f"gp={(ctrl.sw_gap if ctrl.sw_gap is not None else -1):.2f} "
                        f"sw={ctrl.sw_diag or '-'} "
                        f"sa={int(swipe_active)} lift={lift:.2f} bg={'%.2fm' % bg_m if bg_m else '-'} "
                        f"gate={gate_txt} near={dn:.0f}% close={dc:.0f}% centerValid={cv:.0f}%"
                    )
                    last_echo = now
                    p_lo, p_hi = 1e9, 0.0

                if args.debug and debug_ok:
                    try:
                        disp = cv2.flip(frame, 1)
                        z = self._zone
                        if z:
                            hw, hh = frame.shape[1], frame.shape[0]
                            cv2.rectangle(
                                disp,
                                (int((1.0 - z["x1"]) * hw), int(z["y0"] * hh)),
                                (int((1.0 - z["x0"]) * hw), int(z["y1"] * hh)),
                                (0, 255, 255), 2)
                        if lm is not None:
                            draw_hand(disp, lm)
                        cv2.putText(
                            disp, f"{state}  hand={hand_label or '-'}  d={'%.2fm' % hand_m if hand_m else '-'}  pinch={ratio:.2f}  curl={ctrl.curled}",
                            (12, 26),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 0, 255), 2, cv2.LINE_AA)
                        cv2.putText(disp, f"{name or bundle}  {fps_txt:.0f}fps  scale={hand_scale:.2f}", (12, 54),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 255), 2, cv2.LINE_AA)
                        gate_col = (0, 0, 255) if gate_txt in ("ABSENT", "COVER") else (0, 200, 0)
                        cv2.putText(disp, f"depth {gate_txt}  cValid={cv:.0f}% near={dn:.0f}% close={dc:.0f}%",
                                    (12, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.55, gate_col, 2, cv2.LINE_AA)
                        cv2.putText(disp, f"lift={lift:.2f}  swipe={'ON' if swipe_active else 'OFF'}",
                                    (12, 106), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                                    (0, 200, 0) if swipe_active else (0, 140, 255), 2, cv2.LINE_AA)
                        cv2.imshow("GestureGallery", disp)
                        if cv2.waitKey(1) & 0xFF == 27:
                            break
                    except cv2.error as e:
                        # 菜单栏 App 里引擎跑在后台线程，macOS 高窗会抛 C++ 异常；
                        # 调试窗失败就别拖垮手势，降级为只打印日志。
                        debug_ok = False
                        self._log(f"调试窗不可用，已关闭（{e}）。可在终端直接跑 gesture_daemon.py --debug。")
                prev_t = now
        except KeyboardInterrupt:
            pass
        except Exception as exc:  # 摄像头被拔、MediaPipe 崩溃等：留下错误给 GUI 显示
            self._log(f"引擎异常退出：{exc}")
            with self._lock:
                self.status["error"] = str(exc)
        finally:
            self.shutdown()
        return 0

    def _emit(self, event, profile, target, note=""):
        """唯一的注入出口：二次前台校验 -> 取动作 -> 兜异常 -> 统一日志。

        为什么要在注入前再查一次前台：轮询每 0.5s 一次，这半秒里用户点一下
        终端就够了，而终端是唯一"绝对不能喂按键"的目标。查询走 actions 的
        缓存（asn 不变时不 fork 子进程），代价可以忽略。
        """
        action = (profile or {}).get(event, {"type": "none"})
        stamp = time.strftime("%H:%M:%S")
        if not isinstance(action, dict) or action.get("type", "none") == "none":
            # 该 App 关掉了这个动作。以前这里照打一行 INJECT，看起来像注入过了。
            now = time.monotonic()
            if now - self._noop_at.get(event, 0.0) > 3.0:
                self._noop_at[event] = now
                self._log(f"[{stamp}] NOOP   {event:8s} -> {target}（该 App 未配置此动作）")
            return False
        if self.inject:
            cur_bundle, cur_name = frontmost_app()
            if cur_bundle != self._last_focus[0]:
                was = self._last_focus[1] or self._last_focus[0] or "-"
                self._log(f"[{stamp}] DROP   {event:8s} 前台已变：{was} -> "
                          f"{cur_name or cur_bundle or '-'}，本批事件作废")
                return False
            try:
                run_action(action)
            except Exception as exc:  # 配置错字 / 键名不在表里：记一笔，别拆掉引擎
                self._log(f"[{stamp}] FAIL   {event:8s} 注入失败：{exc}")
                return False
        tag = "INJECT" if self.inject else "DRY"
        self._log(f"[{stamp}] {tag:6s} {event:8s} -> {target}{note}")
        return True

    def _log(self, msg):
        with self._lock:
            self.status["event"] = msg
        try:
            self.log(msg)
        except Exception:
            pass


def build_parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inject", action="store_true", help="真正发送按键/滚轮（不加则只识别不注入）")
    ap.add_argument("--debug", action="store_true", help="显示调试窗口（会抢焦点）")
    ap.add_argument("--camera", type=int, default=0)
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--complexity", type=int, default=0)
    ap.add_argument("--activate", default=None, help="启动时激活指定 App，如 Preview")
    ap.add_argument("--allow-terminal", action="store_true", help="允许在终端里注入（调试用）")
    ap.add_argument("--verbose", action="store_true", help="每 2 秒打印当前前台与拦截状态")
    ap.add_argument("--record-landmarks", default="", metavar="DIR",
                    help="把喂给状态机的关键点与事件录成 JSONL 到 DIR（供 tests/replay.py 回放）")
    ap.add_argument("--record-labels", default="", metavar="FILE",
                    help="补录用：这个文件里写姿势名，引擎每 0.2 秒看一次并打标签"
                         "（配合 tools/record_gestures.py）")
    ap.add_argument("--trace-hand", action="store_true",
                    help="诊断：每 0.5 秒打印手部关键点比例（区分捏合/握拳）")
    ap.add_argument("--zoom-open", type=float, default=None,
                    help="大幅张开到该比例触发放大（默认取 profiles.json 的 gestures.zoom_open）")
    ap.add_argument("--zoom-close", type=float, default=None,
                    help="（已废弃，不再生效；保留只是为不打断旧启动脚本）")
    ap.add_argument("--zoom-out-peak", type=float, default=None,
                    help="缩小的相对幅度（默认取 profiles.json 的 gestures.zoom_out_peak）")
    ap.add_argument("--zoom-gap", type=float, default=None,
                    help="缩放事件最小间隔秒（默认取 gestures.zoom_gap）")
    ap.add_argument("--pan-gain", type=float, default=None, help="平移增益，覆盖 profiles.json")
    ap.add_argument("--pan-smooth", type=float, default=None,
                    help="平移平滑系数（默认取 gestures.pan_smooth）")
    ap.add_argument("--pan-deadzone", type=float, default=None,
                    help="平移死区（默认取 gestures.pan_deadzone）")
    ap.add_argument("--min-hand", type=float, default=None,
                    help="掌心尺寸下限（默认取 gestures.min_hand）")
    ap.add_argument("--hand", choices=["any", "left", "right"], default="right",
                    help="只用哪只手（按 MediaPipe 左右标签）；默认 right")
    ap.add_argument("--hand-swap", action="store_true",
                    help="翻转左右标记（MediaPipe 对非镜像输入可能标反）")
    ap.add_argument("--depth-gate", action="store_true",
                    help="用 Astra Pro 真深度做在场门控：人不在工作区(40–120cm)时暂停注入")
    ap.add_argument("--hand-min-m", type=float, default=None,
                    help="手距下限（米）（默认取 gestures.hand_min_m）")
    ap.add_argument("--hand-max-m", type=float, default=None,
                    help="手距上限（米）（默认取 gestures.hand_max_m）")
    ap.add_argument("--cover-pause-m", type=float, default=None,
                    help="手贴近镜头到这个距离（米）以内即挂起注入（默认取 gestures.cover_pause_m）")
    ap.add_argument("--no-face-guard", action="store_true",
                    help="关闭人脸区域屏蔽（手碰到脸后脸被误识别为手的兜底）")
    ap.add_argument("--swipe-lift", type=float, default=0.10,
                    help="空间激活层：手要比静息高度抬高这么多（归一化画高）才允许翻页（默认 0.10）")
    ap.add_argument("--no-swipe-gate", action="store_true",
                    help="关闭空间激活层，翻页只看手型和挥动")
    ap.add_argument("--depth-present-min", type=float, default=None,
                    help="在场占比阈值%%，低于即判人不在场（默认取 gestures.depth_present_min）")
    ap.add_argument("--depth-hysteresis", type=float, default=None,
                    help="滞回百分点（默认取 gestures.depth_hysteresis）")
    ap.add_argument("--depth-center-min", type=float, default=None,
                    help="（已废弃，仅保留兼容）")
    ap.add_argument("--depth-close", type=float, default=None,
                    help="（已废弃，仅保留兼容）")
    ap.add_argument("--depth-py", default="",
                    help="深度子进程解释器，默认 astra_depth/.venv/bin/python")
    ap.add_argument("--depth-script", default="",
                    help="深度脚本，默认 astra_depth/astra_depth.py")
    ap.set_defaults(inject=False)
    return ap


def main():
    import faulthandler
    faulthandler.enable()
    args = build_parser().parse_args()
    ok, why = acquire_single_instance()
    if not ok:
        print("已有 GestureGallery 实例在运行（或锁文件无法创建）：", why, flush=True)
        return 3
    engine = Engine(args)
    code = 0
    try:
        code = engine.run()
    except KeyboardInterrupt:
        pass
    finally:
        engine.shutdown()
    return code


if __name__ == "__main__":
    sys.exit(main())
