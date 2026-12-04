"""消息总线与 actor 运行时（进程内、确定性、可注入故障）。

* 所有跨服务通信都是信封消息，全程写入 ``messages.jsonl`` 供校验取证；
* ``blocked`` 模拟链路中断（通信恢复 = 解除阻断）；
* ``replay`` 注入旧回复的重复副本，用于验证“旧回复重复不得恢复已撤报价”；
* actor 崩溃 = 从总线注销对象并清除其在途消息，持久状态仍在磁盘；
  重启 = 用同一状态目录新建 actor 并执行恢复逻辑；
* 定时消息（超时/轮询）进入按 tick 排序的调度堆，不会挡住同刻已到期的
  普通消息。
"""
from __future__ import annotations

import heapq
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Set

from .model import make_envelope
from .store import Clock, JsonlLog


class Actor:
    addr: str = "actor"

    def __init__(self, bus: "Bus") -> None:
        self.bus = bus

    def receive(self, env: Dict[str, Any]) -> None:
        raise NotImplementedError

    def on_start(self) -> None:
        """重启后钩子（协调服务在此执行恢复）。"""


class Bus:
    def __init__(self, clock: Optional[Clock] = None,
                 message_log: Optional[JsonlLog] = None) -> None:
        self.clock = clock or Clock()
        self.log = message_log
        self.actors: Dict[str, Actor] = {}
        self.queue: Deque[Dict[str, Any]] = deque()   # 已到期、按发送顺序投递
        self._scheduled: List[tuple] = []             # (deliver_tick, seq, env)
        self._heap_seq = 0
        self.blocked: Set[str] = set()
        self._seq = 0
        self.delivered: List[Dict[str, Any]] = []
        self.dropped: List[Dict[str, Any]] = []
        self.error_count = 0

    # ---------- 注册 / 链路控制 ----------
    def register(self, actor: Actor) -> None:
        self.actors[actor.addr] = actor

    def unregister(self, addr: str) -> Optional[Actor]:
        return self.actors.pop(addr, None)

    def set_link(self, addr: str, up: bool) -> None:
        if up:
            self.blocked.discard(addr)
        else:
            self.blocked.add(addr)
        self._log_transport("link_changed", {"addr": addr, "up": up,
                                              "tick": self.clock.now()})

    # ---------- 发送 ----------
    def _next_id(self) -> str:
        self._seq += 1
        return f"msg-{self._seq:06d}"

    def _enqueue(self, env: Dict[str, Any]) -> None:
        dt = int(env.get("deliver_tick", env.get("tick", self.clock.now())))
        env["deliver_tick"] = dt
        if dt <= self.clock.now():
            self.queue.append(env)
        else:
            self._heap_seq += 1
            heapq.heappush(self._scheduled, (dt, self._heap_seq, env))

    def send(self, msg_type: str, frm: str, to: str,
              payload: Dict[str, Any] | None = None,
              corr: str | None = None,
              msg_id: str | None = None,
              deliver_tick: int | None = None) -> Dict[str, Any]:
        env = make_envelope(msg_type, frm, to, payload or {},
                            msg_id=msg_id or self._next_id(),
                            corr=corr, tick=self.clock.now())
        if deliver_tick is not None:
            env["deliver_tick"] = deliver_tick
        self._log_transport("send", env)
        if to in self.blocked:
            self._log_transport("blocked", {"env_id": env["id"], "to": to,
                                            "type": env["type"]})
            self.dropped.append(env)
            return env
        self._enqueue(env)
        return env

    def send_env(self, env: Dict[str, Any]) -> Dict[str, Any]:
        env.setdefault("id", self._next_id())
        env.setdefault("tick", self.clock.now())
        self._log_transport("send", env)
        if env["to"] in self.blocked:
            self._log_transport("blocked", {"env_id": env["id"], "to": env["to"],
                                            "type": env["type"]})
            self.dropped.append(env)
            return env
        self._enqueue(env)
        return env

    def replay(self, original_env: Dict[str, Any], *, tag: str = "replay") -> Dict[str, Any]:
        """把一条历史信封复制为重复投递（旧回复重复）。"""
        copy = dict(original_env)
        copy["id"] = self._next_id()
        copy["replay"] = True
        copy["replay_of"] = original_env.get("id")
        copy["replay_tag"] = tag
        copy["tick"] = self.clock.now()
        copy["deliver_tick"] = self.clock.now()
        # 重放是新的一次投递尝试；保留原 payload（含旧 round_id / quote_id）
        self._log_transport("replay_inject", {"new_id": copy["id"],
                                             "replay_of": copy["replay_of"],
                                             "type": copy["type"],
                                             "to": copy["to"],
                                             "tag": tag})
        if copy["to"] in self.blocked:
            self._log_transport("blocked", {"env_id": copy["id"], "to": copy["to"],
                                            "type": copy["type"], "replay": True})
            self.dropped.append(copy)
            return copy
        self._enqueue(copy)
        return copy

    # ---------- 投递 ----------
    def _log_transport(self, event: str, detail: Dict[str, Any]) -> None:
        if self.log is not None:
            self.log.append({"event": event, "tick": self.clock.now(), **detail})

    def _promote_due(self) -> None:
        now = self.clock.now()
        while self._scheduled and self._scheduled[0][0] <= now:
            _, _, env = heapq.heappop(self._scheduled)
            self.queue.append(env)

    def pump_one(self) -> bool:
        """投递一条到期消息；返回是否实际投递了一条。"""
        self._promote_due()
        if not self.queue:
            return False
        env = self.queue.popleft()
        to = env["to"]
        actor = self.actors.get(to)
        if actor is None:
            self._log_transport("no_actor", {"env_id": env["id"], "to": to,
                                             "type": env["type"]})
            self.dropped.append(env)
            return True
        self.delivered.append(env)
        self._log_transport("deliver", {"env_id": env["id"], "to": to,
                                        "type": env["type"],
                                        "corr": env.get("corr"),
                                        "replay": bool(env.get("replay"))})
        try:
            actor.receive(env)
        except Exception as exc:  # 单条消息失败不应拖垮整个模拟
            self.error_count += 1
            self._log_transport("handler_error",
                                {"env_id": env["id"], "to": to,
                                 "error": f"{type(exc).__name__}: {exc}"})
            raise
        return True

    def pump_due(self, max_steps: int = 100000) -> int:
        n = 0
        while n < max_steps and self.pump_one():
            n += 1
        return n

    def pending_future_tick(self) -> Optional[int]:
        return self._scheduled[0][0] if self._scheduled else None

    def purge_addressed_to(self, addr: str, reason: str = "actor_crashed") -> int:
        """崩溃模拟：丢弃队列与调度堆中发往已崩溃 actor 的在途消息。"""
        kept: Deque[Dict[str, Any]] = deque()
        purged = 0
        while self.queue:
            env = self.queue.popleft()
            if env.get("to") == addr:
                self._log_transport("crash_purge",
                                    {"env_id": env.get("id"), "type": env.get("type"),
                                     "to": addr, "reason": reason})
                self.dropped.append(env)
                purged += 1
            else:
                kept.append(env)
        self.queue = kept
        kept_heap: List[tuple] = []
        while self._scheduled:
            dt, seq, env = heapq.heappop(self._scheduled)
            if env.get("to") == addr:
                self._log_transport("crash_purge",
                                    {"env_id": env.get("id"), "type": env.get("type"),
                                     "to": addr, "reason": reason, "scheduled": True})
                self.dropped.append(env)
                purged += 1
            else:
                kept_heap.append((dt, seq, env))
        self._scheduled = kept_heap
        heapq.heapify(self._scheduled)
        return purged
