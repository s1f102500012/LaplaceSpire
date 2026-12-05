"""四种启发式局外策略（M0 基线）：均衡 Balanced、偏精英 GreedyElite、薄牌组 ThinDeck、带扰动 EpsilonExplore。

规格是 docs/plan/step2-followup.md 第 2 节（设计方的规则清单）；与规格的逐条对应、偏离与兜底见 docs/plan/step2-m0-heuristics.md。
四种策略共用这一套确定性代码，只是参数（PARAMS）不同：

- 同分一律按合法动作下标最小打破；不用全局随机数。EpsilonExplore 的扰动由 (种子, 观测步号, 用途) 的 sha256 驱动。
- 带参数的策略名「底层策略@扰动概率」（如 GreedyElite@0.15）：底层策略的参数 + 同一套扰动（见 policy_params）。
  观测步号由外壳在 reset 时清零、restore 时还原，所以同一种子同一策略名的整局可复现。
- 只用外壳的观测、合法动作与 peek；卡牌费用与遗物稀有度来自外壳的静态目录（catalog 命令）。
- 规格没覆盖的界面 / 动作种类走明确的兜底，并在 self.stats 里按原因计数（运行汇总里能看到）。
"""
import collections
import hashlib

# ---------------------------------------------------------------- 参数表（照规格）

_BASE = {
    "target_deck": (18, 24, 28),      # 软牌库上限 [第一幕, 第二幕, 第三幕]
    "skip_thresh": (1.5, 2.2, 2.8),   # 选牌跳过阈值
    "rest_hp": 0.55,                  # 休息处回血阈值
    "rest_hp_boss": 0.70,             # 下一格是首领时的回血阈值
    "elite_hp": 0.65,                 # 进精英最低血量比例
    "max_elites": (2, 2, 2),          # 每幕目标精英上限
    "shop_removal": "deck12",         # 商店删牌：deck12 = 牌组 ≥ 12 张才删；off = 关闭；always = 始终第一优先
    "dup_penalty": 0.6,               # 牌组已有 ≥ 2 张同名牌时的扣分
    "eps": 0.0,                       # 随机扰动率
    "rest_special": None,             # 休息处特殊选项偏好：ThinDeck 删牌（COOK）、GreedyElite 挖宝（DIG）
}

PARAMS = {
    "Balanced": dict(_BASE),
    "GreedyElite": dict(_BASE, target_deck=(20, 26, 30), skip_thresh=(1.2, 2.0, 2.6), rest_hp=0.42, rest_hp_boss=0.58,
                        elite_hp=0.45, max_elites=(4, 3, 3), shop_removal="off", rest_special="DIG"),
    "ThinDeck": dict(_BASE, target_deck=(13, 16, 19), skip_thresh=(2.4, 3.2, 3.8), rest_hp=0.50, rest_hp_boss=0.65,
                     elite_hp=0.60, max_elites=(2, 2, 1), shop_removal="always", dup_penalty=0.3, rest_special="COOK"),
    "EpsilonExplore": dict(_BASE, eps=0.25),
}

POLICY_SEP = "@"


def policy_params(name):
    """策略名 → 参数表。旧四个名字照 PARAMS；带参数的写法「底层策略@扰动概率」（如 GreedyElite@0.15、Balanced@0.20）
    = 底层策略的参数、只把 eps 换成 @ 后的概率（0~1）。扰动点与随机数和 EpsilonExplore 完全相同（u01(种子, 观测步号, 用途)）。"""
    if name in PARAMS:
        return dict(PARAMS[name])
    base, sep, prob = (name or "").partition(POLICY_SEP)
    if not sep or base not in PARAMS:
        raise ValueError(f"不认识的策略 {name}（可用 {', '.join(PARAMS)}，或 底层策略@扰动概率，如 GreedyElite@0.15）")
    try:
        eps = float(prob)
    except ValueError:
        raise ValueError(f"策略 {name}：@ 后要是 0~1 的扰动概率") from None
    if not 0.0 <= eps <= 1.0:
        raise ValueError(f"策略 {name}：扰动概率 {eps} 不在 0~1")
    return dict(PARAMS[base], eps=eps)


# ---------------------------------------------------------------- 单卡粗评分

RARITY_BASE = {"Rare": 3.0, "Uncommon": 2.0, "Common": 1.0, "Basic": -2.0, "Curse": -5.0, "Status": -5.0,
               # 规格没列的稀有度（对应写在文档里）：先古牌按稀有、事件牌按罕见、衍生牌按普通、任务牌 0
               "Ancient": 3.0, "Event": 2.0, "Token": 1.0, "Quest": 0.0}
RELIC_RANK = {"Rare": 0, "Uncommon": 1, "Common": 2, "Shop": 3}
EVENT_STEP_CAP = 12
# 外壳侧已知会让这一局中止的事件选项（离线宿主里抛异常、peek 看不出来；见文档第 7 节）。有别的选项时不选。
SHELL_BROKEN_EVENT_OPTIONS = {"DENSE_VEGETATION.pages.INITIAL.options.REST"}
LOOP_CAP = 30
MAP_TYPES = ("RestSite", "Elite", "Shop", "Treasure", "Unknown", "Monster", "Boss", "Ancient", "Unassigned")


def act_index(obs):
    """幕下标 0..2（第 4 幕以后按第三幕）。"""
    a = (obs.get("run") or {}).get("act") or 1
    return max(0, min(2, a - 1))


def deck_of(obs):
    return (obs.get("player") or {}).get("deck") or []


class Catalog:
    """静态目录的只读视图：卡牌费用、类型、稀有度、可升级次数；遗物 / 药水稀有度。缺的字段用观测里的值。"""

    def __init__(self, data=None):
        data = data or {}
        self.cards = {c["id"]: c for c in data.get("cards", []) if "id" in c}
        self.relics = {r["id"]: r for r in data.get("relics", []) if "id" in r}
        self.potions = {p["id"]: p for p in data.get("potions", []) if "id" in p}
        self.missing = collections.Counter()

    def cost(self, cid):
        c = self.cards.get(cid)
        if c is None or c.get("cost") in (None, ""):
            self.missing["card_cost"] += 1
            return None
        try:
            return int(c["cost"])
        except ValueError:
            self.missing["card_cost"] += 1
            return None

    def relic_rarity(self, rid):
        r = self.relics.get(rid)
        if r is None:
            self.missing["relic"] += 1
            return None
        return r.get("rarity")

    def potion_value(self, pid):
        """药水价值，与求解器同一口径（search.scoring.W_P 按稀有度）；目录里没有、或稀有度不在表里（事件 / 衍生）按 0。"""
        from ..search.scoring import W_P   # 延迟导入：scoring 顶层导入了本模块
        return W_P.get((self.potions.get(pid) or {}).get("rarity"), 0)


def card_score(card, deck, act, params, catalog, empirical=None):
    """规格第 1 条：只用稀有度 / 升级 / 费用 / 类型 / 牌组大小与重复。card 是观测里的牌对象（id/upgrades/type/rarity）。"""
    cid = card.get("id")
    ctype = card.get("type")
    rarity = card.get("rarity")
    if ctype in ("Curse", "Status"):
        s = -5.0
    else:
        s = RARITY_BASE.get(rarity, 0.0)
    if (card.get("upgrades") or 0) > 0:
        s += 0.8
    cost = catalog.cost(cid)
    if cost is not None and cost >= 0 and ctype not in ("Curse", "Status"):
        if cost == 0:
            s += 0.7
        elif cost == 1:
            s += 0.5
        elif cost == 2:
            s += 0.2
        else:
            s -= 0.5
            if act == 0:
                s -= 0.5
    n = len(deck)
    if n:
        types = collections.Counter(c.get("type") for c in deck)
        if act == 0:
            if ctype == "Attack" and types["Attack"] / n < 0.45:
                s += 1.0
            if ctype == "Power":
                s += 0.6
        else:
            if ctype == "Skill" and types["Skill"] / n < 0.45:
                s += 0.8
            if ctype == "Power" and types["Power"] < 5:
                s += 1.2
    s -= 0.25 * max(0, n - params["target_deck"][act])
    if sum(1 for c in deck if c.get("id") == cid) >= 2:
        s -= params["dup_penalty"]
    if empirical:
        s += empirical.get(cid, 0.0)
    return s


def u01(seed, step, tag):
    h = hashlib.sha256(f"{seed}|{step}|{tag}".encode()).hexdigest()
    return int(h[:16], 16) / float(1 << 64)


# ---------------------------------------------------------------- 地图

def map_graph(obs):
    m = obs.get("map") or {}
    nodes = {f"{n['col']},{n['row']}": n for n in m.get("nodes", [])}
    return nodes, m


def map_weight(ptype, hp_ratio, gold, elites_so_far, act, params):
    if ptype == "RestSite":
        return 3.0 if hp_ratio < params["rest_hp"] else 1.5
    if ptype == "Elite":
        return 4.0 if hp_ratio >= params["elite_hp"] and elites_so_far < params["max_elites"][act] else -6.0
    if ptype == "Shop":
        return 2.5 if gold >= 180 else 0.5
    if ptype == "Treasure":
        return 3.0
    if ptype == "Unknown":
        return 1.5
    if ptype == "Monster":
        return 1.0
    return 0.0


def route_scores(obs, starts, params, unknown_types=None):
    """规格第 2 条：从每个可达格 u 做到本幕首领的最高路线分（动态规划）。

    状态带上「本幕已打 + 路线上已经过的精英数」，使精英权重只对上限以内的精英给 +4（对规格的解读，见文档）。
    返回 {格标签: 分}。
    """
    nodes, m = map_graph(obs)
    p = obs.get("player") or {}
    hp_ratio = (p.get("hp") or 0) / max(1, p.get("maxHp") or 1)
    gold = p.get("gold") or 0
    act = act_index(obs)
    done = elites_done(obs)
    memo = {}

    def best(label, e):
        k = (label, e)
        if k in memo:
            return memo[k]
        n = nodes.get(label)
        if n is None:
            memo[k] = 0.0
            return 0.0
        t = n.get("type")
        if unknown_types is not None and t not in MAP_TYPES:
            unknown_types[t] += 1
        w = map_weight(t, hp_ratio, gold, e, act, params)
        e2 = e + (1 if t == "Elite" else 0)
        kids = n.get("children") or []
        memo[k] = w + (max(best(c, e2) for c in kids) if kids else 0.0)
        return memo[k]

    return {s: best(s, done) for s in starts}


def elites_done(obs):
    """本幕已经走过的精英格数（观测的 visited 只含本幕）。"""
    nodes, m = map_graph(obs)
    return sum(1 for c in m.get("visited") or [] if (nodes.get(c) or {}).get("type") == "Elite")


def boss_next(obs):
    nodes, m = map_graph(obs)
    cur = nodes.get(m.get("current") or "")
    boss = {m.get("boss"), m.get("secondBoss")} - {None}
    return bool(cur) and any(c in boss for c in cur.get("children") or [])


def danger_within(obs, depth=3):
    """从当前格往后 depth 层内是否有精英 / 首领。"""
    nodes, m = map_graph(obs)
    frontier = [m.get("current")] if m.get("current") else []
    seen = set()
    for _ in range(depth):
        nxt = []
        for lab in frontier:
            for c in (nodes.get(lab) or {}).get("children") or []:
                if c in seen:
                    continue
                seen.add(c)
                if (nodes.get(c) or {}).get("type") in ("Elite", "Boss"):
                    return True
                nxt.append(c)
        frontier = nxt
    return False


# ---------------------------------------------------------------- 事件

def _brief_counts(b, catalog):
    deck = b.get("deck") or []
    ups = 0
    curses = 0
    for d in deck:
        cid, _, lv = d.partition("+")
        ups += int(lv) if lv.isdigit() else 0
        c = catalog.cards.get(cid)
        if c is not None and c.get("type") == "Curse":
            curses += 1
    return len(deck), ups, curses


def event_option_score(opt, catalog, hp_ratio):
    """规格第 6 条的打分公式。opt 是 peek event_options 的一项（before / after / screen）。"""
    b, a = opt.get("before") or {}, opt.get("after") or {}
    nb, ub, cb = _brief_counts(b, catalog)
    na, ua, ca = _brief_counts(a, catalog)
    d_relics = len(a.get("relics") or []) - len(b.get("relics") or [])
    d_up = ua - ub
    d_curse = ca - cb
    d_rem = max(0, nb - na)
    d_hp = (a.get("hp") or 0) - (b.get("hp") or 0)
    d_mhp = (a.get("maxHp") or 0) - (b.get("maxHp") or 0)
    d_gold = (a.get("gold") or 0) - (b.get("gold") or 0)
    s = 40 * d_relics + 15 * d_up - 35 * d_curse + 12 * d_rem + 2.0 * d_hp + 2.5 * d_mhp + 0.08 * d_gold
    if opt.get("screen") == "combat":
        s += -40 if hp_ratio < 0.5 else -15
    return s


def event_banned(opt):
    """防自杀护栏的硬条件：试走后生命 ≤ 0、整局结束、或这一步让外壳中止。"""
    a = opt.get("after") or {}
    return (a.get("hp") or 0) <= 0 or opt.get("screen") in ("game_over", "aborted") or bool(opt.get("aborted"))


def event_low(opt):
    a = opt.get("after") or {}
    return (a.get("hp") or 0) < 0.15 * max(1, a.get("maxHp") or 1)


# ---------------------------------------------------------------- 奖励组

REWARD_ORDER = {"gold": 0, "relic": 1, "potion": 2, "card": 3}     # 奖励组里底座领奖励的先后


def reward_potion(rewards, a):
    """reward_take 动作对应的药水 ID（关联奖励组的子项按 linkedIndex 找）；不是药水或找不到时 None。"""
    i = a.get("index")
    r = rewards[i] if isinstance(i, int) and 0 <= i < len(rewards) else {}
    j = a.get("linkedIndex")
    if j is not None:
        kids = r.get("rewards") or []
        r = kids[j] if 0 <= j < len(kids) else {}
    return r.get("potion") if r.get("kind") == "potion" else None


# ---------------------------------------------------------------- 选牌界面的分类

NEGATIVE_KINDS = {"FromDeckForRemoval", "FromDeckForTransformation", "FromHandForDiscard"}
POSITIVE_KINDS = {"FromDeckForUpgrade", "FromHandForUpgrade", "FromDeckForEnchantment", "FromChooseACardScreen",
                  "FromSimpleGridForRewards"}
# 「入手」类（选了就加进牌组）：全员分 < 0 时才允许不选。升级 / 附魔等对已有牌的正面选择总是选（否则牌组臃肿扣分会让全员 < 0，
# 取消后又回到同一个界面，形成死循环——试跑里在休息处锻造上出现过）。
ACQUIRE_KINDS = {"FromChooseACardScreen", "FromSimpleGridForRewards", "FromSimpleGrid", None, ""}
NEG_WORDS = ("REMOVE", "TRANSFORM", "EXHAUST", "DISCARD", "DESTROY", "SACRIFICE")


def select_polarity(ctx):
    """返回 ('neg'|'pos', 是否按规格明确覆盖)。"""
    kind = (ctx or {}).get("kind") or ""
    prompt = ((ctx or {}).get("prompt") or "").upper()
    if kind in NEGATIVE_KINDS:
        return "neg", True
    if kind in POSITIVE_KINDS:
        return "pos", True
    if any(w in prompt for w in NEG_WORDS):
        return "neg", False
    return "pos", False


# ---------------------------------------------------------------- 策略

class HeuristicPolicy:
    def __init__(self, name, catalog, seed="", empirical=None, params=None):
        self.name = name
        self.p = dict(params) if params else policy_params(name)
        self.cat = catalog if isinstance(catalog, Catalog) else Catalog(catalog)
        self.seed = seed
        self.empirical = empirical
        self.stats = collections.Counter()   # 兜底 / 扰动 / 护栏的计数
        self.card_skipped = set()            # 已打开并跳过的卡牌奖励（不再重复打开）
        self.forced_card = False             # 不许跳过的奖励组里只剩跳过过的卡牌奖励：再打开时必须选
        self.event_steps = collections.Counter()
        self.seen = collections.Counter()
        self.potion_swapped = set()          # 已为之丢过药的药水奖励（每个奖励 + 药水栏状态只丢一次）

    # -- 工具
    def _eps(self, obs, tag):
        return self.p["eps"] > 0 and u01(self.seed, obs.get("step"), tag) < self.p["eps"]

    def _eps_choice(self, obs, tag, items):
        i = int(u01(self.seed, obs.get("step"), tag + ":pick") * len(items))
        self.stats[f"eps:{tag}"] += 1
        return items[min(i, len(items) - 1)]

    def score(self, card, obs):
        return card_score(card, deck_of(obs), act_index(obs), self.p, self.cat, self.empirical)

    @staticmethod
    def _argmax(items, key):
        """items 已按合法动作下标排序；同分取下标最小。"""
        best, bs = None, None
        for it in items:
            s = key(it)
            if bs is None or s > bs:
                best, bs = it, s
        return best, bs

    # -- 入口
    def act(self, resp, peek=None):
        obs = resp["observation"]
        legal = resp["legal_actions"]
        screen = resp["screen"]
        if not legal:
            raise RuntimeError(f"界面 {screen} 没有合法动作")
        by = collections.defaultdict(list)
        for a in legal:
            by[a["kind"]].append(a)
        # 通用防死循环：同一层里同一个（界面, 合法动作集合）反复出现很多次时，轮换着选（计数）
        sig = ((obs.get("run") or {}).get("floor"), screen, tuple(a["key"] for a in legal))
        self.seen[sig] += 1
        if self.seen[sig] > LOOP_CAP:
            self.stats[f"fallback:loop_break:{screen}"] += 1
            return legal[self.seen[sig] % len(legal)]["key"]
        h = getattr(self, "_s_" + screen, None)
        if h is None:
            self.stats[f"fallback:screen:{screen}"] += 1
            return legal[0]["key"]
        key = h(obs, legal, by, peek)
        if key is None:
            self.stats[f"fallback:{screen}:first"] += 1
            key = legal[0]["key"]
        return key

    # -- 地图
    def _s_map(self, obs, legal, by, peek):
        acts = by.get("map") or []
        if not acts:
            return None
        if len(acts) > 1 and self._eps(obs, "map"):
            return self._eps_choice(obs, "map", acts)["key"]
        unk = collections.Counter()
        sc = route_scores(obs, [f"{a['col']},{a['row']}" for a in acts], self.p, unk)
        for t, n in unk.items():
            self.stats[f"fallback:map_type:{t}"] += n
        best, _ = self._argmax(acts, lambda a: sc[f"{a['col']},{a['row']}"])
        return best["key"]

    # -- 卡牌奖励
    def _s_card_reward(self, obs, legal, by, peek):
        cards = (obs.get("screen") or {}).get("cards") or []
        picks = [a for a in by.get("card_reward_pick", []) if a["index"] < len(cards)]
        skip = [a for a in by.get("card_reward_alt", []) if a.get("option") == "Skip"]
        if not picks:
            self.stats["fallback:card_reward:no_pick"] += 1
            return (skip or legal)[0]["key"]
        if self._eps(obs, "card_reward"):
            return self._eps_choice(obs, "card_reward", picks + skip)["key"]
        best, bs = self._argmax(picks, lambda a: self.score(cards[a["index"]], obs))
        act = act_index(obs)
        if self.forced_card:
            self.forced_card = False
            return best["key"]
        if bs >= self.p["skip_thresh"][act] or (len(deck_of(obs)) <= 12 and bs >= 0.8):
            return best["key"]
        if skip:
            self.card_skipped.add(self._pending_card_reward)
            return skip[0]["key"]
        return best["key"]

    _pending_card_reward = None

    # -- 奖励组
    def _reward_cands(self, obs, by, count=True):
        """奖励组里底座还会去领的 reward_take（跳过过的卡牌奖励除外）与跳过过的卡牌奖励。count：是否给「其它奖励」计数。"""
        scr = obs.get("screen") or {}
        rewards = scr.get("rewards") or []
        floor = (obs.get("run") or {}).get("floor")
        cands = []
        skipped_left = []
        for a in by.get("reward_take", []):
            kind = a.get("rewardKind")
            if kind == "card":
                r = rewards[a["index"]] if a["index"] < len(rewards) else {}
                sig = (floor, scr.get("depth"), a["index"], tuple(c.get("id") for c in r.get("cards") or []))
                if sig in self.card_skipped:
                    skipped_left.append((a, sig))
                    continue
                a = dict(a, _sig=sig)
            elif kind not in REWARD_ORDER and count:
                self.stats[f"other_reward:{kind}"] += 1
            cands.append(a)
        return cands, skipped_left

    def _s_rewards(self, obs, legal, by, peek):
        rewards = (obs.get("screen") or {}).get("rewards") or []
        cands, skipped_left = self._reward_cands(obs, by)
        if cands:
            # min 稳定：同类取下标最小；药水之间先领价值高的
            best = min(cands, key=lambda a: (REWARD_ORDER.get(a.get("rewardKind"), 4),
                                             -self.cat.potion_value(reward_potion(rewards, a)) if a.get("rewardKind") == "potion" else 0))
            if best.get("rewardKind") == "card":
                self._pending_card_reward = best["_sig"]
            return best["key"]
        disc = by.get("potion_discard") or []
        swap = self._potion_swap(obs, disc)
        if swap:
            return swap
        if disc and self._eps(obs, "potion_discard"):
            return self._eps_choice(obs, "potion_discard", disc)["key"]
        if by.get("reward_proceed"):
            return by["reward_proceed"][0]["key"]
        if skipped_left:
            # 不许跳过的奖励组里只剩跳过过的卡牌奖励：只能再打开并选一张（兜底）
            self.stats["fallback:rewards:forced_card"] += 1
            self.forced_card = True
            self._pending_card_reward = skipped_left[0][1]
            return skipped_left[0][0]["key"]
        return None

    def potion_pending(self, obs):
        """没领、也还没为之丢过药（potion_swapped）的药水奖励，按价值从高到低（同分按奖励下标、关联子下标）。
        每项 {i, j（关联组子下标，普通奖励 None）, potion, value, sig}。"""
        rewards = (obs.get("screen") or {}).get("rewards") or []
        slots = tuple((obs.get("player") or {}).get("potionSlots") or [])
        floor = (obs.get("run") or {}).get("floor")
        depth = (obs.get("screen") or {}).get("depth")
        pend = []
        for i, r in enumerate(rewards):
            if r.get("taken"):
                continue
            kids = [(None, r)] if r.get("kind") == "potion" else \
                list(enumerate(r.get("rewards") or [])) if r.get("kind") == "linked" else []
            for j, x in kids:
                if x.get("kind") == "potion" and x.get("potion"):
                    sig = (floor, depth, i, j, x["potion"], slots)
                    if sig not in self.potion_swapped:
                        pend.append({"i": i, "j": j, "potion": x["potion"], "value": self.cat.potion_value(x["potion"]), "sig": sig})
        pend.sort(key=lambda d: (-d["value"], d["i"], -1 if d["j"] is None else d["j"]))
        return pend

    def potion_point(self, resp):
        """药水取舍的决策点：奖励界面、外壳给了 potion_discard（栏满且有药水奖励被挡）、底座已经领完其它能领的奖励
        （剩下的只有跳过过的卡牌奖励）、有 reward_proceed、还有没为之丢过药的药水奖励。是 → 返回 potion_pending 的列表，否则 None。
        不改任何状态（策略网络在这里替底座做决定）。"""
        if resp.get("screen") != "rewards":
            return None
        by = collections.defaultdict(list)
        for a in resp.get("legal_actions") or []:
            by[a["kind"]].append(a)
        if not by.get("potion_discard") or not by.get("reward_proceed"):
            return None
        cands, _ = self._reward_cands(resp["observation"], by, count=False)
        if cands:
            return None
        return self.potion_pending(resp["observation"]) or None

    def _potion_swap(self, obs, disc):
        """药水栏满（外壳给了 potion_discard）时：没领的药水奖励里价值最高的那瓶严格好过手上最差的那瓶，就先丢最差的。
        丢完下一步栏里有空位，药水奖励的 reward_take 会出现，按价值从高到低领。每个奖励在同一药水栏状态下只丢一次。"""
        if not disc:
            return None
        pend = self.potion_pending(obs)
        if not pend:
            return None
        best = pend[0]
        worst = min(disc, key=lambda a: (self.cat.potion_value(a.get("potion")), a.get("slot", 0)))
        if best["value"] <= self.cat.potion_value(worst.get("potion")):
            return None
        self.potion_swapped.add(best["sig"])
        self.stats["potion_swap"] += 1
        return worst["key"]

    # -- 商店 / 假商人
    def _shop(self, obs, legal, buys, leave_key, kind_of, card_of):
        p = obs.get("player") or {}
        deck = deck_of(obs)
        act = act_index(obs)
        # 1. 删牌
        rem = [a for a in buys if kind_of(a) == "card_removal"]
        mode = self.p["shop_removal"]
        has_junk = any(c.get("type") in ("Curse",) or c.get("rarity") in ("Basic", "Curse") for c in deck)
        if rem and mode != "off" and has_junk and (mode == "always" or len(deck) >= 12):
            return rem[0]["key"]
        # 2. 遗物：稀有 > 罕见 > 普通 > 商店
        rel = [a for a in buys if kind_of(a) == "relic"]
        if rel:
            def rk(a):
                r = self.cat.relic_rarity(a.get("item"))
                if r not in RELIC_RANK:
                    self.stats[f"shop_relic_rarity:{r}"] += 1
                return RELIC_RANK.get(r, 4)
            return min(rel, key=rk)["key"]
        # 3. 药水：有空槽（合法动作已保证）且药水 < 2 或 3 层内有精英 / 首领时买最便宜的
        pots = [a for a in buys if kind_of(a) == "potion"]
        npot = sum(1 for x in p.get("potionSlots") or [] if x)
        if pots and (npot < 2 or danger_within(obs, 3)):
            return min(pots, key=lambda a: a.get("cost") or 0)["key"]
        # 4. 卡牌：只买高分卡
        cards = [(a, card_of(a)) for a in buys if kind_of(a) == "card"]
        cards = [(a, c) for a, c in cards if c]
        if cards:
            best, bs = self._argmax(cards, lambda t: self.score(t[1], obs))
            if bs >= self.p["skip_thresh"][act] + 1.2:
                return best[0]["key"]
        for a in buys:
            if kind_of(a) not in ("card_removal", "relic", "potion", "card"):
                self.stats[f"shop_unknown_kind:{kind_of(a)}"] += 1
        return leave_key

    def _s_shop(self, obs, legal, by, peek):
        shelf = {e["entry"]: e for e in (obs.get("screen") or {}).get("shop") or []}
        return self._shop(obs, legal, by.get("shop_buy", []), "shop:leave", lambda a: a.get("entryKind"),
                          lambda a: (shelf.get(a["entry"]) or {}).get("card"))

    def _s_fake_merchant(self, obs, legal, by, peek):
        shelf = {e["entry"]: e for e in (obs.get("screen") or {}).get("shop") or []}
        return self._shop(obs, legal, by.get("fake_merchant_buy", []), "fake_merchant:leave",
                          lambda a: (shelf.get(a["entry"]) or {}).get("kind"),
                          lambda a: (shelf.get(a["entry"]) or {}).get("card"))

    # -- 休息处
    def _s_rest_site(self, obs, legal, by, peek):
        if by.get("rest_leave"):
            return by["rest_leave"][0]["key"]
        opts = {a["optionId"]: a for a in by.get("rest", [])}
        if not opts:
            return None
        p = obs.get("player") or {}
        hp_ratio = (p.get("hp") or 0) / max(1, p.get("maxHp") or 1)
        thr = self.p["rest_hp_boss"] if boss_next(obs) else self.p["rest_hp"]
        if len(opts) > 1 and self._eps(obs, "rest"):
            return self._eps_choice(obs, "rest", list(opts.values()))["key"]
        if hp_ratio < thr:
            for o in ("HEAL", "MEND"):
                if o in opts:
                    return opts[o]["key"]
        sp = self.p["rest_special"]
        if sp and sp in opts and hp_ratio >= self.p["rest_hp"]:
            return opts[sp]["key"]
        if "SMITH" in opts:
            return opts["SMITH"]["key"]
        if "HEAL" in opts:
            return opts["HEAL"]["key"]
        self.stats["fallback:rest:other_option"] += 1
        return by["rest"][0]["key"]

    # -- 宝箱
    def _s_treasure(self, obs, legal, by, peek):
        for k in ("treasure_open", "treasure_pick", "treasure_skip"):
            if by.get(k):
                return by[k][0]["key"]
        return None

    # -- 事件
    def _s_event(self, obs, legal, by, peek):
        ev = by.get("event") or []
        if not ev:
            return None
        ok = [a for a in ev if a.get("textKey") not in SHELL_BROKEN_EVENT_OPTIONS]
        if ok and len(ok) < len(ev):
            self.stats["shell_workaround:event_option"] += len(ev) - len(ok)
            ev = ok
        if len(ev) == 1:
            return ev[0]["key"]
        scr = obs.get("screen") or {}
        floor = (obs.get("run") or {}).get("floor")
        self.event_steps[(floor, scr.get("event"))] += 1
        p = obs.get("player") or {}
        hp_ratio = (p.get("hp") or 0) / max(1, p.get("maxHp") or 1)
        capped = self.event_steps[(floor, scr.get("event"))] > EVENT_STEP_CAP
        if capped:
            self.stats["fallback:event:step_cap"] += 1
        res = None
        if peek is not None:
            try:
                r = peek([{"kind": "event_options"}])
                res = {o["action"]: o for o in r["results"][0]["options"]}
            except Exception as e:  # peek_unsupported（本房间打过战斗）等
                self.stats[f"event_peek_failed:{getattr(e, 'code', type(e).__name__)}"] += 1
        if res is None:
            # 兜底：没有试走结果时选「继续」类，否则选最后一个可选项（通常是离开 / 最保守）
            self.stats["fallback:event:no_peek"] += 1
            pro = [a for a in ev if a.get("proceed")]
            return (pro or ev[-1:])[0]["key"]
        return self.choose_event(obs, ev, res, hp_ratio, capped)

    def choose_event(self, obs, ev, res, hp_ratio, capped=False):
        """事件打分 + 防自杀护栏（EpsilonExplore 同样遵守）。res: {动作键: peek 结果项}。"""
        rows = []
        for a in ev:
            o = res.get(a["key"])
            if o is None:
                self.stats["event_option_not_peeked"] += 1
                o = {}
            rows.append((a, o))
        safe = [(a, o) for a, o in rows if o and not event_banned(o)]
        safer = [(a, o) for a, o in safe if not event_low(o)]
        if safer:
            pool = safer
        elif safe:
            pool = safe
        else:
            # 全部会死 / 未试走：取试走后生命最高的（护栏兜底）
            self.stats["event_guard:all_banned"] += 1
            return max(rows, key=lambda t: ((t[1].get("after") or {}).get("hp") or -1))[0]["key"]
        if len(pool) < len(rows):
            self.stats["event_guard:filtered"] += len(rows) - len(pool)
        if capped:
            # 防死循环：同一个事件里已经走了很多步（反复可选的赌博类选项），在安全项里只选「继续」类或最后一项
            pro = [t for t in pool if t[0].get("proceed")]
            return (pro or pool[-1:])[0][0]["key"]
        if len(pool) > 1 and self._eps(obs, "event"):
            return self._eps_choice(obs, "event", pool)[0]["key"]
        best, _ = self._argmax(pool, lambda t: event_option_score(t[1], self.cat, hp_ratio))
        return best[0]["key"]

    # -- 选牌
    def _s_card_select(self, obs, legal, by, peek):
        scr = obs.get("screen") or {}
        opts = scr.get("options") or []
        ctx = scr.get("context") or {}
        pol, covered = select_polarity(ctx)
        if not covered:
            self.stats[f"select_generic:{ctx.get('kind')}:{pol}"] += 1
        if scr.get("inCombat"):
            self.stats["select_in_combat"] += 1
        kind = ctx.get("kind")

        def key_of(a):
            c = opts[a["index"]] if a["index"] < len(opts) else {}
            s = self.score(c, obs)
            if pol == "neg":
                cid = (c.get("id") or "").upper()
                cls = 0 if c.get("type") in ("Curse", "Status") else (
                    1 if c.get("rarity") == "Basic" and ("STRIKE" in cid or "DEFEND" in cid) else 2)
                return (-cls, -s)          # 越大越想选：诅咒 > 基础打击 / 防御 > 最低分
            if kind in ("FromDeckForUpgrade", "FromHandForUpgrade"):
                up = 1 if (c.get("upgrades") or 0) == 0 else 0
                nb = 1 if c.get("rarity") != "Basic" else 0
                return (up, nb, s)
            return (0, 0, s)

        mn, mx = scr.get("min") or 0, scr.get("max") or 0
        if pol == "neg":
            target = max(mn, 1) if kind in ("FromDeckForRemoval", "FromDeckForTransformation") else mn
        else:
            target = mx
        picks = by.get("card_select_pick") or []
        none = by.get("card_select_none") or []
        if picks:   # 最多 1 张
            if target == 0 and none:
                return none[0]["key"]
            if (pol == "pos" and none and kind in ACQUIRE_KINDS
                    and all(self.score(opts[a["index"]], obs) < 0 for a in picks if a["index"] < len(opts))):
                return none[0]["key"]
            if pol == "pos" and len(picks) > 1 and self._eps(obs, "select"):
                return self._eps_choice(obs, "select", picks)["key"]
            return self._argmax(picks, key_of)[0]["key"]
        adds = by.get("card_select_add") or []
        conf = by.get("card_select_confirm") or []
        chosen = len(scr.get("chosen") or [])
        if adds and chosen < max(target, mn):
            return self._argmax(adds, key_of)[0]["key"]
        if conf:
            return conf[0]["key"]
        if adds:
            return self._argmax(adds, key_of)[0]["key"]
        if none:
            return none[0]["key"]
        return None

    # -- 三选一卡包
    def _s_choose_bundle(self, obs, legal, by, peek):
        bundles = (obs.get("screen") or {}).get("bundles") or []
        picks = [a for a in by.get("bundle_pick", []) if a["index"] < len(bundles)]
        skip = by.get("bundle_skip") or []
        if not picks:
            return (skip or legal)[0]["key"]
        if len(picks) > 1 and self._eps(obs, "bundle"):
            return self._eps_choice(obs, "bundle", picks)["key"]
        best, bs = self._argmax(picks, lambda a: sum(self.score(c, obs) for c in bundles[a["index"]]))
        if bs >= self.p["skip_thresh"][act_index(obs)] or not skip:
            return best["key"]
        return skip[0]["key"]

    # -- Crystal Sphere
    def _s_crystal_sphere(self, obs, legal, by, peek):
        scr = obs.get("screen") or {}
        if scr.get("tool") != "Big":
            for a in by.get("crystal_tool", []):
                if a.get("tool") == "Big":
                    return a["key"]
        clicks = by.get("crystal_click") or []
        if not clicks:
            return None
        grid = scr.get("hiddenGrid") or []
        h = len(grid) or 1
        w = len(grid[0]) if grid else 1
        cx, cy = (w - 1) / 2, (h - 1) / 2
        return min(clicks, key=lambda a: ((a["x"] - cx) ** 2 + (a["y"] - cy) ** 2, a["x"], a["y"]))["key"]


def make_policy(name, catalog=None, seed="", empirical=None):
    """按名字造策略：simple（对照）、四种启发式之一，或「底层策略@扰动概率」（见 policy_params）。"""
    if name in ("simple", "simple-v1"):
        from .simple import SimplePolicy
        return SimplePolicy()
    if name.startswith("Neural:"):
        from .neural import NeuralPolicy      # 策略头采样（Neural:<模型>@tau=..#s=K，见 policies/neural.py）
        return NeuralPolicy(name, catalog, seed=seed, empirical=empirical)
    return HeuristicPolicy(name, catalog, seed=seed, empirical=empirical)
