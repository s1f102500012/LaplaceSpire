"""启发式局外策略的单元测试（不起外壳）。在 python/ 目录下：python3 -m unittest discover -s tests

测试数据 tests/data/*.json 是一次试跑里截取的真实观测 / 合法动作（去掉了官方存档的整份玩家、全知与随机数计数），
catalog_subset.json 是外壳 catalog 命令产物里这些样本用到的条目。
"""
import collections
import copy
import hashlib
import json
import os
import unittest

from laplace.policies import heuristic as H

DATA = os.path.join(os.path.dirname(__file__), "data")


def load(name):
    with open(os.path.join(DATA, name + ".json")) as f:
        return json.load(f)


CAT = H.Catalog(load("catalog_subset"))


def resp_of(sample):
    return {"observation": sample["observation"], "legal_actions": sample["legal_actions"], "screen": sample["screen"]}


def card(cid, rarity="Common", ctype="Attack", upgrades=0):
    return {"id": cid, "rarity": rarity, "type": ctype, "upgrades": upgrades}


class FakeCatalog(H.Catalog):
    def __init__(self, costs, relics=None):
        super().__init__({"cards": [{"id": k, "cost": str(v)} for k, v in costs.items()],
                          "relics": [{"id": k, "rarity": v} for k, v in (relics or {}).items()]})


class CardScoreTest(unittest.TestCase):
    P = H.PARAMS["Balanced"]

    def deck(self, n_attack=5, n_skill=5, n_power=0):
        return ([card(f"A{i}") for i in range(n_attack)] + [card(f"S{i}", ctype="Skill") for i in range(n_skill)]
                + [card(f"P{i}", ctype="Power") for i in range(n_power)])

    def test_rare_one_cost_attack_act1(self):
        cat = FakeCatalog({"X": 1})
        # 稀有 3.0 + 1 费 0.5；攻击占比 50% ≥ 45% 不加；牌组 10 张不臃肿
        self.assertAlmostEqual(H.card_score(card("X", "Rare"), self.deck(), 0, self.P, cat), 3.5)

    def test_attack_bonus_when_short_of_attacks(self):
        cat = FakeCatalog({"X": 1})
        s = H.card_score(card("X", "Common"), self.deck(n_attack=2, n_skill=8), 0, self.P, cat)
        self.assertAlmostEqual(s, 1.0 + 0.5 + 1.0)

    def test_curse_and_starter(self):
        cat = FakeCatalog({"C": -1, "STRIKE": 1})
        self.assertAlmostEqual(H.card_score(card("C", "Curse", "Curse"), self.deck(), 1, self.P, cat), -5.0)
        # 基础 -2 + 1 费 0.5（第二幕技能占比 50% 不加）
        self.assertAlmostEqual(H.card_score(card("STRIKE", "Basic", "Attack"), self.deck(), 1, self.P, cat), -1.5)

    def test_expensive_card_act1_penalty_and_upgrade(self):
        cat = FakeCatalog({"BIG": 3})
        s = H.card_score(card("BIG", "Uncommon", "Skill", upgrades=1), self.deck(), 0, self.P, cat)
        self.assertAlmostEqual(s, 2.0 + 0.8 - 0.5 - 0.5)

    def test_power_act2_and_bloat_and_duplicates(self):
        cat = FakeCatalog({"POW": 1})
        deck = self.deck(n_attack=12, n_skill=12, n_power=2) + [card("POW", "Uncommon", "Power")] * 2
        # 28 张，第二幕上限 24 → -1.0；能力 < 5 张 +1.2；已有 2 张同名 -0.6
        s = H.card_score(card("POW", "Uncommon", "Power"), deck, 1, self.P, cat)
        self.assertAlmostEqual(s, 2.0 + 0.5 + 1.2 - 1.0 - 0.6)
        s2 = H.card_score(card("POW", "Uncommon", "Power"), deck, 1, H.PARAMS["ThinDeck"], cat)
        # ThinDeck：上限 16 → -3.0；重复 -0.3
        self.assertAlmostEqual(s2, 2.0 + 0.5 + 1.2 - 3.0 - 0.3)

    def test_real_card_reward_sample(self):
        s = load("card_reward")
        pol = H.HeuristicPolicy("Balanced", CAT, seed="t")
        key = pol.act(resp_of(s))
        # 第一幕、牌组 11 张：DRUM_OF_BATTLE（罕见技能）与 HEADBUTT（普通攻击，缺攻击时 +1）比较
        scores = {c["id"]: pol.score(c, s["observation"]) for c in s["observation"]["screen"]["cards"]}
        best = max(scores, key=scores.get)
        self.assertTrue(key.endswith(best), (key, scores))


class MapDPTest(unittest.TestCase):
    def obs(self, hp=70, mhp=100, gold=100, visited=()):
        # 小地图：起点 0,0 → 两条路
        #   左：0,1 Monster → 0,2 Elite → 0,3 RestSite → 1,4 Boss
        #   右：1,1 Unknown → 1,2 Shop → 1,3 Treasure → 1,4 Boss
        nodes = [
            {"col": 0, "row": 0, "type": "Monster", "children": ["0,1", "1,1"]},
            {"col": 0, "row": 1, "type": "Monster", "children": ["0,2"]},
            {"col": 0, "row": 2, "type": "Elite", "children": ["0,3"]},
            {"col": 0, "row": 3, "type": "RestSite", "children": ["1,4"]},
            {"col": 1, "row": 1, "type": "Unknown", "children": ["1,2"]},
            {"col": 1, "row": 2, "type": "Shop", "children": ["1,3"]},
            {"col": 1, "row": 3, "type": "Treasure", "children": ["1,4"]},
            {"col": 1, "row": 4, "type": "Boss", "children": []},
        ]
        return {"step": 5, "run": {"act": 1, "floor": 1}, "player": {"hp": hp, "maxHp": mhp, "gold": gold, "deck": []},
                "map": {"nodes": nodes, "visited": list(visited) or ["0,0"], "current": (list(visited) or ["0,0"])[-1],
                        "boss": "1,4", "secondBoss": None}}

    def legal(self):
        return [{"col": 0, "row": 1, "pointType": "Monster", "key": "map:0,1", "kind": "map"},
                {"col": 1, "row": 1, "pointType": "Unknown", "key": "map:1,1", "kind": "map"}]

    def test_route_scores_healthy(self):
        o = self.obs(hp=80)
        sc = H.route_scores(o, ["0,1", "1,1"], H.PARAMS["Balanced"])
        # 左：1 + 4（精英）+ 1.5（休息，血量够） = 6.5；右：1.5 + 0.5（金币 < 180）+ 3 = 5.0
        self.assertAlmostEqual(sc["0,1"], 6.5)
        self.assertAlmostEqual(sc["1,1"], 5.0)
        pol = H.HeuristicPolicy("Balanced", CAT, seed="t")
        self.assertEqual(pol.act({"observation": o, "legal_actions": self.legal(), "screen": "map"}), "map:0,1")

    def test_route_scores_low_hp_avoids_elite(self):
        o = self.obs(hp=50)
        sc = H.route_scores(o, ["0,1", "1,1"], H.PARAMS["Balanced"])
        # 血量 50% < 65%：精英 -6；休息 50% < 55% → +3：左 1 - 6 + 3 = -2
        self.assertAlmostEqual(sc["0,1"], -2.0)
        pol = H.HeuristicPolicy("Balanced", CAT, seed="t")
        self.assertEqual(pol.act({"observation": o, "legal_actions": self.legal(), "screen": "map"}), "map:1,1")

    def test_greedy_elite_threshold(self):
        o = self.obs(hp=50)
        sc = H.route_scores(o, ["0,1"], H.PARAMS["GreedyElite"])
        # GreedyElite 进精英血线 45%：+4；休息阈值 42%：50% 不低于 → +1.5
        self.assertAlmostEqual(sc["0,1"], 6.5)

    def test_elite_cap_counts_visited(self):
        o = self.obs(hp=90)
        o["map"]["nodes"][0]["type"] = "Elite"   # 起点算作本幕已打过 1 个精英
        p = dict(H.PARAMS["Balanced"], max_elites=(1, 1, 1))
        sc = H.route_scores(o, ["0,1"], p)
        self.assertAlmostEqual(sc["0,1"], 1 - 6 + 1.5)

    def test_real_map_sample(self):
        s = load("map")
        pol = H.HeuristicPolicy("Balanced", CAT, seed="t")
        key = pol.act(resp_of(s))
        self.assertIn(key, [a["key"] for a in s["legal_actions"]])


class ShopTest(unittest.TestCase):
    def shop_resp(self, deck, gold=300, potions=(None, None), entries=None):
        entries = entries or [
            {"entry": 0, "kind": "card", "cost": 50, "card": card("GOOD", "Rare", "Power")},
            {"entry": 1, "kind": "card", "cost": 50, "card": card("MEH", "Common", "Skill")},
            {"entry": 2, "kind": "relic", "cost": 150, "relic": "R_COMMON"},
            {"entry": 3, "kind": "relic", "cost": 250, "relic": "R_RARE"},
            {"entry": 4, "kind": "potion", "cost": 60, "potion": "P1"},
            {"entry": 5, "kind": "potion", "cost": 40, "potion": "P2"},
            {"entry": 6, "kind": "card_removal", "cost": 75},
        ]
        legal = [{"entry": e["entry"], "entryKind": e["kind"], "item": e.get("relic") or e.get("potion") or (e.get("card") or {}).get("id") or "CARD_REMOVAL",
                  "cost": e["cost"], "key": f"shop:buy:{e['entry']}", "kind": "shop_buy"} for e in entries if e["cost"] <= gold]
        legal.append({"key": "shop:leave", "kind": "shop_leave"})
        obs = {"step": 3, "run": {"act": 1, "floor": 5}, "player": {"hp": 50, "maxHp": 80, "gold": gold, "deck": deck, "potionSlots": list(potions)},
               "map": {"nodes": [], "visited": [], "current": None, "boss": None}, "screen": {"kind": "shop", "shop": entries}}
        return {"observation": obs, "legal_actions": legal, "screen": "shop"}

    cat = FakeCatalog({"GOOD": 1, "MEH": 1, "STRIKE": 1}, {"R_COMMON": "Common", "R_RARE": "Rare"})

    def starter_deck(self, n=12):
        return [card("STRIKE", "Basic", "Attack")] * n

    def test_priority_order(self):
        pol = H.HeuristicPolicy("Balanced", self.cat, seed="t")
        r = self.shop_resp(self.starter_deck(12))
        self.assertEqual(pol.act(r), "shop:buy:6")            # 删牌（牌组 ≥ 12 且有基础牌）
        r = self.shop_resp(self.starter_deck(11))
        self.assertEqual(pol.act(r), "shop:buy:3")            # 牌组 < 12 不删 → 稀有遗物优先
        r = self.shop_resp(self.starter_deck(11), gold=200)
        self.assertEqual(pol.act(r), "shop:buy:2")            # 买不起稀有遗物 → 普通遗物

    def test_greedy_elite_no_removal_thin_always(self):
        r = self.shop_resp(self.starter_deck(12))
        self.assertEqual(H.HeuristicPolicy("GreedyElite", self.cat).act(r), "shop:buy:3")
        r = self.shop_resp(self.starter_deck(8))
        self.assertEqual(H.HeuristicPolicy("ThinDeck", self.cat).act(r), "shop:buy:6")

    def test_potion_then_card_then_leave(self):
        entries = [
            {"entry": 0, "kind": "card", "cost": 50, "card": card("GOOD", "Rare", "Power")},
            {"entry": 1, "kind": "card", "cost": 50, "card": card("MEH", "Common", "Skill")},
            {"entry": 4, "kind": "potion", "cost": 60, "potion": "P1"},
            {"entry": 5, "kind": "potion", "cost": 40, "potion": "P2"},
        ]
        pol = H.HeuristicPolicy("Balanced", self.cat)
        deck = self.starter_deck(11)
        self.assertEqual(pol.act(self.shop_resp(deck, entries=entries)), "shop:buy:5")          # 最便宜的药水
        # 药水已有 2 瓶（但仍有空槽）且 3 层内无精英 → 不买药；GOOD：稀有 3 + 1 费 0.5 + 能力 0.6 = 4.1 ≥ 1.5 + 1.2
        self.assertEqual(pol.act(self.shop_resp(deck, potions=("A", "B", None), entries=entries)), "shop:buy:0")
        only_meh = [entries[1]]
        # MEH：普通 1 + 0.5 = 1.5 < 2.7 → 离开
        self.assertEqual(pol.act(self.shop_resp(deck, potions=("A", "B", None), entries=only_meh)), "shop:leave")

    def test_real_shop_sample(self):
        s = load("shop")
        key = H.HeuristicPolicy("Balanced", CAT).act(resp_of(s))
        self.assertIn(key, [a["key"] for a in s["legal_actions"]])


class EventTest(unittest.TestCase):
    def opt(self, key, hp_b=50, hp_a=50, mhp=80, relics_b=(), relics_a=(), deck_b=("A",), deck_a=("A",), gold_b=100, gold_a=100, screen="event"):
        return {"action": key, "screen": screen,
                "before": {"hp": hp_b, "maxHp": mhp, "gold": gold_b, "deck": list(deck_b), "relics": list(relics_b)},
                "after": {"hp": hp_a, "maxHp": mhp, "gold": gold_a, "deck": list(deck_a), "relics": list(relics_a)}}

    def legal(self, n):
        return [{"key": f"event:{i}:K{i}", "kind": "event", "option": i, "proceed": False} for i in range(n)]

    def obs(self, hp=50, mhp=80):
        return {"step": 9, "run": {"act": 1, "floor": 4}, "player": {"hp": hp, "maxHp": mhp, "deck": []},
                "screen": {"kind": "event", "event": "TEST"}}

    def test_formula(self):
        cat = H.Catalog({"cards": [{"id": "CURSE_X", "type": "Curse"}]})
        o = self.opt("k", relics_a=("R",), hp_a=40, deck_a=("A", "CURSE_X"), gold_a=150)
        # +40 遗物 -35 诅咒 +2.0*(-10) +0.08*50
        self.assertAlmostEqual(H.event_option_score(o, cat, 0.6), 40 - 35 - 20 + 4.0)
        up = self.opt("u", deck_b=("A", "B"), deck_a=("A+1", "B"))
        self.assertAlmostEqual(H.event_option_score(up, cat, 0.6), 15)
        rem = self.opt("r", deck_b=("A", "B"), deck_a=("A",))
        self.assertAlmostEqual(H.event_option_score(rem, cat, 0.6), 12)
        fight = self.opt("f", screen="combat")
        self.assertEqual(H.event_option_score(fight, cat, 0.6), -15)
        self.assertEqual(H.event_option_score(fight, cat, 0.4), -40)

    def test_guard_bans_death_and_low_hp(self):
        pol = H.HeuristicPolicy("Balanced", CAT)
        legal = self.legal(3)
        res = {
            "event:0:K0": self.opt("event:0:K0", hp_a=0, relics_a=("R1", "R2", "R3")),      # 会死：禁止
            "event:1:K1": self.opt("event:1:K1", hp_a=10, relics_a=("R1",)),                # 10 < 0.15*80：有安全项时禁止
            "event:2:K2": self.opt("event:2:K2", hp_a=50),
        }
        self.assertEqual(pol.choose_event(self.obs(), legal, res, 0.6), "event:2:K2")

    def test_guard_epsilon_respects_ban(self):
        legal = self.legal(2)
        res = {"event:0:K0": self.opt("event:0:K0", hp_a=0), "event:1:K1": self.opt("event:1:K1", hp_a=50)}
        for step in range(200):
            pol = H.HeuristicPolicy("EpsilonExplore", CAT, seed="S")
            o = self.obs()
            o["step"] = step
            self.assertEqual(pol.choose_event(o, legal, res, 0.6), "event:1:K1")

    def test_all_banned_picks_highest_hp(self):
        pol = H.HeuristicPolicy("Balanced", CAT)
        legal = self.legal(2)
        res = {"event:0:K0": self.opt("event:0:K0", hp_a=0), "event:1:K1": self.opt("event:1:K1", hp_a=-3)}
        self.assertEqual(pol.choose_event(self.obs(), legal, res, 0.6), "event:0:K0")

    def test_real_peek_sample(self):
        s = load("event_neow")
        r = resp_of(s)
        pol = H.HeuristicPolicy("Balanced", CAT)
        key = pol.act(r, peek=lambda q: s["peek"])
        # NEOW：三个选项都 +1 遗物（+40）；金珍珠另 +150 金币 → 最高；大胶囊 +3 遗物但加 2 张牌
        scores = {o["action"]: H.event_option_score(o, CAT, 0.8) for o in s["peek"]["results"][0]["options"]}
        self.assertEqual(key, max(scores, key=lambda k: (scores[k], -list(scores).index(k))))

    def test_peek_failure_fallback(self):
        s = load("event_brain_leech")

        def bad(q):
            raise RuntimeError("peek_unsupported")
        pol = H.HeuristicPolicy("Balanced", CAT)
        key = pol.act(resp_of(s), peek=bad)
        self.assertEqual(key, s["legal_actions"][-1]["key"])
        self.assertEqual(pol.stats["fallback:event:no_peek"], 1)


class SelectAndMiscTest(unittest.TestCase):
    def test_removal_picks_starter(self):
        s = load("card_select_2")
        self.assertEqual(s["observation"]["screen"]["context"]["kind"], "FromDeckForRemoval")
        key = H.HeuristicPolicy("Balanced", CAT).act(resp_of(s))
        opts = s["observation"]["screen"]["options"]
        has_curse = [i for i, c in enumerate(opts) if c["type"] == "Curse"]
        idx = int(key.split(":")[2])
        if has_curse:
            self.assertIn(idx, has_curse)
        else:
            self.assertIn("STRIKE", opts[idx]["id"])

    def test_positive_select_picks_best(self):
        s = load("card_select_reward")
        pol = H.HeuristicPolicy("Balanced", CAT)
        key = pol.act(resp_of(s))
        opts = s["observation"]["screen"]["options"]
        scores = [pol.score(c, s["observation"]) for c in opts]
        self.assertEqual(int(key.split(":")[2]), scores.index(max(scores)))

    def test_upgrade_never_cancels_with_bloated_deck(self):
        # 试跑里出过的死循环：牌组 41 张，臃肿扣分让全员 < 0，锻造选牌选了取消，又回到休息处
        deck = [card(f"C{i}", "Common", "Attack") for i in range(41)]
        opts = [card("STRIKE_X", "Basic", "Attack"), card("HELLRAISER", "Rare", "Power")]
        obs = {"step": 1, "run": {"act": 3, "floor": 39}, "player": {"hp": 50, "maxHp": 80, "deck": deck},
               "screen": {"kind": "card_select", "options": opts, "min": 1, "max": 1, "chosen": [],
                          "context": {"kind": "FromDeckForUpgrade", "cancelable": True, "canSkip": False, "prompt": "TO_UPGRADE"}}}
        legal = [{"index": 0, "key": "card_select:pick:0:STRIKE_X", "kind": "card_select_pick"},
                 {"index": 1, "key": "card_select:pick:1:HELLRAISER", "kind": "card_select_pick"},
                 {"key": "card_select:cancel", "kind": "card_select_none"}]
        key = H.HeuristicPolicy("Balanced", CAT).act({"observation": obs, "legal_actions": legal, "screen": "card_select"})
        self.assertEqual(key, "card_select:pick:1:HELLRAISER")

    def test_loop_guard(self):
        pol = H.HeuristicPolicy("Balanced", CAT)
        r = {"observation": {"step": 1, "run": {"floor": 3}}, "legal_actions": [{"key": "x:1", "kind": "x"}, {"key": "x:2", "kind": "x"}], "screen": "zzz"}
        keys = [pol.act(r) for _ in range(H.LOOP_CAP + 2)]
        self.assertEqual(set(keys[:H.LOOP_CAP]), {"x:1"})
        self.assertIn("x:2", keys[H.LOOP_CAP:])

    def test_rewards_order_and_card_skip_memory(self):
        s = load("rewards")
        pol = H.HeuristicPolicy("ThinDeck", CAT)
        r = resp_of(s)
        self.assertEqual(pol.act(r), "reward:take:0:gold")
        # 金币领完之后：卡牌奖励
        r2 = copy.deepcopy(r)
        r2["legal_actions"] = [a for a in r2["legal_actions"] if a["key"] != "reward:take:0:gold"]
        self.assertEqual(pol.act(r2), "reward:take:1:card")
        # 打开后若跳过，回到奖励界面时不再重复打开
        cr = resp_of(load("card_reward"))
        k = pol.act(cr)
        if k == "card_reward:alt:Skip":
            self.assertEqual(pol.act(r2), "reward:proceed")

    def test_rest_site(self):
        s = load("rest_site")
        r = resp_of(s)
        p = r["observation"]["player"]
        pol = H.HeuristicPolicy("Balanced", CAT)
        p["hp"] = int(p["maxHp"] * 0.3)
        self.assertEqual(pol.act(r), "rest:0:HEAL")
        p["hp"] = p["maxHp"]
        self.assertEqual(pol.act(r), "rest:1:SMITH")

    def test_treasure_open(self):
        self.assertEqual(H.HeuristicPolicy("Balanced", CAT).act(resp_of(load("treasure"))), "treasure:open")

    def test_unknown_screen_fallback_counted(self):
        pol = H.HeuristicPolicy("Balanced", CAT)
        r = {"observation": {"step": 1}, "legal_actions": [{"key": "x:1", "kind": "x"}, {"key": "x:2", "kind": "x"}], "screen": "brand_new"}
        self.assertEqual(pol.act(r), "x:1")
        self.assertEqual(pol.stats["fallback:screen:brand_new"], 1)


class PotionSwapTest(unittest.TestCase):
    """奖励界面药水栏满时的换药：合法动作按外壳 RewardActions 的规则生成（栏满时药水奖励不列 reward_take、改列 potion_discard）。"""
    cat = H.Catalog({"potions": [{"id": "C1", "rarity": "Common"}, {"id": "C2", "rarity": "Common"},
                                 {"id": "U1", "rarity": "Uncommon"}, {"id": "R1", "rarity": "Rare"},
                                 {"id": "EV", "rarity": "Event"}]})

    @staticmethod
    def resp(slots, rewards, step=1):
        legal = []
        blocked = False
        for i, r in enumerate(rewards):
            if r.get("taken"):
                continue
            if r["kind"] == "potion" and None not in slots:
                blocked = True
                continue
            legal.append({"index": i, "key": f"reward:take:{i}:{r['kind']}", "kind": "reward_take", "rewardKind": r["kind"]})
        if blocked:
            legal += [{"slot": s, "potion": p, "key": f"potion:discard:{s}:{p}", "kind": "potion_discard"}
                      for s, p in enumerate(slots) if p]
        legal.append({"key": "reward:proceed", "kind": "reward_proceed"})
        obs = {"step": step, "run": {"act": 1, "floor": 6}, "player": {"potionSlots": list(slots), "deck": []},
               "screen": {"kind": "rewards", "depth": 1, "terminal": True, "rewards": rewards}}
        return {"observation": obs, "legal_actions": legal, "screen": "rewards"}

    def drive(self, pol, slots, rewards, cap=20):
        """照外壳语义执行策略选的动作，直到 reward:proceed；返回 (动作序列, 最后的药水栏)。"""
        slots, rewards, keys = list(slots), copy.deepcopy(rewards), []
        for step in range(cap):
            k = pol.act(self.resp(slots, rewards, step))
            keys.append(k)
            if k == "reward:proceed":
                return keys, slots
            parts = k.split(":")
            if parts[0] == "potion":
                slots[int(parts[2])] = None
            else:
                r = rewards[int(parts[2])]
                r["taken"] = True
                if r["kind"] == "potion":
                    slots[slots.index(None)] = r["potion"]
        self.fail(f"{cap} 步内没离开奖励界面：{keys}")

    def test_value_matches_solver_scale(self):
        from laplace.search.scoring import W_P
        self.assertEqual([self.cat.potion_value(p) for p in ("C1", "U1", "R1", "EV", "NOPE")],
                         [W_P["Common"], W_P["Uncommon"], W_P["Rare"], 0, 0])

    def test_full_and_better_discards_worst_then_takes(self):
        pol = H.HeuristicPolicy("Balanced", self.cat)
        rewards = [{"kind": "gold", "amount": 20, "taken": True}, {"kind": "potion", "potion": "R1", "taken": False}]
        self.assertEqual(pol.act(self.resp(["U1", "C1", "C2"], rewards)), "potion:discard:1:C1")   # 最差（同分取栏号小）
        keys, slots = self.drive(H.HeuristicPolicy("Balanced", self.cat), ["U1", "C1", "C2"], rewards)
        self.assertEqual(keys, ["potion:discard:1:C1", "reward:take:1:potion", "reward:proceed"])
        self.assertEqual(slots, ["U1", "R1", "C2"])

    def test_not_better_leaves(self):
        for new in ("C1", "EV"):          # 同稀有度不换；更差也不换
            pol = H.HeuristicPolicy("Balanced", self.cat)
            rewards = [{"kind": "potion", "potion": new, "taken": False}]
            self.assertEqual(pol.act(self.resp(["U1", "C2"], rewards)), "reward:proceed", new)
            self.assertEqual(pol.stats["potion_swap"], 0)

    def test_open_slot_takes_as_before(self):
        pol = H.HeuristicPolicy("Balanced", self.cat)
        rewards = [{"kind": "potion", "potion": "EV", "taken": False}]
        self.assertEqual(pol.act(self.resp(["U1", None], rewards)), "reward:take:0:potion")
        self.assertEqual(pol.stats["potion_swap"], 0)

    def test_multiple_potions_best_first(self):
        rewards = [{"kind": "potion", "potion": "U1", "taken": False}, {"kind": "card", "cards": [], "taken": True},
                   {"kind": "potion", "potion": "R1", "taken": False}]
        keys, slots = self.drive(H.HeuristicPolicy("Balanced", self.cat), ["C1", "C2"], rewards)
        self.assertEqual(keys, ["potion:discard:0:C1", "reward:take:2:potion", "potion:discard:1:C2",
                                "reward:take:0:potion", "reward:proceed"])
        self.assertEqual(slots, ["R1", "U1"])
        # 有一个空位时先领价值高的；第二瓶只在严格好过手上最差的时才换
        keys, slots = self.drive(H.HeuristicPolicy("Balanced", self.cat), ["U1", None], rewards)
        self.assertEqual(keys, ["reward:take:2:potion", "reward:proceed"])
        self.assertEqual(slots, ["U1", "R1"])

    def test_discard_not_repeated_if_slot_stays_full(self):
        pol = H.HeuristicPolicy("Balanced", self.cat)
        r = self.resp(["C1", "C2"], [{"kind": "potion", "potion": "R1", "taken": False}])
        self.assertEqual(pol.act(r), "potion:discard:0:C1")
        # 丢药没生效（栏还是满的、界面不变）：同一个奖励不再丢第二次
        self.assertEqual(pol.act(self.resp(["C1", "C2"], r["observation"]["screen"]["rewards"], step=2)), "reward:proceed")
        self.assertEqual(pol.stats["potion_swap"], 1)


class DeterminismTest(unittest.TestCase):
    SAMPLES = ["map", "shop", "event_neow", "card_reward", "rewards", "card_select_reward", "card_select_2", "rest_site", "treasure"]

    def run_all(self, name, seed):
        out = []
        for smp in self.SAMPLES:
            s = load(smp)
            pol = H.HeuristicPolicy(name, CAT, seed=seed)
            for step in range(30):
                r = resp_of(copy.deepcopy(s))
                r["observation"]["step"] = step
                out.append(pol.act(r, peek=(lambda q, s=s: s["peek"]) if "peek" in s else None))
        return out

    def test_same_input_same_output(self):
        for name in H.PARAMS:
            self.assertEqual(self.run_all(name, "M0-X-01"), self.run_all(name, "M0-X-01"), name)

    def test_epsilon_depends_on_seed_and_step_only(self):
        a = self.run_all("EpsilonExplore", "M0-X-01")
        b = self.run_all("EpsilonExplore", "M0-X-02")
        self.assertNotEqual(a, b)   # 不同种子扰动不同
        self.assertEqual(H.u01("s", 3, "map"), H.u01("s", 3, "map"))

    def test_epsilon_rate_roughly(self):
        hits = sum(H.u01("SEED", i, "map") < 0.25 for i in range(4000))
        self.assertTrue(800 < hits < 1200, hits)


class ParamPolicyNameTest(unittest.TestCase):
    """带参数的策略名「底层策略@扰动概率」。"""
    SAMPLES = DeterminismTest.SAMPLES
    # 旧四个名字在 main（256328d）上跑同一组样本得到的决策序列 + 计数的哈希：改动后必须逐字相同
    GOLDEN = {"Balanced": "2a308f64be399863", "GreedyElite": "75e12f63728fef1c", "ThinDeck": "2a308f64be399863",
              "EpsilonExplore": "d193b435a2d7b7d8"}

    def run_all(self, name, seed, steps=60):
        out, stats = [], collections.Counter()
        for smp in self.SAMPLES:
            s = load(smp)
            pol = H.make_policy(name, CAT, seed=seed)
            for step in range(steps):
                r = resp_of(copy.deepcopy(s))
                r["observation"]["step"] = step
                out.append(pol.act(r, peek=(lambda q, s=s: s["peek"]) if "peek" in s else None))
            out.append(sorted(pol.stats.items()))
            stats.update(pol.stats)
        return out, stats

    def test_old_names_unchanged(self):
        for name, h in self.GOLDEN.items():
            out, _ = self.run_all(name, "GOLD-1")
            self.assertEqual(hashlib.sha256(json.dumps(out).encode()).hexdigest()[:16], h, name)

    def test_parse(self):
        p = H.policy_params("GreedyElite@0.15")
        self.assertEqual(p, dict(H.PARAMS["GreedyElite"], eps=0.15))
        self.assertEqual(H.policy_params("Balanced@0.20"), dict(H.PARAMS["Balanced"], eps=0.2))
        self.assertEqual(H.policy_params("ThinDeck"), H.PARAMS["ThinDeck"])
        pol = H.make_policy("GreedyElite@0.15", CAT, seed="S")
        self.assertEqual(pol.name, "GreedyElite@0.15")   # 原样进记录的 policy 字段
        for bad in ("Greedy@0.1", "GreedyElite@", "GreedyElite@x", "GreedyElite@1.5", "GreedyElite@-0.1", "Balanced@0.1@2", ""):
            with self.assertRaises(ValueError, msg=bad):
                H.make_policy(bad, CAT)

    def test_zero_eps_equals_base(self):
        for base in ("Balanced", "GreedyElite"):
            self.assertEqual(self.run_all(base + "@0", "S1")[0][:-1], self.run_all(base, "S1")[0][:-1])
            a, st = self.run_all(base + "@0", "S1")
            self.assertFalse([k for k in st if k.startswith("eps:")])

    def test_same_seed_same_output(self):
        for name in ("GreedyElite@0.15", "Balanced@0.20"):
            self.assertEqual(self.run_all(name, "DEPS000001"), self.run_all(name, "DEPS000001"))
        self.assertNotEqual(self.run_all("Balanced@0.20", "DEPS000001")[0], self.run_all("Balanced@0.20", "DEPS000002")[0])

    def test_eps_rate_takes_effect(self):
        # 卡牌奖励界面每次都做一次扰动判定（不要求多于一个选项）：触发率应接近 eps
        s = load("card_reward")
        for name, eps in (("GreedyElite@0.15", 0.15), ("Balanced@0.20", 0.20), ("Balanced@0.6", 0.6)):
            n, hits = 3000, 0
            for step in range(n):
                pol = H.make_policy(name, CAT, seed="RATE")   # 每步新建：避开同界面重复出现的防死循环轮换
                r = resp_of(copy.deepcopy(s))
                r["observation"]["step"] = step
                pol.act(r)
                hits += pol.stats["eps:card_reward"]
            rate = hits / n
            self.assertAlmostEqual(rate, eps, delta=0.03, msg=name)

    def test_higher_eps_more_deviation(self):
        base, _ = self.run_all("Balanced", "D")
        lo, _ = self.run_all("Balanced@0.05", "D")
        hi, _ = self.run_all("Balanced@0.5", "D")
        diff = lambda a: sum(x != y for x, y in zip(a, base))
        self.assertLess(diff(lo), diff(hi))


if __name__ == "__main__":
    unittest.main()
