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
from .mailing import MailingActor
from .model import TERMINAL_STATUSES, OrderStatus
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
        self.transcript: List[str] = []
        self.replay_injections: List[Dict[str, Any]] = []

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
               order_id: Optional[str] = None) -> Dict[str, Any]:
        order = self.coord.submit(customer_id, colors, idem_key=idem_key,
                                  order_id=order_id)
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
