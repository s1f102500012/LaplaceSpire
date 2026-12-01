"""可复现的简单局外策略（确定性规则，不用随机数）。

规则：
- 地图：只看下一格。生命 ≥ 70%：精英 > 宝箱 > 问号 > 普通 > 商店 > 休息；40%~70%：宝箱 > 问号 > 普通 > 商店 > 休息 > 精英；
  低于 40%：休息 > 商店 > 宝箱 > 问号 > 普通 > 精英。同类取列号最小的。
- 事件（不在事件里把自己耗死）：同一个事件里已经选过 2 次、或生命低于 50% 时，选最后一个可选项（通常是离开 / 最保守）；
  否则选第一个可选项。「继续」类选项优先。
- 奖励：金币、遗物、卡牌奖励都领；药水有空槽就领，药水栏满且有药水奖励时先丢掉 0 号栏的药水再领（只做一次）。
- 卡牌奖励（不永远拿第一张）：按稀有度 稀有 > 罕见 > 普通 取最高的一张（同级取靠前的）；牌组已有 ≥ 25 张且最好的只是普通牌时跳过。
- 选牌界面：取前 max(最少数, 1) 张（可取消且最少为 0 时也选一张）；三选一卡包选第一个；Crystal Sphere 用大占卜从中心往外点。
- 商店：买得起删牌就删（删第一张），否则买第一张买得起的牌；每个商店只买一件，然后离开。
- 休息处：生命低于 70% 休息，否则锻造（升级第一张可升级的牌），然后离开。宝箱：开箱拿第一件。假商人：直接离开。
"""

RARITY = {"Rare": 3, "Uncommon": 2, "Common": 1}


class SimplePolicy:
    name = "simple-v1"

    def __init__(self):
        self.event_counts = {}
        self.shop_bought = set()
        self.discarded = set()
        self.card_skipped = set()

    def act(self, resp):
        obs = resp["observation"]
        legal = resp["legal_actions"]
        screen = resp["screen"]
        keys = [a["key"] for a in legal]
        p = obs.get("player", {})
        hp, mhp = p.get("hp", 1), max(1, p.get("maxHp", 1))
        frac = hp / mhp
        floor = obs.get("run", {}).get("floor")
        by_kind = {}
        for a in legal:
            by_kind.setdefault(a["kind"], []).append(a)

        if screen == "map":
            if frac >= 0.7:
                order = ["Elite", "Treasure", "Unknown", "Monster", "Shop", "RestSite"]
            elif frac >= 0.4:
                order = ["Treasure", "Unknown", "Monster", "Shop", "RestSite", "Elite"]
            else:
                order = ["RestSite", "Shop", "Treasure", "Unknown", "Monster", "Elite"]
            rank = lambda a: order.index(a["pointType"]) if a["pointType"] in order else 99
            return min(legal, key=lambda a: (rank(a), a["col"]))["key"]
        if screen == "event":
            ev = by_kind["event"]
            k = (obs["screen"].get("event"), floor)
            n = self.event_counts.get(k, 0)
            self.event_counts[k] = n + 1
            proceed = [a for a in ev if a.get("proceed")]
            if proceed:
                return proceed[0]["key"]
            if n >= 2 or frac < 0.5:
                return ev[-1]["key"]
            return ev[0]["key"]
        if screen == "rewards":
            for a in by_kind.get("reward_take", []):
                if a.get("rewardKind") == "card" and (floor, a["index"]) in self.card_skipped:
                    continue
                if a.get("rewardKind") == "card":
                    self._card_index = (floor, a["index"])
                return a["key"]
            if by_kind.get("potion_discard") and floor not in self.discarded:
                self.discarded.add(floor)
                return by_kind["potion_discard"][0]["key"]
            return "reward:proceed" if "reward:proceed" in keys else keys[0]
        if screen == "card_reward":
            picks = by_kind.get("card_reward_pick", [])
            cards = obs["screen"].get("cards", [])
            best, best_r = None, -1
            for a in picks:
                r = RARITY.get(cards[a["index"]]["rarity"], 0) if a["index"] < len(cards) else 0
                if r > best_r:
                    best, best_r = a, r
            deck = len(p.get("deck", []))
            skip = [a for a in by_kind.get("card_reward_alt", []) if a["option"] == "Skip"]
            if best is None or (deck >= 25 and best_r <= 1 and skip):
                self.card_skipped.add(getattr(self, "_card_index", None))
                return skip[0]["key"] if skip else keys[0]
            return best["key"]
        if screen == "card_select":
            for kind in ("card_select_pick", "card_select_confirm", "card_select_add", "card_select_none"):
                if by_kind.get(kind):
                    if kind == "card_select_confirm" and by_kind.get("card_select_add") and len(obs["screen"].get("chosen", [])) < max(1, obs["screen"].get("min", 0)):
                        return by_kind["card_select_add"][0]["key"]
                    return by_kind[kind][0]["key"]
        if screen == "choose_bundle":
            return keys[0]
        if screen == "crystal_sphere":
            if by_kind.get("crystal_tool") and obs["screen"].get("tool") != "Big":
                return by_kind["crystal_tool"][0]["key"]
            clicks = by_kind.get("crystal_click", [])
            if clicks:
                return min(clicks, key=lambda a: (abs(a["x"] - 5) + abs(a["y"] - 5), a["x"], a["y"]))["key"]
            return keys[0]
        if screen == "shop":
            if floor not in self.shop_bought:
                buys = by_kind.get("shop_buy", [])
                rem = [a for a in buys if a["entryKind"] == "card_removal"]
                cards = [a for a in buys if a["entryKind"] == "card"]
                pick = rem[0] if rem else (cards[0] if cards else None)
                if pick:
                    self.shop_bought.add(floor)
                    return pick["key"]
            return "shop:leave"
        if screen == "rest_site":
            if "rest:leave" in keys:
                return "rest:leave"
            rests = by_kind.get("rest", [])
            want = "HEAL" if frac < 0.7 else "SMITH"
            for a in rests:
                if a["optionId"] == want:
                    return a["key"]
            return rests[0]["key"] if rests else keys[0]
        if screen == "treasure":
            for k in keys:
                if k.startswith("treasure:open") or k.startswith("treasure:pick"):
                    return k
            return keys[0]
        if screen == "fake_merchant":
            return "fake_merchant:leave"
        return keys[0]
