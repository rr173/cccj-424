"""剧本 7：工坊货款结算服务端到端演示。

用既有订样/保留/寄出协议自然产生真实包裹（保留全部订样与召回行为），
再由新增的货款结算服务与独立持久银行完成以下规定剧情（确定性整数账目）：

演员表（结算视角只关心包裹落盘的 ``locked_price`` 与 ``ws_id``）::

    甲 jia  蓝，初始 10 元，4 片（jia-blue-1..4）——结算主线工坊
    丁 ding 白，1 元，4 片（ding-white-1..4）——多工坊核对对照

时间线与账目（甲工坊 FIFO 收入序 R1=10 / R2=10 / R3=8）：

1. O7-1：甲蓝@10（R1）+ 丁白@1（W1），双片确认寄出 → 结算首次入账。
2. O7-2：甲蓝仍@10（R2）+ 丁白@1（W2），寄出 → 再次入账（幂等跳过旧包裹）。
3. 银行账户补充 9 元；
   - 付款 PAY-S7-1（甲，上限 12）→ 安排 12，FIFO 分配 R1=10 + R2=2，在途；
   - 付款 PAY-S7-2（甲，上限 10）→ 最早剩余收入只有 R2 的 8，安排 8
     分配 R2=8，在途；**同工坊两笔在途付款并存，甲收入 20 元全部预留**；
   - 此刻第三笔付款因可支付余额为 0 被拒（不留账目）；
   - 客服登记退款 RF-S7-1（原包裹 R2，金额 10=该包裹收入上限）：
     在途份额不可抵扣 → 退款全额结转未收回；
   - 幂等/冲突/超额/非法金额等纪律逐一验证。
4. P1 下发银行：账户仅 9 元 → 银行部分出款 9/12（按原分配序最终应到
   R1=9、R2=0），**银行回执被链路阻断丢失**；随后银行进程 kill 重启，
   bank.db 中 P1 最终结果仍在；同编号重送银行不二次扣款。
5. 再向银行补充 7 元；P2 下发 → 银行部分出款 7/8，回执正常到达：
   按原分配序 R2 实际到账 7，释放 1 元短款并立即抵扣 RF（RF 已收回 1，
   尚欠 9）。
6. 结算服务进程重启（台账从 settlement_state.json 重建，两笔安排与退款
   关系不丢）；通信恢复后经总线 bank_query 对账，补应用丢失的 P1 结果：
   R1 到账 9（短款 1 释放→抵扣 RF）、R2 到账 0（其 P1 份额 2 释放→抵扣
   RF）；收敛后 RF 尚欠 6；重复查询回执/重复应用均幂等。
7. 甲蓝随后改价 10→8（R1/R2 原锁定价 10 永不改写）；O7-3 以新价锁定
   R3=8 并寄出；新收入入账即按 FIFO 继续抵扣 RF 剩余 6 → 退款全部收回，
   R3 余 2 元为可用。
8. O7-4 复用釉料召回：甲第 4 片绑定问题批次并生效召回，蓝片确认被闸门
   拦截（订单 RECALL_INTERCEPTED，9 元锁价不变）；其同订单丁白片已寄出
   → 丁的 W4=1 仍有收入，被拦截蓝片无收入（题面首段规则）。
9. 丁工坊 W1..W4 各 1 元；银行再补充 10 元，付款 PAY-DING-1 上限 3 →
   FIFO 分配最早三片 W1/W2/W3，银行全额出款 3 并到账；W4 留作可用。
10. 落盘 ``settlement_report.json`` 阶段快照与最终核对单；V17–V20
    落盘不变量由 verifier 复算。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from .model import BLUE, WHITE, Check, OrderStatus
from .settlement import (SettlementService, PAY_IN_FLIGHT, PAY_SETTLED,
                         REF_RECOVERED, InvalidSettlementAmount, NoPayableBalance,
                         PaymentIdConflict, RefundCapExceeded, RefundIdConflict,
                         UnknownRevenueParcel, line_free)
from .verifier import chk
from .world import CastColor, CastWorkshop, World
from .recall import batch_key

SETTLEMENT_CAST: List[CastWorkshop] = [
    CastWorkshop("jia", "甲", [CastColor(BLUE, 10, pieces=4, min_qty=1)]),
    CastWorkshop("ding", "丁", [CastColor(WHITE, 1, pieces=4, min_qty=1)]),
]

O1 = "app-s7-r1"
O2 = "app-s7-r2"
O3 = "app-s7-r3"
O4 = "app-s7-recall"
R1 = f"parcel-{O1}-blue"    # 甲蓝 10
W1 = f"parcel-{O1}-white"   # 丁白 1
R2 = f"parcel-{O2}-blue"    # 甲蓝 10
W2 = f"parcel-{O2}-white"   # 丁白 1
R3 = f"parcel-{O3}-blue"    # 甲蓝 8（改价后）
W3 = f"parcel-{O3}-white"   # 丁白 1
R4_BLUE = f"parcel-{O4}-blue"    # 甲蓝 8，召回拦截，无收入
W4 = f"parcel-{O4}-white"   # 丁白 1，已寄出有收入

P1 = "PAY-S7-1"
P2 = "PAY-S7-2"
P_REJECT = "PAY-S7-EMPTY"
PD = "PAY-DING-1"
RF = "RF-S7-1"
RID7 = "R-S7-SETTLE"
PK7 = batch_key("jia", "G-S7-RECALL")


def _svc(w: World):
    return w.settlement.service


def _pay(w: World, pid: str) -> Dict[str, Any]:
    return _svc(w).payments[pid]


def _ref(w: World, rid: str) -> Dict[str, Any]:
    return _svc(w).refunds[rid]


def _out(w: World, rid: str) -> int:
    r = _ref(w, rid)
    return int(r["amount"]) - int(r["recovered"])


def _line(w: World, pid: str) -> Dict[str, Any]:
    return _svc(w).revenue[pid]


def s7_workshop_settlement(w: World) -> List[Check]:
    cks: List[Check] = []
    svc = _svc(w)
    trace: Dict[str, Any] = {"scenario": "workshop_settlement",
                              "narrative": "两笔在途付款期间退款 → P1 部分到账回执丢失 "
                                           "→ 双端重启对账 → 新收入继续抵扣欠款",
                              "stages": {}}
    w.log("=" * 70)
    w.log("剧本7 工坊货款结算：真实寄出包裹 → 原锁定价收入 → FIFO 抵扣/付款/银行到账")

    # ---------- 阶段 1：O7-1 双片寄出，首次收入入账 ----------
    w.submit("cust-s7-1", [BLUE, WHITE], idem_key="idem-s7-o1", order_id=O1,
             customer_name="周砚")
    assert w.wait_status(O1, OrderStatus.PROMISED), "S7 O1 未承诺"
    combo1 = [(l["ws_id"], l["color"], l["price"])
              for l in w.order(O1)["promise"]["lines"]]
    assert w.confirm_all_sent(O1)
    assert w.wait_terminal(O1), "S7 O1 未完成"
    w.bus.pump_due()
    ing1 = w.ingest_settlement()
    cks.append(chk(
        "S7-01-first-sent-parcels-become-revenue-at-locked-price",
        sorted(combo1) == sorted([("jia", BLUE, 10), ("ding", WHITE, 1)])
        and R1 in svc.revenue and W1 in svc.revenue
        and int(_line(w, R1)["amount"]) == 10
        and int(_line(w, W1)["amount"]) == 1
        and ing1["new_revenue_count"] == 2,
        f"O1 组合 {combo1} 双片寄出；结算首次确认收入 "
        f"R1(甲蓝)=10、W1(丁白)=1（取 mail.db 原锁定价）"))

    # ---------- 阶段 2：O7-2（甲价仍 10），再次入账，旧包裹幂等 ----------
    w.clock.advance(2)
    w.submit("cust-s7-2", [BLUE, WHITE], idem_key="idem-s7-o2", order_id=O2,
             customer_name="林陶")
    assert w.wait_status(O2, OrderStatus.PROMISED), "S7 O2 未承诺"
    combo2 = [(l["ws_id"], l["color"], l["price"])
              for l in w.order(O2)["promise"]["lines"]]
    assert w.confirm_all_sent(O2)
    assert w.wait_terminal(O2), "S7 O2 未完成"
    w.bus.pump_due()
    ing2 = w.ingest_settlement()
    cks.append(chk(
        "S7-02-second-ingest-idempotent-and-second-jia-revenue",
        sorted(combo2) == sorted([("jia", BLUE, 10), ("ding", WHITE, 1)])
        and ing2["new_revenue_count"] == 2 and ing2["skipped_existing"] == 2
        and int(_line(w, R2)["amount"]) == 10 and int(_line(w, W2)["amount"]) == 1
        and int(_line(w, R1)["amount"]) == 10,
        f"第二次入账新增 R2(甲蓝)=10、W2(丁白)=1，已入账 R1/W1 幂等跳过 "
        f"（skipped={ing2['skipped_existing']}）；R1 原收入仍为 10"))

    jia_seq = {pid: int(_line(w, pid)["accepted_seq"]) for pid in (R1, R2)}
    cks.append(chk("S7-02b-revenue-acceptance-order-r1-before-r2",
                   jia_seq[R1] < jia_seq[R2],
                   f"甲收入受理序 R1=#{jia_seq[R1]} 早于 R2=#{jia_seq[R2]}"))

    # ---------- 阶段 3：银行注资；两笔在途付款；余额不足拒付；在途期间退款 ----------
    fund1 = w.fund_bank(9, "剧本7：银行付款账户补充资金 9 元")
    cks.append(chk("S7-03-bank-account-funded", fund1["balance_after"] == 9,
                   f"独立银行 bank.db 账户余额 {fund1['balance_after']} 元"))

    p1 = w.settle_payment(P1, "jia", 12)
    # S7-04 必须在 P2 受理前判定：此刻 R2 仅含 P1 的 2 元预留
    cks.append(chk(
        "S7-04-p1-arranged-12-fifo-r1-full-plus-r2-partial",
        p1["arranged_amount"] == 12 and p1["cap"] == 12
        and [(a["parcel_id"], a["amount"]) for a in p1["allocations"]]
        == [(R1, 10), (R2, 2)] and p1["status"] == PAY_IN_FLIGHT
        and int(_line(w, R1)["reserved"]) == 10
        and int(_line(w, R2)["reserved"]) == 2,
        f"P1 上限12、可支付余额20（R1=10+R2=10，未抵扣）→ 安排12；"
        f"原分配 {[(a['parcel_id'].split('-')[-1], a['amount']) for a in p1['allocations']]}；"
        f"受理即固定并预留（R1=10、R2 预留2）"))
    p2 = w.settle_payment(P2, "jia", 10)
    cks.append(chk(
        "S7-05-p2-arranged-8-against-earliest-remaining-and-two-inflight",
        p2["arranged_amount"] == 8
        and [(a["parcel_id"], a["amount"]) for a in p2["allocations"]] == [(R2, 8)]
        and p2["status"] == PAY_IN_FLIGHT
        and int(_line(w, R2)["reserved"]) == 10  # P1 的 2 + P2 的 8
        and sum(1 for p in svc.payments.values() if p["ws_id"] == "jia"
                and p["status"] == PAY_IN_FLIGHT) == 2
        and w.settlement.service.payable_balance("jia") == 0,
        "P2 上限10 但最早剩余收入只有 R2 的 8（R1 已被 P1 预留）→ 安排8；"
        "同工坊 P1/P2 两笔在途并存，甲 20 元收入全部处于在途预留，可支付余额 0"))

    seq_before_reject = int(svc.data["accept_seq"])
    reject_err = None
    try:
        w.settle_payment(P_REJECT, "jia", 5)
    except NoPayableBalance as exc:
        reject_err = exc
    cks.append(chk(
        "S7-06-no-balance-payment-rejected-without-partial-accounts",
        isinstance(reject_err, NoPayableBalance) and P_REJECT not in svc.payments
        and int(svc.data["accept_seq"]) == seq_before_reject
        and int(_line(w, R1)["reserved"]) == 10
        and int(_line(w, R2)["reserved"]) == 10,
        f"余额为 0 时第三笔付款被拒（{reject_err}）；不建单、不占受理序、"
        f"不改预留，拒绝不留部分账目"))

    # 在两笔付款结果未明期间登记退款：指定 R2（收入 10）全额 10
    rf = w.settle_refund(RF, R2, 10)
    cks.append(chk(
        "S7-07-refund-during-two-inflight-payments-carries-outstanding",
        rf["amount"] == 10 and rf["recovered"] == 0
        and rf["status"] == "outstanding" and _out(w, RF) == 10
        and len(svc.offset_links) == 0
        and int(_line(w, R2)["offset"]) == 0
        and _pay(w, P1)["allocations"] == p1["allocations"]
        and _pay(w, P2)["allocations"] == p2["allocations"],
        "两笔在途付款占用全部自由收入期间，RF-S7-1（原包裹 R2，10 元=其收入上限）"
        "无合格收入可抵扣 → 全额结转；已安排付款的金额与逐包裹分配不被退款改写，"
        "在途金额不被当成可用款"))
    trace["stage_two_inflight_refund"] = {
        "jia_view": svc.workshop_view("jia"),
        "bank_account": w.bank.service.account(),
    }

    # 退款纪律：非法金额 / 超包裹上限 / 未知包裹 / 同号冲突 / 同号幂等
    err_bad_amount = err_cap = err_unknown = err_conflict = None
    try:
        w.settle_refund("RF-BAD-AMT", R1, 0)
    except InvalidSettlementAmount as exc:
        err_bad_amount = exc
    try:
        w.settle_refund("RF-CAP", R1, 11)
    except RefundCapExceeded as exc:
        err_cap = exc
    try:
        w.settle_refund("RF-UNKNOWN", "parcel-not-in-ledger", 1)
    except UnknownRevenueParcel as exc:
        err_unknown = exc
    try:
        w.settle_refund(RF, R2, 9)
    except RefundIdConflict as exc:
        err_conflict = exc
    rf_dup = w.settle_refund(RF, R2, 10)
    cks.append(chk(
        "S7-08-refund-validation-idempotency-and-conflict",
        isinstance(err_bad_amount, InvalidSettlementAmount)
        and isinstance(err_cap, RefundCapExceeded)
        and isinstance(err_unknown, UnknownRevenueParcel)
        and isinstance(err_conflict, RefundIdConflict)
        and rf_dup.get("duplicate") is True and set(svc.refunds) == {RF}
        and _ref(w, RF)["amount"] == 10 and _ref(w, RF)["recovered"] == 0,
        "退款金额须正整数；同一包裹累计退款≤收入（R1=10 登 11 被拒）；"
        "无收入包裹不能退款；同退款号不同内容冲突；同内容重送幂等"))

    p1_conflict = None
    try:
        w.settle_payment(P1, "jia", 13)
    except PaymentIdConflict as exc:
        p1_conflict = exc
    p1_dup = w.settle_payment(P1, "jia", 12)
    cks.append(chk(
        "S7-09-payment-id-conflict-and-idempotent-resend",
        isinstance(p1_conflict, PaymentIdConflict) and p1_dup.get("duplicate") is True
        and p1_dup["arranged_amount"] == 12
        and [(a["parcel_id"], a["amount"]) for a in p1_dup["allocations"]]
        == [(R1, 10), (R2, 2)] and set(svc.payments) == {P1, P2},
        f"同付款号改上限被 PaymentIdConflict 拒绝；同内容重送返回原安排"
        f"（不重新分配）；当前付款台账 {sorted(svc.payments)}"
        f"（被拒的 {P_REJECT} 未建单）"))

    # ---------- 阶段 4：P1 银行部分到账 + 回执丢失 + 银行重启 + 重送不重复扣款 ----------
    w.bus.set_link("settlement", False)   # 阻断发往结算服务的回执
    w.dispatch_payment_to_bank(P1)
    w.bus.set_link("settlement", True)
    bank_p1 = w.bank.service.get_payment(P1)
    blocked_replies = [r for r in w.msg_log.read()
                       if r.get("event") == "blocked"
                       and r.get("type") == "bank_pay_reply"]
    p1_after_lost = _pay(w, P1)
    cks.append(chk(
        "S7-10-p1-bank-partial-paid-9-and-receipt-lost",
        bank_p1 is not None and int(bank_p1["paid_amount"]) == 9
        and int(bank_p1["arranged_amount"]) == 12
        and w.bank.service.account()["balance"] == 0
        and len(blocked_replies) >= 1
        and p1_after_lost["status"] == PAY_IN_FLIGHT
        and p1_after_lost["bank_paid_amount"] is None
        and int(_line(w, R1)["reserved"]) == 10
        and int(_line(w, R2)["reserved"]) == 10,
        f"银行按 min(安排12, 余额9) 出款 9（部分到账）并落 bank.db；"
        f"bank_pay_reply 被链路阻断 {len(blocked_replies)} 条（回执丢失）；"
        f"结算侧 P1 仍显示在途、未拆到账，预留不动"))
    trace["stage_p1_partial_receipt_lost"] = {
        "bank_payment": bank_p1, "blocked_receipts": len(blocked_replies),
        "settlement_p1_status": _pay(w, P1)["status"]}

    w.crash_restart_bank()
    bank_p1_restarted = w.bank.service.get_payment(P1)
    dup_bank_pay = w.bank.service.pay(P1, "jia", 12)
    cks.append(chk(
        "S7-11-bank-restart-persists-result-and-resend-no-second-debit",
        bank_p1_restarted is not None and int(bank_p1_restarted["paid_amount"]) == 9
        and dup_bank_pay.get("duplicate") is True
        and int(dup_bank_pay["paid_amount"]) == 9
        and w.bank.service.account()["balance"] == 0
        and [p["payment_id"] for p in w.bank.service.list_payments()] == [P1],
        "银行进程 kill/重启后同一 bank.db 中 P1 最终结果（出款9）仍在；"
        "重送同一付款编号返回原结果且 duplicate，账户不二次扣款；"
        f"银行付款单 {[p['payment_id'] for p in w.bank.service.list_payments()]}"))

    # ---------- 阶段 5：P2 部分到账（7/8），回执正常 → 短款释放抵扣 ----------
    fund2 = w.fund_bank(7, "剧本7：再补充 7 元")
    w.dispatch_payment_to_bank(P2)
    p2_settled = _pay(w, P2)
    rf_after_p2 = _ref(w, RF)
    cks.append(chk(
        "S7-12-p2-partial-7-of-8-arrival-split-and-shortfall-offsets-refund",
        fund2["balance_after"] == 7
        and p2_settled["status"] == PAY_SETTLED
        and int(p2_settled["bank_paid_amount"]) == 7
        and p2_settled["arrivals"] == [{"parcel_id": R2, "arranged": 8, "arrived": 7}]
        and int(_line(w, R2)["arrived"]) == 7
        and int(_line(w, R2)["reserved"]) == 2   # 仍含 P1 对 R2 的 2 份额
        and int(_line(w, R2)["offset"]) == 1
        and int(rf_after_p2["recovered"]) == 1
        and int(rf_after_p2["amount"]) - int(rf_after_p2["recovered"]) == 9
        and [(l["refund_id"], l["parcel_id"], l["amount"])
             for l in svc.offset_links] == [(RF, R2, 1)],
        "P2 银行出款 min(8,7)=7；按原分配序 R2 实际到账 7；释放 1 元短款"
        "（P1 仍在途，其 R2 的 2 份额继续预留）；自由的 1 元按 FIFO 抵扣 RF，"
        "RF 已收回 1、尚欠 9，逐笔链接 OL-000001"))
    trace["stage_after_p2"] = {"jia_view": svc.workshop_view("jia")}

    # ---------- 阶段 6：结算重启 + 总线对账补应用丢失的 P1 + 重复回执幂等 ----------
    w.crash_restart_settlement()
    # 重启后 w.settlement 是从同一快照重建的新服务实例；后续必须通过新引用
    # 操作与断言（旧实例已注销，不能再作为台账权威）。
    svc = _svc(w)
    p1_reloaded = _pay(w, P1)
    rf_reloaded = _ref(w, RF)
    cks.append(chk(
        "S7-13-settlement-restart-rebuilds-arrangements-and-refund-links",
        p1_reloaded["status"] == PAY_IN_FLIGHT
        and p1_reloaded["arranged_amount"] == 12
        and [(a["parcel_id"], a["amount"]) for a in p1_reloaded["allocations"]]
        == [(R1, 10), (R2, 2)]
        and int(rf_reloaded["recovered"]) == 1
        and int(rf_reloaded["amount"]) - int(rf_reloaded["recovered"]) == 9
        and len(svc.offset_links) == 1,
        "结算服务用同一 settlement/ 快照重启：P1 原安排/逐包裹分配仍在且显示在途，"
        "RF 已抵扣关系（R2=1）重建"))

    queried = w.reconcile_settlement_via_bus()
    p1_settled = _pay(w, P1)
    rf_after_recon = _ref(w, RF)
    cks.append(chk(
        "S7-14-reconcile-applies-lost-p1-result-in-original-allocation-order",
        queried == [P1] and p1_settled["status"] == PAY_SETTLED
        and int(p1_settled["bank_paid_amount"]) == 9
        and p1_settled["arrivals"] == [
            {"parcel_id": R1, "arranged": 10, "arrived": 9},
            {"parcel_id": R2, "arranged": 2, "arrived": 0}]
        and int(_line(w, R1)["arrived"]) == 9 and int(_line(w, R1)["offset"]) == 1
        and int(_line(w, R1)["reserved"]) == 0
        and int(_line(w, R2)["arrived"]) == 7 and int(_line(w, R2)["offset"]) == 3
        and int(_line(w, R2)["reserved"]) == 0
        and int(rf_after_recon["recovered"]) == 4
        and int(rf_after_recon["amount"]) - int(rf_after_recon["recovered"]) == 6,
        "恢复通信后 bank_query 对账补落 P1 唯一结果 9：按原分配顺序 "
        "R1 到账9（短款1释放→抵扣RF）、R2 到账0（2份额释放→抵扣RF）；"
        "收敛后 RF 累计收回 4、尚欠 6；链接顺序 "
        "R2=1(P2短款) → R1=1 → R2=2(P1短款)"))
    trace["stage_after_reconcile"] = {"jia_view": svc.workshop_view("jia"),
                                      "queried": queried}

    # 重复的查询回执重放 / 重复应用同一结果：账目不再变化
    replay_env = w.replay_delivered(lambda e: (
        e.get("type") == "bank_query_reply"
        and e.get("payload", {}).get("payment_id") == P1))
    w.bus.pump_due()
    again = svc.apply_bank_result(P1, w.bank.service.get_payment(P1))
    cks.append(chk(
        "S7-15-duplicate-receipt-and-result-application-idempotent",
        bool(replay_env) and again.get("duplicate_result") is True
        and _out(w, RF) == 6
        and int(_line(w, R1)["arrived"]) == 9 and int(_line(w, R2)["arrived"]) == 7
        and len(svc.offset_links) == 3,
        "重放 P1 的 bank_query_reply 并重复应用同一最终结果：幂等无二次拆分、"
        "无新增抵扣链接（仍 3 条），在途付款不会因回执重复而重复到账"))

    # ---------- 阶段 7：甲改价 10→8；O7-3 新收入继续抵扣剩余欠款 ----------
    price_change = w.workshops["jia"].control_set_price(BLUE, 8)
    w.log(f"甲蓝改价 {price_change['old']}→{price_change['new']}（晚于 R1/R2 锁定；"
          f"原收入 10 元不改写）")
    w.submit("cust-s7-3", [BLUE, WHITE], idem_key="idem-s7-o3", order_id=O3,
             customer_name="林小满")
    assert w.wait_status(O3, OrderStatus.PROMISED), "S7 O3 未承诺"
    combo3 = [(l["ws_id"], l["color"], l["price"])
              for l in w.order(O3)["promise"]["lines"]]
    assert w.confirm_all_sent(O3)
    assert w.wait_terminal(O3), "S7 O3 未完成"
    w.bus.pump_due()
    ing3 = w.ingest_settlement()
    rf_final_jia = _ref(w, RF)
    jv = svc.workshop_view("jia")
    cks.append(chk(
        "S7-16-price-change-does-not-rewrite-original-revenue",
        price_change["old"] == 10 and price_change["new"] == 8
        and sorted(combo3) == sorted([("jia", BLUE, 8), ("ding", WHITE, 1)])
        and ing3["new_revenue_count"] == 2
        and int(_line(w, R1)["amount"]) == 10
        and int(_line(w, R2)["amount"]) == 10
        and int(_line(w, R3)["amount"]) == 8
        and w.workshops["jia"].snapshot()["color_cards"][BLUE]["price"] == 8,
        "甲现价已改 8、O3 锁 R3=8；但 R1/R2 结算收入与 mail.db 锁定价仍为 10，"
        "后来改价不改写原收入"))
    cks.append(chk(
        "S7-17-new-revenue-continues-offset-outstanding-refund",
        rf_final_jia["status"] == REF_RECOVERED
        and int(rf_final_jia["recovered"]) == 10
        and int(rf_final_jia["amount"]) - int(rf_final_jia["recovered"]) == 0
        and [(l["refund_id"], l["parcel_id"], l["amount"])
             for l in svc.offset_links] == [
                (RF, R2, 1), (RF, R1, 1), (RF, R2, 2), (RF, R3, 6)]
        and int(_line(w, R3)["offset"]) == 6
        and int(_line(w, R3)["arrived"]) == 0
        and line_free(_line(w, R3)) == 2,
        "恢复对账后新收入 R3=8 入账，按 FIFO 继续抵扣 RF 剩余 6 → 退款 10 元"
        "全部收回；R3 余 2 元为可用；逐笔抵扣链 4 对完整保留"))
    cks.append(chk(
        "S7-18-jia-final-ledger-identities-and-totals",
        jv["totals"]["revenue_total"] == 28
        and jv["totals"]["offset_total"] == 10
        and jv["totals"]["in_flight_total"] == 0
        and jv["totals"]["arrived_total"] == 16
        and jv["totals"]["available_total"] == 2
        and (int(_line(w, R1)["amount"]) == 10
             and int(_line(w, R1)["offset"]) + int(_line(w, R1)["arrived"]) == 10)
        and (int(_line(w, R2)["amount"]) == 10
             and int(_line(w, R2)["offset"]) + int(_line(w, R2)["arrived"]) == 10)
        and (int(_line(w, R3)["amount"]) == 8
             and int(_line(w, R3)["offset"]) == 6
             and line_free(_line(w, R3)) == 2),
        f"甲最终：收入28=抵扣10+到账16+可用2（R1: 抵1+到9；R2: 抵3+到7；"
        f"R3: 抵6+可用2）；所有在途已结清"))
    trace["stage_new_revenue_clears_debt"] = {"jia_view": jv}

    # ---------- 阶段 8：召回对照——未寄蓝片无收入，已寄丁白片有收入 ----------
    # 批次登记与色片绑定必须早于 O4 交接（包裹随片带出批次）；召回生效/范围
    # 同步则放在 O4 已承诺、包裹已落盘之后（与剧本6 同一时序）。
    w.register_glaze_batch("jia", "G-S7-RECALL", kind="raw",
                           note="剧本7：验证召回拦截片无收入、同单已寄兄弟片有收入")
    w.bind_glaze("jia", "jia-blue-4", PK7)

    w.submit("cust-s7-4", [BLUE, WHITE], idem_key="idem-s7-o4", order_id=O4,
             customer_name="钱进")
    assert w.wait_status(O4, OrderStatus.PROMISED), "S7 O4 未承诺"
    combo4 = [(l["ws_id"], l["color"], l["price"])
              for l in w.order(O4)["promise"]["lines"]]
    w.wait_parcels_received(O4)
    blue_piece = next(r["piece_id"] for r in w.mailing.service.all_parcels()
                      if r["parcel_id"] == R4_BLUE)

    rsvc = w.recall.service
    rsvc.issue_recall(RID7, {"ws_id": "jia", "batch_no": "G-S7-RECALL"})
    rsvc.activate_recall(RID7)
    w.recall.sync_scope(RID7)
    w.bus.pump_due()  # 范围 v1 写入 mail.db 并对已落盘的蓝片打 recall_hold

    white_confirm = w.mailing.control_confirm(W4)
    w.bus.pump_due()
    blue_block = w.mailing.control_confirm(R4_BLUE)
    assert w.wait_status(O4, OrderStatus.RECALL_INTERCEPTED), "S7 O4 未被召回拦截"
    w.bus.pump_due()
    o4rec = w.order(O4)
    ing4 = w.ingest_settlement()
    cks.append(chk(
        "S7-20-recalled-unshipped-piece-no-revenue-but-shipped-sibling-earns",
        sorted(combo4) == sorted([("jia", BLUE, 8), ("ding", WHITE, 1)])
        and blue_piece == "jia-blue-4"
        and white_confirm.get("status") == "sent"
        and blue_block.get("ok") is False and blue_block.get("reason") == "recall_blocked"
        and o4rec["status"] == OrderStatus.RECALL_INTERCEPTED
        and o4rec["promise"]["total"] == 9
        and R4_BLUE not in svc.revenue
        and W4 in svc.revenue and int(_line(w, W4)["amount"]) == 1
        and set(p for p in svc.revenue if p.startswith(f"parcel-{O4}-")) == {W4}
        and ing4["new_revenue_count"] == 1,
        f"O4 组合 {combo4}，蓝片 {blue_piece} 命中召回被闸门拦截"
        f"（{blue_block.get('reason')}），订单 RECALL_INTERCEPTED、9 元锁价不变；"
        f"蓝片未确认寄出→结算无收入；同单丁白 {W4} 已寄出→丁工坊收入 1 元"
        f"（本次入账 {ing4['new_revenue_count']} 笔）"))

    # O4 之后再把甲蓝改成 99：所有历史收入（含 O4 的 8 元锁价）仍不改写
    w.workshops["jia"].control_set_price(BLUE, 99)
    historical_amounts = [int(_line(w, p)["amount"])
                          for p in (R1, R2, R3, W1, W2, W3, W4)]
    cks.append(chk("S7-19-historical-revenue-immune-to-later-price-change",
                   historical_amounts == [10, 10, 8, 1, 1, 1, 1],
                   "甲蓝在 O3 后改 8、O4 后再改 99；历史收入 R1/R2/R3 仍为 "
                   "10/10/8，丁 W1..W4 仍各为 1（后来改价不改写原收入）"))

    # ---------- 阶段 9：丁工坊多笔收入 + 一笔全额到账付款（工坊隔离） ----------
    fund3 = w.fund_bank(10, "剧本7：为丁工坊付款补充 10 元")
    pd = w.settle_payment(PD, "ding", 3)
    w.dispatch_payment_to_bank(PD)
    pd_settled = _pay(w, PD)
    dv = svc.workshop_view("ding")
    ding_alloc_parcels = [a["parcel_id"] for a in pd["allocations"]]
    cks.append(chk(
        "S7-21-ding-workshop-payment-fifo-full-arrival-and-isolation",
        fund3["balance_after"] == 10
        and pd["arranged_amount"] == 3
        and ding_alloc_parcels == [W1, W2, W3]
        and pd_settled["status"] == PAY_SETTLED
        and int(pd_settled["bank_paid_amount"]) == 3
        and [a["arrived"] for a in pd_settled["arrivals"]] == [1, 1, 1]
        and dv["totals"]["revenue_total"] == 4
        and dv["totals"]["arrived_total"] == 3
        and dv["totals"]["available_total"] == 1
        and dv["totals"]["offset_total"] == 0
        and {p["payment_id"] for p in dv["payments"]} == {PD}
        and {r["refund_id"] for r in dv["refunds"]} == set(),
        f"丁工坊 W1..W4 各1元；PAY-DING-1 上限3 按最早收入分配 {ding_alloc_parcels}，"
        f"银行余额充足全额出款3并逐片到账；W4=1 留可用；丁视图不含甲的退款/付款"
        f"（工坊台账按 ws_id 隔离）"))

    # ---------- 阶段 10：银行总账守恒 + 全量查询渲染 + 落盘产物 ----------
    bank_account = w.bank.service.account()
    bank_pays = w.bank.service.list_payments()
    fund_events = [e for e in w.bank.service.events()
                  if e["kind"] == "account_funded"]
    funded_total = sum(e["detail_obj"]["amount"] for e in fund_events)
    paid_total = sum(int(p["paid_amount"]) for p in bank_pays)
    cks.append(chk(
        "S7-22-bank-ledger-conservation-and-one-result-per-payment",
        funded_total == 26 and paid_total == 19
        and int(bank_account["balance"]) == funded_total - paid_total == 7
        and {p["payment_id"] for p in bank_pays} == {P1, P2, PD}
        and all(int(p["duplicate_count"]) >= 0 for p in bank_pays)
        and int(bank_pays[0]["paid_amount"]) == 9
        and {p["payment_id"]: int(p["paid_amount"]) for p in bank_pays}
        == {P1: 9, P2: 7, PD: 3},
        f"银行注资合计 {funded_total}=9+7+10；出款合计 {paid_total}=9+7+3；"
        f"账户余额 {bank_account['balance']}；三个付款编号各只有一条最终记账"
        f"（重送只增 duplicate_count）"))

    full_view = svc.all_workshops_view()
    rendered = SettlementService.render_all(full_view)
    for line in rendered.splitlines():
        w.log(line)
    (w.root / "settlement_ledger.txt").write_text(rendered, encoding="utf-8")

    # 落盘快照可独立重读（模拟结算服务再次重启/CLI 打开）
    from pottery.store import read_json
    snap = read_json(w.root / "settlement" / "settlement_state.json", default={})
    cks.append(chk(
        "S7-23-settlement-snapshot-and-audit-persisted",
        set(snap.get("revenue", {})) == {R1, W1, R2, W2, R3, W3, W4}
        and set(snap.get("refunds", {})) == {RF}
        and set(snap.get("payments", {})) == {P1, P2, PD}
        and len(snap.get("offset_links", [])) == 4
        and (w.root / "settlement" / "settlement_events.jsonl").exists()
        and (w.root / "bank" / "bank.db").exists(),
        "settlement_state.json 含 7 笔收入/1 笔退款/3 笔付款/4 条抵扣链接；"
        "settlement_events.jsonl 与 bank/bank.db 均落盘"))

    trace["final_view"] = full_view
    trace["bank"] = {"account": bank_account, "payments": bank_pays,
                     "funded_total": funded_total, "paid_total": paid_total}
    trace["required_beats"] = {
        "two_inflight_payments_during_refund": True,
        "one_partial_bank_arrival_with_lost_receipt": True,
        "bank_and_settlement_restarted_separately": True,
        "reconciliation_completes_inflight_settlement": True,
        "new_revenue_continues_offsetting_debt": True,
        "recalled_sibling_unshipped_has_no_revenue": True,
    }
    out_path = w.root / "settlement_report.json"
    out_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    w.log(f"货款结算结构化演示产物：{out_path}")
    return cks
