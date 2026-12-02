"""整局束搜索的单元测试（不起外壳）。在 python/ 目录下：python3 -m unittest discover -s tests

单卡粗分与四项评分的典型情形、去重键、小生境配额、预算降级、确定性归并（打乱完成次序）、地图分叉候选。
静态目录用测试里手写的最小条目（字段格式同外壳 catalog 命令的 formatVersion 2）。
"""
import random
import threading
import time
import unittest

from laplace.search import scoring as S
from laplace.search.beam import ShellPool, degrade_stage, layer_plan
from laplace.search.cache import CombatCache


def V(t, v):
    return {"v": v, "t": t}


CAT = S.Cat({
    "cards": [
        {"id": "HEAVY", "type": "Attack", "rarity": "Rare", "cost": "1", "keywords": "",
         "vars": {"Damage": V("DamageVar", 9)}, "upgrades": [{"level": 1, "cost": "0", "costChanged": True, "keywords": "",
                                                              "vars": {"Damage": V("DamageVar", 12)}}]},
        {"id": "STRIKE", "type": "Attack", "rarity": "Basic", "cost": "1", "keywords": "", "vars": {"Damage": V("DamageVar", 6)},
         "upgrades": [{"level": 1, "cost": "1", "costChanged": False, "keywords": "", "vars": {"Damage": V("DamageVar", 9)}}]},
        {"id": "DEFEND", "type": "Skill", "rarity": "Basic", "cost": "1", "keywords": "", "vars": {"Block": V("BlockVar", 5)}},
        {"id": "CURSE", "type": "Curse", "rarity": "Curse", "cost": "-1", "keywords": "Unplayable", "vars": {}},
        {"id": "DRAW", "type": "Skill", "rarity": "Uncommon", "cost": "X", "keywords": "Retain,Innate",
         "vars": {"Cards": V("CardsVar", 4), "Energy": V("EnergyVar", 1), "P": V("PowerVar:StrengthPower", 1)}},
        {"id": "BIG", "type": "Power", "rarity": "Common", "cost": "3", "keywords": "", "vars": {}},
    ],
    "relics": [{"id": "R1", "rarity": "Rare"}, {"id": "R2", "rarity": "Starter"}, {"id": "R3", "rarity": "Ancient"}],
    "potions": [{"id": "P1", "rarity": "Common"}, {"id": "P2", "rarity": "Rare"}],
})


def card(cid, rarity, ctype, up=0, ench=None, aff=None):
    return {"id": cid, "rarity": rarity, "type": ctype, "upgrades": up, "enchantment": ench, "affliction": aff}


def obs_of(deck, hp=50, mhp=80, gold=100, relics=("R2",), pots=(None, None, None), act=1, mode="Standard", dominion=None,
           current="1,1"):
    return {"run": {"act": act, "gameMode": mode, "dominion": dominion},
            "player": {"hp": hp, "maxHp": mhp, "gold": gold, "deck": deck,
                       "relics": [{"id": r, "stack": 1} for r in relics], "potionSlots": list(pots)},
            "map": {"current": current}}


class CardValTest(unittest.TestCase):
    def test_rare_attack_dense(self):
        # 稀有 3.0 + 1 费 0.4 + 伤害 9/1 ≥ 9 的 0.6
        self.assertAlmostEqual(S.card_val(card("HEAVY", "Rare", "Attack"), CAT), 4.0)

    def test_upgrade_uses_upgraded_values(self):
        # 稀有 3.0 + 升级 0.8 + 费用改动 0.6 + 0 费 0.6 + 伤害 12/1 0.6
        self.assertAlmostEqual(S.card_val(card("HEAVY", "Rare", "Attack", up=1), CAT), 5.6)

    def test_basic_strike(self):
        self.assertAlmostEqual(S.card_val(card("STRIKE", "Basic", "Attack"), CAT), -1.1)
        # 升级后伤害 9：-1.5 + 0.8 + 0.4 + 0.6
        self.assertAlmostEqual(S.card_val(card("STRIKE", "Basic", "Attack", up=1), CAT), 0.3)

    def test_curse_no_double_unplayable_penalty(self):
        self.assertAlmostEqual(S.card_val(card("CURSE", "Curse", "Curse"), CAT), -4.0)

    def test_x_cost_keywords_vars_and_dread_mult(self):
        # 罕见 2.0 + X 0.3 + 固有 0.2 + 保留 0.3 + 过牌 0.5*3 + 能量 0.8 + 能力变量 0.5 = 5.6
        c = card("DRAW", "Uncommon", "Skill")
        self.assertAlmostEqual(S.card_val(c, CAT), 5.6)
        self.assertAlmostEqual(S.card_val(c, CAT, cards_mult=1.5), 5.6 + 0.75)

    def test_cost3_enchant_affliction(self):
        # 普通 1.0 − 3 费 0.4 + 附魔 1.0 − 苦难 1.5
        c = card("BIG", "Common", "Power", ench={"id": "E", "amount": 1}, aff="A")
        self.assertAlmostEqual(S.card_val(c, CAT), 0.1)


class NodeScoreTest(unittest.TestCase):
    def setUp(self):
        self.deck = [card("STRIKE", "Basic", "Attack")] * 2 + [card("HEAVY", "Rare", "Attack")]

    def test_four_scores_act1(self):
        o = obs_of(self.deck, hp=80, mhp=80, gold=100, relics=("R1", "R2"), pots=("P1", None, "P2"))
        s = S.node_scores(o, CAT)
        vals = [-1.1, -1.1, 4.0]
        deck_score = 4.0 * sum(vals) / 3 + 6.0 * sum(vals) / 3 - 1.2 * 2
        self.assertAlmostEqual(s["_deck_score"], deck_score)
        surv = 100.0 + 0.6 * 80 + 1.5 * 15
        scale = 1.6 * 14 + 1.5 * deck_score + 0.08 * 100
        tempo = 2.0 * deck_score - 1.5 * 3 + 0.12 * 100 + 0.8 * 15
        self.assertAlmostEqual(s["surv"], surv)
        self.assertAlmostEqual(s["scale"], scale)
        self.assertAlmostEqual(s["tempo"], tempo)
        self.assertAlmostEqual(s["total"], 0.45 * surv + 0.40 * scale + 0.15 * tempo)

    def test_act3_weights_and_deck_bloat(self):
        deck = [card("STRIKE", "Basic", "Attack")] * 30
        s3 = S.node_scores(obs_of(deck, act=3), CAT)
        s1 = S.node_scores(obs_of(deck, act=1), CAT)
        # 第一幕软上限 18、第三幕 27
        self.assertAlmostEqual(s1["_deck_score"] - s3["_deck_score"], -1.8 * (12 - 3))
        self.assertAlmostEqual(s3["total"], 0.35 * s3["surv"] + 0.50 * s3["scale"] + 0.15 * s3["tempo"])

    def test_dread_survival_and_dominion(self):
        o = obs_of(self.deck, hp=40, mhp=80, pots=("P1", None, None), mode="Dread", dominion="QUEEN_DOMINION")
        s = S.node_scores(o, CAT)
        hpw = 0.5 ** 0.7
        self.assertAlmostEqual(s["surv"], 130.0 * hpw + 0.6 * 80 + 1.5 * 5 * 1.3 + 15.0 * hpw)
        o2 = obs_of([card("DRAW", "Uncommon", "Skill")], mode="Dread", dominion="SOUL_FYSH_DOMINION")
        self.assertAlmostEqual(S.node_scores(o2, CAT)["_deck_score"], 10.0 * (5.6 + 0.75))

    def test_dead_hp_not_negative(self):
        s = S.node_scores(obs_of(self.deck, hp=0), CAT)
        self.assertAlmostEqual(s["surv"], 0.6 * 80)


class DedupTest(unittest.TestCase):
    def test_order_insensitive_and_gold_bucket(self):
        a = obs_of([card("STRIKE", "Basic", "Attack"), card("HEAVY", "Rare", "Attack", up=1)], gold=100, relics=("R1", "R2"),
                   pots=("P1", None, "P2"))
        b = obs_of([card("HEAVY", "Rare", "Attack", up=1), card("STRIKE", "Basic", "Attack")], gold=124, relics=("R2", "R1"),
                   pots=("P2", "P1", None), hp=10)
        self.assertEqual(S.key_text(S.dedup_key(a)), S.key_text(S.dedup_key(b)))
        c = obs_of(a["player"]["deck"], gold=125, relics=("R1", "R2"), pots=("P1", None, "P2"))
        self.assertNotEqual(S.key_text(S.dedup_key(a)), S.key_text(S.dedup_key(c)))

    def test_enchantment_and_position_matter(self):
        a = obs_of([card("STRIKE", "Basic", "Attack")])
        b = obs_of([card("STRIKE", "Basic", "Attack", ench={"id": "E", "amount": 2})])
        c = obs_of([card("STRIKE", "Basic", "Attack")], current="2,1")
        self.assertEqual(len({S.key_text(S.dedup_key(x)) for x in (a, b, c)}), 3)

    def test_deduplicate_keeps_best(self):
        n1 = FakeNode(0, total=10, obs=obs_of([], hp=30))
        n2 = FakeNode(1, total=5, obs=obs_of([], hp=40))
        n3 = FakeNode(2, total=7, obs=obs_of([], hp=40))
        kept, pruned = S.deduplicate([n1, n2, n3])
        self.assertEqual([n.order for n in kept], [2])         # 血多者胜；同血同金币按 S_total
        self.assertEqual({n.order for n in pruned}, {0, 1})
        self.assertTrue(all(n.prune_reason == "dedup" and n.dup_of == "b2" for n in pruned))


class FakeNode:
    def __init__(self, order, total=0.0, surv=0.0, scale=0.0, tempo=0.0, obs=None):
        self.order = order
        self.branch_id = f"b{order}"
        self.scores = {"total": total, "surv": surv, "scale": scale, "tempo": tempo}
        self.obs = obs or obs_of([])
        self.dedup = S.dedup_key(self.obs)
        self.niche = self.prune_reason = self.dup_of = None


class NicheTest(unittest.TestCase):
    def nodes(self):
        # order: total, surv, scale, tempo
        rows = [(10, 1, 1, 1), (9, 2, 9, 1), (8, 9, 2, 1), (7, 3, 8, 9), (6, 8, 3, 2), (5, 1, 1, 8), (4, 1, 7, 1)]
        return [FakeNode(i, *r) for i, r in enumerate(rows)]

    def test_b4_standard(self):
        ns = self.nodes()
        q = S.quotas_for(4, 4, "Standard", 0)
        self.assertEqual(q, {"total": 2, "surv": 1, "scale": 1, "tempo": 0})
        surv, cut = S.select_by_niches(ns, 4, q)
        self.assertEqual([(n.order, n.niche) for n in surv], [(0, "total"), (1, "total"), (2, "surv"), (3, "scale")])
        self.assertEqual([n.order for n in cut], [4, 5, 6])
        self.assertTrue(all(n.prune_reason == "beam_cut" for n in cut))

    def test_b6_standard_and_dread(self):
        surv, _ = S.select_by_niches(self.nodes(), 6, S.quotas_for(6, 6, "Standard", 0))
        self.assertEqual([(n.order, n.niche) for n in surv],
                         [(0, "total"), (1, "total"), (2, "surv"), (3, "scale"), (6, "scale"), (5, "tempo")])
        surv, _ = S.select_by_niches(self.nodes(), 6, S.quotas_for(6, 6, "Dread", 0))
        self.assertEqual([(n.order, n.niche) for n in surv],
                         [(0, "total"), (1, "total"), (2, "surv"), (4, "surv"), (3, "scale"), (5, "tempo")])

    def test_fill_by_total_and_ties_by_order(self):
        ns = [FakeNode(i, total=1.0, surv=1.0, scale=1.0, tempo=1.0) for i in range(5)]
        surv, cut = S.select_by_niches(ns, 4, {"total": 1, "surv": 0, "scale": 0, "tempo": 0})
        self.assertEqual([(n.order, n.niche) for n in surv], [(0, "total"), (1, "total_fill"), (2, "total_fill"), (3, "total_fill")])
        self.assertEqual([n.order for n in cut], [4])

    def test_fewer_than_width(self):
        surv, cut = S.select_by_niches(self.nodes()[:2], 4, S.quotas_for(4, 4, "Standard", 0))
        self.assertEqual(len(surv), 2)
        self.assertEqual(cut, [])

    def test_degraded_quotas(self):
        self.assertEqual(S.quotas_for(6, 3, "Standard", 2), {"total": 1, "surv": 1})
        surv, _ = S.select_by_niches(self.nodes(), 3, S.quotas_for(6, 3, "Standard", 2))
        self.assertEqual([(n.order, n.niche) for n in surv], [(0, "total"), (2, "surv"), (1, "total_fill")])
        self.assertEqual(S.quotas_for(4, 1, "Standard", 3), {"total": 1})


class DiagnosticsTest(unittest.TestCase):
    def test_ranks_and_cutoff(self):
        ns = NicheTest().nodes()
        for n in ns:
            n.rank_in_layer = n.niche_ranks = n.beam_cutoff_score = None
        surv, cut = S.select_by_niches(ns, 4, S.quotas_for(4, 4, "Standard", 0))
        line = S.rank_diagnostics(ns, surv)
        self.assertEqual([n.rank_in_layer for n in ns], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(ns[4].niche_ranks, {"total": 5, "surv": 2, "scale": 4, "tempo": 3})
        # 分数线：S_total 入选者最低 9、S_surv 入选者 9、S_scale 入选者 8
        self.assertEqual(line, {"total": 9, "surv": 9, "scale": 8})
        self.assertEqual(ns[4].beam_cutoff_score, line)
        self.assertIsNone(ns[0].beam_cutoff_score)
        self.assertTrue(all(n.prune_reason == "beam_cut" for n in cut))

    def test_state_context(self):
        o = obs_of([], act=2, mode="Dread", dominion="QUEEN_DOMINION")
        o["omniscient"] = {"acts": [{"boss": "B1"}, {"boss": "B2", "secondBoss": None, "dominion": "QUEEN_DOMINION"}, {}]}
        st = S.state_summary(o)
        self.assertEqual((st["act"], st["dominion"], st["act_dominion"], st["upcoming_boss"]), (2, "QUEEN_DOMINION", "QUEEN_DOMINION", ["B2"]))


class BudgetTest(unittest.TestCase):
    def test_stages(self):
        self.assertEqual(degrade_stage(97, 140), 0)
        self.assertEqual(degrade_stage(98, 140), 1)        # 70%
        self.assertEqual(degrade_stage(119, 140), 2)       # 85%
        self.assertEqual(degrade_stage(140, 140), 3)
        self.assertEqual(degrade_stage(10, 140, prev=2), 2)   # 只升不降

    def test_layer_plan(self):
        self.assertEqual(layer_plan(4, 0), (4, 2, True, 3))
        self.assertEqual(layer_plan(6, 0), (6, 3, True, 3))
        self.assertEqual(layer_plan(6, 1), (6, 2, False, 3))
        self.assertEqual(layer_plan(6, 2), (3, 2, False, 3))
        self.assertEqual(layer_plan(4, 2), (2, 2, False, 3))
        self.assertEqual(layer_plan(4, 3), (1, 1, False, 1))


class DeterministicMergeTest(unittest.TestCase):
    def test_pool_results_by_index_regardless_of_completion(self):
        class FakePool(ShellPool):
            def _shell(self, i):
                return i

        outs = []
        for seed in range(3):
            rnd = random.Random(seed)
            delays = [rnd.random() * 0.02 for _ in range(12)]
            done = []
            lock = threading.Lock()

            def fn(sh, t):
                time.sleep(delays[t])
                with lock:
                    done.append(t)
                return {"idx": t, "new_cache": {f"k{t % 4}": {"cid": f"t{t}"}}, "solves": t}
            res = FakePool(4, "/nonexistent").run(list(range(12)), fn)
            self.assertEqual([r["idx"] for r in res], list(range(12)))
            c = CombatCache()
            c.merge(res, 1)
            outs.append((sorted(c.d.items()), done))
        # 完成次序各不相同，归并结果相同；同一个键「任务编号小者先写者胜」
        self.assertEqual(outs[0][0], outs[1][0])
        self.assertEqual(outs[0][0], outs[2][0])
        self.assertEqual(dict(outs[0][0]), {f"k{i}": {"cid": f"t{i}"} for i in range(4)})

    def test_cache_drops_old_layers(self):
        c = CombatCache(keep_layers=2)
        c.merge([{"new_cache": {"a": 1}}], 1)
        c.merge([{"new_cache": {"b": 2}}], 2)
        self.assertEqual(sorted(c.d), ["a", "b"])
        c.merge([{"new_cache": {"c": 3}}], 3)
        self.assertEqual(sorted(c.d), ["b", "c"])

    def test_cache_key_ignores_volatile(self):
        o = obs_of([card("STRIKE", "Basic", "Attack")])
        o.update(runId="x", step=3, save={"save_time": 1}, screen={"encounter": "E", "roomType": "Monster", "playable": True})
        o2 = dict(o, runId="y", step=9, save={"save_time": 2}, screen={"encounter": "E", "roomType": "Monster", "playable": False})
        self.assertEqual(S.combat_cache_key(o), S.combat_cache_key(o2))
        o3 = dict(o, screen={"encounter": "F", "roomType": "Monster"})
        self.assertNotEqual(S.combat_cache_key(o), S.combat_cache_key(o3))


class MapOptionsTest(unittest.TestCase):
    def test_rank(self):
        nodes = [
            {"col": 0, "row": 1, "type": "Monster", "children": ["0,2"]},
            {"col": 1, "row": 1, "type": "Monster", "children": ["0,2"]},
            {"col": 2, "row": 1, "type": "RestSite", "children": ["0,2"]},
            {"col": 3, "row": 1, "type": "Unknown", "children": ["0,2"]},
            {"col": 0, "row": 2, "type": "Treasure", "children": []},
        ]
        o = obs_of([], hp=30, mhp=80)
        o["map"] = {"current": "1,0", "nodes": nodes, "visited": []}
        peek = [{"coord": "0,1", "roomType": "Monster"}, {"coord": "1,1", "roomType": "Monster"},
                {"coord": "2,1", "roomType": "RestSite"}, {"coord": "3,1", "roomType": "Shop"}]
        r = S.rank_map_options(o, peek, 3)
        # 血量低于回血阈值：休息处 3.0 最高；第二个取不同房型且优先精英 / 商店 / 休息处 → 问号房（实际是商店）；第三个是剩下不同房型的普通战
        self.assertEqual([x[0] for x in r], ["map:2,1", "map:3,1", "map:0,1"])
        self.assertEqual([x[0] for x in S.rank_map_options(o, peek, 2)], ["map:2,1", "map:3,1"])


if __name__ == "__main__":
    unittest.main()


class KnobsTest(unittest.TestCase):
    """估值开关（--rest-heal-below / --relic-coef / --deck-coef）：缺省值下输出与改动前逐值相同，非缺省值生效。"""

    DECK = [card("HEAVY", "Rare", "Attack", up=1), card("STRIKE", "Basic", "Attack"), card("DEFEND", "Basic", "Skill"),
            card("DRAW", "Uncommon", "Skill"), card("CURSE", "Curse", "Curse")]

    def _obs(self, act=1):
        return obs_of(self.DECK, hp=37, mhp=77, gold=213, relics=("R1", "R2", "R3"), pots=("P1", "P2", None), act=act)

    def test_node_scores_default_golden(self):
        # 金值由改动前（main b3e91dd）的 node_scores 算出
        golden = {1: 87.3307829508566, 2: 83.90686262298365, 3: 80.48294229511069}
        for act, tot in golden.items():
            s = S.node_scores(self._obs(act), CAT)
            self.assertAlmostEqual(s["total"], tot, places=9)      # 容差比较：带 numpy 的解释器上末位会差
            self.assertAlmostEqual(s["scale"], 60.09, places=9)
            self.assertEqual(s, S.node_scores(self._obs(act), CAT, 1.6, 1.5))
            self.assertEqual(s, S.node_scores(self._obs(act), CAT, surv_coef=1.0))

    def test_surv_coef_only_total(self):
        base = S.node_scores(self._obs(2), CAT)
        s = S.node_scores(self._obs(2), CAT, surv_coef=0.5)
        self.assertEqual((s["surv"], s["scale"], s["tempo"]), (base["surv"], base["scale"], base["tempo"]))
        self.assertAlmostEqual(base["total"] - s["total"], 0.40 * 0.5 * base["surv"])

    def test_node_scores_coefs_apply(self):
        base = S.node_scores(self._obs(), CAT)
        s = S.node_scores(self._obs(), CAT, relic_coef=0.4, deck_coef=3.0)
        self.assertAlmostEqual(s["scale"], 0.4 * 24 + 3.0 * base["_deck_score"] + 0.08 * 213)
        self.assertEqual((s["surv"], s["tempo"]), (base["surv"], base["tempo"]))
        self.assertAlmostEqual(s["total"] - base["total"], 0.40 * (s["scale"] - base["scale"]))

    def _rest(self, hp, cfg):
        from laplace.search.expand import fork_candidates
        cat = S.Cat({"cards": [{"id": "STRIKE", "type": "Attack", "rarity": "Basic", "maxUpgrades": 1}]})
        legal = [{"kind": "rest", "optionId": o, "key": f"rest:{o}"} for o in ("HEAL", "SMITH", "LIFT")]
        resp = {"screen": "rest_site", "legal_actions": legal,
                "observation": {"player": {"hp": hp, "maxHp": 100, "deck": [card("STRIKE", "Basic", "Attack")]}, "screen": {}}}
        return [c[0] for c in fork_candidates(resp, None, cfg, cat, None)]

    def test_rest_heal_threshold(self):
        from laplace.search.expand import RoomCfg
        d, lo = RoomCfg(), RoomCfg(rest_heal_below=0.55)
        self.assertEqual(d.rest_heal_below, 0.85)
        self.assertEqual(self._rest(70, d), ["HEAL", "SMITH"])
        self.assertEqual(self._rest(84, d), ["HEAL", "SMITH"])
        self.assertEqual(self._rest(90, d), ["SMITH", "LIFT"])
        self.assertEqual(self._rest(70, lo), [])          # 只剩锻造一个候选：不分叉，交给缺省策略
        self.assertEqual(self._rest(50, lo), ["HEAL", "SMITH"])
        self.assertEqual(self._rest(90, lo), ["SMITH", "LIFT"])   # 特殊选项门槛仍是 0.85

    def _forced(self, hp, cfg, deck_up=0, opts=("HEAL", "SMITH", "LIFT")):
        from laplace.search.expand import forced_rest_smith
        cat = S.Cat({"cards": [{"id": "STRIKE", "type": "Attack", "rarity": "Basic", "maxUpgrades": 1}]})
        legal = [{"kind": "rest", "optionId": o, "key": f"rest:{o}"} for o in opts]
        resp = {"screen": "rest_site", "legal_actions": legal,
                "observation": {"player": {"hp": hp, "maxHp": 100, "deck": [card("STRIKE", "Basic", "Attack", up=deck_up)]}}}
        return forced_rest_smith(resp, cfg, cat)

    def test_forced_smith_above_threshold(self):
        from laplace.search.expand import RoomCfg
        d, lo = RoomCfg(), RoomCfg(rest_heal_below=0.35)
        for hp in (20, 40, 70, 90):
            self.assertIsNone(self._forced(hp, d))                 # 缺省阈值：从不强制，照旧交给分叉 / 启发式
        self.assertEqual(self._forced(40, lo), "rest:SMITH")
        self.assertEqual(self._forced(35, lo), "rest:SMITH")
        self.assertIsNone(self._forced(34, lo))                    # 阈值以下：照旧（分叉 [HEAL, SMITH]）
        self.assertIsNone(self._forced(40, lo, deck_up=1))         # 没有可锻造的牌
        self.assertIsNone(self._forced(40, lo, opts=("HEAL", "LIFT")))   # 没有锻造选项

    def test_beam_config_knobs(self):
        from laplace.search.beam import BeamConfig
        self.assertEqual(BeamConfig().knobs(), {})
        self.assertEqual(BeamConfig(rest_heal_below=0.85, relic_coef=1.6, deck_coef=1.5).knobs(), {})
        self.assertEqual(BeamConfig(rest_heal_below=0.55).knobs(), {"rest_heal_below": 0.55})
        self.assertEqual(BeamConfig(relic_coef=0.4, deck_coef=3.0).knobs(), {"relic_coef": 0.4, "deck_coef": 3.0})
        self.assertEqual(BeamConfig(surv_coef=1.0).knobs(), {})
        self.assertEqual(BeamConfig(surv_coef=0.5).knobs(), {"surv_coef": 0.5})
        self.assertEqual(BeamConfig(dedup_by_total=False).knobs(), {})
        self.assertEqual(BeamConfig(dedup_by_total=True).knobs(), {"dedup_by_total": True})

    def _reward(self, cfg):
        """卡牌奖励四张：DRAW 5.6、HEAVY 4.0、BIG 带附魔 0.6+附魔、STRIKE −1.1，外加跳过。返回 (候选键, 打分)。"""
        from types import SimpleNamespace
        from laplace.search.expand import fork_candidates
        cards = [card("STRIKE", "Basic", "Attack"), card("BIG", "Common", "Power", ench={"id": "E", "amount": 1}),
                 card("HEAVY", "Rare", "Attack"), card("DRAW", "Uncommon", "Skill")]
        legal = [{"kind": "card_reward_pick", "index": i, "key": f"pick:{i}"} for i in range(4)]
        legal.append({"kind": "card_reward_alt", "option": "Skip", "key": "skip"})
        resp = {"screen": "card_reward", "legal_actions": legal, "observation": {"screen": {"cards": cards}}}
        br = SimpleNamespace(pol=SimpleNamespace(forced_card=None))
        out = fork_candidates(resp, br, cfg, CAT, None)
        return [c[1] for c in out], [c[2] for c in out]

    def test_card_fork_top_and_enchant_bonus(self):
        from laplace.search.expand import RoomCfg
        d = RoomCfg()
        self.assertEqual((d.card_fork_top, d.enchant_bonus), (2, 1.0))
        self.assertEqual(self._reward(d), (["pick:3", "pick:2", "skip"], [5.6, 4.0, None]))
        self.assertEqual(self._reward(RoomCfg(card_fork_top=2, enchant_bonus=1.0)), self._reward(d))
        self.assertEqual(self._reward(RoomCfg(card_fork_top=3)), (["pick:3", "pick:2", "pick:1", "skip"], [5.6, 4.0, 1.6, None]))
        self.assertEqual(self._reward(RoomCfg(card_fork_top=3, enchant_bonus=0.0))[1], [5.6, 4.0, 0.6, None])
        # 附魔加分 4.0：BIG 0.6+4.0=4.6 超过 HEAVY 4.0，挤进前 2
        self.assertEqual(self._reward(RoomCfg(enchant_bonus=4.0)), (["pick:3", "pick:1", "skip"], [5.6, 4.6, None]))

    def test_card_fork_keep_skip(self):
        from laplace.search.beam import BeamConfig
        from laplace.search.expand import RoomCfg, fork_cap, siblings_to_push
        d, k3, k3s = RoomCfg(), RoomCfg(card_fork_top=3), RoomCfg(card_fork_top=3, card_fork_keep_skip=True)
        self.assertFalse(d.card_fork_keep_skip)
        cands, _ = self._reward(k3s)
        self.assertEqual(cands, ["pick:3", "pick:2", "pick:1", "skip"])
        # 缺省 / 只开 K=3：上限 3，第 1 个候选之外只压 2 个兄弟，跳过（下标 3）没被展开
        for cfg in (d, k3):
            self.assertEqual(fork_cap("card_reward", cfg, 3), 3)
        self.assertEqual(siblings_to_push(4, 0, fork_cap("card_reward", k3, 3)), [1, 2])
        self.assertEqual(siblings_to_push(3, 0, fork_cap("card_reward", d, 3)), [1, 2])
        # 打开：卡牌奖励上限 4，跳过也压进队列；其它分叉、降级后的上限 1 以外的界面照旧
        self.assertEqual(fork_cap("card_reward", k3s, 3), 4)
        self.assertEqual(siblings_to_push(4, 0, 4), [1, 2, 3])
        self.assertEqual(cands[3], "skip")
        for scr in ("rest_site", "event", "choose_bundle", "shop"):
            self.assertEqual(fork_cap(scr, k3s, 3), 3)
        self.assertEqual(BeamConfig(card_fork_keep_skip=False).knobs(), {})
        self.assertEqual(BeamConfig(card_fork_top=3, card_fork_keep_skip=True).knobs(),
                         {"card_fork_top": 3, "card_fork_keep_skip": True})

    def test_enchant_bonus_in_card_val_and_node_scores(self):
        c = card("BIG", "Common", "Power", ench={"id": "E", "amount": 1}, aff="A")
        self.assertEqual(S.ENCHANT_BONUS, 1.0)
        self.assertEqual(S.card_val(c, CAT), S.card_val(c, CAT, enchant_bonus=1.0))
        self.assertAlmostEqual(S.card_val(c, CAT, enchant_bonus=0.0), 0.1 - 1.0)
        self.assertEqual(S.card_val(card("BIG", "Common", "Power"), CAT, enchant_bonus=9.0), S.card_val(card("BIG", "Common", "Power"), CAT))
        o = obs_of([c] + self.DECK)
        self.assertEqual(S.node_scores(o, CAT), S.node_scores(o, CAT, enchant_bonus=1.0))
        self.assertLess(S.node_scores(o, CAT, enchant_bonus=0.0)["_deck_score"], S.node_scores(o, CAT)["_deck_score"])
        plain = obs_of(self.DECK)
        self.assertEqual(S.node_scores(plain, CAT, enchant_bonus=0.0), S.node_scores(plain, CAT))

    def test_beam_config_new_knobs(self):
        from laplace.search.beam import BeamConfig
        self.assertEqual(BeamConfig(card_fork_top=2, enchant_bonus=1.0).knobs(), {})
        self.assertEqual(BeamConfig(card_fork_top=3).knobs(), {"card_fork_top": 3})
        self.assertEqual(BeamConfig(card_fork_top=3, enchant_bonus=0.0).knobs(), {"card_fork_top": 3, "enchant_bonus": 0.0})

    def test_dedup_by_total(self):
        def mk(order, hp, total):
            n = FakeNode(order, total=total)
            n.obs = obs_of(self.DECK, hp=hp, gold=100)
            n.dedup = ["same"]
            n.branch_id = f"b{order}"
            return n
        kept, _ = S.deduplicate([mk(0, 60, 50.0), mk(1, 40, 80.0)])
        self.assertEqual([n.order for n in kept], [0])            # 缺省：生命高的留下
        kept, _ = S.deduplicate([mk(0, 60, 50.0), mk(1, 40, 80.0)], by_total=True)
        self.assertEqual([n.order for n in kept], [1])            # 打开：总分高的留下
