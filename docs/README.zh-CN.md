# GestureGallery

用摄像头手势控制当前最前台 App：捏合缩放、挥手翻页、握拳平移。

- 摄像头：Astra Pro（UVC 彩色流，640×480 / 30fps + 红外深度）
- 识别：MediaPipe Hands（彩色流，单手）
- 注入：Quartz CGEvent（按键 / 滚轮 / 拖动），需要辅助功能权限
- 深度：可选门控（判断人在不在工作区、手距是否在范围），OpenNI2 跑在独立子进程/独立 venv

**给使用者看的说明书：[`docs/使用说明.md`](docs/使用说明.md)**（菜单每一项的含义、7 个参数、三个手势怎么比划、各 App 支持情况、常见问题）。

## 已装环境

```bash
cd ~/Developers/GestureGallery
.venv/bin/python -V          # 3.11
```

主环境依赖：`mediapipe==0.10.21`、`opencv-contrib-python`、`pyobjc-framework-{Quartz,Cocoa,ApplicationServices}`。
深度子进程用 `astra_depth/.venv`（`openni==2.3.0`），与主环境解耦。

## 权限

- **摄像头**：首次运行会弹窗允许。
- **辅助功能**：系统设置 → 隐私与安全性 → **辅助功能**，勾选运行程序（终端版勾终端；打包版勾 GestureGallery）。
- 注意「设备控制/输入监控」等其它面板**不能替代**辅助功能。

源码从终端跑时权限归属**终端**；打包版归属 **GestureGallery.app**，是两套，别混。
Cherry Studio 开了 Hardened Runtime 且无摄像头 entitlement，在它里面跑读不到画面。

## 运行

```bash
cd ~/Developers/GestureGallery

# 1) 只识别，不出手（先调手势）
.venv/bin/python gesture_daemon.py --debug

# 2) 正式注入：启动时自动把预览提到前台
.venv/bin/python gesture_daemon.py --inject --activate Preview

# 3) 想手动切焦点也行，启动后点一下目标 App
.venv/bin/python gesture_daemon.py --inject
```

注意：`--debug` 的预览窗会抢焦点，注入的按键会发给预览窗本身。**调手势用 `--debug`，实际控制用无窗口的 `--inject`**。

前台是终端 / iTerm / VSCode / Xcode 时默认**不注入**（避免误触命令和代码），日志会打印 `SKIP 前台=终端(...)`。确实要在终端里调试时加 `--allow-terminal`。焦点每 0.5 s 检测一次，切到目标 App 后自动恢复注入。

### 菜单栏 App（推荐）

```bash
.venv/bin/python menubar_app.py            # 默认注入
.venv/bin/python menubar_app.py --dry      # 只识别不注入
```

菜单栏「手势」里可看：前台 App、手势状态、手距、pinch、抬起高度；可操作：

- 暂停 / 恢复、开关注入、开关深度门控
- **用哪只手**：右手（默认）/ 左手 / 自动（选定后另一只手不参与手势、也不更新距离）
- **翻转左右手标记**（MediaPipe 对非镜像输入可能左右反标）
- **全局快捷键 `Cmd+Shift+G`**：一键暂停 / 恢复注入（全局监听需辅助功能权限）
- **手势速查**：按当前 `swipe_by` 生成说明（不用再翻文档，而文档以前写的是另一套手势）
- 打开设置（实时调阈值、增益、平滑、死区、距离门控；**改完写回 profiles.json，重启保留**）
- 重新启动引擎、退出

注意：终端版权限归属启动它的终端，**终端不能关**；关终端会退出程序。

### 打包成独立 App

```bash
cd ~/Developers/GestureGallery
./build_app.sh                    # 约 1 分钟，产出约 280 MB
cp -R dist/GestureGallery.app /Applications/
open /Applications/GestureGallery.app
```

打包要点：
- 深度 worker 用 **onedir** 打包后整目录嵌入 bundle（`Contents/Resources/astra_depth_worker/`）。
  首次帧实测约 **0.5 s**（onefile 每次冷启动约 8 s，已弃用）。
- 默认是 **ad-hoc 签名**：每次重新打包 cdhash 变化，**摄像头与辅助功能都要重新授权**。
- 装好后**不要挪动路径**，权限与路径绑定。

#### 体积（2026-11-25 实测）

默认包 **577 MB**，几乎全是被 `collect_all("mediapipe")` 顺带收进来的无关依赖：

| 项 | 体积 | 说明 |
|---|---|---|
| jaxlib | 239 MB | 单个 236 MB dylib，手势路径完全不用 |
| opencv（cv2） | 107 MB | 44 MB `.so` + 63 MB ffmpeg 动态库；摄像头采集用不到 ffmpeg |
| numpy | 32 MB | 必需 |
| scipy | 37 MB | 不用 |
| mediapipe | 35 MB + 模型 28 MB | 只有 lite 手部模型 ~4 MB 在用（`--complexity` 默认 0） |
| astra_depth_worker | 28 MB | 必需（含 openni） |

只在 spec 里加 `excludes=["jax","jaxlib","scipy","sentencepiece","sounddevice","torch","torchvision"]`
实测 **577 → 281 MB**，`--selftest` 通过。再往下：剪掉不用的 tflite 模型约 −17 MB；
cv2 的 ffmpeg 库可再省 60 MB 左右，但要先确认不读视频文件。**注意：换签名要重新授权摄像头/辅助功能。**

#### 用固定证书避免重打包掉权限（推荐）

一次性生成本地自签名证书：

```bash
./tools/make_signing_cert.sh        # 生成并导入 "GestureGallery Local Signing"
```

之后打包时指定证书名：

```bash
GG_SIGN_IDENTITY="GestureGallery Local Signing" ./build_app.sh
```

同一证书签出的包，重新打包后 TCC 授权通常能保留，无需每次重新勾选。
首次切换到该证书时仍需重新授权一次。

首次启动：

1. 弹窗允许 **摄像头**。
2. 系统设置 → 隐私与安全性 → **辅助功能**，勾选 GestureGallery；勾完在菜单栏点「重新启动引擎」。

打包版配置和日志：

- 配置：`~/Library/Application Support/GestureGallery/profiles.json`（首次启动生成，可直接编辑；**约 2 秒内自动热加载**，语法错误会保留旧配置并写日志）
- 日志：`~/Library/Logs/GestureGallery.log`
- 自检：`dist/GestureGallery.app/Contents/MacOS/GestureGallery --selftest`
- 深度接线：`dist/GestureGallery.app/Contents/MacOS/GestureGallery --depth-probe`

### 推荐跑法：后台运行，把焦点让给目标 App

```bash
.venv/bin/python gesture_daemon.py --inject --activate Preview > /tmp/gesture.log 2>&1 &
disown
tail -f /tmp/gesture.log     # 只读日志、不抢焦点
pkill -f gesture_daemon.py   # 停止
```

切回终端窗口敲字时终端又成前台，会开始 SKIP，这是预期行为。

`--activate` 先试 AppKit，再退 `osascript`，最后 `open -b`。macOS 会节流后台进程抢焦点，**最稳是启动后手动点一下目标 App**。

其他参数：`--camera 0`、`--width 640`、`--height 480`、`--fps 30`、`--complexity 0`、`--hand any|left|right`、`--hand-swap`、`--hand-min-m 0.35`、`--hand-max-m 1.00`、`--cover-pause-m 0.30`、`--no-face-guard`、`--zoom-out-peak 0.10`（缩小的相对幅度）、`--record-landmarks DIR`（录关键点，见下）。
`--swipe-lift` / `--no-swipe-gate` / `--zoom-close` 仍能传，但已不生效。

## 手势

| 动作 | 触发 |
|---|---|
| 放大 | 捏住后拇指与食指**大幅**张开（越过 `--zoom-open`）并保持 0.35 s |
| 缩小 | 捏住 → **小幅**张开（约 0.3~0.4）→ 再捏回去；大幅张开后松手不算 |
| 全屏 / 退出全屏 | **拇指朝上**（其余四指蜷起），保持约 0.5 s → `⌃⌘F` |
| 关闭窗口 | **V**（食指中指伸直并分开），保持约 0.5 s → `⌘W` |
| 上一页 / 下一页 | 见下（由 `swipe_by` 决定，是三套之一） |
| 平移 | 四指蜷起握拳，握拳后移动手掌（左右/上下） |

**翻页有三套实现，`profiles.json` 的 `swipe_by` 选一套**（当前仓库里每个 App 段都是 `orient`）：

| `swipe_by` | 上一页 | 下一页 |
|---|---|---|
| `orient`（当前） | **掌心转向镜头**（像要按手印，手背朝自己），四指前后屈伸往返 ≥2 次后停住 | **手背转向镜头**（掌心朝桌面），同样做 |
| `fingers`（代码默认） | 竖食指（其余三指收起），挥一次或点一下 | 竖食指 + 中指并拢，同样做 |
| `palm`（旧版） | 平掌四指并拢，指尖朝上挥 | 平掌四指并拢，指尖朝下挥 |

三套都不看"左右挥"，横向招手不触发。只在配置了 `next`/`prev` 的 App 中识别
（PS / CAD 关闭了翻页的段会被整段跳过）。

共同判据（`fingers` / `palm` 的挥动部分）：幅度 ≥0.018、速度 ≥0.12 画面高/秒、
方向直（净位移/路径 ≥0.65）、两次间隔 >0.6 s。慢速漂移不算挥动。

- **空间激活层**（手要抬离静息位置约 10% 画高才允许翻页）：**默认关闭**。要开就在
  菜单里点「翻页激活层（手需抬起）」，重启不保留（命令行没有开它的开关，
  `--no-swipe-gate` 是历史遗留的无效参数）。
- 方向反了：`profiles.json` 里 `swipe_orient_invert: true`（只影响 `orient` 模式）。

### 静态手势（全屏 / 关闭）

两个"摆好别动"的手势，判据是**持握 0.5 秒 + 手要稳**（保持期间掌心抖动超过 5% 画高就重新计时），
松开后 0.35 秒才能再来一次 —— 不会因为一直举着而连发。

| 手型 | 动作 | 默认按键 | 判据（2026-11-29 真机语料 3882 帧标定） |
|---|---|---|---|
| 拇指朝上（四指蜷起、拇指竖直伸出） | 全屏 / 退出全屏 | `⌃⌘F` | 四指 3D 伸展度 <0.92；拇指外伸 `thext` ≥0.95（竖拇指 1.08~1.50，握拳 0.54~0.69）；`\|dy\|/\|dx\| ≥1.5` |
| V（食指中指伸直**并分开**） | 关闭窗口 | `⌘W` | 食指/中指伸展 ≥1.15、无名指小指 <1.10；张开 `gap` ≥0.22（V 中位 0.51，两指并拢最大 0.15） |
| 拇指朝上后**手腕转成水平**（拇指仍伸着） | 视频全屏 / 退出 | `f`（可改双击） | 见下：旋转时拇指始终伸着，只有方向变 |
| 拇指朝下 | *（保留，未分配）* | — | 朝下时拇指伸得没那么远，单独用 0.62 的下限 |

**手腕旋转（视频全屏）**：浏览器里有两层全屏——窗口全屏（`⌃⌘F`）和视频全屏（站点自己的，
YouTube/Vimeo/B 站是 `f`，通用 HTML5 是双击画面）。所以：先做拇指朝上进窗口全屏，
再**把手腕整体转成水平**（拇指仍伸着，只是从"竖直往上"变成"横着指"），触发视频全屏。

为什么用旋转而不是"把拇指扣回掌心"：扣拇指时拇指外伸量 `thext` 只掉到 0.66~1.08，
和"做完手势自然收手"完全重叠（真机实测），分不开；而**旋转时 `thext` 始终 ≥1.0，
变的只是方向**（`|dy|/|dx|` 从 3 掉到 0.5 以下），两个信号正交。另加一条：旋转期间
手腕位移必须 <5% 画高（超过就是在移动手，不是原地转）。

想换成双击（适用于没有 `f` 绑定的播放器）：

```json
"video_fullscreen": {"type": "click", "count": 2}
```

> **为什么不用 `idx`**：竖拇指时手掌转成侧向，2D 的 `idx` 会被投影放大到 1.48~2.03
> （旧阈值 1.15 通过 0/180 帧）——这就是第一版"时而有效"的真正原因。握拳同理
> （真机 1.23~1.37），现在两者都改用 3D 伸展度。

真机上误触时最先调这两个旋钮（写在 `profiles.json` 的 `gestures` 节）：
`static_hold`（持握时长，默认 0.50 s，调大更难触发）和 `victory_gap`（多张开才算 V，默认 0.22）。

**一次保持只发一次**：触发后有 2.5 秒硬冷却，且手型必须真的消失 1 秒才算新的一次。
这两个数字是踩出来的——早期版本保持 V 十几秒会连关 5 个窗口。

映射写在 `profiles.json` 各 App 段（或 preset）的 `fullscreen` / `close` 里，
不支持的 App 写 `{"type": "none"}` 即可（Cherry Studio 这类打字场景默认就是关的）。

> **不给 `⌘Q`**：关闭窗口走 `⌘W`，有未保存内容时 App 会自己弹存盘提示，还能后悔；
> 直接退出 App 的手势代价太大，不做。

握拳平移：握拳后**先在原位稳住 0.2 s**，再移动一点（约屏宽 3%）才真正按下，避免误触；松开拳头结束拖动；松手后 0.5 s 内不会再次起拖。

### 双手同框 = 全部静默

两只手**凑在一起**时，**不产生任何动作**（另一只手扶眼镜、端杯子、指屏幕都不会误触）。
判定用**掌心尺寸归一化**的距离，也就是"两只手相距几个手掌宽"：

- 两只手都够大（掌心达到 `min_hand`），背景里被误检的小手不算；
- 相距 ≤ `two_hand_gap`（默认 **2.5 个掌宽**）才算"凑在一起"。

之所以不用画面像素距离：手离镜头近时同样的实际间距在画面里更大，阈值会随距离失效。
除以掌心尺寸后，"15cm 的手间距"无论远近都是 1.25 个掌宽。一手扶桌面、一手操作通常 >4 个掌宽，
所以不会被误静默。拿开一只或分开立刻恢复。菜单栏显示「手势 双手」。

### 垂直运动闸（抬手不误触发）

手明显上下移动（抬离桌面、举到空中、放回来）时，摄像头画面里的手指会被运动模糊糊成一团，MediaPipe 常把它误读成“捏合”或“握拳”。闸门跟踪腕部的垂直速度，超过约 **0.30 画面高/秒** 就：

- 暂停捏合判定并清掉半截开合周期 —— **抬起手不会触发放大/缩小**；
- 不认握拳 —— **抬起手不会起拖平移**；
- 挥动翻页照常识别，所以“抬手 + 挥手”还是能翻页。

打字、捏着缩放时的轻微上下漂移（通常 <0.15/秒）不受影响。

### 距离门控（只认近处的手）

- 深度子进程有显式状态（`off / starting / on / failed`）：崩了会记原因（含 exit code）、
  按 5→10→30 秒退避重启三次，界面显示「无深度」而不是「范围外」。
- 深度子进程输出 32×24 粗网格，用手部邻域 20 分位得到**真实手距（米）**。
- 手距在 `[0.35, 1.00] m` 外的手不参与操作；同时用于"人在不在工作区"（人离开自动暂停注入）。
- **近场遮挡即静默**：手伸进 `0.30 m` 以内（`--cover-pause-m`）会挂起全部注入，状态栏显示「遮挡」；退开自动恢复。用于手捂镜头、临时离开。
- 无深度数据时退回彩色画面面积占比（`--depth-present-min` + 滞回）。
- 想严格只用某只手：菜单栏选「用哪只手」→ 左手/右手，另一只手从此不更新距离、也不触发手势。

旧版靠掌心大小 `--min-hand` 过滤远处的手，现仍保留，但已不是主要手段。

### 防误识别（手碰脸后脸被当成手）

MediaPipe 在手只做 ROI 局部追踪，手离开脸后追踪框会残留脸部并强行拟合骨架。三重加固：

- 追踪置信度调到 `min_detection=0.7` / `min_tracking=0.75`，手离开脸时更果断重置。
- **掌心尺度突变熔断**：单帧掌心尺寸变化超过 40% 直接丢弃该帧并复位手势状态。
- **人脸屏蔽**：每 10 帧跑一次轻量人脸检测，框外扩 15%；手中心（landmark 9）落进人脸框的帧整体丢弃，不注入。用 `--no-face-guard` 可关闭。

### 平移配置 `pan`

| 类型 | 写法 | 适用 |
|---|---|---|
| 滚轮平移 | `{"type": "scroll", "gain": 1.2}` | 预览 / 浏览器（缩放后滚动即平移） |
| 按键+拖动 | `{"type": "drag", "mods": ["space"], "button": "left", "gain": 1.2}` | Photoshop / CAD（空格是抓手工具） |

- `gain` 越大，同样的手部移动平移得越远。
- `invert: true` 反向。
- CAD 若不认空格+拖动，可试 `{"type": "drag", "button": "middle"}`（中键拖动）。

## App 配置

`profiles.json` 按 bundle ID 匹配，匹配不到再用 `by_name` 的应用名，最后落到 `default`。

| App | 缩放 | 上一页 / 下一页 | 平移 |
|---|---|---|---|
| 预览 `com.apple.Preview` | `Cmd +/-` | `Page Up / Page Down` | 滚轮 |
| Safari/Chrome/Edge/Firefox/Arc | `Cmd +/-` | `Page Up / Page Down` | 滚轮 |
| Cherry Studio `com.kangfenmao.CherryStudio` | 关闭 | 关闭 | 关闭 |
| Photoshop `com.adobe.Photoshop` | `Cmd +/-` | 关闭 | 空格+拖动 |
| CAD快速看图 `com.glodonyuntu.cadreadermac` | 滚轮 ±3 | 关闭 | 空格+拖动（可换中键） |
| default（其它 App） | `Cmd +/-` | `← / →` | 滚轮 |

CAD 的滚轮方向如果反了，把 `zoom_in` / `zoom_out` 的 `lines` 正负对调。

**同一份配置用 `extends` 复用**：6 个查看器（预览 + 5 个浏览器）本来就一字不差，
现在各自只有一行。改一处，6 个 App 一起变。

```json
"presets": {
  "viewer": {"zoom_in": {"type": "key", "key": "+", "mods": ["cmd"]},
             "next": {"type": "key", "key": "pagedown"}, "...": "..."}
},
"apps": {
  "com.apple.Preview": {"extends": "viewer"},
  "com.apple.Safari": {"extends": "viewer"},
  "com.adobe.Photoshop": {"extends": "viewer", "pan": {"type": "drag", "mods": ["space"]}}
}
```

子段覆盖父段的同名键；成环或指向不存在的父段都会被告警并忽略继承。

### 手感参数（`gestures` 节）

缩放/平移/门控的各种阈值现在**也在 `profiles.json` 里**，菜单改完会写回文件：

```json
"gestures": {
  "zoom_open": 0.50, "zoom_out_peak": 0.10, "zoom_gap": 0.35,
  "pan_gain": 1.20, "pan_smooth": 0.12, "pan_deadzone": 0.0025,
  "min_hand": 0.08,
  "hand_min_m": 0.35, "hand_max_m": 1.00, "cover_pause_m": 0.30,
  "depth_present_min": 30.0, "depth_hysteresis": 5.0
}
```

三层优先级：**默认值 < `gestures` 节 < 命令行显式传入**。命令行的默认值都是"没传"，
所以启动脚本不会再把你调好的值覆盖回默认。越界的值会被告警并回落到默认值。

> 配置支持热加载：修改后约 2 秒内生效；JSON 写错会保留旧配置，不会让程序崩溃。
> 每个越界/拼错的键都会在日志里点名，不会静默失效。

> 单实例保护：重复启动会因 `app.lock` 文件锁直接退出，避免两个实例抢摄像头。

### 探测某个 App 的真实快捷键

```bash
.venv/bin/python tools/dump_menus.py
.venv/bin/python tools/dump_menus.py --all   # 含无快捷键的菜单项
```

输出的 `[mods+char]` 直接对应 `profiles.json` 里的 `key` 与 `mods`。

## 采集与离线标定（彩色 + 深度 + 红外）

先采、后标——采集阶段不做相机内部配准（Astra Pro 的 D2C 不可用，见项目笔记）。

### 标定采集：分段引导（推荐）

```bash
.venv/bin/python tools/guided_capture.py            # 默认 /tmp/calib_guided
```

脚本在**你的终端**里跑：它会先退出正在运行的 App，再让 App 打开摄像头，然后逐个提示
18 个动作（中央/四角、远近、绕竖轴、俯仰、绕光轴、斜置…）。**每个动作摆好后按回车**，
只录 1.6 秒这一段；全部做完会自动标定并重新拉起 App。

- 只负责提示和写控制文件，不碰摄像头——摄像头始终由 App 打开（终端没有 TCC 相机权限）。
- 某段帧数偏少会提示补采；`--hold 2.0` 可加长每段，`--limit N` 只做前 N 个。
- 底层的 App 侧开关是 `--capture-color DIR --control FILE --seconds 0`：控制文件写
  `rec <段号>` / `pause` / `quit`，`camera` 每帧检查一次，每帧记录带 `take` 段号。

### Phase 0 设备验收（一键）

```bash
.venv/bin/python tools/check_device.py          # 约 20s，需要 App 已安装
```

自动做完：静态检查（App 包、内参文件、worker venv、OpenNI2 产物）→ 退出运行中的 App →
拉起彩色流 → 并发起深度/红外 10Hz → 采集 8s → 分析配对与深度统计 → 打印 PASS/WARN/FAIL，
写 `report.txt` / `report.json`，**有 FAIL 时退出码 1**，最后重新拉起 App。
不需要棋盘格，人坐桌前正常场景即可（中央要有东西）。

### 场景采集：固定时长（做叠加图/深度核对用）

```bash
# 1) 先起彩色流（必须经 App 跑）；首次启动要约 16s 才开流
open -a /Applications/GestureGallery.app --args \
  --capture-color /tmp/calib/color --seconds 25
for i in $(seq 40); do grep -q "color opened" /tmp/calib/color/capture.log 2>/dev/null && break; sleep 0.5; done

# 2) 彩色流就绪后再起深度/红外（10Hz）
astra_depth/.venv/bin/python astra_depth/astra_depth.py \
  --save-ir /tmp/calib/ir --save-depth /tmp/calib/depth --save-hz 10 --seconds 20

# 3) 离线核对：配对 + 深度统计
.venv/bin/python tools/calib_rgbd.py pair --color /tmp/calib/color --depth /tmp/calib/depth --ir /tmp/calib/ir

# 4) 三联叠加图（左彩色 / 中深度 / 右混合）
.venv/bin/python tools/calib_rgbd.py overlay --color /tmp/calib/color --depth /tmp/calib/depth
```

要点：

- 采集分辨率固定 **640×480**，与引擎运行期一致；改分辨率标定内参就要重做。
- 两路是**两个 USB 设备**，时钟独立；`pair` 只在时间重叠窗口内评估错位。
- 有棋盘格时标彩色内参：`tools/calib_rgbd.py chess --color DIR` → `calib/color_intrinsics.json`
  （默认 9×6 内角点 / 25mm / k1k2 模型；自动去重、按直线度剔除坏视图，否则 RMS 会被过拟合拖到 1px）。
- 没有板子：`tools/make_chessboard.py` 生成 A4 横向 `tools/chessboard_9x6_25mm_A4.pdf`（9×6 内角点、25mm 方格），**打印必须选「实际大小 / 100%」**，别贴玻璃、别用光面纸（反光会毁角点）。
- 量"桌面 5mm 变化"是否可行：`tools/plane_probe.py capture --dir /tmp/plane` 拍静止平面（人别入画），再 `analyze --dir /tmp/plane`；`--range 500,800` 只看某段深度。实测口径见 `notes/projects/gesturegallery.md`：单像素不行，32px 补丁可以。

## 能力边界

macOS 没有公开 API 伪造触控板双指捏合，所以这里的“捏合缩放”是翻译成目标 App 的快捷键或滚轮，不是系统原生手势。对预览、Photoshop、浏览器足够；对只认原生手势的 App 可能无效。

## 故障

- **打不开摄像头**：权限没给；或有**另一个实例**在占用（检查是否同时开了 /Applications 版和终端版）。
- **菜单栏显示「手势 无深度」**：深度相机掉了（USB 松动、被别的程序占用、worker 崩了）。
  引擎会按 5 → 10 → 30 秒退避重启三次，日志在 `~/Library/Logs/GestureGallery-depth.log`。
  这也说明"没深度"和"人不在工作区"现在是两种显示，不会再把相机故障说成你坐得太远。
- **点「重新启动引擎」没反应 / 状态写「引擎没停下」**：引擎线程卡在摄像头读取里，3 秒没能退出。
  现在会明确拒绝重启并保留引用（旧行为会直接再起一个线程，两个线程抢同一个摄像头，
  画面卡死且更难恢复）。先退出 App 再打开。
- **退出后鼠标左键/空格像是一直按着**：正常路径不会了 —— 退出时先松开所有按住的东西
  （含 `Drag` 按住的空格），`actions.py` 里还有 `atexit` 兜底。真正的强杀（`kill -9`）仍无法补救，
  那种情况点一下鼠标左键即可恢复。
- **手势识别到了但 App 没反应**：辅助功能没勾（注意是"辅助功能"面板，不是设备控制/输入监控）；或目标 App 不在前台（看日志 `-> App`）。
- **浏览器翻页没反应**：浏览器已有 profile 映射 `Page Up/Page Down`；如果日志有 `INJECT` 但页面不动，检查映射是否被改回左右键。
- **误触发翻页**：手势判定更严了（指尖必须竖直、位移 ≥0.10、速度 ≥0.5/s、间隔 >1s）。仍误触就加大 `gesture_daemon.py` 里的 `0.10`/`0.5`。
- **挥动方向反了**：`swipe_orient_invert: true`。
- **选右手却没反应 / 左右反了**：勾菜单栏「翻转左右手标记」。
- **缩放手感（按"一次完整的开合周期"识别）**：捏住本身不触发。
  - **放大**：捏住后拇指食指越过 `--zoom-open`（默认 0.50）并保持 0.35 s，放大一步。
  - **缩小**：捏住后只**小幅**张开（比捏住时的最低点再张开约 0.10，`--zoom-out-peak`），停一下，再捏回原处并稳住 0.10 s，缩小一步。判据是相对幅度而不是绝对比值 —— 实测小幅捏合只张到 0.18~0.28，绝对阈值几乎够不着。
  - **大幅张开后松手不是缩小**——那只是收手。
  - `--zoom-gap`（默认 0.35 s）限制两拍间隔。握拳只用于平移。
- **握拳平移没反应**：确认至少三指蜷起，**且食指也收进掌根**；CAD 空格+拖动无效就换 `"button": "middle"`。
- **抬手/放下手时误放大、误缩小或画面被拖动**：垂直运动闸按腕部速度判断，默认 0.30 画面高/秒。抬得特别慢仍误触，就把 `gesture_daemon.py` 里的 `VERT_MOVE_SPEED` 调小（如 0.20）。
- **握拳时误放大 / 捏合没反应**：捏合只看拇指食指距离和**食指是否朝前伸**。加 `--debug` 看 `idx=`：握拳约 0.8、捏合约 1.6、张开掌约 1.8，可调 `FIST_IDX`（默认 1.15）。
- **平移方向反了**：`pan` 里加 `"invert": true`，或把 `gain` 调小。
- **平移时画面抖**：已默认平滑 + 死区 + 跳变丢弃；仍抖就降低 `--pan-smooth` 或 `--pan-gain`。
- **重新打包后权限失效**：ad-hoc 签名 cdhash 变化所致。重新授权：
  ```bash
  tccutil reset Accessibility com.leonquant.gesturegallery
  tccutil reset Camera com.leonquant.gesturegallery
  ```
- **松手后鼠标还按着**：进程被强杀才会发生；正常 `pkill` 前先松开拳头，或重启后点一下鼠标左键。

## 离线回归（改阈值前先跑）

状态机的时间是**参数**而不是 `time.time()`，所以录一段关键点就能离线重放出
完全一样的事件序列 —— 改阈值之后跑一遍，就知道有没有把已经调好的动作改坏。

```bash
.venv/bin/python tests/run_all.py          # 配置校验 + 注入闸门 + 回放，约 3 秒

# 录一段真实动作（正常用手，Ctrl+C 结束后就能回放）
.venv/bin/python gesture_daemon.py --inject --record-landmarks ~/gg-corpus
.venv/bin/python tests/replay.py ~/gg-corpus/*.jsonl -v
```

一条录制既是语料也是断言：文件里记着每帧实际产生了什么事件，重放时多一个
少一个都算回归。**误触的那一次把 `ev` 改成 `[]` 再存，它就变成一条
"这里不许触发"的用例**。详见 [`tests/README.md`](tests/README.md)。

### 综合动作补录（改阈值之前先做这个）

合成夹具只能证明判据逻辑自洽，证明不了"你的手在真机上算出来是多少"。
手感不对时，先补录一轮真实动作，再按数据调阈值：

```bash
# 终端 1：带标签录制
.venv/bin/python gesture_daemon.py --inject \
    --record-landmarks ~/gg-corpus --record-labels /tmp/gg_label

# 终端 2：逐个姿势引导（每段摆好按回车）
.venv/bin/python tools/record_gestures.py

# 分析：每个姿势的判据分布 + 卡在哪一条闸门
.venv/bin/python tools/analyze_corpus.py ~/gg-corpus/*.jsonl
```

分析会按姿势分组打印 `curl / idx / d37 / thext / thdy / thax / gap / ext-各指`
的最小值/中位数/最大值，并逐条统计静态手势的闸门通过率——**"V 没反应"就是
看 `Victory` 那段哪条闸门是 0/N**。

## 代码结构

| 文件 | 作用 |
|---|---|
| `gesture_daemon.py` | 手势状态机 `Controller` + 循环 `Engine` + CLI |
| `actions.py` | 前台检测、权限检查、按键/滚轮/拖动注入 |
| `menubar_app.py` | 菜单栏 + 设置窗 + 打包入口 |
| `depth_gate.py` | 深度子进程管理与快照 |
| `astra_depth/astra_depth.py` | 深度子进程（OpenNI2） |
| `profiles.json` | 按 App 的动作映射与参数 |
| `build_app.sh` / `build_app.spec` | PyInstaller 打包（onedir worker） |
| `tools/calib_rgbd.py` | 离线配对 / 叠加图 / 棋盘格内参标定 |
| `tools/guided_capture.py` | 分段引导采集（逐动作回车确认，采完自动标定） |
| `tools/check_device.py` | Phase 0 一键验收（三路采集 + 配对 + 深度统计，PASS/FAIL） |
| `tools/make_chessboard.py` | 生成 A4 打印棋盘格 |
| `tools/plane_probe.py` | 静止平面探针（5mm 检测可行性：空间残差 / 补丁时间噪声 / 漂移） |
| `config.py` | profiles.json 的加载 / 校验 / 写回（坏段落级降级；可脱离 cv2 单测） |
| `recording.py` | `--record-landmarks` 的录制器（JSONL：关键点 + 事件 + 外部复位） |
| `tests/` | 离线回归：配置 9 例、注入 5 例、回放 7 例（`python tests/run_all.py`） |
| `REVIEW-2026-11-27.md` | **现行**评审记录：9 项必修、结构性债务、三期演进方向、一页速查 |
| `REVIEW.md` | 2026-11-23 外部评审材料（已过期，保留作历史对照） |
