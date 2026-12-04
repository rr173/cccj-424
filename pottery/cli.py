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
from .store import RealClock, JsonlLog, read_json
from .mailing import MailingService
from .recall import RecallError, RecallService, batch_key

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_cli_ref(text: str) -> dict:
    """解析 ``ws::batch`` 或 ``ws:batch`` 形式的批次引用。"""
    text = text.strip()
    if "::" in text:
        ws, no = text.split("::", 1)
    elif ":" in text:
        ws, no = text.split(":", 1)
    else:
        raise RecallError(f"批次引用 {text!r} 应为 '工坊id::批号'")
    if not ws.strip() or not no.strip():
        raise RecallError(f"批次引用 {text!r} 的工坊/批号不能为空")
    return {"ws_id": ws.strip(), "batch_no": no.strip()}


def _recall_backend(d: Path):
    """打开某运行目录下的召回台账、寄出端 SQLite 与协调器快照。

    召回台账目录会按需创建（register-batch/bind/issue 可对全新目录操作）；
    寄出端与协调器快照仅在已存在时打开，query 会强制要求 mail.db。
    """
    svc = RecallService(d / "recall", RealClock())
    mail = MailingService(d / "mailing", RealClock()) if (d / "mailing").exists() \
        else None
    coord = read_json(d / "coordinator" / "coordinator_state.json", default={}) or {}
    orders = coord.get("orders", {})
    return svc, mail, orders


def _sync_recall_to_mail(svc: RecallService, mail: Optional[MailingService],
                         rid: str) -> None:
    """把召回当前版本范围直接写入独立寄出端 SQLite（CLI 直连模式）。"""
    if mail is None:
        return
    r = svc.recalls[rid]
    mail.sync_recall_scope({
        "recall_id": rid, "target_key": r["target_key"], "status": r["status"],
        "version": r["scope_version"], "scope_keys": r["scope_keys"]})
    svc.mark_synced_direct(rid)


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


# ================= 釉料批次召回后端操作入口 =================
def _cmd_recall_demo(args) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path(args.root) if args.root else PROJECT_ROOT / "runs" / f"recall-demo-{stamp}"
    print("=" * 78)
    print("釉料批次召回服务 · 端到端演示（混批命中 / 回执丢失 / 延迟确认 / 断链恢复）")
    print(f"运行目录：{root}")
    print("=" * 78)
    r = run_scenario("glaze_recall", root, verbose=not args.quiet)
    ok = _print_checks(r.checks, verbose_pass=not args.quiet)
    s = summarize(r.checks)
    print(f"\n剧本小结：{s['passed']}/{s['total']} 条校验通过"
          + ("" if s["failed"] == 0 else f"，失败 {s['failed']}：{s['failed_ids']}"))
    report_path = r.dir / "recall_report.json"
    if report_path.exists():
        trace = json.loads(report_path.read_text(encoding="utf-8"))
        final = trace.get("final_report")
        if final:
            # final_report 是精简签名；用召回台账 + mail.db 重渲染完整中文结果
            try:
                svc, mail, orders = _recall_backend(r.dir)
                rep = svc.query_report(_recall_demo_rid(trace),
                                       mail.all_parcels() if mail else [], orders)
                print("\n" + RecallService.render_report(rep))
            except Exception as exc:  # 渲染失败不影响校验结论
                print(f"（完整报告渲染跳过：{type(exc).__name__}: {exc}）")
        print(f"结构化演示产物：{report_path}")
    print("总体结论：" + ("\033[32m召回演示全部校验通过\033[0m" if r.ok and ok
                          else "\033[31m存在未通过项，请查看上方 FAIL 与 report.json\033[0m"))
    return 0 if r.ok and ok else 1


def _recall_demo_rid(trace: dict) -> str:
    return trace.get("recall_id", "R-GLAZE-2026-001")


def _cmd_recall(args) -> int:
    try:
        d = Path(args.dir)
        svc, mail, orders = _recall_backend(d)
        cmd = args.recall_cmd
        if cmd == "register-batch":
            sources = [_parse_cli_ref(s) for s in (args.source or [])]
            rec = svc.register_batch(args.ws, args.batch, kind=args.kind,
                                    sources=sources, note=args.note or "")
            src_desc = ", ".join(f"{s['ws_id']}::{s['batch_no']}"
                                 for s in rec["sources"]) or "（原料，无来源）"
            print(f"批次已登记：{rec['key']}（{rec['kind']}，来源 {src_desc}）"
                  f"{' [幂等重复]' if rec.get('duplicate') else ''}")
            return 0
        if cmd == "bind":
            ref = _parse_cli_ref(args.batch)
            rec = svc.bind_piece(args.ws, args.piece, ref)
            from .workshop import WorkshopActor
            from .bus import Bus
            ws = WorkshopActor(Bus(), args.ws, args.ws, d / f"ws_{args.ws}",
                               RealClock())
            ws.attach_glaze(args.piece, {"ws_id": ref["ws_id"],
                                         "batch_no": ref["batch_no"],
                                         "key": batch_key(ref["ws_id"], ref["batch_no"])})
            print(f"色片 {args.ws}/{args.piece} 已绑定用料批次 {rec['batch_key']}"
                  f"{' [幂等重复]' if rec.get('duplicate') else ''}")
            return 0
        if cmd == "issue":
            ref = {"ws_id": args.ws, "batch_no": args.batch}
            r = svc.issue_recall(args.recall_id, ref)
            if not args.draft:
                svc.activate_recall(args.recall_id)
                _sync_recall_to_mail(svc, mail, args.recall_id)
            print(f"召回编号 {args.recall_id} 已"
                  f"{'登记（草稿，未生效）' if args.draft else '登记并生效'}："
                  f"问题批次 {batch_key(args.ws, args.batch)}"
                  f"{' [同号同批次幂等]' if r.get('duplicate') else ''}")
            if not args.draft:
                print(f"受影响批次范围 v{svc.recalls[args.recall_id]['scope_version']}："
                      f"{svc.recalls[args.recall_id]['scope_keys']}")
                print(f"查询处置：python3 demo.py recall query --dir {d} "
                      f"--recall-id {args.recall_id}")
            return 0
        if cmd == "activate":
            svc.activate_recall(args.recall_id)
            _sync_recall_to_mail(svc, mail, args.recall_id)
            r = svc.recalls[args.recall_id]
            print(f"召回 {args.recall_id} 已生效；范围 v{r['scope_version']}："
                  f"{r['scope_keys']}（已同步寄出端 mail.db）")
            return 0
        if cmd == "sync":
            ids = [args.recall_id] if args.recall_id else list(svc.recalls)
            for rid in ids:
                r = svc.recalls.get(rid)
                if not r:
                    raise RecallError(f"未知召回编号 {rid}")
                if r["status"] == "effective":
                    _sync_recall_to_mail(svc, mail, rid)
                    print(f"召回 {rid} 范围 v{r['scope_version']} 已重新同步寄出端")
            return 0
        if cmd == "list":
            if not svc.recalls:
                print("（暂无召回单）")
            for rid, r in svc.recalls.items():
                print(f"{rid}  目标={r['target_key']}  状态={r['status']}  "
                      f"范围v{r['scope_version']} 同步={r['sync_state']}  "
                      f"生效tick={r.get('effective_tick')}")
            print(f"台账批次 {len(svc.batches)} 个、片绑定 {len(svc.bindings)} 条")
            return 0
        if cmd == "query":
            if mail is None:
                raise RecallError("寄出端目录不存在，无法以落盘确认结果判定处置")
            rep = svc.query_report(args.recall_id, mail.all_parcels(), orders)
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            else:
                print(RecallService.render_report(rep))
            return 0
        if cmd == "notify":
            if mail is None:
                raise RecallError("寄出端目录不存在，无法生成通知名单")
            rep = svc.query_report(args.recall_id, mail.all_parcels(), orders)
            outbox = JsonlLog(d / "recall" / "notifications.jsonl")
            for e in rep["sent_notify"]:
                c = e["customer"]
                rec = {
                    "recall_id": args.recall_id, "order_id": e["order_id"],
                    "parcel_id": e["parcel_id"], "color": e["color"],
                    "customer_id": c.get("id"), "customer_name": c.get("name"),
                    "workshop": e["workshop"], "glaze_batch": e["glaze_batch"],
                    "related_batches": [b["key"] for b in e["related_batches"]],
                    "mail_status": e["mail_status"],
                    "notice_text": (
                        f"【釉料召回通知】{args.recall_id}：订单 {e['order_id']} "
                        f"{e['color_cn']}色包裹 {e['parcel_id']}（客户 {c.get('name')}）"
                        f"所用批次命中召回范围，包裹已寄出，请联系客户告知召回安排。"),
                }
                outbox.append(rec)
                print(f"→ 通知客户 {c.get('name')}({c.get('id')})："
                      f"订单 {e['order_id']} 包裹 {e['parcel_id']} "
                      f"批次 {e['glaze_batch']['key']}（已寄出）")
            print(f"共 {len(rep['sent_notify'])} 条客户召回通知已写入 "
                  f"{outbox.path}（只含 mail.db 落盘 sent 的命中包裹）")
            return 0
        raise RecallError(f"未知 recall 子命令 {cmd}")
    except RecallError as exc:
        print(f"召回操作失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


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

    p_rdemo = sub.add_parser("recall-demo",
                             help="运行釉料批次召回端到端演示（剧本6，含混批命中与两件时序包裹）")
    p_rdemo.add_argument("--root", default=None, help="运行根目录（默认 runs/recall-demo-时间戳）")
    p_rdemo.add_argument("--quiet", action="store_true", help="不打印逐条 PASS 与剧本日志")
    p_rdemo.set_defaults(func=_cmd_recall_demo)

    p_recall = sub.add_parser("recall", help="釉料批次召回后端操作入口（对运行目录落盘数据操作）")
    rsub = p_recall.add_subparsers(dest="recall_cmd", required=True)

    r_reg = rsub.add_parser("register-batch", help="登记釉料批次（原料/分装/混成，来源须已登记）")
    r_reg.add_argument("--dir", required=True, help="剧本运行目录（含 recall/ mailing/ coordinator/）")
    r_reg.add_argument("--ws", required=True, help="登记工坊 id（批次复合身份的工坊部分）")
    r_reg.add_argument("--batch", required=True, help="批号（工坊内唯一）")
    r_reg.add_argument("--kind", choices=["raw", "repack", "blend"], default=None)
    r_reg.add_argument("--source", action="append", default=[],
                       help="来源批次引用 '工坊id::批号'，可重复；登记后固定")
    r_reg.add_argument("--note", default="")
    r_reg.set_defaults(func=_cmd_recall)

    r_bind = rsub.add_parser("bind", help="把一片实际色片绑定到已登记用料批次")
    r_bind.add_argument("--dir", required=True)
    r_bind.add_argument("--ws", required=True, help="色片所属工坊 id")
    r_bind.add_argument("--piece", required=True, help="色片 id，如 jia-blue-1")
    r_bind.add_argument("--batch", required=True, help="用料批次 '工坊id::批号'")
    r_bind.set_defaults(func=_cmd_recall)

    r_issue = rsub.add_parser("issue", help="按召回编号指定问题批次（默认立即生效并同步寄出端）")
    r_issue.add_argument("--dir", required=True)
    r_issue.add_argument("--recall-id", required=True)
    r_issue.add_argument("--ws", required=True, help="问题批次所属工坊 id")
    r_issue.add_argument("--batch", required=True, help="问题批号")
    r_issue.add_argument("--draft", action="store_true", help="只登记不生效")
    r_issue.set_defaults(func=_cmd_recall)

    r_act = rsub.add_parser("activate", help="让已登记召回生效并重算/同步受影响范围")
    r_act.add_argument("--dir", required=True)
    r_act.add_argument("--recall-id", required=True)
    r_act.set_defaults(func=_cmd_recall)

    r_sync = rsub.add_parser("sync", help="把召回范围重新同步到寄出端 mail.db（恢复对账）")
    r_sync.add_argument("--dir", required=True)
    r_sync.add_argument("--recall-id", default=None, help="缺省同步全部生效召回")
    r_sync.set_defaults(func=_cmd_recall)

    r_list = rsub.add_parser("list", help="列出召回单与台账规模")
    r_list.add_argument("--dir", required=True)
    r_list.set_defaults(func=_cmd_recall)

    r_query = rsub.add_parser("query", help="查询召回处置结果（按包裹两类分组，以 mail.db 落盘为准）")
    r_query.add_argument("--dir", required=True)
    r_query.add_argument("--recall-id", required=True)
    r_query.add_argument("--json", action="store_true", help="输出结构化 JSON")
    r_query.set_defaults(func=_cmd_recall)

    r_notify = rsub.add_parser("notify", help="为「已寄出，需通知客户」桶生成客户通知 outbox")
    r_notify.add_argument("--dir", required=True)
    r_notify.add_argument("--recall-id", required=True)
    r_notify.set_defaults(func=_cmd_recall)
    return ap


def main(argv: List[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
