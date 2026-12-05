"""共用窑炉烧制调度（剧本8）回归测试（纯标准库 unittest）。

覆盖：
* 三级优化目标（按期片数最大 → 完工和最小 → 炉次序列字典序）与半开区间 /
  容量 / 配方 / 停窑 / 当前时刻约束；并用无剪枝暴力参照做随机差分；
* 台账纪律：窑 ≤3、未开炉工单 ≤12、编号幂等 / 同号异内容冲突、颜色须为
  工坊现有色、停窑与已开炉重叠拒绝；
* 排程指令生命周期：未变炉次复用原指令、改期 / 改窑 / 改组合旧指令作废、
  旧指令迟到开炉被拒、指定时刻开炉、成功重送幂等；
* 完工确认：0..qty 校验、同结果幂等、改报冲突、烧满时长、合格片经 sink
  幂等入库到工坊色卡；重启后台账与入库结果可查且不重复；
* 剧本8 端到端（含 V21–V23 落盘不变量）与 firing CLI 后端入口。
"""
import io
import json
import random
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pottery.bus import Bus  # noqa: E402
from pottery.cli import main as cli_main  # noqa: E402
from pottery.firing import (  # noqa: E402
    ConfirmationConflict, FiringService, InstructionStale, KilnLimitError,
    OrderIdConflict, RecipeIdConflict, ShutdownOverlapsFiredLoad,
    WrongOpenTick, optimize_schedule, tick_bits)
from pottery.scenarios import run_scenario  # noqa: E402
from pottery.store import Clock  # noqa: E402
from pottery.verifier import summarize, verify_directory  # noqa: E402
from pottery.workshop import WorkshopActor  # noqa: E402


def order(oid, rid="R1", qty=1, e=0, dl=16, ws="jia", color="blue"):
    return {"order_id": oid, "ws_id": ws, "color": color, "recipe_id": rid,
            "qty": qty, "earliest": e, "deadline": dl}


def base_kilns(**over):
    k = {"K1": {"capacity": 12, "recipes": ["R1"]},
         "K2": {"capacity": 12, "recipes": ["R1"]},
         "K3": {"capacity": 12, "recipes": ["R1"]}}
    k.update(over)
    return k


def key_of(res):
    def norm(x):
        if isinstance(x, (list, tuple)):
            return tuple(norm(y) for y in x)
        return x
    return norm((-res["pieces"], res["completion_sum"], res["lex_sequence"]))


# ---------------- 优化器 ----------------
class OptimizerTests(unittest.TestCase):
    def test_max_pieces_then_completion_then_lex(self):
        # 两单同配方 d=2、容量充足；WO-A 截止恰好 2 → 只能 t=0 开。
        # 合烧单炉与分占 K1/K2 两炉的完工和同为 4；字典序按序列逐元素比较，
        # 首炉键 (0,K1,['WO-A']) 是 (0,K1,['WO-A','WO-B']) 的真前缀 →
        # 拆分序列字典序更小（题面字面规则，与既有 tie_lexicographic 同构）。
        orders = [order("WO-A", qty=5, e=0, dl=2), order("WO-B", qty=3, e=0, dl=10)]
        r = optimize_schedule(horizon=16, kilns=base_kilns(),
                              recipes={"R1": {"duration": 2}},
                              shutdowns=[], fixed_loads=[], orders=orders, now=0)
        self.assertEqual(r["pieces"], 8)
        self.assertEqual(r["completion_sum"], 4)  # 两单都在 t=0 完工于 2
        self.assertEqual(r["lex_sequence"],
                         [[0, "K1", ["WO-A"]], [0, "K2", ["WO-B"]]])
        # 若只给一台窑，则两单必须顺序合排，合烧一炉是唯一最优
        r1 = optimize_schedule(horizon=16,
                               kilns={"K1": {"capacity": 12, "recipes": ["R1"]}},
                               recipes={"R1": {"duration": 2}}, shutdowns=[],
                               fixed_loads=[], orders=orders, now=0)
        self.assertEqual(r1["lex_sequence"], [[0, "K1", ["WO-A", "WO-B"]]])

    def test_capacity_forces_sequential_loads_one_kiln(self):
        orders = [order("WO-01", qty=2), order("WO-02", qty=2)]
        kilns = {"K1": {"capacity": 3, "recipes": ["R1"]}}
        r = optimize_schedule(horizon=16, kilns=kilns,
                              recipes={"R1": {"duration": 1}},
                              shutdowns=[], fixed_loads=[], orders=orders, now=0)
        self.assertEqual(r["pieces"], 4)
        self.assertEqual(r["completion_sum"], 3)  # [0,1)+[1,2)
        self.assertEqual(r["lex_sequence"],
                         [[0, "K1", ["WO-01"]], [1, "K1", ["WO-02"]]])

    def test_parallel_kilns_minimize_completion_and_lex_singletons(self):
        orders = [order(f"WO-{i:02d}") for i in range(1, 4)]
        r = optimize_schedule(horizon=16, kilns=base_kilns(),
                              recipes={"R1": {"duration": 1}},
                              shutdowns=[], fixed_loads=[], orders=orders, now=0)
        self.assertEqual((r["pieces"], r["completion_sum"]), (3, 3))
        # 字典序最小：最小工单单独占 K1@0，次小占 K2@0，其余占 K3@0
        self.assertEqual(r["lex_sequence"], [
            [0, "K1", ["WO-01"]],
            [0, "K2", ["WO-02"]],
            [0, "K3", ["WO-03"]]])

    def test_deadline_inclusive_exact_and_earliest_floor(self):
        r = optimize_schedule(horizon=16, kilns=base_kilns(),
                              recipes={"R1": {"duration": 3}}, shutdowns=[],
                              fixed_loads=[], orders=[order("WO-1", e=0, dl=3)], now=0)
        self.assertEqual(r["pieces"], 1)  # start=0 end=3 == deadline，允许
        r2 = optimize_schedule(horizon=16, kilns=base_kilns(),
                               recipes={"R1": {"duration": 3}}, shutdowns=[],
                               fixed_loads=[], orders=[order("WO-1", e=0, dl=2)], now=0)
        self.assertEqual(r2["pieces"], 0)  # 任何 start≥0 都 end≥3 > 2

    def test_now_floor_and_half_open_shutdown_endpoint(self):
        # now=5：最早可开 5；截止 6、时长 3 → 无解
        r = optimize_schedule(horizon=16, kilns=base_kilns(),
                              recipes={"R1": {"duration": 3}}, shutdowns=[],
                              fixed_loads=[], orders=[order("WO-1", dl=6)], now=5)
        self.assertEqual(r["unscheduled"], ["WO-1"])
        # 停窑 [2,4)：工单最早 2；t=2 [2,4) 与 t=3 [3,5) 均与停窑半开重叠，
        # t=4 开 [4,6) 时停窑末端不计 → 合法且为最早可行时刻
        sd = [{"shutdown_id": "SD", "kiln_id": "K1", "start": 2, "end": 4}]
        r2 = optimize_schedule(horizon=16,
                               kilns={"K1": {"capacity": 12, "recipes": ["R1"]}},
                               recipes={"R1": {"duration": 2}}, shutdowns=sd,
                               fixed_loads=[],
                               orders=[order("WO-1", e=2, dl=8)], now=0)
        self.assertEqual(r2["loads"][0]["start"], 4)

    def test_fixed_opened_load_is_hard_constraint(self):
        fixed = [{"kiln_id": "K1", "recipe_id": "R1", "start": 0,
                  "duration": 3, "order_ids": ["WO-F"], "qty": 1}]
        r = optimize_schedule(horizon=16,
                             kilns={"K1": {"capacity": 12, "recipes": ["R1"]}},
                             recipes={"R1": {"duration": 3}}, shutdowns=[],
                             fixed_loads=fixed,
                             orders=[order("WO-1", dl=6)], now=0)
        # K1 [0,3) 被占；新炉最早 t=3 → [3,6) 恰好到期
        self.assertEqual(r["loads"][0]["start"], 3)

    def test_different_recipes_never_share_load(self):
        orders = [order("WO-A", rid="RA", dl=16), order("WO-B", rid="RB", dl=16)]
        kilns = {"K1": {"capacity": 12, "recipes": ["RA", "RB"]}}
        recipes = {"RA": {"duration": 1}, "RB": {"duration": 1}}
        r = optimize_schedule(horizon=16, kilns=kilns, recipes=recipes,
                              shutdowns=[], fixed_loads=[], orders=orders, now=0)
        self.assertEqual(len(r["loads"]), 2)
        self.assertTrue(all(len(l["order_ids"]) == 1 for l in r["loads"]))

    def test_random_differential_against_brute_force(self):
        rng = random.Random(20261205)

        def brute(horizon, kilns, recipes, shuts, fixed, orders, now):
            kids = sorted(kilns)
            caps = {k: int(kilns[k]["capacity"]) for k in kids}
            krec = {k: {str(r) for r in kilns[k].get("recipes", [])} for k in kids}
            dur = {r: int(v["duration"]) for r, v in recipes.items()}
            blocked = {k: 0 for k in kids}
            for sd in shuts:
                blocked[sd["kiln_id"]] |= tick_bits(sd["start"], sd["end"])
            for fl in fixed:
                blocked[fl["kiln_id"]] |= tick_bits(fl["start"], fl["start"] + fl["duration"])
            ol = sorted(orders, key=lambda o: o["order_id"])
            n = len(ol)
            cands = []
            for sub in range(1, 1 << n):
                mem = [j for j in range(n) if sub >> j & 1]
                rids = {ol[j]["recipe_id"] for j in mem}
                if len(rids) != 1:
                    continue
                rid = next(iter(rids)); d = dur[rid]
                q = sum(int(ol[j]["qty"]) for j in mem)
                em = max(int(ol[j]["earliest"]) for j in mem)
                dm = min(int(ol[j]["deadline"]) for j in mem)
                oids = tuple(sorted(ol[j]["order_id"] for j in mem))
                for k in kids:
                    if rid not in krec[k] or q > caps[k]:
                        continue
                    for s in range(max(int(now), em), dm - d + 1):
                        if blocked[k] & tick_bits(s, s + d):
                            continue
                        cands.append({"mask": sub, "k": k, "s": s, "d": d,
                                      "oids": oids, "q": q,
                                      "cadd": len(mem) * (s + d),
                                      "key": (s, k, oids),
                                      "bits": tick_bits(s, s + d)})
            best = None

            def pack(idx, covered, occ, chosen_p, chosen_c, seq):
                nonlocal best
                key = (-chosen_p, chosen_c, tuple(sorted(seq, key=lambda z: (z[0], z[1]))))
                if best is None or key < best:
                    best = key
                for ci in range(idx, len(cands)):
                    c = cands[ci]
                    if c["mask"] & covered:
                        continue
                    ki = kids.index(c["k"])
                    if occ[ki] & c["bits"]:
                        continue
                    occ2 = list(occ); occ2[ki] |= c["bits"]
                    pack(ci + 1, covered | c["mask"], tuple(occ2),
                         chosen_p + c["q"], chosen_c + c["cadd"], seq + [c["key"]])

            pack(0, 0, tuple(0 for _ in kids), 0, 0, [])
            return best

        for trial in range(40):
            n = rng.randint(1, 5)
            rec_ids = ["RA", "RB"][:rng.randint(1, 2)]
            recipes = {r: {"duration": rng.choice([1, 2, 3])} for r in rec_ids}
            nk = rng.randint(1, 3)
            kilns = {}
            for i in range(1, nk + 1):
                kilns[f"K{i}"] = {"capacity": rng.choice([2, 3, 6, 12]),
                                   "recipes": rng.sample(rec_ids, rng.randint(1, len(rec_ids)))}
            orders = []
            for i in range(1, n + 1):
                e = rng.randint(0, 5)
                orders.append(order(f"WO-{i:02d}", rid=rng.choice(rec_ids),
                                    qty=rng.randint(1, 3), e=e,
                                    dl=rng.randint(e, 16)))
            shuts = []
            if rng.random() < 0.5 and kilns:
                k = rng.choice(list(kilns)); s = rng.randint(0, 12)
                shuts.append({"shutdown_id": "SD", "kiln_id": k,
                              "start": s, "end": min(16, s + rng.randint(1, 3))})
            got = optimize_schedule(horizon=16, kilns=kilns, recipes=recipes,
                                    shutdowns=shuts, fixed_loads=[], orders=orders, now=0)
            want = brute(16, kilns, recipes, shuts, [], orders, 0)
            self.assertEqual(key_of(got), want,
                             f"trial {trial} mismatch: {[(o['order_id'],o['recipe_id'],o['qty'],o['earliest'],o['deadline']) for o in orders]} "
                             f"kilns={kilns} shuts={shuts}\n got={key_of(got)}\nwant={want}")


# ---------------- 服务台账纪律与生命周期 ----------------
class FiringServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.clk = Clock(0)
        self.svc = FiringService(self.root / "firing", self.clk)
        self.svc.add_recipe("R1", 3)
        self.svc.add_kiln("K1", 6, ["R1"])
        self.svc.add_kiln("K2", 8, ["R1"])

    def tearDown(self):
        self._tmp.cleanup()

    def _add(self, oid="WO-1", qty=2, earliest=0, deadline=12,
             color="blue", ws="jia", recipe="R1", **extra):
        colors = ["blue"] if color == "blue" else ["white"]
        return self.svc.add_order(oid, ws, color, recipe, qty, earliest, deadline,
                                  workshop_colors=colors, **extra)

    def test_limits_kilns_and_pending_orders(self):
        self.svc.add_kiln("K3", 4, ["R1"])
        with self.assertRaises(KilnLimitError):
            self.svc.add_kiln("K4", 4, ["R1"])
        for i in range(1, 13):
            self._add(f"WO-{i:02d}")
        with self.assertRaises(Exception):
            self._add("WO-13")  # 第 13 张尚未开炉工单

    def test_idempotent_ids_and_conflicts(self):
        self.assertTrue(self.svc.add_recipe("R1", 3).get("duplicate"))
        with self.assertRaises(RecipeIdConflict):
            self.svc.add_recipe("R1", 4)
        self.assertTrue(self.svc.add_kiln("K1", 6, ["R1"]).get("duplicate"))
        with self.assertRaises(Exception):
            self.svc.add_kiln("K1", 7, ["R1"])
        self._add("WO-1")
        self.assertTrue(self._add("WO-1").get("duplicate"))
        with self.assertRaises(OrderIdConflict):
            self._add("WO-1", qty=5)
        sd = self.svc.register_shutdown("K1", 1, 2, "SD-1")
        self.assertTrue(self.svc.register_shutdown("K1", 1, 2, "SD-1").get("duplicate"))
        with self.assertRaises(Exception):
            self.svc.register_shutdown("K1", 1, 3, "SD-1")
        # 非法区间
        with self.assertRaises(Exception):
            self.svc.register_shutdown("K1", 5, 4, "SD-X")
        # 颜色必须是工坊现有色
        with self.assertRaises(Exception):
            self.svc.add_order("WO-X", "jia", "white", "R1", 1, 0, 10,
                               workshop_colors=["blue"])

    def test_shutdown_overlapping_opened_load_rejected(self):
        self._add("WO-1")
        p = self.svc.replan()
        iid = p["current_plan"]["instruction_ids"][0]
        self.svc.open_firing(iid)  # t=0, [0,3)
        with self.assertRaises(ShutdownOverlapsFiredLoad):
            self.svc.register_shutdown("K1", 1, 2, "SD-BAD")
        self.assertNotIn("SD-BAD", self.svc.data["shutdowns"])
        # 不重叠（炉次结束后）可登记
        sd = self.svc.register_shutdown("K1", 3, 5, "SD-OK")
        self.assertEqual(sd["shutdown_id"], "SD-OK")

    def test_replan_reuse_and_supersede_lifecycle(self):
        self._add("WO-1")
        p1 = self.svc.replan("first")
        iid1 = p1["current_plan"]["instruction_ids"][0]
        # 同输入再排：完全未变 → 原指令复用，无作废
        p2 = self.svc.replan("same")
        self.assertEqual(p2["current_plan"]["instruction_ids"], [iid1])
        self.assertEqual(p2["current_plan"]["superseded"], [])
        # 登记一个压过该炉次的停窑并改排 → 旧指令作废、新指令产生
        self.svc.register_shutdown("K1", 0, 3, "SD-NEW")
        p3 = self.svc.replan("after_shutdown")
        old = self.svc.data["loads"][iid1]
        self.assertEqual(old["status"], "superseded")
        new_ids = p3["current_plan"]["instruction_ids"]
        self.assertNotIn(iid1, new_ids)
        new_iid = new_ids[0]
        self.assertEqual(self.svc.data["loads"][new_iid]["status"], "issued")
        self.assertEqual(old["superseded_by"], new_iid)
        # 旧指令迟到开炉被拒
        with self.assertRaises(InstructionStale):
            self.svc.open_firing(iid1)

    def test_open_requires_designated_tick_and_is_idempotent(self):
        self._add("WO-1", deadline=12)
        p = self.svc.replan()
        iid = p["current_plan"]["instruction_ids"][0]
        self.clk.advance(1)  # 指令指定 t=0
        with self.assertRaises(WrongOpenTick):
            self.svc.open_firing(iid)
        self.clk.set(0)  # 时钟单调：set 取 max，不会真的回退到 0（当前 1）
        # Clock.set 单调，无法回到 0；改用新服务时钟场景在别处覆盖。这里直接把
        # 时钟对象的 tick 复位仅用于本测试的确定性（生产路径时钟只前进）。
        self.clk._tick = 0
        res = self.svc.open_firing(iid)
        self.assertFalse(res["duplicate"])
        again = self.svc.open_firing(iid)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["opened_tick"], 0)

    def test_confirm_validation_idempotency_and_sink(self):
        received = []

        def sink(req):
            received.append(req)
            return {"piece_ids": [f"{req['ws_id']}-{req['color']}-fired-{req['order_id']}-1"],
                    "duplicate": False}

        self.svc.attach_inventory_sink(sink)
        self._add("WO-1", qty=3, deadline=12)
        p = self.svc.replan()
        iid = p["current_plan"]["instruction_ids"][0]
        self.svc.open_firing(iid)  # [0,3)
        # 未烧完不能确认
        with self.assertRaises(Exception):
            self.svc.confirm_load(iid, {"WO-1": 1})
        self.clk.advance(3)  # t=3 == end
        with self.assertRaises(Exception):
            self.svc.confirm_load(iid, {"WO-1": 4})  # 超 qty
        with self.assertRaises(Exception):
            self.svc.confirm_load(iid, {"WO-1": 1, "WO-2": 1})  # 覆盖不全
        cf = self.svc.confirm_load(iid, {"WO-1": 2})
        self.assertEqual(cf["results"], {"WO-1": 2})
        self.assertEqual(len(received), 1)  # 合格 2 片但 sink 由工坊按 q 建片；
        # （fake sink 只回 1 个片号，真实 WorkshopActor 按 qualified 建 2 片）
        again = self.svc.confirm_load(iid, {"WO-1": 2})
        self.assertTrue(again["duplicate"])
        self.assertEqual(len(received), 1)  # 重复确认不再调用 sink
        with self.assertRaises(ConfirmationConflict):
            self.svc.confirm_load(iid, {"WO-1": 3})
        # 零合格不调用 sink 但有回执
        self.svc.add_order("WO-2", "jia", "blue", "R1", 1, 0, 12,
                           workshop_colors=["blue"])
        p2 = self.svc.replan()
        iid2 = p2["current_plan"]["instruction_ids"]
        # WO-1 已确认（其炉次 opened 且有 confirmation），新排程只含 WO-2
        iid2 = next(i for i in iid2 if "WO-2" in self.svc.data["loads"][i]["order_ids"])
        self.svc.open_firing(iid2)
        self.clk.advance(3)
        cf2 = self.svc.confirm_load(iid2, {"WO-2": 0})
        self.assertEqual(cf2["receipts"]["WO-2"]["piece_ids"], [])

    def test_real_workshop_sink_and_restart_persistence(self):
        ws_dir = self.root / "ws_jia"
        clk2 = Clock(0)
        ws = WorkshopActor(Bus(clk2), "jia", "甲", ws_dir, clk2)
        ws.setup_color("blue", 10, pieces=2)
        self.svc.attach_inventory_sink(lambda req: ws.receive_fired_pieces(
            req["order_id"], req["color"], req["qualified"],
            recipe_id=req.get("recipe_id"), confirmed_tick=req.get("confirmed_tick")))
        self._add("WO-1", qty=2)
        p = self.svc.replan()
        iid = p["current_plan"]["instruction_ids"][0]
        self.svc.open_firing(iid)
        self.clk.advance(3)
        self.svc.confirm_load(iid, {"WO-1": 2})
        pieces = [p for c in ws.snapshot()["color_cards"].values() for p in c["pieces"]]
        fired = [p for p in pieces if p.get("origin") == "kiln_fired"]
        self.assertEqual(sorted(p["piece_id"] for p in fired),
                         ["jia-blue-fired-WO-1-1", "jia-blue-fired-WO-1-2"])
        # 工坊侧重复入库幂等
        again = ws.receive_fired_pieces("WO-1", "blue", 2, recipe_id="R1")
        self.assertTrue(again["duplicate"])
        self.assertEqual(len([p for p in ws.snapshot()["color_cards"]["blue"]["pieces"]
                              if p.get("origin") == "kiln_fired"]), 2)
        # 烧制服务“重启”：同目录新建实例，台账 / 确认 / 回执全部恢复
        restored = FiringService(self.root / "firing", Clock(self.clk.now()))
        self.assertIn(iid, restored.data["loads"])
        self.assertEqual(restored.data["loads"][iid]["status"], "opened")
        self.assertIn(iid, restored.data["confirmations"])
        self.assertIn("WO-1", restored.data["inventory_receipts"])
        dup = restored.confirm_load(iid, {"WO-1": 2})
        self.assertTrue(dup.get("duplicate"))


# ---------------- 剧本8 端到端 + CLI ----------------
class FiringScenarioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_s8_scenario_and_verifier_all_pass(self):
        r = run_scenario("kiln_scheduling", self.root, verbose=False)
        failed = [c for c in r.checks if not c.ok]
        self.assertEqual(failed, [], "S8 失败: " + "; ".join(
            f"{c.check_id}: {c.detail[:200]}" for c in failed))
        self.assertTrue((r.dir / "firing_report.json").exists())
        self.assertTrue((r.dir / "firing_ledger.txt").exists())
        checks = verify_directory(r.dir)
        self.assertEqual(summarize(checks)["failed"], 0,
                         "落盘不变量失败: " + "; ".join(
                             f"{c.check_id}" for c in checks if not c.ok))
        report = json.loads((r.dir / "firing_report.json").read_text(encoding="utf-8"))
        self.assertTrue(all(report["required_beats"].values()))
        # 两张衔接订样单都完成
        coord = json.loads((r.dir / "coordinator" / "coordinator_state.json")
                           .read_text(encoding="utf-8"))
        statuses = {oid: o["status"] for oid, o in coord["orders"].items()}
        self.assertEqual(statuses.get("app-s8-fired-retain"), "COMPLETED")
        self.assertEqual(statuses.get("app-s8-original-trade"), "COMPLETED")

    def test_cli_firing_backend_on_fresh_dir(self):
        d = self.root / "cli-firing"
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli_main(["firing", "init", "--dir", str(d)]), 0)
            self.assertEqual(cli_main(["firing", "recipe-add", "--dir", str(d),
                                       "--recipe-id", "R1", "--duration", "2"]), 0)
            self.assertEqual(cli_main(["firing", "kiln-add", "--dir", str(d),
                                       "--kiln-id", "K1", "--capacity", "4",
                                       "--recipes", "R1"]), 0)
            self.assertEqual(cli_main(["firing", "order-add", "--dir", str(d),
                                       "--order-id", "WO-1", "--ws", "jia",
                                       "--color", "blue", "--recipe", "R1",
                                       "--qty", "2", "--earliest", "0",
                                       "--deadline", "10"]), 0)
            self.assertEqual(cli_main(["firing", "plan", "--dir", str(d),
                                       "--json"]), 0)
            self.assertEqual(cli_main(["firing", "query", "--dir", str(d)]), 0)
        out = buf.getvalue()
        self.assertIn("FIRE-0001", out)
        self.assertIn("共用窑炉烧制调度台", out)
        # 拒绝路径退出码 2
        rc = cli_main(["firing", "open", "--dir", str(d),
                       "--instruction", "FIRE-9999"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
