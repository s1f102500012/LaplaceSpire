"""--card-bonus 与 --scout-route 的纯函数部分：缺省不变、打开生效、重排规则、路线分。"""
import json
import os
import unittest

from laplace.search import scoring as S
from laplace.search.beam import BeamConfig
from laplace.search.scout_route import rerank, route_score

BONUS = os.path.join(os.path.dirname(S.__file__), "data", "card_bonus_cold4.json")
CAT = {"cards": [{"id": "ECHO_FORM", "type": "Power", "rarity": "Rare", "cost": "3", "keywords": "", "vars": {}},
                 {"id": "ZAP", "type": "Skill", "rarity": "Basic", "cost": "1", "keywords": "", "vars": {}}], "relics": [], "potions": []}


class CardBonusTest(unittest.TestCase):
    def test_default_unchanged_and_on(self):
        c0 = S.Cat(CAT)
        base = S.card_val({"id": "ECHO_FORM"}, c0)
        self.assertEqual(S.card_val({"id": "ECHO_FORM"}, S.apply_valuation_knobs(S.Cat(CAT))), base)
        c1 = S.apply_valuation_knobs(S.Cat(CAT), card_bonus=BONUS)
        self.assertAlmostEqual(S.card_val({"id": "ECHO_FORM"}, c1), base + 2.51)
        self.assertEqual(S.card_val({"id": "ZAP"}, c1), S.card_val({"id": "ZAP"}, c0))
        c2 = S.apply_valuation_knobs(S.Cat(CAT), card_bonus=BONUS, card_bonus_weight=2.0)
        self.assertAlmostEqual(S.card_val({"id": "ECHO_FORM"}, c2), base + 5.02)
        d = json.load(open(BONUS))
        self.assertEqual(set(d["cards"]), {"ECHO_FORM", "CREATIVE_AI", "ICE_LANCE", "FLAK_CANNON"})

    def test_knobs(self):
        self.assertEqual(BeamConfig().knobs(), {})
        self.assertEqual(BeamConfig(card_bonus_weight=3.0, scout_thr=9.0).knobs(), {})     # 没开：附属参数不算
        self.assertEqual(BeamConfig(card_bonus="b.json").knobs(), {"card_bonus": "b.json"})
        self.assertEqual(BeamConfig(scout_route=1.0, scout_lambda=0.1).knobs(), {"scout_route": 1.0, "scout_lambda": 0.1})


class ScoutRouteTest(unittest.TestCase):
    def test_rerank(self):
        opts = [("map:1,2", "1,2", "Monster", 15.0), ("map:3,2", "3,2", "Elite", 14.5), ("map:5,2", "5,2", "Shop", 14.0)]
        self.assertEqual(rerank(opts, {}, 1.0), opts)
        self.assertEqual([o[1] for o in rerank(opts, {"5,2": 2.0}, 1.0)], ["5,2", "1,2", "3,2"])
        self.assertEqual([o[1] for o in rerank(opts, {"5,2": 2.0}, 0.1)], ["1,2", "3,2", "5,2"])   # 权重小不翻
        self.assertEqual([o[1] for o in rerank(opts, {"3,2": 0.5}, 1.0)], ["1,2", "3,2", "5,2"])   # 同分（15.0 vs 15.0）保持原次序

    def test_route_score(self):
        cat = S.apply_valuation_knobs(S.Cat(CAT), card_bonus=BONUS)
        echo = {"id": "ECHO_FORM", "up": 0, "rarity": "Rare", "type": "Power"}
        zap = {"id": "ZAP", "up": 0, "rarity": "Basic", "type": "Skill"}
        floors = [{"encounter": "X_NORMAL", "card_rewards": [[zap, echo]]}, {"encounter": "Y_ELITE", "card_rewards": [[zap]]}]
        s, g, l = route_score(floors, 1, cat, thr=0.0, lam=0.1)
        self.assertAlmostEqual(g, max(0, S.card_val(echo | {"upgrades": 0}, cat)) + max(0, S.card_val(zap | {"upgrades": 0}, cat)))
        self.assertAlmostEqual(l, 5.9 + 15.1)
        self.assertAlmostEqual(s, g - 0.1 * l)


if __name__ == "__main__":
    unittest.main()
