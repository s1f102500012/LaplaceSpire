"""局外动作策略头的训练样本抽取（纯标准库；规格见 docs/plan/policy-head-data.md）。

在 python/ 目录下：

    python3 -m laplace.data.policy_dataset --out ../target/policy [--character DEFECT] [--workers 8] [--with-obs] \\
        [--gold-bucket 25] [--hp-bucket 0.1] DIR [DIR ...]

DIR 可以是束搜索批（任意深度有 Standard|Dread/<角色>/<种子>/summary.json 与 best_trajectory.macro.jsonl）或贪心采集批
（目录下有 index.jsonl，日志路径相对它）；递归查找，可以混给。

产物（--out 下）：
- samples.jsonl.gz      每个保留的决策步一条（字段见 docs/plan/policy-head-data.md）
- trajectories.jsonl    每条轨迹一条：来源、种子、通关、终局层、回报 R、步数、残血字段是否取到
- divergences.jsonl.gz  同种子同状态分歧点（每档签名各一份，字段 sig_level 区分）
- pairs.jsonl.gz        分歧点上的成对样本（回报高的一方在前）
- stats.json            各类统计
"""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import itertools
import json
import os
import re
import sys

from ..policies.heuristic import event_banned, event_low, u01

DECISION_SCREENS = ("card_reward", "map", "rest_site", "shop", "fake_merchant", "event", "card_select")
SCREEN_CLASS = {"shop": "shop", "fake_merchant": "shop"}     # 商店与假商人共用一类
_SCREEN_RE = re.compile(r'"screen":\s*"([a-z_]+)"')
EPS_TAG = {"map": "map", "card_reward": "card_reward", "rest_site": "rest", "event": "event"}


# ---------------------------------------------------------------- 回报

def final_return(won, floor, hp, max_hp, enemy_hp_ratio):
    """规格的分层终局回报：通关 1.0 + 0.05×终局生命比例；战败 0.50×层数/49 − 0.10×clip(最后一战敌人残血比例, 0, 1)。
    enemy_hp_ratio 取不到时传 None（按 0 算，调用方计数）。"""
    if won:
        return 1.0 + 0.05 * (max(0, hp or 0) / max(1, max_hp or 1))
    r = min(1.0, max(0.0, enemy_hp_ratio or 0.0))
    return 0.50 * ((floor or 0) / 49.0) - 0.10 * r


# ---------------------------------------------------------------- 动作规范化

def card_ident(c):
    """牌的身份串：id、升级、附魔（id×层数）。c 是观测里的牌对象。"""
    if not c:
        return "?"
    s = f"{c.get('id')}+{c.get('upgrades') or 0}"
    e = c.get("enchantment")
    if e:
        s += f"#{e.get('id')}x{e.get('amount')}" if isinstance(e, dict) else f"#{e}"
    return s


def card_mods(c):
    """牌的升级 / 附魔 / 苦难 / 成长，写进 fields 用（策略输入 v3 起由 fields_to_action 读；附魔、苦难写成 `IDxN`）。"""
    c = c or {}
    ench = card_ident(c).partition("#")[2] or None
    a = c.get("affliction")
    affl = (f"{a.get('id')}x{a.get('amount')}" if isinstance(a, dict) else str(a)) if a else None
    return {"upgrades": c.get("upgrades") or 0, "ench": ench, "affl": affl, "growth": c.get("growth")}


def _ctx_kind(scr):
    c = scr.get("context") or {}
    return c.get("kind") if isinstance(c, dict) else None


_PLAIN = {"rest_leave": "rest:leave", "shop_leave": "shop:leave", "fake_merchant_leave": "shop:leave",
          "card_select_none": "card_select:none"}


def canon_action(a, scr):
    """合法动作 → (规范化键, 结构化字段)。键不含位置下标（同一状态下不同轨迹里同一动作的键相同）；
    同一界面里语义相同的两个动作（如牌组里两张一样的打击）键也相同，由调用方合并。"""
    k = a.get("kind")
    f = {"cat": k}
    if k == "card_reward_pick":
        cards = scr.get("cards") or []
        i = a.get("index")
        c = cards[i] if isinstance(i, int) and i < len(cards) else {"id": a.get("card"), "upgrades": a.get("upgrades")}
        f.update(card=c.get("id"), upgrades=c.get("upgrades") or 0, ench=card_ident(c).partition("#")[2] or None)
        m = card_mods(c)
        f.update(affl=m["affl"], growth=m["growth"])      # 策略输入 v3 才读
        return f"card_reward:pick:{card_ident(c)}", f
    if k == "card_reward_alt":
        f["option"] = a.get("option")
        return f"card_reward:alt:{a.get('option')}", f
    if k == "map":
        f.update(col=a.get("col"), row=a.get("row"), room=a.get("pointType"))
        return f"map:{a.get('col')},{a.get('row')}:{a.get('pointType')}", f
    if k == "rest":
        f["option"] = a.get("optionId")
        return f"rest:{a.get('optionId')}", f
    if k in _PLAIN:
        return _PLAIN[k], f
    if k in ("shop_buy", "fake_merchant_buy"):
        ek = a.get("entryKind") or ("relic" if k == "fake_merchant_buy" else None)
        item = a.get("item")
        mods = None
        if ek == "card":
            ent = next((e for e in scr.get("shop") or [] if e.get("entry") == a.get("entry")), None)
            if ent and ent.get("card"):
                item = card_ident(ent["card"])
                mods = card_mods(ent["card"])
        f.update(entry_kind=ek, item=a.get("item"), cost=a.get("cost"))
        if mods is not None:
            f.update(mods)          # 商店牌的升级 / 附魔 / 苦难 / 成长（策略输入 v3 才读；旧步记录没有这几项 = 缺省）
        return f"shop:buy:{ek}:{item}:{a.get('cost')}", f
    if k == "event":
        f.update(event=a.get("event"), text_key=a.get("textKey"), proceed=bool(a.get("proceed")), option=a.get("option"))
        return f"event:{a.get('event')}:{a.get('textKey')}", f
    if k in ("card_select_pick", "card_select_add"):
        opts = scr.get("options") or []
        i = a.get("index")
        c = opts[i] if isinstance(i, int) and i < len(opts) else {"id": a.get("card")}
        f.update(card=c.get("id"), upgrades=c.get("upgrades") or 0, context=_ctx_kind(scr))
        m = card_mods(c)
        f.update(ench=m["ench"], affl=m["affl"], growth=m["growth"])   # 策略输入 v3 才读（v2 的 fields_to_action 对选牌不读 ench）
        return f"card_select:{k.rsplit('_', 1)[1]}:{_ctx_kind(scr)}:{card_ident(c)}", f
    if k == "card_select_confirm":
        f["count"] = a.get("count")
        return f"card_select:confirm:{a.get('count')}", f
    return a.get("key"), f


def canon_legal(legal, scr):
    """返回 (规范化键列表（去重、保持首次出现次序）, 字段列表, 原始键 → 规范化下标)。"""
    keys, fields, raw2i = [], [], {}
    for a in legal:
        ck, f = canon_action(a, scr)
        if ck not in keys:
            keys.append(ck)
            fields.append(f)
        raw2i[a.get("key")] = keys.index(ck)
    return keys, fields, raw2i


def is_undo(a, scr):
    """「取消」类动作：可取消的选牌界面（休息处锻造、商店删牌等进来的 FromDeckForUpgrade / FromDeckForRemoval，context.cancelable）
    里的 card_select_none（键 card_select:cancel）。它只是退回上一个界面、状态不变，选了就会在「锻造 → 取消 → 锻造」之间打转；
    老师轨迹里从没选过（九组 + 贪心 1 万多次可选、0 次选）。训练端与采样端都把它从候选里去掉。"""
    if a.get("kind") != "card_select_none":
        return False
    ctx = scr.get("context") if isinstance(scr.get("context"), dict) else {}
    return a.get("key") == "card_select:cancel" or bool(ctx.get("cancelable"))


def decision_view(screen, scr, legal):
    """训练与采样两端共用的过滤 + 规范化。返回 ((规范化键, 字段, 原始键 → 规范化下标), None)；
    不是策略步时返回 (None, 原因)：drop_screen（不在 6 类决策界面）、drop_in_combat（战斗内选牌）、drop_single（规范化后 ≤ 1 个动作）。"""
    if screen not in DECISION_SCREENS:
        return None, "drop_screen"
    if screen == "card_select" and (scr or {}).get("inCombat"):
        return None, "drop_in_combat"
    legal = [a for a in legal if not is_undo(a, scr or {})]
    keys, fields, raw2i = canon_legal(legal, scr or {})
    if len(keys) <= 1:
        return None, "drop_single"
    return (keys, fields, raw2i), None


# ---------------------------------------------------------------- 奖励界面的药水取舍（策略网络的第 8 类决策）
#
# 只在「栏满 + 有被挡的药水奖励 + 底座已领完其它奖励」时出现（HeuristicPolicy.potion_point）。候选：
# - potion:swap:<新>:<旧>：丢掉栏里的旧药水、领这瓶新药水（外壳两步：potion:discard:<栏> → reward:take:<奖励>:potion）；
#   每个被挡的药水奖励 × 每个非空栏，同一 (新, 旧) 只留一个（栏号最小、奖励按价值从高到低排在前面的那个）；
# - potion:keep：都不拿（reward:proceed）。
# 判定要底座的状态（卡牌奖励开没开过从观测看不出来），所以不走 decision_view：采样端把 keys / fields 放进策略的逐步记录，
# 训练端直接读记录里的 fields。

POTION_KINDS = ("potion_swap", "potion_keep")
POTION_SMOOTH = 0.1          # 老师（稀有度规则）标签的平滑：所选 1 − ε，其余候选均分 ε


def potion_fields(obs, pend, value):
    """药水取舍的候选。pend：[{i, j, potion, value}]（已按价值从高到低排好）；value(药水 ID) → 价值（W_P 口径）。
    旧药水取观测里药水栏的非空栏（决策点上栏是满的）。返回 (keys, fields)；fields 里 slot / i / j 供采样端执行，编码只读药水与价值。"""
    obs = obs or {}
    slots = list((obs.get("player") or {}).get("potionSlots") or [])
    keys, fields = [], []
    for d in pend:
        for s, old in enumerate(slots):
            if not old:
                continue
            k = f"potion:swap:{d['potion']}:{old}"
            if k in keys:
                continue
            keys.append(k)
            fields.append({"cat": "potion_swap", "new": d["potion"], "old": old, "v_new": value(d["potion"]), "v_old": value(old),
                           "slot": s, "i": d["i"], "j": d["j"], "n_slots": len(slots)})
    held = [x for x in slots if x]
    if not keys or not held:
        return [], []
    best = pend[0]["potion"]
    worst = min(held, key=lambda x: (value(x), slots.index(x)))
    keys.append("potion:keep")
    fields.append({"cat": "potion_keep", "new": best, "old": worst, "v_new": value(best), "v_old": value(worst), "n_slots": len(slots)})
    return keys, fields


def potion_view(resp, base):
    """采样端：在药水决策点上返回 (keys, fields, 原始键列表)，否则 None。原始键：swap → 丢药键（下一步再领 fields 里的 i / j），
    keep → reward:proceed。base：本局的 HeuristicPolicy（决策点判定与价值口径都用它的）。"""
    pend = base.potion_point(resp)
    if not pend:
        return None
    keys, fields = potion_fields(resp["observation"], pend, base.cat.potion_value)
    if not keys:
        return None
    disc = {a.get("slot"): a["key"] for a in resp["legal_actions"] if a.get("kind") == "potion_discard"}
    proceed = next(a["key"] for a in resp["legal_actions"] if a.get("kind") == "reward_proceed")
    raws = []
    for f in fields:
        if f["cat"] == "potion_keep":
            raws.append(proceed)
        elif f["slot"] in disc:
            raws.append(disc[f["slot"]])
        else:
            return None            # 观测里的药水栏与外壳给的丢药动作对不上（不应出现）：交给底座
    return keys, fields, raws


def potion_teacher(fields):
    """稀有度规则（HeuristicPolicy._potion_swap）在这组候选上的选择：被挡药水里价值最高的那瓶（同分取排在前面的）严格好过
    手上最差的那瓶（同分取栏号小的）→ swap(最好, 最差)，否则 keep。不是药水取舍的步返回 None。
    这是规则真正执行的那一个候选；当学习目标与验收口径时用它的等价类（potion_teacher_mask / potion_teacher_dist）。"""
    sw = [(k, f) for k, f in enumerate(fields) if f.get("cat") == "potion_swap"]
    keep = next((k for k, f in enumerate(fields) if f.get("cat") == "potion_keep"), None)
    if not sw or keep is None:
        return None
    best = max(sw, key=lambda t: (t[1]["v_new"], -t[0]))[1]["new"]
    worst = min(sw, key=lambda t: (t[1]["v_old"], t[1]["slot"]))[1]
    if max(f["v_new"] for _, f in sw) <= worst["v_old"]:
        return keep
    return next(k for k, f in sw if f["new"] == best and f["old"] == worst["old"])


def potion_equiv(fields, k):
    """与候选 k 等价的换法（含 k 本身，升序）：keep 只与 keep 等价；swap 与「拿同一瓶新药水、丢的那瓶价值相同」的 swap 等价。
    规则在同价值的旧药水之间按栏号取最小，网络输入里没有栏号，所以这些换法当成同一个选择（同意率与老师目标都按等价类算）。"""
    f = fields[k]
    if f.get("cat") != "potion_swap":
        return [k]
    return [i for i, g in enumerate(fields) if g.get("cat") == "potion_swap" and g["new"] == f["new"] and g["v_old"] == f["v_old"]]


def potion_teacher_mask(fields):
    """老师（稀有度规则）选择的等价类，按候选下标打成位掩码（第 i 位 = 候选 i）；不是药水取舍的步返回 0。"""
    t = potion_teacher(fields)
    if t is None:
        return 0
    if len(fields) > 62:
        raise ValueError(f"药水取舍候选 {len(fields)} 个，位掩码放不下")
    return sum(1 << i for i in potion_equiv(fields, t))


def mask_indices(mask):
    return [i for i in range(mask.bit_length()) if mask >> i & 1]


def potion_teacher_dist(fields, eps=None):
    """老师目标分布：1 − ε 在等价类里均分，ε 在全部候选上均分（与 ppo_pilot.teacher_kl 同一口径）。不是药水取舍的步返回 None。"""
    eps = POTION_SMOOTH if eps is None else eps
    m = potion_teacher_mask(fields)
    if not m:
        return None
    eq = mask_indices(m)
    return [eps / len(fields) + ((1.0 - eps) / len(eq) if i in eq else 0.0) for i in range(len(fields))]


def is_potion_step(fields):
    return bool(fields) and fields[0].get("cat") in POTION_KINDS


def raw_key_for(i, legal, raw2i):
    """规范化下标 → 原始动作键：合法动作列表里（外壳给的次序）第一个规范化到 i 的动作。"""
    for a in legal:
        if raw2i.get(a.get("key")) == i:
            return a["key"]
    raise KeyError(i)


def tempered(probs, tau):
    """温度后的采样分布：p_i^(1/τ) 归一化（等价于 logits / τ）；τ ≤ 0 = 取最大（同概率取下标最小），返回独热。"""
    import math
    if tau is None or tau <= 0:
        b = max(range(len(probs)), key=lambda i: (probs[i], -i))
        return [1.0 if i == b else 0.0 for i in range(len(probs))]
    lg = [math.log(max(p, 1e-300)) / tau for p in probs]
    m = max(lg)
    e = [math.exp(v - m) for v in lg]
    z = sum(e)
    return [v / z for v in e]


def sample_index(dist, u):
    """按 u ∈ [0, 1) 在分布 dist 上取下标（累积和，确定性）。"""
    acc = 0.0
    for i, p in enumerate(dist):
        acc += p
        if u < acc:
            return i
    return max(i for i, p in enumerate(dist) if p > 0)


def policy_logp(probs, tau, i):
    """采样端记录的对数概率：温度后分布上第 i 个动作的 log（取最大时为 0）。"""
    import math
    return math.log(max(tempered(probs, tau)[i], 1e-300))


# ---------------------------------------------------------------- 状态签名

def state_sig(obs, screen, gold_bucket=None, hp_bucket=None, ignore_potions=False):
    """状态签名（json 文本）。精确版：幕、层、界面类别、牌组多重集（含升级、附魔）、遗物集合、药水、金币、当前与最大生命、
    地图当前格。gold_bucket = N：金币按 N 一档；hp_bucket = x：生命按比例 x 一档（最大生命照旧精确）；ignore_potions：去掉药水。"""
    run = obs.get("run") or {}
    p = obs.get("player") or {}
    deck = sorted(card_ident(c) for c in p.get("deck") or [])
    relics = sorted({r.get("id") for r in p.get("relics") or [] if r.get("id")})
    pots = None if ignore_potions else [x if isinstance(x, str) or x is None else (x or {}).get("id") for x in p.get("potionSlots") or []]
    gold = p.get("gold") or 0
    hp, mhp = p.get("hp") or 0, p.get("maxHp") or 0
    if gold_bucket:
        gold = gold // gold_bucket
    if hp_bucket:
        hp = int((hp / max(1, mhp)) / hp_bucket)
    cur = (obs.get("map") or {}).get("current")
    return json.dumps([run.get("act"), run.get("floor"), SCREEN_CLASS.get(screen, screen), deck, relics, pots, gold, hp, mhp, cur],
                      separators=(",", ":"))


SIG_LEVELS = {
    "exact": {},
    "gold": {"gold_bucket": 25},
    "gold_hp": {"gold_bucket": 25, "hp_bucket": 0.1},
    "gold_hp_nopot": {"gold_bucket": 25, "hp_bucket": 0.1, "ignore_potions": True},
}


def sig_hash(s):
    return hashlib.sha1(s.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- 扰动步（贪心）离线重算

def eps_of(policy):
    """策略名 → 扰动概率（与 heuristic.policy_params 一致；未知名字返回 None）。"""
    from ..policies.heuristic import policy_params
    try:
        return policy_params(policy)["eps"]
    except Exception:
        return None


def perturbed_flag(source_kind, policy, seed, step, screen, legal, scr, chosen_key, peek=None):
    """是否扰动随机选出的一步。束搜索：False（束搜索里非分叉界面的启发式扰动率为 0）。
    贪心：日志没有直接记下；按 heuristic 的扰动门 u01(种子, 观测步号, 用途) < eps 离线重算，并重算扰动会选的动作：
    门没开 → False；门开了且重算的动作与实际一致 → True；门开了但对不上（前置分支提前返回等）→ None。
    eps = 0 的策略恒 False；商店、选牌界面没有扰动分支 → False。"""
    if source_kind != "greedy" or str(policy).startswith("Neural:"):
        return False          # 束搜索；策略采样（Neural:…）的策略步是按分布采样，不是扰动；它的启发式底座取扰动率 0 的策略
    eps = eps_of(policy)
    if eps is None:
        return None
    tag = EPS_TAG.get(screen)
    if eps <= 0 or tag is None:
        return False
    by = collections.defaultdict(list)
    for a in legal:
        by[a["kind"]].append(a)
    if screen == "map":
        pool = by.get("map") or []
        if len(pool) <= 1:
            return False
    elif screen == "card_reward":
        cards = scr.get("cards") or []
        picks = [a for a in by.get("card_reward_pick", []) if a["index"] < len(cards)]
        if not picks:
            return False
        pool = picks + [a for a in by.get("card_reward_alt", []) if a.get("option") == "Skip"]
    elif screen == "rest_site":
        if by.get("rest_leave"):
            return False
        pool = list({a["optionId"]: a for a in by.get("rest", [])}.values())
        if len(pool) <= 1:
            return False
    else:   # event
        ev = by.get("event") or []
        if len(ev) <= 1:
            return False
        pool = None
        res = None
        for pk in peek or []:
            try:
                res = {o["action"]: o for o in pk["result"]["results"][0]["options"]}
            except Exception:
                continue
        if res is not None:
            rows = [(a, res.get(a["key"]) or {}) for a in ev]
            safe = [t for t in rows if t[1] and not event_banned(t[1])]
            safer = [t for t in safe if not event_low(t[1])]
            pool = [a for a, _ in (safer or safe)]
    if not (u01(seed, step, tag) < eps):
        return False
    if not pool:
        return None
    i = min(int(u01(seed, step, tag + ":pick") * len(pool)), len(pool) - 1)
    return True if pool[i]["key"] == chosen_key else None


# ---------------------------------------------------------------- 读取

def iter_beam(root, character):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        if "summary.json" not in filenames or os.path.basename(os.path.dirname(dirpath)) != character:
            continue
        macro = os.path.join(dirpath, "best_trajectory.macro.jsonl")
        if not os.path.exists(macro):
            continue
        parts = os.path.abspath(dirpath).split(os.sep)
        i = max(j for j, p in enumerate(parts) if p in ("Standard", "Dread"))
        # 组名：Standard 之上第一个不是 gN 分片的目录名（knobs/<组>/gN/Standard/... → <组>）
        label = next((p for p in reversed(parts[:i]) if not re.fullmatch(r"g\d+", p)), "beam")
        yield {"kind": "beam", "source": "beam:" + label, "macro": macro,
               "combat": os.path.join(dirpath, "best_trajectory.combat.jsonl"), "policy": "macro-beam-v0",
               "root": root}


def iter_greedy(root, character):
    with open(os.path.join(root, "index.jsonl")) as f:
        for line in f:
            x = json.loads(line)
            if x.get("character") != character or x.get("status") != "ok":
                continue
            logs = x.get("logs") or []
            # 一颗种子可以有多条轨迹（策略采样 #g=G 时每个采样编号一份日志）：逐个宏观日志配同名战斗日志
            for macro in (l for l in logs if l.endswith(".macro.jsonl")):
                combat = macro[: -len(".macro.jsonl")] + ".combat.jsonl"
                if os.path.exists(os.path.join(root, macro)):
                    yield {"kind": "greedy", "source": "greedy:" + str(x.get("policy")), "policy": x.get("policy"),
                           "macro": os.path.join(root, macro),
                           "combat": os.path.join(root, combat) if combat in logs else None, "root": root}


def iter_runner_dir(root, character):
    """host_client.runner 的输出目录（有 runs-*.jsonl 与 logs/，没有 index.jsonl）：逐个 logs/<角色>-*.macro.jsonl。
    来源名取日志里第一步 extra.policy（去掉采样编号后缀 #s=K）。"""
    d = os.path.join(root, "logs")
    for fn in sorted(os.listdir(d)):
        if fn.startswith(character + "-") and fn.endswith(".macro.jsonl"):
            c = os.path.join(d, fn[: -len(".macro.jsonl")] + ".combat.jsonl")
            yield {"kind": "greedy", "source": None, "policy": None, "macro": os.path.join(d, fn),
                   "combat": c if os.path.exists(c) else None, "root": root}


def iter_runs(dirs, character):
    for d in dirs:
        greedy = False
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames.sort()
            if "index.jsonl" in filenames:
                greedy = True
                yield from iter_greedy(dirpath, character)
                dirnames[:] = []
            elif "logs" in dirnames and any(f.startswith("runs-") for f in filenames):
                greedy = True
                yield from iter_runner_dir(dirpath, character)
                dirnames[:] = []
        if not greedy:
            yield from iter_beam(d, character)


def last_enemy_hp_ratio(combat_path):
    """最后一场战斗的 end_enemy_hp_ratio；取不到返回 None。"""
    if not combat_path or not os.path.exists(combat_path):
        return None
    last = None
    with open(combat_path) as f:
        for line in f:
            if line.strip():
                last = line
    if last is None:
        return None
    return json.loads(last).get("end_enemy_hp_ratio")


def strip_sample(policy):
    """策略名去掉采样编号后缀（Neural:…#s=3 → Neural:…）。"""
    return re.sub(r"#s=\d+$", "", policy) if isinstance(policy, str) else policy


def _first_extra_policy(path):
    with open(path) as f:
        for line in f:
            if '"kind":"step"' in line[:40]:
                return (json.loads(line).get("extra") or {}).get("policy")
    return None


def extract_run(run, with_obs=False):
    """读一条轨迹，返回 (轨迹信息, 样本列表, 界面计数)。样本里的 legal / chosen 已规范化。"""
    steps, end, start = [], None, None
    counts = collections.Counter()
    with open(run["macro"]) as f:
        for ln, line in enumerate(f):
            m = _SCREEN_RE.search(line, 0, 300)
            head = line[:60]
            if '"kind":"end"' in head or '"kind": "end"' in head:
                end = json.loads(line)
                continue
            if '"kind":"start"' in head or '"kind": "start"' in head:
                start = json.loads(line)
                continue
            if not m:
                continue
            screen = m.group(1)
            if screen not in DECISION_SCREENS:
                counts[f"drop_screen:{screen}"] += 1
                continue
            x = json.loads(line)
            obs = x.get("observation") or {}
            scr = obs.get("screen") or {}
            legal = x.get("legal_actions") or []
            dv, why = decision_view(screen, scr, legal)
            if dv is None:
                counts[f"{why}:{screen}"] += 1
                continue
            keys, fields, raw2i = dv
            if x.get("action") not in raw2i:
                counts[f"drop_unmatched:{screen}"] += 1
                continue
            counts[f"keep:{screen}"] += 1
            steps.append((ln, x, obs, scr, legal, keys, fields, raw2i))
    seed = (start or {}).get("seed") or ((end or {}).get("run_id") or "")
    if run.get("source") is None:
        pol_name = next(((x.get("extra") or {}).get("policy") for _, x, *_ in steps if (x.get("extra") or {}).get("policy")), None)
        if pol_name is None:
            pol_name = _first_extra_policy(run["macro"])
        run = dict(run, policy=strip_sample(pol_name), source="run:" + str(strip_sample(pol_name)))
    if end is None:
        return None, [], counts
    won = bool(end.get("won"))
    e = end.get("end") or {}
    floor = e.get("floor") or end.get("death_floor") or 0
    ratio = None if won else last_enemy_hp_ratio(run["combat"])
    R = final_return(won, floor, end.get("final_hp"), end.get("final_max_hp"), ratio)
    traj_id = f"{run['source']}|{end.get('run_id')}|{hashlib.sha1(os.path.abspath(run['macro']).encode()).hexdigest()[:8]}"
    tinfo = {"traj": traj_id, "source": run["source"], "source_kind": run["kind"], "seed": seed, "won": won,
             "final_floor": floor, "final_hp": end.get("final_hp"), "final_max_hp": end.get("final_max_hp"),
             "enemy_hp_ratio": ratio, "enemy_hp_ratio_missing": (not won) and ratio is None, "R": round(R, 6),
             "macro": os.path.relpath(run["macro"], run["root"]), "root": run["root"]}
    samples = []
    for ln, x, obs, scr, legal, keys, fields, raw2i in steps:
        screen = x["screen"]
        p = obs.get("player") or {}
        run_o = obs.get("run") or {}
        s = {"seed": seed, "source": run["source"], "traj": traj_id, "step": x.get("step"), "line": ln,
             "act": run_o.get("act", x.get("act")), "floor": run_o.get("floor", x.get("floor")),
             "screen": screen, "screen_class": SCREEN_CLASS.get(screen, screen),
             "legal": keys, "legal_fields": fields, "chosen": raw2i[x["action"]], "chosen_raw": x["action"],
             "won": won, "final_floor": floor, "R": tinfo["R"],
             "perturbed": perturbed_flag(run["kind"], run["policy"], seed, obs.get("step", x.get("step")), screen,
                                         legal, scr, x["action"], x.get("peek")),
             "sig": {lvl: sig_hash(state_sig(obs, screen, **kw)) for lvl, kw in SIG_LEVELS.items()},
             "state": {"hp": p.get("hp"), "max_hp": p.get("maxHp"), "gold": p.get("gold"),
                       "deck": sorted(card_ident(c) for c in p.get("deck") or []),
                       "relics": [r.get("id") for r in p.get("relics") or []],
                       "potions": p.get("potionSlots"), "map_current": (obs.get("map") or {}).get("current"),
                       "context": _ctx_kind(scr) if screen == "card_select" else None,
                       "event": scr.get("event") if screen == "event" else None}}
        pol = (x.get("extra") or {}).get("pol")
        if pol is not None:
            # 策略采样的轨迹：读回采样端记下的对数概率、采样编号、概率向量与温度
            s.update(policy_step=bool(pol.get("policy_step")), sample_id=pol.get("sample"), logp=pol.get("logp"),
                     probs=pol.get("probs"), tau=pol.get("tau"))
            if pol.get("policy_step") and (pol.get("keys") != keys or pol.get("chosen") != s["chosen"]):
                s["policy_mismatch"] = True      # 采样端与训练端规范化不一致（不应出现；测试覆盖）
        if with_obs:
            s["observation"] = obs
        samples.append(s)
    tinfo["steps_kept"] = len(samples)
    return tinfo, samples, counts


# ---------------------------------------------------------------- 分歧点与去重

def dedup_weights(samples, level="exact"):
    """同一颗种子内（签名, 规范化合法动作, 所选动作）完全相同的样本合并成一份：每条的权重 = 1 / 该组条数。原地写 dedup_weight / dedup_n。"""
    groups = collections.defaultdict(list)
    for s in samples:
        groups[(s["seed"], s["sig"][level], tuple(s["legal"]), s["legal"][s["chosen"]])].append(s)
    for g in groups.values():
        for s in g:
            s["dedup_n"] = len(g)
            s["dedup_weight"] = 1.0 / len(g)
    return len(groups)


def find_divergences(samples, level="exact"):
    """同一颗种子、签名（该档）相同、规范化合法动作列表相同、但不同轨迹选了不同动作的点。
    返回 (分歧点列表, 成对样本列表)。同一条轨迹在同一签名上出现多次时只取第一次。"""
    groups = collections.defaultdict(dict)
    for s in samples:
        k = (s["seed"], s["sig"][level], tuple(s["legal"]))
        groups[k].setdefault(s["traj"], s)
    divs, pairs = [], []
    for (seed, sig, legal), by_traj in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
        acts = {s["legal"][s["chosen"]] for s in by_traj.values()}
        if len(acts) < 2:
            continue
        any_s = next(iter(by_traj.values()))
        opts = collections.defaultdict(list)
        for t, s in sorted(by_traj.items()):
            opts[s["legal"][s["chosen"]]].append({"traj": t, "R": s["R"], "won": s["won"], "step": s["step"]})
        d = {"sig_level": level, "seed": seed, "sig": sig, "act": any_s["act"], "floor": any_s["floor"],
             "screen_class": any_s["screen_class"], "legal": list(legal), "options": dict(opts),
             "has_win_and_loss": any(o["won"] for v in opts.values() for o in v) and any(not o["won"] for v in opts.values() for o in v)}
        divs.append(d)
        for (t1, s1), (t2, s2) in itertools.combinations(sorted(by_traj.items()), 2):
            a1, a2 = s1["legal"][s1["chosen"]], s2["legal"][s2["chosen"]]
            if a1 == a2:
                continue
            if (s2["R"], t1) > (s1["R"], t2):
                (t1, s1, a1), (t2, s2, a2) = (t2, s2, a2), (t1, s1, a1)
            pairs.append({"sig_level": level, "seed": seed, "sig": sig, "act": d["act"], "floor": d["floor"],
                          "screen_class": d["screen_class"], "legal": list(legal),
                          "pos": {"traj": t1, "action": a1, "R": s1["R"], "won": s1["won"], "step": s1["step"]},
                          "neg": {"traj": t2, "action": a2, "R": s2["R"], "won": s2["won"], "step": s2["step"]},
                          "win_vs_loss": s1["won"] and not s2["won"], "tie": s1["R"] == s2["R"]})
    return divs, pairs


def divergence_stats(divs, pairs):
    first = {}
    for d in divs:
        if d["seed"] not in first or d["floor"] < first[d["seed"]]:
            first[d["seed"]] = d["floor"]
    return {"points": len(divs), "seeds": len({d["seed"] for d in divs}),
            "points_win_and_loss": sum(1 for d in divs if d["has_win_and_loss"]),
            "seeds_win_and_loss": len({d["seed"] for d in divs if d["has_win_and_loss"]}),
            "pairs": len(pairs), "pairs_win_vs_loss": sum(1 for p in pairs if p["win_vs_loss"]),
            "by_screen": dict(collections.Counter(d["screen_class"] for d in divs)),
            "by_act": {str(k): v for k, v in sorted(collections.Counter(d["act"] for d in divs).items())},
            "first_divergence_floor": {str(k): v for k, v in sorted(collections.Counter(first.values()).items())}}


# ---------------------------------------------------------------- 主流程

def _work(args):
    run, with_obs, levels = args
    SIG_LEVELS.clear()
    SIG_LEVELS.update(levels)        # 子进程（spawn）里用主进程的档位参数
    try:
        return run, extract_run(run, with_obs)
    except Exception as e:  # 坏文件：记下来不中断
        return run, (None, [], collections.Counter({f"error:{type(e).__name__}": 1}))


def build(dirs, out, character="DEFECT", workers=1, with_obs=False, div_scope=None, allow_holdout=False):
    runs = list(iter_runs(dirs, character))
    from . import holdout
    holdout.check([r.get("seed") if isinstance(r, dict) else None for r in runs], "策略数据抽取 policy_dataset", allow=allow_holdout)
    if not allow_holdout:
        bad = [r for r in runs if holdout.mentions_holdout(json.dumps(r, default=str))]
        if bad:
            raise holdout.HoldoutError(f"策略数据抽取 policy_dataset：{len(bad)} 局属于留出集（LHO-），评测时才带 --allow-holdout")
    os.makedirs(out, exist_ok=True)
    trajs, samples, counts = [], [], collections.Counter()
    # 开发集（LDV- / LDW-）只做评测：显式排除并计数（stats 的 filter_counts.dev_excluded）
    ndev = sum(1 for r in runs if holdout.mentions_dev(json.dumps(r, default=str)))
    runs = [r for r in runs if not holdout.mentions_dev(json.dumps(r, default=str))]
    counts["dev_excluded"] += ndev
    jobs = [(r, with_obs, {k: dict(v) for k, v in SIG_LEVELS.items()}) for r in runs]
    if workers > 1:
        import multiprocessing as mp
        with mp.Pool(workers) as pool:
            res = pool.map(_work, jobs, chunksize=4)
    else:
        res = [_work(j) for j in jobs]
    for run, (t, ss, c) in res:
        counts.update(c)
        if t is None:
            counts["runs_without_end"] += 1
            continue
        trajs.append(t)
        samples.extend(ss)
    n_groups = dedup_weights(samples)
    stats = {"character": character, "runs": len(trajs), "samples": len(samples), "dedup_groups": n_groups,
             "by_source": {}, "screens": {}, "action_cats": {}, "filter_counts": dict(sorted(counts.items())),
             "enemy_hp_ratio_missing": sum(1 for t in trajs if t["enemy_hp_ratio_missing"]),
             "perturbed": dict(collections.Counter(str(s["perturbed"]) for s in samples)),
             "perturbed_by_source": {}}
    for t in trajs:
        b = stats["by_source"].setdefault(t["source"], {"runs": 0, "won": 0, "samples": 0})
        b["runs"] += 1
        b["won"] += int(t["won"])
        b["samples"] += t["steps_kept"]
    sc = collections.defaultdict(lambda: [0, 0])
    for s in samples:
        sc[s["screen_class"]][0] += 1
        sc[s["screen_class"]][1] += len(s["legal"])
        for f in s["legal_fields"]:
            stats["action_cats"][f["cat"]] = stats["action_cats"].get(f["cat"], 0) + 1
        ps = stats["perturbed_by_source"].setdefault(s["source"], collections.Counter())
        ps[str(s["perturbed"])] += 1
    stats["screens"] = {k: {"steps": v[0], "mean_candidates": round(v[1] / v[0], 3)} for k, v in sorted(sc.items())}
    stats["perturbed_by_source"] = {k: dict(v) for k, v in stats["perturbed_by_source"].items()}
    # 分歧点：缺省对所有来源一起找（种子不同的来源之间天然不会配上）；div_scope 可限定来源前缀
    pool = [s for s in samples if not div_scope or any(s["source"].startswith(p) for p in div_scope)]
    stats["divergences"] = {}
    with gzip.open(os.path.join(out, "divergences.jsonl.gz"), "wt") as fd, gzip.open(os.path.join(out, "pairs.jsonl.gz"), "wt") as fp:
        for lvl in SIG_LEVELS:
            divs, pairs = find_divergences(pool, lvl)
            stats["divergences"][lvl] = divergence_stats(divs, pairs)
            for d in divs:
                fd.write(json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n")
            for p in pairs:
                fp.write(json.dumps(p, ensure_ascii=False, separators=(",", ":")) + "\n")
    roots = sorted({t["root"] for t in trajs})
    stats["roots"] = {str(i): r for i, r in enumerate(roots)}
    rid = {r: str(i) for i, r in enumerate(roots)}
    with open(os.path.join(out, "trajectories.jsonl"), "w") as f:
        for t in trajs:
            t = dict(t, root=rid[t["root"]])
            f.write(json.dumps(t, ensure_ascii=False) + "\n")
    with gzip.open(os.path.join(out, "samples.jsonl.gz"), "wt") as f:
        for s in samples:
            f.write(json.dumps(s, ensure_ascii=False, separators=(",", ":")) + "\n")
    with open(os.path.join(out, "stats.json"), "w") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="局外动作策略头的训练样本抽取")
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--character", default="DEFECT")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--with-obs", action="store_true", help="样本里带完整 observation（体积大；缺省只带精简状态与回查引用）")
    ap.add_argument("--div-scope", nargs="*", default=None, help="只在这些来源前缀里找分歧点（如 beam:）")
    ap.add_argument("--gold-bucket", type=int, default=25)
    ap.add_argument("--hp-bucket", type=float, default=0.1)
    ap.add_argument("--allow-holdout", action="store_true", help="评测用：允许留出集（LHO-）的局")
    a = ap.parse_args(argv)
    SIG_LEVELS["gold"]["gold_bucket"] = a.gold_bucket
    SIG_LEVELS["gold_hp"].update(gold_bucket=a.gold_bucket, hp_bucket=a.hp_bucket)
    SIG_LEVELS["gold_hp_nopot"].update(gold_bucket=a.gold_bucket, hp_bucket=a.hp_bucket)
    st = build(a.dirs, a.out, a.character, a.workers, a.with_obs, a.div_scope, a.allow_holdout)
    print(json.dumps({k: st[k] for k in ("runs", "samples", "by_source", "screens", "divergences")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
