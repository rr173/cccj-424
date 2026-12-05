"""共用窑炉烧制调度服务（第 8 个模拟子系统）。

多家陶艺工坊共用至多三台窑；工坊提交待烧色片工单，调度员登记停窑区间、
改排尚未开炉的工单，并依据“从排程取得且当前有效的开炉指令”在指定整数
刻度开炉；烧制结束后按炉次一次确认各工单合格片数，只有实际确认的合格片
才进入所属工坊的真实色片库存（复用工坊既有的定价 / 本地顾客 / 订样流程）。

领域规则（对应题面）
--------------------
* 一次模拟有固定生产时段 ``horizon``（默认 16 个整数刻度，区间半开
  ``[start, end)``：首端计入、末端不计入；最迟完工时刻允许恰好到期）。
* 每台窑有容量、可烧配方；每种配方有固定烧制时长。支持至多 3 台窑、
  至多 12 张尚未开炉的工单。
* 工单记录：唯一编号、工坊、该工坊已有颜色快照、配方、正整数片数、
  最早开烧时刻、最迟完工时刻。同一工单必须整批同炉；同一炉可合烧
  不同工坊的同配方工单；合计片数 ≤ 窑容量；烧制区间不得与同窑其他
  炉次或停窑区间重叠。
* 排程优化目标（字典序）：
  1. 按期排入的色片总数（片数，按工单 qty 计）最大；
  2. 这些工单完工时刻之和（每张工单按其炉次完工时刻计一次）最小；
  3. 取按 ``(开炉时刻, 窑编号)`` 排列的炉次序列字典序最小者；
     每个炉次的比较键为 ``(开炉时刻, 窑编号, 排序后的工单编号元组)``。
* 已开炉次的成员 / 窑 / 实际开烧时间固定，作为后续排程的硬约束；
  时间推进后只安排 ``start >= now`` 的时段；时钟单调，重启不倒退。
* 登记停窑区间若与**已开炉次**烧制区间重叠，一律拒绝（不写台账）。
* 每次改排生成新的排程版本与指令身份对账：完全未变的炉次保留原指令；
  改期 / 改窑 / 改工单组合 / 被撤下的旧指令标记 ``superseded``，
  即使此前已送出（消息迟到 / 重放）也不能开炉。
* 一次开炉仅一次：成功指令的重复开炉请求返回原结果（幂等）；
  开炉请求 / 回执可经总线延迟、阻断、重放，服务状态全部持久化。
* 完工确认按炉次一次性提交各工单合格数（0..qty）；同结果重提返回原
  确认，改报数量抛 :class:`ConfirmationConflict`。确认后经可注入的
  ``inventory_sink`` 把合格品写入工坊色卡（按工单确定性编号、幂等）；
  确认 / 入库重送 / 重启均不重复增加可售库存。没有用料登记的新片
  ``glaze_batch`` 为空，沿用既有“未追溯”规则。

持久化：``firing/firing_state.json`` 原子快照 + ``firing_events.jsonl``
审计；核心 :class:`FiringService` 与传输无关（CLI / actor / 剧本 / 测试共用），
总线上的 :class:`FiringActor` 只负责 ``firing_open_request(_reply)`` 等消息。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .bus import Actor, Bus
from .store import Clock, DurableState

FIRING_ADDR = "firing"

MAX_KILNS = 3
DEFAULT_HORIZON = 16
MAX_PENDING_ORDERS = 12

# 指令 / 炉次状态
LOAD_ISSUED = "issued"            # 已在当前排程中取得指令，尚未开炉
LOAD_OPENED = "opened"            # 已凭有效指令实际开炉（成员/窑/时间固定）
LOAD_SUPERSEDED = "superseded"    # 改排后被新排程替换（旧指令永久失效）
LOAD_WITHDRAWN = "withdrawn"      # 被调度员撤下（预留）

# 工单生命周期
ORDER_PENDING = "pending"         # 已登记，尚未进入当前有效炉次
ORDER_SCHEDULED = "scheduled"     # 已在当前有效指令中，尚未开炉
ORDER_FIRING = "firing"           # 所在炉次已开烧
ORDER_CONFIRMED = "confirmed"     # 所在炉次已确认合格数


class FiringError(RuntimeError):
    """烧制调度通用错误。"""


class KilnLimitError(FiringError):
    """窑数量超过上限（至多 3 台）。"""


class UnknownKiln(FiringError):
    pass


class UnknownRecipe(FiringError):
    pass


class UnknownOrder(FiringError):
    pass


class UnknownInstruction(FiringError):
    pass


class KilnIdConflict(FiringError):
    pass


class RecipeIdConflict(FiringError):
    pass


class OrderIdConflict(FiringError):
    pass


class ColorNotInWorkshop(FiringError):
    pass


class InvalidOrder(FiringError):
    pass


class ShutdownOverlapsFiredLoad(FiringError):
    """新停窑区间与已开炉次重叠，登记被拒绝。"""


class InstructionStale(FiringError):
    """指令已被改排替换 / 撤下，不能再开炉。"""


class WrongOpenTick(FiringError):
    """开炉时刻与指令指定时刻不一致。"""


class FiringNotStarted(FiringError):
    pass


class FiringNotFinished(FiringError):
    pass


class InvalidConfirmation(FiringError):
    pass


class ConfirmationConflict(FiringError):
    """同一炉次重复确认但合格数量与原确认不同。"""


# ---------------------------------------------------------------------------
# 纯领域工具
# ---------------------------------------------------------------------------

def is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def half_open_overlap(a0: int, a1: int, b0: int, b1: int) -> bool:
    """半开区间 ``[a0,a1)`` 与 ``[b0,b1)`` 是否重叠（首端计入、末端不计）。"""
    return max(a0, b0) < min(a1, b1)


def tick_bits(start: int, end: int) -> int:
    """把 ``[start,end)`` 编码成整数掩码（位 t 表示刻度 t 被占用）。"""
    return ((1 << (end - start)) - 1) << start


def optimize_schedule(*, horizon: int,
                      kilns: Dict[str, Dict[str, Any]],
                      recipes: Dict[str, Dict[str, Any]],
                      shutdowns: List[Dict[str, Any]],
                      fixed_loads: List[Dict[str, Any]],
                      orders: List[Dict[str, Any]],
                      now: int) -> Dict[str, Any]:
    """求题面字典序最优排程（扫描序分支限界 DFS；规模 ≤12 单 / 3 窑 / 16 刻）。

    搜索顺序与字典序裁决顺序一致：外层整数刻度 ``t``（只排 ``t >= now``），
    内层按窑编号排序的窑 ``k``；每个槽位 ``(t,k)`` 决定不开炉或开一个同配方、
    整批、不超容量、满足各工单 earliest/deadline、且不与停窑 / 已开炉占用
    重叠的炉次。每个排程在该扫描树上只有唯一路径，因此枚举完整且不重复。

    全局 incumbent 为当前最优键 ``(-按期片数, 完工和, 有序炉次键序列)``。
    节点处用安全界剪枝：

    * 片数上界 = 已排片数 + 剩余工单全部片数；小于最优片数则剪；
    * 完工和下界 = 已累积完工和 + Σ_剩余工单 ``max(t, earliest)+配方时长``；
      当片数上界恰等于最优片数且完工下界严格大于最优完工和时剪；
    * 扫描序中已选炉次键构成最终序列的**前缀**；当数值目标至多能打平
      incumbent（片数上界=最优片数且完工下界=最优完工和）时，若该前缀
      已在首个差异处字典序大于 incumbent 序列（或 incumbent 序列是其
      真前缀），则该子树不可能产出更优序列，剪枝。

    分支按 ``(-片数, 完工贡献, 字典序键)`` 排序以尽早取得强 incumbent。
    该引擎与一个无剪枝记忆化 DP 在 120 组随机小实例（n≤7、多配方 / 多窑 /
    停窑 / 数量与时间窗）上结果完全一致（见 tests/test_firing.py 的差分测试）。
    """
    kiln_ids = sorted(kilns.keys())
    k_count = len(kiln_ids)
    kiln_caps = {k: int(kilns[k]["capacity"]) for k in kiln_ids}
    kiln_recipes = {k: {str(r) for r in kilns[k].get("recipes", [])} for k in kiln_ids}
    durations = {r: int(rcp["duration"]) for r, rcp in recipes.items()}

    # 每窑不可用刻度位掩码：停窑区间 + 已开炉次（硬约束）
    blocked = {k: 0 for k in kiln_ids}
    for sd in shutdowns:
        if sd["kiln_id"] in blocked:
            blocked[sd["kiln_id"]] |= tick_bits(int(sd["start"]), int(sd["end"]))
    for fl in fixed_loads:
        if fl["kiln_id"] in blocked:
            s, d = int(fl["start"]), int(fl["duration"])
            blocked[fl["kiln_id"]] |= tick_bits(s, s + d)

    olist = sorted(orders, key=lambda o: str(o["order_id"]))
    n = len(olist)
    qty = [int(o["qty"]) for o in olist]
    earliest = [int(o["earliest"]) for o in olist]
    deadline = [int(o["deadline"]) for o in olist]
    recipe_of = [str(o["recipe_id"]) for o in olist]
    id_list = [str(o["order_id"]) for o in olist]
    full_mask = (1 << n) - 1

    recipe_mask: Dict[str, int] = {}
    for i, rid in enumerate(recipe_of):
        recipe_mask[rid] = recipe_mask.get(rid, 0) | (1 << i)

    # slot_actions[(t, ki)]：该槽位全部可行炉次动作
    # 动作 = (member_mask, qty, duration, oids_sorted, comp_add, lex_key)
    slot_actions: Dict[Tuple[int, int], List[Tuple[Any, ...]]] = {}
    for t in range(horizon):
        for ki, k in enumerate(kiln_ids):
            actions: List[Tuple[Any, ...]] = []
            if t >= int(now):
                for rid, rmask in recipe_mask.items():
                    d = durations.get(rid)
                    if d is None or d <= 0 or rid not in kiln_recipes[k]:
                        continue
                    if blocked[k] & tick_bits(t, t + d):
                        continue  # 整段与停窑 / 已开炉重叠
                    cap = kiln_caps[k]
                    sub = rmask
                    while sub:  # 枚举该配方工单的所有非空子集
                        q = 0
                        e_max = 0
                        d_min = horizon
                        members: List[int] = []
                        biter = sub
                        while biter:
                            b = biter & -biter
                            j = b.bit_length() - 1
                            members.append(j)
                            q += qty[j]
                            e_max = max(e_max, earliest[j])
                            d_min = min(d_min, deadline[j])
                            biter ^= b
                        if q <= cap and t >= e_max and t + d <= d_min:
                            oids = tuple(sorted(id_list[j] for j in members))
                            lex_key = (t, k, oids)
                            actions.append((sub, q, d, oids,
                                            len(members) * (t + d), lex_key))
                        sub = (sub - 1) & rmask
            actions.sort(key=lambda a: (-a[1], a[4], a[5]))
            slot_actions[(t, ki)] = actions

    best_key: Optional[Tuple[Any, ...]] = None
    best_seq: Tuple[Tuple[Any, ...], ...] = ()
    nodes = 0

    def lex_prefix_worse(seq: Tuple[Tuple[Any, ...], ...],
                         bseq: Tuple[Tuple[Any, ...], ...]) -> bool:
        """已选前缀 seq 是否在字典序上已确定劣于 incumbent 完整序列 bseq。"""
        for a, b in zip(seq, bseq):
            if a < b:
                return False
            if a > b:
                return True
        return len(seq) > len(bseq)  # bseq 是 seq 真前缀 → bseq 更短更小

    def dfs(t: int, ki: int, rem: int, busy: Tuple[int, ...],
            seq: Tuple[Tuple[Any, ...], ...], pieces: int, comp: int) -> None:
        nonlocal best_key, best_seq, nodes
        nodes += 1
        key = (-pieces, comp, seq)
        if best_key is None or key < best_key:
            best_key = key
            best_seq = seq

        bp = -best_key[0]
        bc = int(best_key[1])
        # 剩余工单（rem 位为 1 = 尚未排入）的片数上界与完工和下界
        rem_qty = 0
        comp_lb = 0
        x = rem
        while x:
            b = x & -x
            j = b.bit_length() - 1
            x ^= b
            rem_qty += qty[j]
            comp_lb += max(t, earliest[j]) + durations[recipe_of[j]]
        p_max = pieces + rem_qty
        c_min = comp + comp_lb
        if p_max < bp:
            return
        if p_max == bp and c_min > bc:
            return
        if p_max == bp and c_min == bc and lex_prefix_worse(seq, best_seq):
            return

        if t >= horizon:
            return
        if ki >= k_count:
            dfs(t + 1, 0, rem,
                tuple(b if b > t + 1 else 0 for b in busy), seq, pieces, comp)
            return
        k = kiln_ids[ki]
        busy_n = tuple(b if b > t else 0 for b in busy)  # 过期末端归一化
        if busy_n[ki] <= t:  # 该窑当前空闲
            for m_mask, q, d, oids, comp_add, lex_key in slot_actions.get((t, ki), []):
                if (m_mask & rem) != m_mask:
                    continue  # 成员含已排入工单
                new_busy = list(busy_n)
                new_busy[ki] = t + d
                dfs(t, ki + 1, rem ^ m_mask, tuple(new_busy),
                    seq + (lex_key,), pieces + q, comp + comp_add)
        # 该槽位不开炉，进入同刻度下一窑
        dfs(t, ki + 1, rem, busy_n, seq, pieces, comp)

    dfs(0, 0, full_mask, tuple(0 for _ in kiln_ids), (), 0, 0)
    assert best_key is not None
    pieces = int(-best_key[0])
    comp_sum = int(best_key[1])
    seq = best_seq

    id_to_idx = {oid: i for i, oid in enumerate(id_list)}
    loads_out: List[Dict[str, Any]] = []
    covered = 0
    for key in seq:
        s, k, oids = int(key[0]), str(key[1]), tuple(key[2])
        rid = recipe_of[id_to_idx[oids[0]]]  # 同炉工单同配方
        d = durations[rid]
        m_mask = 0
        q = 0
        for oid in oids:
            i = id_to_idx[oid]
            m_mask |= 1 << i
            q += qty[i]
        covered |= m_mask
        loads_out.append({
            "kiln_id": k, "recipe_id": rid,
            "start": s, "end": s + d, "duration": d,
            "order_ids": list(oids), "qty": q, "completion": s + d,
            "load_key": f"{k}|{s}|{d}|{','.join(oids)}",
        })
    unscheduled = [id_list[i] for i in range(n) if not (covered & (1 << i))]
    lex_out = [[int(k[0]), str(k[1]), list(k[2])] for k in seq]
    return {
        "loads": loads_out,
        "unscheduled": unscheduled,
        "pieces": pieces,
        "completion_sum": comp_sum,
        "lex_sequence": lex_out,
        "search_nodes": nodes,
    }


# ---------------------------------------------------------------------------
# 持久化领域服务
# ---------------------------------------------------------------------------

InventorySink = Callable[[Dict[str, Any]], Dict[str, Any]]


class FiringService:
    """烧制调度台账核心（原子快照 + JSONL 审计；与传输无关）。"""

    def __init__(self, state_dir: Path | str, clock: Optional[Clock] = None,
                 inventory_sink: Optional[InventorySink] = None) -> None:
        self.dir = Path(state_dir)
        self.clock = clock or Clock()
        self.inventory_sink: Optional[InventorySink] = inventory_sink
        self.store = DurableState(self.dir, "firing_state.json",
                                  log_name="firing_events.jsonl")
        d = self.store.data
        d.setdefault("horizon", DEFAULT_HORIZON)
        d.setdefault("tick", 0)
        d.setdefault("seq", 0)
        d.setdefault("kilns", {})           # kid -> kiln
        d.setdefault("recipes", {})         # rid -> recipe
        d.setdefault("shutdowns", {})       # sd_id -> interval
        d.setdefault("orders", {})          # oid -> order
        d.setdefault("loads", {})           # instruction_id -> load record
        d.setdefault("instructions_seq", 0)
        d.setdefault("shutdown_seq", 0)
        d.setdefault("plan_rev", 0)
        d.setdefault("current_plan", None)
        d.setdefault("confirmations", {})   # load_id -> confirmation
        d.setdefault("inventory_receipts", {})  # wo_id -> receipt
        self.store.save()

    # ---------- 基础 ----------
    @property
    def data(self) -> Dict[str, Any]:
        return self.store.data

    def now(self) -> int:
        return self.clock.now()

    def _next_seq(self) -> int:
        self.data["seq"] = int(self.data.get("seq", 0)) + 1
        return self.data["seq"]

    def _save_event(self, kind: str, **detail: Any) -> Dict[str, Any]:
        detail.setdefault("tick", self.clock.now())
        rec = self.store.event(kind, seq=self._next_seq(), **detail)
        self.data["tick"] = self.clock.now()
        self.store.save()
        return rec

    def attach_inventory_sink(self, sink: InventorySink) -> None:
        self.inventory_sink = sink

    def advance_time(self, n: int = 0, to: Optional[int] = None) -> int:
        """推进逻辑刻度（单调；``Clock.set`` 取 max，重启 / 重设都不会倒退）。"""
        if to is not None:
            self.clock.set(int(to))
        else:
            self.clock.advance(int(n))
        self.data["tick"] = self.clock.now()
        self._save_event("clock_advanced", tick=self.clock.now(),
                         advance_to=self.clock.now())
        return self.clock.now()

    # ---------- 配置：时段 / 配方 / 窑 ----------
    def configure_horizon(self, horizon: int) -> int:
        if not is_int(horizon) or horizon < 1:
            raise FiringError(f"生产时段刻度数必须是正整数，收到 {horizon!r}")
        self.data["horizon"] = horizon
        self._save_event("horizon_configured", horizon=horizon)
        return horizon

    def add_recipe(self, recipe_id: str, duration: int) -> Dict[str, Any]:
        recipe_id = str(recipe_id).strip()
        if not recipe_id:
            raise FiringError("配方编号不能为空")
        if not is_int(duration) or duration <= 0:
            raise FiringError(f"配方 {recipe_id} 的烧制时长必须是正整数，收到 {duration!r}")
        existing = self.data["recipes"].get(recipe_id)
        if existing is not None:
            if int(existing["duration"]) == duration:
                return {**existing, "duplicate": True}
            raise RecipeIdConflict(
                f"配方编号 {recipe_id} 已登记时长 {existing['duration']}，"
                f"不能改为 {duration}（同号异内容冲突）")
        rec = {"recipe_id": recipe_id, "duration": duration,
               "registered_tick": self.clock.now()}
        self.data["recipes"][recipe_id] = rec
        self._save_event("recipe_registered", recipe_id=recipe_id, duration=duration)
        return rec

    def add_kiln(self, kiln_id: str, capacity: int, recipes: List[str],
                 name: Optional[str] = None) -> Dict[str, Any]:
        kiln_id = str(kiln_id).strip()
        if not kiln_id:
            raise FiringError("窑编号不能为空")
        if not is_int(capacity) or capacity <= 0:
            raise FiringError(f"窑 {kiln_id} 容量必须是正整数，收到 {capacity!r}")
        rids = [str(r).strip() for r in (recipes or []) if str(r).strip()]
        if not rids:
            raise FiringError(f"窑 {kiln_id} 必须登记至少一个可烧配方")
        missing = [r for r in rids if r not in self.data["recipes"]]
        if missing:
            raise UnknownRecipe(f"窑 {kiln_id} 引用了未登记配方：{missing}")
        existing = self.data["kilns"].get(kiln_id)
        spec = {"kiln_id": kiln_id, "name": name or kiln_id,
                "capacity": capacity, "recipes": rids,
                "registered_tick": self.clock.now()}
        if existing is not None:
            if (int(existing["capacity"]) == capacity
                    and sorted(existing["recipes"]) == sorted(rids)):
                return {**existing, "duplicate": True}
            raise KilnIdConflict(f"窑编号 {kiln_id} 已登记不同配置，不能重复登记为新窑")
        if len(self.data["kilns"]) >= MAX_KILNS:
            raise KilnLimitError(f"至多支持 {MAX_KILNS} 台窑，已登记 "
                                 f"{len(self.data['kilns'])} 台")
        self.data["kilns"][kiln_id] = spec
        self._save_event("kiln_registered", kiln_id=kiln_id, name=spec["name"],
                         capacity=capacity, recipes=rids)
        return spec

    # ---------- 工单 ----------
    def add_order(self, order_id: str, ws_id: str, color: str, recipe_id: str,
                  qty: int, earliest: int, deadline: int,
                  workshop_colors: Optional[List[str]] = None) -> Dict[str, Any]:
        order_id = str(order_id).strip()
        ws_id = str(ws_id).strip()
        color = str(color).strip()
        recipe_id = str(recipe_id).strip()
        if not order_id:
            raise InvalidOrder("工单编号不能为空")
        if not ws_id:
            raise InvalidOrder("工单必须指定工坊")
        if not color:
            raise InvalidOrder("工单必须指定颜色")
        if recipe_id not in self.data["recipes"]:
            raise UnknownRecipe(f"工单 {order_id} 的配方 {recipe_id} 未登记")
        if not is_int(qty) or qty <= 0:
            raise InvalidOrder(f"工单 {order_id} 片数必须是正整数，收到 {qty!r}")
        horizon = int(self.data["horizon"])
        if not (is_int(earliest) and is_int(deadline)):
            raise InvalidOrder(f"工单 {order_id} 的时刻必须是整数刻度")
        if not (0 <= earliest <= deadline <= horizon):
            raise InvalidOrder(
                f"工单 {order_id} 时间窗非法：earliest={earliest}, deadline={deadline}，"
                f"生产时段为 [0,{horizon}]，且要求 earliest ≤ deadline（到期允许恰好）")
        if workshop_colors is not None and color not in [str(c) for c in workshop_colors]:
            raise ColorNotInWorkshop(
                f"工单 {order_id} 的颜色 {color} 不在工坊 {ws_id} 现有色卡 "
                f"{workshop_colors} 中")
        pending = sum(1 for o in self.data["orders"].values()
                      if o.get("state") in (ORDER_PENDING, ORDER_SCHEDULED))
        record = {
            "order_id": order_id, "ws_id": ws_id, "color": color,
            "workshop_colors": [str(c) for c in workshop_colors] if workshop_colors else [],
            "recipe_id": recipe_id, "qty": qty,
            "earliest": earliest, "deadline": deadline,
            "state": ORDER_PENDING, "registered_tick": self.clock.now(),
        }
        existing = self.data["orders"].get(order_id)
        if existing is not None:
            same = all(existing[k] == record[k] for k in
                       ("ws_id", "color", "recipe_id", "qty", "earliest", "deadline"))
            if same:
                return {**existing, "duplicate": True}
            raise OrderIdConflict(f"工单编号 {order_id} 已存在且内容不同（同号异内容拒绝）")
        if pending >= MAX_PENDING_ORDERS:
            raise FiringError(f"至多支持 {MAX_PENDING_ORDERS} 张尚未开炉的工单，"
                              f"当前已有 {pending} 张")
        self.data["orders"][order_id] = record
        self._save_event("work_order_registered", order_id=order_id, ws_id=ws_id,
                         color=color, recipe_id=recipe_id, qty=qty,
                         earliest=earliest, deadline=deadline)
        return record

    # ---------- 停窑区间 ----------
    def register_shutdown(self, kiln_id: str, start: int, end: int,
                          shutdown_id: Optional[str] = None) -> Dict[str, Any]:
        kiln_id = str(kiln_id).strip()
        if kiln_id not in self.data["kilns"]:
            raise UnknownKiln(f"停窑区间引用了未登记窑 {kiln_id}")
        horizon = int(self.data["horizon"])
        if not (is_int(start) and is_int(end)) or not (0 <= start < end <= horizon):
            raise FiringError(
                f"停窑区间 [{start},{end}) 非法：需满足 0 ≤ start < end ≤ {horizon}（半开）")
        if shutdown_id:
            sd_id = str(shutdown_id).strip()
        else:
            self.data["shutdown_seq"] = int(self.data.get("shutdown_seq", 0)) + 1
            sd_id = f"SD-{self.data['shutdown_seq']:03d}"
        rec = {"shutdown_id": sd_id, "kiln_id": kiln_id,
               "start": start, "end": end, "registered_tick": self.clock.now()}
        existing = self.data["shutdowns"].get(sd_id)
        if existing is not None:
            if (existing["kiln_id"] == kiln_id and existing["start"] == start
                    and existing["end"] == end):
                return {**existing, "duplicate": True}
            raise FiringError(f"停窑编号 {sd_id} 已登记不同区间（同号异内容拒绝）")
        # 与已开炉次重叠 → 拒绝登记（已开炉的成员/窑/时间固定，停窑不得侵占）
        conflicts = []
        for lid, load in self.data["loads"].items():
            if load.get("status") != LOAD_OPENED or load["kiln_id"] != kiln_id:
                continue
            ls = int(load["actual_start_tick"])
            le = ls + int(load["duration"])
            if half_open_overlap(start, end, ls, le):
                conflicts.append({"instruction_id": lid, "start": ls, "end": le,
                                  "order_ids": load["order_ids"]})
        if conflicts:
            self._save_event("shutdown_rejected", shutdown_id=sd_id, kiln_id=kiln_id,
                             start=start, end=end, conflicts=conflicts)
            raise ShutdownOverlapsFiredLoad(
                f"停窑区间 [{start},{end}) 与 {kiln_id} 已开炉次 "
                f"{[c['instruction_id'] for c in conflicts]} 的烧制区间重叠，拒绝登记")
        self.data["shutdowns"][sd_id] = rec
        self._save_event("shutdown_registered", shutdown_id=sd_id, kiln_id=kiln_id,
                         start=start, end=end)
        return rec

    # ---------- 排程 / 改排 ----------
    def _opened_fixed_loads(self) -> List[Dict[str, Any]]:
        fixed: List[Dict[str, Any]] = []
        for load in self.data["loads"].values():
            if load.get("status") == LOAD_OPENED:
                fixed.append({
                    "kiln_id": load["kiln_id"], "recipe_id": load["recipe_id"],
                    "start": int(load["actual_start_tick"]),
                    "duration": int(load["duration"]),
                    "order_ids": list(load["order_ids"]),
                    "qty": int(load["piece_total"]),
                })
        return fixed

    def replan(self, reason: str = "operator_replan") -> Dict[str, Any]:
        """基于当前时钟 / 台账求最优可执行排程，并对账指令生命周期。"""
        now = self.clock.now()
        d = self.data
        opened_oids = {oid for load in d["loads"].values()
                       if load.get("status") == LOAD_OPENED
                       for oid in load["order_ids"]}
        eligible_orders = [o for o in d["orders"].values()
                           if o["order_id"] not in opened_oids]
        fixed = self._opened_fixed_loads()
        result = optimize_schedule(
            horizon=int(d["horizon"]), kilns=d["kilns"], recipes=d["recipes"],
            shutdowns=list(d["shutdowns"].values()), fixed_loads=fixed,
            orders=eligible_orders, now=now)

        d["plan_rev"] = int(d.get("plan_rev", 0)) + 1
        rev = d["plan_rev"]
        new_keys = {ld["load_key"] for ld in result["loads"]}

        # 1) 完全未变的炉次复用原指令；新炉次发新指令
        key_to_issued: Dict[str, Dict[str, Any]] = {}
        for load in d["loads"].values():
            if load.get("status") == LOAD_ISSUED:
                key_to_issued[load["load_key"]] = load
        planned_ids: List[str] = []
        key_to_id: Dict[str, str] = {}
        for ld in result["loads"]:
            key = ld["load_key"]
            reused = key_to_issued.get(key)
            if reused is not None:
                iid = reused["instruction_id"]
                reused["plan_rev"] = rev
                reused["last_seen_tick"] = now
                key_to_id[key] = iid
            else:
                d["instructions_seq"] = int(d.get("instructions_seq", 0)) + 1
                iid = f"FIRE-{d['instructions_seq']:04d}"
                rec = {
                    "instruction_id": iid, "plan_rev": rev,
                    "kiln_id": ld["kiln_id"], "recipe_id": ld["recipe_id"],
                    "duration": int(ld["duration"]),
                    "start_tick": int(ld["start"]), "end_tick": int(ld["end"]),
                    "order_ids": list(ld["order_ids"]),
                    "piece_total": int(ld["qty"]),
                    "load_key": key, "status": LOAD_ISSUED,
                    "created_tick": now, "last_seen_tick": now,
                    "opened_tick": None, "actual_start_tick": None,
                    "actual_end_tick": None, "open_result": None,
                    "confirmation": None, "superseded_by": None,
                }
                d["loads"][iid] = rec
                key_to_id[key] = iid
            planned_ids.append(key_to_id[key])

        # 2) 旧指令对账：不在新排程中的 issued 指令全部作废（旧指令迟到也不能开炉）
        superseded = []
        for load in list(d["loads"].values()):
            if load.get("status") != LOAD_ISSUED:
                continue
            if load["load_key"] in new_keys:
                continue
            replacement = None
            old_set = set(load["order_ids"])
            for ld in result["loads"]:  # 优先按工单集合完全一致血缘
                if set(ld["order_ids"]) == old_set:
                    replacement = key_to_id[ld["load_key"]]
                    break
            if replacement is None:
                for ld in result["loads"]:
                    if old_set & set(ld["order_ids"]):
                        replacement = key_to_id[ld["load_key"]]
                        break
            load["status"] = LOAD_SUPERSEDED
            load["superseded_by"] = replacement
            load["superseded_tick"] = now
            superseded.append({"instruction_id": load["instruction_id"],
                               "kiln_id": load["kiln_id"],
                               "start_tick": load["start_tick"],
                               "order_ids": load["order_ids"],
                               "superseded_by": replacement})

        # 3) 工单状态迁移
        planned_oid_set = {oid for ld in result["loads"] for oid in ld["order_ids"]}
        for oid, o in d["orders"].items():
            if oid in opened_oids:
                o["state"] = ORDER_FIRING
            elif oid in planned_oid_set:
                o["state"] = ORDER_SCHEDULED
            else:
                o["state"] = ORDER_PENDING

        plan = {
            "rev": rev, "tick": now, "reason": reason,
            "objective": {"pieces": result["pieces"],
                         "completion_sum": result["completion_sum"]},
            "lex_sequence": result["lex_sequence"],
            "load_keys": list(new_keys),
            "instruction_ids": planned_ids,
            "loads": result["loads"],
            "unscheduled": result["unscheduled"],
            "superseded": superseded,
            # 供落盘不变量独立复算的完整输入快照
            "recompute_input": {
                "horizon": int(d["horizon"]),
                "kilns": {k: dict(v) for k, v in d["kilns"].items()},
                "recipes": {k: dict(v) for k, v in d["recipes"].items()},
                "shutdowns": [dict(v) for v in d["shutdowns"].values()],
                "fixed_loads": fixed,
                "orders": [dict(o) for o in eligible_orders],
                "now": now,
            },
        }
        d["current_plan"] = plan
        self._save_event("plan_committed", rev=rev, tick=now, reason=reason,
                         pieces=result["pieces"],
                         completion_sum=result["completion_sum"],
                         scheduled_loads=len(planned_ids),
                         unscheduled=result["unscheduled"],
                         superseded=len(superseded))
        return self.plan_view()

    # ---------- 开炉 ----------
    def open_firing(self, instruction_id: str) -> Dict[str, Any]:
        iid = str(instruction_id)
        load = self.data["loads"].get(iid)
        if load is None:
            raise UnknownInstruction(f"查无开炉指令 {iid}（可能从未排程）")
        if load.get("status") == LOAD_OPENED and load.get("open_result"):
            # 成功指令的重送：返回原结果（一次开炉只发生一次）
            return {**load["open_result"], "duplicate": True}
        if load.get("status") in (LOAD_SUPERSEDED, LOAD_WITHDRAWN):
            self._save_event("open_rejected_stale", instruction_id=iid,
                             status=load["status"],
                             superseded_by=load.get("superseded_by"))
            raise InstructionStale(
                f"指令 {iid} 已在第 {load.get('plan_rev')} 版后排程中失效"
                f"（状态 {load['status']}"
                + (f"，新指令 {load.get('superseded_by')}" if load.get("superseded_by") else "")
                + "），不能再开炉")
        if load.get("status") != LOAD_ISSUED:
            raise FiringError(f"指令 {iid} 状态为 {load.get('status')}，无法开炉")
        now = self.clock.now()
        if now != int(load["start_tick"]):
            self._save_event("open_rejected_wrong_tick", instruction_id=iid,
                             expected=load["start_tick"], actual=now)
            raise WrongOpenTick(
                f"指令 {iid} 指定开炉时刻为 {load['start_tick']}，"
                f"当前刻度为 {now}；开炉必须在指定时刻执行")
        duration = int(load["duration"])
        result = {
            "ok": True, "instruction_id": iid, "load_id": iid,
            "kiln_id": load["kiln_id"], "recipe_id": load["recipe_id"],
            "order_ids": list(load["order_ids"]),
            "piece_total": int(load["piece_total"]),
            "opened_tick": now, "actual_start_tick": now,
            "actual_end_tick": now + duration,
            "duration": duration, "duplicate": False,
        }
        load["status"] = LOAD_OPENED
        load["opened_tick"] = now
        load["actual_start_tick"] = now
        load["actual_end_tick"] = now + duration
        load["open_result"] = result
        for oid in load["order_ids"]:
            if oid in self.data["orders"]:
                self.data["orders"][oid]["state"] = ORDER_FIRING
        self._save_event("firing_opened", instruction_id=iid, kiln_id=load["kiln_id"],
                         start=now, end=now + duration,
                         order_ids=list(load["order_ids"]),
                         piece_total=int(load["piece_total"]))
        return result

    # ---------- 完工确认 + 合格片入库 ----------
    def confirm_load(self, load_id: str, results: Dict[str, int]) -> Dict[str, Any]:
        lid = str(load_id)
        load = self.data["loads"].get(lid)
        if load is None:
            raise UnknownInstruction(f"查无炉次指令 {lid}")
        # 幂等 / 改报冲突
        if load.get("confirmation"):
            old = load["confirmation"]["results"]
            norm = {str(k): int(v) for k, v in (results or {}).items()}
            if {k: int(v) for k, v in old.items()} == norm:
                return {**load["confirmation"], "duplicate": True}
            self._save_event("confirmation_rejected_changed", load_id=lid,
                             original=old, submitted=norm)
            raise ConfirmationConflict(
                f"炉次 {lid} 已有确认结果 {old}；重复提交必须完全相同，"
                f"改报 {norm} 被拒绝")
        if load.get("status") != LOAD_OPENED:
            raise FiringNotStarted(f"炉次 {lid} 尚未实际开炉，不能确认完工")
        now = self.clock.now()
        if now < int(load["actual_end_tick"]):
            raise FiringNotFinished(
                f"炉次 {lid} 烧制尚未结束：实际结束刻度 {load['actual_end_tick']}，"
                f"当前 {now}（每炉从实际开炉起占窑满一个配方时长）")
        order_ids = list(load["order_ids"])
        norm: Dict[str, int] = {}
        if set(str(k) for k in (results or {}).keys()) != set(order_ids):
            raise InvalidConfirmation(
                f"炉次 {lid} 的确认必须一次性覆盖全部工单 {order_ids}，"
                f"收到 {sorted(str(k) for k in results or {})}")
        for oid in order_ids:
            q = results[oid]
            if not is_int(q):
                raise InvalidConfirmation(f"工单 {oid} 合格片数必须是整数，收到 {q!r}")
            if q < 0 or q > int(self.data["orders"][oid]["qty"]):
                raise InvalidConfirmation(
                    f"工单 {oid} 合格片数 {q} 超出 [0, "
                    f"{self.data['orders'][oid]['qty']}]")
            norm[oid] = q

        # 先入库（sink 自身按工单幂等），全部成功后再落确认记录
        receipts: Dict[str, Any] = {}
        for oid in order_ids:
            q = norm[oid]
            o = self.data["orders"][oid]
            req = {
                "load_id": lid, "instruction_id": lid, "order_id": oid,
                "ws_id": o["ws_id"], "color": o["color"],
                "recipe_id": load["recipe_id"], "qualified": q,
                "confirmed_tick": now,
            }
            if q > 0 and self.inventory_sink is not None:
                sink_res = self.inventory_sink(req) or {}
                receipts[oid] = {
                    "order_id": oid, "ws_id": o["ws_id"], "color": o["color"],
                    "qualified": q, "piece_ids": list(sink_res.get("piece_ids", [])),
                    "duplicate": bool(sink_res.get("duplicate", False)),
                    "received_tick": now,
                }
            else:
                receipts[oid] = {"order_id": oid, "ws_id": o["ws_id"],
                                 "color": o["color"], "qualified": q,
                                 "piece_ids": [], "duplicate": False,
                                 "received_tick": now,
                                 "note": "zero_qualified_no_inbound"}
        confirm = {
            "confirm_id": f"CF-{lid}", "load_id": lid, "instruction_id": lid,
            "results": norm, "confirmed_tick": now, "accepted_seq": self._next_seq(),
            "receipts": receipts,
        }
        load["confirmation"] = confirm
        self.data["confirmations"][lid] = confirm
        for oid, rcpt in receipts.items():
            self.data["inventory_receipts"][oid] = rcpt
            if oid in self.data["orders"]:
                self.data["orders"][oid]["state"] = ORDER_CONFIRMED
        self._save_event("load_confirmed", load_id=lid, results=norm,
                         confirmed_tick=now, qualified_total=sum(norm.values()),
                         inbound_total=sum(r["qualified"] for r in receipts.values()))
        for oid, rcpt in receipts.items():
            self.store.event("qualified_pieces_inbound", seq=self._next_seq(),
                             tick=now, order_id=oid, ws_id=rcpt["ws_id"],
                             color=rcpt["color"], qualified=rcpt["qualified"],
                             piece_ids=rcpt["piece_ids"], load_id=lid)
        self.data["tick"] = now
        self.store.save()
        return confirm

    # ---------- 视图 / 查询 ----------
    def plan_view(self) -> Dict[str, Any]:
        return {
            "tick": self.clock.now(), "horizon": int(self.data["horizon"]),
            "plan_rev": int(self.data.get("plan_rev", 0)),
            "current_plan": self.data.get("current_plan"),
            "kilns": {k: dict(v) for k, v in self.data["kilns"].items()},
            "recipes": {k: dict(v) for k, v in self.data["recipes"].items()},
            "shutdowns": [dict(v) for v in self.data["shutdowns"].values()],
            "orders": {k: dict(v) for k, v in self.data["orders"].items()},
            "loads": {k: _load_view(v) for k, v in self.data["loads"].items()},
            "confirmations": {k: dict(v) for k, v in self.data["confirmations"].items()},
            "inventory_receipts": {k: dict(v) for k, v in
                                    self.data["inventory_receipts"].items()},
        }

    def query(self) -> Dict[str, Any]:
        return self.plan_view()

    @staticmethod
    def render_query(view: Dict[str, Any]) -> str:
        lines = ["=" * 78,
                 f"共用窑炉烧制调度台（当前刻度 t={view['tick']}，"
                 f"生产时段 [0,{view['horizon']})，排程版本 rev={view['plan_rev']}）",
                 "=" * 78]
        lines.append("\n【窑炉】")
        for kid, k in sorted(view["kilns"].items()):
            lines.append(f"  {kid} {k['name']}：容量 {k['capacity']} 片；"
                         f"可烧配方 {', '.join(k['recipes'])}")
        lines.append("\n【配方】")
        for rid, r in sorted(view["recipes"].items()):
            lines.append(f"  {rid}：固定烧制时长 {r['duration']} 刻度")
        lines.append("\n【停窑区间（半开 [起,止)）】")
        if view["shutdowns"]:
            for sd in sorted(view["shutdowns"], key=lambda s: (s["kiln_id"], s["start"])):
                lines.append(f"  {sd['shutdown_id']} {sd['kiln_id']} "
                             f"[{sd['start']},{sd['end']})")
        else:
            lines.append("  （无）")
        lines.append("\n【工单】")
        for oid, o in sorted(view["orders"].items()):
            lines.append(f"  {oid}：工坊 {o['ws_id']} / {o['color']}（现有色 "
                         f"{','.join(o.get('workshop_colors') or []) or '未快照'}）"
                         f" 配方 {o['recipe_id']} {o['qty']} 片 "
                         f"最早 {o['earliest']} 最迟 {o['deadline']} "
                         f"状态 {o['state']}")
        lines.append("\n【当前仍可执行的排程（指令）】")
        active = [ld for ld in view["loads"].values()
                  if ld["status"] in (LOAD_ISSUED, LOAD_OPENED)]
        active.sort(key=lambda l: (l["start_tick"], l["kiln_id"], l["instruction_id"]))
        if active:
            for ld in active:
                tag = "已开炉" if ld["status"] == LOAD_OPENED else "待开炉"
                lines.append(
                    f"  {ld['instruction_id']} [{tag}] {ld['kiln_id']} "
                    f"t={ld['start_tick']}→{ld['end_tick']}（{ld['recipe_id']} "
                    f"×{ld['duration']}）工单 {','.join(ld['order_ids'])} "
                    f"合计 {ld['piece_total']} 片")
        else:
            lines.append("  （尚无排程；执行 firing plan 生成）")
        plan = view["current_plan"]
        if plan:
            obj = plan["objective"]
            lines.append(f"  优化目标：按期片数 {obj['pieces']}（最大）；"
                         f"完工时刻之和 {obj['completion_sum']}（最小）；"
                         f"字典序序列 {plan['lex_sequence']}")
            lines.append(f"  未排入工单：{', '.join(plan['unscheduled']) or '无'}")
            if plan.get("superseded"):
                lines.append("  本次作废旧指令：")
                for s in plan["superseded"]:
                    lines.append(f"    {s['instruction_id']}（{s['kiln_id']} "
                                 f"t={s['start_tick']}，工单 {','.join(s['order_ids'])}）"
                                 f" → 替换为 {s['superseded_by'] or '无'}")
        lines.append("\n【完工确认与入库】")
        receipts = view["inventory_receipts"]
        if receipts:
            for oid, r in sorted(receipts.items()):
                lines.append(f"  {oid} → 工坊 {r['ws_id']} {r['color']}："
                             f"合格 {r['qualified']} 片入库；"
                             f"色片 {', '.join(r['piece_ids']) or '（零合格）'}")
        else:
            lines.append("  （尚无完工确认）")
        lines.append("=" * 78)
        return "\n".join(lines)


def _load_view(load: Dict[str, Any]) -> Dict[str, Any]:
    keep = ("instruction_id", "plan_rev", "kiln_id", "recipe_id", "duration",
            "start_tick", "end_tick", "order_ids", "piece_total", "load_key",
            "status", "created_tick", "opened_tick", "actual_start_tick",
            "actual_end_tick", "open_result", "superseded_by", "superseded_tick",
            "confirmation")
    return {k: load[k] for k in keep if k in load}


# ---------------------------------------------------------------------------
# 总线上的烧制调度 actor（开炉请求 / 回执；其余操作由剧本与 CLI 直连服务）
# ---------------------------------------------------------------------------

class FiringActor(Actor):
    addr = FIRING_ADDR

    def __init__(self, bus: Bus, state_dir: Path | str,
                 clock: Optional[Clock] = None,
                 inventory_sink: Optional[InventorySink] = None) -> None:
        super().__init__(bus)
        self.service = FiringService(state_dir, clock, inventory_sink=inventory_sink)
        self.clock = self.service.clock

    def receive(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        p = env.get("payload", {}) or {}
        if mtype == "firing_open_request":
            iid = p.get("instruction_id")
            try:
                result = self.service.open_firing(iid)
                self._reply(env, "firing_open_reply", {"ok": True, **result})
            except FiringError as exc:
                self.service.store.event(
                    "open_request_rejected", instruction_id=iid,
                    error=f"{type(exc).__name__}: {exc}", tick=self.clock.now())
                self.service.store.save()
                self._reply(env, "firing_open_reply",
                            {"ok": False, "instruction_id": iid,
                             "reason": type(exc).__name__, "detail": str(exc),
                             "tick": self.clock.now()})
        elif mtype == "firing_query":
            self._reply(env, "firing_query_reply",
                        {"ok": True, "view": self.service.query()})
        elif mtype == "ping":
            self._reply(env, "pong", {"service": "firing", "tick": self.clock.now()})
        else:
            self.service.store.event("unknown_message", type=mtype,
                                    frm=env.get("frm"), tick=self.clock.now())
            self.service.store.save()

    def _reply(self, env: Dict[str, Any], rtype: str, payload: Dict[str, Any]) -> None:
        self.bus.send(rtype, frm=self.addr, to=env["frm"],
                      payload=payload, corr=env.get("id"))
