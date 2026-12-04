"""釉料批次召回服务测试：纯领域规则、剧本6端到端、CLI 入口、独立进程闸门持久化。"""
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

from pottery.cli import main as cli_main  # noqa: E402
from pottery.recall import (  # noqa: E402
    RecallService, RecallError, RecallIdConflict, BatchConflict, UnknownBatch,
    PieceAlreadyBound, affected_closure, batch_key, hit_path)
from pottery.scenarios import run_scenario  # noqa: E402


class RecallDomainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "recall"
        self.svc = RecallService(self.dir)

    def tearDown(self):
        self._tmp.cleanup()

    def _build_graph(self, svc=None):
        svc = svc or self.svc
        p = svc.register_batch("jia", "RAW-P", kind="raw", note="问题批次")
        svc.register_batch("bing", "RAW-B", kind="raw")
        mix = svc.register_batch(
            "bing", "MIX-1", kind="blend",
            sources=[{"ws_id": "jia", "batch_no": "RAW-P"},
                     {"ws_id": "bing", "batch_no": "RAW-B"}])
        repack = svc.register_batch(
            "ding", "REPACK-1", kind="repack",
            sources=[{"ws_id": "bing", "batch_no": "MIX-1"}])
        late = svc.register_batch(
            "bing", "MIX-LATE", kind="blend",
            sources=[{"ws_id": "jia", "batch_no": "RAW-P"}])
        svc.register_batch("wu", "CLEAN", kind="raw")
        return p, mix, repack, late

    def test_composite_identity_allows_cross_workshop_same_batch_no(self):
        self.svc.register_batch("jia", "SAME-NO", kind="raw")
        self.svc.register_batch("yi", "SAME-NO", kind="raw")
        self.assertIn(batch_key("jia", "SAME-NO"), self.svc.batches)
        self.assertIn(batch_key("yi", "SAME-NO"), self.svc.batches)
        self.assertEqual(len(self.svc.batches), 2)

    def test_closure_covers_any_depth_and_late_derivative(self):
        p, mix, repack, late = self._build_graph()
        closure = affected_closure(self.svc.batches, p["key"])
        self.assertEqual(closure, {p["key"], mix["key"], repack["key"], late["key"]})
        # 来源侧（非下游）与干净批次不受影响
        self.assertNotIn(batch_key("bing", "RAW-B"), closure)
        self.assertNotIn(batch_key("wu", "CLEAN"), closure)
        # 路径取证
        self.assertEqual(hit_path(self.svc.batches, p["key"], repack["key"]),
                         [p["key"], mix["key"], repack["key"]])
        self.assertEqual(hit_path(self.svc.batches, p["key"], late["key"]),
                         [p["key"], late["key"]])
        self.assertEqual(hit_path(self.svc.batches, p["key"], p["key"]), [p["key"]])

    def test_multi_path_hit_set_dedup(self):
        # D 同时混了两条都源自 P 的分支 → 闭包集合中 D 只出现一次
        self.svc.register_batch("jia", "P", kind="raw")
        self.svc.register_batch("a", "A", kind="repack",
                               sources=[{"ws_id": "jia", "batch_no": "P"}])
        self.svc.register_batch("b", "B", kind="repack",
                               sources=[{"ws_id": "jia", "batch_no": "P"}])
        d = self.svc.register_batch(
            "c", "D", kind="blend",
            sources=[{"ws_id": "a", "batch_no": "A"},
                     {"ws_id": "b", "batch_no": "B"}])
        closure = affected_closure(self.svc.batches, batch_key("jia", "P"))
        self.assertEqual(len(closure), 4)
        self.assertIn(d["key"], closure)

    def test_sources_must_be_registered_and_fixed(self):
        with self.assertRaises(UnknownBatch):
            self.svc.register_batch("x", "X",
                                    sources=[{"ws_id": "jia", "batch_no": "MISSING"}])
        self._build_graph()
        # 同键不同来源 → 冲突
        with self.assertRaises(BatchConflict):
            self.svc.register_batch("jia", "RAW-P",
                                    sources=[{"ws_id": "bing", "batch_no": "RAW-B"}])
        # 同键同定义 → 幂等
        dup = self.svc.register_batch("jia", "RAW-P", kind="raw")
        self.assertTrue(dup.get("duplicate"))

    def test_raw_cannot_have_sources_and_derived_needs_source(self):
        with self.assertRaises(RecallError):
            self.svc.register_batch("jia", "BAD-RAW", kind="raw",
                                    sources=[{"ws_id": "jia", "batch_no": "RAW-P"}])
        with self.assertRaises(RecallError):
            self.svc.register_batch("jia", "BAD-BLEND", kind="blend")

    def test_piece_binding_rules(self):
        self._build_graph()
        self.svc.bind_piece("jia", "jia-blue-1", batch_key("jia", "RAW-P"))
        # 重复绑定同批次幂等
        again = self.svc.bind_piece("jia", "jia-blue-1",
                                    {"ws_id": "jia", "batch_no": "RAW-P"})
        self.assertTrue(again.get("duplicate"))
        # 改绑另一批次被拒
        with self.assertRaises(PieceAlreadyBound):
            self.svc.bind_piece("jia", "jia-blue-1", batch_key("wu", "CLEAN"))
        # 绑定未登记批次被拒
        with self.assertRaises(UnknownBatch):
            self.svc.bind_piece("jia", "jia-blue-2", "jia::GHOST")

    def test_recall_id_idempotent_same_batch_conflict_other(self):
        self._build_graph()
        rid = "R1"
        r1 = self.svc.issue_recall(rid, {"ws_id": "jia", "batch_no": "RAW-P"})
        self.assertEqual(r1["status"], "issued")
        r1b = self.svc.issue_recall(rid, "jia::RAW-P")
        self.assertTrue(r1b.get("duplicate"))
        self.assertEqual(len(self.svc.recalls), 1)
        with self.assertRaises(RecallIdConflict):
            self.svc.issue_recall(rid, {"ws_id": "bing", "batch_no": "MIX-1"})
        # 目标批次必须已登记
        with self.assertRaises(UnknownBatch):
            self.svc.issue_recall("R2", {"ws_id": "nobody", "batch_no": "X"})

    def test_report_buckets_authority_and_untraced_excluded(self):
        self._build_graph()
        PK = batch_key("jia", "RAW-P")
        MK = batch_key("bing", "MIX-1")
        self.svc.issue_recall("R1", {"ws_id": "jia", "batch_no": "RAW-P"})
        self.svc.activate_recall("R1")
        self.svc.mark_synced_direct("R1")  # 范围已同步寄出端（actor ack / CLI 直连）
        mail_rows = [
            # A：问题批本身，确认已落盘 sent（回执丢失场景的权威分类）
            {"parcel_id": "p-A", "order_id": "o1", "color": "blue",
             "ws_id": "jia", "ws_name": "甲", "piece_id": "jia-blue-1",
             "status": "sent", "sent_tick": 9, "received_tick": 1,
             "glaze_batch_key": PK, "recall_hold": None, "locked_price": 2},
            # B：混批，未寄出被拦
            {"parcel_id": "p-B", "order_id": "o2", "color": "blue",
             "ws_id": "bing", "ws_name": "丙", "piece_id": "bing-blue-1",
             "status": "received", "received_tick": 2,
             "glaze_batch_key": MK, "recall_hold": "R1", "locked_price": 4},
            # C：干净批次，不列入
            {"parcel_id": "p-C", "order_id": "o3", "color": "white",
             "ws_id": "wu", "ws_name": "戊", "piece_id": "wu-white-1",
             "status": "sent", "glaze_batch_key": batch_key("wu", "CLEAN")},
            # D：无用料信息的同色包裹 → 未追溯，绝不按颜色推断
            {"parcel_id": "p-D", "order_id": "o4", "color": "blue",
             "ws_id": "jia", "ws_name": "甲", "piece_id": "jia-blue-9",
             "status": "received", "glaze_batch_key": None},
        ]
        orders = {"o1": {"customer_id": "c1", "customer_name": "王"},
                  "o2": {"customer_id": "c2", "customer_name": "陈"}}
        rep = self.svc.query_report("R1", mail_rows, orders)
        self.assertEqual(rep["disposition_state"], "definite")
        self.assertEqual(rep["summary"],
                         {"affected_pieces": 2, "sent_notify": 1,
                          "intercepted": 1, "untraced_parcels": 1})
        self.assertEqual([e["parcel_id"] for e in rep["sent_notify"]], ["p-A"])
        self.assertEqual(rep["sent_notify"][0]["customer"]["name"], "王")
        self.assertEqual([e["parcel_id"] for e in rep["intercepted"]], ["p-B"])
        self.assertEqual([e["parcel_id"] for e in rep["untraced_parcels"]], ["p-D"])
        # 动态闭包：后登记的 late 批次若有包裹也会命中
        mail_rows.append({"parcel_id": "p-E", "order_id": "o5", "color": "blue",
                          "ws_id": "bing", "ws_name": "丙", "piece_id": "bing-blue-2",
                          "status": "received",
                          "glaze_batch_key": batch_key("bing", "MIX-LATE"),
                          "recall_hold": "R1"})
        rep2 = self.svc.query_report("R1", mail_rows, orders)
        self.assertEqual(rep2["summary"]["intercepted"], 2)


class GlazeRecallScenarioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_full_glaze_recall_scenario_all_checks_and_report(self):
        result = run_scenario("glaze_recall", self.root, verbose=False)
        failed = [c for c in result.checks if not c.ok]
        self.assertEqual(failed, [], "glaze_recall 失败: "
                         + "; ".join(f"{c.check_id}: {c.detail}" for c in failed))
        d = result.dir
        trace = json.loads((d / "recall_report.json").read_text(encoding="utf-8"))
        final = trace["final_report"]
        self.assertEqual(final["disposition_state"], "definite")
        self.assertEqual(final["summary"],
                         {"affected_pieces": 4, "sent_notify": 1,
                          "intercepted": 3, "untraced_parcels": 0})
        sent = final["sent_notify"]
        self.assertEqual(sent[0]["parcel_id"], "parcel-app-r6-sent-blue")
        self.assertEqual(sent[0]["customer"]["name"], "王秀兰")
        self.assertEqual(sent[0]["related_batches"], ["jia::G-JIA-RAW"])
        inter = {e["parcel_id"]: e for e in final["intercepted"]}
        self.assertEqual(set(inter), {
            "parcel-app-r6-block-blue", "parcel-app-r6-block-white",
            "parcel-app-r6-late-blue"})
        self.assertEqual(inter["parcel-app-r6-block-blue"]["related_batches"],
                         ["jia::G-JIA-RAW", "bing::G-BLEND-MIX"])
        self.assertEqual(inter["parcel-app-r6-block-white"]["related_batches"],
                         ["jia::G-JIA-RAW", "bing::G-BLEND-MIX",
                          "ding::G-DING-REPACK"])
        self.assertEqual(inter["parcel-app-r6-late-blue"]["related_batches"],
                         ["jia::G-JIA-RAW", "bing::G-BLEND-LATE"])
        # 断链期确实出现过 processing 快照
        self.assertEqual(trace["processing_with_outage"]["disposition_state"],
                         "processing")
        # 订单终态与锁定价
        w = result.world
        self.assertEqual(w.order("app-r6-sent")["status"], "COMPLETED")
        self.assertEqual(w.order("app-r6-sent")["promise"]["total"], 4)
        self.assertEqual(w.order("app-r6-clean")["status"], "COMPLETED")
        self.assertEqual(w.order("app-r6-clean")["promise"]["total"], 11)
        self.assertEqual(w.order("app-r6-block")["status"], "RECALL_INTERCEPTED")
        self.assertEqual(w.order("app-r6-block")["promise"]["total"], 6)
        self.assertEqual(w.order("app-r6-late")["status"], "RECALL_INTERCEPTED")
        self.assertEqual(w.order("app-r6-late")["promise"]["total"], 10)
        # mail.db 中恰好 4 个 sent（O1 两片 + O4 两片），与报告分类一致
        import sqlite3
        conn = sqlite3.connect(str(d / "mailing" / "mail.db"))
        conn.row_factory = sqlite3.Row
        db_rows = [dict(r) for r in conn.execute("SELECT * FROM parcels")]
        blocked_events = [dict(r) for r in conn.execute(
            "SELECT * FROM mail_events WHERE kind='confirm_blocked_by_recall'")]
        scope_count = conn.execute("SELECT COUNT(*) c FROM recall_scopes").fetchone()["c"]
        conn.close()
        sent_ids = {r["parcel_id"] for r in db_rows if r["status"] == "sent"}
        self.assertEqual(sent_ids, {
            "parcel-app-r6-sent-blue", "parcel-app-r6-sent-white",
            "parcel-app-r6-clean-blue", "parcel-app-r6-clean-white"})
        self.assertGreaterEqual(len(blocked_events), 2)
        self.assertEqual(scope_count, 4)  # v2 范围四键持久化

    def test_cli_recall_query_json_against_run_dir(self):
        result = run_scenario("glaze_recall", self.root, verbose=False)
        d = str(result.dir)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["recall", "query", "--dir", d,
                           "--recall-id", "R-GLAZE-2026-001", "--json"])
        self.assertEqual(rc, 0)
        rep = json.loads(buf.getvalue())
        self.assertEqual(rep["summary"]["sent_notify"], 1)
        self.assertEqual(rep["summary"]["intercepted"], 3)
        # 人类可读渲染入口
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["recall", "query", "--dir", d,
                            "--recall-id", "R-GLAZE-2026-001"])
        self.assertEqual(rc2, 0)
        text = buf2.getvalue()
        self.assertIn("已寄出，需通知客户", text)
        self.assertIn("未寄出，已拦截", text)
        self.assertIn("王秀兰", text)
        self.assertIn("G-BLEND-MIX", text)

    def test_cli_recall_id_conflict_exit_code(self):
        result = run_scenario("glaze_recall", self.root, verbose=False)
        d = str(result.dir)
        rc = cli_main(["recall", "issue", "--dir", d, "--recall-id",
                       "R-GLAZE-2026-001", "--ws", "bing", "--batch", "G-BLEND-MIX"])
        self.assertEqual(rc, 2)


class MailingRecallGateProcessTests(unittest.TestCase):
    """独立 OS 进程寄出端：召回范围经 stdio 同步、闸门拦截、kill 重启后仍生效。"""

    def _start(self, state_dir: Path) -> subprocess.Popen:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.Popen(
            [sys.executable, "-m", "pottery.mailing_stdio", "--state-dir", str(state_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(ROOT), env=env, text=True, bufsize=1)

    def _call(self, p: subprocess.Popen, req: dict, timeout: float = 15.0) -> dict:
        assert p.stdin is not None and p.stdout is not None
        p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        p.stdin.flush()
        line = p.stdout.readline()
        if not line:
            err = p.stderr.read() if p.stderr else ""
            raise RuntimeError(f"mailing 进程无响应；stderr={err}")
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

    def test_recall_gate_persists_across_process_restart(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "mail-state"
            state.mkdir()
            p1 = self._start(state)
            try:
                self.assertTrue(self._call(p1, {"id": 1, "op": "ping"})["result"]["pong"])
                bad = {"parcel_id": "p-bad", "order_id": "o1", "color": "blue",
                       "ws_id": "bing", "ws_name": "丙", "piece_id": "bing-blue-1",
                       "price_locked": 4,
                       "glaze_batch": {"ws_id": "bing", "batch_no": "MIX-1",
                                      "key": "bing::MIX-1"}}
                good = {"parcel_id": "p-good", "order_id": "o2", "color": "white",
                        "ws_id": "wu", "ws_name": "戊", "piece_id": "wu-white-1",
                        "price_locked": 5,
                        "glaze_batch": {"ws_id": "wu", "batch_no": "OK",
                                        "key": "wu::OK"}}
                self.assertTrue(self._call(p1, {"id": 2, "op": "receive", "parcel": bad})
                                ["result"]["ok"])
                self.assertTrue(self._call(p1, {"id": 3, "op": "receive", "parcel": good})
                                ["result"]["ok"])
                sync = self._call(p1, {"id": 4, "op": "recall_sync", "recall": {
                    "recall_id": "R9", "target_key": "jia::P", "status": "effective",
                    "version": 1, "scope_keys": ["jia::P", "bing::MIX-1"]}})
                self.assertTrue(sync["result"]["ok"], sync)
                blocked = self._call(p1, {"id": 5, "op": "confirm_sent",
                                         "parcel_id": "p-bad"})
                self.assertEqual(blocked["result"]["reason"], "recall_blocked")
                sent = self._call(p1, {"id": 6, "op": "confirm_sent",
                                       "parcel_id": "p-good"})
                self.assertEqual(sent["result"]["status"], "sent")
                st = self._call(p1, {"id": 7, "op": "order_status", "order_id": "o1"})
                self.assertTrue(st["result"]["parcels"]["blue"]["recall_blocked"])
            finally:
                self._stop(p1)

            p2 = self._start(state)
            try:
                # 重启后范围在 SQLite 中：命中片仍不能确认
                blocked2 = self._call(p2, {"id": 1, "op": "confirm_sent",
                                           "parcel_id": "p-bad"})
                self.assertEqual(blocked2["result"]["reason"], "recall_blocked")
                # 已寄出的干净片重复确认幂等
                again = self._call(p2, {"id": 2, "op": "confirm_sent",
                                        "parcel_id": "p-good"})
                self.assertEqual(again["result"]["status"], "sent")
                allp = self._call(p2, {"id": 3, "op": "all_parcels"})
                by_id = {p["parcel_id"]: p for p in allp["result"]["parcels"]}
                self.assertEqual(by_id["p-bad"]["status"], "received")
                self.assertEqual(by_id["p-bad"]["recall_hold"], "R9")
                self.assertEqual(by_id["p-good"]["status"], "sent")
            finally:
                self._stop(p2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
