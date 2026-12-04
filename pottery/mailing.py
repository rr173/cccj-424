"""寄出服务：一台独立、持久的模拟接收端。

* 状态落在自己的 SQLite 数据库 ``mail.db``（不与协调服务/工坊共享）；
* 两个动作严格区分：``receive_parcel``（色片到达接收端、登记 custody）
  与 ``confirm_sent``（模拟“实际寄出”的确认，持久化 sent 状态）；
* 只有同一申请的两种颜色 parcels 都为 ``sent``，协调服务才允许对客户完成；
* 进程重启后用同一 db 文件重开，记录不丢（见 tests/test_mailing_process.py
  与 ``python -m pottery.mailing_stdio`` 独立进程模式）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bus import Actor, Bus
from .store import Clock, ensure_dir


class MailingService:
    """与传输无关的接收端核心逻辑（actor 与 stdio 进程共用）。"""

    def __init__(self, state_dir: Path | str, clock: Optional[Clock] = None) -> None:
        self.dir = ensure_dir(state_dir)
        self.db_path = self.dir / "mail.db"
        self.clock = clock or Clock()
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS parcels (
                   parcel_id TEXT PRIMARY KEY,
                   order_id  TEXT NOT NULL,
                   color     TEXT NOT NULL,
                   ws_addr   TEXT,
                   ws_id     TEXT,
                   ws_name   TEXT,
                   piece_id  TEXT,
                   hold_id   TEXT,
                   locked_price INTEGER,
                   received_tick INTEGER,
                   status    TEXT NOT NULL DEFAULT 'received',
                   sent_tick INTEGER,
                   note      TEXT
               )""")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS mail_events (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   tick INTEGER, kind TEXT, detail TEXT
               )""")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _event(self, kind: str, detail: str = "") -> None:
        self.conn.execute("INSERT INTO mail_events(tick, kind, detail) VALUES (?,?,?)",
                          (self.clock.now(), kind, detail))
        self.conn.commit()

    def receive_parcel(self, parcel: Dict[str, Any]) -> Dict[str, Any]:
        """登记一份到达接收端的色片包裹；按 parcel_id / (order,color) 幂等。"""
        now = self.clock.now()
        pid = parcel["parcel_id"]
        existing = self.conn.execute(
            "SELECT * FROM parcels WHERE parcel_id=?", (pid,)).fetchone()
        if existing is None:
            # 同一订单同色只允许一份
            dup = self.conn.execute(
                "SELECT parcel_id FROM parcels WHERE order_id=? AND color=?",
                (parcel["order_id"], parcel["color"])).fetchone()
            if dup is not None:
                return {"ok": False, "reason": "duplicate_order_color",
                        "parcel_id": dup["parcel_id"]}
            self.conn.execute(
                """INSERT INTO parcels(parcel_id, order_id, color, ws_addr, ws_id,
                       ws_name, piece_id, hold_id, locked_price, received_tick,
                       status) VALUES (?,?,?,?,?,?,?,?,?,?,'received')""",
                (pid, parcel["order_id"], parcel["color"], parcel.get("ws_addr"),
                 parcel.get("ws_id"), parcel.get("ws_name"), parcel.get("piece_id"),
                 parcel.get("hold_id"), parcel.get("price_locked"), now))
            self.conn.commit()
            self._event("parcel_received", f"{pid} order={parcel['order_id']} "
                                           f"color={parcel['color']}")
            return {"ok": True, "parcel_id": pid, "status": "received",
                    "persisted": True, "duplicate": False}
        # 重投：幂等返回当前状态
        return {"ok": True, "parcel_id": pid, "status": existing["status"],
                "persisted": True, "duplicate": True}

    def confirm_sent(self, parcel_id: str, note: str = "simulated_actual_mailing"
                     ) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM parcels WHERE parcel_id=?",
                                (parcel_id,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "unknown_parcel", "parcel_id": parcel_id}
        if row["status"] != "sent":
            self.conn.execute(
                "UPDATE parcels SET status='sent', sent_tick=?, note=? WHERE parcel_id=?",
                (self.clock.now(), note, parcel_id))
            self.conn.commit()
            self._event("parcel_sent_confirmed",
                        f"{parcel_id} order={row['order_id']} color={row['color']}")
        return {"ok": True, "parcel_id": parcel_id, "status": "sent",
                "order_id": row["order_id"], "color": row["color"]}

    def order_status(self, order_id: str) -> Dict[str, Any]:
        rows = self.conn.execute(
            "SELECT * FROM parcels WHERE order_id=? ORDER BY color", (order_id,)).fetchall()
        parcels: Dict[str, Any] = {}
        for r in rows:
            parcels[r["color"]] = {
                "parcel_id": r["parcel_id"], "status": r["status"],
                "sent_tick": r["sent_tick"], "received_tick": r["received_tick"],
                "ws_id": r["ws_id"], "ws_name": r["ws_name"],
                "locked_price": r["locked_price"], "piece_id": r["piece_id"],
            }
        return {"order_id": order_id, "parcels": parcels,
                "all_sent": all(p["status"] == "sent" for p in parcels.values())
                             and len(parcels) >= 1}

    def all_parcels(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM parcels ORDER BY received_tick").fetchall()
        return [dict(r) for r in rows]

    def events(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM mail_events ORDER BY id").fetchall()
        return [dict(r) for r in rows]


class MailingActor(Actor):
    addr = "mailing"

    def __init__(self, bus: Bus, state_dir: Path | str,
                 clock: Optional[Clock] = None) -> None:
        super().__init__(bus)
        self.service = MailingService(state_dir, clock)
        self.clock = self.service.clock

    def receive(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        p = env.get("payload", {})
        if mtype == "mail_receive":
            res = self.service.receive_parcel(p["parcel"])
            self._reply(env, "mail_receive_reply", res)
        elif mtype == "mail_confirm":
            res = self.service.confirm_sent(p["parcel_id"], p.get("note", ""))
            self._reply(env, "mail_confirm_reply", res)
        elif mtype == "mail_status_request":
            res = self.service.order_status(p["order_id"])
            self._reply(env, "mail_status_reply", res)
        elif mtype == "ping":
            self._reply(env, "pong", {"service": "mailing", "tick": self.clock.now()})
        else:
            self.service._event("unknown_message", mtype)

    def _reply(self, env: Dict[str, Any], rtype: str, payload: Dict[str, Any]) -> None:
        self.bus.send(rtype, frm=self.addr, to=env["frm"], payload=payload,
                     corr=env["id"])

    # 剧本直接调用的外部邮政确认动作
    def control_confirm(self, parcel_id: str) -> Dict[str, Any]:
        return self.service.confirm_sent(parcel_id)
