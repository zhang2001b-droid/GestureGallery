#!/usr/bin/env bash
# 补录会话：一条命令启动带录制的 App，并自动判断"到底有没有录起来"。
#
# 为什么需要它：从终端跑源码要摄像头的 TCC 权限（挂在终端上，通常没有），
# 而 open --args 一旦参数没送到，表现是"什么都没发生"——听起来和成功一样。
# 这个脚本把这些都变成可见的输出。
#
#   tools/record_session.sh                 # 录到 ~/gg-corpus
#   tools/record_session.sh --inject        # 同时真的按键（默认 --dry 不按键）
#   tools/record_session.sh --out ~/corpus2
set -uo pipefail
cd "$(dirname "$0")/.."   # 后面要用 .venv/bin/python

APP="/Applications/GestureGallery.app"
OUT="$HOME/gg-corpus"
LABEL="/tmp/gg_label"
EXTRA="--dry"

while [ $# -gt 0 ]; do
  case "$1" in
    --inject) EXTRA=""; shift ;;
    --out) OUT="$2"; shift 2 ;;
    --label) LABEL="$2"; shift 2 ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数：$1"; exit 2 ;;
  esac
done

echo "== 0) 环境检查 =="
[ -d "$APP" ] || { echo "❌ 没有 $APP"; exit 1; }
if pgrep -f 'GestureGallery.app/Contents/MacOS/GestureGallery' >/dev/null; then
  echo "⚠️ 已经有一个实例在跑："
  pgrep -fl 'GestureGallery.app/Contents/MacOS/GestureGallery'
  echo "   先退出它（菜单栏 → 退出），或运行："
  echo "   osascript -e 'tell application \"GestureGallery\" to quit'"
  exit 1
fi
echo "   没有其它实例 ✅"

mkdir -p "$OUT"
echo "-" > "$LABEL"
BEFORE=$(ls -1 "$OUT"/*.jsonl 2>/dev/null | wc -l | tr -d ' ')

echo "== 1) 启动（$([ -z "$EXTRA" ] && echo '会注入按键' || echo 'dry：不按键')）=="
LOG="$HOME/Library/Logs/GestureGallery.log"
LOG_LINES=$(wc -l < "$LOG" 2>/dev/null | tr -d ' ')
LOG_LINES=${LOG_LINES:-0}
echo "   目录：$OUT"
echo "   标签：$LABEL"
open -a "$APP" --args $EXTRA --record-landmarks "$OUT" --record-labels "$LABEL"
sleep 1

echo "== 2) 等录制文件真正写入（最多 20 秒）=="
# 只看文件存在不够：文件是先建的，meta 可能还在缓冲区里（曾经读到 0 行的空文件）。
NEW=""
for i in $(seq 40); do
  NEW=$(ls -1t "$OUT"/*.jsonl 2>/dev/null | head -1)
  if [ -n "$NEW" ] && [ "$(wc -l < "$NEW" 2>/dev/null | tr -d ' ')" -ge 2 ]; then
    break
  fi
  NEW=""
  sleep 0.5
done

if [ -z "$NEW" ]; then
  echo "❌ 20 秒内没有产生新的录制文件。诊断信息："
  echo "--- 进程 ---"
  pgrep -fl 'GestureGallery.app/Contents/MacOS/GestureGallery' || echo "  （进程都没起来）"
  echo "--- 日志尾部 ---"
  tail -12 "$HOME/Library/Logs/GestureGallery.log" 2>/dev/null || echo "  （没有日志）"
  echo
  echo "常见原因：① 参数没送到（open --args 被已运行的实例吃掉）"
  echo "          ② 摄像头被占用；③ 权限被重置（系统设置 → 隐私与安全性 → 摄像头）"
  exit 1
fi

echo "   文件：$NEW"
sleep 3
LINES=$(wc -l < "$NEW" | tr -d ' ')
echo "   3 秒后行数：$LINES"

echo "== 3) 自检 =="
# 直接看记录本身，别依赖分析器的措辞：此刻你还没开始摆姿势，
# "没有手"是正常的，不该报红。
if grep -q '"camera-unavailable"' "$NEW" 2>/dev/null; then
  echo "❌ 摄像头没打开。按顺序检查："
  echo "   1) 菜单栏版是否已退出（它独占相机）"
  echo "   2) 系统设置 → 隐私与安全性 → 摄像头，GestureGallery 是否勾上"
  echo "   3) .venv/bin/python tools/check_camera.py"
  exit 1
fi
# 只看本次会话产生的日志行：历史里的错误不该吓人（曾把 14:27 的旧崩溃
# 报成"本次"，白白多排查一轮）。
if tail -n +"$((LOG_LINES + 1))" "$LOG" 2>/dev/null | grep -q '引擎异常退出'; then
  echo "❌ 本次启动后引擎异常退出："
  tail -n +"$((LOG_LINES + 1))" "$LOG" | grep '引擎异常退出' | tail -2
  exit 1
fi
echo "✅ 引擎已经在录：$NEW"
echo "   接下来另开一个终端跑引导（每段摆好按回车）："
echo "   .venv/bin/python tools/record_gestures.py --label-file $LABEL"
echo
echo "   录制期间想随时确认手有没有被看到："
echo "   tail -f $NEW | grep -m1 '"k": "frame"' && echo 已检测到手"

echo
echo "录完：菜单栏 → 退出；然后"
echo "  .venv/bin/python tools/analyze_corpus.py $NEW"
