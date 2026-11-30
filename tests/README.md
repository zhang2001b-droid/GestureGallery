# tests/ —— 离线回归集

没有摄像头也能验证手势状态机。五件事：**配置校验**、**注入闸门**、**引擎生命周期**、
**深度状态机**、**回放用例**。

```bash
.venv/bin/python tests/run_all.py        # 全跑（约 3 秒）
```

现状：配置 15 例、注入 5 例、引擎生命周期 9 例、深度状态机 5 例、回放 11 例 / 329 帧，
外加动作矩阵 18 项断言，全绿（2026-11-28）。

## 文件

| 文件 | 守什么 |
|---|---|
| `test_config.py` | profiles.json 校验：错键 / 坏 mods / 坏 pan / 悬空 by_name / 顶层垃圾 |
| `test_recording.py` | 补录标签落在正确帧上、指标随帧落盘（标签错了分析就全错） |
| `test_injection.py` | 注入出口：前台变了必须 DROP、none 不许假装注入、注入异常不许抛 |
| `test_engine_lifecycle.py` | 引擎线程唯一性、`stop()` 停不下来要如实返回、退出先松键、深度退避重启 |
| `test_depth_gate.py` | 深度状态机 off/starting/on/failed（用假 worker，不碰 Astra） |
| `action_matrix.py` | **全面动作测试**：14 个姿势 × 保持时长 + 串扰检查 + 换翻页模式复测 |
| `replay.py` + `cases/` | 逐帧回放关键点，比对事件流 |
| `make_fixture.py` | 生成上面的合成用例 |

## 为什么能离线回放

`Controller.update(lm, t, ...)` 的时间是**参数**，不是 `time.time()`
（321-1050 行没有一处墙钟调用，41 处时间比较全部用 `t`）。所以只要有
`(t, 21×3 关键点, 手标签)` 的序列，就能离线重放出完全一样的事件序列。
42 条注释里的「实测」结论因此可以从自然语言搬进可执行的回归集。

## 录一段真实动作

```bash
# 正常用手，同时在后台录；Ctrl+C 结束后就能回放
.venv/bin/python gesture_daemon.py --inject --record-landmarks ~/gg-corpus

# 回放（比对录制时记录的事件流）
.venv/bin/python tests/replay.py ~/gg-corpus/*.jsonl -v
```

录制的每行是一条记录：

| k | 内容 |
|---|---|
| `meta` | profiles 快照 + 当时的参数（重放要等价） |
| `frame` | t / lm / wl / 手标签 / 两个外部闸门（`sa` `ap`）/ bundle / **ev** |
| `reset` | 状态机被外部复位（手丢 / 换焦点 / 碰脸 / 出区 / 暂停） |

`ev` 是这个帧实际产生的事件，也是回放时要对上的期望值。**误触的那一次，
把 `ev` 改成 `[]` 再存，它就变成一条"这里不许触发"的用例。**

## 合成用例（tests/cases/）

`tests/make_fixture.py` 用 21 个点手搓一只手，钉住判据的骨架：

| 用例 | 帧数 | 期望 | 顺带覆盖 |
|---|---:|---|---|
| zoom_in | 42 | `zoom_in` | CYCLE_IN_HOLD、open_at、PINCH_ENTER_HOLD |
| zoom_out | 29 | `zoom_out` | OUT_PEAK_DELTA、OUT_PEAK_HOLD、OUT_LOW_HOLD、OUT_MIN_DUR |
| swipe_prev | 24 | `prev` | fingers 手型、SWIPE_MIN_DIST/SPEED/STRAIGHT、SWIPE_POSE_HOLD |
| idle_slow_drift | 36 | 无 | 慢速漂移不算挥动 |
| idle_still | 48 | 无 | 静止不许触发任何动作 |
| fist_moving_no_pan | 15 | 无 | 握拳一直在动时不上膛起拖 |
| pan_slow_start | 23 | `pan_begin` + `pan_move` | 上膛、起拖阈值、平滑 |

**注意**：这些坐标只保证"判据该看的比值"，不代表真实手型。它护的是状态机
逻辑，不是识别率。真实语料请按上一节录。

变异验证（把常量改掉，看用例会不会红；2026-11-27 实测）：

| 改动 | 结果 |
|---|---|
| `CYCLE_IN_HOLD` 0.35 → 5 | zoom_in 红 ✅ |
| `OUT_PEAK_DELTA` 0.10 → 0.02 | zoom_out 红 ✅ |
| `PINCH_ENTER_HOLD` 0.10 → 5 | zoom_in 红 ✅ |
| `SWIPE_MIN_DIST` 0.018 → 0.5 | swipe_prev 红 ✅ |
| `FIST_STILL_HOLD` 0.20 → 999 | pan_slow_start 红 ✅ |
| `PAN_START_DIST` 0.03 → 0.5 | pan_slow_start 红 ✅ |
| `SWIPE_POSE_HOLD` 0.60 → 0 | 没红 ❌ |
| `PINCH_EXIT_HOLD` 0.60 → 0 | 没红 ❌ |

最后两条没红是**测试的盲区，不是它们没用**：它们管的是"中途丢一两帧还能不能
续上"，而合成用例里的姿势是连续给足的，永远走不到那个分支。要覆盖它们，得录
真实动作（MediaPipe 抖动、手被糊掉），或者手工在流里插几帧空帧。合成用例覆盖
不了的部分，正是真实语料最值钱的地方。

52 个常量里目前钉住了 6 个，**剩下的是空的**——补法就是录真实动作。

## 一个被证伪的"缺陷"（记账在此，别再重复排查）

2026-11-27 记过一条「握拳静止上膛后抬手会起拖平移」，2026-11-28 用**连续**
逐帧运动复测，结论是**它在真实输入下不存在**：

| 轨迹 | 每帧位移 | 结果 |
|---|---|---|
| 分步（每 0.05s 跳 0.012，中间夹静止帧） | 跳 1 格 / 停 1 帧 | 误起拖 ❌ |
| 连续（每帧 1/30s 匀速，即 MediaPipe 的真实输出形态） | 0.0117 | 不动 ✅ |

原因：竖直运动闸看 0.25s 窗口的平均速度，分步轨迹里的"静止帧"把平均值稀释了，
闸门迟迟不开口，而这个空档足够让 0.03 的起拖阈值被跨过。真实摄像头输出是连续的，
所以原判据本来就够用。

期间实现过一版"起拖速度上限"并回退：它会把"起手快一点"的正常平移一起挡掉，
是在修一个大概率不存在的问题。**回归用例保留**：`tests/cases/raise_hand_fist.jsonl`
（连续 0.35 画面高/秒上抬 + 停住，期望空事件），防止有人真的把这条路径改坏。

> 教训：合成夹具的**运动形态**和判据本身一样重要。用"跳格"喂状态机，会得到
> 真实输入下不成立的行为结论。以后造夹具优先用 `make_fixture.smooth()`。

## 挂到 git pre-commit

```bash
printf '#!/bin/sh\n.venv/bin/python tests/run_all.py || exit 1\n' > .git/hooks/pre-commit
chmod +x .git/hooks/pre-commit
```
