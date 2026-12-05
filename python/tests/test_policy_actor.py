"""策略头接进束搜索（search/policy_actor.py）：门控、留存排序（保送席 / 混合分 / 同父上限）、按幕预算、策略状态与强制选择。
用假打分函数，不加载真模型、不起外壳。"""
import copy
import math
import unittest
from types import SimpleNamespace

from laplace.search import policy_actor as PA
from laplace.search.beam import BeamConfig, layer_plan
from laplace.search.expand import RoomCfg

CAT_DATA = {"cards": [{"id": c, "type": "Attack", "rarity": r, "cost": "1", "keywords": "", "vars": {}}
                      for c, r in (("A", "Rare"), ("B", "Common"), ("C", "Uncommon"), ("STRIKE", "Basic"))],
            "relics": [], "potions": []}


class GateTest(unittest.TestCase):
    def test_top_always_and_threshold(self):
        p = [0.1, 0.6, 0.25, 0.05]
        self.assertEqual(PA.gate_candidates(p, 0.20, 2), [1, 2])
        self.assertEqual(PA.gate_candidates(p, 0.30, 2), [1])
        self.assertEqual(PA.gate_candidates(p, 0.05, 3), [1, 2, 0])
        self.assertEqual(PA.gate_candidates(p, 0.05, 1), [1])
        # 最大概率低于门槛也入选（它是缺省动作）
        self.assertEqual(PA.gate_candidates([0.15, 0.15, 0.7 - 0.0], 0.9, 2), [2])

    def test_ties_ratio_allowed(self):
        self.assertEqual(PA.gate_candidates([0.4, 0.4, 0.2], 0.1, 2), [0, 1])
        self.assertEqual(PA.gate_candidates([0.5, 0.3, 0.2], 0.1, 3, ratio=0.5), [0, 1])
        # 允许集合：最大概率的动作被去掉（事件自杀项）时，允许集合里最高的入选
        self.assertEqual(PA.gate_candidates([0.7, 0.2, 0.1], 0.15, 2, allowed={1, 2}), [1])
        self.assertEqual(PA.gate_candidates([0.7, 0.2, 0.1], 0.05, 2, allowed={1, 2}), [1, 2])
        self.assertEqual(PA.gate_candidates([0.7, 0.3], 0.1, 2, allowed=set()), [])

    def test_gate_for_act(self):
        self.assertEqual(PA.gate_for_act(1, 0.2, 0.3), 0.2)
        self.assertEqual(PA.gate_for_act(3, 0.2, 0.3), 0.3)
        self.assertEqual(PA.gate_for_act(4, 0.2, None), 0.2)


def node(bid, order, cum, n_pol, value, total, parent):
    return SimpleNamespace(branch_id=bid, order=order, cum_logp=cum, n_pol=n_pol, value=value, scores={"total": total},
                           parent_id=parent, niche=None, prune_reason=None, rank_info=None)


class RankTest(unittest.TestCase):
    def test_zscores(self):
        z = PA.zscores([1.0, 2.0, 3.0])
        self.assertAlmostEqual(sum(z), 0.0)
        self.assertAlmostEqual(z[2], -z[0])
        self.assertEqual(PA.zscores([2.0, 2.0]), [0.0, 0.0])
        self.assertEqual(PA.zscores([None, 1.0]), [0.0, 0.0])
        z = PA.zscores([None, 1.0, 3.0])
        self.assertEqual(z[0], 0.0)

    def test_escort_kept_even_if_worst_mix(self):
        ns = [node("a", 0, -1.0, 2, 0.0, 0.0, "p1"),     # 累计 log p 最高，但价值、总分最低
              node("b", 1, -5.0, 4, 1.0, 10.0, "p2"),
              node("c", 2, -6.0, 4, 0.9, 9.0, "p3"),
              node("d", 3, -7.0, 4, 0.8, 8.0, "p4")]
        keep, cut, info = PA.select_by_policy(ns, 2, 0.5, 0.25, 2)
        self.assertEqual([n.branch_id for n in keep], ["a", "b"])
        self.assertEqual([n.niche for n in keep], ["escort", "mix"])
        self.assertEqual([n.branch_id for n in cut], ["c", "d"])
        self.assertTrue(all(n.prune_reason == "beam_cut" for n in cut))
        self.assertFalse(info["escort_is_mix_top"])
        self.assertEqual(info["mix_top"], "b")

    def test_escort_equals_top(self):
        ns = [node("a", 0, -1.0, 2, 1.0, 10.0, "p"), node("b", 1, -3.0, 2, 0.0, 0.0, "q")]
        keep, cut, info = PA.select_by_policy(ns, 4, 0.5, 0.25, 2)
        self.assertEqual(len(keep), 2)
        self.assertTrue(info["escort_is_mix_top"])

    def test_parent_cap_counts_escort_and_no_relax(self):
        ns = [node("a", 0, -0.5, 1, 0.0, 0.0, "P"),
              node("b", 1, -9.0, 3, 1.0, 10.0, "P"),
              node("c", 2, -9.0, 3, 0.9, 9.0, "P"),
              node("d", 3, -9.0, 3, 0.1, 1.0, "Q")]
        keep, cut, info = PA.select_by_policy(ns, 4, 0.5, 0.25, 2)
        self.assertEqual([n.branch_id for n in keep], ["a", "b", "d"])     # c 被同父上限挡住，名额不放宽
        self.assertEqual(info["parent_capped"], 1)

    def test_root_children_exempt_and_tie_by_order(self):
        ns = [node(x, i, -1.0, 1, 0.0, 0.0, None) for i, x in enumerate("abc")]
        keep, _, info = PA.select_by_policy(ns, 3, 0.5, 0.25, 1)
        self.assertEqual([n.branch_id for n in keep], ["a", "b", "c"])
        self.assertEqual(info["escort"], "a")

    def test_mix_formula(self):
        ns = [node("a", 0, -2.0, 2, 1.0, 0.0, "p"), node("b", 1, -4.0, 2, 0.0, 1.0, "q")]
        PA.select_by_policy(ns, 2, 0.5, 0.25, 2)
        # z 各为 ±1：a = 0.5·1 + 0.5·(−1) + 0.25·1 = 0.25；b = −0.25
        self.assertAlmostEqual(ns[0].rank_info["mix"], 0.25)
        self.assertAlmostEqual(ns[1].rank_info["mix"], -0.25)
        self.assertEqual(ns[0].rank_info["avg_logp"], -1.0)

    def test_empty(self):
        self.assertEqual(PA.select_by_policy([], 4)[:2], ([], []))


class BudgetTest(unittest.TestCase):
    def test_act1_act2_one_step(self):
        self.assertEqual(PA.budget_stage_by_act(76, 220, 1, 0), 0)
        self.assertEqual(PA.budget_stage_by_act(77, 220, 1, 0), 1)
        self.assertEqual(PA.budget_stage_by_act(150, 220, 1, 0), 1)      # 只收紧一档
        self.assertEqual(PA.budget_stage_by_act(220, 220, 1, 0), 3)      # 总预算吃光
        self.assertEqual(PA.budget_stage_by_act(100, 220, 2, 77), 0)     # 换幕后恢复（调用方传 prev=0）
        self.assertEqual(PA.budget_stage_by_act(154, 220, 2, 77), 1)
        self.assertEqual(PA.budget_stage_by_act(100, 220, 2, 77, prev=1), 1)   # 本幕内只升不降

    def test_act3_allotment(self):
        # 进第三幕时用了 120：本幕预算 100；≥70 → 1、≥85 → 2、≥100 → 3
        self.assertEqual(PA.budget_stage_by_act(189, 220, 3, 120), 0)
        self.assertEqual(PA.budget_stage_by_act(190, 220, 3, 120), 1)
        self.assertEqual(PA.budget_stage_by_act(205, 220, 3, 120), 2)
        self.assertEqual(PA.budget_stage_by_act(220, 220, 3, 120), 3)
        # 前两幕超支（进第三幕时已用 200）：本幕仍有 0.30 × 220 = 66
        self.assertEqual(PA.budget_stage_by_act(245, 220, 3, 200), 0)
        self.assertEqual(PA.budget_stage_by_act(247, 220, 3, 200), 1)
        self.assertEqual(PA.budget_stage_by_act(266, 220, 3, 200), 3)

    def test_preboss_floor(self):
        self.assertEqual(PA.preboss_floor(1, 4, 3, 2), 2)
        self.assertEqual(PA.preboss_floor(1, 4, 3, 5), 1)
        self.assertEqual(PA.preboss_floor(1, 4, 2, 1), 1)
        self.assertEqual(PA.preboss_floor(1, 1, 3, 1), 1)
        self.assertEqual(PA.preboss_floor(4, 4, 3, 1), 4)
        self.assertEqual(PA.preboss_floor(1, 4, 3, None), 1)
        self.assertEqual(layer_plan(4, 3)[0], 1)


class ConfigTest(unittest.TestCase):
    def test_defaults_unchanged(self):
        self.assertEqual(BeamConfig().knobs(), {})
        self.assertEqual(set(RoomCfg().to_dict()), set(RoomCfg(policy_gate=0.2).to_dict()))
        self.assertNotIn("policy_actor", RoomCfg().to_dict())

    def test_knobs_and_validation(self):
        k = BeamConfig(policy_actor="x", policy_gate=0.2, policy_rank=True, budget_by_act=True).knobs()
        self.assertEqual(k, {"policy_actor": "x", "policy_gate": 0.2, "policy_rank": True, "budget_by_act": True})
        self.assertEqual(BeamConfig(policy_actor="x", policy_kmax=3, value_mix=0.7).knobs(), {"policy_actor": "x"})
        with self.assertRaises(ValueError):
            BeamConfig(policy_gate=0.2)
        with self.assertRaises(ValueError):
            BeamConfig(policy_rank=True)


# ---------------------------------------------------------------- 策略状态与强制选择（假模型）

class FakeModel:
    """按规范化键里出现的子串给分（越靠前越大），并给一个固定价值。"""

    def __init__(self, prefs, value=0.5):
        self.prefs = prefs
        self.value = value
        self.calls = 0

    def probs_value(self, obs, screen, keys, fields, tel=None):
        self.calls += 1
        w = []
        for k in keys:
            sc = 1.0
            for j, p in enumerate(self.prefs):
                if p in k:
                    sc = 100.0 - j
                    break
            w.append(sc)
        z = sum(w)
        return [x / z for x in w], self.value


def card(cid):
    return {"id": cid, "upgrades": 0, "type": "Attack", "rarity": None, "enchantment": None}


def reward_resp():
    cards = [card("A"), card("B"), card("C")]
    legal = [{"kind": "card_reward_pick", "index": i, "card": c["id"], "upgrades": 0, "key": f"card_reward:pick:{i}:{c['id']}"}
             for i, c in enumerate(cards)] + [{"kind": "card_reward_alt", "option": "Skip", "key": "card_reward:alt:Skip"}]
    return {"screen": "card_reward", "legal_actions": legal,
            "observation": {"step": 7, "run": {"act": 1, "floor": 3}, "player": {"hp": 50, "maxHp": 70, "deck": []},
                            "screen": {"cards": cards}}}


class ActorTest(unittest.TestCase):
    def mk(self, prefs=("B", "Skip", "A")):
        return PA.new_actor(FakeModel(prefs), CAT_DATA, "S1")

    def test_argmax_and_forced(self):
        pol = self.mk()
        key, info = PA.act(pol, reward_resp())
        self.assertEqual(key, "card_reward:pick:1:B")
        self.assertEqual(info["screen"], "card_reward")
        self.assertLess(info["logp"], 0)
        pol2 = self.mk()
        key2, info2 = PA.act(pol2, reward_resp(), want="card_reward:pick:0:A")
        self.assertEqual(key2, "card_reward:pick:0:A")
        self.assertLess(info2["logp"], info["logp"])
        self.assertIsNone(pol2.scorer.decide)

    def test_forced_skip_syncs_base(self):
        pol = self.mk()
        pol.base._pending_card_reward = ("sig",)
        key, _ = PA.act(pol, reward_resp(), want="card_reward:alt:Skip")
        self.assertEqual(key, "card_reward:alt:Skip")
        self.assertIn(("sig",), pol.base.card_skipped)

    def test_probe_is_readonly_and_clone_independent(self):
        pol = self.mk()
        pr = PA.probe(pol, reward_resp())
        self.assertEqual(len(pr[0]), 4)
        self.assertEqual(pr[4], 0.5)
        self.assertEqual(sum(pol.seen.values()), 0)
        pol.tel.append({"act": 1, "room": "Monster", "loss": 0.1, "won": True, "potions": 0, "step": 1, "floor": 1})
        c = PA.clone_actor(pol)
        self.assertIs(c.scorer.inner, pol.scorer.inner)
        self.assertIs(c.base.cat, pol.base.cat)
        c.tel.append({"act": 1, "room": "Elite", "loss": 0.3, "won": True, "potions": 1, "step": 2, "floor": 2})
        PA.act(c, reward_resp())
        self.assertEqual(len(pol.tel), 1)
        self.assertEqual(sum(pol.seen.values()), 0)
        self.assertEqual(sum(c.seen.values()), 1)
        self.assertFalse(PA.can_force(reward_resp(), "@shop:buy"))
        self.assertTrue(PA.can_force(reward_resp(), "card_reward:alt:Skip"))

    def test_forced_card_goes_to_base(self):
        pol = self.mk()
        pol.base.forced_card = True
        self.assertIsNone(PA.probe(pol, reward_resp()))

    def test_gated_card_reward(self):
        pol = self.mk(("B", "Skip"))
        br = SimpleNamespace(actor=pol, pol=pol.base, shop_seen=False, event_seen=False)
        cfg = SimpleNamespace(card_reward_fork=True, policy_gate=0.2, policy_gate_act3=0.3, policy_gate_ratio=None, policy_kmax=2,
                              event_cap=2)
        c = PA.gated_fork_candidates(reward_resp(), br, cfg, peek=None)
        self.assertEqual([x[1] for x in c], ["card_reward:pick:1:B", "card_reward:alt:Skip"])
        cfg.policy_gate = 0.6
        self.assertEqual(len(PA.gated_fork_candidates(reward_resp(), br, cfg, peek=None)), 1)
        cfg.card_reward_fork = False
        self.assertEqual(PA.gated_fork_candidates(reward_resp(), br, cfg, peek=None), [])
        self.assertIsNone(PA.gated_fork_candidates({"screen": "rewards"}, br, cfg, peek=None))

    def test_gated_event_drops_banned(self):
        pol = self.mk(("DIE", "SAFE"))
        legal = [{"kind": "event", "event": "E", "option": i, "textKey": t, "key": f"event:{i}:{t}"}
                 for i, t in enumerate(("E.DIE", "E.SAFE", "E.OTHER"))]
        resp = {"screen": "event", "legal_actions": legal,
                "observation": {"step": 3, "run": {"act": 1, "floor": 2}, "player": {"hp": 5, "maxHp": 70}, "screen": {"event": "E"}}}
        alive = {"after": {"hp": 5}, "screen": "event"}
        dead = {"after": {"hp": 0}, "screen": "game_over"}

        def peek(q):
            return {"results": [{"options": [dict(dead, action=legal[0]["key"]), dict(alive, action=legal[1]["key"]),
                                             dict(alive, action=legal[2]["key"])]}]}
        br = SimpleNamespace(actor=pol, pol=pol.base, shop_seen=False, event_seen=False)
        cfg = SimpleNamespace(card_reward_fork=True, policy_gate=0.001, policy_gate_act3=0.3, policy_gate_ratio=None, policy_kmax=2,
                              event_cap=2)
        c = PA.gated_fork_candidates(resp, br, cfg, peek)
        self.assertEqual([x[1] for x in c], [legal[1]["key"], legal[2]["key"]])
        self.assertTrue(br.event_seen)
        self.assertEqual(PA.gated_fork_candidates(resp, br, cfg, peek), [])     # 第二页起不再分叉



# ---------------------------------------------------------------- 策略输入 v4：束搜索取外壳预看（假模型、假外壳）

class FakePeekModel(FakeModel):
    """策略输入 v4 的假模型：wants_peek；有预看时偏好倒过来（打分看得出预看有没有传到）。记下每次打分收到的预看。"""
    wants_peek = True

    def __init__(self, prefs, value=0.5):
        super().__init__(prefs, value)
        self.peeks = []

    def probs_value(self, obs, screen, keys, fields, tel=None, peek=None):
        self.peeks.append(peek)
        prefs = self.prefs
        if peek is not None:
            self.prefs = tuple(reversed(prefs))
        try:
            return super().probs_value(obs, screen, keys, fields, tel=tel)
        finally:
            self.prefs = prefs

    def __call__(self, obs, screen, keys, fields, tel=None, peek=None):
        return self.probs_value(obs, screen, keys, fields, tel=tel, peek=peek)[0]


def _oc(dgold=0):
    return {"dhp": 0, "dmhp": 0, "dgold": dgold, "mhp": 70, "hp": 50, "cardsAdded": [], "cardsRemoved": [], "relicsAdded": [],
            "relicsRemoved": [], "potionsAdded": [], "potionsRemoved": []}


class PeekShell:
    """只接 peek：按查询类别给合成的外壳返回，记下每次查询。"""

    def __init__(self):
        self.queries = []

    def call(self, cmd, **kw):
        assert cmd == "peek", cmd
        q = kw["queries"]
        self.queries.append(q)
        k = q[0]["kind"]
        if k == "nodes":
            res = {"kind": "nodes", "nodes": [{"coord": "0,0", "roomType": "Shop"}, {"coord": "2,0", "roomType": "Elite"}]}
        elif k == "event_options":
            res = {"kind": "event_options", "options": [{"action": "event:1:E.SAFE", "screen": "event", "outcome": _oc(50)}]}
        elif k == "rest_options":
            res = {"kind": "rest_options", "options": [{"action": "rest:SMITH", "screen": "card_select", "outcome": _oc()}]}
        else:
            res = {"kind": "select_outcomes", "context": "X", "multi": False,
                   "cands": [{"action": "card_select:pick:0:A", "screen": "event", "outcome": _oc()}]}
        return {"results": [res]}


def peek_resps():
    """[(界面名, resp, rollout 会不会取预看)]。"""
    base = {"step": 9, "run": {"act": 1, "floor": 4}, "player": {"hp": 50, "maxHp": 70, "deck": [], "relics": []}}
    ev = [{"kind": "event", "event": "E", "option": i, "textKey": t, "key": f"event:{i}:{t}"} for i, t in enumerate(("E.DIE", "E.SAFE"))]
    mp = [{"kind": "map", "col": c, "row": 0, "pointType": "Unknown", "key": f"map:{c},0"} for c in (0, 2)]
    rs = [{"kind": "rest", "optionId": o, "key": f"rest:{o}"} for o in ("HEAL", "SMITH")]
    sel = [{"kind": "card_select_pick", "index": i, "card": c, "key": f"card_select:pick:{i}:{c}"} for i, c in enumerate("ABC")]
    shop = [{"kind": "shop_buy", "entry": 0, "key": "shop:buy:0"}, {"kind": "shop_leave", "key": "shop:leave"}]

    def r(screen, legal, scr):
        return {"screen": screen, "legal_actions": legal, "observation": dict(base, screen=scr)}
    return [("event", r("event", ev, {"kind": "event", "event": "E"}), True),
            ("map", r("map", mp, {"kind": "map"}), True),
            ("rest_site", r("rest_site", rs, {"kind": "rest_site"}), True),
            ("card_select", r("card_select", sel, {"kind": "card_select", "options": [card(c) for c in "ABC"]}), True),
            ("card_select_in_combat", r("card_select", sel, {"kind": "card_select", "inCombat": True,
                                                             "options": [card(c) for c in "ABC"]}), False),
            ("card_reward", reward_resp(), False),
            ("shop", r("shop", shop, {"kind": "shop"}), False)]


class PeekTest(unittest.TestCase):
    def test_screen_set_matches_rollout(self):
        from laplace.rl.rollout import PEEK_SCREENS
        sh = PeekShell()
        got = {name for name, resp, _ in peek_resps() if PA.attach_peek(sh, resp, FakePeekModel(("A",))) is not None}
        self.assertEqual(got, {name for name, _, want in peek_resps() if want})
        self.assertEqual({n for n in got if n != "card_select_in_combat"}, set(PEEK_SCREENS))
        self.assertEqual([q[0]["kind"] for q in sh.queries], ["event_options", "nodes", "rest_options", "select_outcomes"])
        self.assertTrue(sh.queries[1][0]["combat_rewards"])

    def test_v4_peeks_v2_does_not(self):
        sh = PeekShell()
        st = {}
        for name, resp, want in peek_resps():
            self.assertIsNone(PA.attach_peek(sh, resp, FakeModel(("A",)), st), name)
            self.assertNotIn("peek", resp)
        self.assertEqual((sh.queries, st), ([], {}))
        for name, resp, want in peek_resps():
            pk = PA.attach_peek(sh, resp, FakePeekModel(("A",)), st)
            self.assertEqual(pk is not None, want, name)
            self.assertEqual("peek" in resp, want, name)
        self.assertEqual(st["n"], 4)
        acc = PA.merge_peek_stats(PA.merge_peek_stats({}, st), st)
        self.assertEqual((acc["n"], acc["err"], acc["by_screen"]["map"]), (8, 0, 2))

    def test_single_option_not_peeked(self):
        sh = PeekShell()
        resp = peek_resps()[1][1]
        resp["legal_actions"] = resp["legal_actions"][:1]
        self.assertIsNone(PA.attach_peek(sh, resp, FakePeekModel(("A",))))
        self.assertEqual(sh.queries, [])

    def test_beam_scores_match_rollout(self):
        """同一局面：rollout 的做法（fetch_peek 放进 resp["peek"]，NeuralPolicy 直接用打分函数）与束搜索（attach_peek，
        ActorScorer 包一层；probe / act）给出相同的概率、动作与 log p；预看确实改变了打分。"""
        from laplace.models.peek_features import fetch_peek
        from laplace.policies.neural import NeuralPolicy
        from laplace.rl.rollout import PEEK_SCREENS
        prefs = ("E.DIE", "E.SAFE", "map:0", "map:2", "HEAL", "SMITH", ":A+0", ":C+0")
        for name, resp, want in peek_resps():
            if not want:
                continue
            m = FakePeekModel(prefs)
            r1 = copy.deepcopy(resp)
            if r1["screen"] in PEEK_SCREENS:
                r1["peek"] = fetch_peek(PeekShell(), r1)
            ref = NeuralPolicy("Neural:x@tau=0", CAT_DATA, seed="S1", scorer=m)
            k1 = ref.act(r1)
            p1 = ref.step_extra()["pol"]["probs"]
            r2 = copy.deepcopy(resp)
            pol = PA.new_actor(m, CAT_DATA, "S1")
            PA.attach_peek(PeekShell(), r2, m)
            self.assertEqual(r2["peek"], r1["peek"], name)
            self.assertEqual(PA.probe(pol, r2)[3], p1, name)
            k2, info = PA.act(pol, r2)
            self.assertEqual(k2, k1, name)
            self.assertAlmostEqual(info["logp"], math.log(max(p1)), places=12)
            nopk = PA.probe(PA.new_actor(m, CAT_DATA, "S1"), copy.deepcopy(resp))[3]
            self.assertNotEqual(nopk, p1, name)
            self.assertTrue(all(pk is not None for pk in m.peeks[:3]), name)

if __name__ == "__main__":
    unittest.main()
