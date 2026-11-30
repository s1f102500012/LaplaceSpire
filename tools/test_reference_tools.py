#!/usr/bin/env python3
"""tools/reference.py、batch_bench.py、potion_price_sweep.py 新增部分的单元测试（标准库 unittest）。

用法（工程根目录）：python3 -I tools/test_reference_tools.py
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import batch_bench  # noqa: E402
import potion_price_sweep as pps  # noqa: E402
import reference  # noqa: E402


class SplitTest(unittest.TestCase):
    def test_batch_split_keeps_batches_together_and_alternates(self):
        names = ["q001-q01-a", "q001-q02-b", "q003-o009-c", "q006-o021-d", "q006-o022-e", "q007-o026-f"]
        s = reference.make_split(names, "batch")
        self.assertEqual(s["debug"], ["q001-q01-a", "q001-q02-b", "q006-o021-d", "q006-o022-e"])
        self.assertEqual(s["holdout"], ["q003-o009-c", "q007-o026-f"])
        self.assertEqual(sorted(s["debug"] + s["holdout"]), sorted(names))

    def test_interleave_split(self):
        s = reference.make_split(["b", "a", "c"], "interleave")
        self.assertEqual((s["debug"], s["holdout"]), (["a", "c"], ["b"]))

    def test_split_label(self):
        self.assertEqual(reference.split_label("prod-r3=x/y.json"), ("prod-r3", "x/y.json"))
        self.assertEqual(reference.split_label("x/prod.json"), ("prod", "x/prod.json"))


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

    def test_parse_config_expands_prod(self):
        name, args = batch_bench.parse_config("prod-r3=PROD --refine-turns 3")
        self.assertEqual(name, "prod-r3")
        self.assertEqual(args, batch_bench.PROD_ARGS + ["--refine-turns", "3"])


if __name__ == "__main__":
    unittest.main()
