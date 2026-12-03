"""--policy-prior（策略头当束搜索先验）：用假打分函数测排序接线，不加载真模型。"""
import unittest
from types import SimpleNamespace

from laplace.search import policy_prior as PP
from laplace.search import scoring as S
from laplace.search.beam import BeamConfig
from laplace.search.expand import RoomCfg, fork_candidates

CAT_DATA = {"cards": [{"id": c, "type": "Attack", "rarity": r, "cost": "1", "keywords": "", "vars": {}}
                      for c, r in (("A", "Rare"), ("B", "Common"), ("C", "Uncommon"), ("STRIKE", "Basic"))],
            "relics": [], "potions": []}
CAT = S.Cat(CAT_DATA)


class FakeScorer:
    """按规范化键里出现的子串给分（越靠前越大），softmax 前直接归一化。"""
    wants_tel = True

    def __init__(self, prefs):
        self.prefs = prefs
        self.seen_tel = []

    def __call__(self, obs, screen, keys, fields, tel=None):
        self.seen_tel.append(tel)
        w = []
        for k in keys:
            sc = 1.0
            for j, p in enumerate(self.prefs):
                if p in k:
                    sc = 100.0 - j
                    break
            w.append(sc)
        z = sum(w)
        return [x / z for x in w]


def install(path, prefs):
    sc = FakeScorer(prefs)
    PP._REG.pop(path, None)
    PP.get_prior(path, CAT_DATA, loader=lambda p, catalog=None: sc)
    return sc


def br():
    return SimpleNamespace(pol=SimpleNamespace(forced_card=None, cat=None), tel_records=[{"act": 1, "room": "Monster", "loss": 0.1,
                                                                                            "won": True, "potions": 0, "step": 1, "floor": 1}],
                           shop_seen=False, event_seen=False)


def card(cid):
    return {"id": cid, "upgrades": 0, "type": "Attack", "rarity": None, "enchantment": None}


def reward_resp():
    cards = [card("A"), card("B"), card("C")]
    legal = [{"kind": "card_reward_pick", "index": i, "card": c["id"], "upgrades": 0, "key": f"card_reward:pick:{i}:{c['id']}"}
             for i, c in enumerate(cards)] + [{"kind": "card_reward_alt", "option": "Skip", "key": "card_reward:alt:Skip"}]
    return {"screen": "card_reward", "legal_actions": legal,
            "observation": {"run": {"act": 1, "floor": 3}, "player": {"hp": 50, "maxHp": 70, "deck": []}, "screen": {"cards": cards}}}


class PolicyPriorTest(unittest.TestCase):
    def test_off_unchanged(self):
        self.assertIsNone(RoomCfg().policy_prior)
        a = fork_candidates(reward_resp(), br(), RoomCfg(), CAT, None)
        self.assertEqual([c[1] for c in a], ["card_reward:pick:0:A", "card_reward:pick:2:C", "card_reward:alt:Skip"])
        self.assertEqual(BeamConfig().knobs(), {})
        self.assertEqual(BeamConfig(policy_topk=3).knobs(), {})                          # 没开：topk 不算
        self.assertEqual(BeamConfig(policy_prior="p", policy_topk=3).knobs(), {"policy_prior": "p", "policy_topk": 3})

    def test_card_reward_topk_with_skip(self):
        sc = install("fake-cr", ["alt:Skip", "pick:B"])
        cfg = RoomCfg(policy_prior="fake-cr", policy_topk=2)
        out = fork_candidates(reward_resp(), br(), cfg, CAT, None)
        self.assertEqual([(c[0], c[1]) for c in out], [("skip", "card_reward:alt:Skip"), ("pick", "card_reward:pick:1:B")])
        self.assertIsNotNone(sc.seen_tel[-1])                                             # 遥测传进去了（8 维）
        self.assertEqual(len(sc.seen_tel[-1]), 8)
        self.assertEqual(PP._REG["fake-cr"].stats()["changed"], {"card_reward": 1})

    def test_rest_and_event_order(self):
        install("fake-rest", ["SMITH"])
        cat = S.Cat({"cards": [{"id": "STRIKE", "type": "Attack", "rarity": "Basic", "maxUpgrades": 1}]})
        legal = [{"kind": "rest", "optionId": o, "key": f"rest:{o}"} for o in ("HEAL", "SMITH")]
        resp = {"screen": "rest_site", "legal_actions": legal,
                "observation": {"run": {"act": 1}, "player": {"hp": 50, "maxHp": 100, "deck": [card("STRIKE") | {"rarity": "Basic"}]},
                                "screen": {}}}
        self.assertEqual([c[0] for c in fork_candidates(resp, br(), RoomCfg(), cat, None)], ["HEAL", "SMITH"])
        self.assertEqual([c[0] for c in fork_candidates(resp, br(), RoomCfg(policy_prior="fake-rest"), cat, None)], ["SMITH", "HEAL"])
        install("fake-ev", ["opt2"])
        ev = [{"kind": "event", "event": "E", "option": i, "textKey": f"E.opt{i}", "proceed": False, "key": f"event:{i}:E.opt{i}"}
              for i in range(3)]
        before = {"hp": 50, "maxHp": 70, "gold": 100, "deck": [], "relics": []}
        res = {"results": [{"options": [{"action": a["key"], "before": before, "after": dict(before, gold=100 + 50 * (2 - a["option"]))}
                                        for a in ev]}]}
        eresp = {"screen": "event", "legal_actions": ev,
                 "observation": {"run": {"act": 1}, "player": {"hp": 50, "maxHp": 70}, "screen": {"event": "E"}}}
        peek = lambda q: res
        hcat = SimpleNamespace()
        b0 = br(); b0.pol.cat = None
        base = fork_candidates(eresp, b0, RoomCfg(event_cap=2), S.Cat({}), peek)
        self.assertEqual([c[1] for c in base], ["event:0:E.opt0", "event:1:E.opt1"])         # 原排序：金币多的在前
        b1 = br()
        pri = fork_candidates(eresp, b1, RoomCfg(event_cap=2, policy_prior="fake-ev"), S.Cat({}), peek)
        self.assertEqual(pri[0][1], "event:2:E.opt2")                                       # 截断前按策略重排：被截掉的第三项排到第一
        del hcat

    def test_map_first_then_diverse(self):
        nodes = [{"col": c, "row": 1, "type": t, "children": ["0,2"]} for c, t in ((0, "Monster"), (1, "Monster"), (2, "RestSite"), (3, "Unknown"))]
        nodes.append({"col": 0, "row": 2, "type": "Treasure", "children": []})
        o = {"run": {"act": 1, "floor": 1}, "player": {"hp": 30, "maxHp": 80, "deck": [], "relics": [], "potionSlots": [], "gold": 99},
             "map": {"current": "1,0", "nodes": nodes, "visited": []}}
        peek = [{"coord": "0,1", "roomType": "Monster"}, {"coord": "1,1", "roomType": "Monster"},
                {"coord": "2,1", "roomType": "RestSite"}, {"coord": "3,1", "roomType": "Shop"}]
        base = S.rank_map_options(o, peek, 3)
        self.assertEqual(S.rank_map_options_first(o, peek, base[0][1], 3), base)              # 第一名不变时与原排序相同
        r = S.rank_map_options_first(o, peek, "1,1", 3)
        self.assertEqual(r[0][1], "1,1")                                                      # 第一名换成策略选的格
        self.assertEqual([x[2] for x in r], ["Monster", "RestSite", "Shop"])                   # 其余保留房型多样性（不再有第二个 Monster）
        install("fake-map", ["map:1,1"])
        legal = [{"kind": "map", "col": c, "row": 1, "pointType": t, "key": f"map:{c},1"} for c, t in ((0, "Monster"), (1, "Monster"), (2, "RestSite"))]
        self.assertEqual(PP.map_first_coord(PP._REG["fake-map"], {"screen": "map", "legal_actions": legal, "observation": o}, []), "1,1")

    def test_failure_falls_back(self):
        class Boom:
            wants_tel = False

            def __call__(self, *a, **k):
                raise RuntimeError("x")
        PP._REG.pop("fake-boom", None)
        PP.get_prior("fake-boom", CAT_DATA, loader=lambda p, catalog=None: Boom())
        out = fork_candidates(reward_resp(), br(), RoomCfg(policy_prior="fake-boom"), CAT, None)
        self.assertEqual([c[1] for c in out], ["card_reward:pick:0:A", "card_reward:pick:2:C", "card_reward:alt:Skip"])
        self.assertEqual(PP._REG["fake-boom"].stats()["fails"], 1)


if __name__ == "__main__":
    unittest.main()
