"""不变量校验器：只读取落盘产物（消息日志 / 状态快照 / 审计日志 / SQLite）。

既被剧本运行器在内存世界跑完后调用，也可被
``python -m pottery.cli verify <scenario_dir>`` 对历史运行单独执行。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .model import Check, OrderStatus
from .store import read_json
from .firing import optimize_schedule


def chk(check_id: str, ok: bool, detail: str) -> Check:
    return Check(check_id=check_id, ok=bool(ok), detail=detail)


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def price_at(price_log: List[Dict[str, Any]], color: str, tick: int) -> Optional[int]:
    """按价格变更日志重放某 tick 时刻的有效价格。"""
    price: Optional[int] = None
    for e in price_log or []:
        if e.get("color") == color and int(e.get("tick", 0)) <= int(tick):
            if e.get("new") is not None:
                price = int(e["new"])
    return price


@dataclass
class Artifacts:
    dir: Path
    messages: List[Dict[str, Any]]
    coord: Dict[str, Any]
    coord_events: List[Dict[str, Any]]
    workshops: Dict[str, Dict[str, Any]]
    ws_events: Dict[str, List[Dict[str, Any]]]
    mail_rows: List[Dict[str, Any]]
    mail_events: List[Dict[str, Any]]
    recall_state: Dict[str, Any] = field(default_factory=dict)
    recall_events: List[Dict[str, Any]] = field(default_factory=list)
    report: Optional[Dict[str, Any]] = field(default=None)
    settlement_state: Dict[str, Any] = field(default_factory=dict)
    settlement_events: List[Dict[str, Any]] = field(default_factory=list)
    bank_rows: List[Dict[str, Any]] = field(default_factory=list)
    bank_events: List[Dict[str, Any]] = field(default_factory=list)
    bank_account: Optional[Dict[str, Any]] = None
    firing_state: Dict[str, Any] = field(default_factory=dict)
    firing_events: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def orders(self) -> Dict[str, Dict[str, Any]]:
        return self.coord.get("orders", {})


def load_artifacts(scenario_dir: Path | str) -> Artifacts:
    d = Path(scenario_dir)
    messages = _read_jsonl(d / "messages.jsonl")
    coord = read_json(d / "coordinator" / "coordinator_state.json", default={}) or {}
    coord_events = _read_jsonl(d / "coordinator" / "coordinator_events.jsonl")
    workshops: Dict[str, Dict[str, Any]] = {}
    ws_events: Dict[str, List[Dict[str, Any]]] = {}
    for ws_dir in sorted(d.glob("ws_*")):
        state = read_json(ws_dir / "workshop_state.json", default={}) or {}
        workshops[ws_dir.name] = state
        ws_events[ws_dir.name] = _read_jsonl(ws_dir / "workshop_events.jsonl")

    mail_rows: List[Dict[str, Any]] = []
    mail_events: List[Dict[str, Any]] = []
    db = d / "mailing" / "mail.db"
    if db.exists():
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            mail_rows = [dict(r) for r in conn.execute("SELECT * FROM parcels ORDER BY received_tick")]
            mail_events = [dict(r) for r in conn.execute("SELECT * FROM mail_events ORDER BY id")]
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    report = read_json(d / "report.json", default=None)
    recall_state = read_json(d / "recall" / "recall_state.json", default={}) or {}
    recall_events = _read_jsonl(d / "recall" / "recall_events.jsonl")

    firing_state = read_json(d / "firing" / "firing_state.json", default={}) or {}
    firing_events = _read_jsonl(d / "firing" / "firing_events.jsonl")

    settlement_state = read_json(d / "settlement" / "settlement_state.json",
                                 default={}) or {}
    settlement_events = _read_jsonl(d / "settlement" / "settlement_events.jsonl")
    bank_rows: List[Dict[str, Any]] = []
    bank_events: List[Dict[str, Any]] = []
    bank_account: Optional[Dict[str, Any]] = None
    bdb = d / "bank" / "bank.db"
    if bdb.exists():
        conn = sqlite3.connect(str(bdb))
        conn.row_factory = sqlite3.Row
        try:
            bank_rows = [dict(r) for r in conn.execute(
                "SELECT * FROM bank_payments ORDER BY processed_tick")]
            bank_events = [dict(r) for r in conn.execute(
                "SELECT * FROM bank_events ORDER BY id")]
            acc = conn.execute("SELECT * FROM bank_account WHERE id=1").fetchone()
            bank_account = dict(acc) if acc else None
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return Artifacts(d, messages, coord, coord_events, workshops, ws_events,
                     mail_rows, mail_events, recall_state, recall_events, report,
                     settlement_state, settlement_events, bank_rows, bank_events,
                     bank_account, firing_state, firing_events)


def _quote_map(a: Artifacts) -> Dict[str, Dict[str, Any]]:
    qmap: Dict[str, Dict[str, Any]] = {}
    for rec in a.messages:
        if rec.get("event") == "send" and rec.get("type") == "quote_reply":
            for q in rec.get("payload", {}).get("quotes", []):
                qmap[q["quote_id"]] = q
    # 工坊状态里的报价也并入（跨进程/日志裁剪时的兜底）
    for ws in a.workshops.values():
        for q in ws.get("quotes", []):
            qmap.setdefault(q["quote_id"], q)
    return qmap


def _find_hold(a: Artifacts, hold_id: str) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    for ws_name, ws in a.workshops.items():
        h = ws.get("holds", {}).get(hold_id)
        if h is not None:
            return ws_name, h
    return None, None


def verify_directory(scenario_dir: Path | str) -> List[Check]:
    a = load_artifacts(scenario_dir)
    checks: List[Check] = []
    orders = a.orders
    qmap = _quote_map(a)

    # ---------- V01 每个申请都有终态与明确结论 ----------
    for oid, o in orders.items():
        terminal = o.get("status") in (OrderStatus.COMPLETED, OrderStatus.DECLINED,
                                       OrderStatus.ABORTED_NO_PROMISE,
                                       OrderStatus.FULFILLMENT_FAILED,
                                       OrderStatus.RECALL_INTERCEPTED)
        concl = o.get("conclusion")
        checks.append(chk(
            f"V01-terminal-conclusion:{oid}",
            terminal and bool(concl) and bool(concl.get("text")),
            f"status={o.get('status')} conclusion={'有' if concl else '无'}"))

    # ---------- V02 客户通知纪律：永不把单色单独承诺 ----------
    bad_notices = []
    promised_notices = 0
    for rec in a.messages:
        if rec.get("event") == "send" and rec.get("type") == "customer_notice":
            p = rec.get("payload", {})
            oid = p.get("order_id")
            order = orders.get(oid, {})
            if p.get("kind") == "promised_both":
                promised_notices += 1
                lines = p.get("lines", [])
                colors = set(p.get("colors", []))
                line_colors = {l.get("color") for l in lines}
                if len(lines) != 2 or line_colors != colors or len(line_colors) != 2:
                    bad_notices.append(f"{oid}: promised_both lines={lines}")
            # 任何“已承诺双色”视图的通知（含恢复重申）都必须有持久化的
            # 双色整体 promise 作为依据，绝不能来自只承诺了单色的状态
            if p.get("customer_view") == "committed_both":
                promise = order.get("promise") or {}
                plines = promise.get("lines", [])
                pcolors = {l.get("color") for l in plines}
                if len(plines) != 2 or pcolors != set(order.get("colors", [])):
                    bad_notices.append(
                        f"{oid}: 通知 {p.get('kind')} 声称 committed_both，"
                        f"但持久化 promise 明细={plines}")
    checks.append(chk("V02-no-single-color-commit", not bad_notices,
                      f"双色整体承诺通知 {promised_notices} 条；违规 {len(bad_notices)} 条 {bad_notices[:3]}"))

    # ---------- V15 恢复/完成后客户收到终态结论通知 ----------
    for oid, o in orders.items():
        kinds = [r.get("payload", {}).get("kind") for r in a.messages
                 if r.get("event") == "send" and r.get("type") == "customer_notice"
                 and r.get("payload", {}).get("order_id") == oid]
        st = o.get("status")
        expected = {
            OrderStatus.COMPLETED: "completed",
            OrderStatus.DECLINED: "conclusion_declined",
            OrderStatus.ABORTED_NO_PROMISE: "conclusion_aborted_recovery",
            OrderStatus.FULFILLMENT_FAILED: "conclusion_failed",
            OrderStatus.RECALL_INTERCEPTED: "conclusion_recall_intercepted",
        }.get(st)
        ok = expected is not None and expected in kinds
        checks.append(chk(f"V15-customer-terminal-notice:{oid}", ok,
                          f"status={st} 期望通知 {expected}，实际 kinds={kinds}"))

    # ---------- V03/V04 完成单：两份色片都确认实际寄出、总价锁证一致 ----------
    for oid, o in orders.items():
        if o.get("status") != OrderStatus.COMPLETED:
            continue
        mail_parcels = {r["color"]: r for r in a.mail_rows if r["order_id"] == oid}
        colors = set(o.get("colors", []))
        both = colors <= set(mail_parcels) and len(mail_parcels) >= 2
        sent = all(p["status"] == "sent" for p in mail_parcels.values()) and both
        checks.append(chk(f"V03-both-parcels-sent:{oid}", sent,
                          f"mail.db 中 {len(mail_parcels)} 个包裹，状态="
                          f"{ {c: p['status'] for c, p in mail_parcels.items()} }"))
        promise = o.get("promise") or {}
        total_ok = promise.get("total") == sum(l["price"] for l in promise.get("lines", []))
        ship_ok = True
        details = []
        for l in promise.get("lines", []):
            mp = mail_parcels.get(l["color"])
            if not mp or mp["locked_price"] != l["price"]:
                ship_ok = False
                details.append(f"{l['color']} 锁价 {l['price']} vs 邮寄记录 "
                               f"{None if not mp else mp['locked_price']}")
        concl_ship = (o.get("conclusion") or {}).get("shipments", {})
        if set(concl_ship.keys()) != colors:
            ship_ok = False
            details.append(f"结论 shipments={list(concl_ship)}")
        checks.append(chk(f"V04-locked-total-and-prices:{oid}", total_ok and ship_ok,
                          f"承诺总价 {promise.get('total')}，明细核对 {'通过' if ship_ok else details}"))

    # ---------- V05/V06/V07/V08 每个锁定组合的同轮证据、共同区间、价格免疫、最优性 ----------
    for oid, o in orders.items():
        lq = o.get("locked_quote")
        if not lq:
            continue
        rid = lq["round_id"]
        # V05 同一 round
        cross = [l["quote_id"] for l in lq["lines"]
                 if l["quote_id"] not in qmap or qmap[l["quote_id"]].get("round_id") != rid]
        checks.append(chk(f"V05-same-round-quotes:{oid}:{lq['lock_id']}", not cross,
                          f"锁定轮次 {rid}；跨轮/缺失 quote={cross}"))
        # V06 真实共同可供区间 + 工坊保留记录一致
        ci = lq.get("common_interval", {})
        interval_ok = bool(ci.get("non_empty")) and ci.get("start", 0) <= ci.get("end", 0)
        hold_details = []
        for l in lq["lines"]:
            ws_name, h = _find_hold(a, l["hold_id"])
            if h is None:
                interval_ok = False
                hold_details.append(f"{l['hold_id']} 缺失")
                continue
            if h.get("price_locked") != l["price"]:
                interval_ok = False
                hold_details.append(f"{l['hold_id']} 锁价 {h.get('price_locked')} != {l['price']}")
            if int(h.get("created_tick", 0)) > int(ci.get("end", 1 << 30)):
                interval_ok = False
                hold_details.append(f"{l['hold_id']} 创建晚于区间结束")
            if int(h.get("expires_tick", 0)) < int(ci.get("start", -1)):
                interval_ok = False
                hold_details.append(f"{l['hold_id']} 过期早于区间开始")
        checks.append(chk(f"V06-real-common-interval:{oid}", interval_ok,
                          f"共同区间 [{ci.get('start')},{ci.get('end')}]（tick）；"
                          f"双保留证据 {'一致' if not hold_details else hold_details}"))
        # V07 锁定价不受后续改价影响
        immune = []
        for l in lq["lines"]:
            ws_state = a.workshops.get(f"ws_{l['ws_id']}", {})
            log = ws_state.get("price_log", [])
            eff_at_lock = price_at(log, l["color"], l.get("created_tick", lq.get("locked_tick", 0)))
            cur = ws_state.get("color_cards", {}).get(l["color"], {}).get("price")
            ok = eff_at_lock == l["price"]
            if cur is not None and cur != l["price"]:
                # 发生过逆转：锁定记录与（若有）邮寄锁价必须仍是原价
                _, h = _find_hold(a, l["hold_id"])
                if not h or h.get("price_locked") != l["price"]:
                    ok = False
            immune.append(f"{l['name']}/{l['color']} 锁 {l['price']} "
                          f"（锁时有效价 {eff_at_lock}，现价 {cur}）")
            if not ok:
                break
        checks.append(chk(f"V07-price-lock-immune-to-reversal:{oid}",
                          all(price_at(a.workshops.get(f"ws_{l['ws_id']}", {}).get("price_log", []),
                                       l["color"], l.get("created_tick", 0)) == l["price"]
                              for l in lq["lines"]),
                          "；".join(immune)))
        # V08 同轮报价重算最优组合（独立于协调器自报）
        round_quotes: Dict[str, List[Dict[str, Any]]] = {}
        for q in qmap.values():
            if q.get("round_id") == rid and q.get("order_id") in (None, oid):
                if q.get("available", 0) >= 1 and q.get("min_qty", 1) <= 1:
                    round_quotes.setdefault(q["color"], []).append(q)
        colors = o.get("colors", [])
        recomputed = None
        if all(c in round_quotes for c in colors):
            import itertools
            cands = []
            for combo in itertools.product(*[round_quotes[c] for c in colors]):
                lines = [{"color": q["color"], "ws_id": q["ws_id"], "name": q["name"],
                          "price": int(q["price"]), "quote_id": q["quote_id"]} for q in combo]
                cands.append((sum(x["price"] for x in lines),
                              tuple(x["name"] for x in lines), lines))
            cands.sort(key=lambda x: (x[0], x[1]))
            recomputed = cands[0] if cands else None
        locked_sig = sorted((l["color"], l["ws_id"], int(l["price"])) for l in lq["lines"])
        if recomputed is None:
            opt_ok = False
            opt_detail = f"轮次 {rid} 报价不足以重算（{ {c: len(round_quotes.get(c, [])) for c in colors} }）"
        else:
            best_sig = sorted((x["color"], x["ws_id"], x["price"]) for x in recomputed[2])
            opt_ok = best_sig == locked_sig
            opt_detail = (f"重算最优 total={recomputed[0]} key={recomputed[1]}；"
                          f"锁定组合 total={lq['total']} sig={locked_sig}")
        checks.append(chk(f"V08-selection-optimal:{oid}:{rid}", opt_ok, opt_detail))

    # ---------- V09 旧报价回复重放被拒（其他消息类型的重放由各自服务的
    #            幂等检查覆盖，例如剧本7 的银行回执重放由 V18/V19 与 S7-15 验证） ----------
    injects = [r for r in a.messages if r.get("event") == "replay_inject"
               and r.get("type") == "quote_reply"]
    rejected_replays = [e for e in a.coord_events
                        if e.get("kind") == "reply_rejected" and e.get("replay")]
    if injects:
        checks.append(chk("V09-replay-old-reply-rejected",
                          len(rejected_replays) >= len(injects),
                          f"注入旧报价重放 {len(injects)} 次；协调器记录 replay 拒绝 "
                          f"{len(rejected_replays)} 条"))
    else:
        checks.append(chk("V09-replay-old-reply-rejected", True,
                           "本剧本未注入旧报价回复重放（跳过；非报价类重放另由对应幂等不变量覆盖）"))

    # ---------- V10 故障恢复未承诺 → 双片全释放 ----------
    for oid, o in orders.items():
        if o.get("status") != OrderStatus.ABORTED_NO_PROMISE:
            continue
        concl = o.get("conclusion") or {}
        rels = concl.get("released_holds", [])
        states = []
        ok = bool(rels) and not o.get("promise")
        for hid in rels:
            _, h = _find_hold(a, hid)
            st = h.get("status") if h else "missing"
            states.append(f"{hid}={st}")
            if st not in ("released", "expired"):
                ok = False
        checks.append(chk(f"V10-abort-releases-both:{oid}", ok,
                          f"恢复时无 promise；释放记录 {states}"))

    # ---------- V11 链路可达时报价请求必有回复（工坊不停定价） ----------
    req_ids = {r["id"]: r for r in a.messages
               if r.get("event") == "send" and r.get("type") == "quote_request"}
    delivered_req = {r.get("env_id") for r in a.messages
                     if r.get("event") == "deliver" and r.get("type") == "quote_request"}
    reply_corrs = {r.get("corr") for r in a.messages
                   if r.get("event") == "send" and r.get("type") == "quote_reply"}
    unanswered = [rid for rid in delivered_req if rid not in reply_corrs]
    blocked = [r for r in a.messages if r.get("event") == "blocked"
               and r.get("type") == "quote_request"]
    checks.append(chk("V11-workshops-always-quote-when-reachable", not unanswered,
                      f"已投递报价请求 {len(delivered_req)} 条，全部收到回复；"
                      f"链路阻断丢弃报价请求 {len(blocked)} 条（恢复后重发）；"
                      f"未回复 {unanswered}"))

    # ---------- V12 寄出端持久化 ----------
    completed_lines = sum(len((o.get("promise") or {}).get("lines", []))
                          for o in orders.values()
                          if o.get("status") == OrderStatus.COMPLETED)
    sent_rows = [r for r in a.mail_rows if r["status"] == "sent"]
    checks.append(chk("V12-mailing-sqlite-persistent",
                      len(a.mail_rows) >= completed_lines and len(sent_rows) >= completed_lines,
                      f"mail.db 包裹 {len(a.mail_rows)}，已寄出 {len(sent_rows)}，"
                      f"完成单需确认色片 {completed_lines}"))

    # ---------- V13 总线审计完整 ----------
    send_count = sum(1 for r in a.messages if r.get("event") == "send")
    error_recs = [r for r in a.messages if r.get("event") == "handler_error"]
    checks.append(chk("V13-message-audit-no-handler-errors",
                      send_count > 0 and not error_recs,
                      f"审计消息 {len(a.messages)} 条（send {send_count}）；"
                      f"处理器错误 {len(error_recs)}"))

    # ---------- V14 釉料批次台账完整性（仅有召回台账的运行执行） ----------
    rs = a.recall_state or {}
    batches = rs.get("batches", {})
    bindings = rs.get("bindings", {})
    recalls = rs.get("recalls", {})
    if batches or bindings or recalls:
        from .recall import affected_closure, ref_key as _ref_key
        graph_bad: List[str] = []
        for key, b in batches.items():
            if b.get("key") != key:
                graph_bad.append(f"{key}:key-mismatch")
            for src in b.get("sources", []):
                sk = _ref_key(src) if isinstance(src, dict) else str(src)
                if sk not in batches:
                    graph_bad.append(f"{key}->missing-source {sk}")
        checks.append(chk("V14-recall-batch-graph-integrity", not graph_bad,
                           f"登记批次 {len(batches)}、绑定 {len(bindings)}、召回 {len(recalls)}；"
                           f"来源缺失/键不一致 {graph_bad[:3]}"))
        # 绑定引用的批次必须存在；工坊色卡片上的镜像必须与台账绑定一致
        bind_bad: List[str] = []
        for pkey, bd in bindings.items():
            if bd.get("batch_key") not in batches:
                bind_bad.append(f"{pkey}->{bd.get('batch_key')}")
            ws_state = a.workshops.get(f"ws_{bd.get('ws_id')}", {})
            mirrored = None
            for card in ws_state.get("color_cards", {}).values():
                for p in card.get("pieces", []):
                    if p.get("piece_id") == bd.get("piece_id"):
                        mirrored = (p.get("glaze_batch") or {}).get("key")
            if mirrored != bd.get("batch_key"):
                bind_bad.append(f"{pkey} mirror={mirrored} ledger={bd.get('batch_key')}")
        checks.append(chk("V14-recall-piece-binding-mirror", not bind_bad,
                          f"片绑定 {len(bindings)} 条；台账与工坊色卡镜像不一致 {bind_bad[:3]}"))
        # 召回编号：目标批次存在；同一编号不得出现冲突目标（状态快照每号一条）
        rec_bad = [rid for rid, r in recalls.items() if r.get("target_key") not in batches]
        checks.append(chk("V14-recall-id-targets-registered", not rec_bad,
                          f"召回单 {list(recalls)}；目标未登记 {rec_bad}"))

        # ---------- V16 召回处置以寄出端落盘为准 + 闸门持久化 ----------
        db = a.dir / "mailing" / "mail.db"
        scope_rows: List[Dict[str, Any]] = []
        if db.exists():
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                scope_rows = [dict(r) for r in conn.execute(
                    "SELECT recall_id, batch_key FROM recall_scopes")]
            except sqlite3.Error:
                scope_rows = []
            finally:
                conn.close()
        for rid, r in recalls.items():
            if r.get("status") != "effective":
                continue
            closure = affected_closure(batches, r["target_key"])
            affected_rows = [p for p in a.mail_rows if p.get("glaze_batch_key") in closure]
            sent_hit = [p for p in affected_rows if p.get("status") == "sent"]
            open_hit = [p for p in affected_rows if p.get("status") != "sent"]
            auth_bad: List[str] = []
            # 已落盘 sent 的命中片：分类为需通知客户，且不应带拦截标记
            for p in sent_hit:
                if p.get("recall_hold"):
                    auth_bad.append(f"{p['parcel_id']}:sent-but-hold={p.get('recall_hold')}")
            # 未寄出的命中片：必须已被召回闸门/同步标记拦截，且状态确实不是 sent
            for p in open_hit:
                if p.get("recall_hold") != rid:
                    auth_bad.append(f"{p['parcel_id']}:open-hit-no-hold({p.get('recall_hold')})")
            # 寄出端 SQLite 必须持久化该召回的范围键（独立进程重启后仍在）
            persisted_keys = {s["batch_key"] for s in scope_rows if s["recall_id"] == rid}
            missing_scope = sorted(closure - persisted_keys)
            ok = not auth_bad and not missing_scope
            checks.append(chk(
                f"V16-recall-disposition-authority:{rid}", ok,
                f"范围 {len(closure)} 批；命中包裹 {len(affected_rows)}"
                f"（已寄出 {len(sent_hit)} 需通知 / 未寄出 {len(open_hit)} 已拦截）；"
                f"分类/标记异常 {auth_bad[:3]}；寄出端缺持久化范围键 {missing_scope[:3]}"))
            # 被拦截订单不得显示完成，且承诺总价/锁定价保持
            for p in open_hit:
                o = orders.get(p.get("order_id"), {})
                if o.get("status") == OrderStatus.COMPLETED:
                    checks.append(chk(
                        f"V16-intercepted-order-not-completed:{p['order_id']}", False,
                        f"订单 {p['order_id']} 含被拦截命中片 {p['parcel_id']} 却为 COMPLETED"))

    # ---------- V17–V20 工坊货款结算 + 独立银行台账（仅有结算台账的运行执行） ----------
    ss = a.settlement_state or {}
    sv_revenue = ss.get("revenue", {}) or {}
    sv_refunds = ss.get("refunds", {}) or {}
    sv_payments = ss.get("payments", {}) or {}
    sv_links = ss.get("offset_links", []) or []
    if sv_revenue or sv_refunds or sv_payments:
        mail_by_pid = {r["parcel_id"]: r for r in a.mail_rows if r.get("parcel_id")}
        sent_by_pid = {pid: r for pid, r in mail_by_pid.items() if r.get("status") == "sent"}

        # ---------- V17 收入权威：只认 mail.db sent、每包裹一次、金额=原锁定价 ----------
        v17_bad: List[str] = []
        for pid, ln in sv_revenue.items():
            m = sent_by_pid.get(pid)
            if m is None:
                v17_bad.append(f"{pid}: 结算有收入但 mail.db 非 sent/不存在")
                continue
            if int(ln.get("amount", -1)) != int(m.get("locked_price", -2)):
                v17_bad.append(f"{pid}: 结算收入 {ln.get('amount')} != 邮寄锁价 "
                               f"{m.get('locked_price')}（原收入不可改写）")
            if ln.get("ws_id") != m.get("ws_id"):
                v17_bad.append(f"{pid}: 工坊归属不一致 "
                               f"{ln.get('ws_id')} vs {m.get('ws_id')}")
        # 所有已确认寄出的包裹都必须恰好有一笔收入（ingest 全量幂等入账）
        missing_rev = sorted(set(sent_by_pid) - set(sv_revenue))
        duplicate_rev = len(sv_revenue) != len(set(sv_revenue))
        checks.append(chk(
            "V17-settlement-revenue-from-sent-parcels-once-at-locked-price",
            not v17_bad and not missing_rev and not duplicate_rev,
            f"结算收入 {len(sv_revenue)} 笔，mail.db sent 包裹 {len(sent_by_pid)} 个；"
            f"违规 {v17_bad[:3]}；未入账 sent 包裹 {missing_rev[:3]}"))

        # ---------- V18 台账守恒：逐包裹资金身份、抵扣链接、退款上限、预留/到账重算 ----------
        v18_bad: List[str] = []
        link_by_refund: Dict[str, int] = {}
        link_by_parcel: Dict[str, int] = {}
        for lk in sv_links:
            amt = int(lk.get("amount", 0))
            link_by_refund[lk["refund_id"]] = link_by_refund.get(lk["refund_id"], 0) + amt
            link_by_parcel[lk["parcel_id"]] = link_by_parcel.get(lk["parcel_id"], 0) + amt
            if lk["refund_id"] not in sv_refunds or lk["parcel_id"] not in sv_revenue:
                v18_bad.append(f"链接 {lk.get('link_id')} 引用不存在的退款/包裹")
        for rid, r in sv_refunds.items():
            amt = int(r["amount"]); rec = int(r.get("recovered", 0))
            if rec > amt or rec != link_by_refund.get(rid, 0):
                v18_bad.append(f"退款 {rid}: recovered={rec} 与链接合计 "
                               f"{link_by_refund.get(rid, 0)} 不一致")
            # 同一原包裹累计退款不得超过其收入
            parcel_refund_sum = sum(int(x["amount"]) for x in sv_refunds.values()
                                   if x.get("parcel_id") == r["parcel_id"])
            rev_amt = int(sv_revenue[r["parcel_id"]]["amount"]) \
                if r.get("parcel_id") in sv_revenue else -1
            if parcel_refund_sum > rev_amt:
                v18_bad.append(f"退款 {rid}: 包裹 {r['parcel_id']} 累计退款 "
                               f"{parcel_refund_sum} > 收入 {rev_amt}")
        for pid, ln in sv_revenue.items():
            amount = int(ln["amount"]); off = int(ln.get("offset", 0))
            resv = int(ln.get("reserved", 0)); arr = int(ln.get("arrived", 0))
            if off < 0 or resv < 0 or arr < 0 or off + resv + arr > amount:
                v18_bad.append(f"收入 {pid}: 资金分项越界 "
                               f"amount={amount} offset={off} reserved={resv} arrived={arr}")
            if off != link_by_parcel.get(pid, 0):
                v18_bad.append(f"收入 {pid}: offset={off} 与抵扣链接合计 "
                               f"{link_by_parcel.get(pid, 0)} 不一致")
            recomputed_reserved = sum(
                int(a["amount"]) for p in sv_payments.values()
                if p.get("status") == "in_flight"
                for a in p.get("allocations", []) if a.get("parcel_id") == pid)
            if resv != recomputed_reserved:
                v18_bad.append(f"收入 {pid}: reserved={resv} 与在途付款分配合计 "
                               f"{recomputed_reserved} 不一致")
            recomputed_arrived = sum(
                int(a.get("arrived", 0)) for p in sv_payments.values()
                if p.get("status") == "settled"
                for a in p.get("arrivals", []) if a.get("parcel_id") == pid)
            if arr != recomputed_arrived:
                v18_bad.append(f"收入 {pid}: arrived={arr} 与已结清付款到账拆分合计 "
                               f"{recomputed_arrived} 不一致")
        for pid, p in sv_payments.items():
            alloc_sum = sum(int(a["amount"]) for a in p.get("allocations", []))
            if alloc_sum != int(p["arranged_amount"]):
                v18_bad.append(f"付款 {pid}: 分配合计 {alloc_sum} != 安排 "
                               f"{p['arranged_amount']}")
            for al in p.get("allocations", []):
                if al.get("parcel_id") not in sv_revenue:
                    v18_bad.append(f"付款 {pid}: 分配引用未知包裹 {al.get('parcel_id')}")
            if p.get("status") == "settled":
                paid = int(p.get("bank_paid_amount") or 0)
                arr_sum = sum(int(a.get("arrived", 0)) for a in p.get("arrivals", []))
                if arr_sum != paid:
                    v18_bad.append(f"付款 {pid}: 到账拆分合计 {arr_sum} != 银行出款 {paid}")
                # 按原分配顺序独立重算 FIFO 到账拆分
                remaining = paid
                expect = []
                for al in p.get("allocations", []):
                    got = min(int(al["amount"]), remaining)
                    remaining -= got
                    expect.append({"parcel_id": al["parcel_id"], "arrived": got})
                actual = [{"parcel_id": ar.get("parcel_id"),
                           "arrived": int(ar.get("arrived", 0))}
                          for ar in p.get("arrivals", [])]
                if actual != expect:
                    v18_bad.append(f"付款 {pid}: 到账拆分不符合原分配顺序 FIFO："
                                   f"实际 {actual} 期望 {expect}")
        checks.append(chk("V18-settlement-ledger-conservation-and-fifo",
                          not v18_bad,
                          f"收入 {len(sv_revenue)} / 退款 {len(sv_refunds)} / "
                          f"付款 {len(sv_payments)} / 抵扣链接 {len(sv_links)}；"
                          f"账目异常 {v18_bad[:3]}"))

        # ---------- V19 独立银行持久账：编号一一对应、唯一结果、资金守恒 ----------
        bank_by_pid = {r["payment_id"]: r for r in a.bank_rows}
        v19_bad: List[str] = []
        for pid, p in sv_payments.items():
            b = bank_by_pid.get(pid)
            if b is None:
                v19_bad.append(f"付款 {pid}: 银行 bank.db 无记账")
                continue
            if int(b["arranged_amount"]) != int(p["arranged_amount"]):
                v19_bad.append(f"付款 {pid}: 银行安排额 {b['arranged_amount']} "
                               f"!= 结算固定 {p['arranged_amount']}")
            if p.get("status") == "settled" and int(b["paid_amount"]) != \
                    int(p.get("bank_paid_amount") or -1):
                v19_bad.append(f"付款 {pid}: 银行出款 {b['paid_amount']} 与结算 "
                               f"落账 {p.get('bank_paid_amount')} 不一致")
            # 银行出款必须是 min(安排, 当时余额)；最终额不超过安排
            if int(b["paid_amount"]) > int(b["arranged_amount"]):
                v19_bad.append(f"付款 {pid}: 银行出款超过安排额")
        # 银行账户守恒：注资事件合计 - 付款表出款合计 == 当前余额
        funded = 0
        for e in a.bank_events:
            if e.get("kind") == "account_funded":
                try:
                    funded += int(json.loads(e.get("detail") or "{}").get("amount", 0))
                except json.JSONDecodeError:
                    pass
        paid_sum = sum(int(r["paid_amount"]) for r in a.bank_rows)
        balance = int(a.bank_account["balance"]) if a.bank_account else None
        if balance is None or funded - paid_sum != balance:
            v19_bad.append(f"银行资金不守恒：注资 {funded} - 出款 {paid_sum} "
                           f"= {funded - paid_sum}，账户余额 {balance}")
        # 每个付款编号在银行只有一行（PRIMARY KEY 保证），结算付款集合与银行一致
        if set(bank_by_pid) != set(sv_payments):
            v19_bad.append(f"银行付款编号集合 {sorted(bank_by_pid)} 与结算 "
                           f"{sorted(sv_payments)} 不一致")
        checks.append(chk("V19-bank-sqlite-persistent-idempotent-conservation",
                          not v19_bad,
                          f"bank.db 付款 {len(a.bank_rows)} 笔、注资合计 {funded}、"
                          f"出款合计 {paid_sum}、余额 {balance}；异常 {v19_bad[:3]}"))

        # ---------- V20 受理顺序单调、编号纪律、冲突/幂等有审计 ----------
        seqs: List[int] = []
        for ln in sv_revenue.values():
            seqs.append(int(ln["accepted_seq"]))
        for r in sv_refunds.values():
            seqs.append(int(r["accepted_seq"]))
        for p in sv_payments.values():
            seqs.append(int(p["accepted_seq"]))
        # 收入/退款/付款共用全局受理计数器：每个受理项序号唯一
        seq_unique = len(seqs) == len(set(seqs))
        ev_kinds = [e.get("kind") for e in a.settlement_events]
        has_accept_audit = all(
            any(e.get("kind") == "payment_accepted" and e.get("payment_id") == pid
                for e in a.settlement_events) for pid in sv_payments)
        has_refund_audit = all(
            any(e.get("kind") == "refund_registered" and e.get("refund_id") == rid
                for e in a.settlement_events) for rid in sv_refunds)
        checks.append(chk(
            "V20-settlement-acceptance-order-and-audit",
            seq_unique and has_accept_audit and has_refund_audit
            and "handler_error" not in [r.get("event") for r in a.messages],
            f"受理序号 {sorted(seqs)} 全局唯一；付款受理审计 {ev_kinds.count('payment_accepted')} 条、"
            f"退款登记审计 {ev_kinds.count('refund_registered')} 条、"
            f"抵扣配对审计 {ev_kinds.count('refund_offset')} 条、"
            f"银行结果审计 {ev_kinds.count('payment_settled')} 条"))

    # ---------- V21–V23 共用窑炉烧制调度（仅有烧制台账且登记了窑 / 工单时执行） ----------
    fs = a.firing_state or {}
    f_kilns = fs.get("kilns", {}) or {}
    f_recipes = fs.get("recipes", {}) or {}
    f_orders = fs.get("orders", {}) or {}
    f_loads = fs.get("loads", {}) or {}
    f_shutdowns = fs.get("shutdowns", {}) or {}
    if f_kilns and f_orders:
        horizon = int(fs.get("horizon", 16))

        # ---------- V21 当前有效炉次的物理合法性与互斥 ----------
        v21_bad: List[str] = []
        active = [ld for ld in f_loads.values()
                  if ld.get("status") in ("issued", "opened")]
        # 工单至多属于一个当前有效炉次
        oid_to_load: Dict[str, str] = {}
        per_kiln_intervals: Dict[str, List[tuple]] = {}
        for ld in active:
            iid = ld["instruction_id"]
            kid = ld["kiln_id"]
            if kid not in f_kilns:
                v21_bad.append(f"{iid}: 引用未登记窑 {kid}")
                continue
            rid = ld["recipe_id"]
            if rid not in f_recipes:
                v21_bad.append(f"{iid}: 引用未登记配方 {rid}")
                continue
            dur = int(f_recipes[rid]["duration"])
            if int(ld["duration"]) != dur:
                v21_bad.append(f"{iid}: 炉次时长 {ld['duration']} 与配方时长 {dur} 不一致")
            if rid not in f_kilns[kid].get("recipes", []):
                v21_bad.append(f"{iid}: 窑 {kid} 不可烧配方 {rid}")
            members = ld.get("order_ids", [])
            q_sum = 0
            e_max = 0
            d_min = horizon
            for oid in members:
                o = f_orders.get(oid)
                if o is None:
                    v21_bad.append(f"{iid}: 引用不存在工单 {oid}")
                    continue
                if o.get("recipe_id") != rid:
                    v21_bad.append(f"{iid}: 工单 {oid} 配方 {o.get('recipe_id')} 与炉次 {rid} 不同")
                q_sum += int(o["qty"])
                e_max = max(e_max, int(o["earliest"]))
                d_min = min(d_min, int(o["deadline"]))
                if oid in oid_to_load:
                    v21_bad.append(f"工单 {oid} 同时属于 {oid_to_load[oid]} 与 {iid}")
                oid_to_load[oid] = iid
            if q_sum > int(f_kilns[kid]["capacity"]):
                v21_bad.append(f"{iid}: 合计 {q_sum} 片超过窑 {kid} 容量 "
                               f"{f_kilns[kid]['capacity']}")
            if ld.get("status") == "opened":
                s = int(ld.get("actual_start_tick", ld["start_tick"]))
                e = int(ld.get("actual_end_tick", s + dur))
                if e != s + dur:
                    v21_bad.append(f"{iid}: 实际结束 {e} 不等于实际开始 {s}+时长 {dur}")
                opr = ld.get("open_result") or {}
                if opr.get("opened_tick") != s:
                    v21_bad.append(f"{iid}: open_result.opened_tick 与实际开烧时刻不一致")
            else:
                s = int(ld["start_tick"])
                e = int(ld["end_tick"])
                if e != s + dur:
                    v21_bad.append(f"{iid}: 计划结束 {e} != 开始 {s}+时长 {dur}")
            if s < e_max or e > d_min:
                v21_bad.append(f"{iid}: 时间窗 [{s},{e}) 不满足工单最早 {e_max}/最迟 {d_min}")
            if s < 0 or e > horizon:
                v21_bad.append(f"{iid}: 区间 [{s},{e}) 超出生产时段 [0,{horizon}]")
            # 与停窑区间半开重叠
            for sd in f_shutdowns.values():
                if sd["kiln_id"] == kid and max(s, int(sd["start"])) < min(e, int(sd["end"])):
                    v21_bad.append(f"{iid}: 与停窑 {sd['shutdown_id']} "
                                   f"[{sd['start']},{sd['end']}) 重叠")
            per_kiln_intervals.setdefault(kid, []).append((s, e, iid))
        # 同窑炉次两两不重叠（半开）
        for kid, ivs in per_kiln_intervals.items():
            ivs.sort()
            for x in range(len(ivs)):
                for y in range(x + 1, len(ivs)):
                    s0, e0, i0 = ivs[x]
                    s1, e1, i1 = ivs[y]
                    if max(s0, s1) < min(e0, e1):
                        v21_bad.append(f"窑 {kid} 炉次 {i0}[{s0},{e0}) 与 {i1}[{s1},{e1}) 重叠")
        checks.append(chk(
            "V21-firing-current-loads-legal-nonoverlapping",
            not v21_bad,
            f"当前有效炉次 {len(active)} 个（issued/opened）；容量 / 配方 / 工单窗 / "
            f"停窑与同窑互斥全部核对；违规 {v21_bad[:4]}"))

        # ---------- V22 最后一版排程可用快照输入独立复算，三级最优一致 ----------
        plan = fs.get("current_plan") or {}
        ri = plan.get("recompute_input")
        v22_ok = False
        v22_detail = "无 current_plan.recompute_input"
        if ri:
            try:
                rec = optimize_schedule(**ri)
                seq_stored = plan.get("lex_sequence")
                v22_ok = (rec["pieces"] == plan.get("objective", {}).get("pieces")
                          and rec["completion_sum"] == plan.get("objective", {}).get("completion_sum")
                          and rec["lex_sequence"] == seq_stored
                          and set(rec.get("load_keys", [l["load_key"] for l in rec["loads"]]))
                          == set(plan.get("load_keys", [])))
                v22_detail = (f"复算最优 pieces={rec['pieces']} comp={rec['completion_sum']} "
                               f"与 rev{plan.get('rev')} 快照一致；序列 "
                               f"{rec['lex_sequence']}")
            except Exception as exc:  # 复算异常即不变量失败
                v22_detail = f"复算异常 {type(exc).__name__}: {exc}"
        # 指令对账：plan 列出的指令都存在且键属于 plan
        reconcile_bad = []
        for iid in plan.get("instruction_ids", []):
            ld = f_loads.get(iid)
            if ld is None or ld.get("load_key") not in plan.get("load_keys", []):
                reconcile_bad.append(iid)
        checks.append(chk(
            "V22-firing-plan-recomputed-optimal-and-instructions-reconciled",
            v22_ok and not reconcile_bad,
            v22_detail + (f"；指令对账异常 {reconcile_bad[:4]}" if reconcile_bad else
                          "；plan 指令身份对账一致（未变复用 / 改排作废）")))

        # ---------- V23 确认 / 入库守恒：合格片数 = 工坊色卡中按工单溯源片数 ----------
        v23_bad: List[str] = []
        confs = fs.get("confirmations", {}) or {}
        receipts = fs.get("inventory_receipts", {}) or {}
        ws_state_cache: Dict[str, Dict[str, Any]] = {}

        def ws_state(ws_id: str) -> Dict[str, Any]:
            if ws_id not in ws_state_cache:
                ws_state_cache[ws_id] = read_json(
                    a.dir / f"ws_{ws_id}" / "workshop_state.json", default={}) or {}
            return ws_state_cache[ws_id]

        total_confirmed_qualified = 0
        total_traced_pieces = 0
        for lid, cf in confs.items():
            ld = f_loads.get(lid)
            if ld is None:
                v23_bad.append(f"确认 {cf.get('confirm_id')} 引用不存在炉次 {lid}")
                continue
            results = cf.get("results", {})
            if set(results.keys()) != set(ld.get("order_ids", [])):
                v23_bad.append(f"炉次 {lid} 确认结果未覆盖全部工单")
            for oid, q in results.items():
                o = f_orders.get(oid, {})
                if not isinstance(q, int) or isinstance(q, bool) or q < 0 \
                        or q > int(o.get("qty", -1)):
                    v23_bad.append(f"工单 {oid} 合格数 {q} 越界")
                total_confirmed_qualified += int(q)
                rcpt = receipts.get(oid)
                if rcpt is None:
                    v23_bad.append(f"工单 {oid} 缺入库回执")
                    continue
                if int(rcpt.get("qualified", -1)) != int(q):
                    v23_bad.append(f"工单 {oid} 回执合格数 {rcpt.get('qualified')} != 确认 {q}")
                ws = ws_state(rcpt["ws_id"])
                card = (ws.get("color_cards", {}) or {}).get(rcpt["color"], {})
                tagged = [p for p in card.get("pieces", [])
                          if p.get("work_order_id") == oid]
                tagged_ids = [p["piece_id"] for p in tagged]
                total_traced_pieces += len(tagged)
                if len(tagged) != int(q):
                    v23_bad.append(
                        f"工单 {oid} 确认合格 {q}，工坊 {rcpt['ws_id']} 色卡溯源片 "
                        f"{len(tagged)}（{tagged_ids}）")
                if set(tagged_ids) != set(rcpt.get("piece_ids", [])):
                    v23_bad.append(f"工单 {oid} 色卡片号与入库回执不一致")
                if any(p.get("status") not in
                       ("available", "held", "sold_local", "dispatched") for p in tagged):
                    v23_bad.append(f"工单 {oid} 溯源片出现非法状态")
                if f_orders.get(oid, {}).get("state") != "confirmed":
                    v23_bad.append(f"工单 {oid} 状态未迁移为 confirmed")
        # 片号全局在各自工坊色卡内唯一（重复入库会产生重复片号）
        for ws_id, ws in ws_state_cache.items():
            all_ids = [p.get("piece_id") for card in (ws.get("color_cards") or {}).values()
                       for p in card.get("pieces", [])]
            if len(all_ids) != len(set(all_ids)):
                v23_bad.append(f"工坊 {ws_id} 色卡存在重复 piece_id（疑似重复入库）")
        open_events = [e for e in a.firing_events if e.get("kind") == "firing_opened"]
        confirm_events = [e for e in a.firing_events if e.get("kind") == "load_confirmed"]
        if len(open_events) != len([ld for ld in active if ld.get("status") == "opened"]):
            v23_bad.append("firing_opened 审计条数与已开炉指令数不一致（重复开炉？）")
        if len(confirm_events) != len(confs):
            v23_bad.append("load_confirmed 审计条数与确认单数不一致（重复确认落账？）")
        checks.append(chk(
            "V23-firing-confirmation-inventory-conservation-idempotent",
            not v23_bad and total_confirmed_qualified == total_traced_pieces,
            f"确认合格合计 {total_confirmed_qualified} 片 = 各工坊色卡按工单溯源 "
            f"{total_traced_pieces} 片；确认单 {len(confs)} 份、开炉审计 "
            f"{len(open_events)} 条；违规 {v23_bad[:4]}"))
    return checks


def summarize(checks: List[Check]) -> Dict[str, Any]:
    passed = [c for c in checks if c.ok]
    failed = [c for c in checks if not c.ok]
    return {"total": len(checks), "passed": len(passed), "failed": len(failed),
            "failed_ids": [c.check_id for c in failed]}
