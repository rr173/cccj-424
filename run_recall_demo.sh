#!/usr/bin/env bash
# 一键运行釉料批次召回服务端到端演示（剧本6）：
#   混批任意层命中、包裹A 确认落盘但回执丢失（→已寄出需通知客户）、
#   包裹B 确认请求延迟到召回生效后（→未寄出已拦截）、断链处理中与恢复对账、
#   召回后新登记衍生批次仍受约束、干净来源照常寄出。
# 产物：runs/recall-demo-<时间戳>/glaze_recall/（状态、SQLite、消息审计、
#       report.json 全部校验、recall_report.json 结构化处置结果）。
set -euo pipefail
cd "$(dirname "$0")"

STAMP="$(date +%Y%m%d-%H%M%S)"
ROOT="runs/recall-demo-${STAMP}"
mkdir -p "$ROOT"

echo "==> 釉料批次召回演示，产物目录：$ROOT"
python3 demo.py recall-demo --root "$ROOT" 2>&1 | tee "$ROOT/console.txt"

echo
echo "==> 结构化处置报告：$ROOT/glaze_recall/recall_report.json"
echo "==> 可用后端操作入口对该目录继续操作，例如："
echo "    python3 -m pottery.cli recall query --dir $ROOT/glaze_recall --recall-id R-GLAZE-2026-001"
