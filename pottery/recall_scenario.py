"""剧本 6：釉料批次召回服务端到端演示。

叙事与时间线（确定性逻辑 tick）
--------------------------------
演员表五家工坊，釉料来源图（复合身份 ``工坊::批号``，允许跨工坊引用）：

    甲 jia  G-JIA-RAW            原料 ★问题批次 P（检出质量缺陷）
    丙 bing G-BING-RAW           原料
    丙 bing G-BLEND-MIX  混成 = [jia::G-JIA-RAW(P), bing::G-BING-RAW]   ← 混批命中
    丁 ding G-DING-REPACK 分装 = [bing::G-BLEND-MIX]                    ← 二层衍生
    丁 ding G-WHITE-CLEAN / 乙 yi G-YI-WHITE-RAW(-2) / 戊 wu G-WU-RAW   干净批次
    （召回生效后）丙 bing G-BLEND-LATE 混成 = [P]                        ← 晚登记衍生

四个真实双色订单，路由由既有比价/保留/交接协议自然选出（价格与片数编排）：

* ``app-r6-sent`` 客户王秀兰：蓝片 jia-blue-1 绑 P（**命中包裹 A**）。
  寄出确认在召回生效**之前**已在寄出端 SQLite 落盘为 sent；确认回执经总线
  回复时被链路阻断（**回执丢失**）。召回查询以 mail.db 落盘为准 →
  「已寄出，需通知客户」。该单双片均真实寄出，正常 COMPLETED，锁定价 4 不变。
* ``app-r6-block`` 客户陈静：蓝片 bing-blue-1 绑混批 G-BLEND-MIX（**命中包裹 B**，
  其 ``mail_confirm`` 请求被调度到召回生效之后才投递），白片 ding-white-2 绑
  二层分装 G-DING-REPACK。召回生效同步范围后，延迟确认到达寄出端被闸门拒绝
  （``recall_blocked``，拒绝回执由邮政回执槽收存）；订单进入
  ``RECALL_INTERCEPTED``，不完成、承诺与 6 元锁价不变。
* ``app-r6-late`` 客户孙磊：蓝片 bing-blue-2 绑**召回生效后才登记**的衍生混批
  G-BLEND-LATE；演示期间故意中断召回↔寄出端链路，范围 v2 同步与该单
  mail_receive 均被阻断（查询显示“处理中”+在途项）；恢复链路、重同步范围、
  重启协调器补投后，晚到包裹在寄出端落盘即被标记拦截，订单 RECALL_INTERCEPTED。
* ``app-r6-clean`` 客户赵敏：戊蓝（干净 WU-RAW）+ 乙白-2（干净），召回生效期间
  照常双确认寄出并 COMPLETED（11 元锁价），且不出现在召回清单中——
  “其他已知来源的色片可以照常寄出”。

另含：同召回号重送同批次只生一次、同号换批次被拒、来源必须先登记且固定、
同片多路径去重、寄出端进程重启后召回闸门与范围仍在 SQLite 中生效。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from .model import BLUE, WHITE, Check, OrderStatus
from .recall import (BUCKET_INTERCEPTED, BUCKET_SENT_NOTIFY, RecallIdConflict,
                     BatchConflict, UnknownBatch, affected_closure, batch_key,
                     RecallService)
from .verifier import chk
from .world import CastColor, CastWorkshop, World

RID = "R-GLAZE-2026-001"
PK = batch_key("jia", "G-JIA-RAW")        # 问题原料
MK = batch_key("bing", "G-BLEND-MIX")     # 混批（P 的直接衍生）
RK = batch_key("ding", "G-DING-REPACK")  # 分装（P 的二层衍生）
LK = batch_key("bing", "G-BLEND-LATE")   # 召回后登记的衍生混批

CUSTOMER_NAMES: Dict[str, str] = {
    "cust-wang": "王秀兰",
    "cust-chen": "陈静",
    "cust-sun": "孙磊",
    "cust-zhao": "赵敏",
}

# 演员表按“订单路由表”编排价格与片数：
#   O1 甲蓝@2×1(P) + 丁白@2×2(片1干净/片2分装)
#   O2 丙蓝@4×2(片1混批/片2晚衍生) + 丁白第二片
#   O3 丙蓝第二片(晚衍生) + 乙白@6×3(片1/片2干净被 O3/O4 顺序取走，片3留作未追溯)
#   O4 戊蓝@5×1(干净) + 乙白第二片
RECALL_CAST: List[CastWorkshop] = [
    CastWorkshop("jia", "甲", [CastColor(BLUE, 2, pieces=1, min_qty=1)]),
    CastWorkshop("yi", "乙", [CastColor(WHITE, 6, pieces=3, min_qty=1)]),
    CastWorkshop("bing", "丙", [CastColor(BLUE, 4, pieces=2, min_qty=1)]),
    CastWorkshop("ding", "丁", [CastColor(WHITE, 2, pieces=2, min_qty=1)]),
    CastWorkshop("wu", "戊", [CastColor(BLUE, 5, pieces=1, min_qty=1)]),
]


class PostalReceiptSink:
    """模拟邮政侧回执接收槽（总线上 addr=postal 的极简 actor）。"""

    addr = "postal"

    def __init__(self, bus) -> None:
        self.bus = bus
        self.receipts: List[Dict[str, Any]] = []

    def receive(self, env: Dict[str, Any]) -> None:
        if env.get("type") == "mail_confirm_reply":
            self.receipts.append(env.get("payload", {}))


def _mail_row(w: World, parcel_id: str) -> Dict[str, Any]:
    return next(r for r in w.mailing.service.all_parcels()
                if r["parcel_id"] == parcel_id)


def _report_signature(rep: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "disposition_state": rep["disposition_state"],
        "processing_reasons": rep["processing_reasons"],
        "summary": rep["summary"],
        "sent_notify": [{
            "parcel_id": e["parcel_id"], "order_id": e["order_id"],
            "color": e["color"], "customer": e["customer"],
            "workshop": e["workshop"], "glaze_batch_key": e["glaze_batch"]["key"],
            "related_batches": [b["key"] for b in e["related_batches"]],
            "mail_status": e["mail_status"], "recall_hold": e.get("recall_hold"),
        } for e in rep["sent_notify"]],
        "intercepted": [{
            "parcel_id": e["parcel_id"], "order_id": e["order_id"],
            "color": e["color"], "customer": e["customer"],
            "workshop": e["workshop"], "glaze_batch_key": e["glaze_batch"]["key"],
            "related_batches": [b["key"] for b in e["related_batches"]],
            "mail_status": e["mail_status"], "recall_hold": e.get("recall_hold"),
        } for e in rep["intercepted"]],
    }


def s6_glaze_recall(w: World) -> List[Check]:
    cks: List[Check] = []
    svc: RecallService = w.recall.service
    trace: Dict[str, Any] = {"recall_id": RID, "customer_directory": CUSTOMER_NAMES}
    w.log("=" * 70)
    w.log("剧本6 釉料批次召回：登记原料/混批/分装来源图，绑定实际色片")

    # ---------- 1. 登记批次来源图（来源必须已登记；跨工坊引用） ----------
    p_raw = w.register_glaze_batch("jia", "G-JIA-RAW", kind="raw",
                                   note="问题批次：釉料检出质量缺陷，运营按召回编号指定")
    w.register_glaze_batch("bing", "G-BING-RAW", kind="raw")
    mix = w.register_glaze_batch(
        "bing", "G-BLEND-MIX", kind="blend",
        sources=[{"ws_id": "jia", "batch_no": "G-JIA-RAW"},
                 {"ws_id": "bing", "batch_no": "G-BING-RAW"}],
        note="混批命中：丙将甲工坊问题原料与本坊原料混成")
    repack = w.register_glaze_batch(
        "ding", "G-DING-REPACK", kind="repack",
        sources=[{"ws_id": "bing", "batch_no": "G-BLEND-MIX"}],
        note="分装：丁由丙的混批分装（问题批次二层衍生）")
    w.register_glaze_batch("ding", "G-WHITE-CLEAN", kind="raw")
    w.register_glaze_batch("yi", "G-YI-WHITE-RAW", kind="raw")
    w.register_glaze_batch("yi", "G-YI-WHITE-RAW2", kind="raw")
    w.register_glaze_batch("wu", "G-WU-RAW", kind="raw")
    for cid, name in CUSTOMER_NAMES.items():
        svc.register_customer(cid, name)

    closure0 = affected_closure(svc.batches, PK)
    cks.append(chk(
        "S6-01-source-graph-cross-workshop-blend-and-depth",
        p_raw["key"] == PK and mix["key"] == MK and repack["key"] == RK
        and mix["kind"] == "blend" and repack["kind"] == "repack"
        and [ref["ws_id"] for ref in mix["sources"]] == ["jia", "bing"]
        and {PK, MK, RK} <= closure0
        and batch_key("bing", "G-BING-RAW") not in closure0
        and batch_key("ding", "G-WHITE-CLEAN") not in closure0,
        f"初始闭包（问题批的全部下游）={sorted(closure0)}；"
        f"混批跨 甲→丙，分装到 丁，干净来源不在其中"))

    # 来源未登记 → 拒绝
    try:
        w.register_glaze_batch("x", "G-X", sources=[{"ws_id": "jia", "batch_no": "G-NOT-SET"}])
        src_rejected = False
    except UnknownBatch:
        src_rejected = True
    cks.append(chk("S6-02-source-must-be-registered-first", src_rejected,
                   "引用尚未登记的来源批次被拒绝（来源登记后固定的前提）"))

    # 同键不同来源 → 冲突；同键同定义 → 幂等
    try:
        w.register_glaze_batch("jia", "G-JIA-RAW",
                               sources=[{"ws_id": "bing", "batch_no": "G-BING-RAW"}])
        fixed_rejected = False
    except BatchConflict:
        fixed_rejected = True
    dup_batch = w.register_glaze_batch("jia", "G-JIA-RAW", kind="raw")
    cks.append(chk("S6-03-batch-sources-fixed-and-reregister-idempotent",
                   fixed_rejected and dup_batch.get("duplicate") is True,
                   "同批次键以不同来源重登记被 BatchConflict 拒绝；同定义重登记幂等返回"))

    # ---------- 2. 把实际色片绑定到批次（镜像到工坊色卡，随交接包裹带出） ----------
    w.bind_glaze("jia", "jia-blue-1", PK)
    w.bind_glaze("ding", "ding-white-1", batch_key("ding", "G-WHITE-CLEAN"))
    w.bind_glaze("bing", "bing-blue-1", MK)
    w.bind_glaze("ding", "ding-white-2", RK)
    w.bind_glaze("yi", "yi-white-1", batch_key("yi", "G-YI-WHITE-RAW"))
    w.bind_glaze("yi", "yi-white-2", batch_key("yi", "G-YI-WHITE-RAW2"))
    w.bind_glaze("wu", "wu-blue-1", batch_key("wu", "G-WU-RAW"))

    postal = PostalReceiptSink(w.bus)
    w.bus.register(postal)

    # ---------- 3. O1：命中包裹 A——确认已落盘、回执丢失 ----------
    o1 = "app-r6-sent"
    w.log(f"订单 {o1}（王秀兰）：预期 甲蓝(P) + 丁白(干净) = 4")
    w.submit("cust-wang", [BLUE, WHITE], idem_key="idem-r6-o1",
             order_id=o1, customer_name=CUSTOMER_NAMES["cust-wang"])
    w.bus.pump_due()
    assert w.wait_status(o1, OrderStatus.PROMISED), "S6 O1 未承诺"
    w.wait_parcels_received(o1)
    o1rec = w.order(o1)
    combo1 = [(l["ws_id"], l["color"], l["price"]) for l in o1rec["promise"]["lines"]]
    a_blue = f"parcel-{o1}-blue"
    a_white = f"parcel-{o1}-white"
    cks.append(chk(
        "S6-04-o1-routes-problem-piece",
        sorted(combo1) == sorted([("jia", BLUE, 2), ("ding", WHITE, 2)])
        and o1rec["dispatches"][0]["parcel"]["glaze_batch"]["key"] == PK,
        f"O1 组合 {combo1}；蓝片交接包裹携带批次 {PK}"))

    w.clock.advance(2)
    w.bus.pump_due()
    # 模拟邮政确认请求：寄出端实际落盘 sent；回复回执因 postal 链路阻断而丢失
    w.bus.set_link("postal", False)
    w.bus.send("mail_confirm", frm="postal", to="mailing",
               payload={"parcel_id": a_blue,
                        "note": "A: confirm committed to mail.db; receipt lost"},
               msg_id="r6-confirm-A")
    w.bus.pump_due()
    w.bus.set_link("postal", True)
    row_a = _mail_row(w, a_blue)
    blocked_replies = [r for r in w.msg_log.read()
                       if r.get("event") == "blocked"
                       and r.get("type") == "mail_confirm_reply"]
    a_in_sink = [r for r in postal.receipts if r.get("parcel_id") == a_blue]
    cks.append(chk(
        "S6-05-A-confirm-persisted-before-recall",
        row_a["status"] == "sent" and row_a["sent_tick"] is not None
        and row_a["glaze_batch_key"] == PK,
        f"包裹 A {a_blue} 在召回前已在 mail.db 落盘 status=sent "
        f"(sent_tick={row_a['sent_tick']})"))
    cks.append(chk(
        "S6-06-A-receipt-lost-but-persistence-authoritative",
        len(blocked_replies) >= 1 and not a_in_sink,
        f"mail_confirm_reply 被链路阻断 {len(blocked_replies)} 条；"
        f"邮政回执槽未收到 A 回执（收到 {[r.get('parcel_id') for r in postal.receipts]}）；"
        f"处置仍以 mail.db 的 sent 为准"))

    # O1 白片干净，正常确认；协调器双确认后完成（召回尚未生效）
    w.mailing.control_confirm(a_white)
    w.clock.advance(3)
    w.bus.pump_due()
    assert w.wait_status(o1, OrderStatus.COMPLETED), "S6 O1 未完成"
    w.bus.pump_due()
    o1rec = w.order(o1)
    cks.append(chk(
        "S6-07-o1-completed-locked-price-unchanged",
        o1rec["status"] == OrderStatus.COMPLETED
        and o1rec["promise"]["total"] == 4
        and o1rec["conclusion"]["total"] == 4
        and {d["color"]: d["price"] for d in o1rec["dispatches"]} == {BLUE: 2, WHITE: 2},
        "O1 双片均真实寄出并完成；承诺与锁定价 甲蓝2+丁白2=4 不受后续召回影响"))

    # ---------- 4. O2：混批蓝（B，延迟确认）+ 二层分装白 ----------
    o2 = "app-r6-block"
    w.log(f"订单 {o2}（陈静）：预期 丙蓝混批(MIX) + 丁白分装(RK) = 6；"
          f"B 的确认请求延迟到召回生效后投递")
    w.submit("cust-chen", [BLUE, WHITE], idem_key="idem-r6-o2",
             order_id=o2, customer_name=CUSTOMER_NAMES["cust-chen"])
    w.bus.pump_due()
    assert w.wait_status(o2, OrderStatus.PROMISED), "S6 O2 未承诺"
    w.wait_parcels_received(o2)
    o2rec = w.order(o2)
    combo2 = [(l["ws_id"], l["color"], l["price"]) for l in o2rec["promise"]["lines"]]
    b_blue = f"parcel-{o2}-blue"
    b_white = f"parcel-{o2}-white"
    cks.append(chk(
        "S6-08-o2-routes-to-blend-and-depth-repack",
        sorted(combo2) == sorted([("bing", BLUE, 4), ("ding", WHITE, 2)])
        and o2rec["promise"]["total"] == 6
        and o2rec["dispatches"][0]["parcel"]["glaze_batch"]["key"] == MK
        and o2rec["dispatches"][1]["parcel"]["glaze_batch"]["key"] == RK,
        f"O2 组合 {combo2}：蓝=混批 {MK}，白=二层分装 {RK}（两件均命中）"))

    w.clock.advance(2)
    w.bus.pump_due()
    delay_tick = w.clock.now() + 5
    w.bus.send("mail_confirm", frm="postal", to="mailing",
               payload={"parcel_id": b_blue,
                        "note": "B: confirm request delayed until after recall effective"},
               deliver_tick=delay_tick, msg_id="r6-confirm-B-delayed")
    w.log(f"B 确认请求已调度到 tick={delay_tick}（当前 t={w.clock.now()}），"
          f"先让召回生效")

    # ---------- 5. 运营按召回编号指定问题批次并生效 ----------
    rec = svc.issue_recall(RID, {"ws_id": "jia", "batch_no": "G-JIA-RAW"})
    cks.append(chk("S6-09-recall-issued-by-id-target",
                   rec["recall_id"] == RID and rec["target_key"] == PK
                   and rec["status"] == "issued",
                   f"运营登记召回 {RID} 指定问题批次 {PK}"))
    act = svc.activate_recall(RID)
    scope_v1 = set(act["scope_keys"])
    cks.append(chk(
        "S6-10-recall-effective-closure-v1",
        act["status"] == "effective" and act["scope_version"] == 1
        and scope_v1 == {PK, MK, RK},
        f"召回生效（effective_tick={act['effective_tick']}）；"
        f"受影响批次键 v1={sorted(scope_v1)}"))

    # 同一召回编号重送同一批次 → 只产生一次召回
    again = svc.issue_recall(RID, {"ws_id": "jia", "batch_no": "G-JIA-RAW"})
    cks.append(chk(
        "S6-11-recall-resend-same-batch-idempotent",
        again.get("duplicate") is True and len(svc.recalls) == 1
        and svc.recalls[RID]["target_key"] == PK,
        "同一召回编号重送同一问题批次：幂等命中同一召回单，不产生第二条"))
    # 同号指定另一批次 → 拒绝
    try:
        svc.issue_recall(RID, {"ws_id": "bing", "batch_no": "G-BLEND-MIX"})
        id_conflict = False
    except RecallIdConflict:
        id_conflict = True
    cks.append(chk("S6-12-same-recall-id-different-batch-rejected", id_conflict,
                   f"召回编号 {RID} 已绑定 {PK}，改用 {MK} 被 RecallIdConflict 拒绝"))

    # 范围 v1 版本化同步到独立寄出端 SQLite（含对在途未寄包裹打标）
    w.recall.sync_scope(RID)
    w.bus.pump_due()
    rows_now = {pid: _mail_row(w, pid) for pid in
                [a_blue, a_white, b_blue, b_white]}
    cks.append(chk(
        "S6-13-scope-sync-flags-open-hits-keeps-sent",
        rows_now[b_blue]["recall_hold"] == RID
        and rows_now[b_white]["recall_hold"] == RID
        and rows_now[a_blue]["status"] == "sent"
        and not rows_now[a_blue].get("recall_hold")
        and svc.recalls[RID]["sync_state"] == "synced",
        "寄出端持久化范围后：O2 两件未寄命中包裹被打 recall_hold；"
        "A 已是 sent 保持原分类、不打拦截标记；同步回执 ack"))

    # ---------- 6. 延迟的 B 确认在召回生效后才投递 → 被闸门拒绝 ----------
    w.clock.advance(5)  # 到达 delay_tick
    w.bus.pump_due()
    b_receipts = [r for r in postal.receipts if r.get("parcel_id") == b_blue]
    row_b = _mail_row(w, b_blue)
    cks.append(chk(
        "S6-14-delayed-B-confirm-blocked-after-effective",
        len(b_receipts) == 1 and b_receipts[0].get("ok") is False
        and b_receipts[0].get("reason") == "recall_blocked"
        and b_receipts[0].get("recall_id") == RID,
        f"延迟确认于召回生效后投递：寄出端返回 {b_receipts[0] if b_receipts else None}"))
    cks.append(chk(
        "S6-15-B-stays-received-not-sent",
        row_b["status"] == "received" and row_b["recall_hold"] == RID,
        f"B 落盘状态仍为 received（未被改成 sent），recall_hold={row_b['recall_hold']}"))
    direct_bw = w.mailing.control_confirm(b_white)
    cks.append(chk(
        "S6-16-direct-confirm-repack-parcel-also-gated",
        direct_bw.get("ok") is False and direct_bw.get("reason") == "recall_blocked",
        f"对二层分装白片的直接确认同样被拒：{direct_bw.get('reason')}"))

    assert w.wait_status(o2, OrderStatus.RECALL_INTERCEPTED), "S6 O2 未被召回拦截终态"
    w.bus.pump_due()
    o2rec = w.order(o2)
    o2_notices = [n["kind"] for n in w.customer.notices_for(o2)]
    cks.append(chk(
        "S6-17-o2-recall-intercepted-order-not-completed-price-kept",
        o2rec["status"] == OrderStatus.RECALL_INTERCEPTED
        and o2rec["promise"]["total"] == 6
        and (o2rec.get("conclusion") or {}).get("kind") == "recall_intercepted"
        and "conclusion_recall_intercepted" in o2_notices,
        f"O2 终态 {o2rec['status']}；客户通知序列 {o2_notices}；"
        f"承诺总价仍 {o2rec['promise']['total']}，拦截片未当已寄出、订单未完成"))

    # ---------- 7. 断链期间：晚登记衍生批次 + 晚到订单 → 处理中 ----------
    w.bus.set_link("mailing", False)
    w.log("模拟召回服务↔寄出端链路中断；此时登记召回生效后的新衍生批次")
    late = w.register_glaze_batch(
        "bing", "G-BLEND-LATE", kind="blend",
        sources=[{"ws_id": "jia", "batch_no": "G-JIA-RAW"}],
        note="召回生效后新登记的衍生混批：按规则同样受召回约束")
    changed = svc.refresh_scopes()
    w.recall.sync_scope(RID)  # 同步消息在断链中被阻断
    w.bus.pump_due()
    w.bind_glaze("bing", "bing-blue-2", LK)
    cks.append(chk(
        "S6-18-late-derived-batch-expands-scope-v2",
        changed == [RID] and svc.recalls[RID]["scope_version"] == 2
        and LK in svc.recalls[RID]["scope_keys"]
        and affected_closure(svc.batches, PK) == {PK, MK, RK, LK}
        and svc.recalls[RID]["sync_state"] == "pending",
        "动态闭包纳入生效后登记的 G-BLEND-LATE（v2）；范围同步因断链 pending"))

    rep_proc = svc.query_report(
        RID, w.mailing.service.all_parcels(), w.coord.orders, CUSTOMER_NAMES)
    trace["processing_with_outage"] = _report_signature(rep_proc)
    cks.append(chk(
        "S6-19-query-shows-processing-while-disconnected",
        rep_proc["disposition_state"] == "processing"
        and any("同步确认" in why for why in rep_proc["processing_reasons"])
        and rep_proc["summary"] == {"affected_pieces": 3, "sent_notify": 1,
                                    "intercepted": 2, "untraced_parcels": 0},
        f"断链期查询状态={rep_proc['disposition_state']}；原因={rep_proc['processing_reasons']}；"
        f"已落盘清单仍给出 A 已寄通知 + O2 两件拦截"))

    o3 = "app-r6-late"
    w.log(f"订单 {o3}（孙磊）：丙蓝第二片=晚衍生 {LK} + 乙白干净；"
          f"其 mail_receive 在断链中无法到达寄出端")
    w.submit("cust-sun", [BLUE, WHITE], idem_key="idem-r6-o3",
             order_id=o3, customer_name=CUSTOMER_NAMES["cust-sun"])
    w.bus.pump_due()
    assert w.wait_status(o3, OrderStatus.PROMISED), "S6 O3 未承诺"
    o3rec = w.order(o3)
    combo3 = [(l["ws_id"], l["color"], l["price"]) for l in o3rec["promise"]["lines"]]
    c_blue = f"parcel-{o3}-blue"
    c_white = f"parcel-{o3}-white"
    cks.append(chk(
        "S6-20-o3-routes-to-late-derivative",
        sorted(combo3) == sorted([("bing", BLUE, 4), ("yi", WHITE, 6)])
        and o3rec["promise"]["total"] == 10
        and o3rec["dispatches"][0]["parcel"]["glaze_batch"]["key"] == LK,
        f"O3 组合 {combo3}；蓝片绑定召回后才登记的衍生批 {LK}"))

    in_flight = [{
        "order_id": o3, "parcel_id": d.get("parcel_id"), "color": d["color"],
        "batch_key": (d.get("parcel") or {}).get("glaze_batch", {}).get("key"),
        "stage": "handed_at_workshop_mail_receive_blocked",
    } for d in o3rec["dispatches"]]
    rep_proc2 = svc.query_report(
        RID, w.mailing.service.all_parcels(), w.coord.orders, CUSTOMER_NAMES,
        in_flight=in_flight)
    trace["processing_with_inflight"] = _report_signature(rep_proc2)
    cks.append(chk(
        "S6-21-processing-reports-inflight-late-piece",
        rep_proc2["disposition_state"] == "processing"
        and any(i.get("batch_key") == LK for i in rep_proc2["pending_items"]),
        "晚到命中片尚在途（工坊已交接、寄出端未入账）时，查询保持处理中并列出在途项"))

    # ---------- 8. 通信恢复：重同步范围 + 重启协调器补投 → 明确结果 ----------
    w.bus.set_link("mailing", True)
    w.recall.reconcile()
    w.bus.pump_due()
    cks.append(chk(
        "S6-22-scope-resynced-after-communication-recovery",
        svc.recalls[RID]["sync_state"] == "synced"
        and svc.recalls[RID]["scope_version"] == 2,
        "链路恢复后版本化重发 v2 范围，寄出端 ack，同步状态恢复 synced"))

    w.restart_coord()  # 凭持久 promise 幂等补投 O3 的 mail_receive 并继续轮询
    w.bus.pump_due()
    assert w.wait_status(o3, OrderStatus.RECALL_INTERCEPTED), "S6 O3 恢复后未拦截"
    w.bus.pump_due()
    o3rec = w.order(o3)
    row_c = _mail_row(w, c_blue)
    cks.append(chk(
        "S6-23-o3-late-parcel-arrives-and-is-intercepted",
        o3rec["status"] == OrderStatus.RECALL_INTERCEPTED
        and o3rec["promise"]["total"] == 10
        and (o3rec.get("conclusion") or {}).get("kind") == "recall_intercepted"
        and row_c["status"] == "received" and row_c["recall_hold"] == RID,
        "恢复补投后晚到的衍生批包裹在寄出端落盘即标记拦截；O3 终态拦截、10 元锁价不变"))

    # 寄出端独立进程式重启（同一 mail.db）：范围/闸门持久，拦截依旧
    w.crash_restart_mailing()
    reblock = w.mailing.control_confirm(c_blue)
    cks.append(chk(
        "S6-24-mailing-restart-preserves-recall-gate",
        reblock.get("ok") is False and reblock.get("reason") == "recall_blocked",
        f"寄出端重启重开同一 mail.db 后，对 C 的确认仍被闸门拒绝：{reblock.get('reason')}"))

    rep_final = svc.query_report(
        RID, w.mailing.service.all_parcels(), w.coord.orders, CUSTOMER_NAMES)
    trace["final_report"] = _report_signature(rep_final)
    trace["final_rendered"] = RecallService.render_report(rep_final)
    for line in RecallService.render_report(rep_final).splitlines():
        w.log(line)
    s = rep_final["summary"]
    cks.append(chk(
        "S6-25-final-report-definite-counts",
        rep_final["disposition_state"] == "definite"
        and s == {"affected_pieces": 4, "sent_notify": 1, "intercepted": 3,
                  "untraced_parcels": 0},
        f"通信恢复并重启对账后处置结果明确：{s}"))

    sent_sig = [(e["parcel_id"], e["customer"]["name"], e["workshop"]["ws_id"],
                 e["color"], [b["key"] for b in e["related_batches"]],
                 e["mail_status"]) for e in rep_final["sent_notify"]]
    cks.append(chk(
        "S6-26-sent-bucket-A-notifies-wang-via-jia-problem-batch",
        sent_sig == [(a_blue, "王秀兰", "jia", BLUE, [PK], "sent")],
        f"「已寄出，需通知客户」= {sent_sig}（包裹/工坊/相关批次/订单/颜色/客户齐全）"))

    inter_sig = sorted(
        (e["parcel_id"], e["order_id"], e["customer"]["name"], e["workshop"]["ws_id"],
         e["color"], [b["key"] for b in e["related_batches"]], e["mail_status"],
         e["recall_hold"])
        for e in rep_final["intercepted"])
    expected_inter = sorted([
        (b_blue, o2, "陈静", "bing", BLUE, [PK, MK], "received", RID),
        (b_white, o2, "陈静", "ding", WHITE, [PK, MK, RK], "received", RID),
        (c_blue, o3, "孙磊", "bing", BLUE, [PK, LK], "received", RID),
    ])
    cks.append(chk(
        "S6-27-intercepted-bucket-three-parcels-with-chains",
        inter_sig == expected_inter,
        "「未寄出，已拦截」三件：混批 B(丙/陈静/蓝, P→MIX)、"
        "分装白(丁/陈静/白, P→MIX→RK)、晚衍生 C(丙/孙磊/蓝, P→LATE)"))

    all_entries = rep_final["sent_notify"] + rep_final["intercepted"]
    cks.append(chk(
        "S6-28-one-piece-counted-once-multi-path-dedup",
        len(all_entries) == 4
        and len({e["parcel_id"] for e in all_entries}) == 4
        and len({e.get("piece_id") for e in all_entries}) == 4,
        "同一片即使沿多条来源路径命中也只计一片（按 parcel/piece 去重后 4 片）"))

    # 分类权威：报告桶与 mail.db 实际状态逐条一致
    authority_ok = all(
        (e["classification"] == BUCKET_SENT_NOTIFY and e["mail_status"] == "sent")
        or (e["classification"] == BUCKET_INTERCEPTED and e["mail_status"] != "sent")
        for e in all_entries)
    cks.append(chk(
        "S6-29-buckets-match-persisted-mailing-status", authority_ok,
        "两类处置完全以独立寄出端 mail.db 落盘 status 为准（sent→通知；其余→拦截）"))

    # 对「已寄出，需通知客户」桶实际发出召回客户通知（经总线到模拟客户记录端）
    notices = w.recall.notify_sent_customers(rep_final)
    w.bus.pump_due()
    rn = [n for n in w.customer.notices if n.get("kind") == "recall_notification"]
    cks.append(chk(
        "S6-32-recall-customer-notice-dispatched-for-sent-bucket",
        len(notices) == 1 and len(rn) == 1
        and rn[0]["customer_name"] == "王秀兰" and rn[0]["customer_id"] == "cust-wang"
        and rn[0]["parcel_id"] == a_blue and RID in rn[0]["text"]
        and "jia/G-JIA-RAW" in rn[0]["text"]
        and "锁定价格不变" in rn[0]["text"],
        f"已向需通知客户发出召回通知 {[(n['customer_name'], n['parcel_id']) for n in rn]}；"
        f"通知文本含召回编号、订单/包裹、问题批次与锁价不变说明"))

    # ---------- 9. 召回生效期间，其他已知干净来源照常寄出并完成 ----------
    o4 = "app-r6-clean"
    w.log(f"订单 {o4}（赵敏）：戊蓝干净 + 乙白-2 干净；召回生效期间应照常寄出完成")
    w.submit("cust-zhao", [BLUE, WHITE], idem_key="idem-r6-o4",
             order_id=o4, customer_name=CUSTOMER_NAMES["cust-zhao"])
    w.bus.pump_due()
    assert w.wait_status(o4, OrderStatus.PROMISED), "S6 O4 未承诺"
    w.confirm_all_sent(o4)
    assert w.wait_status(o4, OrderStatus.COMPLETED), "S6 O4 未完成"
    w.bus.pump_due()
    o4rec = w.order(o4)
    combo4 = [(l["ws_id"], l["color"], l["price"]) for l in o4rec["promise"]["lines"]]
    rep_after = svc.query_report(
        RID, w.mailing.service.all_parcels(), w.coord.orders, CUSTOMER_NAMES)
    trace["after_clean_order"] = _report_signature(rep_after)
    cks.append(chk(
        "S6-30-clean-sources-ship-normally-during-recall",
        o4rec["status"] == OrderStatus.COMPLETED
        and sorted(combo4) == sorted([("wu", BLUE, 5), ("yi", WHITE, 6)])
        and o4rec["promise"]["total"] == 11
        and rep_after["summary"]["sent_notify"] == 1
        and rep_after["summary"]["intercepted"] == 3
        and all(e["order_id"] != o4 for e in rep_after["sent_notify"] + rep_after["intercepted"]),
        f"干净组合 {combo4} 总价 11 照常双确认完成；召回清单仍为 1 通知 + 3 拦截，"
        f"O4 包裹不被列入"))

    # 未绑定用料的备用片保留为未追溯，不得按颜色推断
    yi_card = w.workshops["yi"].snapshot()["color_cards"][WHITE]
    spare = next(p for p in yi_card["pieces"] if p["piece_id"] == "yi-white-3")
    cks.append(chk(
        "S6-31-unbound-spare-piece-remains-untraced",
        not spare.get("glaze_batch"),
        "乙白第 3 片从未绑定批次：记录保留为未追溯；召回报告不含任何按颜色推断的来源"))

    # 落盘演示产物（供 CLI recall-demo / 人工复核）
    out_path = w.root / "recall_report.json"
    out_path.write_text(json.dumps(trace, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    w.log(f"召回处置结构化结果已写入 {out_path}")
    return cks
