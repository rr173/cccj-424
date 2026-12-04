"""独立持久的银行付款接收端（工坊货款结算的资金落点）。

与寄出端 ``mailing`` 同构：核心逻辑 :class:`BankService` 与传输无关
（actor / stdio 进程 / CLI 直连共用），状态落在自己的 SQLite ``bank.db``
（账户余额、按付款编号记账的出款单、事件审计），不与结算服务/协调器/
工坊/寄出端共享存储。

业务规则（对应货款结算题面）
----------------------------
1. 运营可以向“银行付款账户”补充资金（``fund``），余额只增减于真实出款；
2. 结算服务按付款编号下发安排金额；银行**按付款编号实际记账**：
   该笔最终出款额 = ``min(本次安排金额, 当时账户可用资金)``，可以为 0；
   出款后账户余额相应扣减；
3. **一笔付款只有一次最终到账结果**：同一 ``payment_id`` 的重复下发
   （重送/回执重传/结算重启后补投）一律返回首次落盘的结果，
   不第二次扣款、不随账户后来的余额变化而改变；
4. 银行只负责“记账与出款结果”，不理解逐包裹分配——逐包裹实际到账由
   结算服务拿到结果后按原分配顺序拆分（见 ``settlement.py``）。

进程边界：``python3 -m pottery.bank_stdio --state-dir <dir>`` 提供
JSON-lines over stdio 的真正独立 OS 进程入口；kill 后用同一目录重启，
账户与付款记录都在 ``bank.db`` 中。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bus import Actor, Bus
from .store import Clock, ensure_dir


class BankError(RuntimeError):
    """银行接收端通用错误。"""


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BankError(f"{name} 必须是正整数，收到 {value!r}")
    return value


class BankService:
    """与传输无关的银行核心逻辑（actor / stdio / CLI 共用）。"""

    def __init__(self, state_dir: Path | str, clock: Optional[Clock] = None) -> None:
        self.dir = ensure_dir(state_dir)
        self.db_path = self.dir / "bank.db"
        self.clock = clock or Clock()
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS bank_account (
                   id INTEGER PRIMARY KEY CHECK (id = 1),
                   balance INTEGER NOT NULL DEFAULT 0,
                   updated_tick INTEGER
               )""")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS bank_payments (
                   payment_id       TEXT PRIMARY KEY,
                   ws_id            TEXT,
                   arranged_amount  INTEGER NOT NULL,
                   paid_amount      INTEGER NOT NULL,
                   status           TEXT NOT NULL DEFAULT 'settled',
                   balance_before   INTEGER,
                   balance_after    INTEGER,
                   created_tick     INTEGER,
                   processed_tick   INTEGER,
                   duplicate_count  INTEGER NOT NULL DEFAULT 0
               )""")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS bank_events (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   tick INTEGER, kind TEXT, detail TEXT
               )""")
        self.conn.execute(
            "INSERT OR IGNORE INTO bank_account(id, balance, updated_tick) VALUES (1, 0, 0)")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---------- 审计 ----------
    def _event(self, kind: str, detail: Dict[str, Any]) -> None:
        self.conn.execute("INSERT INTO bank_events(tick, kind, detail) VALUES (?,?,?)",
                          (self.clock.now(), kind,
                           json.dumps(detail, ensure_ascii=False, sort_keys=True)))
        self.conn.commit()

    # ---------- 账户 ----------
    def account(self) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM bank_account WHERE id=1").fetchone()
        return {"balance": int(row["balance"]), "updated_tick": row["updated_tick"],
                "db": str(self.db_path)}

    def fund(self, amount: int, note: str = "operator_topup") -> Dict[str, Any]:
        """向银行付款账户补充资金（正整数）。"""
        amt = _positive_int(amount, "补充资金金额")
        now = self.clock.now()
        with self.conn:
            row = self.conn.execute("SELECT balance FROM bank_account WHERE id=1").fetchone()
            before = int(row["balance"])
            after = before + amt
            self.conn.execute("UPDATE bank_account SET balance=?, updated_tick=? WHERE id=1",
                              (after, now))
        self._event("account_funded",
                    {"amount": amt, "balance_before": before, "balance_after": after,
                     "note": note, "tick": now})
        return {"ok": True, "funded": amt, "balance_before": before,
                "balance_after": after, "tick": now}

    # ---------- 按付款编号出款（幂等，只有一次最终结果） ----------
    def pay(self, payment_id: str, ws_id: str, arranged_amount: int) -> Dict[str, Any]:
        """按付款编号实际记账出款。

        首次请求：出款 ``min(arranged, 当前余额)`` 并落盘最终结果；
        同一编号重送：返回原结果（``duplicate=True``），绝不再次扣款。
        """
        pid = str(payment_id).strip()
        ws = str(ws_id).strip()
        if not pid:
            raise BankError("付款编号不能为空")
        arranged = int(arranged_amount)
        if arranged <= 0:
            raise BankError(f"付款 {pid} 的安排金额必须为正整数，收到 {arranged_amount!r}")
        now = self.clock.now()
        existing = self.conn.execute(
            "SELECT * FROM bank_payments WHERE payment_id=?", (pid,)).fetchone()
        if existing is not None:
            # 重送同一付款编号：得到原安排与最终结果；余额/资金变化不影响它
            self.conn.execute(
                "UPDATE bank_payments SET duplicate_count=duplicate_count+1 WHERE payment_id=?",
                (pid,))
            self.conn.commit()
            self._event("bank_payment_duplicate",
                        {"payment_id": pid, "paid_amount": existing["paid_amount"],
                         "duplicate_count": int(existing["duplicate_count"]) + 1,
                         "tick": now})
            return {
                "ok": True, "payment_id": pid, "ws_id": existing["ws_id"],
                "arranged_amount": int(existing["arranged_amount"]),
                "paid_amount": int(existing["paid_amount"]),
                "status": existing["status"], "duplicate": True,
                "balance_after": existing["balance_after"],
                "processed_tick": existing["processed_tick"],
            }
        with self.conn:
            acc = self.conn.execute("SELECT balance FROM bank_account WHERE id=1").fetchone()
            balance_before = int(acc["balance"])
            paid = min(arranged, balance_before)  # 账户资金不足时部分出款；可以为 0
            balance_after = balance_before - paid
            self.conn.execute(
                """INSERT INTO bank_payments(payment_id, ws_id, arranged_amount,
                       paid_amount, status, balance_before, balance_after,
                       created_tick, processed_tick, duplicate_count)
                   VALUES (?,?,?,?, 'settled', ?,?,?,?, 0)""",
                (pid, ws, arranged, paid, balance_before, balance_after, now, now))
            self.conn.execute("UPDATE bank_account SET balance=?, updated_tick=? WHERE id=1",
                              (balance_after, now))
        self._event("bank_payment_executed",
                    {"payment_id": pid, "ws_id": ws, "arranged_amount": arranged,
                     "paid_amount": paid, "balance_before": balance_before,
                     "balance_after": balance_after, "partial": paid < arranged,
                     "zero": paid == 0, "tick": now})
        return {"ok": True, "payment_id": pid, "ws_id": ws,
                "arranged_amount": arranged, "paid_amount": paid,
                "status": "settled", "duplicate": False,
                "balance_before": balance_before, "balance_after": balance_after,
                "processed_tick": now}

    def get_payment(self, payment_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM bank_payments WHERE payment_id=?",
            (str(payment_id).strip(),)).fetchone()
        return dict(row) if row else None

    def list_payments(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM bank_payments ORDER BY processed_tick, payment_id").fetchall()
        return [dict(r) for r in rows]

    def events(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM bank_events ORDER BY id").fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            rec = dict(r)
            try:
                rec["detail_obj"] = json.loads(rec.get("detail") or "{}")
            except json.JSONDecodeError:
                rec["detail_obj"] = {}
            out.append(rec)
        return out


class BankActor(Actor):
    """总线上的银行接收端：处理出款/查询/补充资金消息并回复回执。"""

    addr = "bank"

    def __init__(self, bus: Bus, state_dir: Path | str,
                 clock: Optional[Clock] = None) -> None:
        super().__init__(bus)
        self.service = BankService(state_dir, clock)
        self.clock = self.service.clock

    def receive(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        p = env.get("payload", {})
        if mtype == "bank_pay":
            res = self.service.pay(p["payment_id"], p.get("ws_id", ""),
                                   int(p["amount"]))
            self._reply(env, "bank_pay_reply", res)
        elif mtype == "bank_query":
            row = self.service.get_payment(p.get("payment_id", ""))
            if row is None:
                res = {"ok": False, "reason": "unknown_payment",
                       "payment_id": p.get("payment_id")}
            else:
                res = {"ok": True, "queried": p.get("payment_id"), **row}
            self._reply(env, "bank_query_reply", res)
        elif mtype == "bank_fund":
            res = self.service.fund(int(p["amount"]), p.get("note", "bus_topup"))
            self._reply(env, "bank_fund_reply", res)
        elif mtype == "ping":
            self._reply(env, "pong", {"service": "bank", "tick": self.clock.now(),
                                      "account": self.service.account()})
        else:
            self.service._event("unknown_message", {"type": mtype, "frm": env.get("frm")})

    def _reply(self, env: Dict[str, Any], rtype: str, payload: Dict[str, Any]) -> None:
        self.bus.send(rtype, frm=self.addr, to=env["frm"], payload=payload,
                      corr=env["id"])

    # 剧本/CLI 直接调用的控制动作
    def control_fund(self, amount: int, note: str = "") -> Dict[str, Any]:
        return self.service.fund(amount, note)

    def control_pay(self, payment_id: str, ws_id: str, amount: int) -> Dict[str, Any]:
        return self.service.pay(payment_id, ws_id, amount)
