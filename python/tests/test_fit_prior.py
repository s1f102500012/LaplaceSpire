"""经验先验：收缩公式、固定时点取牌组、束搜索估值开关（--card-prior / --relic-prior / --rarity-fix / --stage2-keep-scale）。"""
import json
import math
import os
import tempfile
import unittest

from laplace.search import scoring as S
from laplace.train import fit_prior as F


def step(act, deck, relics=(), floor=1):
    return json.dumps({"kind": "step", "run_id": "R", "step": 0, "screen": "map", "act": act, "floor": floor,
                       "observation": {"run": {"act": act}, "player": {"deck": [{"id": d, "upgrades": u} for d, u in deck],
                                                                     "relics": [{"id": r} for r in relics]}}})


class ShrinkTest(unittest.TestCase):
    def test_shrink_formula(self):
        p, d, se = F.shrink(10, 9, 0.5, 10.0)
        self.assertAlmostEqual(p, (9 + 5) / 20)
        self.assertAlmostEqual(d, 0.2)
        self.assertAlmostEqual(se, math.sqrt(0.25 / 10))
        # 小样本收缩得多：同样的原始率，n 小的增量更接近 0
        self.assertLess(F.shrink(2, 2, 0.5, 10.0)[1], F.shrink(50, 50, 0.5, 10.0)[1])

    def test_fit_strength(self):
        # 原始率与 p0 完全一样：看不出组间差别 → 上限（全部收缩到均值）
        self.assertEqual(F.fit_strength([(10, 5, 0.5, 100), (20, 10, 0.5, 100)]), F.M_MAX)
        # 差别很大 → m 小
        m = F.fit_strength([(40, 40, 0.5, 100), (40, 0, 0.5, 100)])
        self.assertLess(m, 5)
        self.assertGreaterEqual(m, 2.0)

    def test_ivw(self):
        d, se = F.ivw([(0.1, 0.1), (0.3, 0.1)])
        self.assertAlmostEqual(d, 0.2)
        self.assertAlmostEqual(se, 0.1 / math.sqrt(2))


class SnapshotTest(unittest.TestCase):
    def test_first_step_of_each_act(self):
        lines = ['{"kind":"start","run_id":"R"}',
                 step(1, [("A", 0)]), step(1, [("A", 0), ("B", 0)]),
                 step(2, [("A", 0), ("B", 1)], ["R1"]), step(2, [("A", 0), ("B", 1), ("C", 0)], ["R1", "R2"]),
                 step(3, [("A", 0), ("B", 1), ("C", 0), ("D", 0)], ["R1", "R2"]),
                 '{"kind":"end","run_id":"R","won":true}']
        snaps = F.snapshots_at_acts(iter(lines))
        self.assertEqual(F.holdings(snaps[2]), ({"A", "B"}, {"R1"}))       # 进第 2 幕那一刻，后面拿的 C 不算
        self.assertEqual(F.holdings(snaps[3])[0], {"A", "B", "C", "D"})
        self.assertEqual(F.holdings(snaps[2], merge_upgrades=False)[0], {"A", "B+1"})
        # 没走到第 3 幕：只有 act2
        self.assertEqual(set(F.snapshots_at_acts(iter(lines[:4]))), {2})
        # 直接从第 1 幕跳到第 3 幕的日志：两个时点都取到同一个观测
        self.assertEqual(set(F.snapshots_at_acts(iter([lines[1], lines[5]]))), {2, 3})

    def test_estimate_delta_sign(self):
        recs = []
        for i in range(40):
            good = i % 2 == 0
            recs.append({"source": "greedy:X", "family": "greedy", "won": good, "reach48": good, "boss_loss": None,
                         "at": {2: ({"STRIKE", "GOOD"} if good else {"STRIKE", "BAD"}, set())}})
        items, meta = F.estimate(recs, 2, 0)
        self.assertGreater(items["GOOD"]["delta"], 0)
        self.assertLess(items["BAD"]["delta"], 0)
        self.assertAlmostEqual(items["STRIKE"]["delta"], 0)
        self.assertEqual(meta["sources"]["greedy:X"]["p0"], 0.5)


class KnobTest(unittest.TestCase):
    CAT_DATA = {"cards": [{"id": "ANC", "type": "Skill", "rarity": "Ancient", "cost": "1", "keywords": "", "vars": {}},
                          {"id": "PLAIN", "type": "Skill", "rarity": "Common", "cost": "1", "keywords": "", "vars": {}}],
                "relics": [{"id": "R1", "rarity": "Rare"}, {"id": "AN", "rarity": "Ancient"}]}

    def _prior(self):
        d = {"meta": {"merge_upgrades": True, "merge_enchant": True},
             "cards": {"combined": [{"id": "PLAIN", "delta": 0.05}], "act2": [{"id": "PLAIN", "delta": -0.1}]},
             "relics": {"combined": [{"id": "AN", "delta": 0.07}]}}
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(d, f)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_defaults_unchanged(self):
        cat = S.Cat(self.CAT_DATA)
        base = S.card_val({"id": "ANC"}, cat), S.card_val({"id": "PLAIN"}, cat)
        S.apply_valuation_knobs(cat)
        self.assertEqual((S.card_val({"id": "ANC"}, cat), S.card_val({"id": "PLAIN"}, cat)), base)
        self.assertEqual(S.relic_val({"id": "AN"}, cat), 10)
        self.assertEqual(S.quotas_for(4, 2, "Standard", 2), {"total": 1, "surv": 1})
        self.assertEqual(S.quotas_for(4, 2, "Standard", 2, False), {"total": 1, "surv": 1})
        from laplace.search.beam import BeamConfig
        self.assertEqual(BeamConfig().knobs(), {})
        self.assertEqual(BeamConfig(card_prior_weight=2.0, relic_prior_weight=0.5).knobs(), {})   # 没给文件：权重不算

    def test_knobs_apply(self):
        f = self._prior()
        cat = S.Cat(self.CAT_DATA)
        anc0, plain0 = S.card_val({"id": "ANC"}, cat), S.card_val({"id": "PLAIN"}, cat)
        S.apply_valuation_knobs(cat, rarity_fix=True, card_prior=f, card_prior_weight=1.0, relic_prior=f, relic_prior_weight=2.0)
        self.assertAlmostEqual(S.card_val({"id": "ANC"}, cat), anc0 + 3.0)
        self.assertAlmostEqual(S.card_val({"id": "PLAIN"}, cat), plain0 + 20 * 0.05)
        self.assertAlmostEqual(S.card_val({"id": "PLAIN", "upgrades": 1}, cat) - S.card_val({"id": "PLAIN"}, S.Cat(self.CAT_DATA)),
                               0.8 + 1.0)      # 缺省合并升级版：升级版也加同一个先验
        self.assertAlmostEqual(S.relic_val({"id": "AN"}, cat), 10 + 2.0 * 100 * 0.07)
        self.assertEqual(S.relic_val({"id": "R1"}, cat), 14)
        cat2 = S.apply_valuation_knobs(S.Cat(self.CAT_DATA), card_prior=f + "@act2")
        self.assertAlmostEqual(S.card_val({"id": "PLAIN"}, cat2), plain0 - 2.0)
        self.assertEqual(S.quotas_for(4, 2, "Standard", 2, True), {"total": 1, "scale": 1})
        self.assertEqual(S.quotas_for(4, 1, "Standard", 3, True), {"total": 1})
        from laplace.search.beam import BeamConfig
        self.assertEqual(BeamConfig(card_prior="p.json", rarity_fix=True, stage2_keep_scale=True).knobs(),
                         {"card_prior": "p.json", "rarity_fix": True, "stage2_keep_scale": True})
        self.assertEqual(BeamConfig(relic_prior="p.json", relic_prior_weight=0.5).knobs(),
                         {"relic_prior": "p.json", "relic_prior_weight": 0.5})


if __name__ == "__main__":
    unittest.main()
