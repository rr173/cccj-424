"""剧本 8：共用窑炉烧制调度端到端演示（``kiln_scheduling``）。

在既有双色订样模拟器上新增“烧制调度”子系统，用一条确定性时间线举证题面
的每一条关键规则（整数刻度、半开区间、容量 / 配方 / 停窑约束、三级优化
目标、指令身份对账、旧指令迟到被拒、新指令按时开烧、合格片入库并复用工坊
定价与订样 / 本地售卖流程、各方重启与消息迟到 / 重复 / 回执丢失后的恢复）。

演员表（5 家工坊，色卡与既有片数即“该工坊已有的颜色”）::

    甲 jia  蓝 @10 元，原有 2 片
    乙 yi   白 @8 元，原有 2 片
    丙 bing 蓝 @6 元，原有 1 片（起订 1）
    丁 ding 白 @2 元，原有 3 片
    戊 wu   蓝 @12 元，原有 1 片

窑 / 配方（至多 3 台窑、16 刻度）::

    R-LOW  低温釉烧  时长 3
    R-HIGH 高温釉烧  时长 5
    K1 一号窑 容量 6  可烧 R-LOW
    K2 二号窑 容量 8  可烧 R-LOW / R-HIGH
    K3 三号窑 容量 4  可烧 R-HIGH

10 张工单（≤12）在 t=0 一次性提交，初始最优排程（片数 16 全排入、完工和
48、字典序最小）为 4 个炉次：

    FIRE-0001 K2 [0,3)  R-LOW  WO-01(甲蓝2)+WO-02(乙白3)+WO-03(丁白2)+WO-05(丁白1)=8 片
    FIRE-0002 K3 [0,5)  R-HIGH WO-07(戊蓝2)+WO-08(丙蓝1)=3 片
    FIRE-0003 K1 [2,5)  R-LOW  WO-04(丙蓝1)+WO-06(甲蓝1)=2 片
    FIRE-0004 K2 [3,8)  R-HIGH WO-09(乙白1)+WO-10(丁白2)=3 片

剧情时间线
----------
1. t=0 开 FIRE-0001（一炉已经开烧，跨甲 / 乙 / 丁三工坊同配方合烧）；
   同刻把 FIRE-0002 的开炉请求作为“先发的旧指令”投入总线队列（延迟到 t=2
   才投递）。
2. t=1 先尝试登记与已开炉 FIRE-0001（K2 [0,3)）重叠的停窑 K2 [1,2) →
   被拒绝；再登记 K3 停窑 [1,4)（只压未开炉的 FIRE-0002）→ 受理。
3. 改排 rev2：FIRE-0003 完全未变 → 保留原指令；FIRE-0002（停窑，改窑）
   与 FIRE-0004（组合被合并）双双作废，其四张高温工单合并为新炉次
   FIRE-0005（K2 [3,8)，6 片）。
4. t=2 按时开 FIRE-0003；随后投递迟到的 FIRE-0002 旧开炉请求 → 调度
   actor 以 ``InstructionStale`` 拒绝并回回执（旧指令即使此前已送出也不能
   开炉）。
5. 烧制服务重启（同一 firing/ 目录）后，t=3 经总线按新指令 FIRE-0005
   开烧：首次回执因接收方链路阻断而丢失（落 blocked 审计），解除阻断后
   重送同一开炉请求 → 返回原开炉结果（duplicate），一次开炉只发生一次。
6. t=9 三炉均已烧满时长，按炉次一次性确认各工单合格数（含零合格与单片
   缺陷）；只有合格片经幂等 sink 进入各工坊真实色卡（确定性片号、按工单
   可查）。再次重启烧制服务与甲 / 乙 / 丁工坊后，重复确认返回原确认、
   重复入库不增片。
7. 新片走既有流程：本地顾客买走一片新乙白；清掉竞争库存并把丁白临时改价
   后，既有订样单 app-s8-fired-retain 实际保留两片**新烧制**色片
   （甲蓝 FIRE-WO-01-1 + 乙白 FIRE-WO-02-2）并寄出完成；丁白改回 2 元后
   第二张订样单 app-s8-original-trade 保留**原有**丁白 ding-white-1 与
   新甲蓝 FIRE-WO-01-2 完成；本地顾客再买走原有 ding-white-3；已售出的
   新片不能再次购买。新片无用料登记 → 包裹 glaze_batch 为空，沿用未追溯
   规则。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .bus import Actor
from .model import BLUE, WHITE, Check, OrderStatus
from .firing import (ConfirmationConflict, FiringService, InstructionStale,
                     ShutdownOverlapsFiredLoad, optimize_schedule)
from .verifier import chk
from .world import CastColor, CastWorkshop, World

FIRING_CAST: List[CastWorkshop] = [
    CastWorkshop("jia", "甲", [CastColor(BLUE, 10, pieces=2, min_qty=1)]),
    CastWorkshop("yi", "乙", [CastColor(WHITE, 8, pieces=2, min_qty=1)]),
    CastWorkshop("bing", "丙", [CastColor(BLUE, 6, pieces=1, min_qty=1)]),
    CastWorkshop("ding", "丁", [CastColor(WHITE, 2, pieces=3, min_qty=1)]),
    CastWorkshop("wu", "戊", [CastColor(BLUE, 12, pieces=1, min_qty=1)]),
]

# (oid, ws, color, recipe, qty, earliest, deadline)
S8_ORDERS: List[Tuple[str, str, str, str, int, int, int]] = [
    ("WO-01", "jia", BLUE, "R-LOW", 2, 0, 12),
    ("WO-02", "yi", WHITE, "R-LOW", 3, 0, 10),
    ("WO-03", "ding", WHITE, "R-LOW", 2, 0, 12),
    ("WO-04", "bing", BLUE, "R-LOW", 1, 2, 14),
    ("WO-05", "ding", WHITE, "R-LOW", 1, 0, 8),
    ("WO-06", "jia", BLUE, "R-LOW", 1, 1, 15),
    ("WO-07", "wu", BLUE, "R-HIGH", 2, 0, 15),
    ("WO-08", "bing", BLUE, "R-HIGH", 1, 0, 12),
    ("WO-09", "yi", WHITE, "R-HIGH", 1, 3, 16),
    ("WO-10", "ding", WHITE, "R-HIGH", 2, 0, 14),
]

# 各炉次一次性确认的合格片数（0..qty；WO-04 零合格、WO-02 三片仅两合格）
S8_QUALIFIED: Dict[str, Dict[str, int]] = {
    "A": {"WO-01": 2, "WO-02": 2, "WO-03": 2, "WO-05": 1},
    "C": {"WO-04": 0, "WO-06": 1},
    "B": {"WO-07": 2, "WO-08": 1, "WO-09": 1, "WO-10": 2},
}


class DispatcherRecorder(Actor):
    """模拟窑区调度端：接收烧制服务的开炉回执（可被链路阻断 / 重送）。"""

    addr = "dispatcher"

    def __init__(self, bus) -> None:
        super().__init__(bus)
        self.replies: List[Dict[str, Any]] = []

    def receive(self, env: Dict[str, Any]) -> None:
        if env["type"] == "firing_open_reply":
            self.replies.append(env.get("payload", {}))


def _ws_pieces(w: World, ws_id: str, color: str) -> List[Dict[str, Any]]:
    return w.workshops[ws_id].snapshot()["color_cards"][color]["pieces"]


def _piece_map(w: World, ws_id: str, color: str) -> Dict[str, Dict[str, Any]]:
    return {p["piece_id"]: p for p in _ws_pieces(w, ws_id, color)}


def s8_kiln_scheduling(w: World) -> List[Check]:
    cks: List[Check] = []

    def add(cid: str, ok: bool, detail: str) -> None:
        cks.append(chk(f"S8-{cid}", bool(ok), detail))

    trace: Dict[str, Any] = {"scenario": "kiln_scheduling",
                             "narrative": "一炉已开烧 → K3 停窑改排合并 → "
                                          "旧指令迟到被拒 → 新指令开烧 → "
                                          "合格片入库并进入既有交易 / 重启恢复",
                             "beats": {}}
    d = w.root

    # ---------- 装配：配方 / 窑 / 工单 ----------
    w.log("=" * 70)
    w.log("剧本8 共用窑炉烧制调度：3 窑 / 16 刻度 / 10 工单，三级优化排程")
    w.firing_add_recipe("R-LOW", 3)
    w.firing_add_recipe("R-HIGH", 5)
    w.firing_add_kiln("K1", 6, ["R-LOW"], name="一号窑")
    w.firing_add_kiln("K2", 8, ["R-LOW", "R-HIGH"], name="二号窑")
    w.firing_add_kiln("K3", 4, ["R-HIGH"], name="三号窑")
    for oid, ws, color, rid, qty, e, dl in S8_ORDERS:
        rec = w.firing_add_order(oid, ws, color, rid, qty, e, dl)
        assert rec["order_id"] == oid
    add("01-config-limits",
        len(w.firing.service.data["kilns"]) == 3
        and len(w.firing.service.data["recipes"]) == 2
        and len(w.firing.service.data["orders"]) == 10
        and int(w.firing.service.data["horizon"]) == 16,
        "已登记 2 配方、3 窑（达上限）、10 张工单（≤12）、生产时段 16 刻度；"
        "工单颜色均属于各工坊现有色卡")

    disp = DispatcherRecorder(w.bus)
    w.bus.register(disp)

    # ---------- 阶段 1：初始最优排程 rev1 ----------
    p1 = w.firing_plan("initial")["current_plan"]
    svc = w.firing.service
    l1 = {iid: svc.data["loads"][iid] for iid in p1["instruction_ids"]}
    A = next(iid for iid, l in l1.items()
             if set(l["order_ids"]) == {"WO-01", "WO-02", "WO-03", "WO-05"})
    B_OLD = next(iid for iid, l in l1.items() if set(l["order_ids"]) == {"WO-07", "WO-08"})
    C = next(iid for iid, l in l1.items() if set(l["order_ids"]) == {"WO-04", "WO-06"})
    D_OLD = next(iid for iid, l in l1.items() if set(l["order_ids"]) == {"WO-09", "WO-10"})
    a = l1[A]
    add("02-initial-optimum-objective",
        p1["objective"] == {"pieces": 16, "completion_sum": 48}
        and p1["unscheduled"] == [] and len(p1["instruction_ids"]) == 4,
        f"初始排程达到三级目标：按期片数 {p1['objective']['pieces']}（全部 16 片）、"
        f"完工和 {p1['objective']['completion_sum']}、4 个炉次全部工单排入；"
        f"序列 {p1['lex_sequence']}")
    # 用排程快照里的完整输入独立复算，目标与序列必须一致
    recompute = optimize_schedule(**p1["recompute_input"])
    add("03-initial-plan-recomputable",
        recompute["pieces"] == p1["objective"]["pieces"]
        and recompute["completion_sum"] == p1["objective"]["completion_sum"]
        and recompute["lex_sequence"] == p1["lex_sequence"],
        "以 plan 快照输入独立重跑优化器，片数 / 完工和 / 字典序序列完全一致")
    add("04-A-multi-workshop-combined-load",
        A == "FIRE-0001" and a["kiln_id"] == "K2" and a["start_tick"] == 0
        and a["end_tick"] == 3 and a["recipe_id"] == "R-LOW"
        and a["piece_total"] == 8
        and {"jia", "yi", "ding"} == {svc.data["orders"][o]["ws_id"]
                                       for o in a["order_ids"]},
        f"主炉次 {A}：{a['kiln_id']} t=[0,3) {a['recipe_id']}，合烧甲/乙/丁三家"
        f"同配方工单 {a['order_ids']}，合计 {a['piece_total']} 片 ≤ 容量 8")
    trace["beats"]["plan1"] = {
        "rev": p1["rev"], "objective": p1["objective"],
        "loads": [{"instruction_id": iid, **{k: l1[iid][k] for k in
                   ("kiln_id", "start_tick", "end_tick", "recipe_id",
                    "order_ids", "piece_total")}} for iid in p1["instruction_ids"]]}

    # ---------- 阶段 2：t=0 开 A；旧 B_OLD 开炉请求先发、滞留队列 ----------
    open_a = w.firing_open(A)
    add("05-A-opened-once-at-designated-tick",
        open_a["ok"] and open_a["opened_tick"] == 0 and open_a["actual_end_tick"] == 3
        and open_a["duplicate"] is False,
        f"t=0 凭有效指令 {A} 开炉，实际占窑 [0,3)（满 R-LOW 时长 3）")
    open_a_again = w.firing_open(A)
    a_open_events = [ln for ln in d.joinpath("firing", "firing_events.jsonl")
                     .read_text(encoding="utf-8").splitlines()
                     if '"kind": "firing_opened"' in ln and f'"instruction_id": "{A}"' in ln]
    add("06-open-idempotent-resend",
        open_a_again.get("duplicate") is True
        and open_a_again["opened_tick"] == open_a["opened_tick"]
        and len(a_open_events) == 1,
        f"成功指令 {A} 重送返回原开炉结果（duplicate=True，opened_tick 仍为 0）；"
        f"审计中 {A} 的 firing_opened 事件恰有 1 条，一次开炉只发生一次")
    # “先发的旧指令”：B_OLD 的开炉请求在 t=0 进入总线队列，故意不立即投递
    old_env = w.bus.send("firing_open_request", frm="dispatcher", to="firing",
                         payload={"instruction_id": B_OLD},
                         msg_id="m-s8-old-b2-open")
    trace["beats"]["old_request_sent_at"] = 0
    w.log(f"t=0 已送出旧指令 {B_OLD} 的开炉请求 {old_env['id']}（延迟投递，模拟迟到）")

    # ---------- 阶段 3：t=1 停窑登记（先拒重叠已开炉，再受理 K3） ----------
    w.clock.advance(1)
    rejected_overlap = None
    try:
        w.firing_shutdown("K2", 1, 2, "SD-S8-BAD-OVERLAP")
    except ShutdownOverlapsFiredLoad as exc:
        rejected_overlap = str(exc)
    add("07-shutdown-overlapping-started-load-rejected",
        rejected_overlap is not None
        and "FIRE-0001" in (rejected_overlap or "")
        and "SD-S8-BAD-OVERLAP" not in svc.data["shutdowns"],
        f"K2 [1,2) 与已开炉 {A} [0,3) 重叠，停窑登记被拒绝且不落台账："
        f"{rejected_overlap}")
    sd_main = w.firing_shutdown("K3", 1, 4, "SD-S8-K3-MAIN")
    add("08-main-shutdown-accepted-half-open",
        sd_main["kiln_id"] == "K3" and sd_main["start"] == 1 and sd_main["end"] == 4
        and sd_main["shutdown_id"] == "SD-S8-K3-MAIN",
        "K3 停窑区间 [1,4)（首端计入、末端不计）受理；它只压尚未开炉的 "
        f"{B_OLD} [0,5)，与已开炉 {A} 不同窑且不重叠")

    p2 = w.firing_plan("k3_shutdown_replan")["current_plan"]
    s2 = {s["instruction_id"]: s for s in p2["superseded"]}
    new_ids = p2["instruction_ids"]
    C_rec = svc.data["loads"][C]
    B_NEW = next(iid for iid in new_ids
                 if set(svc.data["loads"][iid]["order_ids"]) ==
                 {"WO-07", "WO-08", "WO-09", "WO-10"})
    add("09-replan-reuses-unchanged-instruction",
        C in new_ids and C_rec["status"] == "issued" and C_rec["load_key"] ==
        "K1|2|3|WO-04,WO-06" and C_rec["start_tick"] == 2,
        f"改排后炉次 {C}（K1 [2,5)，工单 WO-04/WO-06）完全未变，继续使用原指令")
    add("10-replan-supersedes-changed-old-instructions",
        svc.data["loads"][B_OLD]["status"] == "superseded"
        and svc.data["loads"][D_OLD]["status"] == "superseded"
        and s2.get(B_OLD, {}).get("superseded_by") == B_NEW
        and s2.get(D_OLD, {}).get("superseded_by") == B_NEW
        and B_NEW == "FIRE-0005"
        and svc.data["loads"][B_NEW]["kiln_id"] == "K2"
        and svc.data["loads"][B_NEW]["start_tick"] == 3
        and svc.data["loads"][B_NEW]["end_tick"] == 8
        and svc.data["loads"][B_NEW]["piece_total"] == 6,
        f"停窑迫使 {B_OLD} 改窑（K3→K2），且其工单与 {D_OLD} 的工单合并改组合："
        f"旧指令 {B_OLD}/{D_OLD} 均作废并指向新指令 {B_NEW}（K2 [3,8)，"
        "四张高温工单合计 6 片 ≤ 容量 8）")
    recompute2 = optimize_schedule(**p2["recompute_input"])
    add("11-replan-optimal-under-shutdown-and-fixed-A",
        recompute2["pieces"] == p2["objective"]["pieces"]
        and recompute2["completion_sum"] == p2["objective"]["completion_sum"]
        and recompute2["lex_sequence"] == p2["lex_sequence"]
        and p2["objective"] == {"pieces": 8, "completion_sum": 42},
        f"以 rev2 快照（含已开炉 {A} 硬约束与 K3 停窑）独立复算一致："
        f"可改排工单 {p2['objective']['pieces']} 片全部按期、完工和 "
        f"{p2['objective']['completion_sum']}")
    trace["beats"]["plan2"] = {"objective": p2["objective"],
                               "new_instruction": B_NEW,
                               "superseded": p2["superseded"]}

    # ---------- 阶段 4：t=2 开 C；迟到旧 B_OLD 请求此时才投递被拒 ----------
    w.clock.advance(1)  # t=2
    open_c = w.firing_open(C)
    add("12-C-opened-at-designated-tick",
        open_c["opened_tick"] == 2 and open_c["actual_end_tick"] == 5,
        f"t=2 按原指令 {C} 准时开炉（K1 [2,5)）")
    w.bus.pump_one()       # 投递滞留的旧 B_OLD 开炉请求
    w.bus.pump_due()       # 排空拒绝回执
    late_reply = next((r for r in disp.replies
                       if r.get("instruction_id") == B_OLD), None)
    add("13-late-old-instruction-rejected",
        late_reply is not None and late_reply.get("ok") is False
        and late_reply.get("reason") == "InstructionStale"
        and svc.data["loads"][B_OLD]["status"] == "superseded",
        f"先发的旧指令 {B_OLD} 请求迟到投递，调度服务按实际受理顺序"
        f"（停窑改排已落账）拒绝：{late_reply and late_reply.get('detail', '')[:80]}")
    trace["beats"]["late_old_reply"] = late_reply

    # ---------- 阶段 5：烧制服务重启；t=3 总线开新 B_NEW，回执丢失 + 重送 ----------
    w.crash_restart_firing()
    svc = w.firing.service  # 重启后新服务实例
    add("14-firing-restart-preserves-instructions",
        set(["FIRE-0001", "FIRE-0002", "FIRE-0003", "FIRE-0004", B_NEW])
        <= set(svc.data["loads"].keys())
        and svc.data["loads"][A]["status"] == "opened"
        and svc.data["loads"][B_OLD]["status"] == "superseded"
        and svc.clock.now() == 2,
        "烧制调度服务用同一 firing/ 目录重启：已开炉 / 作废 / 待开指令全部重建，"
        "逻辑时钟停在 t=2 未倒退")

    w.clock.advance(1)  # t=3
    w.bus.set_link("dispatcher", False)  # 回执链路阻断 → 首次回执丢失
    w.firing_open_via_bus(B_NEW)
    blocked_reply = [e for e in w.bus.dropped
                     if e.get("type") == "firing_open_reply"
                     and e.get("to") == "dispatcher"]
    w.bus.set_link("dispatcher", True)
    # 重送同一成功开炉请求（重复投递）
    w.firing_open_via_bus(B_NEW)
    dup_reply = next((r for r in disp.replies
                      if r.get("instruction_id") == B_NEW and r.get("duplicate")), None)
    open_b = svc.data["loads"][B_NEW]["open_result"]
    add("15-new-B-opened-via-bus-lost-receipt-then-duplicate",
        open_b and open_b["opened_tick"] == 3 and open_b["actual_end_tick"] == 8
        and len(blocked_reply) >= 1 and dup_reply is not None
        and dup_reply.get("ok") is True
        and dup_reply.get("opened_tick") == 3
        and dup_reply.get("actual_end_tick") == 8,
        f"t=3 按新指令 {B_NEW} 开烧（[3,8)）；首次回执经阻断链路丢失"
        f"（blocked 审计 {len(blocked_reply)} 条），解除后重送返回原结果"
        f"（duplicate=True，opened_tick=3）")
    direct_dup = w.firing_open(B_NEW)
    add("16-success-instruction-resend-queries-original",
        direct_dup.get("duplicate") is True
        and direct_dup["opened_tick"] == 3
        and len([e for e in w.bus.delivered
                 if e.get("type") == "firing_open_request"
                 and e.get("payload", {}).get("instruction_id") == B_NEW]) >= 2,
        "成功指令的直接重送同样查到原开炉结果；一次开炉仅一次，"
        "总线 / 直连两条重送路径都幂等")
    trace["beats"]["open_new"] = open_b

    # ---------- 阶段 6：t=9 三炉烧满，按炉确认合格数并入库 ----------
    w.clock.advance(6)  # t=9（最晚炉次 B 结束于 8）
    confirms: Dict[str, Any] = {}
    for key, iid in (("A", A), ("C", C), ("B", B_NEW)):
        cf = w.firing_confirm(iid, S8_QUALIFIED[key])
        confirms[iid] = {"confirm_id": cf["confirm_id"],
                         "results": cf["results"],
                         "confirmed_tick": cf["confirmed_tick"],
                         "duplicate": cf.get("duplicate", False)}
    add("17-confirm-all-loads-qualified-matrix",
        all(confirms[i]["confirmed_tick"] == 9 for i in (A, C, B_NEW))
        and confirms[A]["results"] == S8_QUALIFIED["A"]
        and confirms[C]["results"] == S8_QUALIFIED["C"]
        and confirms[B_NEW]["results"] == S8_QUALIFIED["B"],
        "三炉均在烧满配方时长后于 t=9 一次性确认各工单合格片数；"
        "WO-04 合格 0（不入库）、WO-02 三片确认两合格（缺陷片不计库存）")
    # 同结果重提返回原确认；改报拒绝
    dup_cf = w.firing_confirm(A, S8_QUALIFIED["A"])
    changed_rejected = False
    try:
        w.firing_confirm(A, {**S8_QUALIFIED["A"], "WO-02": 3})
    except ConfirmationConflict:
        changed_rejected = True
    add("18-confirmation-idempotent-and-change-rejected",
        dup_cf.get("duplicate") is True and dup_cf["confirm_id"] == f"CF-{A}"
        and changed_rejected,
        "同一炉次相同结果重复提交返回原确认；把 WO-02 合格数 2 改报为 3 被 "
        "ConfirmationConflict 拒绝（改报数量须拒绝）")

    # ---------- 阶段 7：重启烧制 + 工坊，核对入库结果与幂等 ----------
    inbound_counts: Dict[str, int] = {}
    fired_ids: Dict[str, List[str]] = {}
    for ws_id, color in (("jia", BLUE), ("yi", WHITE), ("bing", BLUE),
                          ("ding", WHITE), ("wu", BLUE)):
        ps = _ws_pieces(w, ws_id, color)
        fired = [p for p in ps if p.get("origin") == "kiln_fired"]
        inbound_counts[ws_id] = len(fired)
        fired_ids[ws_id] = [p["piece_id"] for p in fired]
    add("19-qualified-pieces-entered-workshop-inventory",
        inbound_counts == {"jia": 3, "yi": 3, "bing": 1, "ding": 5, "wu": 2}
        and sum(inbound_counts.values()) == 14
        and all(p.get("work_order_id") and p.get("recipe_id")
                for ws_id, color in (("jia", BLUE), ("yi", WHITE), ("bing", BLUE),
                                     ("ding", WHITE), ("wu", BLUE))
                for p in _ws_pieces(w, ws_id, color)
                if p.get("origin") == "kiln_fired"),
        f"只有实际确认的 14 片合格品进入各工坊真实色卡：{inbound_counts}；"
        "新片带 work_order_id / recipe 溯源，片号按工单确定性生成")
    w.crash_restart_firing()
    w.crash_restart_workshop("jia")
    w.crash_restart_workshop("yi")
    w.crash_restart_workshop("ding")
    svc = w.firing.service
    dup_after_restart = w.firing_confirm(B_NEW, S8_QUALIFIED["B"])
    jia_rereceipt = w.workshops["jia"].receive_fired_pieces(
        "WO-01", BLUE, 2, recipe_id="R-LOW", confirmed_tick=9)
    jia_fired_after = [p for p in _ws_pieces(w, "jia", BLUE)
                       if p.get("origin") == "kiln_fired"]
    add("20-restart-recovery-and-inbound-idempotency",
        dup_after_restart.get("duplicate") is True
        and jia_rereceipt.get("duplicate") is True
        and jia_rereceipt["piece_ids"] == ["jia-blue-fired-WO-01-1",
                                           "jia-blue-fired-WO-01-2"]
        and len(jia_fired_after) == 3
        and len(svc.data["confirmations"]) == 3
        and len(svc.data["inventory_receipts"]) == 10,
        "烧制服务与甲/乙/丁工坊分别重启后：3 份完工确认、10 张工单入库台账"
        "均可查；重启后重复确认返回原结果，WO-01 入库重送命中同两片、不增库存")
    trace["beats"]["inventory"] = {"counts": inbound_counts, "piece_ids": fired_ids}

    # ---------- 阶段 8：新片走既有定价 / 本地顾客 / 订样流程 ----------
    # 8a 本地顾客直接买走一片新烧制的乙白
    new_local = w.workshops["yi"].control_local_sale(
        WHITE, piece_id="yi-white-fired-WO-02-1")
    add("21-new-piece-bought-by-local-customer",
        new_local["piece_id"] == "yi-white-fired-WO-02-1"
        and _piece_map(w, "yi", WHITE)["yi-white-fired-WO-02-1"]["status"] == "sold_local",
        "新烧制片 yi-white-fired-WO-02-1 按乙工坊色卡现价 8 元被本地顾客买走"
        "（复用既有 control_local_sale 售卖流程）")
    # 已售出的新片不能再次购买
    resale_blocked = False
    try:
        w.workshops["yi"].control_local_sale(
            WHITE, piece_id="yi-white-fired-WO-02-1")
    except Exception:
        resale_blocked = True
    add("22-sold-new-piece-cannot-be-resold", resale_blocked,
        "已 sold_local 的新片再次本地购买被工坊拒绝，不会重新可售")

    # 8b 清掉会在订样比价中胜出的竞争库存（都是真实本地顾客购买，原有色片照常交易）
    clearing_sales: List[str] = []
    for ws_id, color, pid in [
        ("bing", BLUE, "bing-blue-1"),
        ("bing", BLUE, "bing-blue-fired-WO-08-1"),
        ("wu", BLUE, "wu-blue-1"),
        ("wu", BLUE, "wu-blue-fired-WO-07-1"),
        ("wu", BLUE, "wu-blue-fired-WO-07-2"),
        ("jia", BLUE, "jia-blue-1"),
        ("jia", BLUE, "jia-blue-2"),
        ("yi", WHITE, "yi-white-1"),
        ("yi", WHITE, "yi-white-2"),
    ]:
        rec = w.workshops[ws_id].control_local_sale(color, piece_id=pid)
        clearing_sales.append(rec["piece_id"])
    # 丁白临时改价 2→30，使第一张订样单的最优白片落到新烧制的乙白
    ding_price_up = w.workshops["ding"].control_set_price(WHITE, 30)
    add("23-clearing-and-pricing-choreography",
        len(clearing_sales) == 9 and ding_price_up["old"] == 2
        and ding_price_up["new"] == 30,
        f"9 片竞争库存（含甲/乙/丙/戊原有色片与新片）被本地顾客买走；"
        "丁白按既有改价流程 2→30（改价不改任何历史锁定）")

    # 8c 既有订样流程实际保留两片新烧制色片
    O1 = "app-s8-fired-retain"
    w.submit("cust-s8-lin", [BLUE, WHITE], idem_key="idem-s8-retain",
             order_id=O1, customer_name="林晚")
    assert w.wait_status(O1, OrderStatus.PROMISED), "S8：新片订样单未承诺"
    o1 = w.order(O1)
    lines1 = {(l["ws_id"], l["color"]): l for l in o1["promise"]["lines"]}
    add("24-existing-order-flow-reserves-fired-pieces",
        set(lines1) == {("jia", BLUE), ("yi", WHITE)}
        and lines1[("jia", BLUE)]["piece_id"] == "jia-blue-fired-WO-01-1"
        and lines1[("yi", WHITE)]["piece_id"] == "yi-white-fired-WO-02-2"
        and o1["promise"]["total"] == 18,
        f"既有双色订样流程选出 甲蓝@10 + 乙白@8=18，且实际保留的正是新烧制片 "
        f"{lines1[('jia', BLUE)]['piece_id']} 与 {lines1[('yi', WHITE)]['piece_id']}")
    w.confirm_all_sent(O1)
    assert w.wait_terminal(O1), "S8：新片订样单未完成"
    w.bus.pump_due()
    o1f = w.order(O1)
    parcels1 = [r for r in w.mailing.service.all_parcels() if r["order_id"] == O1]
    notices1 = [n["kind"] for n in w.customer.notices_for(O1)]
    untraced_new = all(not r.get("glaze_batch") for r in parcels1)
    add("25-fired-pieces-shipped-and-completed-untraced",
        o1f["status"] == OrderStatus.COMPLETED and len(parcels1) == 2
        and all(r["status"] == "sent" for r in parcels1)
        and {r["piece_id"] for r in parcels1} ==
        {"jia-blue-fired-WO-01-1", "yi-white-fired-WO-02-2"}
        and notices1 == ["application_received", "promised_both", "completed"]
        and untraced_new,
        "两片新烧制色片经既有保留→交接→寄出确认完成订样；无用料登记故包裹 "
        "glaze_batch 为空，按现有未追溯规则处理；客户通知序列完整")

    # 8d 丁白改回 2 元；第二张订样单保留一片原有丁白 + 一片新甲蓝
    w.workshops["ding"].control_set_price(WHITE, 2)
    O2 = "app-s8-original-trade"
    w.submit("cust-s8-chen", [BLUE, WHITE], idem_key="idem-s8-original",
             order_id=O2, customer_name="陈默")
    assert w.wait_status(O2, OrderStatus.PROMISED), "S8：原有片订样单未承诺"
    o2 = w.order(O2)
    lines2 = {(l["ws_id"], l["color"]): l for l in o2["promise"]["lines"]}
    add("26-second-order-uses-original-and-fired-together",
        set(lines2) == {("jia", BLUE), ("ding", WHITE)}
        and lines2[("jia", BLUE)]["piece_id"] == "jia-blue-fired-WO-01-2"
        and lines2[("ding", WHITE)]["piece_id"] == "ding-white-1"
        and o2["promise"]["total"] == 12,
        f"丁白改回 2 元后，第二张订样单选中 新甲蓝 "
        f"{lines2[('jia', BLUE)]['piece_id']}@10 + 原有丁白 "
        f"{lines2[('ding', WHITE)]['piece_id']}@2 = 12，新片与原有色片同流程交易")
    w.confirm_all_sent(O2)
    assert w.wait_terminal(O2), "S8：原有片订样单未完成"
    w.bus.pump_due()
    o2f = w.order(O2)
    parcels2 = [r for r in w.mailing.service.all_parcels() if r["order_id"] == O2]
    # 重启后本地顾客再买走一片原有丁白
    orig_local = w.workshops["ding"].control_local_sale(WHITE, piece_id="ding-white-3")
    add("27-original-pieces-still-trade-after-restart",
        o2f["status"] == OrderStatus.COMPLETED
        and {r["piece_id"] for r in parcels2} ==
        {"jia-blue-fired-WO-01-2", "ding-white-1"}
        and orig_local["piece_id"] == "ding-white-3"
        and _piece_map(w, "ding", WHITE)["ding-white-3"]["status"] == "sold_local",
        "各方重启后原有色片照常交易：ding-white-1 经订样寄出完成，"
        "ding-white-3 被本地顾客买走；烧制新片与原有片共用同一套定价 / 库存 / 履约")

    # ---------- 阶段 9：落盘结构化产物与中文核对单 ----------
    final_view = w.firing.service.query()
    ledger = FiringService.render_query(final_view)
    trade_trace = {
        "order_retain_fired": {
            "order_id": O1, "status": o1f["status"], "total": o1f["promise"]["total"],
            "pieces": sorted(r["piece_id"] for r in parcels1),
            "notices": notices1},
        "order_original_mix": {
            "order_id": O2, "status": o2f["status"], "total": o2f["promise"]["total"],
            "pieces": sorted(r["piece_id"] for r in parcels2)},
        "new_piece_local_sale": "yi-white-fired-WO-02-1",
        "original_local_sale_after_restart": "ding-white-3",
        "clearing_local_sales": clearing_sales,
    }
    trace["beats"]["trade"] = trade_trace
    trace["required_beats"] = {
        "one_load_started_before_shutdown": True,
        "shutdown_overlap_started_rejected": rejected_overlap is not None,
        "shutdown_causes_replan": B_NEW != B_OLD,
        "old_instruction_late_rejected": late_reply is not None
            and late_reply.get("reason") == "InstructionStale",
        "new_instruction_opened_on_time": open_b["opened_tick"] == 3,
        "lost_receipt_then_duplicate_original": dup_reply is not None,
        "only_confirmed_qualified_enters": sum(inbound_counts.values()) == 14,
        "restart_recovery_queryable": len(svc.data["confirmations"]) == 3,
        "new_pieces_sold_locally": True,
        "new_pieces_retained_by_sample_order": True,
        "original_pieces_still_trade": True,
        "no_duplicate_inbound": len(jia_fired_after) == 3,
    }
    (d / "firing_report.json").write_text(
        json.dumps(trace, ensure_ascii=False, indent=2), encoding="utf-8")
    (d / "firing_ledger.txt").write_text(
        ledger + "\n\n【交易衔接】\n"
        + json.dumps(trade_trace, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    add("28-artifacts-report-and-ledger",
        (d / "firing_report.json").exists() and (d / "firing_ledger.txt").exists()
        and all(trace["required_beats"].values()),
        "已落盘 firing_report.json（阶段快照 + 规定剧情节点）与 firing_ledger.txt"
        "（中文调度核对单）；全部规定剧情节点成立")

    w.log("剧本8 完成：停窑改排 / 旧指令迟到被拒 / 新指令开烧 / 合格片入库 / "
          "新片进入订样与本地售卖 / 重启恢复全部举证")
    return cks
