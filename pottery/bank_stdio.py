"""独立进程版银行付款接收端：JSON-lines over stdio + SQLite 持久化。

用法::

    python3 -I -m pottery.bank_stdio --state-dir /tmp/bank-state

每行一个 JSON 请求，每行一个 JSON 响应：

    {"id": 1, "op": "ping"}
    {"id": 2, "op": "fund", "amount": 100, "note": "运营补充资金"}
    {"id": 3, "op": "pay", "payment_id": "PAY-1", "ws_id": "jia", "amount": 12}
    {"id": 4, "op": "query", "payment_id": "PAY-1"}
    {"id": 5, "op": "list"}
    {"id": 6, "op": "account"}

银行按 ``payment_id`` 记账，出款 = min(安排金额, 当时账户余额)（可为 0）；
同一付款编号重复 ``pay`` 返回首次最终结果且不二次扣款。进程被 kill 后用同一
``--state-dir`` 重启，账户余额与付款记录都在 ``bank.db`` 中。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict

from .bank import BankService
from .store import Clock


def serve(state_dir: str) -> int:
    svc = BankService(Path(state_dir), Clock())
    sys.stderr.write(f"[bank-stdio] persistent bank receiver ready, db={svc.db_path}\n")
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req: Dict[str, Any] | None = None
        try:
            req = json.loads(line)
            rid = req.get("id")
            op = req.get("op")
            if op == "ping":
                result: Dict[str, Any] = {"pong": True, "db": str(svc.db_path),
                                         "account": svc.account()}
            elif op == "fund":
                result = svc.fund(int(req["amount"]), req.get("note", "stdio_topup"))
            elif op == "pay":
                result = svc.pay(req["payment_id"], req.get("ws_id", ""),
                                 int(req["amount"]))
            elif op == "query":
                row = svc.get_payment(req["payment_id"])
                result = {"ok": row is not None, "payment": row}
            elif op == "list":
                result = {"payments": svc.list_payments()}
            elif op == "account":
                result = svc.account()
            elif op == "events":
                result = {"events": svc.events()}
            else:
                result = {"ok": False, "error": f"unknown op {op!r}"}
            resp = {"id": rid, "result": result}
        except Exception as exc:  # 进程不能因单条请求退出
            resp = {"id": (req or {}).get("id"),
                    "result": {"ok": False,
                               "error": f"{type(exc).__name__}: {exc}"}}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    svc.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="独立持久的模拟银行付款接收端")
    ap.add_argument("--state-dir", required=True, help="SQLite 与状态目录")
    args = ap.parse_args(argv)
    return serve(args.state_dir)


if __name__ == "__main__":
    raise SystemExit(main())
