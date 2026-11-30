#!/usr/bin/env python3
"""tools/reference.py、batch_bench.py、potion_price_sweep.py、gatekeeper_split.py 新增部分的单元测试（标准库 unittest）。

用法（工程根目录）：python3 -I tools/test_reference_tools.py
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import batch_bench  # noqa: E402
import gatekeeper_split as gks  # noqa: E402
import potion_price_sweep as pps  # noqa: E402
import reference  # noqa: E402


class SplitTest(unittest.TestCase):
    def test_batch_split_keeps_batches_together_and_alternates(self):
        names = ["q001-q01-a", "q001-q02-b", "q003-o009-c", "q006-o021-d", "q006-o022-e", "q007-o026-f"]
        s = reference.make_split(names, "batch")
        self.assertEqual(s["debug"], ["q001-q01-a", "q001-q02-b", "q006-o021-d", "q006-o022-e"])
        self.assertEqual(s["holdout"], ["q003-o009-c", "q007-o026-f"])
        self.assertEqual(sorted(s["debug"] + s["holdout"]), sorted(names))

    def test_forced_debug_overrides_move_same_origin_in_both_corpora(self):
        names = ["q001-q01-a", "q003-o008-defect-x", "q003-o009-c", "q006-o021-z", "q013-o058-y"]
        ov = [{"key": "q003-o008", "reason": "追踪过"}, {"key": "q013-o058", "reason": "追踪过"},
              {"key": "q001-q01", "reason": "本来就在调试集"}]
        s = reference.make_split(names, "batch", ov, "x.json")
        self.assertEqual(s["debug"], ["q001-q01-a", "q003-o008-defect-x", "q006-o021-z", "q013-o058-y"])
        self.assertEqual(s["holdout"], ["q003-o009-c"])
        self.assertEqual([f["movedFromHoldout"] for f in s["forcedDebug"]],
                         [["q003-o008-defect-x"], ["q013-o058-y"], []])
        self.assertEqual(reference.origin_key("Q013-O058-ironclad"), "q013-o058")
        self.assertEqual(s["overridesFile"], "x.json")
        # 不给名单时与原来逐字相同（没有 forcedDebug 字段）
        self.assertNotIn("forcedDebug", reference.make_split(names, "batch"))

    def test_split_from_file_keeps_only_known_roots(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "split.json")
            with open(p, "w") as f:
                json.dump({"rule": "r", "sets": {"debug": ["a", "z"], "holdout": ["b"], "gatekeeper": ["c"]}}, f)
            s = reference.split_from_file(p, ["a", "b", "c", "d"])
            self.assertEqual((s["debug"], s["holdout"], s["gatekeeper"], s["unassigned"]), (["a"], ["b"], ["c"], ["d"]))

    def test_room_breakdown_columns_and_restored_boss_regret(self):
        items = [{"roomType": "Monster", "won": True, "v2": 50, "literal": 48, "regret": 2, "hpScalePercent": 100},
                 {"roomType": "Elite", "won": True, "v2": 40, "literal": 40, "regret": 0, "hpScalePercent": 100},
                 {"roomType": "Boss", "won": True, "v2": 7, "literal": 20, "regret": 3.5, "hpScalePercent": 35},
                 {"roomType": "Boss", "won": False, "v2": -9, "literal": -9, "regret": 4, "hpScalePercent": 20},
                 {"roomType": "Boss", "won": True, "v2": 5, "literal": 25, "regret": 1, "hpScalePercent": None}]
        bd = reference.room_breakdown(items)
        self.assertEqual(bd["普通"], {"roots": 1, "won": 1, "v2Total": 50, "literalTotal": 48, "regret": 2, "regretRoots": 1})
        self.assertEqual((bd["非首领"]["roots"], bd["非首领"]["regret"], bd["非首领"]["regretRoots"]), (2, 2, 1))
        b = bd["首领"]
        self.assertEqual((b["roots"], b["won"], b["v2Total"], b["literalTotal"], b["regret"], b["regretRoots"]),
                         (3, 2, 3, 36, 8.5, 3))
        self.assertEqual(b["regretRestored"], 30.0)  # 3.5/0.35 + 4/0.2；缺比例的根不计
        self.assertEqual(b["restoredMissing"], 1)

    def test_interleave_split(self):
        s = reference.make_split(["b", "a", "c"], "interleave")
        self.assertEqual((s["debug"], s["holdout"]), (["a", "c"], ["b"]))

    def test_legacy_bench_record(self):
        best = {"actions": [{"kind": "EndTurn"}], "nodesExpanded": 7, "sourceLabel": "ad60-r3"}
        ev = {"metricWon": True, "finalHp": 50, "potionsUsed": 0, "potionsHeldAtStart": 1, "adjustedFinalHp": 50,
              "finalHpSource": "replay", "replay": {"ok": True, "usePotionActions": 0, "potionSlotsConsumed": 0},
              "metricV2": {"adjustedCenti": 5000, "literalCenti": 5000, "hpScalePercent": 100}}
        rec = reference.legacy_bench_record("q1", best, ev)
        self.assertNotIn("error", rec)
        self.assertTrue(reference.has_final_fields(rec))
        self.assertEqual((rec["name"], rec["nodesExpanded"], rec["legacySourceLabel"]), ("q1", 7, "ad60-r3"))
        e = reference.evaluate_inprocess(rec)
        self.assertEqual((e["won"], e["finalHp"]), (True, 50))
        bad = reference.legacy_bench_record("q2", best, {**ev, "replay": {"ok": False, "outcome": "Error"}})
        self.assertIn("error", bad)
        self.assertNotIn("finalHp", bad)

    def test_split_label(self):
        self.assertEqual(reference.split_label("prod-r3=x/y.json"), ("prod-r3", "x/y.json"))
        self.assertEqual(reference.split_label("x/prod.json"), ("prod", "x/prod.json"))


class GatekeeperSplitTest(unittest.TestCase):
    @staticmethod
    def res(won=True, hp=0, paid=0, heal=True, grow=True, mx=(80, 80)):
        return {"metricWon": won, "hpLost": hp, "finalHp": 80 - hp, "closureHealingCertified": heal,
                "closureGrowthZeroCertified": grow,
                "metricV2": {"rootPotionsConsumed": paid, "maxHpStart": mx[0], "maxHpEnd": mx[1], "adjustedCenti": 0}}

    def test_classify(self):
        r = self.res
        self.assertEqual(gks.classify("x", r(), r()), "trivial")
        self.assertEqual(gks.classify("x", r(), r(heal=False)), "nontrivial")  # 有回血来源
        self.assertEqual(gks.classify("x", r(), r(grow=False)), "nontrivial")  # 可能加最大生命
        self.assertEqual(gks.classify("x", r(hp=3), r()), "nontrivial")
        self.assertEqual(gks.classify("x", r(), r(paid=1)), "nontrivial")
        self.assertEqual(gks.classify("x", r(won=False), r(won=False)), "lost")
        self.assertEqual(gks.classify("x", r(won=False), r()), "nontrivial")
        self.assertEqual(gks.classify("x", {"error": "超时"}, r()), "error")
        old = r()
        del old["closureHealingCertified"]
        self.assertEqual(gks.classify("x", old, r()), "nontrivial")  # 旧格式结果没有证明字段：保守

    def test_groups_join_encounters_and_templates_across_phases(self):
        es = [{"name": "a", "encounter": "E1", "scenarioPhase": "sweep", "tag": "sweep_000_x"},
              {"name": "b", "encounter": "E2", "scenarioPhase": "synergy", "tag": "synergy_foo_bar_003"},
              {"name": "c", "encounter": "E3", "scenarioPhase": "high-risk-synergy", "tag": "hr_synergy_foo_bar_104"},
              {"name": "d", "encounter": "E1", "scenarioPhase": "sweep", "tag": "sweep_009_y"},
              {"name": "e", "encounter": "E4", "scenarioPhase": "sweep", "tag": "sweep_010_z"}]
        g = gks.groups_of(es)
        self.assertEqual(g["a"], g["d"])
        self.assertEqual(g["b"], g["c"])
        self.assertEqual(len({g["a"], g["b"], g["e"]}), 3)

    def test_balanced_split_keeps_groups_and_is_reproducible(self):
        rows = [{"name": f"r{i}", "roomType": ["Boss", "Elite", "Monster"][i % 3], "character": f"C{i % 4}",
                 "phase": "sweep", "hpBucket": "0"} for i in range(40)]
        group = {r["name"]: f"g{int(r['name'][1:]) // 2}" for r in rows}
        d1, h1 = gks.balanced_group_split(rows, group, 7)
        d2, h2 = gks.balanced_group_split(rows, group, 7)
        self.assertEqual((d1, h1), (d2, h2))
        self.assertEqual(sorted(d1 + h1), sorted(r["name"] for r in rows))
        self.assertEqual(len(d1), 20)
        for gname in set(group.values()):
            members = [n for n in group if group[n] == gname]
            self.assertTrue(all(n in d1 for n in members) or all(n in h1 for n in members))
        # 强制进调试集的根连同整组进调试集
        for seed in range(5):
            d, h = gks.balanced_group_split(rows, group, seed, ["r7"])
            self.assertIn("r7", d)
            self.assertIn("r6", d)  # 与 r7 同组

    def test_stratified_sample(self):
        rows = [{"name": f"r{i:02d}", "roomType": "Monster" if i < 30 else "Elite"} for i in range(40)]
        s = gks.stratified_sample(rows, "roomType", 8, 1)
        self.assertEqual(len(s), 8)
        self.assertEqual(sum(n < "r30" for n in s), 6)
        self.assertEqual(s, gks.stratified_sample(rows, "roomType", 8, 1))


class PotionSweepTest(unittest.TestCase):
    def test_base_price_matches_kernel_table(self):
        self.assertEqual(pps.base_price("FlexPotion", 80), 9)
        self.assertEqual(pps.base_price("LiquidMemories", 80), 14)
        self.assertEqual(pps.base_price("SwiftPotion", 80), 18)
        self.assertEqual(pps.base_price("Ambergris", 80), 32)   # max(18, ⌈40% × 80⌉)
        self.assertEqual(pps.base_price("BloodPotion", 80), 17)  # max(9, ⌊20% × 80⌋ + 1)
        self.assertEqual(pps.base_price("PotionShapedRock", 80), 0)
        self.assertEqual(pps.camel("POTION.SWIFT_POTION"), "SwiftPotion")

    def test_consumed_start_potions_by_slot(self):
        belt = ["FlexPotion", None, "SwiftPotion"]
        acts = [{"kind": "UsePotion", "potionSlot": 0, "potionId": "FlexPotion"},
                # 生成的药填进空栏后被喝：不算开战药水
                {"kind": "UsePotion", "potionSlot": 1, "potionId": "FirePotion"},
                # 同一栏位第二次：生成的药
                {"kind": "UsePotion", "potionSlot": 0, "potionId": "FlexPotion"}]
        self.assertEqual(pps.consumed_start_potions(belt, acts, 1), ["FlexPotion"])
        # 记录的开战药水净减少比对上的多（自动触发）：余数记「其它」
        self.assertEqual(pps.consumed_start_potions(belt, acts, 2), ["FlexPotion", "其它"])


class BatchBenchTest(unittest.TestCase):
    def test_root_policy_merged_into_both_policy_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "p.json")
            with open(p, "w") as f:
                json.dump({"beamWidth": 96, "accelerations": {"enablePor": True}}, f)
            args = batch_bench.with_root_policy(["--policy", p, "--boss-policy", p, "--dop", "1"],
                                                {"isNonFinalAct3Boss": True}, d, "k")
            self.assertEqual(args[4:], ["--dop", "1"])
            for i in (1, 3):
                with open(args[i]) as f:
                    pol = json.load(f)
                self.assertEqual(pol, {"beamWidth": 96, "accelerations": {"enablePor": True}, "isNonFinalAct3Boss": True})
            # 配置里没有策略文件时新建一个
            args = batch_bench.with_root_policy(["--beam", "480"], {"potionPolicy": "Disabled"}, d, "k2")
            self.assertEqual(args[:2], ["--beam", "480"])
            with open(args[3]) as f:
                self.assertEqual(json.load(f), {"potionPolicy": "Disabled"})

    def test_time_output_parsing(self):
        err = ("错误: 某根导入失败\n        1.20 real         1.00 user         0.10 sys\n"
               "           367001600  maximum resident set size\n                   0  average shared memory size\n")
        self.assertEqual(batch_bench.max_rss_mb(err), 350)
        self.assertEqual(batch_bench.strip_time(err), "错误: 某根导入失败")
        self.assertIsNone(batch_bench.max_rss_mb("没有统计"))
        self.assertEqual(batch_bench.strip_time("只有错误"), "只有错误")

    def test_parse_config_expands_prod(self):
        name, args = batch_bench.parse_config("prod-r3=PROD --refine-turns 3")
        self.assertEqual(name, "prod-r3")
        self.assertEqual(args, batch_bench.PROD_ARGS + ["--refine-turns", "3"])


if __name__ == "__main__":
    unittest.main()
