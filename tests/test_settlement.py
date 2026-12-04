"""工坊货款结算服务 + 独立持久银行测试。

覆盖：
* 收入只认寄出端 sent 落盘、每包裹一次、金额取原锁定价且永不改写；
* 退款编号幂等/冲突、包裹累计退款上限、正整数校验；
* 收入/退款按受理序号 FIFO 逐笔抵扣（含跨包裹配对、结转与后来收入收回）；
* 付款按最早剩余收入 FIFO 分配、cap 截断、零余额拒绝且不留账目、
  同号幂等/冲突、同工坊多笔在途；
* 银行 min(安排, 余额) 出款（部分/为零）、按编号唯一结果与重送不二次扣款；
* 结算按原分配顺序拆分到包裹、短款释放后再抵扣、重复结果幂等、bank.db 对账；
* 结算/银行分别重启持久化；剧本7 端到端；CLI 入口；银行 stdio 独立进程。
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pottery.bank import BankService  # noqa: E402
from pottery.cli import main as cli_main  # noqa: E402
from pottery.scenarios import run_scenario  # noqa: E402
from pottery.settlement import (  # noqa: E402
    PAY_IN_FLIGHT, PAY_SETTLED, SettlementService,
    InvalidSettlementAmount, NoPayableBalance, PaymentIdConflict,
    RefundCapExceeded, RefundIdConflict, UnknownRevenueParcel, line_free)


def mail_row(pid, ws_id="jia", ws_name="甲", color="blue", price=10,
             status="sent", tick=1, order=None, piece=None):
    return {
        "parcel_id": pid, "order_id": order or f"o-{pid}", "color": color,
        "ws_id": ws_id, "ws_name": ws_name, "piece_id": piece or f"{ws_id}-{color}-1",
        "locked_price": price, "status": status, "received_tick": tick,
        "sent_tick": tick + 1 if status == "sent" else None,
    }


class SettlementDomainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.svc = SettlementService(self.root / "settlement")
        self.bank = BankService(self.root / "bank")

    def tearDown(self):
        self.bank.close()
        self._tmp.cleanup()

    # ---------- 收入确认 ----------
    def test_revenue_only_for_sent_parcels_once_at_locked_price(self):
        rows = [
            mail_row("p-sent-1", price=10, tick=1),
            mail_row("p-open-1", price=5, status="received", tick=2),
            mail_row("p-sent-2", ws_id="ding", ws_name="丁", color="white",
                     price=2, tick=3),
        ]
        res = self.svc.ingest_mailing(rows)
        self.assertEqual(res["new_revenue_count"], 2)
        self.assertEqual(set(self.svc.revenue), {"p-sent-1", "p-sent-2"})
        self.assertEqual(self.svc.revenue["p-sent-1"]["amount"], 10)
        # 受理顺序按 (received_tick, parcel_id)
        self.assertLess(self.svc.revenue["p-sent-1"]["accepted_seq"],
                        self.svc.revenue["p-sent-2"]["accepted_seq"])
        # 再次入账：已存在幂等跳过；新 sent 包裹才新增
        rows.append(mail_row("p-sent-3", price=7, tick=4))
        res2 = self.svc.ingest_mailing(rows)
        self.assertEqual(res2["new_revenue_count"], 1)
        self.assertEqual(res2["skipped_existing"], 2)
        self.assertEqual(set(self.svc.revenue), {"p-sent-1", "p-sent-2", "p-sent-3"})

    def test_revenue_amount_never_rewritten_by_later_events(self):
        self.svc.ingest_mailing([mail_row("p1", price=10)])
        self.svc.register_refund("RF1", "p1", 4)
        p = self.svc.schedule_payment("P1", "jia", 20)
        self.bank.fund(100)
        br = self.bank.pay("P1", "jia", p["arranged_amount"])
        self.svc.apply_bank_result("P1", br)
        self.assertEqual(self.svc.revenue["p1"]["amount"], 10)
        self.assertEqual(self.svc.revenue["p1"]["arrived"], 6)  # 10-4 抵扣后安排6
        self.assertEqual(self.svc.revenue["p1"]["offset"], 4)

    # ---------- 退款纪律 ----------
    def test_refund_cap_validation_idempotency_and_conflict(self):
        self.svc.ingest_mailing([mail_row("p1", price=10)])
        rf = self.svc.register_refund("RF1", "p1", 6)
        self.assertEqual(rf["recovered"], 6)
        self.assertEqual(self.svc.refunds["RF1"]["status"], "recovered")
        # 同包裹累计退款不得超过收入
        seq_before = self.svc.data["accept_seq"]
        with self.assertRaises(RefundCapExceeded):
            self.svc.register_refund("RF2", "p1", 5)  # 6+5 > 10
        self.assertNotIn("RF2", self.svc.refunds)
        self.assertEqual(self.svc.data["accept_seq"], seq_before)  # 拒绝不占序号
        # 非法金额
        for bad in (0, -1, "10", True, None):
            with self.assertRaises(InvalidSettlementAmount):
                self.svc.register_refund(f"RF-BAD-{bad}", "p1", bad)
        # 未知包裹（无已寄出收入）
        with self.assertRaises(UnknownRevenueParcel):
            self.svc.register_refund("RFX", "ghost-parcel", 1)
        # 同号同内容幂等；同号换内容冲突
        dup = self.svc.register_refund("RF1", "p1", 6)
        self.assertTrue(dup.get("duplicate"))
        self.assertEqual(len(self.svc.offset_links), 1)
        with self.assertRaises(RefundIdConflict):
            self.svc.register_refund("RF1", "p1", 7)
        with self.assertRaises(RefundIdConflict):
            self.svc.register_refund("RF1", "other-parcel", 6)

    # ---------- FIFO 抵扣顺序与逐笔关系 ----------
    def test_fifo_offset_across_parcels_in_acceptance_order(self):
        self.svc.ingest_mailing([
            mail_row("a", price=10, tick=1),
            mail_row("b", price=10, tick=2),
        ])
        # 退款指定原包裹 b（额度 10），但 FIFO 先配对最旧自由收入 a
        rf1 = self.svc.register_refund("RF1", "b", 10)
        self.assertEqual(rf1["recovered"], 10)
        self.assertEqual([(l["refund_id"], l["parcel_id"], l["amount"])
                          for l in self.svc.offset_links], [("RF1", "a", 10)])
        self.assertEqual(self.svc.revenue["a"]["offset"], 10)
        self.assertEqual(self.svc.revenue["b"]["offset"], 0)
        # 第二笔退款指定 a（a 上无累计退款），此时 a 已抵满，配对 b
        rf2 = self.svc.register_refund("RF2", "a", 5)
        self.assertEqual(rf2["recovered"], 5)
        self.assertEqual(self.svc.revenue["b"]["offset"], 5)
        self.assertEqual([(l["refund_id"], l["parcel_id"], l["amount"])
                          for l in self.svc.offset_links][-1], ("RF2", "b", 5))

    def test_later_ingested_revenue_recovers_carried_refund(self):
        # 收入被在途付款全部预留时退款只能结转；后来确认寄出的新收入按 FIFO 收回
        self.svc.ingest_mailing([mail_row("a", price=10, tick=1)])
        self.svc.schedule_payment("P1", "jia", 10)  # a=10 全部预留
        rf = self.svc.register_refund("RF1", "a", 10)  # 指定原包裹 a，额度=收入10
        self.assertEqual(rf["recovered"], 0)
        self.assertEqual(len(self.svc.offset_links), 0)
        # 第一笔后来的新收入 b=6 入账 → 先收回 6，尚欠 4 继续结转
        self.svc.ingest_mailing([mail_row("b", price=6, tick=2)])
        self.assertEqual(self.svc.refunds["RF1"]["recovered"], 6)
        self.assertEqual(self.svc.refunds["RF1"]["amount"]
                         - self.svc.refunds["RF1"]["recovered"], 4)
        self.assertEqual(self.svc.revenue["b"]["offset"], 6)
        # 第二笔新收入 c=4 → 欠款清收，保留逐笔关系
        self.svc.ingest_mailing([mail_row("c", price=4, tick=3)])
        self.assertEqual(self.svc.refunds["RF1"]["status"], "recovered")
        self.assertEqual(self.svc.revenue["c"]["offset"], 4)
        self.assertEqual([(l["refund_id"], l["parcel_id"], l["amount"])
                          for l in self.svc.offset_links],
                         [("RF1", "b", 6), ("RF1", "c", 4)])

    def test_refund_carries_when_revenue_reserved_by_inflight_payments(self):
        # 两笔付款把收入全部预留 → 退款结转；银行结果短款释放后逐级抵扣，
        # 最终由零出款付款释放的收入收回（完整交错链路）
        self.svc.ingest_mailing([
            mail_row("x", ws_id="yi", ws_name="乙", price=7, tick=1),
            mail_row("y", ws_id="yi", ws_name="乙", price=7, tick=2),
        ])
        q1 = self.svc.schedule_payment("Q1", "yi", 7)
        q2 = self.svc.schedule_payment("Q2", "yi", 7)
        self.assertEqual([a["parcel_id"] for a in q1["allocations"]], ["x"])
        self.assertEqual([a["parcel_id"] for a in q2["allocations"]], ["y"])
        rf = self.svc.register_refund("RF-Y", "y", 7)
        self.assertEqual(rf["recovered"], 0)
        self.assertEqual(len(self.svc.offset_links), 0)
        self.assertEqual(self.svc.payable_balance("yi"), 0)

        self.bank.fund(3)
        r1 = self.bank.pay("Q1", "yi", 7)          # 部分出款 3/7
        self.assertEqual(r1["paid_amount"], 3)
        self.svc.apply_bank_result("Q1", r1)
        # Q1 原分配 [x=7]，到账 3；x 释放 7 预留，短款 4 抵扣 RF
        self.assertEqual(self.svc.revenue["x"]["arrived"], 3)
        self.assertEqual(self.svc.revenue["x"]["offset"], 4)
        self.assertEqual(self.svc.refunds["RF-Y"]["recovered"], 4)
        self.assertEqual(self.svc.refunds["RF-Y"]["amount"]
                         - self.svc.refunds["RF-Y"]["recovered"], 3)
        # Q2 时银行余额为 0 → 零出款；y 的 7 全部释放并抵扣剩余 3
        r2 = self.bank.pay("Q2", "yi", 7)
        self.assertEqual(r2["paid_amount"], 0)
        self.svc.apply_bank_result("Q2", r2)
        self.assertEqual(self.svc.refunds["RF-Y"]["status"], "recovered")
        self.assertEqual(self.svc.revenue["y"]["offset"], 3)
        # 资金身份守恒
        for pid in ("x", "y"):
            ln = self.svc.revenue[pid]
            self.assertEqual(ln["amount"], ln["offset"] + ln["reserved"]
                             + ln["arrived"] + line_free(ln))

    # ---------- 付款安排 ----------
    def test_payment_fifo_cap_rejection_idempotency_conflict(self):
        self.svc.ingest_mailing([
            mail_row("a", price=10, tick=1),
            mail_row("b", price=10, tick=2),
            mail_row("c", ws_id="ding", ws_name="丁", color="white", price=5, tick=3),
        ])
        p1 = self.svc.schedule_payment("P1", "jia", 12)
        self.assertEqual(p1["arranged_amount"], 12)
        self.assertEqual([(a["parcel_id"], a["amount"]) for a in p1["allocations"]],
                         [("a", 10), ("b", 2)])
        p2 = self.svc.schedule_payment("P2", "jia", 10)
        self.assertEqual(p2["arranged_amount"], 8)
        self.assertEqual([(a["parcel_id"], a["amount"]) for a in p2["allocations"]],
                         [("b", 8)])
        # 余额为 0：拒绝且不留账目
        seq = self.svc.data["accept_seq"]
        with self.assertRaises(NoPayableBalance):
            self.svc.schedule_payment("P3", "jia", 1)
        self.assertNotIn("P3", self.svc.payments)
        self.assertEqual(self.svc.data["accept_seq"], seq)
        # 同号同内容幂等；同号冲突
        dup = self.svc.schedule_payment("P1", "jia", 12)
        self.assertTrue(dup.get("duplicate"))
        self.assertEqual(dup["arranged_amount"], 12)
        with self.assertRaises(PaymentIdConflict):
            self.svc.schedule_payment("P1", "jia", 13)
        with self.assertRaises(PaymentIdConflict):
            self.svc.schedule_payment("P1", "ding", 12)
        # 别的工坊不受影响
        pd = self.svc.schedule_payment("PD", "ding", 3)
        self.assertEqual(pd["arranged_amount"], 3)
        self.assertEqual([a["parcel_id"] for a in pd["allocations"]], ["c"])

    # ---------- 银行结果 / 对账 / 幂等 ----------
    def test_bank_partial_result_split_and_reconcile_and_duplicate(self):
        self.svc.ingest_mailing([mail_row("a", price=10), mail_row("b", price=10)])
        p = self.svc.schedule_payment("P1", "jia", 12)
        self.bank.fund(9)
        br = self.bank.pay("P1", "jia", p["arranged_amount"])
        self.assertEqual((br["paid_amount"], br["balance_after"]), (9, 0))
        # 银行侧重送：原结果、不二次扣款
        again_bank = self.bank.pay("P1", "jia", 12)
        self.assertTrue(again_bank["duplicate"])
        self.assertEqual(again_bank["paid_amount"], 9)
        self.assertEqual(self.bank.account()["balance"], 0)
        # 结算应用结果：按原分配顺序拆分 9 → a=9, b=0
        settled = self.svc.apply_bank_result("P1", br)
        self.assertEqual(settled["status"], PAY_SETTLED)
        self.assertEqual(settled["arrivals"], [
            {"parcel_id": "a", "arranged": 10, "arrived": 9},
            {"parcel_id": "b", "arranged": 2, "arrived": 0}])
        self.assertEqual(self.svc.revenue["a"]["arrived"], 9)
        self.assertEqual(self.svc.revenue["b"]["arrived"], 0)
        self.assertEqual(self.svc.revenue["b"]["reserved"], 0)
        # 重复应用同一结果幂等
        dup_apply = self.svc.apply_bank_result("P1", br)
        self.assertTrue(dup_apply.get("duplicate_result"))
        self.assertEqual(self.svc.revenue["a"]["arrived"], 9)
        # 对账路径：另一笔付款只在银行记账、结算未应用
        p2 = self.svc.schedule_payment("P2", "jia", 5)
        self.bank.fund(10)
        self.bank.pay("P2", "jia", p2["arranged_amount"])
        applied = self.svc.reconcile_from_bank(self.bank)
        self.assertEqual(applied, ["P2"])
        self.assertEqual(self.svc.payments["P2"]["status"], PAY_SETTLED)
        # 再对账无新动作
        self.assertEqual(self.svc.reconcile_from_bank(self.bank), [])

    def test_settlement_and_bank_restart_preserve_ledger(self):
        self.svc.ingest_mailing([mail_row("a", price=10)])
        self.svc.register_refund("RF1", "a", 3)
        p = self.svc.schedule_payment("P1", "jia", 7)
        self.bank.fund(5)
        self.bank.pay("P1", "jia", p["arranged_amount"])  # 银行已记账，结算未应用
        # 分别重启两个服务（同一目录/同一 db）
        svc2 = SettlementService(self.root / "settlement")
        bank2 = BankService(self.root / "bank")
        try:
            self.assertEqual(set(svc2.revenue), {"a"})
            self.assertEqual(svc2.refunds["RF1"]["recovered"], 3)
            self.assertEqual(svc2.payments["P1"]["status"], PAY_IN_FLIGHT)
            self.assertEqual([(l["refund_id"], l["parcel_id"], l["amount"])
                              for l in svc2.offset_links], [("RF1", "a", 3)])
            row = bank2.get_payment("P1")
            self.assertEqual((row["arranged_amount"], row["paid_amount"]), (7, 5))
            self.assertEqual(bank2.account()["balance"], 0)
            # 重启后对账完成在途结算
            applied = svc2.reconcile_from_bank(bank2)
            self.assertEqual(applied, ["P1"])
            self.assertEqual(svc2.payments["P1"]["bank_paid_amount"], 5)
        finally:
            bank2.close()


class SettlementScenarioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_full_workshop_settlement_scenario_all_checks_and_trace(self):
        result = run_scenario("workshop_settlement", self.root, verbose=False)
        failed = [c for c in result.checks if not c.ok]
        self.assertEqual(failed, [], "workshop_settlement 失败: "
                         + "; ".join(f"{c.check_id}: {c.detail}" for c in failed))
        d = result.dir
        trace = json.loads((d / "settlement_report.json").read_text(encoding="utf-8"))
        beats = trace["required_beats"]
        self.assertTrue(all(beats.values()), beats)
        # 关键最终账目（甲工坊）
        svc = SettlementService(d / "settlement")
        jia = svc.workshop_view("jia")
        t = jia["totals"]
        self.assertEqual((t["revenue_total"], t["offset_total"],
                          t["arrived_total"], t["available_total"]), (28, 10, 16, 2))
        rf = svc.refunds["RF-S7-1"]
        self.assertEqual((rf["amount"], rf["recovered"], rf["status"]), (10, 10, "recovered"))
        p1 = svc.payments["PAY-S7-1"]
        p2 = svc.payments["PAY-S7-2"]
        self.assertEqual((p1["arranged_amount"], p1["bank_paid_amount"]), (12, 9))
        self.assertEqual((p2["arranged_amount"], p2["bank_paid_amount"]), (8, 7))
        self.assertEqual(p1["arrivals"], [
            {"parcel_id": "parcel-app-s7-r1-blue", "arranged": 10, "arrived": 9},
            {"parcel_id": "parcel-app-s7-r2-blue", "arranged": 2, "arrived": 0}])
        # 召回对照：被拦截蓝片无收入，已寄白片有收入
        self.assertNotIn("parcel-app-s7-recall-blue", svc.revenue)
        self.assertIn("parcel-app-s7-recall-white", svc.revenue)
        # 银行守恒
        bank = BankService(d / "bank")
        try:
            self.assertEqual(bank.account()["balance"], 7)
            self.assertEqual({p["payment_id"]: p["paid_amount"]
                              for p in bank.list_payments()},
                             {"PAY-S7-1": 9, "PAY-S7-2": 7, "PAY-DING-1": 3})
        finally:
            bank.close()

    def test_cli_settle_query_json_and_conflict_exit_code(self):
        result = run_scenario("workshop_settlement", self.root, verbose=False)
        d = str(result.dir)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["settle", "query", "--dir", d, "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        ws = {w["ws_id"]: w for w in payload["settlement"]["workshops"]}
        self.assertEqual(ws["jia"]["totals"]["revenue_total"], 28)
        self.assertEqual(ws["jia"]["totals"]["refund_outstanding_total"], 0)
        self.assertEqual(payload["bank"]["account"]["balance"], 7)
        # 人类可读渲染含关键中文栏目
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["settle", "query", "--dir", d, "--ws", "jia"])
        self.assertEqual(rc2, 0)
        text = buf2.getvalue()
        for keyword in ("货款结算核对单", "逐包裹收入", "尚未收回的退款",
                        "原分配顺序", "银行最终出款"):
            self.assertIn(keyword, text)
        # 同退款号换内容 → 退出码 2
        rc3 = cli_main(["settle", "refund", "--dir", d,
                        "--refund-id", "RF-S7-1",
                        "--parcel", "parcel-app-s7-r2-blue", "--amount", "9"])
        self.assertEqual(rc3, 2)
        # bank status 入口
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc4 = cli_main(["bank", "status", "--dir", d])
        self.assertEqual(rc4, 0)
        self.assertIn("PAY-S7-1", buf3.getvalue())


class BankStdioProcessTests(unittest.TestCase):
    """独立 OS 进程银行端：stdino 记账、部分出款、重送幂等、kill 重启持久。"""

    def _start(self, state_dir: Path) -> subprocess.Popen:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.Popen(
            [sys.executable, "-m", "pottery.bank_stdio", "--state-dir", str(state_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(ROOT), env=env, text=True, bufsize=1)

    def _call(self, p: subprocess.Popen, req: dict, timeout: float = 15.0) -> dict:
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        p.stdin.flush()
        line = p.stdout.readline()
        if not line:
            err = p.stderr.read() if p.stderr else ""
            raise RuntimeError(f"bank 进程无响应；stderr={err}")
        return json.loads(line)

    def _stop(self, p: subprocess.Popen) -> None:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=10)
        for stream in (p.stdin, p.stdout, p.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def test_bank_stdio_partial_pay_idempotent_and_restart(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "bank-state"
            state.mkdir()
            p1 = self._start(state)
            try:
                self.assertTrue(self._call(p1, {"id": 1, "op": "ping"})["result"]["pong"])
                fund = self._call(p1, {"id": 2, "op": "fund", "amount": 10})
                self.assertEqual(fund["result"]["balance_after"], 10)
                pay = self._call(p1, {"id": 3, "op": "pay",
                                      "payment_id": "PAY-X", "ws_id": "jia", "amount": 12})
                self.assertEqual(pay["result"]["paid_amount"], 10)  # 部分到账
                self.assertEqual(pay["result"]["balance_after"], 0)
                # 重送同一编号：原结果、不二次扣款
                again = self._call(p1, {"id": 4, "op": "pay",
                                        "payment_id": "PAY-X", "ws_id": "jia", "amount": 12})
                self.assertTrue(again["result"]["duplicate"])
                self.assertEqual(again["result"]["paid_amount"], 10)
                acc = self._call(p1, {"id": 5, "op": "account"})
                self.assertEqual(acc["result"]["balance"], 0)
            finally:
                self._stop(p1)

            p2 = self._start(state)
            try:
                q = self._call(p2, {"id": 1, "op": "query", "payment_id": "PAY-X"})
                self.assertEqual(q["result"]["payment"]["paid_amount"], 10)
                self.assertEqual(q["result"]["payment"]["arranged_amount"], 12)
                lst = self._call(p2, {"id": 2, "op": "list"})
                self.assertEqual([p["payment_id"] for p in lst["result"]["payments"]],
                                 ["PAY-X"])
                acc = self._call(p2, {"id": 3, "op": "account"})
                self.assertEqual(acc["result"]["balance"], 0)
                # 重启后新付款在余额 0 时零出款，且不影响旧单
                zero = self._call(p2, {"id": 4, "op": "pay",
                                       "payment_id": "PAY-ZERO", "ws_id": "ding",
                                       "amount": 5})
                self.assertEqual(zero["result"]["paid_amount"], 0)
            finally:
                self._stop(p2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
