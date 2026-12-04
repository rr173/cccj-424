"""寄出服务：一台独立、持久的模拟接收端。

* 状态落在自己的 SQLite 数据库 ``mail.db``（不与协调服务/工坊/召回服务共享）；
* 两个动作严格区分：``receive_parcel``（色片到达接收端、登记 custody）
  与 ``confirm_sent``（模拟“实际寄出”的确认，持久化 sent 状态）；
* 只有同一申请的两种颜色 parcels 都为 ``sent``，协调服务才允许对客户完成；
* 进程重启后用同一 db 文件重开，记录不丢（见 tests/test_mailing_process.py
  与 ``python -m pottery.mailing_stdio`` 独立进程模式）；
* 釉料召回：召回服务把“受影响批次键集合”按召回编号+版本同步到本端
  （``recall_scopes`` 表，同样持久化）。生效召回范围内的包裹：
  - ``confirm_sent`` 被拒绝（``recall_blocked``），状态保持 received；
  - 晚到的命中包裹在 ``receive_parcel`` 落盘时即打 ``recall_hold`` 标记；
  - 已确认为 ``sent`` 的包裹不受追溯改写——它正是“已寄出，需通知客户”的
    权威依据（确认落盘优先于事后召回）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bus import Actor, Bus
from .store import Clock, ensure_dir


class MailingService:
    """与传输无关的接收端核心逻辑（actor 与 stdio 进程共用）。"""

    # 召回闸门判定时使用的状态
    RECALL_BLOCKED = "recall_blocked"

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
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS recalls (
                   recall_id   TEXT PRIMARY KEY,
                   target_key  TEXT,
                   status      TEXT,
                   scope_version INTEGER DEFAULT 1,
                   effective_tick INTEGER,
                   updated_tick INTEGER
               )""")
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS recall_scopes (
                   recall_id     TEXT NOT NULL,
                   batch_key     TEXT NOT NULL,
                   scope_version INTEGER,
                   updated_tick  INTEGER,
                   PRIMARY KEY (recall_id, batch_key)
               )""")
        self._migrate_columns()
        self.conn.commit()

    def _migrate_columns(self) -> None:
        """为旧版 mail.db 补齐釉料追溯/召回列（CREATE TABLE 不会改已有表）。"""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(parcels)")}
        for col, ddl in (
            ("glaze_ws_id", "TEXT"),
            ("glaze_batch_no", "TEXT"),
            ("glaze_batch_key", "TEXT"),
            ("recall_hold", "TEXT"),
        ):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE parcels ADD COLUMN {col} {ddl}")

    def close(self) -> None:
        self.conn.close()

    def _event(self, kind: str, detail: str = "") -> None:
        self.conn.execute("INSERT INTO mail_events(tick, kind, detail) VALUES (?,?,?)",
                          (self.clock.now(), kind, detail))
        self.conn.commit()

    # ---------- 釉料召回范围（由召回服务版本化同步，本端持久化） ----------
    def sync_recall_scope(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """覆盖写入某召回编号的受影响批次键集合（按版本幂等）。

        同步后立即对“已接收但尚未寄出”的命中包裹打拦截标记；已 sent 的
        包裹保持原状态（确认落盘结果不可被事后召回改写分类）。
        """
        rid = payload["recall_id"]
        version = int(payload.get("version", 1))
        target_key = payload.get("target_key")
        status = payload.get("status", "effective")
        keys = list(payload.get("scope_keys", []))
        now = self.clock.now()
        with self.conn:
            self.conn.execute(
                """INSERT INTO recalls(recall_id, target_key, status, scope_version,
                       effective_tick, updated_tick)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(recall_id) DO UPDATE SET
                       target_key=excluded.target_key, status=excluded.status,
                       scope_version=excluded.scope_version,
                       updated_tick=excluded.updated_tick""",
                (rid, target_key, status, version,
                 now if status == "effective" else None, now))
            self.conn.execute("DELETE FROM recall_scopes WHERE recall_id=?", (rid,))
            self.conn.executemany(
                """INSERT OR IGNORE INTO recall_scopes(recall_id, batch_key,
                       scope_version, updated_tick) VALUES (?,?,?,?)""",
                [(rid, k, version, now) for k in keys])
        flagged = self._flag_open_parcels_for_scopes(rid, keys)
        self._event("recall_scope_synced",
                    f"recall={rid} version={version} keys={len(keys)} "
                    f"flagged={len(flagged)}")
        return {"ok": True, "recall_id": rid, "version": version,
                "scope_keys": keys, "flagged_parcels": flagged}

    def _flag_open_parcels_for_scopes(self, rid: str, keys: List[str]) -> List[str]:
        """把范围内、未寄出的包裹标记为召回拦截；返回被标记的 parcel_id。"""
        if not keys:
            return []
        placeholders = ",".join("?" for _ in keys)
        rows = self.conn.execute(
            f"""SELECT parcel_id, glaze_batch_key FROM parcels
                WHERE status != 'sent' AND glaze_batch_key IN ({placeholders})
                  AND (recall_hold IS NULL OR recall_hold = '')""",
            keys).fetchall()
        flagged: List[str] = []
        for r in rows:
            self.conn.execute(
                "UPDATE parcels SET recall_hold=? WHERE parcel_id=?",
                (rid, r["parcel_id"]))
            flagged.append(r["parcel_id"])
            self._event("parcel_recall_intercepted",
                        f"{r['parcel_id']} batch={r['glaze_batch_key']} recall={rid}")
        if flagged:
            self.conn.commit()
        return flagged

    def active_recall_for_batch(self, batch_key: Optional[str]) -> Optional[Dict[str, Any]]:
        """返回某个批次键当前命中的生效召回（任一版本范围）。"""
        if not batch_key:
            return None
        row = self.conn.execute(
            """SELECT r.recall_id AS recall_id, r.scope_version AS version,
                      r.target_key AS target_key
               FROM recall_scopes s JOIN recalls r ON r.recall_id = s.recall_id
               WHERE s.batch_key=? AND r.status='effective'
               ORDER BY r.updated_tick DESC LIMIT 1""",
            (batch_key,)).fetchone()
        return dict(row) if row else None

    def receive_parcel(self, parcel: Dict[str, Any]) -> Dict[str, Any]:
        """登记一份到达接收端的色片包裹；按 parcel_id / (order,color) 幂等。"""
        now = self.clock.now()
        pid = parcel["parcel_id"]
        glaze = parcel.get("glaze_batch") or {}
        glaze_key = glaze.get("key") or (
            f"{glaze['ws_id']}::{glaze['batch_no']}" if glaze.get("ws_id")
            and glaze.get("batch_no") else None)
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
                       status, glaze_ws_id, glaze_batch_no, glaze_batch_key)
                   VALUES (?,?,?,?,?,?,?,?,?,?,'received',?,?,?)""",
                (pid, parcel["order_id"], parcel["color"], parcel.get("ws_addr"),
                 parcel.get("ws_id"), parcel.get("ws_name"), parcel.get("piece_id"),
                 parcel.get("hold_id"), parcel.get("price_locked"), now,
                 glaze.get("ws_id"), glaze.get("batch_no"), glaze_key))
            self.conn.commit()
            self._event("parcel_received", f"{pid} order={parcel['order_id']} "
                                           f"color={parcel['color']} "
                                           f"glaze={glaze_key or 'untraced'}")
            result: Dict[str, Any] = {"ok": True, "parcel_id": pid,
                                      "status": "received", "persisted": True,
                                      "duplicate": False}
            # 晚到的受影响包裹：落盘即拦截并列入清单
            hit = self.active_recall_for_batch(glaze_key)
            if hit is not None:
                self.conn.execute(
                    "UPDATE parcels SET recall_hold=? WHERE parcel_id=?",
                    (hit["recall_id"], pid))
                self.conn.commit()
                self._event("parcel_arrived_recall_held",
                             f"{pid} batch={glaze_key} recall={hit['recall_id']}")
                result["recall_hold"] = hit["recall_id"]
                result["recall_blocked"] = True
            return result
        # 重投：幂等返回当前状态
        return {"ok": True, "parcel_id": pid, "status": existing["status"],
                "persisted": True, "duplicate": True,
                "recall_hold": existing["recall_hold"] if "recall_hold" in existing.keys() else None}

    def confirm_sent(self, parcel_id: str, note: str = "simulated_actual_mailing"
                     ) -> Dict[str, Any]:
        row = self.conn.execute("SELECT * FROM parcels WHERE parcel_id=?",
                                (parcel_id,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "unknown_parcel", "parcel_id": parcel_id}
        if row["status"] == "sent":
            # 已落盘的寄出确认幂等返回（重复回执/重复确认不改变历史结论）
            return {"ok": True, "parcel_id": parcel_id, "status": "sent",
                    "order_id": row["order_id"], "color": row["color"],
                    "duplicate": True}
        # 召回闸门：命中任一生效召回范围的批次，确认寄出一律拒绝并拦截
        hit = self.active_recall_for_batch(
            row["glaze_batch_key"] if "glaze_batch_key" in row.keys() else None)
        if hit is not None:
            if not (row["recall_hold"] if "recall_hold" in row.keys() else None):
                self.conn.execute("UPDATE parcels SET recall_hold=? WHERE parcel_id=?",
                                  (hit["recall_id"], parcel_id))
                self.conn.commit()
            self._event("confirm_blocked_by_recall",
                        f"{parcel_id} order={row['order_id']} color={row['color']} "
                        f"batch={row['glaze_batch_key']} recall={hit['recall_id']} "
                        f"version={hit['version']} note={note}")
            return {"ok": False, "reason": "recall_blocked",
                    "parcel_id": parcel_id, "status": "received",
                    "order_id": row["order_id"], "color": row["color"],
                    "recall_id": hit["recall_id"], "recall_version": hit["version"],
                    "detail": "该色片所用批次属于生效召回范围，寄出确认被拦截"}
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
            keys = r.keys()
            parcels[r["color"]] = {
                "parcel_id": r["parcel_id"], "status": r["status"],
                "sent_tick": r["sent_tick"], "received_tick": r["received_tick"],
                "ws_id": r["ws_id"], "ws_name": r["ws_name"],
                "locked_price": r["locked_price"], "piece_id": r["piece_id"],
                "glaze_batch_key": r["glaze_batch_key"] if "glaze_batch_key" in keys else None,
                "recall_hold": r["recall_hold"] if "recall_hold" in keys else None,
                "recall_blocked": bool(
                    (r["recall_hold"] if "recall_hold" in keys else None)
                    and r["status"] != "sent"),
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
        elif mtype == "recall_scope_sync":
            res = self.service.sync_recall_scope(p)
            self._reply(env, "recall_scope_sync_reply", res)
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
