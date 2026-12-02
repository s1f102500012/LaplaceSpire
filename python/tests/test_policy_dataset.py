"""策略头样本抽取：过滤规则、动作规范化、签名与分歧点、去重权重、回报公式、扰动步重算。"""
import json
import os
import tempfile
import unittest

from laplace.data import policy_dataset as P
from laplace.policies.heuristic import u01


def card(cid, up=0, ench=None):
    return {"id": cid, "upgrades": up, "enchantment": ench}


def obs(screen, deck=("STRIKE",), gold=99, hp=50, mhp=75, pots=(None,), floor=3, act=1, extra=None):
    o = {"step": 5, "run": {"act": act, "floor": floor}, "player": {"hp": hp, "maxHp": mhp, "gold": gold,
         "deck": [card(d) for d in deck], "relics": [{"id": "R"}], "potionSlots": list(pots)},
         "map": {"current": "1,2"}, "screen": dict({"kind": screen}, **(extra or {}))}
    return o


def step_line(i, screen, o, legal, action):
    return json.dumps({"kind": "step", "run_id": "X", "step": i, "screen": screen, "act": 1, "floor": 3,
                       "observation": o, "legal_actions": legal, "action": action}, separators=(",", ":"))


class RewardTest(unittest.TestCase):
    def test_formula(self):
        self.assertAlmostEqual(P.final_return(True, 49, 30, 60, None), 1.025)
        self.assertAlmostEqual(P.final_return(False, 49, 0, 60, 0.4), 0.5 - 0.04)
        self.assertAlmostEqual(P.final_return(False, 24.5, 0, 60, None), 0.25)
        self.assertAlmostEqual(P.final_return(False, 49, 0, 60, 3.0), 0.4)        # 残血比例夹到 [0, 1]
        self.assertGreater(P.final_return(True, 49, 0, 60, None), P.final_return(False, 49, 0, 60, 0.0))


class CanonTest(unittest.TestCase):
    def test_card_reward_key_ignores_index(self):
        s1 = {"cards": [card("A"), card("B", 1)]}
        s2 = {"cards": [card("B", 1), card("A")]}
        a1 = {"kind": "card_reward_pick", "index": 1, "card": "B", "key": "card_reward:pick:1:B"}
        a2 = {"kind": "card_reward_pick", "index": 0, "card": "B", "key": "card_reward:pick:0:B"}
        self.assertEqual(P.canon_action(a1, s1)[0], P.canon_action(a2, s2)[0])
        self.assertEqual(P.canon_action(a1, s1)[0], "card_reward:pick:B+1")

    def test_duplicates_merge_and_fields(self):
        scr = {"options": [card("STRIKE"), card("STRIKE"), card("ZAP", 0, {"id": "SHARP", "amount": 2})],
               "context": {"kind": "FromDeckForRemoval"}, "inCombat": False}
        legal = [{"kind": "card_select_pick", "index": i, "card": c["id"], "key": f"card_select:pick:{i}:{c['id']}"}
                 for i, c in enumerate(scr["options"])]
        keys, fields, raw2i = P.canon_legal(legal, scr)
        self.assertEqual(keys, ["card_select:pick:FromDeckForRemoval:STRIKE+0", "card_select:pick:FromDeckForRemoval:ZAP+0#SHARPx2"])
        self.assertEqual(raw2i["card_select:pick:1:STRIKE"], 0)
        self.assertEqual(fields[1]["context"], "FromDeckForRemoval")

    def test_other_kinds(self):
        self.assertEqual(P.canon_action({"kind": "map", "col": 2, "row": 5, "pointType": "Elite"}, {})[0], "map:2,5:Elite")
        self.assertEqual(P.canon_action({"kind": "rest", "option": 1, "optionId": "SMITH"}, {})[0], "rest:SMITH")
        self.assertEqual(P.canon_action({"kind": "fake_merchant_leave"}, {})[0], P.canon_action({"kind": "shop_leave"}, {})[0])
        self.assertEqual(P.canon_action({"kind": "event", "event": "NEOW", "option": 2, "textKey": "T"}, {})[0], "event:NEOW:T")
        k1 = P.canon_action({"kind": "shop_buy", "entry": 3, "entryKind": "relic", "item": "GIRYA", "cost": 150}, {})[0]
        k2 = P.canon_action({"kind": "shop_buy", "entry": 7, "entryKind": "relic", "item": "GIRYA", "cost": 150}, {})[0]
        self.assertEqual(k1, k2)


class ExtractTest(unittest.TestCase):
    def _write(self, lines, end):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "m.macro.jsonl")
        with open(p, "w") as f:
            f.write('{"kind":"start","run_id":"X","seed":"S1"}\n')
            for l in lines:
                f.write(l + "\n")
            f.write(json.dumps(end) + "\n")
        return {"kind": "beam", "source": "beam:t", "policy": "macro-beam-v0", "macro": p, "combat": None, "root": d}

    def test_filters(self):
        mapl = [{"kind": "map", "col": 0, "row": 1, "pointType": "Monster", "key": "map:0,1"},
                {"kind": "map", "col": 1, "row": 1, "pointType": "Elite", "key": "map:1,1"}]
        lines = [
            step_line(0, "map", obs("map"), mapl, "map:1,1"),
            step_line(1, "map", obs("map"), mapl[:1], "map:0,1"),                          # 只有一个合法动作：丢
            step_line(2, "rewards", obs("rewards"), [{"kind": "reward_take", "key": "a"}, {"kind": "reward_proceed", "key": "b"}], "a"),
            step_line(3, "card_select", obs("card_select", extra={"inCombat": True, "options": [card("A"), card("B")]}),
                      [{"kind": "card_select_pick", "index": 0, "key": "x"}, {"kind": "card_select_pick", "index": 1, "key": "y"}], "x"),
            step_line(4, "card_select", obs("card_select", extra={"inCombat": False, "options": [card("A"), card("B")]}),
                      [{"kind": "card_select_pick", "index": 0, "key": "x"}, {"kind": "card_select_pick", "index": 1, "key": "y"}], "y"),
        ]
        run = self._write(lines, {"kind": "end", "run_id": "X", "won": True, "final_hp": 40, "final_max_hp": 80,
                                  "end": {"floor": 49}})
        t, ss, c = P.extract_run(run)
        self.assertEqual([s["screen"] for s in ss], ["map", "card_select"])
        self.assertEqual(ss[0]["legal"][ss[0]["chosen"]], "map:1,1:Elite")
        self.assertEqual(c["drop_single:map"], 1)
        self.assertEqual(c["drop_screen:rewards"], 1)
        self.assertEqual(c["drop_in_combat:card_select"], 1)
        self.assertAlmostEqual(t["R"], 1.025)
        self.assertEqual(ss[0]["perturbed"], False)


class DivergenceTest(unittest.TestCase):
    def _s(self, traj, seed, R, won, chosen, gold=99, legal=("a", "b")):
        o = obs("map", gold=gold)
        return {"seed": seed, "traj": traj, "R": R, "won": won, "step": 3, "act": 1, "floor": 3, "screen_class": "map",
                "legal": list(legal), "chosen": chosen,
                "sig": {lvl: P.sig_hash(P.state_sig(o, "map", **kw)) for lvl, kw in P.SIG_LEVELS.items()}}

    def test_signature_levels(self):
        a, b = obs("map", gold=99), obs("map", gold=80)
        self.assertNotEqual(P.state_sig(a, "map"), P.state_sig(b, "map"))
        self.assertEqual(P.state_sig(a, "map", gold_bucket=25), P.state_sig(b, "map", gold_bucket=25))
        c = obs("map", pots=("FIRE",))
        self.assertNotEqual(P.state_sig(a, "map"), P.state_sig(c, "map"))
        self.assertEqual(P.state_sig(a, "map", ignore_potions=True), P.state_sig(c, "map", ignore_potions=True))
        self.assertEqual(P.state_sig(obs("shop"), "shop"), P.state_sig(obs("fake_merchant"), "fake_merchant"))
        u = obs("map", deck=("STRIKE",))
        u["player"]["deck"][0]["upgrades"] = 1
        self.assertNotEqual(P.state_sig(a, "map"), P.state_sig(u, "map"))

    def test_divergence_and_pairs(self):
        ss = [self._s("t1", "S", 1.02, True, 0), self._s("t2", "S", 0.40, False, 1), self._s("t3", "S", 0.45, False, 0),
              self._s("u1", "T", 0.3, False, 0), self._s("u2", "T", 0.3, False, 0),           # 同动作：不是分歧点
              self._s("v1", "V", 0.3, False, 0, legal=("a", "b")), self._s("v2", "V", 0.3, False, 1, legal=("a", "c"))]
        divs, pairs = P.find_divergences(ss)
        self.assertEqual(len(divs), 1)
        self.assertTrue(divs[0]["has_win_and_loss"])
        self.assertEqual(sorted((p["pos"]["traj"], p["neg"]["traj"]) for p in pairs), [("t1", "t2"), ("t3", "t2")])
        self.assertEqual(sum(p["win_vs_loss"] for p in pairs), 1)
        # 金币不同：精确档不是同一状态，放宽档是
        g = [self._s("w1", "W", 1.0, True, 0, gold=99), self._s("w2", "W", 0.3, False, 1, gold=80)]
        self.assertEqual(len(P.find_divergences(g, "exact")[0]), 0)
        self.assertEqual(len(P.find_divergences(g, "gold")[0]), 1)

    def test_dedup_weights(self):
        ss = [self._s(f"t{i}", "S", 1.0, True, 0) for i in range(3)] + [self._s("t9", "S", 0.3, False, 1)]
        self.assertEqual(P.dedup_weights(ss), 2)
        self.assertEqual([s["dedup_weight"] for s in ss], [1 / 3] * 3 + [1.0])


class PerturbTest(unittest.TestCase):
    def test_map_gate_recomputed(self):
        legal = [{"kind": "map", "col": c, "row": 1, "pointType": "Monster", "key": f"map:{c},1"} for c in range(3)]
        hits = 0
        for step in range(200):
            gate = u01("SEED", step, "map") < 0.25
            i = min(int(u01("SEED", step, "map:pick") * 3), 2)
            f = P.perturbed_flag("greedy", "EpsilonExplore", "SEED", step, "map", legal, {}, legal[i]["key"])
            self.assertEqual(f, True if gate else False)
            hits += gate
            if gate:
                other = legal[(i + 1) % 3]["key"]
                self.assertIsNone(P.perturbed_flag("greedy", "EpsilonExplore", "SEED", step, "map", legal, {}, other))
        self.assertGreater(hits, 20)
        self.assertFalse(P.perturbed_flag("greedy", "Balanced", "SEED", 1, "map", legal, {}, "map:0,1"))
        self.assertFalse(P.perturbed_flag("beam", "macro-beam-v0", "SEED", 1, "map", legal, {}, "map:0,1"))
        self.assertFalse(P.perturbed_flag("greedy", "GreedyElite@0.15", "SEED", 1, "shop", legal, {}, "map:0,1"))
        self.assertEqual(P.eps_of("GreedyElite@0.15"), 0.15)


if __name__ == "__main__":
    unittest.main()


class UndoTest(unittest.TestCase):
    def test_cancel_removed_both_ends(self):
        scr = {"options": [card("STRIKE"), card("ZAP")], "inCombat": False,
               "context": {"kind": "FromDeckForUpgrade", "cancelable": True}}
        legal = [{"kind": "card_select_pick", "index": 0, "card": "STRIKE", "key": "card_select:pick:0:STRIKE"},
                 {"kind": "card_select_pick", "index": 1, "card": "ZAP", "key": "card_select:pick:1:ZAP"},
                 {"kind": "card_select_none", "key": "card_select:cancel"}]
        (keys, _, raw2i), _ = P.decision_view("card_select", scr, legal)
        self.assertEqual(len(keys), 2)
        self.assertNotIn("card_select:cancel", raw2i)
        # 只剩一张可选：不是策略步
        self.assertEqual(P.decision_view("card_select", scr, legal[:1] + legal[2:]), (None, "drop_single"))
        # 不可取消界面里的「不选」照旧保留
        scr2 = {"options": [card("A"), card("B")], "inCombat": False, "context": {"kind": "FromChooseACardScreen", "cancelable": False}}
        legal2 = [{"kind": "card_select_pick", "index": i, "card": c, "key": f"card_select:pick:{i}:{c}"} for i, c in enumerate("AB")]
        legal2.append({"kind": "card_select_none", "key": "card_select:none"})
        self.assertIn("card_select:none", P.decision_view("card_select", scr2, legal2)[0][0])
