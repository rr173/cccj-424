"""协调服务：订样申请的受理、同轮报价选组合、双片原子承诺与恢复。

核心不变量
----------
1. **同轮证据**：只使用同一个 ``round_id`` 的报价；选定组合后对两家工坊
   分别 ``reserve``，只有两片保留都成功（各自锁定价格）才生成
   ``locked_quote``——锁定时刻存在的是“同一个组合”的两份真实承诺，
   而不是把不同时刻已失效的低价拼在一起。
2. **双色一起承诺**：``locked_quote`` 落盘后才发出 ``commit_lock``，
   继而持久化对外承诺 ``promise`` 并通知客户“双色已整体承诺”。
   在此之前客户视图永远是“未决”，任何单色都不会被说成已承诺。
3. **故障恢复**：重启后若订单没有 ``promise``，释放本轮全部保留，
   订单进入终态 ``ABORTED_NO_PROMISE`` 并给出明确结论（两色可全不保留）；
   若已有 ``promise``，凭持久化记录继续履约（义务不因协调器重启而丢失，
   也不因工坊后来涨价而改写——价格在 reserve 时已锁定）。
4. **重放防御**：旧 round / 旧 corr / 重复回复一律按版本与幂等键拒绝，
   记录 ``reply_rejected``；旧回复重复不能恢复已撤报价。
"""
from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any, Dict, List, Optional

from .bus import Actor, Bus
from .model import (OrderStatus, choose_best_combo, customer_view,
                    color_cn)
from .store import Clock, DurableState


class CoordinatorActor(Actor):
    addr = "coord"

    def __init__(self, bus: Bus, state_dir: Path | str,
                 registry: List[Dict[str, str]], clock: Clock,
                 quote_ttl: int = 12, poll_interval: int = 3,
                 max_rounds: int = 6) -> None:
        super().__init__(bus)
        self.registry = registry  # [{"addr": "ws_jia", "id": "jia", "name": "甲"}, ...]
        self.clock = clock
        self.quote_ttl = quote_ttl
        self.poll_interval = poll_interval
        self.max_rounds = max_rounds
        self.store = DurableState(state_dir, "coordinator_state.json",
                                  log_name="coordinator_events.jsonl")
        d = self.store.data
        d.setdefault("app_seq", 0)
        d.setdefault("orders", {})
        self.orders: Dict[str, Dict[str, Any]] = d["orders"]

    # ================= 客户入口 =================
    def submit(self, customer_id: str, colors: List[str],
               idem_key: Optional[str] = None,
               order_id: Optional[str] = None,
               customer_name: Optional[str] = None) -> Dict[str, Any]:
        """受理一份订样申请。相同 idem_key 的重复提交幂等返回原申请。"""
        if idem_key:
            for existing in self.orders.values():
                if existing.get("idem_key") == idem_key:
                    self.store.event("submit_idempotent_hit",
                                     order_id=existing["order_id"], idem_key=idem_key)
                    return existing
        self.store.data["app_seq"] += 1
        oid = order_id or f"app-{self.store.data['app_seq']:03d}"
        order = {
            "order_id": oid,
            "customer_id": customer_id,
            "customer_name": customer_name,
            "idem_key": idem_key,
            "colors": list(colors),
            "status": OrderStatus.RECEIVED,
            "created_tick": self.clock.now(),
            "round_no": 0,
            "round_id": None,
            "round_quotes": [],
            "round_replied": [],
            "round_quote_req_ids": [],
            "round_candidates": None,
            "pending_combo": None,
            "reserve_progress": [],
            "locked_quote": None,
            "promise": None,
            "dispatches": [],
            "conclusion": None,
            "rejected_replies": [],
            "history": [],
        }
        self.orders[oid] = order
        self._hist(order, "application_received",
                   customer=customer_id, colors=list(colors))
        self.store.event("application_received", order_id=oid,
                         customer=customer_id, colors=list(colors),
                         idem_key=idem_key, tick=self.clock.now())
        self.store.save()
        self.notify_customer(order, "application_received",
                             f"申请 {oid} 已受理：需要 {('、'.join(color_cn(c) for c in colors))} 两色；"
                             f"协调服务正在同轮询价，当前状态：未决。")
        self.start_round(order)
        return order

    def get_view(self, order_id: str) -> Dict[str, Any]:
        o = self.orders[order_id]
        return {
            "order_id": order_id,
            "status": o["status"],
            "customer_view": customer_view(o["status"]),
            "colors": o["colors"],
            "total": (o.get("promise") or o.get("locked_quote") or {}).get("total"),
            "conclusion": o.get("conclusion"),
            "promised": o["status"] == OrderStatus.PROMISED
                        or o["status"] == OrderStatus.COMPLETED,
        }

    # ================= 工具 =================
    def _hist(self, order: Dict[str, Any], event: str, **detail: Any) -> None:
        order.setdefault("history", []).append(
            {"tick": self.clock.now(), "event": event, **detail})
        order["history"] = order["history"][-120:]

    def _save(self) -> None:
        self.store.save()

    def notify_customer(self, order: Dict[str, Any], kind: str,
                        text: str, **extra: Any) -> None:
        payload = {
            "order_id": order["order_id"], "kind": kind,
            "status": order["status"],
            "customer_view": customer_view(order["status"]),
            "colors": order["colors"], "text": text, "tick": self.clock.now(),
        }
        payload.update(extra)
        self.bus.send("customer_notice", frm=self.addr, to="customer",
                      payload=payload, msg_id=f"notice-{order['order_id']}-{kind}-{len(order.get('history', []))}")

    def _reject_reply(self, env: Dict[str, Any], order: Optional[Dict[str, Any]],
                      reason: str, detail: str) -> None:
        rec = {"tick": self.clock.now(), "env_id": env.get("id"),
               "type": env.get("type"), "frm": env.get("frm"),
               "round_id": env.get("payload", {}).get("round_id"),
               "replay": bool(env.get("replay")), "reason": reason, "detail": detail}
        self.store.event("reply_rejected", **rec)
        if order is not None:
            order.setdefault("rejected_replies", []).append(rec)
            order["rejected_replies"] = order["rejected_replies"][-30:]
            self._hist(order, "reply_rejected", reason=reason, detail=detail,
                       replay=bool(env.get("replay")))
            self._save()

    # ================= 报价轮次 =================
    def start_round(self, order: Dict[str, Any]) -> None:
        order["round_no"] = int(order.get("round_no", 0)) + 1
        rn = order["round_no"]
        round_id = f"{order['order_id']}-r{rn}"
        order["round_id"] = round_id
        order["status"] = OrderStatus.QUOTING
        order["round_quotes"] = []
        order["round_replied"] = []
        order["round_quote_req_ids"] = []
        order["round_candidates"] = None
        order["pending_combo"] = None
        order["reserve_progress"] = []
        deadline = self.clock.now() + self.quote_ttl
        order["round_deadline_tick"] = deadline
        self._hist(order, "round_started", round_id=round_id,
                   workshops=[r["addr"] for r in self.registry])
        self.store.event("round_started", order_id=order["order_id"],
                         round_id=round_id, round_no=rn,
                         deadline_tick=deadline, tick=self.clock.now())
        for reg in self.registry:
            msg_id = f"qreq-{order['order_id']}-r{rn}-{reg['id']}"
            env = self.bus.send(
                "quote_request", frm=self.addr, to=reg["addr"],
                payload={"order_id": order["order_id"], "round_id": round_id,
                         "round_no": rn, "colors": order["colors"]},
                msg_id=msg_id)
            order["round_quote_req_ids"].append(msg_id)
        # 报价超时定时器（自消息；崩溃即丢失，重启靠恢复逻辑兜底）
        self.bus.send("quote_timeout", frm=self.addr, to=self.addr,
                      payload={"order_id": order["order_id"], "round_id": round_id,
                               "round_no": rn},
                      msg_id=f"qt-{round_id}", deliver_tick=deadline)
        self._save()

    def _find_order(self, oid: Optional[str]) -> Optional[Dict[str, Any]]:
        if not oid:
            return None
        return self.orders.get(oid)

    def receive(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        p = env.get("payload", {})
        handler = {
            "quote_reply": self._on_quote_reply,
            "reserve_reply": self._on_reserve_reply,
            "release_reply": self._on_release_reply,
            "consume_reply": self._on_consume_reply,
            "mail_receive_reply": self._on_mail_receive_reply,
            "mail_status_reply": self._on_mail_status_reply,
            "quote_timeout": self._on_quote_timeout,
            "commit_lock": self._on_commit_lock,
            "poll_mail": self._on_poll_mail,
            "ping": lambda e: self.bus.send("pong", self.addr, e["frm"],
                                            {"tick": self.clock.now()}),
        }.get(mtype)
        if handler is None:
            self.store.event("unknown_message", type=mtype, frm=env.get("frm"),
                             env_id=env.get("id"))
            return
        handler(env)

    def _on_quote_reply(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        order = self._find_order(p.get("order_id"))
        if order is None:
            self._reject_reply(env, None, "unknown_order",
                               f"报价回复属于未知申请 {p.get('order_id')}")
            return
        if order["status"] != OrderStatus.QUOTING or p.get("round_id") != order["round_id"]:
            self._reject_reply(
                env, order, "stale_round",
                f"回复轮次 {p.get('round_id')} 与当前轮次 {order['round_id']} "
                f"（状态 {order['status']}）不符；旧报价不得恢复已撤报价")
            return
        if not p.get("ok"):
            self._reject_reply(env, order, "quote_not_ok", str(p))
            return
        known = {q["quote_id"] for q in order["round_quotes"]}
        for q in p.get("quotes", []):
            if q["quote_id"] not in known:
                order["round_quotes"].append(q)
                known.add(q["quote_id"])
        addr = p.get("ws_addr") or env.get("frm")
        if addr not in order["round_replied"]:
            order["round_replied"].append(addr)
        self._hist(order, "quote_reply_received", frm=addr,
                   n_quotes=len(p.get("quotes", [])),
                   replay=bool(env.get("replay")))
        self._save()
        if len(order["round_replied"]) >= len(self.registry):
            self._evaluate_round(order)

    def _on_quote_timeout(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        order = self._find_order(p.get("order_id"))
        if order is None:
            return
        if order["status"] == OrderStatus.QUOTING and p.get("round_id") == order["round_id"]:
            self._hist(order, "quote_timeout",
                       replied=len(order["round_replied"]),
                       quotes=len(order["round_quotes"]))
            self.store.event("quote_timeout", order_id=order["order_id"],
                             round_id=order["round_id"],
                             replied=list(order["round_replied"]),
                             tick=self.clock.now())
            self._evaluate_round(order)

    def _evaluate_round(self, order: Dict[str, Any]) -> None:
        if order["status"] != OrderStatus.QUOTING:
            return
        colors = order["colors"]
        by_color: Dict[str, List[Dict[str, Any]]] = {c: [] for c in colors}
        for q in order["round_quotes"]:
            # 数量门槛在报价中体现；单片申请 qty=1，门槛 >1 的工坊不可选
            if q.get("available", 0) >= 1 and q.get("min_qty", 1) <= 1:
                by_color.setdefault(q["color"], []).append(q)
        missing = [c for c in colors if not by_color.get(c)]
        candidates: List[Dict[str, Any]] = []
        if not missing:
            for combo_quotes in itertools.product(*[by_color[c] for c in colors]):
                lines = [{
                    "color": q["color"], "ws_addr": q["ws_addr"],
                    "ws_id": q["ws_id"], "name": q["name"],
                    "quote_id": q["quote_id"], "price": int(q["price"]),
                } for q in combo_quotes]
                total = sum(l["price"] for l in lines)
                lex_key = [l["name"] for l in lines]  # 按申请颜色顺序的工坊字典序
                candidates.append({"total": total, "lex_key": lex_key, "lines": lines})
        candidates.sort(key=lambda c: (c["total"], tuple(c["lex_key"])))
        order["round_candidates"] = [
            {"total": c["total"], "lex_key": c["lex_key"],
             "combo": [(l["color"], l["ws_id"], l["name"], l["price"], l["quote_id"])
                       for l in c["lines"]]}
            for c in candidates]
        self.store.event("round_evaluated", order_id=order["order_id"],
                         round_id=order["round_id"],
                         candidate_count=len(candidates),
                         candidates=order["round_candidates"], tick=self.clock.now())
        self._hist(order, "round_evaluated", candidates=len(candidates),
                   best=(candidates[0]["total"] if candidates else None))
        if not candidates:
            self._abort_to_next_round(
                order, reason="no_feasible_combo",
                detail=f"本轮无同时满足两色、库存与数量门槛的组合；缺色 {missing}")
            return
        best = choose_best_combo(candidates)
        order["pending_combo"] = best
        order["reserve_progress"] = [{
            "color": l["color"], "ws_addr": l["ws_addr"], "ws_id": l["ws_id"],
            "name": l["name"], "quote_id": l["quote_id"], "price": l["price"],
            "state": "pending",
        } for l in best["lines"]]
        order["status"] = OrderStatus.RESERVING
        self._save()
        self._hist(order, "combo_selected", total=best["total"],
                   lex_key=best["lex_key"],
                   combo=[(l["color"], l["name"], l["price"]) for l in best["lines"]])
        self.store.event("combo_selected", order_id=order["order_id"],
                         round_id=order["round_id"], total=best["total"],
                         lex_key=best["lex_key"],
                         lines=best["lines"], tick=self.clock.now())
        self._send_reserve(order, 0)

    # ================= 双片保留 =================
    def _send_reserve(self, order: Dict[str, Any], idx: int) -> None:
        entry = order["reserve_progress"][idx]
        rn = order["round_no"]
        commit_id = f"{order['order_id']}-r{rn}"
        idem_key = f"{commit_id}:{entry['color']}"
        msg_id = f"rreq-{order['order_id']}-r{rn}-{entry['ws_id']}-{entry['color']}"
        entry.update(state="sent", corr=msg_id, commit_id=commit_id,
                     idem_key=idem_key, sent_tick=self.clock.now())
        self.bus.send(
            "reserve_request", frm=self.addr, to=entry["ws_addr"],
            payload={"order_id": order["order_id"], "round_id": order["round_id"],
                     "round_no": rn, "commit_id": commit_id,
                     "color": entry["color"], "quote_id": entry["quote_id"],
                     "expected_price": entry["price"], "qty": 1,
                     "idem_key": idem_key, "ttl_ticks": 80},
            msg_id=msg_id)
        self._save()

    def _on_reserve_reply(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        order = self._find_order(p.get("order_id"))
        if order is None:
            self._reject_reply(env, None, "unknown_order", "保留回复属于未知申请")
            return
        entry = next((e for e in order.get("reserve_progress", [])
                      if e.get("idem_key") == p.get("idem_key")
                      or (e.get("color") == p.get("color")
                          and e.get("round_id") == p.get("round_id"))), None)
        if (order["status"] != OrderStatus.RESERVING
                or p.get("round_id") != order["round_id"] or entry is None):
            self._reject_reply(env, order, "stale_reserve_reply",
                               f"保留回复与当前保留轮次不匹配：{p.get('reason', '')}")
            return
        if p.get("ok"):
            h = p["hold"]
            entry.update(state="held", hold_id=h["hold_id"], piece_id=h["piece_id"],
                         price=h["price_locked"], created_tick=h["created_tick"],
                         expires_tick=h["expires_tick"], held_tick=self.clock.now())
            self._hist(order, "reserve_held", color=entry["color"],
                       ws=entry["name"], price=h["price_locked"],
                       hold_id=h["hold_id"], duplicate=p.get("duplicate_delivery"))
            self.store.event("reserve_held_ack", order_id=order["order_id"],
                             round_id=order["round_id"], color=entry["color"],
                             ws=entry["name"], hold_id=h["hold_id"],
                             price=h["price_locked"],
                             interval=[h["created_tick"], h["expires_tick"]],
                             tick=self.clock.now())
            self._save()
            held_idx = next((i for i, e in enumerate(order["reserve_progress"])
                             if e["state"] != "held"), None)
            if held_idx is None:
                self._lock_combo(order)
            else:
                self._send_reserve(order, held_idx)
        else:
            entry["state"] = "failed"
            entry["failure"] = {"reason": p.get("reason"), "detail": p.get("detail"),
                                "current_price": p.get("current_price")}
            self._hist(order, "reserve_failed", color=entry["color"],
                       ws=entry["name"], reason=p.get("reason"),
                       detail=p.get("detail"))
            self.store.event("reserve_failed", order_id=order["order_id"],
                             round_id=order["round_id"], color=entry["color"],
                             ws=entry["name"], reason=p.get("reason"),
                             detail=p.get("detail"), tick=self.clock.now())
            self._save()
            self._abort_to_next_round(
                order, reason=f"reserve_{p.get('reason')}",
                detail=p.get("detail", ""))

    def _lock_combo(self, order: Dict[str, Any]) -> None:
        entries = order["reserve_progress"]
        now = self.clock.now()
        start = max(int(e["created_tick"]) for e in entries)
        end = min(int(e["expires_tick"]) for e in entries)
        lines = [{
            "color": e["color"], "ws_addr": e["ws_addr"], "ws_id": e["ws_id"],
            "name": e["name"], "quote_id": e["quote_id"], "price": int(e["price"]),
            "hold_id": e["hold_id"], "piece_id": e["piece_id"],
            "created_tick": e["created_tick"], "expires_tick": e["expires_tick"],
        } for e in entries]
        lock_id = f"lock-{order['order_id']}-r{order['round_no']}"
        order["locked_quote"] = {
            "lock_id": lock_id, "order_id": order["order_id"],
            "round_id": order["round_id"], "commit_id": entries[0]["commit_id"],
            "lines": lines, "total": sum(l["price"] for l in lines),
            "locked_tick": now,
            "common_interval": {"start": start, "end": end,
                                "non_empty": start <= end},
        }
        order["status"] = OrderStatus.LOCKED
        self._save()
        self._hist(order, "quote_locked", lock_id=lock_id,
                   total=order["locked_quote"]["total"],
                   common_interval=[start, end])
        self.store.event("quote_locked", order_id=order["order_id"],
                         lock_id=lock_id, round_id=order["round_id"],
                         total=order["locked_quote"]["total"],
                         lines=lines, common_interval=[start, end], tick=now)
        # 下一步才对外承诺；用自消息制造“锁证已落盘、承诺尚未发出”的崩溃窗口
        self.bus.send("commit_lock", frm=self.addr, to=self.addr,
                      payload={"order_id": order["order_id"], "lock_id": lock_id},
                      msg_id=f"cl-{lock_id}", deliver_tick=now)

    def _on_commit_lock(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        order = self._find_order(p.get("order_id"))
        if order is None or order["status"] != OrderStatus.LOCKED:
            return
        lq = order.get("locked_quote")
        if not lq or lq["lock_id"] != p.get("lock_id"):
            self._reject_reply(env, order, "lock_mismatch", "commit_lock 与锁定证据不符")
            return
        now = self.clock.now()
        promise = {
            "promise_id": f"promise-{order['order_id']}",
            "promised_tick": now, "lock_id": lq["lock_id"],
            "round_id": lq["round_id"], "commit_id": lq["commit_id"],
            "total": lq["total"],
            "lines": [{k: l[k] for k in
                       ("color", "ws_addr", "ws_id", "name", "price",
                        "hold_id", "piece_id")} for l in lq["lines"]],
        }
        order["promise"] = promise
        order["status"] = OrderStatus.PROMISED
        order["dispatches"] = [{
            "color": l["color"], "ws_addr": l["ws_addr"], "ws_id": l["ws_id"],
            "name": l["name"], "hold_id": l["hold_id"], "price": l["price"],
            "parcel_id": f"parcel-{order['order_id']}-{l['color']}",
            "parcel": None, "consume_state": "pending", "mail_received": False,
            "mail_status": None,
        } for l in promise["lines"]]
        self._save()
        text = (f"申请 {order['order_id']} 已对客户作出【双色整体承诺】："
                + "；".join(f"{color_cn(l['color'])}色由工坊 {l['name']} 供应 "
                           f"（锁定 {l['price']} 元）" for l in promise["lines"])
                + f"，合计 {promise['total']} 元。两色同承诺、同履约，"
                  f"任一色未确认寄出则本申请不完成。")
        self.notify_customer(order, "promised_both", text,
                             total=promise["total"],
                             lines=promise["lines"],
                             common_interval=lq["common_interval"])
        self.store.event("external_promise_committed", order_id=order["order_id"],
                         promise_id=promise["promise_id"], total=promise["total"],
                         lines=promise["lines"], tick=now)
        self._hist(order, "external_promise", total=promise["total"])
        self._kick_fulfillment(order)

    # ================= 轮次失败 / 重试 / 终态 =================
    def _release_held(self, order: Dict[str, Any], reason: str) -> None:
        for e in order.get("reserve_progress", []):
            if e.get("state") == "held" and e.get("hold_id"):
                self.bus.send("release_request", frm=self.addr,
                              to=e["ws_addr"],
                              payload={"hold_id": e["hold_id"],
                                       "order_id": order["order_id"], "reason": reason},
                              msg_id=f"rel-{order['order_id']}-{e['hold_id']}")
                e["state"] = "release_sent"
        # locked_quote 里的保留（崩溃恢复路径不走这里，仅防御性）
        lq = order.get("locked_quote")
        if lq and order["status"] != OrderStatus.ABORTED_NO_PROMISE:
            for l in lq["lines"]:
                if not any(e.get("hold_id") == l["hold_id"] for e in order["reserve_progress"]):
                    self.bus.send("release_request", frm=self.addr, to=l["ws_addr"],
                                  payload={"hold_id": l["hold_id"],
                                           "order_id": order["order_id"],
                                           "reason": reason},
                                  msg_id=f"rel2-{order['order_id']}-{l['hold_id']}")

    def _abort_to_next_round(self, order: Dict[str, Any], reason: str, detail: str) -> None:
        self._release_held(order, reason)
        self.store.event("round_aborted", order_id=order["order_id"],
                         round_id=order["round_id"], reason=reason, detail=detail,
                         round_no=order["round_no"], tick=self.clock.now())
        self._hist(order, "round_aborted", reason=reason, detail=detail)
        if order["round_no"] >= self.max_rounds:
            self._close_declined(order, reason, detail)
            return
        self._save()
        self.start_round(order)

    def _close_declined(self, order: Dict[str, Any], reason: str, detail: str) -> None:
        order["status"] = OrderStatus.DECLINED
        order["conclusion"] = {
            "kind": "declined", "tick": self.clock.now(), "reason": reason,
            "text": (f"申请 {order['order_id']} 结论：未能组成可同时承诺的双色组合"
                     f"（{reason}：{detail}）。按规程未对外作出任何外送承诺，"
                     f"客户侧无任何单色承诺。"),
        }
        self._save()
        self.store.event("order_declined", order_id=order["order_id"],
                         reason=reason, detail=detail, tick=self.clock.now())
        self.notify_customer(order, "conclusion_declined", order["conclusion"]["text"],
                             conclusion=order["conclusion"])

    def _fail_after_promise(self, order: Dict[str, Any], reason: str, detail: str) -> None:
        order["status"] = OrderStatus.FULFILLMENT_FAILED
        order["conclusion"] = {
            "kind": "fulfillment_failed", "tick": self.clock.now(),
            "reason": reason, "text": f"申请 {order['order_id']} 已承诺但履约失败：{detail}",
        }
        self._save()
        self.store.event("fulfillment_failed", order_id=order["order_id"],
                         reason=reason, detail=detail, tick=self.clock.now())
        self.notify_customer(order, "conclusion_failed", order["conclusion"]["text"],
                             conclusion=order["conclusion"])

    # ================= 履约：工坊交付 → 寄出端 → 双确认 =================
    def _kick_fulfillment(self, order: Dict[str, Any]) -> None:
        for d in order["dispatches"]:
            if d["consume_state"] != "consumed":
                self._send_consume(order, d)
            elif d.get("parcel") and not d.get("mail_received"):
                self._send_mail_receive(order, d)
        self._schedule_poll(order, delay=1)

    def _send_consume(self, order: Dict[str, Any], d: Dict[str, Any]) -> None:
        msg_id = f"consume-{order['order_id']}-{d['color']}"
        d["consume_state"] = "sent"
        self.bus.send("consume_request", frm=self.addr, to=d["ws_addr"],
                      payload={"order_id": order["order_id"], "hold_id": d["hold_id"],
                               "color": d["color"]},
                      msg_id=msg_id)
        self._save()

    def _on_release_reply(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        order = self._find_order(p.get("order_id"))
        self.store.event("release_reply", ok=p.get("ok"), hold_id=p.get("hold_id"),
                         status=p.get("status"), tick=self.clock.now())
        if order:
            for e in order.get("reserve_progress", []):
                if e.get("hold_id") == p.get("hold_id"):
                    e["state"] = f"released:{p.get('status')}"
            self._save()

    def _on_consume_reply(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        order = self._find_order(p.get("parcel", {}).get("order_id")
                                 or p.get("order_id"))
        if order is None or order["status"] != OrderStatus.PROMISED:
            self.store.event("consume_reply_ignored", payload=p, tick=self.clock.now())
            return
        d = next((x for x in order["dispatches"]
                  if x["hold_id"] == p.get("hold_id") or x["color"] == p.get("parcel", {}).get("color")), None)
        if d is None:
            return
        if not p.get("ok"):
            self._fail_after_promise(order, f"consume_{p.get('reason')}",
                                     p.get("detail", "工坊无法交付已保留色片"))
            return
        parcel = p["parcel"]
        d["consume_state"] = "consumed"
        d["parcel"] = parcel
        d["parcel_id"] = parcel["parcel_id"]
        self._hist(order, "piece_consumed", color=d["color"], ws=d["name"],
                   parcel_id=parcel["parcel_id"])
        self._save()
        self._send_mail_receive(order, d)

    def _send_mail_receive(self, order: Dict[str, Any], d: Dict[str, Any]) -> None:
        self.bus.send("mail_receive", frm=self.addr, to="mailing",
                      payload={"parcel": d["parcel"]},
                      msg_id=f"mailrec-{d['parcel_id']}")
        d["mail_state"] = "receive_sent"
        self._save()

    def _on_mail_receive_reply(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        # 回复可能不带 order_id，用 parcel_id 反查
        order = None
        for o in self.orders.values():
            if any(d.get("parcel_id") == p.get("parcel_id") for d in o.get("dispatches", [])):
                order = o
                break
        if order is None:
            self.store.event("mail_receive_reply_unknown", payload=p,
                             tick=self.clock.now())
            return
        d = next(d for d in order["dispatches"] if d.get("parcel_id") == p.get("parcel_id"))
        if p.get("ok"):
            d["mail_received"] = True
            d["mail_state"] = p.get("status", "received")
            self._hist(order, "mail_received", color=d["color"],
                       parcel_id=p.get("parcel_id"), duplicate=p.get("duplicate"))
        else:
            self._hist(order, "mail_receive_failed", color=d["color"], reason=p.get("reason"))
        self._save()
        if all(x.get("mail_received") for x in order["dispatches"]):
            self._send_mail_status(order)

    def _schedule_poll(self, order: Dict[str, Any], delay: Optional[int] = None) -> None:
        rn = len(order.get("history", []))
        self.bus.send("poll_mail", frm=self.addr, to=self.addr,
                      payload={"order_id": order["order_id"]},
                      msg_id=f"poll-{order['order_id']}-{rn}-{self.clock.now()}",
                      deliver_tick=self.clock.now() + (self.poll_interval if delay is None else delay))

    def _on_poll_mail(self, env: Dict[str, Any]) -> None:
        order = self._find_order(env["payload"].get("order_id"))
        if order and order["status"] == OrderStatus.PROMISED:
            self._send_mail_status(order)

    def _send_mail_status(self, order: Dict[str, Any]) -> None:
        self.bus.send("mail_status_request", frm=self.addr, to="mailing",
                      payload={"order_id": order["order_id"]},
                      msg_id=f"mstat-{order['order_id']}-{self.clock.now()}-{len(order['history'])}")

    def _on_mail_status_reply(self, env: Dict[str, Any]) -> None:
        p = env["payload"]
        order = self._find_order(p.get("order_id"))
        if order is None or order["status"] != OrderStatus.PROMISED:
            return
        parcels = p.get("parcels", {})
        blocked: List[tuple] = []
        for d in order["dispatches"]:
            info = parcels.get(d["color"])
            if info:
                d["mail_status"] = info.get("status")
                d["sent_tick"] = info.get("sent_tick")
                d["recall_hold"] = info.get("recall_hold")
                if info.get("recall_hold") and info.get("status") != "sent":
                    blocked.append((d, info))
        self._save()
        if blocked:
            # 召回闸门拦截：受影响片未寄出，订单绝不能完成；承诺与锁定价不动
            self._recall_intercept_order(order, blocked)
        elif p.get("all_sent") and len(parcels) >= len(order["colors"]):
            self._complete_order(order, p)
        else:
            self._schedule_poll(order)

    def _recall_intercept_order(self, order: Dict[str, Any],
                                blocked: List[tuple]) -> None:
        now = self.clock.now()
        items = [{
            "color": d["color"], "color_cn": color_cn(d["color"]),
            "ws_id": d["ws_id"], "name": d["name"],
            "parcel_id": d.get("parcel_id"),
            "recall_id": info.get("recall_hold"),
            "glaze_batch_key": info.get("glaze_batch_key"),
            "mail_status": info.get("status"),
        } for d, info in blocked]
        recall_ids = sorted({it["recall_id"] for it in items if it.get("recall_id")})
        total = (order.get("promise") or {}).get("total")
        order["status"] = OrderStatus.RECALL_INTERCEPTED
        order["recall_interception"] = {"tick": now, "recall_ids": recall_ids,
                                        "items": items}
        desc = "；".join(f"{it['color_cn']}色片（{it['name']}，包裹 {it['parcel_id']}，"
                         f"批次 {it['glaze_batch_key']}）" for it in items)
        order["conclusion"] = {
            "kind": "recall_intercepted", "tick": now,
            "recall_ids": recall_ids, "items": items, "total": total,
            "text": (f"申请 {order['order_id']} 命中釉料召回 {','.join(recall_ids)}："
                     f"{desc} 已被独立寄出端拦截（未确认实际寄出）。"
                     f"原双色承诺与锁定价格（合计 {total} 元）保持不变，召回不改单、"
                     f"不改价；被拦截色片不计为已寄出，本申请不显示完成。"
                     f"若同一订单另有已落盘寄出的命中片，由召回处置结果列入"
                     f"「已寄出，需通知客户」并通知对应客户。"),
        }
        self._save()
        self.store.event("order_recall_intercepted", order_id=order["order_id"],
                         recall_ids=recall_ids, items=items, total=total, tick=now)
        self._hist(order, "order_recall_intercepted", recall_ids=recall_ids,
                   items=[(it["color"], it["parcel_id"]) for it in items])
        self.notify_customer(order, "conclusion_recall_intercepted",
                             order["conclusion"]["text"],
                             conclusion=order["conclusion"],
                             recall_ids=recall_ids, recall_items=items)

    def _complete_order(self, order: Dict[str, Any], mail_status: Dict[str, Any]) -> None:
        now = self.clock.now()
        shipments = {d["color"]: {"parcel_id": d["parcel_id"],
                                  "ws": d["name"], "price": d["price"],
                                  "status": d.get("mail_status", "sent")}
                     for d in order["dispatches"]}
        order["status"] = OrderStatus.COMPLETED
        order["conclusion"] = {
            "kind": "completed", "tick": now, "total": order["promise"]["total"],
            "text": (f"申请 {order['order_id']} 已完成：两种颜色色片均确认实际寄出。"
                     f"组合总价 {order['promise']['total']} 元（锁定价，未受后续改价影响）。"),
            "shipments": shipments,
        }
        self._save()
        self.store.event("order_completed", order_id=order["order_id"],
                         total=order["promise"]["total"], shipments=shipments, tick=now)
        self._hist(order, "order_completed", total=order["promise"]["total"])
        self.notify_customer(order, "completed", order["conclusion"]["text"],
                             conclusion=order["conclusion"], total=order["promise"]["total"],
                             shipments=shipments)

    # ================= 故障恢复 =================
    def recover(self) -> Dict[str, Any]:
        """重启后对所有非终态申请做对账。返回恢复动作摘要。"""
        summary = {"resumed_promised": [], "aborted_no_promise": []}
        for order in list(self.orders.values()):
            if order["status"] in ("COMPLETED", "DECLINED",
                                   "ABORTED_NO_PROMISE", "FULFILLMENT_FAILED"):
                continue
            if order.get("promise"):
                summary["resumed_promised"].append(order["order_id"])
                self.store.event("recovery_resume_promised",
                                 order_id=order["order_id"],
                                 status=order["status"], tick=self.clock.now())
                self._hist(order, "recovery_resume_promised")
                self.notify_customer(order, "recovery_notice",
                                     f"申请 {order['order_id']} 的双色承诺此前已对外作出，"
                                     f"恢复后继续履行，义务与锁定价格保持不变。")
                self._kick_fulfillment(order)
            else:
                # 整体事务尚未对外承诺 → 两色可全不保留
                hold_ids: List[tuple] = []
                seen = set()
                for e in order.get("reserve_progress", []):
                    if e.get("hold_id") and e["hold_id"] not in seen:
                        seen.add(e["hold_id"])
                        hold_ids.append((e["hold_id"], e["ws_addr"]))
                lq = order.get("locked_quote")
                if lq:
                    for l in lq["lines"]:
                        if l["hold_id"] not in seen:
                            seen.add(l["hold_id"])
                            hold_ids.append((l["hold_id"], l["ws_addr"]))
                for hid, addr in hold_ids:
                    self.bus.send("release_request", frm=self.addr, to=addr,
                                  payload={"hold_id": hid, "order_id": order["order_id"],
                                           "reason": "coordinator_recovery_no_promise"},
                                  msg_id=f"recrel-{order['order_id']}-{hid}")
                order["status"] = OrderStatus.ABORTED_NO_PROMISE
                order["conclusion"] = {
                    "kind": "aborted_no_promise", "tick": self.clock.now(),
                    "released_holds": [h for h, _ in hold_ids],
                    "text": (f"申请 {order['order_id']} 在故障恢复前尚未对外作出双色承诺；"
                             f"按规程两色保留全部撤销（{len(hold_ids)} 片），"
                             f"本申请明确结论：未成交、无外送承诺，客户侧从未收到单色承诺。"
                             f"客户可重新提交新申请。"),
                }
                summary["aborted_no_promise"].append(order["order_id"])
                self._save()
                self.store.event("recovery_abort_no_promise",
                                 order_id=order["order_id"],
                                 released_holds=[h for h, _ in hold_ids],
                                 tick=self.clock.now())
                self._hist(order, "recovery_abort_no_promise",
                           released=[h for h, _ in hold_ids])
                self.notify_customer(order, "conclusion_aborted_recovery",
                                     order["conclusion"]["text"],
                                     conclusion=order["conclusion"])
        self._save()
        return summary
