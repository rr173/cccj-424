#!/usr/bin/env bash
# 一键运行工坊货款结算服务端到端演示（剧本7 workshop_settlement）：
#   真实寄出包裹 → 原锁定价收入（召回未寄兄弟片无收入对照）；
#   同工坊两笔在途付款并存期间登记退款 → FIFO 逐笔抵扣/结转；
#   银行按付款编号部分出款（9/12）且回执丢失 → 银行+结算分别重启；
#   恢复通信后 bank_query 对账补落结果、重复回执幂等；
#   甲改价不改写历史收入；新收入入账继续抵扣剩余欠款；
#   丁工坊多笔收入与全额到账付款对照、银行资金守恒。
# 产物：runs/settlement-demo-<时间戳>/workshop_settlement/（settlement/ 台账、
#       bank/bank.db、mailing/mail.db、messages.jsonl、report.json 全部校验、
#       settlement_report.json 阶段快照、settlement_ledger.txt 中文核对单）。
set -euo pipefail
cd "$(dirname "$0")"

STAMP="$(date +%Y%m%d-%H%M%S)"
ROOT="runs/settlement-demo-${STAMP}"
mkdir -p "$ROOT"

echo "==> 工坊货款结算演示，产物目录：$ROOT"
python3 demo.py settlement-demo --root "$ROOT" 2>&1 | tee "$ROOT/console.txt"

echo
echo "==> 结构化阶段产物：$ROOT/workshop_settlement/settlement_report.json"
echo "==> 中文核对单：$ROOT/workshop_settlement/settlement_ledger.txt"
echo "==> 落盘不变量复核：python3 demo.py verify $ROOT/workshop_settlement"
echo "==> 可用后端操作入口继续核对，例如："
echo "    python3 -m pottery.cli settle query --dir $ROOT/workshop_settlement"
echo "    python3 -m pottery.cli settle query --dir $ROOT/workshop_settlement --ws jia --json"
echo "    python3 -m pottery.cli bank status --dir $ROOT/workshop_settlement"
