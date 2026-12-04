#!/usr/bin/env bash
# 运行社区陶艺工坊双色订样协调模拟的全部剧本与不变量校验。
# 产物：runs/demo-<时间戳>/ 下每个剧本一个目录（状态、消息审计、report.json），
# 以及 summary.json 与 console.txt 完整中文 transcript。
set -euo pipefail
cd "$(dirname "$0")"

STAMP="$(date +%Y%m%d-%H%M%S)"
ROOT="runs/demo-${STAMP}"
mkdir -p "$ROOT"

echo "==> 运行全部剧本，产物目录：$ROOT"
# demo.py 启动器兼容普通模式与 python3 -I 隔离模式
python3 demo.py demo --root "$ROOT" 2>&1 | tee "$ROOT/console.txt"

echo
echo "==> 结构化总报告：$ROOT/summary.json"
echo "==> 复核命令：python3 demo.py verify $ROOT"
