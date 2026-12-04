"""持久化基础设施：逻辑时钟、原子 JSON 状态、JSONL 审计日志。

每个服务拥有自己的状态目录，互不共享数据库——这正是“各自维护本地色卡”
在工程上的边界。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional


class Clock:
    """确定性逻辑时钟。模拟剧本通过 advance() 推进；真实进程模式可用 RealClock。"""

    def __init__(self, start: int = 0) -> None:
        self._tick = start
        self._lock = threading.Lock()

    def now(self) -> int:
        with self._lock:
            return self._tick

    def advance(self, n: int = 1) -> int:
        with self._lock:
            self._tick += max(0, n)
            return self._tick

    def set(self, t: int) -> None:
        with self._lock:
            self._tick = max(self._tick, t)


class RealClock(Clock):
    """以秒为单位的真实时钟（独立进程服务使用）。"""

    def __init__(self) -> None:  # noqa: D401
        super().__init__(int(time.time()))

    def advance(self, n: int = 1) -> int:  # 真实时钟不可剧本推进
        return self.now()


def ensure_dir(path: Path | str) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def atomic_write_json(path: Path | str, obj: Any) -> None:
    """临时文件 + os.replace 原子落盘，崩溃不会留下半截 JSON。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: Path | str, default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


class JsonlLog:
    """只追加的 JSONL 审计日志（每条消息/事件一行，fsync）。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, record: Dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())

    def read(self) -> Iterator[Dict[str, Any]]:
        if not self.path.exists():
            return
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)


class DurableState:
    """带原子快照与事件日志的状态容器。"""

    def __init__(self, dir_path: Path | str, snapshot_name: str,
                 log_name: str = "events.jsonl") -> None:
        self.dir = ensure_dir(dir_path)
        self.snapshot_path = self.dir / snapshot_name
        self.log = JsonlLog(self.dir / log_name)
        self.data: Dict[str, Any] = read_json(self.snapshot_path, default={})

    def save(self) -> None:
        atomic_write_json(self.snapshot_path, self.data)

    def event(self, kind: str, **detail: Any) -> Dict[str, Any]:
        rec = {"kind": kind, **detail}
        self.log.append(rec)
        return rec
