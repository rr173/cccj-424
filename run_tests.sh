#!/usr/bin/env bash
# 运行全部回归测试（纯标准库 unittest；含独立进程寄出端持久化测试）。
set -euo pipefail
cd "$(dirname "$0")"

echo "==> 单元/剧本回归测试"
python3 -m unittest discover -s tests -v "$@"

echo
echo "==> 也可在 Python 隔离模式下运行（测试文件会自行注入项目根路径）："
echo "    python3 -I -m unittest discover -s tests"
