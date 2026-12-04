"""命令行入口。

子命令
------
demo      运行全部故障/价格逆转剧本并输出中文校验报告（默认）
scenario  运行单个剧本
verify    对已落盘的剧本目录（或包含 summary.json 的运行根）重做不变量校验
mail-server  启动独立进程版寄出接收端（stdio JSON-lines）

示例
----
    python3 -I -m pottery.cli demo
    python3 -I -m pottery.cli scenario headline_quote4
    python3 -I -m pottery.cli verify runs/demo-20261204-120000/reversal_trap
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import List

from .scenarios import SCENARIO_NAMES, SCENARIO_TITLES, run_all, run_scenario
from .verifier import summarize, verify_directory

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _print_checks(checks, verbose_pass: bool = True) -> bool:
    all_ok = True
    for c in checks:
        if c.ok:
            if verbose_pass:
                print(f"  \033[32m[PASS]\033[0m {c.check_id}  {c.detail}")
        else:
            all_ok = False
            print(f"  \033[31m[FAIL]\033[0m {c.check_id}  {c.detail}")
    return all_ok


def _cmd_demo(args) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path(args.root) if args.root else PROJECT_ROOT / "runs" / f"demo-{stamp}"
    only = args.only or None
    print("=" * 78)
    print("社区陶艺工坊 · 双色订样协调模拟（故障 / 价格逆转 / 重放 / 恢复）")
    print(f"运行目录：{root}")
    print("=" * 78)
    results = run_all(root, only=only, verbose=not args.quiet)
    overall = True
    for r in results:
        print("\n" + "─" * 78)
        print(f"■ {r.name} — {SCENARIO_TITLES[r.name]}")
        print(f"  产物目录：{r.dir}")
        ok = _print_checks(r.checks, verbose_pass=not args.quiet)
        overall = overall and r.ok and ok
        s = summarize(r.checks)
        print(f"  小结：{s['passed']}/{s['total']} 条校验通过"
              + ("" if s["failed"] == 0 else f"，失败 {s['failed']}：{s['failed_ids']}"))
        if r.report.get("error"):
            print(f"  \033[31m剧本异常：{r.report['error'][:500]}\033[0m")
    print("\n" + "=" * 78)
    literal = [r for r in results if r.name == "overlap_quote4_literal"]
    if literal:
        hc = [c for c in literal[0].checks if c.check_id.startswith("S0-01")]
        for c in hc:
            print(f" 题例报价4直证: {'✓' if c.ok else '✗'} {c.detail}")
    headline = [r for r in results if r.name == "headline_quote4"]
    if headline:
        hc = [c for c in headline[0].checks if c.check_id.startswith("S1-01")]
        for c in hc:
            print(f" 多工坊真实区间报价4: {'✓' if c.ok else '✗'} {c.detail}")
    print("总体结论：" + ("\033[32m全部剧本与不变量校验通过\033[0m" if overall
                          else "\033[31m存在未通过项，请查看上方 FAIL 与 report.json\033[0m"))
    print(f"结构化报告：{Path(root) / 'summary.json'} 及各剧本 report.json")
    print("=" * 78)
    return 0 if overall else 1


def _cmd_scenario(args) -> int:
    if args.name not in SCENARIO_NAMES:
        print(f"未知剧本 {args.name}；可选：{SCENARIO_NAMES}", file=sys.stderr)
        return 2
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path(args.root) if args.root else PROJECT_ROOT / "runs" / f"one-{stamp}"
    print(f"运行剧本 {args.name}（{SCENARIO_TITLES[args.name]}）于 {root}")
    r = run_scenario(args.name, root, verbose=not args.quiet)
    _print_checks(r.checks)
    print(f"\n{'PASS' if r.ok else 'FAIL'}：{r.dir / 'report.json'}")
    return 0 if r.ok else 1


def _cmd_verify(args) -> int:
    target = Path(args.dir)
    scenario_dirs: List[Path] = []
    if (target / "summary.json").exists():
        summary = json.loads((target / "summary.json").read_text(encoding="utf-8"))
        for item in summary.get("scenarios", []):
            scenario_dirs.append(Path(item["dir"]))
    elif (target / "report.json").exists() or (target / "messages.jsonl").exists():
        scenario_dirs.append(target)
    else:
        # 也允许传入包含多个剧本目录的父目录
        scenario_dirs = [p for p in sorted(target.iterdir())
                         if (p / "messages.jsonl").exists()]
    if not scenario_dirs:
        print(f"未在 {target} 找到可校验的剧本目录", file=sys.stderr)
        return 2
    overall = True
    for d in scenario_dirs:
        checks = verify_directory(d)
        s = summarize(checks)
        print(f"\n■ 校验 {d}：{s['passed']}/{s['total']} 通过")
        for c in checks:
            if not c.ok or args.verbose:
                print(f"  {'[PASS]' if c.ok else '[FAIL]'} {c.check_id}  {c.detail}")
        overall = overall and s["failed"] == 0
    return 0 if overall else 1


def _cmd_mail_server(args) -> int:
    from .mailing_stdio import serve
    return serve(args.state_dir)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pottery",
                                 description="社区陶艺工坊双色订样协调模拟")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_demo = sub.add_parser("demo", help="运行全部剧本")
    p_demo.add_argument("--root", default=None, help="运行根目录（默认 runs/demo-时间戳）")
    p_demo.add_argument("--only", nargs="+", choices=SCENARIO_NAMES, default=None)
    p_demo.add_argument("--quiet", action="store_true", help="不打印逐条 PASS 与剧本日志")
    p_demo.set_defaults(func=_cmd_demo)

    p_one = sub.add_parser("scenario", help="运行单个剧本")
    p_one.add_argument("name", choices=SCENARIO_NAMES)
    p_one.add_argument("--root", default=None)
    p_one.add_argument("--quiet", action="store_true")
    p_one.set_defaults(func=_cmd_scenario)

    p_ver = sub.add_parser("verify", help="校验已落盘剧本")
    p_ver.add_argument("dir", help="剧本目录或包含 summary.json 的运行根")
    p_ver.add_argument("-v", "--verbose", action="store_true")
    p_ver.set_defaults(func=_cmd_verify)

    p_mail = sub.add_parser("mail-server", help="独立进程寄出接收端（stdio）")
    p_mail.add_argument("--state-dir", required=True)
    p_mail.set_defaults(func=_cmd_mail_server)
    return ap


def main(argv: List[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
