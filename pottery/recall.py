"""釉料批次登记、追溯与批次召回处置服务。

领域规则（对应工坊召回业务）
----------------------------
1. **批次复合身份**：批次以 ``(工坊 ws_id, 批号 batch_no)`` 共同识别，键为
   ``"<ws_id>::<batch_no>"``；允许登记/引用别家工坊的批次（跨工坊来源）。
2. **来源图固定且只增**：批次可为原料（无来源），或由**已登记**的一个或多个
   批次分装（``repack``，单一来源）/混成（``blend``，多个来源）。来源在登记时
   固定：引用尚未登记的批次会被拒绝；同一批次键以不同来源重复登记会被拒绝；
   图按“先有来源、后有衍生”构造，天然无环。
3. **单片绑定**：每片启用追溯的色片绑定**一个**已登记用料批次，绑定以实际交接
   的那一片为准（绑定同时镜像到工坊色卡片记录，包裹交接时随片带出）。
4. **任意层衍生命中**：问题批次的所有传递下游（分装/混成的任意深度）都在召回
   范围；闭包在查询时按**当前**图动态计算，因此召回生效后新登记的衍生批次
   自动受约束。同一片沿多条来源路径命中只计一片（闭包是集合、报告按包裹/片去重）。
5. **未追溯不推断**：没有用料绑定的色片/包裹保留为未追溯，绝不按颜色或工坊
   推测来源，因而不会被列入召回清单。
6. **召回编号幂等与冲突**：同一 ``recall_id`` 重送同一问题批次只产生一次召回；
   同一编号指定另一批次立即拒绝。
7. **处置以寄出端落盘为准**：处置报告连接独立寄出端的 SQLite（``mail.db``），
   以包裹实际持久化的 ``status`` 分两类——``sent`` → 「已寄出，需通知客户」；
   其余（received / 被召回闸门拦截）→ 「未寄出，已拦截」。
8. **生效后闸门**：召回生效时把受影响批次键集合（带版本）同步给寄出端并落入
   SQLite；寄出端对命中包裹的 ``confirm_sent`` 一律拒绝（``recall_blocked``），
   晚到的命中包裹在登记时即被标记拦截。范围更新（新衍生批次）通过版本化同步
   追加；链路中断时同步状态为 pending，查询可显示“处理中”，恢复后对账得到
   明确结果。

持久化：召回服务拥有自己的状态目录（``recall/recall_state.json`` 原子快照 +
``recall_events.jsonl`` 审计），与协调器/工坊/寄出端的存储互不共享。
"""
from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .bus import Actor, Bus
from .model import color_cn
from .store import Clock, DurableState, ensure_dir

SEP = "::"

# 批次形态
KIND_RAW = "raw"        # 原料
KIND_REPACK = "repack"   # 分装：由一个已登记批次分装
KIND_BLEND = "blend"    # 混成：由一个或多个已登记批次混合
KIND_CN: Dict[str, str] = {
    KIND_RAW: "原料",
    KIND_REPACK: "分装",
    KIND_BLEND: "混成",
}

# 召回状态
RECALL_ISSUED = "issued"        # 已按编号登记问题批次，尚未生效
RECALL_EFFECTIVE = "effective"  # 已生效：寄出端闸门约束全部受影响片

# 同步状态（召回范围 → 寄出端 SQLite）
SYNC_NONE = "none"
SYNC_PENDING = "pending"
SYNC_SYNCED = "synced"

# 处置分类
BUCKET_SENT_NOTIFY = "sent_notify"        # 已寄出，需通知客户
BUCKET_INTERCEPTED = "intercepted"        # 未寄出，已拦截


class RecallError(RuntimeError):
    """召回领域通用错误。"""


class BatchConflict(RecallError):
    """批次身份已存在但登记内容/来源不一致（来源登记后固定）。"""


class RecallIdConflict(RecallError):
    """同一召回编号被用于指定另一个问题批次。"""


class UnknownBatch(RecallError):
    """引用了尚未登记的批次。"""


class PieceAlreadyBound(RecallError):
    """色片已绑定用料批次，绑定不可改写。"""


# ---------------- 复合键与来源图纯函数 ----------------

def batch_key(ws_id: str, batch_no: str) -> str:
    return f"{str(ws_id).strip()}{SEP}{str(batch_no).strip()}"


def parse_batch_key(key: str) -> Tuple[str, str]:
    if SEP not in key:
        raise RecallError(f"非法批次键 {key!r}，应为 '<工坊id>{SEP}<批号>'")
    ws_id, batch_no = key.split(SEP, 1)
    return ws_id, batch_no


def ref_key(ref: Dict[str, Any]) -> str:
    return batch_key(ref["ws_id"], ref["batch_no"])


def normalize_ref(ref: Any) -> Dict[str, str]:
    """接受 ``{ws_id,batch_no}`` 或 ``"ws::no"``，返回标准引用。"""
    if isinstance(ref, str):
        ws_id, batch_no = parse_batch_key(ref)
        return {"ws_id": ws_id, "batch_no": batch_no}
    return {"ws_id": str(ref["ws_id"]).strip(),
            "batch_no": str(ref["batch_no"]).strip()}


def piece_key(ws_id: str, piece_id: str) -> str:
    return f"{str(ws_id).strip()}@{str(piece_id).strip()}"


def build_children(batches: Dict[str, Dict[str, Any]]) -> Dict[str, List[str]]:
    """来源图反向邻接：source_key -> [直接衍生批次键...]。"""
    children: Dict[str, List[str]] = {}
    for key, batch in batches.items():
        for src in batch.get("sources", []):
            sk = ref_key(src) if isinstance(src, dict) else str(src)
            children.setdefault(sk, []).append(key)
    for ks in children.values():
        ks.sort()
    return children


def affected_closure(batches: Dict[str, Dict[str, Any]], target_key: str) -> Set[str]:
    """问题批次的全部传递下游（含自身）。集合去重，多路径不重复。"""
    children = build_children(batches)
    seen: Set[str] = {target_key}
    stack = [target_key]
    while stack:
        cur = stack.pop()
        for nxt in children.get(cur, []):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def hit_path(batches: Dict[str, Dict[str, Any]], target_key: str,
             piece_batch_key: str) -> Optional[List[str]]:
    """返回一条从问题批次到色片所用批次的来源路径（键列表，含两端）。

    沿 ``sources`` 方向（问题批次是根）BFS；存在多条路径时取确定性的一条。
    若色片批次不在目标下游，返回 None。
    """
    if piece_batch_key == target_key:
        return [target_key]
    children = build_children(batches)
    prev: Dict[str, Optional[str]] = {target_key: None}
    q: deque[str] = deque([target_key])
    while q:
        cur = q.popleft()
        for nxt in children.get(cur, []):
            if nxt in prev:
                continue
            prev[nxt] = cur
            if nxt == piece_batch_key:
                path: List[str] = []
                node: Optional[str] = nxt
                while node is not None:
                    path.append(node)
                    node = prev[node]
                return path[::-1]
            q.append(nxt)
    return None


def kind_for_sources(kind: Optional[str], sources: Sequence[Dict[str, str]]) -> str:
    if kind is not None:
        if kind not in KIND_CN:
            raise RecallError(f"未知批次形态 {kind!r}，可选 {list(KIND_CN)}")
        if kind == KIND_RAW and sources:
            raise RecallError("原料批次不能登记来源")
        if kind in (KIND_REPACK, KIND_BLEND) and not sources:
            raise RecallError(f"{KIND_CN[kind]}批次必须至少登记一个已登记来源批次")
        return kind
    return KIND_RAW if not sources else KIND_BLEND


# ---------------- 召回服务核心（与传输无关，CLI / actor / 测试共用） ----------------

class RecallService:
    """批次台账 + 片绑定 + 召回单 + 处置报告；全部状态原子落盘。"""

    def __init__(self, state_dir: Path | str, clock: Optional[Clock] = None) -> None:
        self.dir = ensure_dir(state_dir)
        self.clock = clock or Clock()
        self.store = DurableState(self.dir, "recall_state.json",
                                  log_name="recall_events.jsonl")
        d = self.store.data
        d.setdefault("batches", {})       # batch_key -> batch record
        d.setdefault("bindings", {})      # piece_key -> binding record
        d.setdefault("recalls", {})       # recall_id -> recall record
        d.setdefault("customers", {})     # customer_id -> 展示名（可选目录）
        self.store.save()

    # ---------- 只读视图 ----------
    @property
    def batches(self) -> Dict[str, Dict[str, Any]]:
        return self.store.data["batches"]

    @property
    def bindings(self) -> Dict[str, Dict[str, Any]]:
        return self.store.data["bindings"]

    @property
    def recalls(self) -> Dict[str, Dict[str, Any]]:
        return self.store.data["recalls"]

    def batch_brief(self, key: str, role: Optional[str] = None) -> Dict[str, Any]:
        b = self.batches.get(key)
        ws_id, batch_no = parse_batch_key(key)
        brief = {
            "key": key, "ws_id": ws_id, "batch_no": batch_no,
            "kind": (b or {}).get("kind"), "kind_cn": KIND_CN.get((b or {}).get("kind"), "?"),
            "owner_ws_id": (b or {}).get("owner_ws_id", ws_id),
            "registered_tick": (b or {}).get("registered_tick"),
            "note": (b or {}).get("note", ""),
        }
        if role:
            brief["role"] = role
        return brief

    def register_customer(self, customer_id: str, name: str) -> None:
        self.store.data["customers"][customer_id] = name
        self.store.event("customer_directory", customer_id=customer_id, name=name,
                         tick=self.clock.now())
        self.store.save()

    # ---------- 批次登记 ----------
    def register_batch(self, owner_ws_id: str, batch_no: str,
                       kind: Optional[str] = None,
                       sources: Optional[Sequence[Any]] = None,
                       note: str = "") -> Dict[str, Any]:
        """登记一个釉料批次；来源必须是已登记批次，登记后来源固定。

        同键重复登记且定义一致 → 幂等返回（``duplicate=True``）；
        同键不同定义 → :class:`BatchConflict`。
        """
        owner = str(owner_ws_id).strip()
        no = str(batch_no).strip()
        if not owner or not no:
            raise RecallError("工坊 id 与批号均不能为空")
        key = batch_key(owner, no)
        src_refs: List[Dict[str, str]] = []
        seen_src: Set[str] = set()
        for raw in sources or []:
            ref = normalize_ref(raw)
            sk = ref_key(ref)
            if sk == key:
                raise BatchConflict(f"批次 {key} 不能把自身登记为来源")
            if sk not in self.batches:
                raise UnknownBatch(
                    f"来源批次 {sk} 尚未登记：来源必须先登记，衍生批次才能登记")
            if sk not in seen_src:
                seen_src.add(sk)
                src_refs.append(ref)
        final_kind = kind_for_sources(kind, src_refs)
        rec = {
            "key": key, "owner_ws_id": owner, "batch_no": no,
            "kind": final_kind,
            "sources": src_refs,
            "registered_tick": self.clock.now(),
            "note": note,
        }
        existing = self.batches.get(key)
        if existing is not None:
            same = (existing.get("sources") == src_refs
                    and existing.get("kind") == final_kind)
            if same:
                return {**existing, "duplicate": True}
            raise BatchConflict(
                f"批次 {key} 已登记（形态 {existing.get('kind')}，来源 "
                f"{[ref_key(s) for s in existing.get('sources', [])]}）；"
                f"来源登记后固定，不能以不同来源重复登记")
        self.batches[key] = rec
        self.store.event("batch_registered", key=key, owner_ws_id=owner,
                         batch_no=no, batch_kind=final_kind,
                         sources=[ref_key(s) for s in src_refs],
                         tick=rec["registered_tick"], note=note)
        self.store.save()
        return rec

    # ---------- 单片用料绑定 ----------
    def bind_piece(self, ws_id: str, piece_id: str, batch_ref: Any) -> Dict[str, Any]:
        """把一片色片绑定到一个已登记用料批次（实际交接的那一片）。"""
        ws = str(ws_id).strip()
        pid = str(piece_id).strip()
        ref = normalize_ref(batch_ref)
        bkey = ref_key(ref)
        if bkey not in self.batches:
            raise UnknownBatch(f"不能把色片 {ws}/{pid} 绑定到未登记批次 {bkey}")
        pkey = piece_key(ws, pid)
        existing = self.bindings.get(pkey)
        if existing is not None:
            if existing["batch_key"] == bkey:
                return {**existing, "duplicate": True}
            raise PieceAlreadyBound(
                f"色片 {pkey} 已绑定批次 {existing['batch_key']}，绑定不可改写")
        rec = {
            "piece_key": pkey, "ws_id": ws, "piece_id": pid,
            "batch_key": bkey, "bound_tick": self.clock.now(),
        }
        self.bindings[pkey] = rec
        self.store.event("piece_batch_bound", **rec)
        self.store.save()
        return rec

    def binding_for_piece(self, ws_id: str, piece_id: str) -> Optional[Dict[str, Any]]:
        return self.bindings.get(piece_key(ws_id, piece_id))

    # ---------- 召回单 ----------
    def issue_recall(self, recall_id: str, target_ref: Any) -> Dict[str, Any]:
        """按召回编号指定一个问题批次。

        同号同批次重送 → 幂等返回同一召回（``duplicate=True``）；
        同号指定不同批次 → :class:`RecallIdConflict`。
        """
        rid = str(recall_id).strip()
        if not rid:
            raise RecallError("召回编号不能为空")
        tref = normalize_ref(target_ref)
        tkey = ref_key(tref)
        if tkey not in self.batches:
            raise UnknownBatch(f"召回目标问题批次 {tkey} 尚未登记")
        existing = self.recalls.get(rid)
        if existing is not None:
            if existing["target_key"] == tkey:
                self.store.event("recall_issue_idempotent", recall_id=rid,
                                 target_key=tkey, tick=self.clock.now())
                self.store.save()
                return {**existing, "duplicate": True}
            raise RecallIdConflict(
                f"召回编号 {rid} 已指定问题批次 {existing['target_key']}，"
                f"不能用同一编号另指定 {tkey}")
        rec = {
            "recall_id": rid,
            "target_key": tkey,
            "status": RECALL_ISSUED,
            "created_tick": self.clock.now(),
            "effective_tick": None,
            "scope_version": 0,
            "scope_keys": [],
            "sync_state": SYNC_NONE,
            "last_sync_tick": None,
            "history": [{"tick": self.clock.now(), "event": "issued",
                         "target_key": tkey}],
        }
        self.recalls[rid] = rec
        self.store.event("recall_issued", recall_id=rid, target_key=tkey,
                         tick=rec["created_tick"])
        self.store.save()
        return rec

    def activate_recall(self, recall_id: str) -> Dict[str, Any]:
        """召回生效：计算当前图上的全部受影响批次键（含任意层衍生）。"""
        rid = str(recall_id)
        r = self.recalls.get(rid)
        if r is None:
            raise RecallError(f"未知召回编号 {rid}")
        if r["status"] == RECALL_EFFECTIVE:
            return r  # 重复生效幂等
        scope = sorted(affected_closure(self.batches, r["target_key"]))
        now = self.clock.now()
        r["status"] = RECALL_EFFECTIVE
        r["effective_tick"] = now
        r["scope_version"] = 1
        r["scope_keys"] = scope
        r["sync_state"] = SYNC_PENDING
        r["history"].append({"tick": now, "event": "effective", "scope": scope})
        self.store.event("recall_effective", recall_id=rid,
                         target_key=r["target_key"], scope=scope,
                         scope_size=len(scope), tick=now)
        self.store.save()
        return r

    def refresh_scopes(self) -> List[str]:
        """来源图增长后重算所有生效召回的范围；返回范围发生变化的召回编号。

        这保证“召回生效后后来登记的衍生批次同样受约束”。
        """
        changed: List[str] = []
        for rid, r in self.recalls.items():
            if r["status"] != RECALL_EFFECTIVE:
                continue
            scope = sorted(affected_closure(self.batches, r["target_key"]))
            if scope != r.get("scope_keys"):
                r["scope_version"] = int(r.get("scope_version", 1)) + 1
                r["scope_keys"] = scope
                r["sync_state"] = SYNC_PENDING
                r["history"].append(
                    {"tick": self.clock.now(), "event": "scope_expanded",
                     "version": r["scope_version"], "scope": scope})
                changed.append(rid)
                self.store.event("recall_scope_expanded", recall_id=rid,
                                 version=r["scope_version"], scope=scope,
                                 tick=self.clock.now())
        if changed:
            self.store.save()
        return changed

    def mark_sync_pending(self, recall_id: str) -> None:
        r = self.recalls.get(recall_id)
        if r is not None and r["status"] == RECALL_EFFECTIVE:
            r["sync_state"] = SYNC_PENDING
            self.store.save()

    def mark_sync_acked(self, recall_id: str, version: int,
                         scope_keys: Optional[List[str]] = None) -> None:
        r = self.recalls.get(recall_id)
        if r is None:
            return
        if int(version) == int(r.get("scope_version", 0)):
            r["sync_state"] = SYNC_SYNCED
            r["last_sync_tick"] = self.clock.now()
            if scope_keys is not None:
                r["scope_keys"] = sorted(scope_keys)
            self.store.event("recall_scope_sync_acked", recall_id=recall_id,
                             version=version, tick=self.clock.now())
            self.store.save()

    def mark_synced_direct(self, recall_id: str) -> None:
        """CLI 直连落盘寄出端后，把同步状态置为已同步。"""
        r = self.recalls.get(recall_id)
        if r is not None:
            r["sync_state"] = SYNC_SYNCED
            r["last_sync_tick"] = self.clock.now()
            self.store.save()

    # ---------- 处置报告（以 mail.db 实际落盘状态为准） ----------
    def query_report(self, recall_id: str, mail_rows: Sequence[Dict[str, Any]],
                     orders: Optional[Dict[str, Dict[str, Any]]] = None,
                     customer_names: Optional[Dict[str, str]] = None,
                     in_flight: Optional[Sequence[Dict[str, Any]]] = None
                     ) -> Dict[str, Any]:
        """组装某召回编号的处置结果。

        ``mail_rows`` 必须来自独立寄出端 SQLite（``MailingService.all_parcels``
        或直接读 ``mail.db``）；``orders`` 来自协调器持久快照，用于订单/客户。
        """
        rid = str(recall_id)
        r = self.recalls.get(rid)
        if r is None:
            raise RecallError(f"未知召回编号 {rid}")
        orders = orders or {}
        names = dict(self.store.data.get("customers", {}))
        if customer_names:
            names.update(customer_names)

        # 范围始终按当前来源图动态闭包计算（含生效后新增衍生批次）
        scope = affected_closure(self.batches, r["target_key"])
        target = self.batch_brief(r["target_key"], role="problem")

        sent_bucket: List[Dict[str, Any]] = []
        blocked_bucket: List[Dict[str, Any]] = []
        untraced: List[Dict[str, Any]] = []
        seen_pieces: Set[str] = set()

        for row in sorted(mail_rows, key=lambda x: (str(x.get("order_id", "")),
                                                    str(x.get("color", "")),
                                                    str(x.get("parcel_id", "")))):
            bkey = row.get("glaze_batch_key")
            if not bkey:
                # 无用料信息：未追溯，绝不按颜色推断来源
                untraced.append({
                    "parcel_id": row.get("parcel_id"),
                    "order_id": row.get("order_id"),
                    "color": row.get("color"),
                    "color_cn": color_cn(row.get("color", "")),
                    "workshop": {"ws_id": row.get("ws_id"),
                                 "name": row.get("ws_name")},
                    "mail_status": row.get("status"),
                    "note": "包裹无釉料批次绑定，保留为未追溯，不纳入召回判定",
                })
                continue
            if bkey not in scope:
                continue
            dedup = row.get("piece_id") or row.get("parcel_id")
            if dedup in seen_pieces:  # 同片多路径/重复行只计一片
                continue
            seen_pieces.add(dedup)

            chain_keys = hit_path(self.batches, r["target_key"], bkey) or [
                r["target_key"], bkey]
            related = []
            for i, k in enumerate(chain_keys):
                role = "problem" if k == r["target_key"] else (
                    "piece_used" if k == bkey else "derived")
                related.append(self.batch_brief(k, role=role))

            oid = row.get("order_id")
            order = orders.get(oid, {}) if isinstance(orders, dict) else {}
            cust_id = order.get("customer_id")
            cust_name = (order.get("customer_name")
                         or names.get(cust_id) or cust_id or "未知客户")
            mail_status = row.get("status", "received")
            entry = {
                "parcel_id": row.get("parcel_id"),
                "order_id": oid,
                "color": row.get("color"),
                "color_cn": color_cn(row.get("color", "")),
                "workshop": {
                    "ws_addr": row.get("ws_addr"),
                    "ws_id": row.get("ws_id"),
                    "name": row.get("ws_name"),
                },
                "piece_id": row.get("piece_id"),
                "glaze_batch": self.batch_brief(bkey, role="piece_used"),
                "related_batches": related,
                "customer": {"id": cust_id, "name": cust_name},
                "mail_status": mail_status,
                "sent_tick": row.get("sent_tick"),
                "received_tick": row.get("received_tick"),
                "recall_hold": row.get("recall_hold"),
                "locked_price": row.get("locked_price"),
                "classification": (BUCKET_SENT_NOTIFY if mail_status == "sent"
                                   else BUCKET_INTERCEPTED),
                "classification_cn": ("已寄出，需通知客户" if mail_status == "sent"
                                       else "未寄出，已拦截"),
            }
            if mail_status == "sent":
                sent_bucket.append(entry)
            else:
                blocked_bucket.append(entry)

        pending_items: List[Dict[str, Any]] = []
        for item in in_flight or []:
            bkey = item.get("batch_key")
            if bkey in scope:
                pending_items.append(item)

        reasons: List[str] = []
        if r.get("sync_state") == SYNC_PENDING:
            reasons.append(
                f"召回范围 v{r.get('scope_version')} 尚未获得寄出端同步确认"
                f"（sync_state=pending）；寄出端闸门可能未更新，处置对账处理中")
        if pending_items:
            reasons.append(
                f"{len(pending_items)} 个受影响色片已在工坊交接但尚未落盘到寄出端，"
                f"等待送达/通信恢复后入账")
        state = "processing" if reasons else "definite"

        scope_brief = [self.batch_brief(k) for k in sorted(scope)]
        return {
            "recall_id": rid,
            "status": r["status"],
            "status_cn": "已生效" if r["status"] == RECALL_EFFECTIVE else "已登记未生效",
            "target": target,
            "created_tick": r.get("created_tick"),
            "effective_tick": r.get("effective_tick"),
            "scope_version": r.get("scope_version"),
            "sync_state": r.get("sync_state"),
            "scope_keys": sorted(scope),
            "scope_batches": scope_brief,
            "disposition_state": state,
            "processing_reasons": reasons,
            "pending_items": pending_items,
            "summary": {
                "affected_pieces": len(sent_bucket) + len(blocked_bucket),
                "sent_notify": len(sent_bucket),
                "intercepted": len(blocked_bucket),
                "untraced_parcels": len(untraced),
            },
            "sent_notify": sent_bucket,
            "intercepted": blocked_bucket,
            "untraced_parcels": untraced,
            "note": ("两类处置均以独立寄出端 mail.db 实际落盘的确认结果为准；"
                     "无用料绑定的记录为未追溯，不按颜色推断来源。"),
        }

    # ---------- 中文渲染（CLI / demo 共用） ----------
    @staticmethod
    def render_report(rep: Dict[str, Any]) -> str:
        lines: List[str] = []
        t = rep["target"]
        lines.append("=" * 78)
        lines.append(f"釉料批次召回处置结果 · 召回编号 {rep['recall_id']} "
                     f"（{rep['status_cn']}，范围版本 v{rep['scope_version']}，"
                     f"结论状态：{'处理中' if rep['disposition_state'] == 'processing' else '明确'}）")
        lines.append(f"问题批次：工坊 {t['ws_id']} / 批号 {t['batch_no']} "
                     f"（{t['kind_cn']}，键 {t['key']}）")
        scope_desc = "、".join(
            f"{b['owner_ws_id']}/{b['batch_no']}（{b['kind_cn']}）"
            for b in rep["scope_batches"])
        lines.append(f"当前召回范围（问题批 + 任意层衍生，共 {len(rep['scope_keys'])} 批）：{scope_desc}")
        if rep["processing_reasons"]:
            for why in rep["processing_reasons"]:
                lines.append(f"  ⏳ 处理中：{why}")
        s = rep["summary"]
        lines.append(f"命中色片（去重后）共 {s['affected_pieces']} 片："
                     f"已寄出需通知 {s['sent_notify']}；未寄出已拦截 {s['intercepted']}；"
                     f"未追溯包裹 {s['untraced_parcels']}（不推断）")

        def render_entry(e: Dict[str, Any], idx: int) -> List[str]:
            b = e["glaze_batch"]
            path = " ← ".join(
                f"{x['owner_ws_id']}/{x['batch_no']}"
                f"[{x['kind_cn']}{('/' + x['role']) if x.get('role') else ''}]"
                for x in e["related_batches"])
            return [
                f"  {idx}. 包裹 {e['parcel_id']}｜订单 {e['order_id']}｜"
                f"{e['color_cn']}色({e['color']})｜客户 {e['customer']['name']}"
                f"({e['customer']['id']})",
                f"     供货工坊：{e['workshop']['name']}({e['workshop']['ws_id']})"
                f"；色片 {e.get('piece_id')}；锁定价 {e.get('locked_price')} 元",
                f"     用料批次：{b['owner_ws_id']}/{b['batch_no']}"
                f"（{b['kind_cn']}）；命中路径：{path}",
                f"     寄出端落盘状态：{e['mail_status']}"
                + (f"（sent_tick={e['sent_tick']}）" if e.get("sent_tick") is not None else "")
                + (f"；召回拦截标记 {e['recall_hold']}" if e.get("recall_hold") else ""),
            ]

        lines.append("-" * 78)
        lines.append(f"【已寄出，需通知客户】{len(rep['sent_notify'])} 件")
        if rep["sent_notify"]:
            for i, e in enumerate(rep["sent_notify"], 1):
                lines.extend(render_entry(e, i))
        else:
            lines.append("  （无）")
        lines.append("-" * 78)
        lines.append(f"【未寄出，已拦截】{len(rep['intercepted'])} 件")
        if rep["intercepted"]:
            for i, e in enumerate(rep["intercepted"], 1):
                lines.extend(render_entry(e, i))
        else:
            lines.append("  （无）")
        if rep["untraced_parcels"]:
            lines.append("-" * 78)
            lines.append(f"【未追溯，不纳入】{len(rep['untraced_parcels'])} 件")
            for e in rep["untraced_parcels"]:
                lines.append(f"  · 包裹 {e['parcel_id']} 订单 {e['order_id']} "
                             f"{e['color_cn']}色 工坊 {e['workshop']['name']}：{e['note']}")
        lines.append("=" * 78)
        return "\n".join(lines)


# ---------------- 总线上的召回 actor（负责把范围版本同步给独立寄出端） ----------------

class RecallActor(Actor):
    addr = "recall"

    def __init__(self, bus: Bus, state_dir: Path | str, clock: Optional[Clock] = None) -> None:
        super().__init__(bus)
        self.service = RecallService(state_dir, clock)
        self.clock = self.service.clock

    def receive(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        p = env.get("payload", {})
        if mtype == "recall_scope_sync_reply":
            self.service.mark_sync_acked(p.get("recall_id", ""),
                                         int(p.get("version", 0)),
                                         p.get("scope_keys"))
        elif mtype == "ping":
            self.bus.send("pong", self.addr, env["frm"],
                          {"service": "recall", "tick": self.clock.now()})
        else:
            self.service.store.event("unknown_message", type=mtype, frm=env.get("frm"))

    def sync_scope(self, recall_id: str) -> Dict[str, Any]:
        """把某召回当前版本的受影响键集合同步到寄出端（幂等版本化覆盖）。"""
        r = self.service.recalls[recall_id]
        env = self.bus.send(
            "recall_scope_sync", frm=self.addr, to="mailing",
            payload={"recall_id": recall_id, "target_key": r["target_key"],
                     "status": r["status"], "version": r["scope_version"],
                     "scope_keys": r["scope_keys"]})
        if env.get("to") in self.bus.blocked:
            self.service.mark_sync_pending(recall_id)
        return env

    def reconcile(self) -> List[str]:
        """通信恢复/重启后：重发所有生效召回的最新范围（寄出端按版本幂等覆盖）。"""
        ids: List[str] = []
        for rid, r in self.service.recalls.items():
            if r["status"] == RECALL_EFFECTIVE:
                self.sync_scope(rid)
                ids.append(rid)
        return ids

    def notify_sent_customers(self, rep: Dict[str, Any]) -> List[Dict[str, Any]]:
        """对「已寄出，需通知客户」桶逐件发出召回客户通知（经总线到客户记录端）。

        通知只针对 mail.db 中已落盘 ``sent`` 的命中包裹；拦截桶客户由订单
        终态结论（``conclusion_recall_intercepted``）告知，不在此列。
        """
        notices: List[Dict[str, Any]] = []
        for e in rep.get("sent_notify", []):
            cust = e.get("customer", {})
            b = e.get("glaze_batch", {})
            t = rep.get("target", {})
            text = (
                f"【釉料批次召回通知】召回编号 {rep['recall_id']}：您的订单 "
                f"{e.get('order_id')} 中{e.get('color_cn')}色样品包裹 "
                f"{e.get('parcel_id')}（供货工坊 {e.get('workshop', {}).get('name')}，"
                f"实际用料批次 {b.get('owner_ws_id')}/{b.get('batch_no')}）所用釉料"
                f"属于问题批次 {t.get('ws_id')}/{t.get('batch_no')} 的召回范围。"
                f"该包裹寄出确认已落盘，现通知您留意召回登记与后续换新安排；"
                f"原订单承诺与锁定价格不变。")
            payload = {
                "order_id": e.get("order_id"), "kind": "recall_notification",
                "customer_view": "recall_notice",
                "colors": [e.get("color")], "text": text,
                "tick": self.clock.now(), "recall_id": rep["recall_id"],
                "parcel_id": e.get("parcel_id"),
                "customer_id": cust.get("id"), "customer_name": cust.get("name"),
                "related_batches": [x.get("key") for x in e.get("related_batches", [])],
                "classification": BUCKET_SENT_NOTIFY,
            }
            self.bus.send("customer_notice", frm=self.addr, to="customer",
                          payload=payload,
                          msg_id=f"rnotify-{rep['recall_id']}-{e.get('parcel_id')}")
            notices.append(payload)
        return notices
