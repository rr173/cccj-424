"""工坊服务：本地色卡与价格的唯一权威。

每个工坊一个独立状态目录（``state.json`` 原子快照 + ``workshop_events.jsonl``
审计日志），不与任何其他服务共享数据库。

关键规则
--------
* 报价（quote）是非约束性的、带 round/quote 标识的瞬时信息；
* 保留（reserve）成功即形成对协调方的真实承诺：**价格在保留瞬间锁定**，
  之后工坊改价（含涨价逆转）不得改写该保留的价格；
* 保留是“短时”租约（hold_ttl 个逻辑 tick），到期自动释放；
* 可配置数量门槛 ``min_qty``：低于门槛的保留请求被拒绝；
* 本地顾客可随时直接买走“可用”色片（control_local_sale），
  从而让随后的 reserve 因无片而失败——这是剧本中的抢片来源；
* 工坊永远响应报价请求（不允许“全店停止定价”作为故障处理手段）；
  链路中断由总线层模拟，恢复后报价照常。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from .bus import Actor, Bus
from .model import color_cn
from .store import Clock, DurableState


class WorkshopError(RuntimeError):
    pass


class WorkshopActor(Actor):
    def __init__(self, bus: Bus, ws_id: str, name: str, state_dir: Path | str,
                 clock: Clock, hold_ttl: int = 80) -> None:
        super().__init__(bus)
        self.ws_id = ws_id
        self.name = name
        self.addr = f"ws_{ws_id}"
        self.clock = clock
        self.hold_ttl = hold_ttl
        self.store = DurableState(state_dir, "workshop_state.json",
                                  log_name="workshop_events.jsonl")
        d = self.store.data
        d.setdefault("ws_id", ws_id)
        d.setdefault("name", name)
        d.setdefault("price_seq", 0)
        d.setdefault("quote_seq", 0)
        d.setdefault("hold_seq", 0)
        d.setdefault("color_cards", {})
        d.setdefault("holds", {})          # hold_id -> hold record
        d.setdefault("idem_index", {})      # idem_key -> hold_id
        d.setdefault("quotes", [])         # 近期报价（供 reserve 校验 quote_id）
        self.store.save()

    # ---------- 初始化本地色卡（剧本装配） ----------
    def setup_color(self, color: str, price: int, pieces: int = 1,
                    min_qty: int = 1) -> "WorkshopActor":
        cards = self.store.data["color_cards"]
        card = cards.setdefault(color, {"price": price, "min_qty": min_qty,
                                        "pieces": []})
        card["price"] = price
        card["min_qty"] = min_qty
        existing = {p["piece_id"] for p in card["pieces"]}
        for i in range(1, pieces + 1):
            pid = f"{self.ws_id}-{color}-{i}"
            if pid not in existing:
                card["pieces"].append({
                    "piece_id": pid, "color": color,
                    "status": "available",  # available | held | sold_local | dispatched
                    "hold_id": None,
                })
        self.store.data.setdefault("price_log", []).append(
            {"tick": self.clock.now(), "color": color, "old": None, "new": price,
             "source": "setup"})
        self.store.save()
        return self

    # ---------- 外部剧本事件：改价 / 本地顾客买片 ----------
    def control_set_price(self, color: str, new_price: int) -> Dict[str, Any]:
        card = self.store.data["color_cards"][color]
        old = card["price"]
        card["price"] = new_price
        self.store.data.setdefault("price_log", []).append(
            {"tick": self.clock.now(), "color": color, "old": old,
             "new": new_price, "source": "script_price_change"})
        self.store.event("price_changed", ws=self.ws_id, color=color,
                         old=old, new=new_price, tick=self.clock.now(),
                         note="已存在保留的锁定价格不受影响")
        self.store.save()
        return {"ws_id": self.ws_id, "color": color, "old": old, "new": new_price,
                "tick": self.clock.now()}

    def control_local_sale(self, color: str,
                           piece_id: Optional[str] = None) -> Dict[str, Any]:
        """本地顾客当场买走一片；只能买未被保留的可用片。"""
        self.sweep_expired()
        card = self.store.data["color_cards"][color]
        target = None
        if piece_id:
            for p in card["pieces"]:
                if p["piece_id"] == piece_id:
                    target = p
                    break
            if target is None:
                raise WorkshopError(f"{self.name} 没有色片 {piece_id}")
            if target["status"] != "available":
                raise WorkshopError(
                    f"{self.name} 色片 {piece_id} 当前状态 {target['status']}，本地顾客无法购买")
        else:
            for p in card["pieces"]:
                if p["status"] == "available":
                    target = p
                    break
        if target is None:
            self.store.event("local_sale_failed", ws=self.ws_id, color=color,
                             reason="no_available_piece", tick=self.clock.now())
            self.store.save()
            raise WorkshopError(f"{self.name} 的{color_cn(color)}色已无可售色片")
        target["status"] = "sold_local"
        target["hold_id"] = None
        rec = {"piece_id": target["piece_id"], "color": color,
               "ws_id": self.ws_id, "tick": self.clock.now()}
        self.store.event("local_sale", **rec)
        self.store.save()
        return rec

    # ---------- 釉料批次追溯：把召回台账中的绑定镜像到实际色片记录 ----------
    def attach_glaze(self, piece_id: str, glaze_ref: Dict[str, Any]) -> Dict[str, Any]:
        """把一片色片的用料批次写到色卡片记录上。

        绑定权威在召回台账（``RecallService.bind_piece``），这里只是让
        “实际交接的那一片”在生成交接清单/包裹时带上批次，寄出端与召回
        处置据此判定；未调用本方法的色片 ``glaze_batch`` 为空 = 未追溯。
        """
        target = None
        target_color = None
        for color, card in self.store.data["color_cards"].items():
            for p in card.get("pieces", []):
                if p["piece_id"] == piece_id:
                    target = p
                    target_color = color
                    break
            if target is not None:
                break
        if target is None:
            raise WorkshopError(f"{self.name} 没有色片 {piece_id}，无法绑定釉料批次")
        ref = {
            "ws_id": glaze_ref.get("ws_id"),
            "batch_no": glaze_ref.get("batch_no"),
            "key": glaze_ref.get("key")
            or f"{glaze_ref.get('ws_id')}::{glaze_ref.get('batch_no')}",
        }
        target["glaze_batch"] = ref
        self.store.event("piece_glaze_attached", ws=self.ws_id, piece_id=piece_id,
                         color=target_color, glaze_batch=ref, tick=self.clock.now())
        self.store.save()
        return {"ws_id": self.ws_id, "piece_id": piece_id,
                "color": target_color, "glaze_batch": ref}

    # ---------- 烧制调度：合格品交回实际色片库存（按工单幂等） ----------
    def receive_fired_pieces(self, work_order_id: str, color: str,
                             qualified: int, recipe_id: Optional[str] = None,
                             confirmed_tick: Optional[int] = None) -> Dict[str, Any]:
        """把烧制合格片作为**新色片**加入本工坊色卡（可售 available）。

        * 新片沿用色卡现价与既有售卖 / 报价 / 保留流程，不另建价格体系；
        * 片号按 ``<ws>-<color>-fired-<工单>-<k>`` 确定性生成，同一工单的
          入库重送 / 重启重放命中已有片号即幂等返回，绝不重复增加库存；
        * ``qualified=0`` 不产生色片；色卡不存在则报错（工单登记时已校验
          该颜色是工坊已有颜色）。
        """
        work_order_id = str(work_order_id)
        card = self.store.data["color_cards"].get(color)
        if card is None:
            raise WorkshopError(
                f"{self.name} 没有{color_cn(color)}色卡，无法接收入库工单 {work_order_id}")
        pieces = card.setdefault("pieces", [])
        prior = [p for p in pieces if p.get("work_order_id") == work_order_id]
        if prior:
            # 入库重送 / 重启后重复应用：返回原入库结果，不新增一片
            rec = {"ws_id": self.ws_id, "work_order_id": work_order_id,
                   "color": color, "qualified": len(prior),
                   "piece_ids": [p["piece_id"] for p in prior],
                   "duplicate": True, "tick": self.clock.now()}
            self.store.event("fired_inbound_idempotent", ws=self.ws_id,
                             work_order_id=work_order_id, color=color,
                             piece_ids=rec["piece_ids"], tick=self.clock.now())
            self.store.save()
            return rec
        if not isinstance(qualified, int) or isinstance(qualified, bool) or qualified < 0:
            raise WorkshopError(f"工单 {work_order_id} 合格片数非法：{qualified!r}")
        added: List[str] = []
        now = self.clock.now() if confirmed_tick is None else int(confirmed_tick)
        for k in range(1, qualified + 1):
            pid = f"{self.ws_id}-{color}-fired-{work_order_id}-{k}"
            pieces.append({
                "piece_id": pid, "color": color, "status": "available",
                "hold_id": None, "origin": "kiln_fired",
                "work_order_id": work_order_id, "recipe_id": recipe_id,
                "fired_confirmed_tick": now,
                # 没有用料登记的新片不带 glaze_batch → 沿用既有“未追溯”规则
            })
            added.append(pid)
        self.store.event("fired_pieces_received", ws=self.ws_id,
                         work_order_id=work_order_id, color=color,
                         recipe_id=recipe_id, qualified=qualified,
                         piece_ids=added, tick=now)
        self.store.save()
        return {"ws_id": self.ws_id, "work_order_id": work_order_id,
                "color": color, "qualified": qualified,
                "piece_ids": added, "duplicate": False, "tick": now}

    # ---------- 租约清扫 ----------
    def sweep_expired(self) -> List[str]:
        now = self.clock.now()
        released: List[str] = []
        for hid, h in self.store.data["holds"].items():
            if h["status"] == "active" and h.get("expires_tick", now) <= now:
                h["status"] = "expired"
                piece = self._find_piece(h["color"], h["piece_id"])
                if piece and piece["status"] == "held" and piece.get("hold_id") == hid:
                    piece["status"] = "available"
                    piece["hold_id"] = None
                released.append(hid)
                self.store.event("hold_expired", ws=self.ws_id, hold_id=hid,
                                 order_id=h.get("order_id"), color=h["color"],
                                 tick=now)
        if released:
            self.store.save()
        return released

    def _find_piece(self, color: str, piece_id: str) -> Optional[Dict[str, Any]]:
        for p in self.store.data["color_cards"][color]["pieces"]:
            if p["piece_id"] == piece_id:
                return p
        return None

    # ---------- 消息入口 ----------
    def receive(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        payload = env.get("payload", {})
        if mtype == "ping":
            self._reply(env, "pong", {"ws_id": self.ws_id, "name": self.name,
                                      "tick": self.clock.now()})
        elif mtype == "quote_request":
            self._on_quote(env, payload)
        elif mtype == "reserve_request":
            self._on_reserve(env, payload)
        elif mtype == "release_request":
            self._on_release(env, payload)
        elif mtype == "consume_request":
            self._on_consume(env, payload)
        elif mtype == "hold_status_request":
            self._on_hold_status(env, payload)
        else:
            self.store.event("unknown_message", ws=self.ws_id, type=mtype)

    def _reply(self, env: Dict[str, Any], rtype: str, payload: Dict[str, Any]) -> None:
        self.bus.send(rtype, frm=self.addr, to=env["frm"],
                      payload=payload, corr=env["id"])

    # ---------- 报价 ----------
    def _on_quote(self, env: Dict[str, Any], p: Dict[str, Any]) -> None:
        self.sweep_expired()
        round_id = p["round_id"]
        order_id = p.get("order_id")
        quotes: List[Dict[str, Any]] = []
        for color in p.get("colors", []):
            card = self.store.data["color_cards"].get(color)
            if card is None:
                continue  # 本店不经营该色，不产生报价
            available = sum(1 for x in card["pieces"] if x["status"] == "available")
            self.store.data["quote_seq"] += 1
            qid = f"q-{self.ws_id}-{color}-{self.store.data['quote_seq']}"
            quote = {
                "quote_id": qid,
                "ws_addr": self.addr,
                "ws_id": self.ws_id,
                "name": self.name,
                "color": color,
                "price": card["price"],
                "min_qty": card["min_qty"],
                "qty": 1,
                "available": available,
                "round_id": round_id,
                "order_id": order_id,
                "tick": self.clock.now(),
            }
            self.store.data["quotes"].append(quote)
            # 只保留最近 80 条报价，避免状态无限增长
            self.store.data["quotes"] = self.store.data["quotes"][-80:]
            quotes.append(quote)
        self.store.save()
        self.store.event("quote_issued", ws=self.ws_id, order_id=order_id,
                         round_id=round_id,
                         quotes=[{"quote_id": q["quote_id"], "color": q["color"],
                                  "price": q["price"], "available": q["available"]}
                                 for q in quotes], tick=self.clock.now())
        self._reply(env, "quote_reply", {
            "ok": True, "order_id": order_id, "round_id": round_id,
            "ws_addr": self.addr, "ws_id": self.ws_id, "name": self.name,
            "quotes": quotes, "tick": self.clock.now(),
        })

    def _find_quote(self, quote_id: str) -> Optional[Dict[str, Any]]:
        for q in reversed(self.store.data["quotes"]):
            if q["quote_id"] == quote_id:
                return q
        return None

    # ---------- 保留（承诺的形成） ----------
    def _on_reserve(self, env: Dict[str, Any], p: Dict[str, Any]) -> None:
        self.sweep_expired()
        idem_key = p["idem_key"]
        # 幂等：同一 idem_key 的重复投递返回同一保留
        existing_hid = self.store.data["idem_index"].get(idem_key)
        if existing_hid and existing_hid in self.store.data["holds"]:
            h = self.store.data["holds"][existing_hid]
            if h["status"] == "active":
                self._reply(env, "reserve_reply", self._reserve_reply_payload(
                    True, p, h, duplicate=True))
                return
        color = p["color"]
        quote = self._find_quote(p["quote_id"]) if p.get("quote_id") else None
        if quote is None:
            self._reserve_fail(env, p, "unknown_quote",
                               f"报价 {p.get('quote_id')} 不存在或已滚动淘汰")
            return
        if quote.get("price") != p.get("expected_price"):
            self._reserve_fail(env, p, "quote_price_mismatch",
                               f"报价价 {quote['price']} 与协调方预期 "
                               f"{p.get('expected_price')} 不一致")
            return
        card = self.store.data["color_cards"].get(color)
        if card is None:
            self._reserve_fail(env, p, "no_color_card", f"本店无{color_cn(color)}色卡")
            return
        if card["price"] != quote["price"]:
            self._reserve_fail(env, p, "price_changed",
                               f"报价后工坊已改价：报价 {quote['price']} → 现价 {card['price']}",
                               current_price=card["price"])
            return
        if p.get("qty", 1) < card.get("min_qty", 1):
            self._reserve_fail(env, p, "below_min_qty",
                               f"数量门槛：本店{color_cn(color)}色起订 {card['min_qty']} 片，"
                               f"本次仅 {p.get('qty', 1)} 片",
                               min_qty=card["min_qty"])
            return
        piece = next((x for x in card["pieces"] if x["status"] == "available"), None)
        if piece is None:
            self._reserve_fail(env, p, "sold_out",
                               f"{self.name}的{color_cn(color)}色最后一片已被本地顾客买走")
            return

        self.store.data["hold_seq"] += 1
        hid = f"hold-{self.ws_id}-{self.store.data['hold_seq']}"
        now = self.clock.now()
        ttl = int(p.get("ttl_ticks", self.hold_ttl))
        hold = {
            "hold_id": hid,
            "idem_key": idem_key,
            "order_id": p["order_id"],
            "round_id": p["round_id"],
            "round_no": p.get("round_no"),
            "commit_id": p["commit_id"],
            "ws_addr": self.addr,
            "ws_id": self.ws_id,
            "name": self.name,
            "color": color,
            "piece_id": piece["piece_id"],
            "quote_id": quote["quote_id"],
            "price_locked": quote["price"],   # ← 锁定价格，后续改价不改写
            "status": "active",
            "created_tick": now,
            "expires_tick": now + ttl,
            "released_tick": None,
            "consumed_tick": None,
            "parcel": None,
        }
        self.store.data["holds"][hid] = hold
        self.store.data["idem_index"][idem_key] = hid
        piece["status"] = "held"
        piece["hold_id"] = hid
        self.store.event("reserve_committed", ws=self.ws_id, hold_id=hid,
                         order_id=p["order_id"], commit_id=p["commit_id"],
                         color=color, piece_id=piece["piece_id"],
                         price_locked=quote["price"],
                         created_tick=now, expires_tick=hold["expires_tick"],
                         replay=bool(env.get("replay")))
        self.store.save()
        self._reply(env, "reserve_reply", self._reserve_reply_payload(True, p, hold))

    def _reserve_reply_payload(self, ok: bool, p: Dict[str, Any],
                               h: Dict[str, Any], duplicate: bool = False) -> Dict[str, Any]:
        return {
            "ok": ok, "order_id": p.get("order_id"), "round_id": p.get("round_id"),
            "commit_id": p.get("commit_id"), "color": p.get("color"),
            "idem_key": p.get("idem_key"), "ws_addr": self.addr,
            "ws_id": self.ws_id, "name": self.name,
            "duplicate_delivery": duplicate,
            "hold": {
                "hold_id": h["hold_id"], "piece_id": h["piece_id"],
                "color": h["color"], "price_locked": h["price_locked"],
                "created_tick": h["created_tick"], "expires_tick": h["expires_tick"],
                "status": h["status"],
            },
            "tick": self.clock.now(),
        }

    def _reserve_fail(self, env: Dict[str, Any], p: Dict[str, Any],
                      reason: str, detail: str, **extra: Any) -> None:
        self.store.event("reserve_rejected", ws=self.ws_id, order_id=p.get("order_id"),
                         round_id=p.get("round_id"), color=p.get("color"),
                         reason=reason, detail=detail, tick=self.clock.now())
        self.store.save()
        payload = {"ok": False, "order_id": p.get("order_id"),
                   "round_id": p.get("round_id"), "commit_id": p.get("commit_id"),
                   "color": p.get("color"), "idem_key": p.get("idem_key"),
                   "ws_addr": self.addr, "ws_id": self.ws_id, "name": self.name,
                   "reason": reason, "detail": detail, "tick": self.clock.now()}
        payload.update(extra)
        self._reply(env, "reserve_reply", payload)

    # ---------- 释放 ----------
    def _on_release(self, env: Dict[str, Any], p: Dict[str, Any]) -> None:
        hid = p["hold_id"]
        h = self.store.data["holds"].get(hid)
        if h is None:
            self._reply(env, "release_reply",
                        {"ok": False, "hold_id": hid, "reason": "unknown_hold"})
            return
        if h["status"] == "active":
            h["status"] = "released"
            h["released_tick"] = self.clock.now()
            piece = self._find_piece(h["color"], h["piece_id"])
            if piece and piece["status"] == "held" and piece.get("hold_id") == hid:
                piece["status"] = "available"
                piece["hold_id"] = None
            self.store.event("hold_released", ws=self.ws_id, hold_id=hid,
                             order_id=h.get("order_id"), color=h["color"],
                             tick=self.clock.now(), reason=p.get("reason"))
            self.store.save()
        else:
            # 幂等：重复释放 / 已过期 / 已消费都返回当前状态
            self.store.event("release_idempotent", ws=self.ws_id, hold_id=hid,
                             status=h["status"], tick=self.clock.now())
            self.store.save()
        self._reply(env, "release_reply",
                    {"ok": True, "hold_id": hid, "status": h["status"],
                     "color": h["color"], "order_id": h.get("order_id")})

    # ---------- 交付给寄出服务（消耗保留） ----------
    def _on_consume(self, env: Dict[str, Any], p: Dict[str, Any]) -> None:
        self.sweep_expired()
        hid = p["hold_id"]
        h = self.store.data["holds"].get(hid)
        if h is None:
            self._reply(env, "consume_reply",
                        {"ok": False, "hold_id": hid, "reason": "unknown_hold"})
            return
        if h["status"] == "consumed" and h.get("parcel"):
            # 幂等重试：返回同一份色片交接清单
            self._reply(env, "consume_reply",
                        {"ok": True, "hold_id": hid, "parcel": h["parcel"],
                         "duplicate": True})
            return
        if h["status"] != "active":
            self._reply(env, "consume_reply",
                        {"ok": False, "hold_id": hid, "reason": f"hold_{h['status']}",
                         "detail": f"保留状态为 {h['status']}，无法交付"})
            return
        now = self.clock.now()
        h["status"] = "consumed"
        h["consumed_tick"] = now
        piece = self._find_piece(h["color"], h["piece_id"])
        if piece:
            piece["status"] = "dispatched"
        # 以实际交接的那一片为准：携带该片刻录的用料批次（无绑定则为 None=未追溯）
        glaze_batch = (piece or {}).get("glaze_batch")
        parcel = {
            "parcel_id": f"parcel-{h['order_id']}-{h['color']}",
            "order_id": h["order_id"],
            "color": h["color"],
            "ws_addr": self.addr,
            "ws_id": self.ws_id,
            "ws_name": self.name,
            "piece_id": h["piece_id"],
            "hold_id": hid,
            "price_locked": h["price_locked"],
            "glaze_batch": glaze_batch,
            "created_tick": now,
        }
        h["parcel"] = parcel
        self.store.event("piece_handed_to_mailing", ws=self.ws_id, hold_id=hid,
                         parcel_id=parcel["parcel_id"], order_id=h["order_id"],
                         color=h["color"], price_locked=h["price_locked"],
                         glaze_batch=glaze_batch, tick=now)
        self.store.save()
        self._reply(env, "consume_reply", {"ok": True, "hold_id": hid, "parcel": parcel})

    def _on_hold_status(self, env: Dict[str, Any], p: Dict[str, Any]) -> None:
        self.sweep_expired()
        h = self.store.data["holds"].get(p["hold_id"])
        if h is None:
            self._reply(env, "hold_status_reply",
                        {"ok": False, "hold_id": p["hold_id"], "reason": "unknown_hold"})
            return
        self._reply(env, "hold_status_reply",
                    {"ok": True, "hold": {k: h[k] for k in
                                          ("hold_id", "status", "color", "order_id",
                                           "price_locked", "created_tick",
                                           "expires_tick")}})

    # ---------- 校验/取证用只读视图 ----------
    def snapshot(self) -> Dict[str, Any]:
        return self.store.data
