"""工坊货款结算服务：收入确认、退款抵扣、付款安排与到账拆分。

领域规则（对应“按真实寄出的色片领取货款”题面）
------------------------------------------------
1. **收入以独立寄出端已确认寄出的包裹为唯一依据**：``ingest_mailing``
   读取寄出端 SQLite（``mail.db``）的 parcels，只有 ``status='sent'`` 的
   包裹确认收入；每个 ``parcel_id`` 只入账一次，收入额固定为包裹的
   **原锁定价** ``locked_price``。工坊后来改价、订单状态变化都不改写。
   同订单另一片因召回等原因未寄出，不影响该已寄出片的收入。
2. **退款登记**：客服按 ``退款编号 + 原包裹 + 正整数金额`` 登记一笔已办妥
   退款；同一包裹累计退款不得超过该包裹收入。退款编号同内容重送幂等，
   同编号不同内容拒绝。退款从**所属工坊**的货款中收回。
3. **FIFO 逐笔抵扣**：每个受理项（收入入账 / 退款登记 / 付款结果释放）都
   带全局单调的 ``accepted_seq``。结算把工坊内
   「尚未到账（``arrived``）且未安排在途付款（``reserved``）」的剩余收入，
   与「尚未收回的退款」按受理先后做贪心 FIFO 配对，每一笔配对写入
   ``offset_links``（保留逐笔抵扣关系，允许一笔退款拆多包裹、一片收入
   被多笔退款抵扣）。
4. **付款安排**：运营按 ``付款编号 + 工坊 + 正整数上限 cap`` 申请；
   可支付余额 = 抵扣后仍自由（``amount - offset - reserved - arrived``）
   的收入合计。安排额 = ``min(cap, 余额)``，按收入受理顺序“最早剩余收入”
   逐包裹分配并**立即固定**；受理后这些份额计入 ``reserved``，在银行最终
   结果明确前不能再用于抵扣或其他付款。余额为 0 一律拒绝，且拒绝不写任何
   账目（先校验/试算，后一次性落盘）。同一付款编号同内容重送返回原安排；
   同编号不同内容冲突拒绝。同工坊可同时存在多笔在途付款。
5. **银行结果落账**：银行按付款编号给出唯一最终出款额 ``paid``
   （= min(安排额, 银行当时余额)，可部分、可为零）。结算按**本次原分配
   顺序**把 ``paid`` 拆到各包裹（顺序内 FIFO）：增加各包裹 ``arrived``，
   释放该付款全部 ``reserved``；未到账部分回到自由池并立即参与退款抵扣或
   下次付款。已到账历史永不因新退款改写。重复回执/重复应用幂等。
6. **持久化与重启**：结算服务拥有独立目录 ``settlement/``
   （``settlement_state.json`` 原子快照 + ``settlement_events.jsonl``
   审计 + ``offset_links`` 台账）；重启即从磁盘重建。银行是另一个独立
   SQLite 服务（``bank/``），二者可分别重启；回执丢失/延迟/重复后可经
   总线查询或 CLI 直读 ``bank.db`` 对账，补做在途付款结算。

查询视图 :meth:`workshop_view` 逐包裹给出 收入 / 已抵扣 / 在途 / 实际到账 /
可用，并列未收回退款明细与每笔付款的原安排、逐包裹分配、最终到账分配。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .bank import BankService
from .bus import Actor, Bus
from .model import color_cn
from .store import Clock, DurableState

SETTLEMENT_ADDR = "settlement"

# 付款状态
PAY_IN_FLIGHT = "in_flight"    # 已受理、分配已固定，银行最终结果尚未落账
PAY_SETTLED = "settled"        # 已拿到银行唯一最终结果并完成逐包裹到账拆分

# 退款收回状态
REF_OUTSTANDING = "outstanding"   # 一笔都未收回
REF_PARTIAL = "partial"           # 部分收回
REF_RECOVERED = "recovered"       # 全部抵扣收回


class SettlementError(RuntimeError):
    """货款结算通用错误。"""


class InvalidSettlementAmount(SettlementError):
    """金额不是正整数。"""


class UnknownRevenueParcel(SettlementError):
    """退款/分配引用的包裹没有已确认寄出的收入记录。"""


class RefundCapExceeded(SettlementError):
    """同一包裹累计退款超过其原收入。"""


class RefundIdConflict(SettlementError):
    """同一退款编号被用于不同内容。"""


class PaymentIdConflict(SettlementError):
    """同一付款编号被用于不同工坊/上限。"""


class NoPayableBalance(SettlementError):
    """工坊当前没有可安排付款的余额。"""


class UnknownSettlementPayment(SettlementError):
    """结算台账中没有该付款编号。"""


def positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise InvalidSettlementAmount(f"{name} 必须是正整数，收到 {value!r}")
    return value


def line_free(line: Dict[str, Any]) -> int:
    """包裹收入当前可自由支配（可抵扣 / 可安排付款）的金额。"""
    return (int(line["amount"]) - int(line.get("offset", 0))
            - int(line.get("reserved", 0)) - int(line.get("arrived", 0)))


def refund_status(rec: Dict[str, Any]) -> str:
    if int(rec["recovered"]) >= int(rec["amount"]):
        return REF_RECOVERED
    if int(rec["recovered"]) > 0:
        return REF_PARTIAL
    return REF_OUTSTANDING


class SettlementService:
    """结算台账核心（与传输无关；actor / CLI / 剧本共用）。"""

    def __init__(self, state_dir: Path | str, clock: Optional[Clock] = None) -> None:
        self.dir = Path(state_dir)
        self.clock = clock or Clock()
        self.store = DurableState(self.dir, "settlement_state.json",
                                  log_name="settlement_events.jsonl")
        d = self.store.data
        d.setdefault("accept_seq", 0)          # 收入/退款/付款共用的受理序号
        d.setdefault("revenue", {})           # parcel_id -> 逐包裹收入行
        d.setdefault("refunds", {})           # refund_id -> 退款单
        d.setdefault("payments", {})          # payment_id -> 付款安排单
        d.setdefault("offset_links", [])      # 逐笔抵扣配对台账（只增）
        self.store.save()

    # ---------- 便捷访问 ----------
    @property
    def data(self) -> Dict[str, Any]:
        return self.store.data

    @property
    def revenue(self) -> Dict[str, Dict[str, Any]]:
        return self.data["revenue"]

    @property
    def refunds(self) -> Dict[str, Dict[str, Any]]:
        return self.data["refunds"]

    @property
    def payments(self) -> Dict[str, Dict[str, Any]]:
        return self.data["payments"]

    @property
    def offset_links(self) -> List[Dict[str, Any]]:
        return self.data["offset_links"]

    def _next_seq(self) -> int:
        self.data["accept_seq"] = int(self.data.get("accept_seq", 0)) + 1
        return self.data["accept_seq"]

    # ---------- 1) 收入确认：以寄出端落盘 sent 为权威，每包裹一次 ----------
    def ingest_mailing(self, mail_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        """把寄出端 parcels 行中所有 ``sent`` 包裹确认为工坊收入。

        已入账 parcel 幂等跳过（金额永不重写）；未 sent 的包裹不产生收入、
        也不占用受理序号。新收入按 ``(received_tick, parcel_id)`` 确定性
        排序后依次取得受理序号。
        """
        planned: List[Dict[str, Any]] = []
        skipped_existing = 0
        for row in sorted(mail_rows or [],
                          key=lambda r: (r.get("received_tick")
                                         if r.get("received_tick") is not None else 0,
                                         str(r.get("parcel_id", "")))):
            pid = row.get("parcel_id")
            if not pid:
                continue
            if pid in self.revenue:
                skipped_existing += 1
                continue
            if row.get("status") != "sent":
                continue
            price = row.get("locked_price")
            if price is None:
                raise SettlementError(
                    f"已寄出包裹 {pid} 缺少原锁定价 locked_price，无法确认收入")
            amount = int(price)
            if amount <= 0:
                raise SettlementError(
                    f"已寄出包裹 {pid} 的原锁定价必须为正整数，收到 {price!r}")
            planned.append(row)

        new_lines: List[Dict[str, Any]] = []
        affected_ws: set[str] = set()
        for row in planned:
            pid = row["parcel_id"]
            seq = self._next_seq()
            ws_id = str(row.get("ws_id") or "")
            line = {
                "parcel_id": pid,
                "order_id": row.get("order_id"),
                "color": row.get("color"),
                "color_cn": color_cn(str(row.get("color", ""))),
                "ws_id": ws_id,
                "ws_name": row.get("ws_name") or ws_id,
                "piece_id": row.get("piece_id"),
                "amount": int(row["locked_price"]),   # 原锁定价，固定不改写
                "accepted_seq": seq,
                "accepted_tick": self.clock.now(),
                "offset": 0,      # 已抵扣退款额
                "reserved": 0,    # 已安排在途付款的分配额（结果未明）
                "arrived": 0,     # 银行最终实际到账额
            }
            self.revenue[pid] = line
            new_lines.append(line)
            affected_ws.add(ws_id)
            self.store.event("revenue_recognized",
                             parcel_id=pid, order_id=line["order_id"],
                             color=line["color"], ws_id=ws_id,
                             ws_name=line["ws_name"], piece_id=line["piece_id"],
                             amount=line["amount"], accepted_seq=seq,
                             accepted_tick=line["accepted_tick"],
                             mail_sent_tick=row.get("sent_tick"))
        for ws_id in sorted(affected_ws):
            self._offset_sweep(ws_id)
        self.store.save()
        by_ws: Dict[str, Dict[str, int]] = {}
        for ln in new_lines:
            b = by_ws.setdefault(ln["ws_id"], {"count": 0, "amount": 0})
            b["count"] += 1
            b["amount"] += ln["amount"]
        return {
            "new_revenue_count": len(new_lines),
            "new_revenue_amount": sum(l["amount"] for l in new_lines),
            "skipped_existing": skipped_existing,
            "lines": [{"parcel_id": l["parcel_id"], "ws_id": l["ws_id"],
                       "amount": l["amount"], "accepted_seq": l["accepted_seq"]}
                      for l in new_lines],
            "by_workshop": by_ws,
        }

    # ---------- 2) 退款登记（幂等 / 冲突 / 包裹累计上限） ----------
    def register_refund(self, refund_id: str, parcel_id: str,
                        amount: int) -> Dict[str, Any]:
        """登记一笔已办妥的售后退款并立即做 FIFO 抵扣。

        同 ``refund_id`` 且 ``(parcel_id, amount)`` 相同 → 幂等返回原单；
        同号内容不同 → :class:`RefundIdConflict`；包裹无收入/超额/金额非法
        → 对应错误，且不写入任何台账。
        """
        rid = str(refund_id).strip()
        pid = str(parcel_id).strip()
        amt = positive_int(amount, "退款金额")
        if not rid:
            raise SettlementError("退款编号不能为空")
        if not pid:
            raise SettlementError("原包裹编号不能为空")

        existing = self.refunds.get(rid)
        if existing is not None:
            if existing["parcel_id"] == pid and int(existing["amount"]) == amt:
                self.store.event("refund_register_idempotent", refund_id=rid,
                                 parcel_id=pid, amount=amt, tick=self.clock.now())
                self.store.save()
                return {**existing, "duplicate": True}
            raise RefundIdConflict(
                f"退款编号 {rid} 已受理（原包裹 {existing['parcel_id']}，"
                f"金额 {existing['amount']}）；不能用同一编号登记不同内容"
                f"（本次包裹 {pid}，金额 {amt}）")

        line = self.revenue.get(pid)
        if line is None:
            raise UnknownRevenueParcel(
                f"退款原包裹 {pid} 在结算台账中没有『已确认寄出』收入；"
                f"未确认寄出的片没有收入，不能登记退款")
        ws_id = line["ws_id"]
        already = sum(int(r["amount"]) for r in self.refunds.values()
                     if r["parcel_id"] == pid)
        if already + amt > int(line["amount"]):
            raise RefundCapExceeded(
                f"包裹 {pid} 原收入 {line['amount']} 元，已登记退款累计 "
                f"{already} 元，本次 {amt} 元将超过上限 "
                f"{line['amount']} 元（同一包裹累计退款不得超过其收入）")

        seq = self._next_seq()
        rec = {
            "refund_id": rid,
            "parcel_id": pid,            # 客服指定的原包裹（额度校验凭据）
            "ws_id": ws_id,              # 退款从所属工坊货款收回
            "amount": amt,
            "accepted_seq": seq,
            "accepted_tick": self.clock.now(),
            "recovered": 0,
            "status": REF_OUTSTANDING,
            "links": [],                 # 本退款的逐笔抵扣关系（精简副本）
        }
        self.refunds[rid] = rec
        self.store.event("refund_registered", refund_id=rid, parcel_id=pid,
                         ws_id=ws_id, amount=amt, accepted_seq=seq,
                         accepted_tick=rec["accepted_tick"],
                         parcel_revenue=line["amount"],
                         prior_refund_total=already)
        self._offset_sweep(ws_id)
        rec["status"] = refund_status(rec)
        self.store.save()
        return {**rec, "duplicate": False}

    # ---------- 3) FIFO 抵扣引擎 ----------
    def _offset_sweep(self, ws_id: str) -> List[Dict[str, Any]]:
        """把工坊内自由收入与未收回退款按受理先后贪心配对到收敛。

        配对顺序：最旧的未收回退款（``accepted_seq`` 最小）× 最旧的尚有
        自由额的收入包裹（``accepted_seq`` 最小），每对取 ``min(缺口, 自由)``，
        允许拆分；每一笔配对写一条 :data:`offset_links` 与事件。幂等：
        状态已收敛时重复调用不产生新配对。
        """
        made: List[Dict[str, Any]] = []
        while True:
            refund = min(
                (r for r in self.refunds.values()
                 if r["ws_id"] == ws_id and int(r["recovered"]) < int(r["amount"])),
                key=lambda r: int(r["accepted_seq"]), default=None)
            if refund is None:
                break
            need = int(refund["amount"]) - int(refund["recovered"])
            line = min(
                (ln for ln in self.revenue.values()
                 if ln["ws_id"] == ws_id and line_free(ln) > 0),
                key=lambda ln: int(ln["accepted_seq"]), default=None)
            if line is None:
                break  # 没有符合条件的收入：退款结转，等后来收入/结果释放
            take = min(need, line_free(line))
            if take <= 0:
                break
            line["offset"] = int(line.get("offset", 0)) + take
            refund["recovered"] = int(refund.get("recovered", 0)) + take
            link_id = f"OL-{len(self.offset_links) + 1:06d}"
            link = {
                "link_id": link_id,
                "refund_id": refund["refund_id"],
                "parcel_id": line["parcel_id"],
                "ws_id": ws_id,
                "amount": take,
                "refund_accepted_seq": int(refund["accepted_seq"]),
                "revenue_accepted_seq": int(line["accepted_seq"]),
                "tick": self.clock.now(),
            }
            self.offset_links.append(link)
            refund.setdefault("links", []).append(
                {"link_id": link_id, "parcel_id": line["parcel_id"], "amount": take})
            refund["status"] = refund_status(refund)
            made.append(link)
            self.store.event("refund_offset", **link)
        return made

    # ---------- 4) 付款安排（固定金额 + 逐包裹分配，受理即锁定） ----------
    def payable_balance(self, ws_id: str) -> int:
        """工坊当前可安排付款的余额 = 抵扣后、扣除在途预留与已到账后的自由收入。"""
        return sum(line_free(ln) for ln in self.revenue.values()
                   if ln["ws_id"] == ws_id)

    def schedule_payment(self, payment_id: str, ws_id: str,
                         cap: int) -> Dict[str, Any]:
        """受理一笔付款安排。

        * ``cap`` 是运营希望支付的正整数上限；实际安排额 = ``min(cap,
          当时可支付余额)``，按最早剩余收入逐包裹 FIFO 分配；
        * 受理成功即固定 ``arranged_amount`` 与 ``allocations`` 并预留收入，
          此后这些份额不得再用于抵扣或其他付款；
        * 余额为 0 抛 :class:`NoPayableBalance`（不建单、不占序号、不改账）；
        * 同号同内容幂等返回原单（含最终结果），同号不同内容冲突拒绝。
        """
        pid = str(payment_id).strip()
        ws = str(ws_id).strip()
        capv = positive_int(cap, "付款上限")
        if not pid:
            raise SettlementError("付款编号不能为空")
        if not ws:
            raise SettlementError("付款必须指定工坊 id")

        existing = self.payments.get(pid)
        if existing is not None:
            if existing["ws_id"] == ws and int(existing["cap"]) == capv:
                self.store.event("payment_accept_idempotent", payment_id=pid,
                                 ws_id=ws, cap=capv, tick=self.clock.now())
                self.store.save()
                return {**existing, "duplicate": True}
            raise PaymentIdConflict(
                f"付款编号 {pid} 已受理给工坊 {existing['ws_id']}（上限 "
                f"{existing['cap']}，安排 {existing['arranged_amount']}）；"
                f"不能用同一编号改给工坊 {ws} 或改上限 {capv}")

        # 先把可能因历史释放而待配对的抵扣收敛，再计算可支付余额
        self._offset_sweep(ws)
        balance = self.payable_balance(ws)
        if balance <= 0:
            raise NoPayableBalance(
                f"工坊 {ws} 当前可支付余额为 0（收入均已抵扣/在途/到账）；"
                f"付款 {pid} 不予受理，未留下任何账目")

        want = min(capv, balance)
        # 试算分配（最早剩余收入优先）；全部计算完成后才改状态
        ordered = sorted((ln for ln in self.revenue.values() if ln["ws_id"] == ws),
                         key=lambda ln: int(ln["accepted_seq"]))
        allocations: List[Dict[str, Any]] = []
        remaining = want
        plan: List[tuple[Dict[str, Any], int]] = []
        for ln in ordered:
            free = line_free(ln)
            if free <= 0 or remaining <= 0:
                continue
            take = min(remaining, free)
            allocations.append({"parcel_id": ln["parcel_id"], "amount": take,
                                "revenue_accepted_seq": int(ln["accepted_seq"])})
            plan.append((ln, take))
            remaining -= take
        assert sum(a["amount"] for a in allocations) == want

        seq = self._next_seq()
        now = self.clock.now()
        rec = {
            "payment_id": pid,
            "ws_id": ws,
            "cap": capv,
            "arranged_amount": want,          # 受理即固定，后续不可改写
            "accepted_seq": seq,
            "accepted_tick": now,
            "status": PAY_IN_FLIGHT,
            "allocations": allocations,        # 原分配顺序（银行到账拆分依据）
            "dispatch_count": 0,
            "last_dispatch_tick": None,
            "bank_paid_amount": None,         # 银行唯一最终出款额
            "arrivals": [],                   # 按原分配顺序的逐包裹实际到账
            "bank_result": None,
            "settled_tick": None,
            "history": [{"tick": now, "event": "accepted",
                         "arranged_amount": want, "allocations": allocations}],
        }
        self.payments[pid] = rec
        for ln, take in plan:
            ln["reserved"] = int(ln.get("reserved", 0)) + take
        self.store.event("payment_accepted", payment_id=pid, ws_id=ws, cap=capv,
                         arranged_amount=want, accepted_seq=seq,
                         accepted_tick=now, allocations=allocations,
                         payable_balance_at_accept=balance)
        self.store.save()
        return {**rec, "duplicate": False}

    def mark_dispatched(self, payment_id: str) -> Dict[str, Any]:
        """记录一次向银行下发付款指令（重送计数；银行侧按编号幂等）。"""
        rec = self.payments.get(payment_id)
        if rec is None:
            raise UnknownSettlementPayment(f"未知付款编号 {payment_id}")
        rec["dispatch_count"] = int(rec.get("dispatch_count", 0)) + 1
        rec["last_dispatch_tick"] = self.clock.now()
        rec["history"].append({"tick": self.clock.now(), "event": "dispatched_to_bank",
                               "dispatch_count": rec["dispatch_count"]})
        self.store.event("payment_dispatched", payment_id=payment_id,
                         dispatch_count=rec["dispatch_count"],
                         tick=self.clock.now())
        self.store.save()
        return rec

    # ---------- 5) 银行最终结果落账：按原分配顺序拆到包裹 ----------
    def apply_bank_result(self, payment_id: str,
                          bank_result: Dict[str, Any]) -> Dict[str, Any]:
        """应用银行对某付款编号的唯一最终结果（回执/对账共用，幂等）。

        ``bank_result`` 至少含 ``paid_amount``（或 ``paid``）。按付款
        ``allocations`` 的原始顺序把实际出款额逐包裹拆分；释放全部在途预留；
        未到账部分回到自由池并触发退款抵扣收敛。
        """
        pid = str(payment_id).strip()
        rec = self.payments.get(pid)
        if rec is None:
            raise UnknownSettlementPayment(f"未知付款编号 {pid}，无法应用银行结果")
        paid = int(bank_result.get("paid_amount", bank_result.get("paid", 0)))
        if paid < 0 or paid > int(rec["arranged_amount"]):
            raise SettlementError(
                f"付款 {pid} 银行出款额 {paid} 超出原安排 "
                f"{rec['arranged_amount']} 或为负，拒绝落账")

        if rec["status"] == PAY_SETTLED:
            if int(rec["bank_paid_amount"]) == paid:
                self.store.event("payment_result_duplicate", payment_id=pid,
                                 paid_amount=paid, tick=self.clock.now())
                self.store.save()
                return {**rec, "duplicate_result": True}
            raise SettlementError(
                f"付款 {pid} 已有唯一最终结果 {rec['bank_paid_amount']}，"
                f"不能再应用不同结果 {paid}（一笔付款只有一次最终到账结果）")

        remaining = paid
        arrivals: List[Dict[str, Any]] = []
        for a in rec["allocations"]:  # 严格按本次原分配顺序
            alloc_amt = int(a["amount"])
            arrive = min(alloc_amt, remaining)
            remaining -= arrive
            ln = self.revenue[a["parcel_id"]]
            ln["reserved"] = int(ln.get("reserved", 0)) - alloc_amt
            ln["arrived"] = int(ln.get("arrived", 0)) + arrive
            arrivals.append({"parcel_id": a["parcel_id"],
                             "arranged": alloc_amt, "arrived": arrive})
        rec["status"] = PAY_SETTLED
        rec["bank_paid_amount"] = paid
        rec["arrivals"] = arrivals
        rec["settled_tick"] = self.clock.now()
        rec["bank_result"] = {
            "duplicate": bool(bank_result.get("duplicate", False)),
            "balance_after": bank_result.get("balance_after"),
            "processed_tick": bank_result.get("processed_tick"),
        }
        rec["history"].append({"tick": rec["settled_tick"], "event": "bank_settled",
                               "bank_paid_amount": paid, "arrivals": arrivals})
        self.store.event("payment_settled", payment_id=pid, ws_id=rec["ws_id"],
                         arranged_amount=rec["arranged_amount"],
                         bank_paid_amount=paid, arrivals=arrivals,
                         receipt_duplicate=bool(bank_result.get("duplicate", False)),
                         tick=rec["settled_tick"])
        # 未到账释放的收入重新可用于抵扣（或下次付款）
        self._offset_sweep(rec["ws_id"])
        self.store.save()
        return {**rec, "duplicate_result": False}

    def reconcile_from_bank(self, bank: BankService) -> List[str]:
        """恢复对账：直读独立银行 SQLite，把所有在途付款的最终结果补落账。"""
        applied: List[str] = []
        for pid, rec in list(self.payments.items()):
            if rec["status"] != PAY_IN_FLIGHT:
                continue
            row = bank.get_payment(pid)
            if row is None:
                continue
            self.apply_bank_result(pid, row)
            applied.append(pid)
        return applied

    # ---------- 6) 查询视图 ----------
    def workshop_view(self, ws_id: str) -> Dict[str, Any]:
        ws = str(ws_id).strip()
        lines = sorted((ln for ln in self.revenue.values() if ln["ws_id"] == ws),
                      key=lambda ln: int(ln["accepted_seq"]))
        ws_name = next((ln["ws_name"] for ln in lines if ln.get("ws_name")), ws)

        parcel_views: List[Dict[str, Any]] = []
        for ln in lines:
            pid = ln["parcel_id"]
            pay_allocs = [
                {"payment_id": p["payment_id"], "amount": int(a["amount"]),
                 "status": p["status"]}
                for p in sorted(self.payments.values(),
                                 key=lambda x: int(x["accepted_seq"]))
                for a in p["allocations"] if a["parcel_id"] == pid]
            parcel_views.append({
                "parcel_id": pid,
                "order_id": ln.get("order_id"),
                "color": ln.get("color"),
                "color_cn": ln.get("color_cn") or color_cn(str(ln.get("color", ""))),
                "piece_id": ln.get("piece_id"),
                "accepted_seq": ln["accepted_seq"],
                "accepted_tick": ln.get("accepted_tick"),
                "revenue_amount": int(ln["amount"]),       # 原锁定价收入
                "offset_amount": int(ln.get("offset", 0)),  # 已抵扣额
                "in_flight_amount": int(ln.get("reserved", 0)),  # 在途额
                "arrived_amount": int(ln.get("arrived", 0)),   # 实际到账额
                "available_amount": line_free(ln),          # 可用额
                "offset_links": [l for l in self.offset_links if l["parcel_id"] == pid],
                "payment_allocations": pay_allocs,
            })

        refund_views = [self._refund_view(r) for r in
                         sorted((r for r in self.refunds.values() if r["ws_id"] == ws),
                                key=lambda r: int(r["accepted_seq"]))]
        payment_views = [self._payment_view(p) for p in
                         sorted((p for p in self.payments.values() if p["ws_id"] == ws),
                                key=lambda p: int(p["accepted_seq"]))]

        totals = {
            "revenue_total": sum(v["revenue_amount"] for v in parcel_views),
            "offset_total": sum(v["offset_amount"] for v in parcel_views),
            "in_flight_total": sum(v["in_flight_amount"] for v in parcel_views),
            "arrived_total": sum(v["arrived_amount"] for v in parcel_views),
            "available_total": sum(v["available_amount"] for v in parcel_views),
            "refund_count": len(refund_views),
            "refund_amount_total": sum(r["amount"] for r in refund_views),
            "refund_recovered_total": sum(r["recovered"] for r in refund_views),
            "refund_outstanding_total": sum(r["outstanding"] for r in refund_views),
            "payment_count": len(payment_views),
            "payment_in_flight_count": sum(1 for p in payment_views
                                           if p["status"] == PAY_IN_FLIGHT),
            "payment_arranged_total": sum(p["arranged_amount"] for p in payment_views),
            "payment_arrived_total": sum(p["bank_paid_amount"] or 0
                                        for p in payment_views if p["status"] == PAY_SETTLED),
        }
        return {"ws_id": ws, "ws_name": ws_name, "totals": totals,
                "parcels": parcel_views, "refunds": refund_views,
                "payments": payment_views}

    def _refund_view(self, r: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "refund_id": r["refund_id"], "parcel_id": r["parcel_id"],
            "ws_id": r["ws_id"], "amount": int(r["amount"]),
            "accepted_seq": int(r["accepted_seq"]),
            "accepted_tick": r.get("accepted_tick"),
            "recovered": int(r["recovered"]),
            "outstanding": int(r["amount"]) - int(r["recovered"]),
            "status": r.get("status") or refund_status(r),
            "status_cn": {REF_OUTSTANDING: "尚未收回", REF_PARTIAL: "部分收回",
                          REF_RECOVERED: "已全部抵扣"}[r.get("status")
                                                        or refund_status(r)],
            "links": list(r.get("links", [])),
        }

    def _payment_view(self, p: Dict[str, Any]) -> Dict[str, Any]:
        status_cn = "在途（结果未明）" if p["status"] == PAY_IN_FLIGHT else "已到账结清"
        return {
            "payment_id": p["payment_id"], "ws_id": p["ws_id"],
            "cap": int(p["cap"]), "arranged_amount": int(p["arranged_amount"]),
            "accepted_seq": int(p["accepted_seq"]),
            "accepted_tick": p.get("accepted_tick"),
            "status": p["status"], "status_cn": status_cn,
            "allocations": list(p["allocations"]),          # 原安排与逐包裹分配
            "dispatch_count": int(p.get("dispatch_count", 0)),
            "bank_paid_amount": p.get("bank_paid_amount"),  # 银行最终到账合计
            "arrivals": list(p.get("arrivals", [])),        # 最终逐包裹到账分配
            "settled_tick": p.get("settled_tick"),
        }

    def all_workshops_view(self) -> Dict[str, Any]:
        ws_ids = sorted({ln["ws_id"] for ln in self.revenue.values()}
                        | {r["ws_id"] for r in self.refunds.values()}
                        | {p["ws_id"] for p in self.payments.values()})
        return {"accept_seq": int(self.data.get("accept_seq", 0)),
                "workshops": [self.workshop_view(ws) for ws in ws_ids],
                "offset_links": list(self.offset_links)}

    # ---------- 中文渲染（CLI / 演示共用） ----------
    @staticmethod
    def render_workshop(v: Dict[str, Any]) -> str:
        t = v["totals"]
        lines: List[str] = []
        lines.append("-" * 78)
        lines.append(f"工坊 {v['ws_name']}（{v['ws_id']}）货款结算核对单")
        lines.append(
            f"  逐包裹收入合计 {t['revenue_total']} 元｜已抵扣退款 {t['offset_total']} 元｜"
            f"付款在途 {t['in_flight_total']} 元｜实际到账 {t['arrived_total']} 元｜"
            f"当前可用 {t['available_total']} 元")
        lines.append(
            f"  退款 {t['refund_count']} 笔共 {t['refund_amount_total']} 元："
            f"已收回 {t['refund_recovered_total']}，尚未收回 "
            f"{t['refund_outstanding_total']} 元；"
            f"付款 {t['payment_count']} 笔（在途 {t['payment_in_flight_count']}），"
            f"已结清到账合计 {t['payment_arrived_total']} 元")
        lines.append("  [逐包裹收入与资金状态]（收入=包裹原锁定价，永不改写）")
        if not v["parcels"]:
            lines.append("    （暂无已确认寄出的收入）")
        for p in v["parcels"]:
            lines.append(
                f"    · {p['parcel_id']}｜订单 {p['order_id']}｜{p['color_cn']}色"
                f"({p['color']})｜色片 {p['piece_id']}｜受理序 #{p['accepted_seq']}")
            lines.append(
                f"        收入 {p['revenue_amount']}｜已抵扣 {p['offset_amount']}｜"
                f"在途 {p['in_flight_amount']}｜实际到账 {p['arrived_amount']}｜"
                f"可用 {p['available_amount']}")
            for lk in p["offset_links"]:
                lines.append(
                    f"        抵扣关系 ← 退款 {lk['refund_id']}：{lk['amount']} 元"
                    f"（配对 {lk['link_id']}，退款受理序 "
                    f"#{lk['refund_accepted_seq']} / 收入序 "
                    f"#{lk['revenue_accepted_seq']}）")
            for pa in p["payment_allocations"]:
                tag = "在途预留" if pa["status"] == PAY_IN_FLIGHT else "已结清分配"
                lines.append(
                    f"        付款分配 → {pa['payment_id']}：{pa['amount']} 元（{tag}）")
        lines.append("  [尚未收回的退款明细]")
        outstanding = [r for r in v["refunds"] if r["outstanding"] > 0]
        if not outstanding:
            lines.append("    （无未收回退款）")
        for r in v["refunds"]:
            mark = "★未收回" if r["outstanding"] > 0 else "已清"
            lines.append(
                f"    {mark} {r['refund_id']}｜原包裹 {r['parcel_id']}｜"
                f"登记 {r['amount']} 元（受理序 #{r['accepted_seq']}）｜"
                f"已抵扣收回 {r['recovered']}｜尚未收回 {r['outstanding']}"
                f"（{r['status_cn']}）")
            for lk in r["links"]:
                lines.append(
                    f"        逐笔抵扣 → 包裹 {lk['parcel_id']}：{lk['amount']} 元"
                    f"（{lk['link_id']}）")
        lines.append("  [每笔付款：原安排与最终到账分配]")
        if not v["payments"]:
            lines.append("    （暂无付款安排）")
        for p in v["payments"]:
            lines.append(
                f"    ◆ 付款 {p['payment_id']}｜指定上限 {p['cap']} 元｜"
                f"受理固定安排 {p['arranged_amount']} 元（受理序 #{p['accepted_seq']}）"
                f"｜状态：{p['status_cn']}｜向银行重发 {p['dispatch_count']} 次")
            alloc_desc = "，".join(f"{a['parcel_id']}={a['amount']}"
                                   for a in p["allocations"])
            lines.append(f"        原分配顺序：{alloc_desc}")
            if p["status"] == PAY_SETTLED:
                arr_desc = "，".join(
                    f"{a['parcel_id']} 安排 {a['arranged']}→实际到账 {a['arrived']}"
                    for a in p["arrivals"])
                lines.append(f"        银行最终出款合计 {p['bank_paid_amount']} 元；"
                             f"逐包裹到账：{arr_desc}")
            else:
                lines.append("        银行最终结果未明：上述分配份额仍为在途，"
                             "不能用于其他付款或抵扣；重送同编号只返回原安排与在途状态")
        return "\n".join(lines)

    @classmethod
    def render_all(cls, view: Dict[str, Any]) -> str:
        lines = ["=" * 78,
                 f"工坊货款结算核对总单（受理序号已到 #{view['accept_seq']}）",
                 "依据：独立寄出端 mail.db 中 status=sent 的包裹原锁定价；"
                 "银行 bank.db 按付款编号的唯一最终出款。",
                 "=" * 78]
        if not view["workshops"]:
            lines.append("（结算台账为空：先执行 settle ingest 从寄出端确认收入）")
        for v in view["workshops"]:
            lines.append(cls.render_workshop(v))
        lines.append("=" * 78)
        return "\n".join(lines)


# ---------------- 总线上的结算 actor（接收银行回执/查询应答） ----------------

class SettlementActor(Actor):
    addr = SETTLEMENT_ADDR

    def __init__(self, bus: Bus, state_dir: Path | str,
                 clock: Optional[Clock] = None) -> None:
        super().__init__(bus)
        self.service = SettlementService(state_dir, clock)
        self.clock = self.service.clock

    def receive(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        p = env.get("payload", {})
        if mtype in ("bank_pay_reply", "bank_query_reply"):
            pid = p.get("payment_id")
            try:
                self.service.apply_bank_result(pid, p)
            except SettlementError as exc:
                # 例如未知付款/冲突结果：记审计，不拖垮总线
                self.service.store.event("bank_result_rejected",
                                         payment_id=pid, error=f"{type(exc).__name__}: {exc}",
                                         type=mtype, tick=self.clock.now())
                self.service.store.save()
        elif mtype == "ping":
            self.bus.send("pong", self.addr, env["frm"],
                          {"service": "settlement", "tick": self.clock.now()})
        else:
            self.service.store.event("unknown_message", type=mtype,
                                    frm=env.get("frm"), tick=self.clock.now())

    def dispatch_to_bank(self, payment_id: str) -> Dict[str, Any]:
        """把已固定的付款安排按原安排金额下发给独立银行（银行按编号幂等）。"""
        rec = self.service.payments[payment_id]
        self.service.mark_dispatched(payment_id)
        env = self.bus.send(
            "bank_pay", frm=self.addr, to="bank",
            payload={"payment_id": payment_id, "ws_id": rec["ws_id"],
                     "amount": rec["arranged_amount"]})
        return env

    def reconcile_via_bus(self) -> List[str]:
        """恢复通信后：向银行查询所有在途付款的最终结果（回执丢失的对账路径）。"""
        ids = [pid for pid, p in self.service.payments.items()
               if p["status"] == PAY_IN_FLIGHT]
        for pid in ids:
            self.bus.send("bank_query", frm=self.addr, to="bank",
                          payload={"payment_id": pid})
        return ids
