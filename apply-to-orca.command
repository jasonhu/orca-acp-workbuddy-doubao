#!/bin/bash
# apply-to-orca.command — 双击运行：退出 Orca → 写入 agent 覆盖 → 重新打开 Orca
#
# 为什么必须退出 Orca：它运行时有内存副本，退出时会把内存里的设置整份回写，
# 直接改数据库会被覆盖（实测：revision 201 → 221，写入的键被抹掉）。

set -u
cd "$(dirname "$0")" || exit 1
ORCA_PROC="/Applications/Orca.app/Contents/MacOS/Orca"

echo "=== 把豆包 mac 桥登记进 Orca ==="
echo

if pgrep -f "$ORCA_PROC" >/dev/null 2>&1; then
  echo "→ 正在退出 Orca …"
  osascript -e 'quit application "Orca"' >/dev/null 2>&1
  for _ in $(seq 1 60); do
    pgrep -f "$ORCA_PROC" >/dev/null 2>&1 || break
    sleep 0.5
  done
  if pgrep -f "$ORCA_PROC" >/dev/null 2>&1; then
    echo "✗ Orca 没有在 30 秒内退出。请手动退出 Orca 后重新运行本文件。"
    read -r -n 1 -p "按任意键关闭…"
    exit 2
  fi
  echo "  Orca 已退出"
fi

echo "→ 写入设置"
if ! python3 orca_agent_command.py --set; then
  echo "✗ 写入失败，见上面的错误。"
  read -r -n 1 -p "按任意键关闭…"
  exit 3
fi

echo
echo "→ 校验"
python3 orca_agent_command.py --check | tail -5

echo
echo "→ 重新打开 Orca"
open -a Orca

echo
echo "=== 完成 ==="
echo "新建 bot 时，agent 选「Qoder CLI China」，它会启动 mac 桥。"
echo "第一次使用时桥会拉起一个豆包浏览器窗口（后台建窗，不会抢焦点）。"
echo
read -r -n 1 -p "按任意键关闭这个窗口…"
