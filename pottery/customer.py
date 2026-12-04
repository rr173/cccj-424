"""模拟客户：只接收协调服务发出的明确通知，记录全部“可见结论”。"""
from __future__ import annotations

from typing import Any, Dict, List

from .bus import Actor, Bus


class RecordingCustomer(Actor):
    addr = "customer"

    def __init__(self, bus: Bus) -> None:
        super().__init__(bus)
        self.notices: List[Dict[str, Any]] = []

    def receive(self, env: Dict[str, Any]) -> None:
        if env["type"] == "customer_notice":
            self.notices.append(env["payload"])

    def notices_for(self, order_id: str) -> List[Dict[str, Any]]:
        return [n for n in self.notices if n.get("order_id") == order_id]

    def latest(self, order_id: str) -> Dict[str, Any] | None:
        ns = self.notices_for(order_id)
        return ns[-1] if ns else None
