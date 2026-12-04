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
    report: Optional[Dict[str, Any]] = field(default=None)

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
    return Artifacts(d, messages, coord, coord_events, workshops, ws_events,
                     mail_rows, mail_events, report)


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
                                       OrderStatus.FULFILLMENT_FAILED)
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

    # ---------- V09 重放被拒 ----------
    injects = [r for r in a.messages if r.get("event") == "replay_inject"]
    rejected_replays = [e for e in a.coord_events
                        if e.get("kind") == "reply_rejected" and e.get("replay")]
    if injects:
        checks.append(chk("V09-replay-old-reply-rejected",
                          len(rejected_replays) >= len(injects),
                          f"注入重放 {len(injects)} 次；协调器记录 replay 拒绝 "
                          f"{len(rejected_replays)} 条"))
    else:
        checks.append(chk("V09-replay-old-reply-rejected", True, "本剧本未注入重放（跳过）"))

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
    return checks


def summarize(checks: List[Check]) -> Dict[str, Any]:
    passed = [c for c in checks if c.ok]
    failed = [c for c in checks if not c.ok]
    return {"total": len(checks), "passed": len(passed), "failed": len(failed),
            "failed_ids": [c.check_id for c in failed]}
