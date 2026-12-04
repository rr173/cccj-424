"""领域模型与通用工具。

所有价格均为整数元（模拟用），颜色用稳定英文键 + 中文展示名。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Sequence, Tuple

# 两个指定颜色（申请顺序即客户给出的顺序）
BLUE = "blue"
WHITE = "white"
COLOR_CN: Dict[str, str] = {BLUE: "蓝", WHITE: "白"}

# 协调服务订单状态机
class OrderStatus:
    RECEIVED = "RECEIVED"            # 申请已受理，尚未开始本轮报价
    QUOTING = "QUOTING"              # 正在同轮收集报价
    RESERVING = "RESERVING"          # 已选定组合，正在逐片保留
    LOCKED = "LOCKED"                # 双片保留均成功，组合证据已锁定，尚未对外承诺
    PROMISED = "PROMISED"            # 已对客户作出双色整体承诺（不可单方改写）
    COMPLETED = "COMPLETED"          # 两份色片均确认实际寄出
    DECLINED = "DECLINED"            # 从未对外承诺：无可行组合 / 重试耗尽（明确结论）
    ABORTED_NO_PROMISE = "ABORTED_NO_PROMISE"  # 故障恢复时未承诺，双片全释放（明确结论）
    FULFILLMENT_FAILED = "FULFILLMENT_FAILED"  # 承诺后履约失败（明确结论）
    RECALL_INTERCEPTED = "RECALL_INTERCEPTED"  # 承诺后命中釉料召回，受影响片被拦截，订单不完成


TERMINAL_STATUSES = {
    OrderStatus.COMPLETED,
    OrderStatus.DECLINED,
    OrderStatus.ABORTED_NO_PROMISE,
    OrderStatus.FULFILLMENT_FAILED,
    OrderStatus.RECALL_INTERCEPTED,
}

# 客户可见视图：只有“双色整体已承诺”之后才能出现 committed；
# 任何中间态对客户都只显示“未决”，绝不把单一颜色当作已承诺。
def customer_view(status: str) -> str:
    if status == OrderStatus.COMPLETED:
        return "completed"
    if status == OrderStatus.PROMISED:
        return "committed_both"
    if status in (OrderStatus.DECLINED, OrderStatus.ABORTED_NO_PROMISE,
                  OrderStatus.FULFILLMENT_FAILED, OrderStatus.RECALL_INTERCEPTED):
        return "closed_with_conclusion"
    return "pending"


def color_cn(color: str) -> str:
    return COLOR_CN.get(color, color)


def combo_lex_key(names_in_color_order: Sequence[str]) -> Tuple[str, ...]:
    """同价时的工坊字典序键。

    使用工坊中文展示名的 Unicode 码位序（即中文字典序的确定性近似），
    按客户申请颜色顺序逐位比较。例：('甲','丁') < ('甲','乙')，
    因为 '丁' U+4E01 < '乙' U+4E59。
    """
    return tuple(names_in_color_order)


def choose_best_combo(candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按 (总价, 工坊字典序) 选最优组合。

    candidate 结构::

        {"total": int, "lex_key": [name_for_color0, name_for_color1],
         "lines": [{"color", "ws_addr", "ws_id", "name", "quote_id", "price"}, ...]}
    """
    if not candidates:
        raise ValueError("no candidates")
    return min(candidates, key=lambda c: (c["total"], tuple(c["lex_key"])))


def make_envelope(msg_type: str, frm: str, to: str,
                  payload: Dict[str, Any] | None = None,
                  msg_id: str | None = None,
                  corr: str | None = None,
                  tick: int = 0) -> Dict[str, Any]:
    """构造一条消息信封（纯 dict，便于 JSONL 审计与跨进程复用）。"""
    env: Dict[str, Any] = {
        "id": msg_id or f"m-{id(object())}",
        "type": msg_type,
        "frm": frm,
        "to": to,
        "tick": tick,
        "corr": corr,
        "payload": payload or {},
    }
    return env


@dataclass
class Check:
    """一条可判定的校验结论。"""
    check_id: str
    ok: bool
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return {"check_id": self.check_id, "ok": self.ok, "detail": self.detail}


def cn_money(n: int) -> str:
    return f"{n} 元"
