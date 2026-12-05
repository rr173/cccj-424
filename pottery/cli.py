"""命令行入口。

子命令
------
demo      运行全部故障/价格逆转/召回/结算剧本并输出中文校验报告（默认）
scenario  运行单个剧本
verify    对已落盘的剧本目录（或包含 summary.json 的运行根）重做不变量校验
mail-server    启动独立进程版寄出接收端（stdio JSON-lines）
bank-server    启动独立进程版银行付款接收端（stdio JSON-lines + SQLite）
recall    釉料批次召回后端操作（register-batch/bind/issue/activate/sync/query/notify）
recall-demo    运行剧本6 召回端到端演示
settle    工坊货款结算后端操作（ingest/refund/pay/bank-pay/reconcile/query）
bank      独立银行账户运营（fund/status）
settlement-demo 运行剧本7 货款结算端到端演示
firing    共用窑炉烧制调度后端操作（init/advance/recipe-add/kiln-add/order-add/
          shutdown-add/plan/instructions/open/confirm/query）
firing-demo 运行剧本8 烧制调度端到端演示

示例
----
    python3 -I -m pottery.cli demo
    python3 -I -m pottery.cli scenario workshop_settlement
    python3 -I -m pottery.cli settle query --dir runs/demo-<时间戳>/workshop_settlement
    python3 -I -m pottery.cli verify runs/demo-<时间戳>
    python3 -I -m pottery.cli firing-demo --root /tmp/my-firing
    python3 -I -m pottery.cli firing query --dir runs/firing-demo-<时间戳>/kiln_scheduling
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
from .bank import BankError, BankService
from .settlement import (SettlementError, SettlementService,
                         PAY_IN_FLIGHT)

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


# ================= 工坊货款结算 / 独立银行后端操作入口 =================
def _settle_backend(d: Path):
    """打开某运行目录下的结算台账、寄出端 SQLite 与独立银行 SQLite。

    结算台账与银行库按需创建（settle ingest/refund/pay、bank fund 可对
    全新目录操作）；寄出端仅在已存在时打开（ingest 强制要求 mail.db）。
    """
    svc = SettlementService(d / "settlement", RealClock())
    mail = MailingService(d / "mailing", RealClock()) if (d / "mailing").exists() \
        else None
    bank = BankService(d / "bank", RealClock()) if (d / "bank").exists() else None
    return svc, mail, bank


def _cmd_settlement_demo(args) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path(args.root) if args.root else PROJECT_ROOT / "runs" / f"settlement-demo-{stamp}"
    print("=" * 78)
    print("工坊货款结算服务 · 端到端演示（两笔在途付款期间退款 / 银行部分到账回执丢失 / "
          "双端重启对账 / 新收入结转欠款 / 召回兄弟片对照）")
    print(f"运行目录：{root}")
    print("=" * 78)
    r = run_scenario("workshop_settlement", root, verbose=not args.quiet)
    ok = _print_checks(r.checks, verbose_pass=not args.quiet)
    s = summarize(r.checks)
    print(f"\n剧本小结：{s['passed']}/{s['total']} 条校验通过"
          + ("" if s["failed"] == 0 else f"，失败 {s['failed']}：{s['failed_ids']}"))
    d = r.dir
    report_path = d / "settlement_report.json"
    if report_path.exists():
        try:
            svc = SettlementService(d / "settlement", RealClock())
            print("\n" + SettlementService.render_all(svc.all_workshops_view()))
            trace = json.loads(report_path.read_text(encoding="utf-8"))
            print(f"\n阶段快照与最终结构化产物：{report_path}")
            print("规定剧情节点：" + "、".join(
                k for k, v in trace.get("required_beats", {}).items() if v))
        except Exception as exc:  # 渲染失败不影响校验结论
            print(f"（结算核对单渲染跳过：{type(exc).__name__}: {exc}）")
    print("总体结论：" + ("\033[32m货款结算演示全部校验通过\033[0m" if r.ok and ok
                          else "\033[31m存在未通过项，请查看上方 FAIL 与 report.json\033[0m"))
    return 0 if r.ok and ok else 1


def _cmd_settle(args) -> int:
    try:
        d = Path(args.dir)
        svc, mail, bank = _settle_backend(d)
        cmd = args.settle_cmd
        if cmd == "ingest":
            if mail is None:
                raise SettlementError("寄出端目录不存在（缺少 mailing/mail.db），"
                                     "无法以已确认寄出包裹确认收入")
            res = svc.ingest_mailing(mail.all_parcels())
            print(f"收入入账完成：新增 {res['new_revenue_count']} 笔、"
                  f"合计 {res['new_revenue_amount']} 元；"
                  f"已入账幂等跳过 {res['skipped_existing']} 笔")
            for ws, b in sorted(res["by_workshop"].items()):
                print(f"  · 工坊 {ws}: 新增 {b['count']} 笔 / {b['amount']} 元")
            return 0
        if cmd == "refund":
            rec = svc.register_refund(args.refund_id, args.parcel, args.amount)
            print(f"退款 {args.refund_id} 已登记（原包裹 {args.parcel}，"
                  f"{args.amount} 元，工坊 {rec['ws_id']}）"
                  f"{' [同内容幂等]' if rec.get('duplicate') else ''}："
                  f"已抵扣收回 {rec['recovered']}，尚未收回 "
                  f"{rec['amount'] - rec['recovered']}（{rec['status']}）")
            for lk in rec.get("links", []):
                print(f"  逐笔抵扣 → 包裹 {lk['parcel_id']}：{lk['amount']} 元"
                      f"（{lk['link_id']}）")
            return 0
        if cmd == "pay":
            rec = svc.schedule_payment(args.payment_id, args.ws, args.cap)
            print(f"付款 {args.payment_id} 已受理给工坊 {args.ws}"
                  f"（上限 {args.cap} 元）"
                  f"{' [同内容幂等返回原安排]' if rec.get('duplicate') else ''}")
            print(f"  固定安排金额：{rec['arranged_amount']} 元；逐包裹分配（原顺序）：")
            for a in rec["allocations"]:
                print(f"    - {a['parcel_id']}: {a['amount']} 元")
            print("  该份额在银行最终结果明确前为在途，不能再用于抵扣或其他付款；"
                  "可用 settle bank-pay 向独立银行出款、settle reconcile 对账")
            return 0
        if cmd == "bank-pay":
            # CLI 直连独立银行 SQLite：按付款编号记账出款，并立即把结果落结算账
            if bank is None:
                bank = BankService(d / "bank", RealClock())
            rec = svc.payments.get(args.payment_id)
            if rec is None:
                raise SettlementError(f"结算台账中没有付款编号 {args.payment_id}，"
                                     f"请先 settle pay 受理")
            if rec["status"] == PAY_IN_FLIGHT:
                bro = bank.pay(args.payment_id, rec["ws_id"], rec["arranged_amount"])
                applied = svc.apply_bank_result(args.payment_id, bro)
                print(f"银行记账 {args.payment_id}：安排 {bro['arranged_amount']} → "
                      f"实际出款 {bro['paid_amount']} 元"
                      f"{'（部分到账）' if bro['paid_amount'] < bro['arranged_amount'] else ''}"
                      f"{'（零出款）' if bro['paid_amount'] == 0 else ''}"
                      f"{' [银行侧幂等重送]' if bro.get('duplicate') else ''}；"
                      f"账户余额 {bro['balance_after']}")
                for a in applied.get("arrivals", []):
                    print(f"  逐包裹到账：{a['parcel_id']} 安排 {a['arranged']} "
                          f"→ 实际 {a['arrived']}")
            else:
                print(f"付款 {args.payment_id} 在结算侧已结清"
                      f"（银行最终出款 {rec['bank_paid_amount']} 元），不重复出款")
            return 0
        if cmd == "reconcile":
            if bank is None:
                raise SettlementError("银行目录不存在（缺少 bank/bank.db），无法对账")
            if args.payment_id:
                row = bank.get_payment(args.payment_id)
                if row is None:
                    raise SettlementError(f"银行台账中没有付款编号 {args.payment_id}")
                rec = svc.payments.get(args.payment_id)
                if rec is None:
                    raise SettlementError(f"结算台账中没有付款编号 {args.payment_id}")
                if rec["status"] == PAY_IN_FLIGHT:
                    svc.apply_bank_result(args.payment_id, row)
                    applied = [args.payment_id]
                else:
                    applied = []
            else:
                applied = svc.reconcile_from_bank(bank)
            if applied:
                print(f"对账完成：补落在途付款最终结果 {applied}")
                for pid in applied:
                    p = svc.payments[pid]
                    print(f"  · {pid}：银行出款 {p['bank_paid_amount']} 元；"
                          f"逐包裹到账 {[(a['parcel_id'], a['arrived']) for a in p['arrivals']]}")
            else:
                print("对账完成：没有需要补落的在途付款（所有付款均已有最终结果）")
            return 0
        if cmd == "query":
            view = svc.workshop_view(args.ws) if args.ws else svc.all_workshops_view()
            if args.json:
                payload = {"settlement": view}
                if bank is not None:
                    payload["bank"] = {"account": bank.account(),
                                       "payments": bank.list_payments()}
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            elif args.ws:
                print(SettlementService.render_workshop(view))
            else:
                print(SettlementService.render_all(view))
            return 0
        raise SettlementError(f"未知 settle 子命令 {cmd}")
    except (SettlementError, BankError) as exc:
        print(f"结算操作失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


def _cmd_bank(args) -> int:
    try:
        d = Path(args.dir)
        bank = BankService(d / "bank", RealClock())
        if args.bank_cmd == "fund":
            res = bank.fund(args.amount, args.note or "cli_topup")
            print(f"银行付款账户已补充资金 {res['funded']} 元："
                  f"余额 {res['balance_before']} → {res['balance_after']}")
            return 0
        if args.bank_cmd == "status":
            acc = bank.account()
            pays = bank.list_payments()
            if args.json:
                print(json.dumps({"account": acc, "payments": pays},
                                 ensure_ascii=False, indent=2))
            else:
                print(f"银行付款账户（{bank.db_path}）：可用余额 {acc['balance']} 元")
                if not pays:
                    print("  （暂无付款记账）")
                for p in pays:
                    print(f"  · {p['payment_id']}｜工坊 {p['ws_id']}｜"
                          f"安排 {p['arranged_amount']}｜实际出款 {p['paid_amount']}"
                          f"｜状态 {p['status']}｜重送计数 {p['duplicate_count']}"
                          f"｜出款后余额 {p['balance_after']}")
            return 0
        raise BankError(f"未知 bank 子命令 {args.bank_cmd}")
    except BankError as exc:
        print(f"银行操作失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


def _cmd_bank_server(args) -> int:
    from .bank_stdio import serve
    return serve(args.state_dir)


# ================= 共用窑炉烧制调度后端操作入口 =================
def _firing_backend(d: Path):
    """打开某运行目录下的烧制调度台账（firing/），时钟从落盘刻度恢复（不倒退）。

    入库 sink 直连该目录下各工坊的 workshop_state.json（复用 WorkshopActor 的
    幂等 ``receive_fired_pieces``），因此 CLI confirm 与剧本 / actor 走同一
    套按工单确定性片号的入库逻辑。
    """
    from .firing import FiringService
    from .store import Clock
    from .bus import Bus
    from .workshop import WorkshopActor

    st = read_json(d / "firing" / "firing_state.json", default={}) or {}
    clk = Clock(int(st.get("tick", 0) or 0))
    svc = FiringService(d / "firing", clk)

    ws_actors: dict = {}

    def sink(req: dict) -> dict:
        ws_id = req["ws_id"]
        if ws_id not in ws_actors:
            wst = read_json(d / f"ws_{ws_id}" / "workshop_state.json", default={}) or {}
            ws_actors[ws_id] = WorkshopActor(
                Bus(clk), ws_id, wst.get("name", ws_id),
                d / f"ws_{ws_id}", clk)
        return ws_actors[ws_id].receive_fired_pieces(
            req["order_id"], req["color"], int(req["qualified"]),
            recipe_id=req.get("recipe_id"),
            confirmed_tick=req.get("confirmed_tick"))

    svc.attach_inventory_sink(sink)
    return svc


def _parse_result_map(text: str) -> dict:
    """解析 ``WO-01=2,WO-02=1`` 形式的合格片数映射。"""
    out: dict = {}
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"合格片数项 {part!r} 应为 工单编号=非负整数")
        oid, val = part.split("=", 1)
        out[oid.strip()] = int(val.strip())
    return out


def _cmd_firing_demo(args) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path(args.root) if args.root else PROJECT_ROOT / "runs" / f"firing-demo-{stamp}"
    print("=" * 78)
    print("共用窑炉烧制调度 · 端到端演示（停窑改排 / 旧指令迟到被拒 / 新指令开烧 / "
          "合格片入库接入既有订样与本地售卖 / 重启恢复）")
    print(f"运行目录：{root}")
    print("=" * 78)
    r = run_scenario("kiln_scheduling", root, verbose=not args.quiet)
    ok = _print_checks(r.checks, verbose_pass=not args.quiet)
    s = summarize(r.checks)
    print(f"\n剧本小结：{s['passed']}/{s['total']} 条校验通过"
          + ("" if s["failed"] == 0 else f"，失败 {s['failed']}：{s['failed_ids']}"))
    ledger = r.dir / "firing_ledger.txt"
    if ledger.exists():
        print("\n" + ledger.read_text(encoding="utf-8")[:6000])
    print(f"结构化产物：{r.dir / 'firing_report.json'}、{ledger}")
    print("后端操作示例：python3 -m pottery.cli firing query "
          f"--dir {r.dir}")
    print("总体结论：" + ("\033[32m烧制调度演示全部校验通过\033[0m" if r.ok and ok
                          else "\033[31m存在未通过项，请查看上方 FAIL 与 report.json\033[0m"))
    return 0 if r.ok and ok else 1


def _cmd_firing(args) -> int:
    from .firing import FiringError, FiringService
    try:
        d = Path(args.dir)
        svc = _firing_backend(d)
        cmd = args.firing_cmd
        if cmd == "init":
            if args.horizon:
                svc.configure_horizon(args.horizon)
            print(f"烧制调度台账已就绪：{d / 'firing'}（生产时段 "
                  f"[0,{svc.data['horizon']})，当前 t={svc.clock.now()}）")
            return 0
        if cmd == "advance":
            t = svc.advance_time(n=args.n or 0, to=args.to)
            print(f"逻辑时钟推进至 t={t}（单调不倒退；重启后从落盘 tick 恢复）")
            return 0
        if cmd == "recipe-add":
            rec = svc.add_recipe(args.recipe_id, args.duration)
            print(f"配方 {args.recipe_id} 烧制时长 {args.duration} 刻度"
                  f"{' [同内容幂等]' if rec.get('duplicate') else ' 已登记'}")
            return 0
        if cmd == "kiln-add":
            rec = svc.add_kiln(args.kiln_id, args.capacity,
                               [r.strip() for r in args.recipes.split(",") if r.strip()],
                               name=args.name)
            print(f"窑 {args.kiln_id}（{rec['name']}）容量 {args.capacity}，"
                  f"可烧配方 {rec['recipes']}{' [同配置幂等]' if rec.get('duplicate') else ''}")
            return 0
        if cmd == "order-add":
            wst = read_json(d / f"ws_{args.ws}" / "workshop_state.json", default={}) or {}
            colors = list((wst.get("color_cards") or {}).keys()) if wst else None
            rec = svc.add_order(args.order_id, args.ws, args.color, args.recipe,
                                args.qty, args.earliest, args.deadline,
                                workshop_colors=colors)
            print(f"工单 {args.order_id}：工坊 {args.ws} / {args.color} / "
                  f"配方 {args.recipe} / {args.qty} 片 / "
                  f"[{args.earliest},{args.deadline}]"
                  f"{' [同内容幂等]' if rec.get('duplicate') else ' 已受理'}")
            return 0
        if cmd == "shutdown-add":
            rec = svc.register_shutdown(args.kiln, args.start, args.end,
                                        shutdown_id=args.id)
            print(f"停窑区间 {rec['shutdown_id']} {args.kiln} [{args.start},{args.end})"
                  f"{' [同编号同区间幂等]' if rec.get('duplicate') else ' 已登记'}；"
                  "随后可用 firing plan 改排未开炉工单")
            return 0
        if cmd in ("plan", "schedule"):
            view = svc.replan(reason=args.reason or "cli_plan")
            plan = view["current_plan"]
            if args.json:
                print(json.dumps(view, ensure_ascii=False, indent=2, default=str))
            else:
                print(FiringService.render_query(view))
            return 0
        if cmd == "instructions":
            view = svc.plan_view()
            if args.json:
                print(json.dumps(list(view["loads"].values()), ensure_ascii=False,
                                 indent=2, default=str))
            else:
                for ld in sorted(view["loads"].values(),
                                key=lambda l: (l["start_tick"], l["kiln_id"],
                                               l["instruction_id"])):
                    print(f"{ld['instruction_id']} {ld['status']:<10} {ld['kiln_id']} "
                          f"t={ld['start_tick']}->{ld['end_tick']} "
                          f"{ld['recipe_id']} 工单 {','.join(ld['order_ids'])} "
                          f"({ld['piece_total']} 片)"
                          + (f" 作废→{ld.get('superseded_by')}"
                             if ld["status"] == "superseded" else ""))
            return 0
        if cmd == "open":
            res = svc.open_firing(args.instruction)
            print(f"开炉指令 {args.instruction}：{res['kiln_id']} t="
                  f"{res['opened_tick']}→{res['actual_end_tick']}，"
                  f"工单 {','.join(res['order_ids'])}，{res['piece_total']} 片"
                  f"{' [重送返回原结果]' if res.get('duplicate') else ' [实际开炉]'}")
            return 0
        if cmd == "confirm":
            results = _parse_result_map(args.result)
            cf = svc.confirm_load(args.load, results)
            print(f"炉次 {args.load} 完工确认 {cf['confirm_id']}（t={cf['confirmed_tick']}）"
                  f"{' [相同结果重提，返回原确认]' if cf.get('duplicate') else ''}：")
            for oid, q in cf["results"].items():
                rcpt = cf["receipts"][oid]
                print(f"  · 工单 {oid}：合格 {q} 片 → 工坊 {rcpt['ws_id']} {rcpt['color']} "
                      f"入库 {len(rcpt['piece_ids'])} 片 {rcpt['piece_ids']}"
                      + ("（零合格，不入库）" if q == 0 else ""))
            return 0
        if cmd == "query":
            view = svc.query()
            if args.json:
                print(json.dumps(view, ensure_ascii=False, indent=2, default=str))
            else:
                print(FiringService.render_query(view))
            return 0
        print(f"未知 firing 子命令 {cmd}", file=sys.stderr)
        return 2
    except FiringError as exc:
        print(f"[firing 拒绝] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"[参数错误] {exc}", file=sys.stderr)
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

    p_bank_server = sub.add_parser("bank-server",
                                   help="独立进程银行付款接收端（stdio JSON-lines + SQLite）")
    p_bank_server.add_argument("--state-dir", required=True)
    p_bank_server.set_defaults(func=_cmd_bank_server)

    p_sdemo = sub.add_parser("settlement-demo",
                             help="运行工坊货款结算端到端演示（剧本7：在途付款/退款抵扣/"
                                  "部分到账回执丢失/重启对账/新收入结转）")
    p_sdemo.add_argument("--root", default=None, help="运行根目录（默认 runs/settlement-demo-时间戳）")
    p_sdemo.add_argument("--quiet", action="store_true", help="不打印逐条 PASS 与剧本日志")
    p_sdemo.set_defaults(func=_cmd_settlement_demo)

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

    # ---------- 工坊货款结算后端操作入口 ----------
    p_settle = sub.add_parser("settle", help="工坊货款结算后端操作（对运行目录落盘数据操作）")
    ssub = p_settle.add_subparsers(dest="settle_cmd", required=True)

    s_ingest = ssub.add_parser("ingest",
                               help="从寄出端 mail.db 把所有已确认寄出包裹确认为收入（每包裹一次、取原锁定价）")
    s_ingest.add_argument("--dir", required=True, help="剧本运行目录（含 mailing/，结算目录按需创建）")
    s_ingest.set_defaults(func=_cmd_settle)

    s_refund = ssub.add_parser("refund", help="登记一笔已办妥退款（编号+原包裹+正整数金额，包裹累计≤收入）")
    s_refund.add_argument("--dir", required=True)
    s_refund.add_argument("--refund-id", required=True, help="退款编号（同号同内容幂等，换内容冲突拒绝）")
    s_refund.add_argument("--parcel", required=True, help="原包裹编号，如 parcel-app-r1-blue")
    s_refund.add_argument("--amount", required=True, type=int, help="正整数退款金额（元）")
    s_refund.set_defaults(func=_cmd_settle)

    s_pay = ssub.add_parser("pay", help="受理一笔付款安排（付款编号+工坊+正整数上限；FIFO 固定逐包裹分配）")
    s_pay.add_argument("--dir", required=True)
    s_pay.add_argument("--payment-id", required=True, help="付款编号（全局唯一；同号同内容幂等）")
    s_pay.add_argument("--ws", required=True, help="收款工坊 id，如 jia")
    s_pay.add_argument("--cap", required=True, type=int, help="希望支付的正整数上限（实际≤当时可支付余额）")
    s_pay.set_defaults(func=_cmd_settle)

    s_bpay = ssub.add_parser("bank-pay",
                             help="直连独立银行 bank.db 按付款编号出款并把最终结果落结算账")
    s_bpay.add_argument("--dir", required=True)
    s_bpay.add_argument("--payment-id", required=True)
    s_bpay.set_defaults(func=_cmd_settle)

    s_rec = ssub.add_parser("reconcile",
                            help="恢复对账：直读 bank.db 补落所有在途付款的最终到账拆分")
    s_rec.add_argument("--dir", required=True)
    s_rec.add_argument("--payment-id", default=None, help="只对账指定付款编号（缺省全部在途）")
    s_rec.set_defaults(func=_cmd_settle)

    s_query = ssub.add_parser("query", help="查询每家工坊逐包裹收入/抵扣/在途/到账/可用、退款明细与付款安排")
    s_query.add_argument("--dir", required=True)
    s_query.add_argument("--ws", default=None, help="只看某家工坊 id（缺省全部工坊）")
    s_query.add_argument("--json", action="store_true", help="输出结构化 JSON（含银行账户与付款）")
    s_query.set_defaults(func=_cmd_settle)

    # ---------- 独立银行接收端运营入口 ----------
    p_bank = sub.add_parser("bank", help="独立持久银行付款账户运营（bank/bank.db）")
    bsub = p_bank.add_subparsers(dest="bank_cmd", required=True)

    b_fund = bsub.add_parser("fund", help="向银行付款账户补充资金")
    b_fund.add_argument("--dir", required=True, help="剧本/结算运行目录（银行库在 <dir>/bank/）")
    b_fund.add_argument("--amount", required=True, type=int, help="正整数补充金额（元）")
    b_fund.add_argument("--note", default="", help="备注")
    b_fund.set_defaults(func=_cmd_bank)

    b_status = bsub.add_parser("status", help="查看银行账户余额与按付款编号的记账结果")
    b_status.add_argument("--dir", required=True)
    b_status.add_argument("--json", action="store_true")
    b_status.set_defaults(func=_cmd_bank)

    p_fdemo = sub.add_parser("firing-demo",
                             help="运行共用窑炉烧制调度端到端演示（剧本8：停窑改排/"
                                  "旧指令迟到被拒/新指令开烧/合格片入库接入既有交易）")
    p_fdemo.add_argument("--root", default=None,
                         help="运行根目录（默认 runs/firing-demo-时间戳）")
    p_fdemo.add_argument("--quiet", action="store_true", help="不打印逐条 PASS 与剧本日志")
    p_fdemo.set_defaults(func=_cmd_firing_demo)

    # ---------- 共用窑炉烧制调度后端操作入口 ----------
    p_firing = sub.add_parser("firing", help="烧制调度后端操作（对运行目录落盘数据操作）")
    fsub = p_firing.add_subparsers(dest="firing_cmd", required=True)

    f_init = fsub.add_parser("init", help="初始化 / 打开烧制调度台账（firing/）")
    f_init.add_argument("--dir", required=True)
    f_init.add_argument("--horizon", type=int, default=None, help="生产时段刻度数（默认 16）")
    f_init.set_defaults(func=_cmd_firing)

    f_adv = fsub.add_parser("advance", help="推进逻辑时钟（单调不倒退；CLI 跨进程操作前先对时）")
    f_adv.add_argument("--dir", required=True)
    f_adv.add_argument("--n", type=int, default=0, help="前进若干刻度")
    f_adv.add_argument("--to", type=int, default=None, help="直接推进到某刻度（取 max）")
    f_adv.set_defaults(func=_cmd_firing)

    f_recipe = fsub.add_parser("recipe-add", help="登记烧制配方（编号 + 固定正整数时长）")
    f_recipe.add_argument("--dir", required=True)
    f_recipe.add_argument("--recipe-id", required=True)
    f_recipe.add_argument("--duration", required=True, type=int)
    f_recipe.set_defaults(func=_cmd_firing)

    f_kiln = fsub.add_parser("kiln-add", help="登记窑（编号 + 正整数容量 + 可烧配方列表；至多 3 台）")
    f_kiln.add_argument("--dir", required=True)
    f_kiln.add_argument("--kiln-id", required=True)
    f_kiln.add_argument("--capacity", required=True, type=int)
    f_kiln.add_argument("--recipes", required=True, help="逗号分隔的配方编号，如 R-LOW,R-HIGH")
    f_kiln.add_argument("--name", default=None)
    f_kiln.set_defaults(func=_cmd_firing)

    f_order = fsub.add_parser("order-add",
                              help="工坊提交待烧工单（编号/工坊/已有颜色/配方/正整数片数/"
                                   "最早开烧/最迟完工）")
    f_order.add_argument("--dir", required=True)
    f_order.add_argument("--order-id", required=True)
    f_order.add_argument("--ws", required=True, help="工坊 id，如 jia")
    f_order.add_argument("--color", required=True, help="该工坊已有色卡颜色键，如 blue")
    f_order.add_argument("--recipe", required=True)
    f_order.add_argument("--qty", required=True, type=int)
    f_order.add_argument("--earliest", required=True, type=int)
    f_order.add_argument("--deadline", required=True, type=int)
    f_order.set_defaults(func=_cmd_firing)

    f_sd = fsub.add_parser("shutdown-add",
                           help="登记停窑半开区间 [start,end)（与已开炉次重叠则拒绝）")
    f_sd.add_argument("--dir", required=True)
    f_sd.add_argument("--kiln", required=True)
    f_sd.add_argument("--start", required=True, type=int)
    f_sd.add_argument("--end", required=True, type=int)
    f_sd.add_argument("--id", default=None, help="停窑编号（缺省自动 SD-###；同号同内容幂等）")
    f_sd.set_defaults(func=_cmd_firing)

    f_plan = fsub.add_parser("plan", aliases=["schedule"],
                             help="按当前时钟 / 台账求三级最优排程并对账指令（改排）")
    f_plan.add_argument("--dir", required=True)
    f_plan.add_argument("--reason", default="cli_plan")
    f_plan.add_argument("--json", action="store_true")
    f_plan.set_defaults(func=_cmd_firing)

    f_inst = fsub.add_parser("instructions", help="列出全部开炉指令及其状态（含作废指向）")
    f_inst.add_argument("--dir", required=True)
    f_inst.add_argument("--json", action="store_true")
    f_inst.set_defaults(func=_cmd_firing)

    f_open = fsub.add_parser("open", help="在指令指定时刻凭指令开炉（重复成功请求返回原结果）")
    f_open.add_argument("--dir", required=True)
    f_open.add_argument("--instruction", required=True, help="指令编号，如 FIRE-0005")
    f_open.set_defaults(func=_cmd_firing)

    f_conf = fsub.add_parser("confirm",
                             help="按已开炉次一次性确认各工单合格片数（0..qty；相同重提幂等、改报拒绝）并入库")
    f_conf.add_argument("--dir", required=True)
    f_conf.add_argument("--load", required=True, help="炉次 / 指令编号，如 FIRE-0001")
    f_conf.add_argument("--result", required=True,
                       help="各工单合格数，逗号分隔，如 WO-01=2,WO-02=1")
    f_conf.set_defaults(func=_cmd_firing)

    f_query = fsub.add_parser("query", help="查询窑 / 配方 / 停窑 / 工单 / 排程 / 指令 / 确认入库总览")
    f_query.add_argument("--dir", required=True)
    f_query.add_argument("--json", action="store_true")
    f_query.set_defaults(func=_cmd_firing)
    return ap


def main(argv: List[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
