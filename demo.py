#!/usr/bin/env python3
"""项目根启动器。

保证在 ``python3 -I demo.py ...`` 等隔离模式下（``-I`` 会把脚本目录移出
``sys.path``）也能导入同目录的 ``pottery`` 包。等价于
``python3 -m pottery.cli``，但对调用方式更稳健。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pottery.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
