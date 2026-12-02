"""束搜索商店宏策略：--shop-mode legacy（缺省）/ remove-then-buy / three-way。"""
import unittest
from types import SimpleNamespace

from laplace.policies.heuristic import Catalog, HeuristicPolicy, PARAMS
from laplace.search import expand as E

CAT = {"cards": [{"id": "STRIKE", "type": "Attack", "rarity": "Basic", "cost": "1", "keywords": "", "vars": {}}],
       "relics": [{"id": "GIRYA", "rarity": "Rare"}], "potions": []}


def shop_resp(removal=True, relic=True, gold=500):
    shelf, legal = [], []
    if removal:
        shelf.append({"entry": 9, "cost": 75, "kind": "card_removal", "stocked": True, "affordable": True})
        legal.append({"kind": "shop_buy", "entry": 9, "entryKind": "card_removal", "item": "CARD_REMOVAL", "cost": 75,
                      "key": "shop:buy:9:CARD_REMOVAL"})
    if relic:
        shelf.append({"entry": 3, "cost": 150, "kind": "relic", "relic": "GIRYA", "stocked": True, "affordable": True})
        legal.append({"kind": "shop_buy", "entry": 3, "entryKind": "relic", "item": "GIRYA", "cost": 150, "key": "shop:buy:3:GIRYA"})
    legal.append({"kind": "shop_leave", "key": "shop:leave"})
    obs = {"step": 7, "run": {"act": 1, "floor": 5}, "map": {},
           "player": {"hp": 50, "maxHp": 70, "gold": gold, "deck": [{"id": "STRIKE", "rarity": "Basic", "type": "Attack"}] * 12,
                      "relics": [], "potionSlots": [None, None]},
           "screen": {"kind": "shop", "shop": shelf}}
    return {"screen": "shop", "observation": obs, "legal_actions": legal}


def branch(mode, strategy=None):
    br = E.Branch(Catalog(CAT), "S", mode)
    br.shop_strategy = strategy
    return br


class ShopModeTest(unittest.TestCase):
    def test_pol_buy_rule(self):
        # pol_buy（Balanced、不删牌）：有买得起的遗物就买；什么都买不起就离开
        br = branch("legacy")
        self.assertEqual(br.pol_buy.act(shop_resp()), "shop:buy:3:GIRYA")
        self.assertEqual(br.pol_buy.act(shop_resp(removal=False, relic=False)), "shop:leave")

    def test_legacy_unchanged(self):
        br = branch("legacy", "remove")
        self.assertEqual(E.strategy_action(shop_resp(), br, None), "shop:buy:9:CARD_REMOVAL")
        # 删完一张：删牌项没了，老逻辑直接离开（哪怕还有钱、货架上有遗物）
        self.assertEqual(E.strategy_action(shop_resp(removal=False), br, None), "shop:leave")
        self.assertEqual(E.SHOP_MODE, "legacy")
        self.assertEqual(E.RoomCfg().shop_mode, "legacy")
        self.assertEqual(E.Branch(Catalog(CAT), "S").shop_mode, "legacy")

    def test_remove_then_buy(self):
        br = branch("remove-then-buy", "remove")
        self.assertEqual(E.strategy_action(shop_resp(), br, None), "shop:buy:9:CARD_REMOVAL")
        self.assertEqual(E.strategy_action(shop_resp(removal=False), br, None), "shop:buy:3:GIRYA")   # 不再直接离开
        self.assertEqual(E.strategy_action(shop_resp(removal=False, relic=False), br, None), "shop:leave")  # 买不起就离开

    def test_buy_remove(self):
        br = branch("three-way", "buy_remove")
        self.assertEqual(E.strategy_action(shop_resp(), br, None), "shop:buy:3:GIRYA")              # 先买
        self.assertEqual(E.strategy_action(shop_resp(relic=False), br, None), "shop:buy:9:CARD_REMOVAL")   # 买完再删
        self.assertEqual(E.strategy_action(shop_resp(removal=False, relic=False), br, None), "shop:leave")

    def test_fork_candidates(self):
        cfg = E.RoomCfg()
        f = lambda mode, r: [c[1] for c in E.fork_candidates(r, branch(mode), cfg, None, None)]
        self.assertEqual(f("legacy", shop_resp()), ["@shop:buy", "@shop:remove"])
        self.assertEqual(f("remove-then-buy", shop_resp()), ["@shop:buy", "@shop:remove"])
        self.assertEqual(f("three-way", shop_resp()), ["@shop:buy", "@shop:remove", "@shop:buy_remove"])
        # 删不了：老逻辑仍分叉（只买 vs 直接离开）；新逻辑里「先删后买」= 「只买」，不分叉
        self.assertEqual(f("legacy", shop_resp(removal=False)), ["@shop:buy", "@shop:remove"])
        self.assertEqual(f("remove-then-buy", shop_resp(removal=False)), [])

    def test_knobs(self):
        from laplace.search.beam import BeamConfig
        self.assertEqual(BeamConfig().knobs(), {})
        self.assertEqual(BeamConfig(shop_mode="legacy").knobs(), {})
        self.assertEqual(BeamConfig(shop_mode="remove-then-buy").knobs(), {"shop_mode": "remove-then-buy"})
        with self.assertRaises(ValueError):
            BeamConfig(shop_mode="nope")


if __name__ == "__main__":
    unittest.main()
