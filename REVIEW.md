# GestureGallery 外部评审材料（2026-11-23，已过期）

> ⚠️ **已被 [`REVIEW-2026-11-27.md`](REVIEW-2026-11-27.md) 取代，请以新文件为准。**
> 本文写于 2026-11-23，行数与结论均已过期（`gesture_daemon.py` 当时 978 行，现 2,331 行；配置已支持 2 秒热加载、已加操作区标定与单实例锁）。保留本文仅作历史对照。

> 面向外部评审者：本文描述项目**当时**的真实状态（2026-11-23），用于评估设计、代码与可维护性，并给出改进建议。

---

## 1. 项目定位

用普通 RGB 摄像头 + 手势识别，**无接触地控制当前最前台 macOS App**：缩放、翻页、平移。

- 硬件：Orbbec Astra Pro（UVC 彩色 640×480/30fps + 红外深度）
- 识别：MediaPipe Hands（彩色流，单手）
- 注入：Quartz `CGEvent` 模拟按键 / 滚轮 / 拖动（需辅助功能权限）
- 形态：菜单栏 App（PyInstaller 打包），也可从终端运行

**能力边界（重要）**：macOS 无公开 API 伪造触控板原生捏合手势，所以"缩放"实际被翻译成目标 App 的**快捷键或滚轮**。对预览 / PS / 浏览器有效，对只认原生手势的 App 无效。这不是 bug，是系统限制。

---

## 2. 代码结构

| 文件 | 行数 | 职责 |
|---|---:|---|
| `gesture_daemon.py` | 978 | 手势状态机 `Controller`、采集循环 `Engine`、CLI 参数 |
| `actions.py` | 259 | 前台 App 检测、权限检查、按键 / 滚轮 / 拖动注入 |
| `menubar_app.py` | 441 | AppKit 菜单栏、设置窗、打包入口 |
| `depth_gate.py` | 140 | 深度门控：管理独立子进程、读 JSON 行 |
| `astra_depth/astra_depth.py` | 163 | 深度子进程（OpenNI2 专用 venv） |
| `profiles.json` | — | 按 bundle ID 的动作映射与参数 |

运行时分层：

```
摄像头(OpenCV) ─┐
                ├─> MediaPipe Hands ─> Controller(状态机) ─> Engine 派发 ─> actions.run_action
深度子进程 ─────┘         (JSON 距离)                              │
                                                                   └─> Quartz CGEvent
```

**线程模型**：
- 主线程：`NSApplication` 事件循环（菜单栏、定时器）
- 引擎线程：`Engine.run()` 采集 + 识别 + 注入，约 30fps
- 深度线程：`DepthGate._read()` 读子进程 stdout
- 深度子进程：独立进程 + 独立 venv（**OpenNI2 绝不 import 进主进程**，避免 USB 状态污染主业务）

---

## 3. 手势与判据（当前实现）

状态机优先级固定为 **FIST → PINCH → PALM**。

### 3.1 捏合缩放（cycle，而非单帧）
`pinch_ratio = 拇指食指距离 / 掌心尺寸`，EMA 平滑（α=0.35）。
- **放大一步**：捏住后拇指食指越过 `--zoom-open`(0.50) 并保持 0.35s
- **缩小一步**：捏住 → 小幅张开(≥0.30 但 <open) → 再捏回 `--zoom-close`(0.26) 以下稳住 0.10s
- 大幅张开后松手 = 收手，不触发缩小
- 关键区分：用**食指朝前伸程度** `idx = dist(tip8,wrist)/palm` 而非蜷指数（握拳≈0.8、捏合≈1.6、张掌≈1.8；阈值 `FIST_IDX=1.15`）

### 3.2 挥动翻页（手型定方向、动作只触发）
- **指尖朝上 = 上一页；指尖朝下 = 下一页**；左右挥、上下挥都算一次
- 手型硬约束：手指向量需近似竖直（`|Δy| > |Δx|·1.2` 且 `|Δy| > 0.10`），横向"招手"不触发
- 触发条件：主轴位移 ≥0.10（归一化）、速度 ≥0.5/s、两次间隔 >1.0s
- 场景门控：profile 中 `next`/`prev` 都为 `none` 的 App（PS、CAD）整段跳过
- 方向反转：`swipe_orient_invert: true`

### 3.3 握拳平移
四指蜷起且食指收进掌根（`curled>=3 且 idx<1.15`）后移动手掌：
- 起拖需移动 ≥0.03 且保持 0.12s；低通平滑（0.12）+ 死区（0.0025）+ 跳变丢弃
- 松拳结束；换焦点自动结束，避免鼠标键卡住
- 平移方式由 profile `pan` 决定：`scroll`（滚轮）或 `drag`（空格/中键拖动）

### 3.4 距离门控
- 深度子进程输出 32×24 粗网格；`hand_distance_m()` 取手部邻域 20 分位 = 真实米
- 手距在 `[0.30, 1.10]m` 外 → 该手不参与操作；同时用于"人在不在场"
- 无深度时退回 `near_pct` 面积占比 + 滞回

### 3.5 用哪只手
- 菜单栏可选 **自动 / 左手 / 右手**；选定后另一只手**不参与手势、也不更新距离显示**
- 提供「翻转左右手标记」兜底（MediaPipe 对非镜像输入可能左右反标）

---

## 4. 配置系统

- 打包版读取 `~/Library/Application Support/GestureGallery/profiles.json`（首次启动从包内复制）
- 源码运行读取项目内 `profiles.json`
- **只在启动时读一次**：改动作映射需重启 App（不需重新打包）
- 匹配顺序：bundle ID → `by_name` → `default`

当前关键映射：

| App | 缩放 | 上一页 / 下一页 | 平移 |
|---|---|---|---|
| 预览 | `Cmd +/-` | `Page Up / Page Down` | 滚轮 |
| Safari/Chrome/Edge/Firefox/Arc | `Cmd +/-` | `Page Up / Page Down` | 滚轮 |
| Photoshop | `Cmd +/-` | 关闭 | 空格+拖动 |
| CAD快速看图 | 滚轮 ±3 | 关闭 | 空格+拖动 |
| default | `Cmd +/-` | `← / →` | 滚轮 |

---

## 5. 打包与权限

- `build_app.sh`：先用 `astra_depth/.venv` 打 **onedir** 深度 worker，再用 `build_app.spec` 打主 App，把 worker 整目录作为 datas 嵌入
- 运行期 worker 路径：`sys._MEIPASS/astra_depth_worker/astra_depth_worker`
- **onedir 的意义**：dylib 路径稳定，macOS 签名校验一次即缓存；深度首帧实测 **0.5s**（onefile 约 8.6s）
- **ad-hoc 签名**：每次重新打包 cdhash 变化 → 摄像头与辅助功能授权失效，需 `tccutil reset` 后重新勾选
- 日志：`~/Library/Logs/GestureGallery.log`
- 自检：`GestureGallery.app/Contents/MacOS/GestureGallery --selftest` / `--depth-probe`

---

## 6. 安全与健壮性设计

- 前台是终端 / iTerm / VSCode / Xcode 时**默认不注入**（防误敲命令）
- 深度 / 摄像头中断时**降级而非崩溃**：无深度则退回面积门控，无画面则重试
- 深度子进程崩溃不影响主进程：`_running=False`，可重新 start
- 平移期间换焦点 / 手消失 / 暂停 → 强制结束拖动，避免鼠标键卡住
- 全程本地处理，无网络请求

---

## 7. 已知限制与风险（希望评审重点关注）

1. **误判**：挥动靠阈值与手型约束，仍可能被大幅日常动作触发；捏合与握拳靠 `idx` 区分，换摄像头/手势习惯变化时阈值可能失效（历史踩过）。
2. **左右手标签**：MediaPipe 在非镜像输入下可能左右反标，已提供「翻转」开关，但属人工兜底。
3. **ad-hoc 签名体验差**：每次打包都需重新授权，分发/更新成本高；长期应换固定开发者证书。
4. **配置只在启动时加载**：运行中修改 `profiles.json` 不生效。
5. **单实例假设**：同时运行两个实例会抢摄像头，且不同 cdhash 会导致权限表现不一致（已踩坑）。
6. **调试窗口限制**：`cv2.imshow` 在后台线程会抛 "unknown C++ exception"，菜单栏版已 try/except 降级；调试需终端直跑 `--debug`。
7. **性能**：30fps 下单线程串行做采集 + MediaPipe + 注入；高分辨率或低端机可能掉帧。
8. **测试覆盖**：目前只有 `--selftest` / `--depth-probe` 冒烟检查，无自动化手势判定测试。
9. **README 漂移**：README 仍描述旧版（左右挥、`--min-hand` 门控），与当前实现不一致，待整理。

---

## 8. 建议的评审问题

1. 状态机（FIST/PINCH/PALM + cycle 缩放）是否应拆分为可单元测试的纯函数？
2. 挥动的阈值与手型约束应如何参数化，才能跨摄像头/跨用户自适应？
3. 左右手判定是否应改为用户在设置里显式标定一次（而非运行时猜测 + 翻转开关）？
4. 打包签名策略：固定证书 vs 公证（notarization）的取舍？
5. 注入层是否需要"安全闸"（例如全局快捷键一键禁用、注入前二次确认）？
6. 配置热加载是否值得做（监听文件变更）？
7. 是否需要把深度门控与手势识别进一步解耦成插件，以便替换识别后端？

---

## 9. 运行与复现

```bash
cd ~/Developers/GestureGallery

# 终端调试（不出手）
.venv/bin/python gesture_daemon.py --debug

# 菜单栏（默认注入）
.venv/bin/python menubar_app.py --verbose

# 打包
./build_app.sh
```

日志关键字段（`--verbose`）：`hand=` 手势状态、`hm=` 手距、`curl= / idx=` 手型指标、`sw=` 挥动诊断（`N!`=下页、`P!`=上页、`Ox`=被手型约束拒绝）、`gate=` 深度门控状态。
