"""模拟世界装配与剧本驱动辅助。

一个 World 把协调服务、若干独立工坊、独立持久寄出端、模拟客户接在同一条
可故障的消息总线上，状态全部落在 ``root/<scenario>/`` 下的各自目录中
（协调器/工坊是原子 JSON + JSONL，寄出端是 SQLite）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .bus import Bus
from .coordinator import CoordinatorActor
from .customer import RecordingCustomer
from .firing import FiringActor
from .mailing import MailingActor
from .bank import BankActor
from .model import TERMINAL_STATUSES, OrderStatus
from .recall import RecallActor, batch_key, parse_batch_key
from .settlement import SettlementActor
from .store import Clock, JsonlLog, ensure_dir
from .workshop import WorkshopActor


@dataclass
class CastColor:
    color: str
    price: int
    pieces: int = 1
    min_qty: int = 1


@dataclass
class CastWorkshop:
    ws_id: str
    name: str
    colors: List[CastColor] = field(default_factory=list)


# 默认演员表：甲(蓝) / 乙(白) / 丙(蓝, 数量门槛) / 丁(白)
DEFAULT_CAST: List[CastWorkshop] = [
    CastWorkshop("jia", "甲", [CastColor("blue", 2, 1, 1)]),
    CastWorkshop("yi", "乙", [CastColor("white", 8, 1, 1)]),
    CastWorkshop("bing", "丙", [CastColor("blue", 3, 1, 2)]),  # 起订 2 片 → 单片申请不可选
    CastWorkshop("ding", "丁", [CastColor("white", 2, 1, 1)]),
]


class World:
    def __init__(self, root: Path | str, name: str,
                 cast: Optional[List[CastWorkshop]] = None,
                 verbose: bool = False,
                 quote_ttl: int = 12, poll_interval: int = 3,
                 max_rounds: int = 8) -> None:
        self.root = ensure_dir(Path(root) / name)
        self.name = name
        self.verbose = verbose
        self.clock = Clock(0)
        self.msg_log = JsonlLog(self.root / "messages.jsonl")
        self.bus = Bus(self.clock, self.msg_log)
        self.customer = RecordingCustomer(self.bus)
        self.bus.register(self.customer)

        self.mailing = MailingActor(self.bus, self.root / "mailing", self.clock)
        self.bus.register(self.mailing)

        # 釉料批次召回服务：独立持久台账（recall/），通过总线向寄出端同步范围
        self.recall = RecallActor(self.bus, self.root / "recall", self.clock)
        self.bus.register(self.recall)

        # 工坊货款结算服务（settlement/ 原子快照+审计）与独立持久银行接收端
        # （bank/bank.db SQLite）；二者各自独立目录、可分别重启对账。
        self.bank = BankActor(self.bus, self.root / "bank", self.clock)
        self.bus.register(self.bank)
        self.settlement = SettlementActor(self.bus, self.root / "settlement",
                                           self.clock)
        self.bus.register(self.settlement)

        # 共用窑炉烧制调度服务（firing/ 原子快照+审计）；合格品入库 sink 在
        # 各工坊 actor 建好后挂上（动态查找，工坊重启后仍指向新实例）。
        self.firing = FiringActor(self.bus, self.root / "firing", self.clock)
        self.bus.register(self.firing)

        self.cast = cast or DEFAULT_CAST
        self.quote_ttl = quote_ttl
        self.poll_interval = poll_interval
        self.max_rounds = max_rounds
        self.workshops: Dict[str, WorkshopActor] = {}
        self.registry: List[Dict[str, str]] = []
        for spec in self.cast:
            ws = WorkshopActor(self.bus, spec.ws_id, spec.name,
                               self.root / f"ws_{spec.ws_id}", self.clock)
            for c in spec.colors:
                ws.setup_color(c.color, c.price, pieces=c.pieces, min_qty=c.min_qty)
            self.bus.register(ws)
            self.workshops[spec.ws_id] = ws
            self.registry.append({"addr": f"ws_{spec.ws_id}", "id": spec.ws_id,
                                  "name": spec.name})

        self.coord = CoordinatorActor(self.bus, self.root / "coordinator",
                                      self.registry, self.clock,
                                      quote_ttl=quote_ttl,
                                      poll_interval=poll_interval,
                                      max_rounds=max_rounds)
        self.bus.register(self.coord)
        # 烧制确认后的合格片经此 sink 写入对应工坊的真实色卡库存
        self.firing.service.attach_inventory_sink(self._firing_inventory_sink)
        self.transcript: List[str] = []
        self.replay_injections: List[Dict[str, Any]] = []

    # ---------- 烧制调度 ----------
    def _firing_inventory_sink(self, req: Dict[str, Any]) -> Dict[str, Any]:
        ws = self.workshops[req["ws_id"]]
        return ws.receive_fired_pieces(
            req["order_id"], req["color"], int(req["qualified"]),
            recipe_id=req.get("recipe_id"),
            confirmed_tick=req.get("confirmed_tick"))

    def firing_service(self):
        return self.firing.service

    def firing_add_recipe(self, recipe_id: str, duration: int) -> Dict[str, Any]:
        return self.firing.service.add_recipe(recipe_id, duration)

    def firing_add_kiln(self, kiln_id: str, capacity: int,
                        recipes: List[str], name: Optional[str] = None) -> Dict[str, Any]:
        return self.firing.service.add_kiln(kiln_id, capacity, recipes, name=name)

    def firing_add_order(self, order_id: str, ws_id: str, color: str,
                         recipe_id: str, qty: int, earliest: int,
                         deadline: int) -> Dict[str, Any]:
        colors = list(self.workshops[ws_id].snapshot()["color_cards"].keys())
        return self.firing.service.add_order(
            order_id, ws_id, color, recipe_id, qty, earliest, deadline,
            workshop_colors=colors)

    def firing_shutdown(self, kiln_id: str, start: int, end: int,
                         shutdown_id: Optional[str] = None) -> Dict[str, Any]:
        return self.firing.service.register_shutdown(
            kiln_id, start, end, shutdown_id=shutdown_id)

    def firing_plan(self, reason: str = "operator_replan") -> Dict[str, Any]:
        return self.firing.service.replan(reason)

    def firing_open(self, instruction_id: str) -> Dict[str, Any]:
        return self.firing.service.open_firing(instruction_id)

    def firing_open_via_bus(self, instruction_id: str,
                            frm: str = "dispatcher") -> Dict[str, Any]:
        """经总线投递开炉请求并立即排空（回执由 FiringActor 回复 frm）。"""
        env = self.bus.send("firing_open_request", frm=frm, to="firing",
                            payload={"instruction_id": instruction_id})
        self.bus.pump_due()
        return env

    def firing_confirm(self, load_id: str, results: Dict[str, int]) -> Dict[str, Any]:
        return self.firing.service.confirm_load(load_id, results)

    def crash_restart_firing(self) -> Dict[str, Any]:
        """烧制调度服务进程重启：同一 firing/ 目录重建台账（指令/确认/入库不丢）。"""
        self.bus.unregister("firing")
        purged = self.bus.purge_addressed_to("firing", "firing_process_crash")
        f = FiringActor(self.bus, self.root / "firing", self.clock,
                         inventory_sink=self._firing_inventory_sink)
        self.bus.register(f)
        self.firing = f
        self.bus.pump_due()
        self.log(f"烧制调度服务已用同一状态目录重启（清除 {purged} 条在途消息）："
                 f"指令 {len(f.service.data['loads'])} 条、"
                 f"确认 {len(f.service.data['confirmations'])} 份持久保留")
        return {"purged": purged, "loads": len(f.service.data["loads"])}

    def crash_restart_workshop(self, ws_id: str) -> None:
        """单个工坊进程重启：同一 ws_<id>/ 状态目录重建色卡与库存。"""
        addr = f"ws_{ws_id}"
        self.bus.unregister(addr)
        self.bus.purge_addressed_to(addr, "workshop_process_crash")
        spec = next(s for s in self.cast if s.ws_id == ws_id)
        ws = WorkshopActor(self.bus, spec.ws_id, spec.name,
                           self.root / f"ws_{ws_id}", self.clock)
        self.bus.register(ws)
        self.workshops[ws_id] = ws
        self.bus.pump_due()
        self.log(f"工坊 {spec.name}({ws_id}) 已用同一状态目录重启："
                 f"色卡 / 新入窑片库存 / 保留台账重建")

    # ---------- 输出 ----------
    def log(self, msg: str) -> None:
        line = f"[t={self.clock.now():>3}] {msg}"
        self.transcript.append(line)
        if self.verbose:
            print(line, flush=True)

    # ---------- 驱动 ----------
    def pump_one(self) -> bool:
        return self.bus.pump_one()

    def wait_pred(self, pred: Callable[[], bool], max_iters: int = 6000) -> bool:
        for _ in range(max_iters):
            try:
                if pred():
                    return True
            except KeyError:
                pass
            if not self.bus.pump_one():
                nxt = self.bus.pending_future_tick()
                now = self.clock.now()
                if nxt is not None and nxt > now:
                    self.clock.advance(min(10, nxt - now))
                else:
                    self.clock.advance(1)
        return pred()

    def wait_status(self, oid: str, *statuses: str) -> bool:
        return self.wait_pred(
            lambda: self.coord.orders.get(oid, {}).get("status") in statuses)

    def wait_terminal(self, oid: str) -> bool:
        return self.wait_pred(
            lambda: self.coord.orders.get(oid, {}).get("status") in TERMINAL_STATUSES)

    def advance(self, n: int) -> None:
        self.clock.advance(n)
        self.bus.pump_due()

    def submit(self, customer_id: str, colors: List[str],
               idem_key: Optional[str] = None,
               order_id: Optional[str] = None,
               customer_name: Optional[str] = None) -> Dict[str, Any]:
        order = self.coord.submit(customer_id, colors, idem_key=idem_key,
                                  order_id=order_id, customer_name=customer_name)
        self.bus.pump_due()
        return order

    # ---------- 链路 ----------
    def set_workshop_links(self, up: bool) -> None:
        for reg in self.registry:
            self.bus.set_link(reg["addr"], up)
        self.log(f"工坊链路全部 {'恢复(up)' if up else '中断(down)'}")

    # ---------- 重放 ----------
    def replay_delivered(self, matcher: Callable[[Dict[str, Any]], bool]) -> Dict[str, Any]:
        """找到一条已投递的历史信封并注入其重复副本；返回原始信封。"""
        env = next(e for e in self.bus.delivered if matcher(e))
        copy = self.bus.replay(env)
        self.replay_injections.append({"new_id": copy["id"], "replay_of": copy.get("replay_of"),
                                       "type": copy["type"], "to": copy["to"]})
        self.log(f"注入旧回复重放：{copy['type']} 原信封 {env['id']} → {copy['to']} "
                 f"（重放副本 {copy['id']}）")
        return env

    # ---------- 崩溃 / 重启 ----------
    def crash_coord(self) -> None:
        self.bus.unregister("coord")
        purged = self.bus.purge_addressed_to("coord", "coordinator_process_crash")
        self.coord = None  # type: ignore[assignment]
        self.log(f"协调服务进程崩溃（注销 actor，清除 {purged} 条在途入站消息）")

    def restart_coord(self) -> Dict[str, Any]:
        coord = CoordinatorActor(self.bus, self.root / "coordinator",
                                 self.registry, self.clock,
                                 quote_ttl=self.quote_ttl,
                                 poll_interval=self.poll_interval,
                                 max_rounds=self.max_rounds)
        self.bus.register(coord)
        summary = coord.recover()
        self.coord = coord
        self.bus.pump_due()
        self.log(f"协调服务已用同一状态目录重启并恢复：{summary}")
        return summary

    def crash_restart_mailing(self) -> None:
        self.mailing.service.close()
        self.bus.unregister("mailing")
        m = MailingActor(self.bus, self.root / "mailing", self.clock)
        self.bus.register(m)
        self.mailing = m
        self.bus.pump_due()
        self.log("寄出接收端进程重启：同一 mail.db 重新打开，历史包裹持久保留")

    # ---------- 釉料批次追溯 ----------
    def register_glaze_batch(self, owner_ws_id: str, batch_no: str,
                             kind: Optional[str] = None,
                             sources: Optional[List[Dict[str, str]]] = None,
                             note: str = "") -> Dict[str, Any]:
        """在召回台账登记工坊釉料批次（原料/分装/混成）。"""
        return self.recall.service.register_batch(
            owner_ws_id, batch_no, kind=kind, sources=sources, note=note)

    def bind_glaze(self, ws_id: str, piece_id: str, batch_ref: Any) -> Dict[str, Any]:
        """把实际色片绑定到已登记批次，并把绑定镜像到工坊色卡记录。

        ``batch_ref`` 可以是 ``"ws::batch"`` 键或 ``{ws_id,batch_no}``。
        """
        if isinstance(batch_ref, str):
            owner, no = parse_batch_key(batch_ref)
            key = batch_ref
            ref = {"ws_id": owner, "batch_no": no, "key": key}
        else:
            owner = batch_ref["ws_id"]
            no = batch_ref["batch_no"]
            key = batch_key(owner, no)
            ref = {"ws_id": owner, "batch_no": no, "key": key}
        rec = self.recall.service.bind_piece(ws_id, piece_id, key)
        ws = self.workshops[ws_id]
        ws.attach_glaze(piece_id, ref)
        return rec

    def crash_restart_recall(self) -> Dict[str, Any]:
        """召回服务进程重启：用同一 recall/ 目录重建台账与 actor 并对账同步。"""
        self.bus.unregister("recall")
        r = RecallActor(self.bus, self.root / "recall", self.clock)
        self.bus.register(r)
        self.recall = r
        ids = r.reconcile()
        self.bus.pump_due()
        self.log(f"召回服务已用同一状态目录重启；重新同步生效召回范围：{ids}")
        return {"resynced": ids}

    # ---------- 工坊货款结算 / 独立银行 ----------
    def ingest_settlement(self) -> Dict[str, Any]:
        """从独立寄出端 mail.db 把全部已确认寄出包裹确认为结算收入（幂等）。"""
        summary = self.settlement.service.ingest_mailing(
            self.mailing.service.all_parcels())
        self.log(f"结算收入入账：新增 {summary['new_revenue_count']} 笔 "
                 f"{summary['new_revenue_amount']} 元，跳过已入账 "
                 f"{summary['skipped_existing']} 笔")
        return summary

    def settle_refund(self, refund_id: str, parcel_id: str,
                       amount: int) -> Dict[str, Any]:
        return self.settlement.service.register_refund(refund_id, parcel_id, amount)

    def settle_payment(self, payment_id: str, ws_id: str, cap: int) -> Dict[str, Any]:
        return self.settlement.service.schedule_payment(payment_id, ws_id, cap)

    def dispatch_payment_to_bank(self, payment_id: str) -> Dict[str, Any]:
        """经总线把已固定的付款安排下发给独立银行（回执可能被链路阻断/丢失）。"""
        env = self.settlement.dispatch_to_bank(payment_id)
        self.bus.pump_due()
        return env

    def reconcile_settlement_via_bus(self) -> List[str]:
        """通信恢复后经总线向银行查询全部在途付款并落账。"""
        ids = self.settlement.reconcile_via_bus()
        self.bus.pump_due()
        return ids

    def reconcile_settlement_from_bank_db(self) -> List[str]:
        """直读 bank.db 对账（与 CLI settle reconcile 同路径）。"""
        return self.settlement.service.reconcile_from_bank(self.bank.service)

    def fund_bank(self, amount: int, note: str = "operator_topup") -> Dict[str, Any]:
        return self.bank.service.fund(amount, note)

    def crash_restart_bank(self) -> None:
        """银行接收端进程重启：同一 bank.db 重开，账户与付款结果持久保留。"""
        self.bank.service.close()
        self.bus.unregister("bank")
        b = BankActor(self.bus, self.root / "bank", self.clock)
        self.bus.register(b)
        self.bank = b
        self.bus.pump_due()
        self.log("银行接收端进程重启：同一 bank.db 重新打开，付款编号与最终出款保留")

    def crash_restart_settlement(self) -> None:
        """结算服务进程重启：同一 settlement/ 快照重建台账（在途安排不丢）。"""
        self.bus.unregister("settlement")
        s = SettlementActor(self.bus, self.root / "settlement", self.clock)
        self.bus.register(s)
        self.settlement = s
        self.bus.pump_due()
        self.log("货款结算服务已用同一状态目录重启：收入/退款/付款安排与抵扣台账重建")

    # ---------- 邮政确认辅助 ----------
    def wait_parcels_received(self, oid: str, expect: int = 2) -> None:
        self.wait_pred(lambda: len(self.mailing.service.order_status(oid)["parcels"]) >= expect)

    def confirm_all_sent(self, oid: str) -> List[str]:
        self.wait_parcels_received(oid)
        st = self.mailing.service.order_status(oid)
        ids: List[str] = []
        for color, info in st["parcels"].items():
            if info["status"] != "sent":
                self.mailing.control_confirm(info["parcel_id"])
                ids.append(info["parcel_id"])
                self.log(f"邮政模拟确认实际寄出：{info['parcel_id']}（{color_cn_safe(color)}）")
        self.bus.pump_due()
        return ids

    def order(self, oid: str) -> Dict[str, Any]:
        return self.coord.orders[oid]


def color_cn_safe(color: str) -> str:
    from .model import color_cn
    return color_cn(color)
