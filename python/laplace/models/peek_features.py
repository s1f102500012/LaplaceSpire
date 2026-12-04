"""策略输入 v4：外壳「预看」（peek）给的紧邻下一步的准确结果 → 紧凑记录 → 特征。纯 Python / NumPy，不 import torch。

三段，训练端、采样端、推理端共用：
1. 取：`fetch_peek(sh, resp)`：地图界面 peek nodes（含强制结束战斗读奖励），事件界面 peek event_options；其余界面 None。
   随机数流按消耗次数走，隔一步以上的结果会随中间的选择而变，所以只取紧邻下一步（进哪一格 / 选哪个选项之后立刻看到的东西）。
2. 存：`compact_nodes` / `compact_event` 把外壳返回压成小字典（步记录键 `peek`，旧记录没有 = 没有预看）：
   - 地图 {"kind": "nodes", "nodes": {"列,行": {rt 真实房型, ev 事件, enc 遭遇, shop [[类, ID, 价格, 升级]…]（只留在售的），
     tre 宝箱遗物, rest 休息处选项, rew 战后奖励 {cards [[ID, 升级]…], potions, relics, gold} 或 None}}}；
   - 事件 {"kind": "event", "opts": {"选项序号": {dhp, dmhp, dgold, cadd, crem, radd, rrem, padd, prem（牌写 ID 或 ID+升级）,
     scr 选完之后的界面, abort}}}。
3. 编：`map_peek` / `reward_peek` / `event_peek`（候选动作）与 `ancient_options_ids` / `deck_stats`（状态）。

战后奖励的已知差别（外壳强制结束战斗读奖励）：逃跑的敌人（金币比例）、偷钱的敌人、看战斗过程的遗物会让它与实打不同。
REWARD_GOLD_UNRELIABLE_ENC 里的遭遇只把金币置空（标志位记 1）；REWARD_UNRELIABLE_RELICS 里的遗物在场时整组置空。
"""
from __future__ import annotations

import numpy as np

from ..data.vocab import PAD

PEEK_VER = 2
# 真实房型表（peek_room）：外壳 RoomType.ToString()；表外记 UNK
PEEK_ROOMS = ["Monster", "Elite", "Boss", "Event", "Shop", "Treasure", "RestSite"]
# 候选格的实体槽位（分段求和，每段一块投影）
MAP_SEGS = (("shop_relic", 3), ("shop_card", 7), ("shop_potion", 3), ("treasure", 1), ("encounter", 1))
REW_SEGS = (("card", 6), ("potion", 2), ("relic", 2))
EV_SEGS = (("card_add", 4), ("card_rem", 4), ("relic_add", 2), ("relic_rem", 2), ("potion_add", 2), ("sel_best", 4))
SEL_SEGS = (("res_card", 2), ("res_relic", 1))
S_MAP, S_REW, S_EV, S_SEL = (sum(n for _, n in s) for s in (MAP_SEGS, REW_SEGS, EV_SEGS, SEL_SEGS))
F_PKMAP = 6     # 0 有预看；1 问号格已知真实房型；2 货架最便宜遗物 / 300；3 最便宜牌 / 300；4 删牌价 / 300；5 买得起的条目数 / 5
F_PKREW = 4     # 0 有奖励信息；1 金币 / 100；2 卡牌奖励组数 / 2；3 金币不可靠（偷钱 / 逃跑的遭遇，金币已置 0）
F_PKEV = 15     # 0 有预看；1 生命变化 / 最大生命；2 最大生命变化 / 10；3 金币变化 / 100；4 得牌数 / 3；5 失牌数 / 3；
#                 6 选完停在选牌；7 停在奖励 / 卡牌奖励 / 卡包；8 进战斗；9 死亡或中止；
#                 引出的选牌展开（见 select_summary）：10 有展开；11 候选数 / 10；12 最大估值增益 / 5；13 平均估值增益 / 5；14 可多选（10~13 置 0）
F_PKSEL = 6     # 选牌候选「选它之后」：0 有预看；1 估值增益 / 5；2 得牌数 / 2；3 金币变化 / 100；4 最大生命变化 / 10；5 生命变化 / 最大生命
# 选牌展开里估值增益 = Σ card_val(得到的牌) − Σ card_val(失去的牌)（口径 search/scoring.card_val，与候选 a_cont[0] 同一个）。
# 事件步的汇总取增益最大的 4 个候选的结果牌（sel_best 段求和）+ 最大 / 平均增益 + 候选数：策略选选项时看得到「最好能换到什么」，
# 也看得到整体期望；不取全体平均池化，因为 20~30 张候选的平均会把唯一一张好结果冲淡。
N_ANCOPT = 3
F_DECK = 30
# 强制结束战斗读出的金币不可靠的遭遇（会逃跑 / 偷金币的敌人）：THIEVING_HOPPER（EscapeArtistPower）、GREMLIN_MERC（偷钱，召 FAT_GREMLIN 逃跑）
REWARD_GOLD_UNRELIABLE_ENC = frozenset({"THIEVING_HOPPER_WEAK", "GREMLIN_MERC_NORMAL"})
# 看战斗过程决定奖励的遗物（在场时战后奖励整组置空）；按新采样本里 peek 与实打奖励的对照补
REWARD_UNRELIABLE_RELICS: frozenset = frozenset()
# 充能球相关的牌（按 v0.114.0 读码整理的牌 ID；牌组统计用）
ORB_CHANNEL = {
    "lightning": {"BALL_LIGHTNING", "RAINBOW", "TEMPEST", "VOLTAIC", "ZAP"},
    "frost": {"CHILL", "COLD_SNAP", "COOLHEADED", "GLACIER", "HIBERNATE", "ICE_LANCE", "RAINBOW"},
    "dark": {"CONSUMING_SHADOW", "DARKNESS", "NULL", "RAINBOW", "SHADOW_SHIELD"},
    "plasma": {"FUSION", "IGNITION", "METEOR_STRIKE"},
    "glass": {"GLASSWORK", "REFRACT", "SPINNER"},
}
ORB_ANY_CHANNEL = {"BALL_LIGHTNING", "BARRAGE", "CHAOS", "CHILL", "COLD_SNAP", "CONSUMING_SHADOW", "DARKNESS", "COOLHEADED", "FUSION",
                   "GLACIER", "HIBERNATE", "GLASSWORK", "LIGHTNING_ROD", "IGNITION", "ICE_LANCE", "NULL", "METEOR_STRIKE", "REFRACT",
                   "RAINBOW", "SPINNER", "SHADOW_SHIELD", "TEMPEST", "VOLTAIC", "STORM", "THE_MAGICIAN", "TRASH_TO_TREASURE", "ZAP"}
ORB_EVOKE = {"DUALCAST", "MULTI_CAST", "SHATTER", "QUADCAST"}
ORB_FOCUS = {"BIASED_COGNITION", "DEFRAGMENT", "FOCUSED_STRIKE", "HOTFIX", "HYPERBEAM", "SYNCHRONIZE"}
ORB_SLOTS = {"BULK_UP", "CAPACITOR", "MODDED", "THE_MAGICIAN"}
DECK_KEYWORDS = ["Exhaust", "Unplayable", "Ethereal", "Retain", "Innate", "Sly", "Eternal"]
DECK_TYPES = ["Attack", "Skill", "Power", "Curse", "Status"]


# ---------------------------------------------------------------- 取 + 存

def peek_queries(screen, scr=None):
    """当前界面要发的预看查询；不取时 None。房间里的选牌（不在战斗里）逐个候选试走（select_outcomes）。"""
    if screen == "map":
        return [{"kind": "nodes", "combat_rewards": True}]
    if screen == "event":
        return [{"kind": "event_options", "expand": True}]
    if screen == "rest_site":
        return [{"kind": "rest_options"}]
    if screen == "card_select" and not (scr or {}).get("inCombat"):
        return [{"kind": "select_outcomes"}]
    return None


def _cards_of(cs):
    return [[c.get("id"), int(c.get("upgrades") or 0)] for c in cs or [] if isinstance(c, dict) and c.get("id")]


def _card_min(c):
    """外壳 CardJson → 紧凑牌对象（只留特征要的：id、升级、附魔、苦难、类型、稀有度）。"""
    return {k: c.get(k) for k in ("id", "upgrades", "enchantment", "affliction", "type", "rarity")}


def compact_rewards(rs):
    """外壳奖励组（RewardsJson，带 linked 嵌套）→ {cards, n_card, potions, relics, gold}。"""
    out = {"cards": [], "n_card": 0, "potions": [], "relics": [], "gold": 0}

    def walk(lst):
        for r in lst or []:
            k = r.get("kind")
            if k == "gold":
                out["gold"] += int(r.get("amount") or 0)
            elif k == "potion" and r.get("potion"):
                out["potions"].append(r["potion"])
            elif k == "relic" and r.get("relic"):
                out["relics"].append(r["relic"])
            elif k == "card":
                out["n_card"] += 1
                out["cards"] += _cards_of(r.get("cards"))
            elif k == "linked":
                walk(r.get("rewards"))
    walk(rs)
    return out


def compact_nodes(result):
    nodes = {}
    for n in result.get("nodes") or []:
        d = {"rt": n.get("roomType"), "ev": n.get("event"), "enc": n.get("encounter")}
        if n.get("shop") is not None:
            sh = []
            for e in n["shop"]:
                if not e.get("stocked", True):
                    continue
                k = e.get("kind")
                if k == "card":
                    c = e.get("card") or {}
                    sh.append(["card", c.get("id"), e.get("cost"), int(c.get("upgrades") or 0)])
                elif k in ("relic", "potion"):
                    sh.append([k, e.get(k), e.get("cost"), 0])
                elif k == "card_removal":
                    sh.append([k, None, e.get("cost"), 0])
            d["shop"] = sh
        if n.get("treasureRelics") is not None:
            d["tre"] = list(n["treasureRelics"])
        if n.get("restOptions") is not None:
            d["rest"] = list(n["restOptions"])
        cr = n.get("combatRewards")
        if isinstance(cr, dict):
            d["rew"] = compact_rewards(cr.get("rewards")) if "rewards" in cr and not cr.get("error") else None
        nodes[str(n.get("coord"))] = d
    return {"kind": "nodes", "v": PEEK_VER, "nodes": nodes}


def _multiset_diff(a, b):
    """b − a 与 a − b（多重集）。"""
    from collections import Counter
    ca, cb = Counter(x for x in a if x), Counter(x for x in b if x)
    return sorted((cb - ca).elements()), sorted((ca - cb).elements())


def compact_outcome(oc, screen=None, aborted=False):
    """外壳 OutcomeState.DiffFrom 的结果 → {dhp, dmhp, mhp, hp_after, dgold, cadd/crem（紧凑牌对象）, radd, rrem, padd, prem, scr, abort}。"""
    oc = oc or {}
    return {"dhp": oc.get("dhp") or 0, "dmhp": oc.get("dmhp") or 0, "mhp": oc.get("mhp") or 0, "hp_after": oc.get("hp"),
            "dgold": oc.get("dgold") or 0, "cadd": [_card_min(c) for c in oc.get("cardsAdded") or []],
            "crem": [_card_min(c) for c in oc.get("cardsRemoved") or []], "radd": list(oc.get("relicsAdded") or []),
            "rrem": list(oc.get("relicsRemoved") or []), "padd": list(oc.get("potionsAdded") or []),
            "prem": list(oc.get("potionsRemoved") or []), "scr": screen, "abort": bool(aborted)}


def _brief_card(s):
    cid, _, up = str(s).partition("+")
    return {"id": cid, "upgrades": int(up or 0), "enchantment": None, "affliction": None}


def compact_event(result):
    """event_options / rest_options → {"kind": "event", "opts": {选项键: 结果[, "sel": 展开]}}。选项键：事件 = 选项序号，休息处 = 选项 ID。
    有 outcome（新外壳）就用它（牌带附魔）；没有就按 before / after 的牌组串做差（旧外壳，牌不带附魔）。"""
    opts = {}
    for o in result.get("options") or []:
        parts = str(o.get("action") or "").split(":")
        if len(parts) < 3 or parts[0] not in ("event", "rest"):
            continue
        k = parts[1] if parts[0] == "event" else parts[2]
        if isinstance(o.get("outcome"), dict):
            d = compact_outcome(o["outcome"], o.get("screen"), o.get("aborted"))
        else:
            b, a = o.get("before") or {}, o.get("after") or {}
            cadd, crem = _multiset_diff(b.get("deck") or [], a.get("deck") or [])
            radd, rrem = _multiset_diff(b.get("relics") or [], a.get("relics") or [])
            padd, prem = _multiset_diff(b.get("potions") or [], a.get("potions") or [])
            d = {"dhp": (a.get("hp") or 0) - (b.get("hp") or 0), "dmhp": (a.get("maxHp") or 0) - (b.get("maxHp") or 0),
                 "mhp": b.get("maxHp") or 0, "hp_after": a.get("hp"), "dgold": (a.get("gold") or 0) - (b.get("gold") or 0),
                 "cadd": [_brief_card(x) for x in cadd], "crem": [_brief_card(x) for x in crem], "radd": radd, "rrem": rrem,
                 "padd": padd, "prem": prem, "scr": o.get("screen"), "abort": bool(o.get("aborted"))}
        sel = o.get("select")
        if isinstance(sel, dict):
            d["sel"] = {"ctx": sel.get("context"), "multi": bool(sel.get("multi")),
                        "cands": [compact_outcome(c.get("outcome"), c.get("screen"), c.get("aborted")) for c in sel.get("cands") or []]}
        opts[k] = d
    return {"kind": "event", "v": PEEK_VER, "opts": opts}


def compact_select(result, scr):
    """select_outcomes → {"kind": "select", ctx, multi, "cands": {牌身份串: 结果}}。牌身份串 = policy_dataset.card_ident（候选的 fields 能拼出来）；
    同身份的几张牌（如两张打击）结果相同，取第一张。"""
    from ..data.policy_dataset import card_ident

    opts = scr.get("options") or []
    cands = {}
    for c in result.get("cands") or []:
        parts = str(c.get("action") or "").split(":")
        try:
            idx = int(parts[2])
        except (IndexError, ValueError):
            continue
        card = opts[idx] if 0 <= idx < len(opts) else None
        if not card:
            continue
        cands.setdefault(card_ident(card), compact_outcome(c.get("outcome"), c.get("screen"), c.get("aborted")))
    return {"kind": "select", "v": PEEK_VER, "ctx": result.get("context"), "multi": bool(result.get("multi")), "cands": cands}


def fetch_peek(sh, resp, stats=None):
    """在外壳上为当前界面取一次预看并压缩；不取的界面、或外壳不支持（如本房间已打过战斗、没有进房快照）时 None。
    stats：可选 dict，累计 n / ms / err，另按界面分 by_screen（量开销用）。外壳死掉 / 这一局中止照常抛出。"""
    import time

    from ..host_client.client import ShellError

    screen = resp.get("screen")
    scr = (resp.get("observation") or {}).get("screen") or {}
    q = peek_queries(screen, scr)
    if q is None:
        return None
    t0 = time.perf_counter()
    try:
        r = sh.call("peek", queries=q)
    except ShellError as e:
        if stats is not None:
            stats["err"] = stats.get("err", 0) + 1
            stats.setdefault("err_codes", {})[e.code] = stats.get("err_codes", {}).get(e.code, 0) + 1
        if e.code == "run_aborted":
            raise
        return None
    finally:
        if stats is not None:
            dt = (time.perf_counter() - t0) * 1000
            stats["n"] = stats.get("n", 0) + 1
            stats["ms"] = stats.get("ms", 0.0) + dt
            bs = stats.setdefault("by_screen", {}).setdefault(screen, [0, 0.0, 0.0])
            bs[0] += 1
            bs[1] += dt
            bs[2] = max(bs[2], dt)
    res = (r.get("results") or [{}])[0]
    k = res.get("kind")
    if k == "nodes":
        return compact_nodes(res)
    if k == "select_outcomes":
        return compact_select(res, scr)
    return compact_event(res)


# ---------------------------------------------------------------- 编：候选动作

def _node(peek, col, row):
    if not isinstance(peek, dict) or peek.get("kind") != "nodes":
        return None
    return (peek.get("nodes") or {}).get(f"{col},{row}")


def map_peek(peek, a, obs, vocab):
    """选路候选（kind == map）：(a_pkroom, a_pkevt, a_pkent[S_MAP], a_pkcont[F_PKMAP])。没有预看时全 0。"""
    ent = np.zeros(S_MAP, np.int64)
    cont = np.zeros(F_PKMAP, np.float32)
    n = _node(peek, a.get("col"), a.get("row")) if a.get("kind") == "map" else None
    if n is None:
        return PAD, PAD, ent, cont
    room = vocab.lookup("peek_room", n.get("rt")) if (n.get("rt") and "peek_room" in vocab.index) else PAD
    evt = vocab.lookup("a_event", n.get("ev")) if (n.get("ev") and "a_event" in vocab.index) else PAD
    shop = n.get("shop") or []
    E = vocab.entity
    lists = [[x[1] for x in shop if x[0] == "relic"], [x[1] for x in shop if x[0] == "card"],
             [x[1] for x in shop if x[0] == "potion"], n.get("tre") or [], [n["enc"]] if n.get("enc") else []]
    pre = ("RELIC", "CARD", "POT", "RELIC", "ENC")
    out = []
    for (seg, k), xs, p in zip(MAP_SEGS, lists, pre):
        row = [E(p, x) for x in xs[:k] if x]
        out += row + [PAD] * (k - len(row))
    ent[:] = out
    gold = (obs.get("player") or {}).get("gold") or 0
    cont[0] = 1.0
    cont[1] = 1.0 if (a.get("pointType") == "Unknown" and n.get("rt")) else 0.0
    if shop:
        def mn(kind):
            cs = [float(x[2] or 0) for x in shop if x[0] == kind]
            return min(cs) / 300.0 if cs else 0.0
        cont[2], cont[3], cont[4] = mn("relic"), mn("card"), mn("card_removal")
        cont[5] = min(sum(1 for x in shop if (x[2] or 0) <= gold), 10) / 5.0
    return room, evt, ent, cont


def reward_peek(peek, a, obs, vocab):
    """选路候选是战斗格时的战后奖励：(a_rwent[S_REW], a_rwcont[F_PKREW])。没有 / 不可靠（REWARD_UNRELIABLE_RELICS 在场）时全 0。"""
    ent = np.zeros(S_REW, np.int64)
    cont = np.zeros(F_PKREW, np.float32)
    n = _node(peek, a.get("col"), a.get("row")) if a.get("kind") == "map" else None
    if n is None or not isinstance(n.get("rew"), dict):
        return ent, cont
    have = {r.get("id") for r in (obs.get("player") or {}).get("relics") or []}
    if have & REWARD_UNRELIABLE_RELICS:
        return ent, cont
    rw = n["rew"]
    E = vocab.entity
    out = []
    for (seg, k), xs, p in zip(REW_SEGS, ([c[0] for c in rw.get("cards") or []], rw.get("potions") or [], rw.get("relics") or []),
                               ("CARD", "POT", "RELIC")):
        row = [E(p, x) for x in xs[:k] if x]
        out += row + [PAD] * (k - len(row))
    ent[:] = out
    bad_gold = n.get("enc") in REWARD_GOLD_UNRELIABLE_ENC
    cont[0] = 1.0
    cont[1] = 0.0 if bad_gold else min(float(rw.get("gold") or 0), 500.0) / 100.0
    cont[2] = min(int(rw.get("n_card") or 0), 4) / 2.0
    cont[3] = 1.0 if bad_gold else 0.0
    return ent, cont


def _cid(c):
    return c.get("id") if isinstance(c, dict) else str(c).split("+", 1)[0]


def outcome_gain(o, scat):
    """一个结果的估值增益：Σ card_val(得到的牌) − Σ card_val(失去的牌)。"""
    from ..search.scoring import card_val

    def v(c):
        c = c if isinstance(c, dict) else _brief_card(c)
        try:
            return float(card_val({"id": c.get("id"), "upgrades": c.get("upgrades") or 0, "enchantment": c.get("enchantment")}, scat))
        except Exception:
            return 0.0
    return sum(v(c) for c in o.get("cadd") or []) - sum(v(c) for c in o.get("crem") or [])


def select_summary(sel, scat):
    """事件 / 休息处选项引出的选牌展开 → (增益最大的 4 个结果牌 ID, [有展开, 候选数 / 10, 最大增益 / 5, 平均增益 / 5, 可多选])。
    可多选的界面（max > 1）单张结果不代表一起选的结果（选第二张时随机数已被第一张消耗），结果牌与增益置空，只留标志位。"""
    if not isinstance(sel, dict):
        return [], [0.0] * 5
    cands = [c for c in sel.get("cands") or [] if not c.get("abort")]
    if sel.get("multi"):
        return [], [1.0, min(len(cands), 30) / 10.0, 0.0, 0.0, 1.0]
    if not cands:
        return [], [1.0, 0.0, 0.0, 0.0, 0.0]
    g = [(outcome_gain(c, scat), c) for c in cands]
    g.sort(key=lambda x: -x[0])
    best = []
    for _, c in g:
        best += [_cid(x) for x in c.get("cadd") or []][:1]
        if len(best) >= 4:
            break
    gains = [x for x, _ in g]
    return best, [1.0, min(len(cands), 30) / 10.0, float(np.clip(max(gains) / 5.0, -3, 3)),
                  float(np.clip(sum(gains) / len(gains) / 5.0, -3, 3)), 0.0]


def event_peek(peek, a, vocab, scat=None):
    """事件 / 休息处候选（kind == event / rest）：(a_eoent[S_EV], a_eocont[F_PKEV])。没有预看时全 0。"""
    ent = np.zeros(S_EV, np.int64)
    cont = np.zeros(F_PKEV, np.float32)
    if a.get("kind") not in ("event", "rest") or not isinstance(peek, dict) or peek.get("kind") != "event":
        return ent, cont
    key = str(a.get("option")) if a.get("kind") == "event" else str(a.get("optionId"))
    o = (peek.get("opts") or {}).get(key)
    if o is None:
        return ent, cont
    best, sc = select_summary(o.get("sel"), scat) if scat is not None else ([], [0.0] * 5)
    E = vocab.entity
    out = []
    for (seg, k), xs, p in zip(EV_SEGS, ([_cid(x) for x in o.get("cadd") or []], [_cid(x) for x in o.get("crem") or []],
                                         o.get("radd") or [], o.get("rrem") or [], o.get("padd") or [], best),
                               ("CARD", "CARD", "RELIC", "RELIC", "POT", "CARD")):
        row = [E(p, x) for x in xs[:k] if x]
        out += row + [PAD] * (k - len(row))
    ent[:] = out
    mhp = max(1, int(o.get("mhp") or 1))
    scr = o.get("scr")
    cont[0] = 1.0
    cont[1] = float(np.clip((o.get("dhp") or 0) / mhp, -1.5, 1.5))
    cont[2] = float(np.clip((o.get("dmhp") or 0) / 10.0, -3, 3))
    cont[3] = float(np.clip((o.get("dgold") or 0) / 100.0, -5, 5))
    cont[4] = min(len(o.get("cadd") or []), 6) / 3.0
    cont[5] = min(len(o.get("crem") or []), 6) / 3.0
    cont[6] = 1.0 if scr == "card_select" else 0.0
    cont[7] = 1.0 if scr in ("rewards", "card_reward", "choose_bundle") else 0.0
    cont[8] = 1.0 if scr == "combat" else 0.0
    cont[9] = 1.0 if (o.get("abort") or scr == "game_over" or (o.get("hp_after") is not None and o["hp_after"] <= 0)) else 0.0
    cont[10:15] = sc
    return ent, cont


def select_peek(peek, a, card, cat, vocab, table, scat):
    """选牌候选（card_select_pick / add）「只选它」之后：(a_slctok 结果牌的牌键表行号, a_slench 结果牌附魔（cand_ench 表）,
    a_slent[S_SEL], a_slcont[F_PKSEL])。没有预看、或可多选的界面（单张结果不代表一起选）时全 0。
    结果牌 = 得到的第一张牌（变化 → 变成的牌、升级 → 升级后的牌、附魔 → 附上附魔的牌；移除没有结果牌）。"""
    from .macro_features import card_key
    from .policy_features import _norm_card, card_mod_ids
    from ..data.policy_dataset import card_ident

    ent = np.zeros(S_SEL, np.int64)
    cont = np.zeros(F_PKSEL, np.float32)
    if (a.get("kind") not in ("card_select_pick", "card_select_add") or not isinstance(peek, dict) or peek.get("kind") != "select"
            or peek.get("multi") or not card):
        return 0, PAD, ent, cont
    o = (peek.get("cands") or {}).get(card_ident(card))
    if o is None or o.get("abort"):
        return 0, PAD, ent, cont
    adds = [c if isinstance(c, dict) else _brief_card(c) for c in o.get("cadd") or []]
    ctok, ench = 0, PAD
    if adds and adds[0].get("id"):
        rc = _norm_card(dict(adds[0]), cat)
        ctok = table.intern(card_key(rc))
        ench = card_mod_ids(rc, vocab)[0]
    E = vocab.entity
    out = []
    for (seg, k), xs, p in zip(SEL_SEGS, ([c.get("id") for c in adds], o.get("radd") or []), ("CARD", "RELIC")):
        row = [E(p, x) for x in xs[:k] if x]
        out += row + [PAD] * (k - len(row))
    ent[:] = out
    mhp = max(1, int(o.get("mhp") or 1))
    cont[0] = 1.0
    cont[1] = float(np.clip(outcome_gain(o, scat) / 5.0, -3, 3))
    cont[2] = min(len(adds), 4) / 2.0
    cont[3] = float(np.clip((o.get("dgold") or 0) / 100.0, -5, 5))
    cont[4] = float(np.clip((o.get("dmhp") or 0) / 10.0, -3, 3))
    cont[5] = float(np.clip((o.get("dhp") or 0) / mhp, -1.5, 1.5))
    return ctok, ench, ent, cont


# ---------------------------------------------------------------- 编：状态

def upcoming_ancient_act(obs):
    """接下来要遇到的先古之民在第几幕（0 起下标）：本幕的先古之民房还没进（本幕地图上还没走过任何格）= 本幕，否则下一幕。"""
    a = max(1, int((obs.get("run") or {}).get("act") or 1))
    cur = (obs.get("map") or {}).get("current")
    return a - 1 if not cur else a


def ancient_options_ids(obs, vocab):
    """接下来那位先古之民（upcoming_ancient_act）：[是谁（omni_ancient 表）, 3 个选项键（a_optkey 表）, 3 件遗物（主干实体表）]。
    观测里没有 ancientOptions（旧外壳 / 旧记录）、或词表缺表时对应位 0；先古之民本人照样给（与 v3 的 x_ancient 同一取法、不同的幕）。"""
    from .policy_features import option_key

    out = np.zeros(1 + 2 * N_ANCOPT, np.int64)
    acts = (obs.get("omniscient") or {}).get("acts") or []
    i = upcoming_ancient_act(obs)
    if i >= len(acts):
        return out
    ac = acts[i] or {}
    if ac.get("ancient") and "omni_ancient" in vocab.index:
        out[0] = vocab.lookup("omni_ancient", ac["ancient"])
    ao = ac.get("ancientOptions")
    if isinstance(ao, dict):
        ev = ao.get("event") or ac.get("ancient")
        for j, o in enumerate((ao.get("options") or [])[:N_ANCOPT]):
            ok = option_key(ev, o.get("textKey"))
            if ok and "a_optkey" in vocab.index:
                out[1 + j] = vocab.lookup("a_optkey", ok)
            if o.get("relic"):
                out[1 + N_ANCOPT + j] = vocab.entity("RELIC", o["relic"])
    return out


def deck_stats(obs, cat):
    """牌组结构统计（F_DECK = 30 维，计数 / 10）：费用 0 / 1 / 2 / 3+ / X / 不能打出（6），类型（5），关键词 DECK_KEYWORDS（7，按升级后的关键词），
    充能球：生成闪电 / 冰霜 / 黑暗 / 等离子 / 玻璃（5）、任何生成（1）、激发（1）、集中（1）、球位（1），已升级（1）、带附魔（1）、张数 / 40（1）。"""
    f = np.zeros(F_DECK, np.float32)
    deck = (obs.get("player") or {}).get("deck") or []
    for c in deck:
        cid = c.get("id")
        v = cat.card_view(c)
        kws = set(v.keywords) if v else set()
        cost = (v.cost if v else None)
        if "Unplayable" in kws or cost is None or str(cost).startswith("-"):
            f[5] += 1
        elif str(cost).upper() == "X":
            f[4] += 1
        else:
            try:
                ic = int(str(cost))
                f[min(ic, 3)] += 1
            except ValueError:
                f[5] += 1
        t = c.get("type") or ((cat.cards.get(cid) or {}).get("type"))
        if t in DECK_TYPES:
            f[6 + DECK_TYPES.index(t)] += 1
        for j, k in enumerate(DECK_KEYWORDS):
            if k in kws:
                f[11 + j] += 1
        for j, k in enumerate(("lightning", "frost", "dark", "plasma", "glass")):
            if cid in ORB_CHANNEL[k]:
                f[18 + j] += 1
        f[23] += cid in ORB_ANY_CHANNEL
        f[24] += cid in ORB_EVOKE
        f[25] += cid in ORB_FOCUS
        f[26] += cid in ORB_SLOTS
        f[27] += (c.get("upgrades") or 0) > 0
        f[28] += bool(c.get("enchantment"))
    f[:29] /= 10.0
    f[29] = len(deck) / 40.0
    return f
