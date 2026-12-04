"""独立进程版寄出接收端：JSON-lines over stdio + SQLite 持久化。

用法::

    python3 -I -m pottery.mailing_stdio --state-dir /tmp/mail-state

每行一个 JSON 请求，每行一个 JSON 响应：

    {"id": 1, "op": "receive", "parcel": {...}}
    {"id": 2, "op": "confirm_sent", "parcel_id": "parcel-app-1-blue"}
    {"id": 3, "op": "order_status", "order_id": "app-1"}
    {"id": 4, "op": "recall_sync", "recall": {"recall_id": "R1",
        "target_key": "jia::G1", "status": "effective", "version": 1,
        "scope_keys": ["jia::G1", "bing::MIX"]}}

召回范围持久化在 mail.db 的 recalls/recall_scopes 表；范围命中的包裹
confirm_sent 返回 ``{"ok": false, "reason": "recall_blocked"}``，进程重启后仍生效。
进程被 kill 后用同一 ``--state-dir`` 重启，所有包裹与确认仍在 mail.db 中。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict

from .mailing import MailingService
from .store import Clock


def serve(state_dir: str) -> int:
    svc = MailingService(Path(state_dir), Clock())
    sys.stderr.write(f"[mailing-stdio] persistent receiver ready, db={svc.db_path}\n")
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            rid = req.get("id")
            op = req.get("op")
            if op == "ping":
                result: Dict[str, Any] = {"pong": True, "db": str(svc.db_path)}
            elif op == "receive":
                result = svc.receive_parcel(req["parcel"])
            elif op == "confirm_sent":
                result = svc.confirm_sent(req["parcel_id"], req.get("note", "stdio_confirm"))
            elif op == "order_status":
                result = svc.order_status(req["order_id"])
            elif op == "all_parcels":
                result = {"parcels": svc.all_parcels()}
            elif op == "events":
                result = {"events": svc.events()}
            elif op == "recall_sync":
                # 召回服务把版本化受影响批次键集合同步进独立寄出端 SQLite
                result = svc.sync_recall_scope(req["recall"])
            elif op == "recall_check":
                result = {"hit": svc.active_recall_for_batch(req.get("glaze_batch_key"))}
            else:
                result = {"ok": False, "error": f"unknown op {op!r}"}
            resp = {"id": rid, "result": result}
        except Exception as exc:  # 进程不能因单条请求退出
            resp = {"id": None, "result": {"ok": False,
                                           "error": f"{type(exc).__name__}: {exc}"}}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    svc.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="独立持久的样品寄出模拟接收端")
    ap.add_argument("--state-dir", required=True, help="SQLite 与状态目录")
    args = ap.parse_args(argv)
    return serve(args.state_dir)


if __name__ == "__main__":
    raise SystemExit(main())
