"""核心逻辑与五个剧本的回归测试（标准库 unittest，无第三方依赖）。"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pottery.cli import main as cli_main  # noqa: E402
from pottery.model import OrderStatus, choose_best_combo  # noqa: E402
from pottery.scenarios import SCENARIO_NAMES, run_scenario  # noqa: E402
from pottery.verifier import load_artifacts, summarize, verify_directory  # noqa: E402


class TestLexicographicSelection(unittest.TestCase):
    def test_tie_broken_by_unicode_workshop_order(self):
        # 白片同价 5：('甲','乙')=6 与 ('甲','丁')=6 并列；
        # '丁' U+4E01 < '乙' U+4E59 → 选 甲+丁
        cands = [
            {"total": 6, "lex_key": ["甲", "乙"], "lines": []},
            {"total": 6, "lex_key": ["甲", "丁"], "lines": []},
        ]
        self.assertEqual(choose_best_combo(cands)["lex_key"], ["甲", "丁"])

    def test_price_beats_lex_order(self):
        cands = [
            {"total": 10, "lex_key": ["甲", "乙"], "lines": []},
            {"total": 4, "lex_key": ["丁", "丙"], "lines": []},
        ]
        self.assertEqual(choose_best_combo(cands)["total"], 4)

    def test_four_way_tie_picks_bing_ding(self):
        # 蓝：甲/丙 同价；白：乙/丁 同价 → 四组合同总价
        cands = [
            {"total": 6, "lex_key": ["甲", "乙"], "lines": []},
            {"total": 6, "lex_key": ["甲", "丁"], "lines": []},
            {"total": 6, "lex_key": ["丙", "乙"], "lines": []},
            {"total": 6, "lex_key": ["丙", "丁"], "lines": []},
        ]
        self.assertEqual(choose_best_combo(cands)["lex_key"], ["丙", "丁"])

    def test_empty_candidates_raise(self):
        with self.assertRaises(ValueError):
            choose_best_combo([])


class TestAllScenarios(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, name):
        # run_scenario 会在 run_root 下再建以剧本命名的目录
        result = run_scenario(name, self.root, verbose=False)
        failed = [c for c in result.checks if not c.ok]
        self.assertEqual(failed, [], f"{name} 存在失败校验: "
                                    + "; ".join(f"{c.check_id}: {c.detail}" for c in failed))
        return result

    def test_overlap_literal_quote4(self):
        r = self._run("overlap_quote4_literal")
        w = r.world
        o = w.order("app-literal-4")
        self.assertEqual(o["status"], OrderStatus.COMPLETED)
        self.assertEqual(o["promise"]["total"], 4)
        self.assertEqual(sorted((l["ws_id"], l["color"], l["price"])
                                 for l in o["promise"]["lines"]),
                         [("jia", "blue", 2), ("yi", "white", 2)])
        ci = o["locked_quote"]["common_interval"]
        self.assertEqual(ci["start"], 2)
        self.assertTrue(ci["non_empty"])
        # 逆转轨迹：乙白 8→2 在 t=2，甲蓝 2→8 在 t=6
        jia_log = w.workshops["jia"].snapshot()["price_log"]
        yi_log = w.workshops["yi"].snapshot()["price_log"]
        self.assertTrue(any(e["color"] == "blue" and e["old"] == 2 and e["new"] == 8
                           and e["tick"] == 6 for e in jia_log))
        self.assertTrue(any(e["color"] == "white" and e["old"] == 8 and e["new"] == 2
                           and e["tick"] == 2 for e in yi_log))
        rows = [p for p in load_artifacts(r.dir).mail_rows if p["order_id"] == "app-literal-4"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(p["status"] == "sent" for p in rows))

    def test_headline_quote4_real_interval_and_retention(self):
        r = self._run("headline_quote4")
        w = r.world
        o = w.order("app-quote4")
        self.assertEqual(o["status"], OrderStatus.COMPLETED)
        self.assertEqual(o["promise"]["total"], 4)
        self.assertEqual(sorted((l["ws_id"], l["price"]) for l in o["promise"]["lines"]),
                         [("ding", 2), ("jia", 2)])
        self.assertTrue(o["locked_quote"]["common_interval"]["non_empty"])
        # 逆转后甲现价 8，锁定/邮寄价仍 2
        self.assertEqual(w.workshops["jia"].snapshot()["color_cards"]["blue"]["price"], 8)
        self.assertEqual(o["conclusion"]["total"], 4)
        # 磁盘复核
        checks = verify_directory(r.dir)
        self.assertEqual(summarize(checks)["failed"], 0)
        # CLI verify 子命令同样通过
        rc = cli_main(["verify", str(r.dir)])
        self.assertEqual(rc, 0)

    def test_reversal_trap_crash_recovery_replay(self):
        r = self._run("reversal_trap")
        w = r.world
        b = w.order("app-trap-1")
        self.assertEqual(b["status"], OrderStatus.ABORTED_NO_PROMISE)
        self.assertIsNone(b.get("promise"))
        self.assertEqual(len(b["conclusion"]["released_holds"]), 2)
        # 旧轮次重放被拒
        self.assertTrue(any(x.get("replay") and x.get("reason") == "stale_round"
                            for x in b["rejected_replies"]))
        # 第二轮锁定的是真实同轮价 8+2=10，而不是跨期拼接的 4
        self.assertEqual(b["locked_quote"]["total"], 10)
        self.assertEqual(b["locked_quote"]["round_id"], "app-trap-1-r2")
        # 恢复后的新申请成功
        c = w.order("app-real-ok")
        self.assertEqual(c["status"], OrderStatus.COMPLETED)
        self.assertEqual(c["promise"]["total"], 10)
        # 客户确实收到了明确的恢复中止结论
        latest = w.customer.latest("app-trap-1")
        self.assertEqual(latest["kind"], "conclusion_aborted_recovery")

    def test_tie_lexicographic(self):
        r = self._run("tie_lexicographic")
        o = r.world.order("app-tie")
        self.assertEqual(o["status"], OrderStatus.COMPLETED)
        self.assertEqual(o["promise"]["total"], 6)
        self.assertEqual([l["ws_id"] for l in o["promise"]["lines"]], ["jia", "ding"])

    def test_crash_after_promise_retains_obligation(self):
        r = self._run("crash_after_promise")
        w = r.world
        o = w.order("app-retain")
        self.assertEqual(o["status"], OrderStatus.COMPLETED)
        self.assertEqual(o["promise"]["total"], 4)
        # run_scenario 结束时已关闭内存中的 SQLite 连接；直接核对落盘数据库
        rows = [p for p in load_artifacts(r.dir).mail_rows if p["order_id"] == "app-retain"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(p["status"] == "sent" and p["locked_price"] == 2 for p in rows))

    def test_partition_recovery_and_idempotency(self):
        r = self._run("partition_recovery")
        w = r.world
        o = w.order("app-partition")
        self.assertEqual(o["status"], OrderStatus.COMPLETED)
        self.assertEqual(o["promise"]["total"], 4)
        self.assertEqual(len(w.coord.orders), 1)

    def test_all_scenarios_registered(self):
        self.assertEqual(set(SCENARIO_NAMES), {
            "overlap_quote4_literal", "headline_quote4", "reversal_trap",
            "tie_lexicographic", "crash_after_promise", "partition_recovery",
            "glaze_recall", "workshop_settlement", "kiln_scheduling"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
