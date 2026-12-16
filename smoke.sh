#!/bin/bash
# smoke.sh — macbridge 冒烟测试（带用例场景）
#
# 用法：
#   ./smoke.sh              # 两座桥都测
#   ./smoke.sh doubao       # 只测豆包
#   ./smoke.sh workbuddy    # 只测 WorkBuddy
#
# 每个用例失败会打印最后几行输出；全部通过退出码 0，否则 1。
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE" || exit 1
TARGET="${1:-all}"
PASS=0
FAIL=0
SKIP=0

if [ -t 1 ]; then
  G="\033[32m"; R="\033[31m"; Y="\033[33m"; N="\033[0m"
else
  G=""; R=""; Y=""; N=""
fi

run() {
  # run <用例名> <期望正则> <命令…>
  local name="$1" expect="$2"
  shift 2
  local t0 out rc dt
  t0=$(date +%s)
  out=$("$@" 2>&1)
  rc=$?
  dt=$(( $(date +%s) - t0 ))
  if [ "$rc" -eq 0 ] && grep -qE "$expect" <<<"$out"; then
    printf "  %b✅%b %-18s %3ds\n" "$G" "$N" "$name" "$dt"
    PASS=$((PASS + 1))
  else
    printf "  %b❌%b %-18s %3ds rc=%s\n" "$R" "$N" "$name" "$dt" "$rc"
    echo "$out" | tail -6 | sed 's/^/       /'
    FAIL=$((FAIL + 1))
  fi
}

skip() {
  printf "  %b⏭%b %-18s （跳过：%s）\n" "$Y" "$N" "$1" "$2"
  SKIP=$((SKIP + 1))
}

DB=./doubao-mac-acp
WB=./workbuddy-mac-acp
SM=./acp_smoke.py

smoke_doubao() {
  echo
  echo "=== 豆包 ==="
  run "自检"              "编辑器：True"      $DB --check
  run "单轮问答"           "第 1 轮"           $SM "1+1 等于几？只回答数字。"
  run "两轮上下文"         "5150"             $SM "请记住数字 5150，只回答「好」。" "我刚才让你记的数字是多少？只回答数字。"
  run "切换模型"           "生效"              $SM --model "豆包 2.1 Lite" "2+2 等于几？只回答数字。"
  run "付费模型被拦截"      "未生效|开通|额度"   $SM --allow-config-fail --model "豆包 2.1 Pro" "2+2 等于几？只回答数字。"
  run "切换强度"           "生效"              $SM --effort "高" "3+3 等于几？只回答数字。"
  run "会话恢复(load)"     "9090"             $SM --load 1 "请记住数字 9090，只回答「好」。" "我刚才让你记的数字是多少？只回答数字。"
  run "中途取消"           "cancelled"        $SM --allow-empty --cancel-after 3 "写一篇 3000 字的长文。"
  run "两个会话并发"        "#2"               $SM --parallel 2 "4+4 等于几？只回答数字。"
}

smoke_workbuddy() {
  echo
  echo "=== WorkBuddy ==="
  run "自检"              "编辑器: True"      $WB --check
  run "单轮问答"           "第 1 轮"           $SM --bridge workbuddy_mac_acp.py "1+1 等于几？只回答数字。"
  run "两轮上下文"         "6060"             $SM --bridge workbuddy_mac_acp.py "请记住数字 6060，只回答「好」。" "我刚才让你记的数字是多少？只回答数字。"
  run "切换模型"           "生效"              $SM --bridge workbuddy_mac_acp.py --model "GLM-5.3-Flash" "2+2 等于几？只回答数字。"
  run "会话恢复(load)"     "7070"             $SM --bridge workbuddy_mac_acp.py --load 1 "请记住数字 7070，只回答「好」。" "我刚才让你记的数字是多少？只回答数字。"
  run "中途取消"           "cancelled"        $SM --bridge workbuddy_mac_acp.py --allow-empty --cancel-after 3 "写一篇 3000 字的长文。"
  run "两个会话并发"        "#2"               $SM --bridge workbuddy_mac_acp.py --parallel 2 "4+4 等于几？只回答数字。"
}

echo "== macbridge 冒烟 =="
if [ "$TARGET" = "all" ] || [ "$TARGET" = "doubao" ]; then
  [ -x "$DB" ] || skip "doubao-mac-acp" "没有执行权限"
  [ -x "$DB" ] && smoke_doubao
fi
if [ "$TARGET" = "all" ] || [ "$TARGET" = "workbuddy" ]; then
  [ -x "$WB" ] || skip "workbuddy-mac-acp" "没有执行权限"
  [ -x "$WB" ] && smoke_workbuddy
fi

echo
echo "== 结果：通过 ${PASS}，失败 ${FAIL}，跳过 ${SKIP} =="
[ "$FAIL" -eq 0 ] || exit 1
exit 0
