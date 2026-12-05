"""房内多步展开（规格第 2.3 节）：在一个外壳进程里，从父节点的快照出发走一个房间，在白名单分叉界面上展开成至多
max_room_children 个叶子（停在地图界面或整局结束）。

一个任务 = (父节点, 地图动作)。分支由「第几个分叉界面选第几个候选」的元组表示：
- 每条分支都从房间起点（槽位 r0 或 reset）完整重走；分叉界面按元组取候选，元组走完之后在还有名额时取第 1 个候选、
  其余候选压进队列（先进先出），没名额时按缺省策略走单一动作。
- 状态相同 → 候选相同，所以重走得到同一条路；战斗靠同战缓存（cached_route）不重解。
- 非分叉界面用启发式 Balanced（policies/heuristic.py，只读复用，每条分支一个新实例）。
"""
import collections

from .oracle_tel import combat_record
from ..host_client.client import ShellError
from ..policies.heuristic import HeuristicPolicy, PARAMS, event_banned, event_option_score
from .scoring import ENCHANT_BONUS, card_val, combat_cache_key, rank_map_options

MAX_ROOM_STEPS = 400
REST_HEAL_BELOW = 0.85      # 休息处：生命比例低于它才把「回血」放进分叉候选（命令行 --rest-heal-below）
SHOP_MODES = ("legacy", "remove-then-buy", "three-way")
SHOP_MODE = "legacy"        # 商店宏策略（命令行 --shop-mode / --shop-remove-then-buy），见 strategy_action
CARD_FORK_TOP = 2           # 卡牌奖励：按 card_val 取前几张牌进分叉候选（命令行 --card-fork-top）


import os as _os
_DEBUG_KEYS = bool(_os.environ.get("LAPLACE_BEAM_DEBUG_KEYS"))
_seen_keys = {}


def _debug_key(task, leaf_no, k, key, obs):
    import json
    tag = (task["depth"], task["idx"], k)
    if tag in _seen_keys and _seen_keys[tag][0] != key:
        d = task.get("repro_dir")
        _os.makedirs(d, exist_ok=True)
        with open(_os.path.join(d, f"keydiff-d{task['depth']}-t{task['idx']}-l{leaf_no}.json"), "w") as f:
            json.dump({"a": _seen_keys[tag][1], "b": obs}, f)
    _seen_keys.setdefault(tag, (key, obs))


class _LeafDone(Exception):
    pass


def _dump_repro(task, cls, resp):
    d = task.get("repro_dir")
    if not d:
        return
    import json, os
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"beam-{cls}-d{task['depth']}-t{task['idx']}.json"), "w") as f:
        json.dump({"class": cls, "map_key": task.get("map_key"), "data": task.get("data"), "reset": task.get("reset"),
                   "after": resp.get("observation")}, f, ensure_ascii=False)


class RoomCfg:
    def __init__(self, max_room_children=3, card_reward_fork=True, event_cap=2, preset="auto", map_limit=3,
                 game_mode="Standard", rest_heal_below=REST_HEAL_BELOW, card_fork_top=CARD_FORK_TOP,
                 enchant_bonus=ENCHANT_BONUS, card_fork_keep_skip=False, shop_mode=SHOP_MODE, rest_heal_mid=None,
                 rest_heal_preboss=None, policy_prior=None, policy_topk=2, policy_actor=None, policy_gate=None,
                 policy_kmax=2, policy_gate_act3=0.30, policy_gate_ratio=None):
        self.max_room_children = max_room_children
        self.card_reward_fork = card_reward_fork
        self.event_cap = event_cap
        self.preset = preset
        self.map_limit = map_limit
        self.game_mode = game_mode
        self.rest_heal_below = rest_heal_below
        self.card_fork_top = card_fork_top
        self.enchant_bonus = enchant_bonus
        self.card_fork_keep_skip = card_fork_keep_skip
        self.shop_mode = shop_mode
        self.rest_heal_mid = rest_heal_mid          # --rest-heal-mid：幕中篝火的回血门槛（给了就覆盖 rest_heal_below）
        self.rest_heal_preboss = rest_heal_preboss  # --rest-heal-preboss：离本幕首领不超过 2 层的篝火
        self.policy_prior = policy_prior            # --policy-prior：策略头导出前缀（缺省 None = 关），见 search/policy_prior.py
        self.policy_topk = policy_topk              # --policy-topk：卡牌奖励按策略概率展开前 K 个
        # --policy-actor / --policy-gate（缺省关），见 search/policy_actor.py。只在打开时写进 __dict__，缺省时 to_dict 与以前相同
        if policy_actor:
            self.policy_actor = policy_actor
            self.policy_gate = policy_gate
            self.policy_kmax = policy_kmax
            self.policy_gate_act3 = policy_gate_act3
            self.policy_gate_ratio = policy_gate_ratio

    def to_dict(self):
        return dict(self.__dict__)


# ---------------------------------------------------------------- 分叉候选（白名单）

def _by(legal):
    by = collections.defaultdict(list)
    for a in legal:
        by[a["kind"]].append(a)
    return by


def _hp_frac(obs):
    p = obs.get("player") or {}
    return (p.get("hp") or 0) / max(1, p.get("maxHp") or 1)


PREBOSS_STEPS = 2


def steps_to_boss(obs):
    """地图上从当前格到本幕首领格的最短步数（沿 children）；取不到返回 None。"""
    mp = obs.get("map") or {}
    boss, cur = mp.get("boss"), mp.get("current")
    if not boss or not cur:
        return None
    kids = {f"{n['col']},{n['row']}": n.get("children") or [] for n in mp.get("nodes") or []}
    frontier, seen, d = [cur], {cur}, 0
    while frontier and d < 30:
        if boss in frontier:
            return d
        nxt = []
        for k in frontier:
            for ch in kids.get(k, []):
                if ch not in seen:
                    seen.add(ch)
                    nxt.append(ch)
        frontier, d = nxt, d + 1
    return None


def rest_threshold(obs, cfg):
    """本篝火的回血门槛：--rest-heal-preboss（离本幕首领不超过 2 层）/ --rest-heal-mid（其余）给了就覆盖 --rest-heal-below。"""
    mid, pre = getattr(cfg, "rest_heal_mid", None), getattr(cfg, "rest_heal_preboss", None)
    if mid is None and pre is None:
        return cfg.rest_heal_below
    d = steps_to_boss(obs)
    if d is not None and d <= PREBOSS_STEPS:
        return pre if pre is not None else cfg.rest_heal_below
    return mid if mid is not None else cfg.rest_heal_below


def upgradable(obs, cat):
    for c in (obs.get("player") or {}).get("deck") or []:
        if c.get("type") in ("Curse", "Status"):
            continue
        m = cat.cards.get(c.get("id")) or {}
        try:
            mx = int(m.get("maxUpgrades") or 0)
        except ValueError:
            mx = 0
        if (c.get("upgrades") or 0) < mx:
            return True
    return False


def shop_remove_action(resp, buy_kind):
    """宏策略 ②：买得起删牌且牌组有诅咒 / 基础牌就删，否则直接离开。"""
    obs = resp["observation"]
    by = _by(resp["legal_actions"])
    leave = _shop_leave(buy_kind)
    deck = (obs.get("player") or {}).get("deck") or []
    junk = any(c.get("type") in ("Curse", "Status") or c.get("rarity") == "Basic" for c in deck)
    shelf = {e.get("entry"): e for e in (obs.get("screen") or {}).get("shop") or []}
    for a in by.get(buy_kind, []):
        kind = a.get("entryKind") or (shelf.get(a.get("entry")) or {}).get("kind")
        if kind == "card_removal" and junk:
            return a["key"]
    return leave


class Branch:
    """一条分支的运行状态（每条分支从房间起点重走时新建）。"""

    def __init__(self, hcat, seed, shop_mode=SHOP_MODE):
        self.shop_mode = shop_mode
        self.pol = HeuristicPolicy("Balanced", hcat, seed=seed)
        self.pol_buy = HeuristicPolicy("Balanced", self.pol.cat, seed=seed,
                                       params=dict(PARAMS["Balanced"], shop_removal="off"))
        self.shop_strategy = None
        self.shop_seen = False
        self.event_seen = False
        self.fork_log = []
        self.tel_records = None    # --policy-prior：当前步之前的战斗记录（父节点 tel + 本房间已打的战斗），expand_task 维护
        self.actor = None          # --policy-actor：本分支的策略状态（NeuralPolicy，从父节点深拷贝），br.pol 换成它的底座


def _prior(cfg, cat):
    """开了 --policy-prior 才 import 与加载；关着时返回 None（缺省路径不碰任何东西）。"""
    path = getattr(cfg, "policy_prior", None)
    if not path:
        return None
    from .policy_prior import get_prior
    return get_prior(path, getattr(cat, "raw", None))


def fork_cap(screen, cfg, cap):
    """本分叉点生效的房内叶子上限。--card-fork-keep-skip 打开时，只对卡牌奖励把上限临时放到 max(原上限, K+1)，
    让 [牌1..牌K, 跳过] 都能展开；其它分叉照旧用原上限。"""
    if getattr(cfg, "card_fork_keep_skip", False) and screen == "card_reward":
        return max(cap, cfg.card_fork_top + 1)
    return cap


def siblings_to_push(n_cands, used, cap):
    """取第 1 个候选时要压进队列的兄弟候选下标：used = 已有叶子 + 队列长度，压到 used + 已压 + 1 达到 cap 为止。"""
    out = []
    for j in range(1, n_cands):
        if used + len(out) + 1 >= cap:
            break
        out.append(j)
    return out


def fork_candidates(resp, br, cfg, cat, peek):
    """白名单分叉界面的候选 [(标签, 动作键或宏策略名, 启发式打分或 None)]（确定性排序）；不是分叉界面或只有一个候选时返回 []。
    有副作用：记下「本房第一个商店 / 事件界面已经看过」（之后的页不再分叉）。"""
    screen = resp["screen"]
    obs = resp["observation"]
    legal = resp["legal_actions"]
    by = _by(legal)
    scr = obs.get("screen") or {}
    prior = _prior(cfg, cat)
    if screen == "card_reward":
        if not cfg.card_reward_fork or br.pol.forced_card:
            return []
        cards = scr.get("cards") or []
        picks = [a for a in by.get("card_reward_pick", []) if a["index"] < len(cards)]
        eb = cfg.enchant_bonus
        picks = sorted(picks, key=lambda a: (-card_val(cards[a["index"]], cat, enchant_bonus=eb), a["index"]))
        picks = picks[:cfg.card_fork_top]
        out = [("pick", a["key"], round(card_val(cards[a["index"]], cat, enchant_bonus=eb), 4)) for a in picks]
        out += [("skip", a["key"], None) for a in by.get("card_reward_alt", []) if a.get("option") == "Skip"][:1]
        if prior is not None:
            # --policy-prior：候选换成策略概率前 K 个规范化动作（「跳过」在前 K 内也展开）；失败退回上面的 card_val 排序
            from .policy_prior import card_reward_candidates
            pc = card_reward_candidates(prior, resp, cfg.policy_topk, br.tel_records)
            if pc is not None:
                prior.mark_changed("card_reward", [c[1] for c in pc] != [c[1] for c in out])
                return pc if len(pc) >= 2 else []
        return out if len(out) >= 2 else []
    if screen == "rest_site":
        if by.get("rest_leave"):
            return []
        opts = collections.OrderedDict((a["optionId"], a) for a in by.get("rest", []))
        hp = _hp_frac(obs)
        out = []
        if hp < rest_threshold(obs, cfg) and "HEAL" in opts:
            out.append(("HEAL", opts["HEAL"]["key"], None))
        if "SMITH" in opts and upgradable(obs, cat):
            out.append(("SMITH", opts["SMITH"]["key"], None))
        if hp >= 0.85:      # 特殊选项的门槛固定 0.85，不随 rest_heal_below 变
            special = [o for o in opts if o not in ("HEAL", "SMITH")]
            if special:
                out.append((special[0], opts[special[0]]["key"], None))
        if prior is not None and len(out) >= 2:
            from .policy_prior import reorder_by_prob
            ro = reorder_by_prob(prior, resp, out, lambda c: c[1], br.tel_records)
            if ro is not None:
                prior.mark_changed("rest_site", [c[1] for c in ro[:2]] != [c[1] for c in out[:2]])
                out = ro
        return out[:2] if len(out) >= 2 else []
    if screen in ("shop", "fake_merchant"):
        if br.shop_seen:
            return []
        br.shop_seen = True
        buy_kind = "shop_buy" if screen == "shop" else "fake_merchant_buy"
        a1 = br.pol_buy.act(resp, peek=peek)
        a2 = shop_remove_action(resp, buy_kind)
        leave = _shop_leave(buy_kind)
        if br.shop_mode != "legacy" and a2 == leave:
            a2 = a1                    # 删不了：「先删后买」就是「只买」
        if a1 == a2:
            return []
        out = [("buy", "@shop:buy", None), ("remove", "@shop:remove", None)]
        if br.shop_mode == "three-way" and a1 != leave:
            out.append(("buy_remove", "@shop:buy_remove", None))   # 先买后删：只在「能删」且「先买会买东西」时与前两条不同
        return out
    if screen == "event":
        if br.event_seen:
            return []
        br.event_seen = True
        ev = by.get("event") or []
        if len(ev) < 2:
            return []
        try:
            r = peek([{"kind": "event_options"}])
            res = {o["action"]: o for o in r["results"][0]["options"]}
        except ShellError:
            return []
        hp = _hp_frac(obs)
        rows = [(a, res.get(a["key"])) for a in ev]
        safe = [(a, o) for a, o in rows if o and not event_banned(o)]
        safe = sorted(safe, key=lambda t: (-event_option_score(t[1], br.pol.cat, hp), t[0].get("option", 0)))
        if prior is not None and len(safe) >= 2:
            from .policy_prior import reorder_by_prob
            ro = reorder_by_prob(prior, resp, safe, lambda t: t[0]["key"], br.tel_records)
            if ro is not None:
                prior.mark_changed("event", [t[0]["key"] for t in ro[:cfg.event_cap]] != [t[0]["key"] for t in safe[:cfg.event_cap]])
                safe = ro
        out = [("event", a["key"], round(event_option_score(o, br.pol.cat, hp), 4)) for a, o in safe[:cfg.event_cap]]
        return out if len(out) >= 2 else []
    if screen == "choose_bundle":
        bundles = scr.get("bundles") or []
        picks = [a for a in by.get("bundle_pick", []) if a["index"] < len(bundles)]
        eb = cfg.enchant_bonus
        picks = sorted(picks, key=lambda a: (-sum(card_val(c, cat, enchant_bonus=eb) for c in bundles[a["index"]]), a["index"]))
        out = [("bundle", a["key"], round(sum(card_val(c, cat, enchant_bonus=eb) for c in bundles[a["index"]]), 4))
               for a in picks[:2]]
        if len(out) < 2:
            out += [("skip", a["key"], None) for a in by.get("bundle_skip", [])][:1]
        return out if len(out) >= 2 else []
    if screen == "card_select" and scr.get("inCombat"):
        picks = by.get("card_select_pick") or []
        out = [("pick", a["key"], None) for a in picks[:2]]
        return out if len(out) >= 2 else []
    return []


def forced_rest_smith(resp, cfg, cat):
    """--rest-heal-below 取非缺省值时：休息处生命比例不低于阈值、可以锻造、且没有形成分叉时，直接锻造（不交给启发式，
    免得启发式按它自己的回血阈值回血）。缺省阈值、没有可锻造的牌、已离开休息处时返回 None（照旧）。"""
    tiered = getattr(cfg, "rest_heal_mid", None) is not None or getattr(cfg, "rest_heal_preboss", None) is not None
    if (cfg.rest_heal_below == REST_HEAL_BELOW and not tiered) or resp["screen"] != "rest_site":
        return None
    by = _by(resp["legal_actions"])
    if by.get("rest_leave"):
        return None
    opts = {a["optionId"]: a for a in by.get("rest", [])}
    obs = resp["observation"]
    if "SMITH" in opts and _hp_frac(obs) >= rest_threshold(obs, cfg) and upgradable(obs, cat):
        return opts["SMITH"]["key"]
    return None


def default_action(resp, br, peek):
    """非分叉界面（或分叉名额用完）的单一动作。"""
    screen = resp["screen"]
    if br.shop_strategy and screen in ("shop", "fake_merchant"):
        return strategy_action(resp, br, peek)
    return br.pol.act(resp, peek=peek)


def _shop_leave(buy_kind):
    return "shop:leave" if buy_kind == "shop_buy" else "fake_merchant:leave"


def strategy_action(resp, br, peek):
    """商店宏策略的单步动作。buy：交给 pol_buy（Balanced、不删牌）。remove：legacy = 能删就删、否则离开（删完一张就走）；
    remove-then-buy / three-way = 能删就先删一张，之后交给 pol_buy 继续买、它要离开时才离开。
    buy_remove（three-way 才有）：先交给 pol_buy 买到它要离开，再能删就删一张，然后离开。"""
    screen = resp["screen"]
    buy_kind = "shop_buy" if screen == "shop" else "fake_merchant_buy"
    leave = _shop_leave(buy_kind)
    if br.shop_strategy == "buy":
        return br.pol_buy.act(resp, peek=peek)
    if br.shop_strategy == "buy_remove":
        a = br.pol_buy.act(resp, peek=peek)
        return shop_remove_action(resp, buy_kind) if a == leave else a
    a = shop_remove_action(resp, buy_kind)
    if a == leave and br.shop_mode != "legacy":
        return br.pol_buy.act(resp, peek=peek)
    return a


# ---------------------------------------------------------------- 一个任务

def _actor_step(PA, resp, br, peek, pick, cands, gated, pol_steps):
    """--policy-actor 下的单步动作：分叉选中的候选 / 名额用完时的门控第一名经策略状态强制走（策略状态照常更新），
    其余取策略最大（底座界面交给策略自带的底座）。未开门控时商店仍按旧宏策略分叉（@shop:*，之后各步走宏策略）。"""
    screen = resp["screen"]
    want = None
    if pick is not None:
        val = pick[1]
        if val.startswith("@shop:"):
            br.shop_strategy = val.split(":", 1)[1]
            return strategy_action(resp, br, peek)
        want = val
    elif gated and cands:
        want = cands[0][1]      # 名额用完：门控候选第一名（= 策略最大；事件的策略最大是自杀项时为概率最高的安全项）
    elif br.shop_strategy and screen in ("shop", "fake_merchant"):
        return strategy_action(resp, br, peek)
    if want is not None and not PA.can_force(resp, want):
        # 底座界面上的分叉（choose_bundle、战斗内选牌）：照分叉走，不经策略
        if screen == "card_reward" and pick is not None and pick[0] == "skip":
            br.pol.card_skipped.add(br.pol._pending_card_reward)
        return want
    key, info = PA.act(br.actor, resp, want=want)
    if info is not None:
        pol_steps.append(info)
    return key


def merge_entry(ent, route, root0, cid):
    """把一条新解出的路线并进缓存条目（不改原条目）：segments 按根指纹去重追加，cids 记每个开战根对应的战斗编号。"""
    if ent is None:
        return {"route": {"policySha": route.get("policySha"), "segments": list(route.get("segments") or [])}, "cids": {root0: cid}}
    have = {sg.get("rootSha") for sg in ent["route"]["segments"]}
    segs = list(ent["route"]["segments"]) + [sg for sg in route.get("segments") or [] if sg.get("rootSha") not in have]
    cids = dict(ent["cids"])
    cids.setdefault(root0, cid)
    return {"route": {"policySha": ent["route"].get("policySha"), "segments": segs}, "cids": cids}


def expand_task(sh, task, cache_ro, cat, hcat, cfg):
    """task：{idx, depth, kind: root|room, reset? | data?, map_key?, run_id, seed}。cache_ro：层初的同战缓存（只读）。
    返回 {idx, leaves:[…], new_cache:{键: {route, cid}}, solves, hits, rejected}。"""
    idx, depth = task["idx"], task["depth"]
    local = {}                 # 本任务新解出的路线（任务内后续分支可用；层末按任务编号写回）
    solves = hits = rejected = 0
    leaves = []
    started = [False]

    def start():
        if task["kind"] == "root":
            r = dict(task["reset"])
            return sh.call("reset", include_save=False, run_id=task["run_id"], **r)
        if not started[0]:
            sh.call("restore", data=task["data"], run_id=task["run_id"], include_save=False)
            sh.call("snapshot", slot="r0")
            started[0] = True
        return sh.call("restore", slot="r0")

    def peek(q):
        return sh.call("peek", queries=q)

    queue = collections.deque([()])
    cap = cfg.max_room_children
    run_no = 0
    PA = None
    pk_stats = {}
    if getattr(cfg, "policy_actor", None):
        from . import policy_actor as PA
        actor_model = PA.get_model(cfg.policy_actor, getattr(cat, "raw", None))
        gate_on = cfg.policy_gate is not None
    while queue:
        choices = queue.popleft()
        leaf_no = run_no
        run_no += 1
        br = Branch(hcat, task["seed"], getattr(cfg, "shop_mode", SHOP_MODE))
        actions, combats = [], []
        fork_no = 0
        taken = list(choices)      # 本分支在每个分叉序号上实际取的候选下标（压兄弟分支时用）
        leaf = {"leaf": leaf_no, "choices": list(choices), "actions": actions, "combats": combats}
        pol_steps = []
        if PA is not None:
            # --policy-actor：策略状态从父节点深拷贝（根任务新建），底座 Balanced 换成策略自带的底座（状态一起传）
            base = task.get("actor")
            br.actor = PA.clone_actor(base) if base is not None else PA.new_actor(actor_model, hcat, task["seed"])
            br.pol = br.actor.base
            leaf["pol_steps"] = pol_steps
        try:
            resp = start()
            if task.get("map_key"):
                if PA is not None:
                    if getattr(br.actor, "map_peek", None) is not None:
                        resp["peek"] = br.actor.map_peek     # 父叶子在同一地图局面取的预看（策略输入 v4）
                    k, info = PA.act(br.actor, resp, want=task["map_key"])
                    if info is not None:
                        pol_steps.append(info)
                    if k != task["map_key"]:
                        leaf["actor_map_mismatch"] = k
                resp = sh.call("step", action=task["map_key"], extra={"policy": "macro-beam-v0"})
                actions.append(task["map_key"])
                if resp["screen"] == "map":
                    # 走进地图格后直接回到地图（房间没有真正开始）：外壳异常，存下父快照作复现材料、按中止处理
                    _dump_repro(task, "map_move_no_room", resp)
                    leaf.update(status="aborted", reason="map_move_no_room", obs=resp["observation"])
                    raise _LeafDone()
            steps = 0
            while True:
                screen = resp["screen"]
                if resp.get("aborted") or screen == "aborted":
                    leaf.update(status="aborted", reason=resp.get("aborted") or "aborted", obs=resp["observation"])
                    break
                if screen == "game_over":
                    end = resp["observation"].get("end") or {}
                    leaf.update(status="won" if end.get("victory") else "dead", obs=resp["observation"])
                    break
                if screen == "map":
                    snap = sh.call("snapshot", slot="leaf", export=True)
                    sh.call("drop", slot="leaf")
                    nodes = peek([{"kind": "nodes", "combat_rewards": False}])["results"][0]["nodes"]
                    mopts = rank_map_options(resp["observation"], nodes, 3)
                    prior = _prior(cfg, cat)
                    if PA is not None:
                        # --policy-actor：第一名取策略最大（--policy-gate：候选换成门控集合）；顺带记价值头输出
                        br.actor.map_peek = PA.attach_peek(sh, resp, actor_model, pk_stats)
                        po, val = PA.map_options(br.actor, resp, nodes, cfg)
                        if po:
                            mopts = po
                        leaf["value"] = val
                        if val is None:
                            # 只剩一格可走时策略不接手、没有 V：另算一次只给漏杀诊断记录（不进排序）
                            leaf["value_single"] = PA.value_single(br.actor, resp)
                        leaf["actor"] = br.actor
                        prior = None
                    if prior is not None:
                        # --policy-prior：第一名换成策略概率最高的格，其余名额照房型去重规则（scoring.rank_map_options_first）
                        from .policy_prior import map_first_coord
                        from .scoring import rank_map_options_first
                        br.tel_records = list(task.get("tel_base") or []) + [c["tel"] for c in combats if c.get("tel")]
                        fc = map_first_coord(prior, resp, br.tel_records)
                        if fc is not None:
                            new = rank_map_options_first(resp["observation"], nodes, fc, 3)
                            prior.mark_changed("map", [o[1] for o in new] != [o[1] for o in mopts])
                            mopts = new
                    leaf.update(status="map", obs=resp["observation"], data=snap["data"], map_options=mopts)
                    break
                steps += 1
                if steps > MAX_ROOM_STEPS:
                    leaf.update(status="aborted", reason="room_step_limit", obs=resp["observation"])
                    break
                if screen == "combat":
                    obs = resp["observation"]
                    key = combat_cache_key(obs, cfg.preset)
                    if _DEBUG_KEYS:
                        _debug_key(task, leaf_no, len(combats), key, obs)
                    ent = local.get(key) or cache_ro.get(key)
                    kw = {"preset": cfg.preset, "return_route": True, "extra": {"policy": "macro-beam-v0"}}
                    if task.get("repro_dir"):
                        kw["repro_dir"] = task["repro_dir"]
                    if ent:
                        kw["cached_route"] = ent["route"]
                    r = sh.call("solve_combat", **kw)
                    log = r["combat_log"]
                    used = log.get("cached_route") == "used"
                    if ent and not used:
                        rejected += 1
                    root0 = ((log.get("segments") or [{}])[0]).get("rootSha")
                    if used:
                        hits += 1
                        cid = ent["cids"].get(root0) or sorted(ent["cids"].values())[0]
                    else:
                        solves += 1
                        cid = f"{depth}-{idx}-{leaf_no}/c{len(combats)}"
                        if log.get("route"):
                            # 同一个观测键下可以有多个根（观测里看不到的开战状态不同，例如开战选牌）：段合并，外壳按根指纹挑
                            local[key] = merge_entry(local.get(key) or cache_ro.get(key), log["route"], root0, cid)
                    route = log.pop("route", None)
                    combats.append({"cid": cid, "key": key, "true_solve": not used, "route": route or (ent or {}).get("route"),
                                    "log": None if used else log,
                                    "outcome": log.get("live_outcome"), "terminal_summary_ok": log.get("terminal_summary_ok"),
                                    "encounter": log.get("encounter"), "room_type": log.get("room_type"),
                                    "tel": combat_record(log)})  # 战斗遥测（--oracle 用；定义见 oracle_tel.py）
                    if PA is not None:
                        br.actor.tel.append(combats[-1]["tel"])   # 同 NeuralPolicy.observe_combat
                    actions.append("combat:solve")
                    resp = r
                    continue
                if not resp.get("legal_actions"):
                    leaf.update(status="aborted", reason=f"no_legal_actions:{screen}", obs=resp["observation"])
                    break
                if getattr(cfg, "policy_prior", None):
                    br.tel_records = list(task.get("tel_base") or []) + [c["tel"] for c in combats if c.get("tel")]
                cands = None
                if PA is not None:
                    PA.attach_peek(sh, resp, actor_model, pk_stats)
                if PA is not None and gate_on:
                    cands = PA.gated_fork_candidates(resp, br, cfg, peek)
                gated = cands is not None
                if cands is None:
                    cands = fork_candidates(resp, br, cfg, cat, peek)
                pick = None
                branched = False
                mode = "default"
                if len(cands) >= 2:
                    if fork_no < len(choices):
                        j = choices[fork_no]
                        pick = cands[min(j, len(cands) - 1)]
                        fork_no += 1
                        mode = "replayed"          # 这条分支是在这个分叉点上被压出来的（或其前缀）
                    elif len(leaves) + len(queue) + 1 < fork_cap(screen, cfg, cap):
                        pick = cands[0]
                        mode = "first"
                        for j in siblings_to_push(len(cands), len(leaves) + len(queue), fork_cap(screen, cfg, cap)):
                            queue.append(tuple(taken) + (j,))
                            branched = True
                        taken.append(0)
                        fork_no += 1
                if PA is not None:
                    key = _actor_step(PA, resp, br, peek, pick, cands, gated, pol_steps)
                elif pick is not None:
                    val = pick[1]
                    if val.startswith("@shop:"):
                        br.shop_strategy = val.split(":", 1)[1]
                        key = strategy_action(resp, br, peek)
                    else:
                        key = val
                        if screen == "card_reward" and pick[0] == "skip":
                            br.pol.card_skipped.add(br.pol._pending_card_reward)
                else:
                    key = forced_rest_smith(resp, cfg, cat) or default_action(resp, br, peek)
                if len(cands) >= 2:
                    # 房内决策明细：白名单分叉界面（含名额用完、没有展开的）
                    if gated:
                        mode += ":gate"            # --policy-gate：候选来自门控（heuristic_scores 一栏记的是策略概率）
                    br.fork_log.append({
                        "screen": screen, "step": len(actions), "legal_keys": [a["key"] for a in resp["legal_actions"]],
                        "candidates": [c[1] for c in cands], "heuristic_scores": {c[1]: c[2] for c in cands},
                        "chosen_key": key, "chosen_candidate": pick[1] if pick is not None else None,
                        # replayed = 按压队列时记下的下标走；first = 取第 1 个候选（branched 为真时其余候选压了兄弟分支）；
                        # default = 名额用完，按缺省策略（Balanced）走
                        "mode": mode, "branched": branched,
                    })
                resp = sh.call("step", action=key, extra={"policy": "macro-beam-v0"})
                actions.append(key)
        except _LeafDone:
            pass
        except ShellError as e:
            leaf.update(status="aborted", reason=f"{e.code}: {e.message}"[:300])
            try:
                leaf["obs"] = sh.call("observe")["observation"]
            except Exception:
                leaf["obs"] = None
        leaf["room_decisions"] = br.fork_log
        leaf["policy_stats"] = dict(br.pol.stats)
        leaves.append(leaf)
    if started[0]:
        try:
            sh.call("drop", slot="r0")
        except ShellError:
            pass
    out = {"idx": idx, "leaves": leaves, "new_cache": local, "solves": solves, "hits": hits, "rejected": rejected}
    if pk_stats:
        out["peek"] = pk_stats
    return out
