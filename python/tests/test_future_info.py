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


class Round2Test(unittest.TestCase):
    def test_route_score_cap_gamma_and_agg(self):
        from laplace.search.scout_route import aggregate
        cat = S.apply_valuation_knobs(S.Cat(CAT), card_bonus=BONUS)
        echo = {"id": "ECHO_FORM", "up": 0, "rarity": "Rare", "type": "Power"}
        v = S.card_val(echo | {"upgrades": 0}, cat)
        floors = [{"encounter": None, "card_rewards": [[echo]]}, {"encounter": "X_NORMAL", "card_rewards": [[echo]]}]
        s, g, l = route_score(floors, 1, cat, thr=v - 3.0, lam=0.0, cap=2.0, gamma=0.5)
        self.assertAlmostEqual(g, 2.0 + 0.5 * 2.0)                 # 超额 3 封顶 2；第二层乘 0.5
        s0, g0, _ = route_score(floors, 1, cat, thr=v - 3.0, lam=0.0, cap=0, gamma=1.0)
        self.assertAlmostEqual(g0, 6.0)                            # cap 0 = 不封顶、gamma 1 = 不衰减（第一版行为）
        self.assertEqual(aggregate([1.0, 3.0], "max"), 3.0)
        self.assertEqual(aggregate([1.0, 3.0], "mean"), 2.0)
        self.assertEqual(aggregate([1.0, 3.0], "blend"), 2.5)
        self.assertIsNone(aggregate([], "blend"))

    def test_rest_tiers(self):
        from laplace.search.expand import RoomCfg, fork_candidates, rest_threshold, steps_to_boss, forced_rest_smith
        nodes = [{"col": 0, "row": r, "type": "RestSite" if r in (5, 13) else "Monster", "children": [f"0,{r+1}"]} for r in range(1, 15)]
        def obs(row, hp):
            return {"player": {"hp": hp, "maxHp": 100, "deck": [{"id": "STRIKE", "upgrades": 0}]},
                    "map": {"nodes": nodes, "current": f"0,{row}", "boss": "0,15"}, "screen": {}}
        self.assertEqual(steps_to_boss(obs(13, 50)), 2)
        self.assertEqual(steps_to_boss(obs(5, 50)), 10)
        d, t = RoomCfg(), RoomCfg(rest_heal_mid=0.45, rest_heal_preboss=0.70)
        self.assertEqual(rest_threshold(obs(5, 50), d), 0.85)
        self.assertEqual(rest_threshold(obs(5, 50), t), 0.45)
        self.assertEqual(rest_threshold(obs(13, 50), t), 0.70)
        self.assertEqual(rest_threshold(obs(13, 50), RoomCfg(rest_heal_mid=0.45)), 0.85)   # 只给幕中：首领前仍用 rest_heal_below
        cat = S.Cat({"cards": [{"id": "STRIKE", "type": "Attack", "rarity": "Basic", "maxUpgrades": 1}]})
        legal = [{"kind": "rest", "optionId": o, "key": f"rest:{o}"} for o in ("HEAL", "SMITH")]
        fc = lambda o, cfg: [c[0] for c in fork_candidates({"screen": "rest_site", "legal_actions": legal, "observation": o}, None, cfg, cat, None)]
        self.assertEqual(fc(obs(5, 60), d), ["HEAL", "SMITH"])        # 缺省：生命 0.60 < 0.85 → 分叉
        self.assertEqual(fc(obs(5, 60), t), [])                       # 幕中 0.45：只剩锻造，不分叉
        self.assertEqual(fc(obs(13, 60), t), ["HEAL", "SMITH"])       # 首领前 0.70：分叉
        resp = lambda o: {"screen": "rest_site", "legal_actions": legal, "observation": o}
        self.assertIsNone(forced_rest_smith(resp(obs(5, 60)), d, cat))          # 缺省不强制
        self.assertEqual(forced_rest_smith(resp(obs(5, 60)), t, cat), "rest:SMITH")
        self.assertIsNone(forced_rest_smith(resp(obs(13, 60)), t, cat))         # 首领前低于 0.70：照旧分叉
        self.assertEqual(BeamConfig(rest_heal_mid=0.45).knobs(), {"rest_heal_mid": 0.45})
        self.assertEqual(BeamConfig(scout_cap=1.0, scout_agg="max").knobs(), {})              # 侦察没开：不算
        self.assertEqual(BeamConfig(scout_route=1.0, scout_agg="max").knobs(), {"scout_route": 1.0, "scout_agg": "max"})


class LockWidthTest(unittest.TestCase):
    def test_act_start_one_wide_stays_one_and_can_swap(self):
        from laplace.search.scout_route import lock_width
        cands = [("map:0,1", "0,1", "Monster", 15.0), ("map:2,1", "2,1", "Monster", 14.0), ("map:4,1", "4,1", "Monster", 13.0)]
        orig = [cands[0]]                                           # 幕初：rank_map_options 按房型去重只给 1 格
        old = rerank(cands, {"4,1": 3.0}, 1.0)
        self.assertEqual(len(old[:2]), 2)                           # 不锁：白多展开一格（旧行为）
        new = lock_width(old, len(orig[:2]))
        self.assertEqual([o[1] for o in new], ["4,1"])             # 锁：仍 1 格，被侦察换成 4,1
        self.assertEqual([o[1] for o in lock_width(rerank(cands, {}, 1.0), 1)], ["0,1"])

    def test_mid_act_dedup_within_width(self):
        from laplace.search.scout_route import lock_width
        cands = [("map:0,5", "0,5", "Monster", 15.0), ("map:1,5", "1,5", "Monster", 14.9), ("map:2,5", "2,5", "Elite", 14.0),
                 ("map:3,5", "3,5", "RestSite", 13.0)]
        new = lock_width(rerank(cands, {"1,5": 1.0}, 1.0), 2)
        self.assertEqual([o[1] for o in new], ["1,5", "2,5"])       # 两个 Monster 只留排前的一个；第二格按去重规则（优先 Elite 等）
        self.assertLessEqual(len(lock_width(rerank(cands, {}, 1.0), 2)), 2)
        self.assertEqual(len({o[2] for o in new}), len(new))

    def test_off_unchanged_and_knobs(self):
        cands = [("map:0,5", "0,5", "Monster", 15.0), ("map:2,5", "2,5", "Elite", 14.0)]
        self.assertEqual(rerank(cands, {"2,5": 2.0}, 1.0), [cands[1], cands[0]])
        self.assertEqual(BeamConfig(scout_lock_width=True).knobs(), {})            # 侦察没开：不算
        self.assertEqual(BeamConfig(scout_route=1.0, scout_lock_width=True).knobs(), {"scout_route": 1.0, "scout_lock_width": True})
        # rank_map_options 抽出 diverse_pick 后结果不变（MapOptionsTest 另有覆盖）
        self.assertEqual(S.diverse_pick(["a", "b", "c"], {"a": "Monster", "b": "Monster", "c": "Elite"}, 3), ["a", "c"])

    def test_loss_gamma(self):
        cat = S.apply_valuation_knobs(S.Cat(CAT))
        floors = [{"encounter": "X_NORMAL", "card_rewards": []}, {"encounter": "Y_ELITE", "card_rewards": []}]
        self.assertAlmostEqual(route_score(floors, 1, cat, 9, 1.0)[2], 5.9 + 15.1)
        self.assertAlmostEqual(route_score(floors, 1, cat, 9, 1.0, loss_gamma=0.5)[2], 5.9 + 0.5 * 15.1)
