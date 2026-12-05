#!/usr/bin/env bash
# 一键运行共用窑炉烧制调度端到端演示（剧本8 kiln_scheduling）：
#   10 张待烧工单 / 3 窑 / 16 刻度的三级最优排程（片数→完工和→字典序）；
#   一炉（FIRE-0001，甲/乙/丁合烧）已开烧后，K3 停窑 [1,4) 只压未开炉次 →
#   改排把两炉高温工单合并为 FIRE-0005（改窑+改组合），完全未变的 FIRE-0003
#   保留原指令；先发的旧指令 FIRE-0002 迟到被拒（InstructionStale）；
#   烧制服务 / 工坊分别重启后状态可查；新指令 FIRE-0005 按时开烧，首次回执
#   阻断丢失、重送返回原结果（幂等）；三炉烧满后按炉确认合格数（含零合格 /
#   缺陷），仅 14 片合格品按工单幂等进入各工坊真实色卡；新片被本地顾客买走、
#   并被既有双色订样流程实际保留寄出，原有色片（ding-white-1/3）照常交易；
#   新片无用料登记 → 未追溯。
# 产物：runs/firing-demo-<时间戳>/kiln_scheduling/（firing/ 台账、各 ws_*/
#       色卡、messages.jsonl、report.json 全部校验、firing_report.json、
#       firing_ledger.txt 中文核对单）。
set -euo pipefail
cd "$(dirname "$0")"

STAMP="$(date +%Y%m%d-%H%M%S)"
ROOT="runs/firing-demo-${STAMP}"
mkdir -p "$ROOT"

echo "==> 烧制调度演示，产物目录：$ROOT"
python3 demo.py firing-demo --root "$ROOT" 2>&1 | tee "$ROOT/console.txt"

echo
echo "==> 结构化剧情产物：$ROOT/kiln_scheduling/firing_report.json"
echo "==> 中文调度核对单：$ROOT/kiln_scheduling/firing_ledger.txt"
echo "==> 落盘不变量复核：python3 demo.py verify $ROOT/kiln_scheduling"
echo "==> 可用后端操作入口继续核对，例如："
echo "    python3 -m pottery.cli firing query --dir $ROOT/kiln_scheduling"
echo "    python3 -m pottery.cli firing instructions --dir $ROOT/kiln_scheduling --json"
