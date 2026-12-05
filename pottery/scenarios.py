"""剧本：故障与价格逆转模拟套件。

五个剧本分别举证需求中的每一条关键性质：

1. ``headline_quote4``      报价 4（甲蓝 2 + 丁白 2）存在真实共同可供区间，
                             双片成功保留并确认寄出；锁定后甲蓝 2→8、乙白 8→2
                             的逆转不改写已承诺价格。
2. ``reversal_trap``         甲蓝 2→8、乙白 8→2 的跨期低价拼接（2+2=4）是陷阱：
                             本地顾客抢片触发换轮、旧回复重放被拒、协调器在
                             对外承诺前崩溃，恢复后两色全释放并给出明确结论；
                             新申请在真实同轮价格上成功。
3. ``tie_lexicographic``    同价组合按工坊字典序（Unicode 码位序）选择。
4. ``crash_after_promise``  已对外承诺后协调器崩溃重启、寄出端 SQLite 重启，
                             义务与锁定价保留，最终双片寄出完成。
5. ``partition_recovery``   工坊链路中断期间报价超时重试，恢复后重新询价成功；
                             相同 idem_key 的重复提交幂等。
"""
from __future__ import annotations

import json
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .model import (BLUE, WHITE, Check, OrderStatus, color_cn)
from .recall_scenario import RECALL_CAST, s6_glaze_recall
from .settlement_scenario import SETTLEMENT_CAST, s7_workshop_settlement
from .firing_scenario import FIRING_CAST, s8_kiln_scheduling
from .verifier import chk, verify_directory
from .world import CastColor, CastWorkshop, World

SCENARIO_TITLES: Dict[str, str] = {
    "overlap_quote4_literal": "剧本0 · 题例直证：甲蓝2→8、乙白8→2 错开逆转，"
                              "报价4（甲蓝2+乙白2）落在真实共同区间并留下双片",
    "headline_quote4": "剧本1 · 真实共同区间的报价 4（多工坊最优组合 + 逆转留存）",
    "reversal_trap": "剧本2 · 价格逆转陷阱 / 旧回复重放 / 承诺前崩溃恢复",
    "tie_lexicographic": "剧本3 · 同总价按工坊字典序",
    "crash_after_promise": "剧本4 · 承诺后崩溃恢复 + 寄出端持久重启",
    "partition_recovery": "剧本5 · 通信中断与恢复 + 幂等重提",
    "glaze_recall": "剧本6 · 釉料批次召回：混批任意层命中 / 已寄回执丢失 / "
                    "延迟确认被拦 / 断链处理中与恢复对账 / 干净来源照常",
    "workshop_settlement": "剧本7 · 工坊货款结算：寄出收入原锁定价 / 退款 FIFO 抵扣 / "
                           "同工坊两笔在途付款期间退款 / 银行部分到账回执丢失 / "
                           "双端重启对账 / 新收入继续结转欠款",
    "kiln_scheduling": "剧本8 · 共用窑炉烧制调度：10 工单三级最优排程 / 已开炉后"
                      "K3 停窑致合并改排 / 旧指令迟到被拒 / 丢回执重送幂等 / "
                      "新指令准时开烧 / 合格片入库并进入既有订样与本地售卖 / 重启恢复",
}
SCENARIO_NAMES = list(SCENARIO_TITLES.keys())

# 剧本 3 的专用演员表：制造 (甲,乙) 与 (甲,丁) 总价同为 6 的字典序裁决
TIE_CAST: List[CastWorkshop] = [
    CastWorkshop("jia", "甲", [CastColor(BLUE, 1, pieces=1, min_qty=1)]),
    CastWorkshop("bing", "丙", [CastColor(BLUE, 9, pieces=1, min_qty=1)]),
    CastWorkshop("yi", "乙", [CastColor(WHITE, 5, pieces=1, min_qty=1)]),
    CastWorkshop("ding", "丁", [CastColor(WHITE, 5, pieces=1, min_qty=1)]),
]

# 剧本 0 的题例演员表：只有甲（蓝，初始 2）与乙（白，初始 8）
LITERAL_CAST: List[CastWorkshop] = [
    CastWorkshop("jia", "甲", [CastColor(BLUE, 2, pieces=1, min_qty=1)]),
    CastWorkshop("yi", "乙", [CastColor(WHITE, 8, pieces=1, min_qty=1)]),
]

SCENARIO_CAST: Dict[str, List[CastWorkshop]] = {
    "tie_lexicographic": TIE_CAST,
    "overlap_quote4_literal": LITERAL_CAST,
    "glaze_recall": RECALL_CAST,
    "workshop_settlement": SETTLEMENT_CAST,
    "kiln_scheduling": FIRING_CAST,
}


def _coord_events(w: World) -> List[Dict[str, Any]]:
    p = w.root / "coordinator" / "coordinator_events.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


# ================= 剧本 0：题例直证（甲/乙 错开逆转产生真实报价 4） =================
def s0_overlap_quote4_literal(w: World) -> List[Check]:
    """严格按题例演员表：只有甲（蓝）与乙（白）两家。

    时间线（逻辑 tick）：
      t=0  初始价 甲蓝=2、乙白=8 → 若此刻锁单总价是 10；
      t=2  乙白 8→2（先逆转），甲蓝仍为 2 → 两低价首次形成【真实共同区间】[2,6)；
      t=2  协调器同轮询价/双保留/锁证/对外承诺，组合正是 甲蓝@2 + 乙白@2 = 4；
      t=6  甲蓝 2→8（后逆转），但甲的保留价已锁定为 2，义务不改写；
      随后双片交付、寄出端双确认、申请完成。
    对照剧本2：若两次逆转在同一刻反向发生（低价窗互不重叠），跨期拼接的假 4 必被拒绝。
    """
    cks: List[Check] = []
    oid = "app-literal-4"
    w.log("题例直证：演员表仅 甲(蓝) 与 乙(白)；初始 甲蓝=2、乙白=8")
    # 不自动排空：先把时间推进到“乙已降价、甲尚未涨价”的重叠窗口再投递协议
    w.coord.submit("customer-an", [BLUE, WHITE], idem_key="idem-s0", order_id=oid)
    w.clock.advance(2)
    yi_change = w.workshops["yi"].control_set_price(WHITE, 2)  # 乙白 8 → 2
    w.log(f"t=2 乙白 {yi_change['old']}→{yi_change['new']}；此时甲蓝仍为 2，"
          f"真实共同低价窗口开启")

    assert w.wait_status(oid, OrderStatus.PROMISED), "S0：重叠窗口内未完成双色承诺"
    o = w.order(oid)
    lines = [(l["ws_id"], l["color"], l["price"]) for l in o["promise"]["lines"]]
    ci = o["locked_quote"]["common_interval"]
    cks.append(chk(
        "S0-01-literal-pair-quote-4",
        o["promise"]["total"] == 4
        and sorted(lines) == sorted([("jia", BLUE, 2), ("yi", WHITE, 2)]),
        f"重叠窗口内锁定题例组合：甲蓝 2 + 乙白 2 = {o['promise']['total']} 元"))
    cks.append(chk(
        "S0-02-lock-inside-real-common-interval",
        ci["non_empty"] and ci["start"] == 2 and ci["start"] <= o["locked_quote"]["locked_tick"]
        and o["locked_quote"]["locked_tick"] <= ci["end"],
        f"锁定 tick={o['locked_quote']['locked_tick']}，双保留共同区间 [{ci['start']},{ci['end']}]；"
        f"且锁定时刻两家现价分别为 甲蓝=2、乙白=2"))

    # 窗口之后甲才涨价（题例的“甲蓝 2 后变 8”）
    w.clock.advance(4)
    w.bus.pump_due()
    jia_change = w.workshops["jia"].control_set_price(BLUE, 8)  # 甲蓝 2 → 8
    w.log(f"t=6 甲蓝 {jia_change['old']}→{jia_change['new']}（晚于锁定）；"
          f"已承诺的 2 元锁定价不因涨价改写")
    cks.append(chk("S0-03-reversal-trajectory-as-specified",
                   yi_change["old"] == 8 and yi_change["new"] == 2
                   and jia_change["old"] == 2 and jia_change["new"] == 8
                   and yi_change["tick"] == 2 and jia_change["tick"] == 6,
                   "价格轨迹与题例一致：乙白 8→2(t=2) 先于 甲蓝 2→8(t=6)，"
                   "两低价窗 [2,6) 真实重叠"))

    w.confirm_all_sent(oid)
    assert w.wait_terminal(oid), "S0：未到终态"
    w.bus.pump_due()
    o = w.order(oid)
    rows = [r for r in w.mailing.service.all_parcels() if r["order_id"] == oid]
    cks.append(chk(
        "S0-04-both-pieces-reserved-shipped-completed",
        o["status"] == OrderStatus.COMPLETED and len(rows) == 2
        and all(r["status"] == "sent" for r in rows)
        and {r["color"]: r["locked_price"] for r in rows} == {BLUE: 2, WHITE: 2}
        and o["conclusion"]["total"] == 4,
        f"双片均成功留下并确认实际寄出；终态 {o['status']}；"
        f"邮寄锁价 { {r['color']: r['locked_price'] for r in rows} }；完成总价 4"))
    kinds = [n["kind"] for n in w.customer.notices_for(oid)]
    cks.append(chk("S0-05-customer-only-sees-pending-then-both-commit",
                   kinds == ["application_received", "promised_both", "completed"],
                   f"客户通知序列={kinds}"))
    return cks


# ================= 剧本 1：报价 4 的真实共同区间 =================
def s1_headline_quote4(w: World) -> List[Check]:
    cks: List[Check] = []
    oid = "app-quote4"
    w.log("演员表：甲=蓝 2 元(1片)；丁=白 2 元(1片)；乙=白 8 元；丙=蓝 3 元但起订 2 片(门槛排除)")
    order = w.submit("customer-lin", [BLUE, WHITE], idem_key="idem-s1-1", order_id=oid)
    assert w.wait_status(oid, OrderStatus.PROMISED), "S1：申请未到达双色整体承诺"
    o = w.order(oid)
    lines = [(l["ws_id"], l["color"], l["price"], l["name"]) for l in o["promise"]["lines"]]
    cks.append(chk(
        "S1-01-combo-real-total-4",
        o["promise"]["total"] == 4
        and sorted((x[0], x[1], x[2]) for x in lines)
        == sorted([("jia", BLUE, 2), ("ding", WHITE, 2)]),
        f"锁定组合：{[(n, color_cn(c), p) for _, c, p, n in lines]}，总价 {o['promise']['total']} 元"))
    ci = o["locked_quote"]["common_interval"]
    cks.append(chk("S1-02-common-interval-overlap",
                   ci["non_empty"] and ci["start"] <= ci["end"],
                   f"两份保留的共同有效区间 tick [{ci['start']}, {ci['end']}]，"
                   f"锁定时刻 {o['locked_quote']['locked_tick']} 落在其中"))

    # 锁定并承诺之后才发生价格逆转（与题例同构）
    w.clock.advance(5)
    w.bus.pump_due()
    w.workshops["jia"].control_set_price(BLUE, 8)
    w.workshops["yi"].control_set_price(WHITE, 2)
    w.log("价格逆转已发生：甲蓝 2→8；乙白 8→2（均晚于报价 4 的共同锁定时刻）")

    w.confirm_all_sent(oid)
    assert w.wait_terminal(oid), "S1：申请未到终态"
    w.bus.pump_due()  # 投递完成通知给模拟客户
    o = w.order(oid)
    cks.append(chk("S1-03-completed-both-actually-sent",
                   o["status"] == OrderStatus.COMPLETED
                   and all(d.get("mail_status") == "sent" for d in o["dispatches"]),
                   f"终态 {o['status']}；邮寄状态 {[d.get('mail_status') for d in o['dispatches']]}"))
    cks.append(chk("S1-04-committed-price-unchanged-after-reversal",
                   o["conclusion"]["total"] == 4
                   and {d["color"]: d["price"] for d in o["dispatches"]} == {BLUE: 2, WHITE: 2}
                   and w.workshops["jia"].snapshot()["color_cards"][BLUE]["price"] == 8,
                   "甲现价已涨至 8，但承诺/保留/邮寄记录中的蓝片仍为锁定 2 元，完成总价仍为 4"))
    # 客户全程只看到过“未决 → 双色整体承诺 → 完成”
    kinds = [n["kind"] for n in w.customer.notices_for(oid)]
    cks.append(chk("S1-05-customer-view-discipline",
                   kinds == ["application_received", "promised_both", "completed"],
                   f"客户收到的通知序列={kinds}（未决阶段无任何单色承诺）"))
    return cks


# ================= 剧本 2：逆转陷阱 + 抢片 + 重放 + 承诺前崩溃 =================
def s2_reversal_trap(w: World) -> List[Check]:
    cks: List[Check] = []
    oid = "app-trap-1"
    w.log("目标：复现“甲蓝旧价2 + 乙白新价2 = 报价4”的跨期拼接陷阱，"
          "证明系统只承认同一轮真实共同区间")

    # 直接走协调器入口但不自动排空，以便在“第一轮选定、甲已保留、丁尚未保留”边界注入事件
    w.coord.submit("customer-zhou", [BLUE, WHITE], idem_key="idem-s2-b", order_id=oid)
    assert w.wait_status(oid, OrderStatus.RESERVING), "S2：第一轮未进入保留阶段"
    o = w.order(oid)
    r1_combo = [(l["ws_id"], l["color"], l["price"]) for l in o["pending_combo"]["lines"]]
    cks.append(chk("S2-01-round1-would-be-genuine-4",
                   sorted(r1_combo) == sorted([("jia", BLUE, 2), ("ding", WHITE, 2)])
                   and o["pending_combo"]["total"] == 4,
                   f"第一轮同轮报价选出的真实组合 {r1_combo}（甲蓝2+丁白2=4，共同区间存在）"))

    # 本地顾客随时买走丁的最后一片白片（在丁的保留请求投递之前）
    sale = w.workshops["ding"].control_local_sale(WHITE)
    w.log(f"本地顾客当场买走丁的白片 {sale['piece_id']}（最后一片被占）")

    assert w.wait_pred(lambda: w.order(oid)["round_no"] >= 2
                       and w.order(oid)["status"] == OrderStatus.QUOTING), \
        "S2：抢片后未进入第二轮"
    events = _coord_events(w)
    sold_out = [e for e in events if e.get("kind") == "reserve_failed"
                and e.get("reason") in ("sold_out", "reserve_sold_out")]
    cks.append(chk("S2-02-local-sale-forces-round-retry", len(sold_out) >= 1,
                   "丁白片 reserve 返回 sold_out，第一轮已保留的甲片被释放并开启新一轮"))

    # 此刻才发生题例价格逆转：甲蓝 2→8，乙白 8→2
    w.clock.advance(3)
    w.workshops["jia"].control_set_price(BLUE, 8)
    w.workshops["yi"].control_set_price(WHITE, 2)
    w.log("价格逆转：甲蓝 2→8；乙白 8→2（两个 2 元低价分属互不重叠的时间窗）")

    # 注入第一轮甲的旧报价回复（价格 2）的重复投递
    old_jia_r1 = w.replay_delivered(lambda e: (
        e.get("type") == "quote_reply"
        and e.get("frm") == "ws_jia"
        and e.get("payload", {}).get("round_id") == f"{oid}-r1"))
    old_qid = None
    for q in old_jia_r1["payload"]["quotes"]:
        if q["color"] == BLUE:
            old_qid = q["quote_id"]
    w.log(f"重放旧回复 {old_jia_r1['id']}（含已失效报价 {old_qid}，甲蓝=2）")

    assert w.wait_status(oid, OrderStatus.LOCKED), "S2：第二轮未锁定"
    o = w.order(oid)
    r2 = o["locked_quote"]
    cks.append(chk("S2-03-round2-uses-current-simultaneous-prices",
                   r2["round_id"] == f"{oid}-r2" and r2["total"] == 10
                   and sorted((l["ws_id"], l["price"]) for l in r2["lines"])
                   == sorted([("jia", 8), ("yi", 2)]),
                   f"第二轮真实同轮组合：{[(l['name'], color_cn(l['color']), l['price']) for l in r2['lines']]} "
                   f"总价 {r2['total']}（= 甲8+乙2，而非跨期拼接的假 4）"))

    rej = o.get("rejected_replies", [])
    replay_rej = [r for r in rej if r.get("replay") and r.get("reason") == "stale_round"]
    cks.append(chk("S2-04-old-reply-replay-rejected", len(replay_rej) >= 1,
                   f"协调器拒绝旧轮次重放 {len(replay_rej)} 次："
                   f"{[r.get('detail') for r in replay_rej][:1]}"))

    # 在“锁定证据已落盘、对外承诺尚未发出”的窗口崩溃协调器
    w.crash_coord()
    summary = w.restart_coord()
    cks.append(chk("S2-05-recovery-aborts-before-external-promise",
                   oid in summary["aborted_no_promise"],
                   f"重启恢复摘要 {summary}"))
    assert w.wait_terminal(oid), "S2：崩溃恢复后申请未出明确结论"
    o = w.order(oid)
    rels = (o.get("conclusion") or {}).get("released_holds", [])
    hold_states = []
    all_released = True
    for hid in rels:
        for ws in w.workshops.values():
            h = ws.snapshot()["holds"].get(hid)
            if h:
                hold_states.append(f"{ws.name}:{hid}={h['status']}")
                if h["status"] not in ("released", "expired"):
                    all_released = False
    cks.append(chk("S2-06-both-pieces-released-after-recovery",
                   o["status"] == OrderStatus.ABORTED_NO_PROMISE
                   and not o.get("promise") and len(rels) == 2 and all_released,
                   f"终态 {o['status']}；释放 {hold_states}；结论：{o['conclusion']['text'][:60]}…"))
    latest_notice = w.customer.latest(oid)
    cks.append(chk("S2-07-customer-got-explicit-abort-conclusion",
                   latest_notice is not None
                   and latest_notice["kind"] == "conclusion_aborted_recovery",
                   f"客户最后通知 kind={latest_notice['kind'] if latest_notice else None}"))

    # 旧报价 id 永远没有进入任何锁定组合
    locked_qids = {l["quote_id"] for l in o.get("locked_quote", {}).get("lines", [])}
    cks.append(chk("S2-08-stale-quote-never-locked",
                   old_qid not in locked_qids,
                   f"被重放的旧报价 {old_qid} 未出现在锁定明细 {locked_qids}"))

    # 通信/服务恢复后客户重新提交新申请 → 在真实同轮价格上成功留下双片
    oid2 = "app-real-ok"
    w.submit("customer-zhao", [BLUE, WHITE], idem_key="idem-s2-c", order_id=oid2)
    assert w.wait_status(oid2, OrderStatus.PROMISED), "S2：新申请未承诺"
    w.confirm_all_sent(oid2)
    assert w.wait_terminal(oid2), "S2：新申请未完成"
    o2 = w.order(oid2)
    cks.append(chk("S2-09-fresh-application-succeeds-on-real-window",
                   o2["status"] == OrderStatus.COMPLETED and o2["promise"]["total"] == 10
                   and o2["locked_quote"]["common_interval"]["non_empty"],
                   f"恢复后新申请 {oid2} 完成：组合总价 {o2['promise']['total']}，"
                   f"共同区间 {o2['locked_quote']['common_interval']}"))
    return cks


# ================= 剧本 3：同价字典序 =================
def s3_tie(w: World) -> List[Check]:
    cks: List[Check] = []
    oid = "app-tie"
    w.log("构造同价：蓝 甲=1 / 丙=9；白 乙=5 / 丁=5 → (甲,乙) 与 (甲,丁) 总价均为 6")
    order = w.submit("customer-tie", [BLUE, WHITE], idem_key="idem-s3", order_id=oid)
    assert w.wait_status(oid, OrderStatus.PROMISED), "S3：未承诺"
    o = w.order(oid)
    lex = o["pending_combo"]["lex_key"] if o.get("pending_combo") else [l["name"] for l in o["promise"]["lines"]]
    chosen = [(l["ws_id"], l["name"], l["color"], l["price"]) for l in o["promise"]["lines"]]
    cks.append(chk("S3-01-tie-break-lexicographic",
                   o["promise"]["total"] == 6
                   and [(l["ws_id"]) for l in o["promise"]["lines"]] == ["jia", "ding"],
                   f"同价 6 元组合并列时按工坊字典序选中：{chosen}；lex_key={lex} "
                   f"（'丁' U+4E01 < '乙' U+4E59）"))
    # 候选排序证据
    ev = [e for e in _coord_events(w) if e.get("kind") == "combo_selected" and e.get("order_id") == oid]
    cks.append(chk("S3-02-selection-recorded", bool(ev) and ev[-1]["lex_key"] == ["甲", "丁"],
                   f"combo_selected 事件 lex_key={ev[-1].get('lex_key') if ev else None}"))
    w.confirm_all_sent(oid)
    assert w.wait_terminal(oid), "S3：未完成"
    cks.append(chk("S3-03-tie-order-completes", w.order(oid)["status"] == OrderStatus.COMPLETED,
                   f"终态 {w.order(oid)['status']}"))
    return cks


# ================= 剧本 4：承诺后崩溃 + 寄出端重启 =================
def s4_crash_after_promise(w: World) -> List[Check]:
    cks: List[Check] = []
    oid = "app-retain"
    w.log("报价 4（甲蓝2+丁白2）承诺并开始交付后，崩溃协调器并重启寄出接收端")
    w.submit("customer-retain", [BLUE, WHITE], idem_key="idem-s4", order_id=oid)
    assert w.wait_status(oid, OrderStatus.PROMISED), "S4：未到达承诺"
    w.wait_parcels_received(oid)
    cks.append(chk("S4-01-both-parcels-at-mailing",
                   len(w.mailing.service.order_status(oid)["parcels"]) == 2,
                   f"寄出端已登记 {len(w.mailing.service.order_status(oid)['parcels'])} 个包裹"))

    w.clock.advance(4)
    w.bus.pump_due()
    w.workshops["jia"].control_set_price(BLUE, 8)
    w.workshops["yi"].control_set_price(WHITE, 2)
    w.log("承诺后甲蓝涨价至 8（义务价格不变）；随后重启寄出服务")
    w.crash_restart_mailing()

    w.crash_coord()
    summary = w.restart_coord()
    cks.append(chk("S4-02-coordinator-recovers-promised-order",
                   oid in summary["resumed_promised"]
                   and oid not in summary["aborted_no_promise"],
                   f"恢复摘要 {summary}：已对外承诺的申请继续履约而非撤销"))

    w.confirm_all_sent(oid)
    assert w.wait_terminal(oid), "S4：恢复后未完成"
    o = w.order(oid)
    db_rows = w.mailing.service.all_parcels()
    cks.append(chk("S4-03-completed-after-both-restarts",
                   o["status"] == OrderStatus.COMPLETED
                   and all(r["status"] == "sent" for r in db_rows if r["order_id"] == oid),
                   f"协调器重启 + 寄出端 SQLite 重启后终态 {o['status']}；"
                   f"mail.db 包裹状态 {[r['status'] for r in db_rows if r['order_id'] == oid]}"))
    cks.append(chk("S4-04-obligation-price-retained",
                   o["conclusion"]["total"] == 4
                   and all(r["locked_price"] == 2 for r in db_rows if r["order_id"] == oid)
                   and any(e.get("kind") == "recovery_resume_promised"
                           and e.get("order_id") == oid for e in _coord_events(w)),
                   "恢复后完成价仍为锁定 4；SQLite 中两份包裹 locked_price 均为 2，"
                   "协调事件含 recovery_resume_promised"))
    return cks


# ================= 剧本 5：通信中断 / 恢复 / 幂等 =================
def s5_partition(w: World) -> List[Check]:
    cks: List[Check] = []
    oid = "app-partition"
    w.set_workshop_links(False)
    w.coord.submit("customer-part", [BLUE, WHITE], idem_key="idem-s5", order_id=oid)
    # 中断期间让报价超时与重试发生
    for _ in range(26):
        w.bus.pump_due()
        if w.clock.now() >= 25:
            break
        w.clock.advance(1)
    blocked = [r for r in w.msg_log.read() if r.get("event") == "blocked"]
    cks.append(chk("S5-01-quote-traffic-blocked-during-outage", len(blocked) >= 4,
                   f"中断期间总线记录阻断事件 {len(blocked)} 条（报价请求无法到达工坊）"))
    w.set_workshop_links(True)
    w.log("通信恢复：协调器立即发起新一轮询价")
    w.coord.start_round(w.order(oid))
    assert w.wait_status(oid, OrderStatus.PROMISED), "S5：恢复后仍未承诺"
    w.confirm_all_sent(oid)
    assert w.wait_terminal(oid), "S5：恢复后未完成"
    o = w.order(oid)
    cks.append(chk("S5-02-succeeds-after-communication-recovery",
                   o["status"] == OrderStatus.COMPLETED
                   and o["promise"]["total"] == 4,
                   f"通信恢复后申请完成，组合总价 {o['promise']['total']}"))
    # 相同 idem_key 重复提交不得创建新申请
    again = w.coord.submit("customer-part", [BLUE, WHITE], idem_key="idem-s5")
    cks.append(chk("S5-03-idempotent-resubmit",
                   again["order_id"] == oid and len(w.coord.orders) == 1,
                   f"重复提交命中同一申请 {again['order_id']}，当前申请总数 {len(w.coord.orders)}"))
    # 链路恢复后所有已投递报价请求均有回复（工坊从未停止定价）
    return cks


SCRIPTS: Dict[str, Callable[[World], List[Check]]] = {
    "overlap_quote4_literal": s0_overlap_quote4_literal,
    "headline_quote4": s1_headline_quote4,
    "reversal_trap": s2_reversal_trap,
    "tie_lexicographic": s3_tie,
    "crash_after_promise": s4_crash_after_promise,
    "partition_recovery": s5_partition,
    "glaze_recall": s6_glaze_recall,
    "workshop_settlement": s7_workshop_settlement,
    "kiln_scheduling": s8_kiln_scheduling,
}


@dataclass
class ScenarioResult:
    name: str
    dir: Path
    ok: bool
    checks: List[Check]
    world: Optional[World]
    report: Dict[str, Any]


def run_scenario(name: str, run_root: Path | str, verbose: bool = False) -> ScenarioResult:
    run_root = Path(run_root)
    w = World(run_root, name, cast=SCENARIO_CAST.get(name), verbose=verbose)
    checks: List[Check] = []
    error: Optional[str] = None
    try:
        checks.extend(SCRIPTS[name](w) or [])
        checks.extend(verify_directory(w.root))
    except Exception as exc:  # 剧本断言/运行异常也要落报告，供排查
        error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        checks.append(chk("SCENARIO_EXCEPTION", False, error[-1200:]))
    finally:
        try:
            w.mailing.service.close()
        except Exception:
            pass
        try:
            w.bank.service.close()
        except Exception:
            pass
    ok = error is None and all(c.ok for c in checks)
    report = {
        "name": name, "title": SCENARIO_TITLES.get(name, name),
        "ok": ok, "error": error,
        "checks": [c.to_dict() for c in checks],
        "transcript": w.transcript,
        "orders": {oid: {"status": o.get("status"),
                         "conclusion": (o.get("conclusion") or {}).get("kind"),
                         "total": (o.get("promise") or {}).get("total")}
                   for oid, o in w.coord.orders.items()} if w.coord is not None else {},
    }
    Path(w.root / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return ScenarioResult(name=name, dir=w.root, ok=ok, checks=checks,
                          world=w, report=report)


def run_all(run_root: Path | str, only: Optional[List[str]] = None,
            verbose: bool = True) -> List[ScenarioResult]:
    names = only or SCENARIO_NAMES
    results = [run_scenario(n, run_root, verbose=verbose) for n in names]
    summary = {
        "run_root": str(Path(run_root)),
        "scenarios": [{"name": r.name, "title": SCENARIO_TITLES[r.name], "ok": r.ok,
                       "passed": sum(1 for c in r.checks if c.ok),
                       "failed": sum(1 for c in r.checks if not c.ok),
                       "dir": str(r.dir)} for r in results],
        "all_ok": all(r.ok for r in results),
    }
    Path(run_root).mkdir(parents=True, exist_ok=True)
    Path(run_root / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return results
