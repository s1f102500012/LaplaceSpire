"""局外模型的状态特征（规格 3 第 4.3 节 (1) 状态序列部分），训练与推理共用的纯函数。

输入：外壳观测 `observation`（docs/host/protocol.md 第 3 节）+ 静态目录 `Catalog` + 词表 `Vocab`。
输出：一个状态的「紧凑编码」字典：
- 小枚举 / 实体 ID（GLOBAL 6 个离散键）、GLOBAL 连续 36 维；
- POTION 固定 5 槽；
- CARD 最多 64 张（以「牌键」表示，牌键 → 特征在 `CardTable` 里统一查表，省内存）；
- RELIC 最多 40 件；
- OMNI_UPCOMING 最多 6 个（实体 + slot_type）。

候选动作序列（4.3 (2)）这次不做。`CombatOracleNet` 的 9 维威胁特征按规格留全 0（第一维是开关位 has_combat_oracle）。
"""
from __future__ import annotations

import math
import warnings

import numpy as np

from ..data.catalog import BOSS_FLOOR, Catalog, first_numeric_var
from ..data.combat_dataset import card_features
from ..data.vocab import PAD, UNK, Vocab, build_vocab

MAX_CARDS = 64
MAX_RELICS = 40
N_POT = 5
MAX_OMNI = 8
F_MACRO_GLOBAL = 36
F_POT = 2
F_RELIC = 4
N_COMBAT_FEATS = 9
COMBAT_FEAT_OFFSET = F_MACRO_GLOBAL - N_COMBAT_FEATS  # 27

SCREEN_KINDS = ["card_reward", "card_select", "choose_bundle", "combat", "crystal_sphere", "event", "fake_merchant",
                "game_over", "map", "rest_site", "rewards", "shop", "treasure"]
SLOT_TYPES = ["act_elite_1", "act_elite_2", "act_boss", "act3_boss", "act3_second_boss", "dominion_next", "dominion_final",
              "final_boss"]
# 全知模式：full = v1 的全量（精英、首领、领域）；boss = 只留本幕首领与最终首领（v1.1 默认，精英序列几乎是种子指纹）；none = 全去掉
OMNI_SLOTS = {
    "full": {"act_elite_1", "act_elite_2", "act_boss", "act3_boss", "act3_second_boss", "dominion_next", "dominion_final"},
    "boss": {"act_boss", "final_boss"},
    # boss + 恐惧模式的下一幕 / 最终幕领域（PPO 试点用）；标准模式观测里没有领域 token，与 boss 完全相同
    "boss_dom": {"act_boss", "final_boss", "dominion_next", "dominion_final"},
    # boss_dom + 本幕接下来两只未打精英（策略输入 v2）。注意精英不进注意力序列：走旁路 x_elite（见 elite_ids、
    # MacroPolicyNet.elite_proj，零初始化，升级前后输出严格相同），注意力里的 OMNI token 与 boss_dom 完全一样
    "boss_dom_elite": {"act_boss", "final_boss", "dominion_next", "dominion_final"},
    # boss_dom_elite + 前方首领旁路（策略输入 v3：槽 0 第二幕首领、槽 1 第三幕第一只首领）。同样不进注意力序列：走旁路
    # x_ahead（见 ahead_boss_ids、MacroPolicyNet.ahead_proj，零初始化），注意力里的 OMNI token 仍与 boss_dom 完全一样
    "boss_dom_elite_ahead": {"act_boss", "final_boss", "dominion_next", "dominion_final"},
    # boss_dom_elite + 策略输入 v3 的全部五组旁路（前方首领、本幕小怪、遗物袋队首、本幕事件队列、下一幕先古之民），见 SIDE_GROUPS
    "boss_dom_elite_omni": {"act_boss", "final_boss", "dominion_next", "dominion_final"},
    # boss_dom_elite_omni + 策略输入 v4 的五组（外壳预看三组、先古之民选项、牌组结构统计），见 macro_policy.V4_GROUPS
    "boss_dom_elite_omni4": {"act_boss", "final_boss", "dominion_next", "dominion_final"},
    "none": set(),
}
# 精英序列走旁路的全知模式
ELITE_SIDE_MODES = {"boss_dom_elite", "boss_dom_elite_ahead", "boss_dom_elite_omni", "boss_dom_elite_omni4"}
N_ELITE_SIDE = 2
# 策略输入 v3 的旁路组（都不进注意力序列，各自零初始化加到 GLOBAL token；顺序 = 模型里注册参数的顺序，不能改）：
#   组名: (状态字段, 槽位数, 取值表)。取值表 entity = 主干共享实体表；a_event = 策略头事件表的行号（嵌入是独立的 evq_emb）；
#   omni_ancient = 新开的先古之民表
N_AHEAD_SIDE, N_NORMAL_SIDE, N_EVQ_SIDE = 2, 3, 3
# 遗物袋槽位 (袋, 稀有度, 位置)：位置 0 = 队首、-1 = 队尾、-2 = 倒数第二。r029 的 286 局实测：
# - 战斗 / 宝箱 / 事件给的遗物是队首（player 与 shared 的 common / uncommon / rare）；
# - 商店货架（每次 3 件）来自进店前 player 袋的队尾：shop 队尾 848/848 次、common 队尾 586 + 倒数第二 235、
#   uncommon 队尾 431 + 倒数第二 113、rare 队尾 243（倒数第二只 36，不带）；shared 袋各位置都只有几十次，不带；
# - shared.shop / shared.event 删掉（shared.event 在样本里恒为同一件）；shared.ancient 队首先留。
RELIC_BAG_SLOTS = ([("player", r, 0) for r in ("common", "uncommon", "rare")]
                   + [("shared", r, 0) for r in ("common", "uncommon", "rare")]
                   + [("player", r, -1) for r in ("shop", "common", "uncommon", "rare")]
                   + [("player", "common", -2), ("player", "uncommon", -2)]
                   + [("shared", "ancient", 0)])
SIDE_GROUPS = {
    "ahead": ("x_ahead", N_AHEAD_SIDE, "entity"),
    "normal": ("x_normal", N_NORMAL_SIDE, "entity"),
    "relic": ("x_relic", len(RELIC_BAG_SLOTS), "entity"),
    "evq": ("x_evq", N_EVQ_SIDE, "a_event"),
    "ancient": ("x_ancient", 1, "omni_ancient"),
}
# 全知模式缺省开哪几组（升级时 --groups 可以另选任意子集）
SIDE_GROUPS_BY_MODE = {"boss_dom_elite_ahead": ("ahead",), "boss_dom_elite_omni": tuple(SIDE_GROUPS),
                       "boss_dom_elite_omni4": tuple(SIDE_GROUPS)}
# 策略输入 v4 各组的缺省（升级时 --groups4 可另选；组名见 macro_policy.V4_GROUPS）
V4_GROUPS_BY_MODE = {"boss_dom_elite_omni4": ("pk_map", "pk_rew", "pk_ev", "pk_sel", "anc_opt", "deck")}
# 先古之民（不在静态目录的事件表里，单开一张小表；表外的记 <UNK>）
ANCIENTS = ["DARV", "NEOW", "NONUPEIPE", "OROBAS", "PAEL", "TANX", "TEZCATARA", "VAKUU"]
# 来源 / 策略：束搜索各版本合成一个 beam；贪心按策略名。新策略名不在表里时按 <UNK>。
KNOWN_SOURCES = ["beam", "Balanced", "EpsilonExplore", "GreedyElite", "ThinDeck"]
# G_CAT 列：character, game_mode, screen_kind, act_dominion, curr_act_boss(ENC), final_boss(ENC), source
G_CAT_FINAL_BOSS = 5
G_CAT_SOURCE = 6
# 残差基线的线性特征（不含角色 / 来源独热，那两样在模型里由 g_cat 现做）
LIN_NAMES = ["hp_frac", "floor", "act2", "act3", "deck_size", "upgraded_frac", "attack_frac", "skill_frac", "power_frac",
             "curse_cnt", "avg_cost", "relic_cnt", "max_hp", "gold", "v0_deck", "v0_total"]
F_LIN = len(LIN_NAMES)
# 战斗遥测（v1.2，见 data/macro_dataset.telemetry）：只用当前步以前的战斗
F_TEL = 8


def build_macro_vocab(cat: Catalog, dominions: list[str] | None = None, sources: list[str] | None = None) -> Vocab:
    """在战斗代理模型的词表上加 screen_kind / slot_type / source 三张表，dominion 表补上目录外见到的领域 ID。"""
    base = build_vocab(cat, [])
    tables = dict(base.tables)
    tables["screen_kind"] = ["<PAD>", "<UNK>"] + SCREEN_KINDS
    tables["slot_type"] = ["<PAD>", "<UNK>"] + SLOT_TYPES
    tables["source"] = ["<PAD>", "<UNK>"] + KNOWN_SOURCES + sorted(set(sources or []) - set(KNOWN_SOURCES))
    doms = sorted({d for d in (dominions or []) if d} | set(tables["dominion"][2:]))
    tables["dominion"] = ["<PAD>", "<UNK>"] + doms
    meta = dict(base.meta)
    meta["macro"] = 1
    return Vocab(tables, base.keywords, base.var_groups, meta)


# ---------------------------------------------------------------- 牌键表


def card_key(c: dict) -> tuple:
    ench = c.get("enchantment") or {}
    aff = c.get("affliction")
    aff_id = aff.get("id") if isinstance(aff, dict) else (None if aff is None else str(aff))
    aff_amt = aff.get("amount") if isinstance(aff, dict) else None
    return (c.get("id"), int(c.get("upgrades") or 0), ench.get("id"), ench.get("amount"), aff_id, aff_amt,
            c.get("growth"), c.get("type"), c.get("rarity"))


def key_to_card(k: tuple) -> dict:
    cid, up, eid, eamt, aid, aamt, growth, ctype, rar = k
    return {"id": cid, "upgrades": up, "enchantment": ({"id": eid, "amount": eamt} if eid else None),
            "affliction": ({"id": aid, "amount": aamt} if aid else None), "growth": growth, "type": ctype, "rarity": rar}


class CardTable:
    """牌键 → 行号（0 号行是补齐用的空牌）。特征矩阵按需生成，训练与推理同一套 `card_features`。"""

    def __init__(self):
        self.keys: list[tuple | None] = [None]
        self.index: dict[tuple, int] = {}

    def intern(self, k: tuple) -> int:
        i = self.index.get(k)
        if i is None:
            i = len(self.keys)
            self.index[k] = i
            self.keys.append(k)
        return i

    def __len__(self):
        return len(self.keys)

    def arrays(self, cat: Catalog, vocab: Vocab) -> dict:
        n = len(self.keys)
        F = vocab.n_card_feats
        out = {"id": np.zeros(n, np.int64), "type": np.zeros(n, np.int64), "rar": np.zeros(n, np.int64),
               "ench": np.zeros(n, np.int64), "affl": np.zeros(n, np.int64), "cont": np.zeros((n, F), np.float32)}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for i, k in enumerate(self.keys):
                if k is None:
                    continue
                c = key_to_card(k)
                out["id"][i] = vocab.entity("CARD", c["id"])
                out["type"][i] = vocab.lookup("card_type", c["type"])
                out["rar"][i] = vocab.lookup("rarity", c["rarity"])
                out["ench"][i] = vocab.entity("ENCH", (c["enchantment"] or {}).get("id"))
                out["affl"][i] = vocab.entity("AFFL", (c["affliction"] or {}).get("id"))
                out["cont"][i] = card_features(c, cat, vocab)
        return out


# ---------------------------------------------------------------- 地图摘要


def _parse(c):
    if not c:
        return None
    a, b = str(c).split(",")
    return int(a), int(b)


def map_summary(m: dict) -> list[float]:
    """从当前格出发（未入图时从第 0 行全部格出发）到本幕首领的可达子图：精英 / 休息 / 商店 / 问号数、最少战斗数。"""
    nodes = {(n["col"], n["row"]): n for n in (m or {}).get("nodes") or []}
    if not nodes:
        return [0.0] * 5
    cur = _parse((m or {}).get("current"))
    if cur is not None and cur in nodes:
        starts = [_parse(x) for x in nodes[cur].get("children") or []]
    else:
        r0 = min(r for _, r in nodes)
        starts = [k for k in nodes if k[1] == r0]
    seen, stack = set(), [s for s in starts if s in nodes]
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        stack += [c for c in (_parse(x) for x in nodes[k].get("children") or []) if c in nodes and c not in seen]
    cnt = {"Elite": 0, "RestSite": 0, "Shop": 0, "Unknown": 0}
    for k in seen:
        t = nodes[k]["type"]
        if t in cnt:
            cnt[t] += 1
    # 最少战斗数：DAG 上按行倒序 DP
    memo = {}
    for k in sorted(seen, key=lambda k: -k[1]):
        ch = [c for c in (_parse(x) for x in nodes[k].get("children") or []) if c in seen]
        here = 1 if nodes[k]["type"] in ("Monster", "Elite") else 0
        memo[k] = here + (min(memo[c] for c in ch) if ch else 0)
    mc = min((memo[s] for s in starts if s in memo), default=0)
    return [min(cnt["Elite"], 10) / 5.0, min(cnt["RestSite"], 10) / 5.0, min(cnt["Shop"], 8) / 4.0,
            min(cnt["Unknown"], 16) / 8.0, min(mc, 24) / 12.0]


F_MAP_PATH = 11
MAP_PATH_NAMES = ["next_all_elite", "next_any_rest", "next_any_shop", "rest_reachable", "fights_to_rest", "elites_to_rest",
                  "min_elites_boss", "max_elites_boss", "max_rests_boss", "max_shops_boss", "last_row_rest"]


def map_paths(m: dict, col, row) -> list[float]:
    """选路候选格 (col, row) 出发、在本幕地图 DAG 上算的下游走法（策略输入 v2，F_MAP_PATH = 11 维）。
    走法 = 从该格（含该格本身）沿 children 走到首领格（type == Boss；图里没有首领格时走到没有 children 的格）。
    0 下一行（该格的 children）全是精英；1 下一行有火堆；2 下一行有商店；
    3 能到火堆（该格本身是火堆也算）；
    4 到最近火堆的最少战斗数（Monster / Elite 格计数，含该格、不含火堆本身；该格是火堆 = 0），min(x, 6) / 3，到不了 = 2.0；
    5 到最近火堆前必打的精英数（按最少精英的走法），min(x, 4) / 2，到不了 = 2.0；
    6 / 7 到首领的最少 / 最多精英数，min(x, 6) / 3；8 到首领的最多火堆数，min(x, 6) / 3；9 最多商店数，min(x, 4) / 2；
    10 首领前最后一行（首领行 − 1）能否到火堆（该格就在那一行时看它自己；该格在首领行或更后 = 0）。
    该格不在图里（或图为空）时全 0。纯 Python，单次 O(格数)。"""
    nodes = {(n["col"], n["row"]): n for n in (m or {}).get("nodes") or []}
    try:
        c = (int(col), int(row))
    except (TypeError, ValueError):
        return [0.0] * F_MAP_PATH
    if c not in nodes:
        return [0.0] * F_MAP_PATH
    kids = {}

    def ch(k):
        v = kids.get(k)
        if v is None:
            v = kids[k] = [x for x in (_parse(y) for y in nodes[k].get("children") or []) if x in nodes]
        return v

    seen, stack = set(), [c]
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        stack += [x for x in ch(k) if x not in seen]
    bosses = [k for k, n in nodes.items() if n.get("type") == "Boss"]
    boss_row = max(k[1] for k in bosses) if bosses else max(k[1] for k in nodes)
    last_row = boss_row - 1
    reach_boss = any(nodes[k].get("type") == "Boss" for k in seen)
    INF = float("inf")
    t = lambda k: nodes[k].get("type")
    mn_e, mx_e, mx_r, mx_s, f_rest, e_rest, last = {}, {}, {}, {}, {}, {}, {}
    for k in sorted(seen, key=lambda k: -k[1]):
        cs = ch(k)
        ty = t(k)
        isE, isR, isS = ty == "Elite", ty == "RestSite", ty == "Shop"
        isF = ty in ("Monster", "Elite")
        # 到首领的走法：只沿能到首领的 children（图里没有首领格时沿全部 children 走到底）
        if reach_boss:
            good = [x for x in cs if x in mn_e]
            if ty != "Boss" and not good:
                continue                       # 这一格到不了首领：不进首领类 DP
        else:
            good = cs
        mn_e[k] = isE + (min(mn_e[x] for x in good) if good else 0)
        mx_e[k] = isE + (max(mx_e[x] for x in good) if good else 0)
        mx_r[k] = isR + (max(mx_r[x] for x in good) if good else 0)
        mx_s[k] = isS + (max(mx_s[x] for x in good) if good else 0)
    for k in sorted(seen, key=lambda k: -k[1]):
        cs = ch(k)
        ty = t(k)
        if ty == "RestSite":
            f_rest[k], e_rest[k] = 0, 0
        else:
            f_rest[k] = (ty in ("Monster", "Elite")) + min((f_rest[x] for x in cs), default=INF)
            e_rest[k] = (ty == "Elite") + min((e_rest[x] for x in cs), default=INF)
        if k[1] == last_row:
            last[k] = ty == "RestSite"
        elif k[1] < last_row:
            last[k] = any(last[x] for x in cs)
        else:
            last[k] = False
    nxt = [t(x) for x in ch(c)]
    fr, er = f_rest[c], e_rest[c]
    return [1.0 if nxt and all(x == "Elite" for x in nxt) else 0.0, 1.0 if "RestSite" in nxt else 0.0,
            1.0 if "Shop" in nxt else 0.0, 1.0 if fr < INF else 0.0,
            min(fr, 6) / 3.0, min(er, 4) / 2.0,
            min(mn_e.get(c, 0), 6) / 3.0, min(mx_e.get(c, 0), 6) / 3.0, min(mx_r.get(c, 0), 6) / 3.0,
            min(mx_s.get(c, 0), 4) / 2.0, 1.0 if last[c] else 0.0]


# ---------------------------------------------------------------- 状态编码


def _cur_act(obs) -> dict:
    acts = (obs.get("omniscient") or {}).get("acts") or []
    a = (obs.get("run") or {}).get("act") or 1
    return acts[a - 1] if 0 < a <= len(acts) else {}


def _int_cost(s):
    try:
        return int(str(s))
    except (TypeError, ValueError):
        return None


def global_cont(obs: dict, cat: Catalog, combat_feats: list[float] | None = None) -> list[float]:
    run = obs.get("run") or {}
    p = obs.get("player") or {}
    hp, mhp = p.get("hp") or 0, max(1, p.get("maxHp") or 1)
    act = max(1, min(3, run.get("act") or 1))
    floor = run.get("floor") or 0
    deck = p.get("deck") or []
    n = max(1, len(deck))
    types = [c.get("type") for c in deck]
    costs = []
    for c in deck:
        v = cat.card_view(c)
        ic = _int_cost(v.cost) if v else None
        if ic is not None and ic >= 0:
            costs.append(ic)
    slots = list(p.get("potionSlots") or [])
    cur = _cur_act(obs)
    f = [
        float(np.clip(hp / mhp, 0, 1.5)), hp / 100.0, mhp / 100.0, min(p.get("gold") or 0, 1500) / 300.0,
        act / 3.0, floor / 50.0, (run.get("actFloor") or 0) / 17.0,
        max(0, BOSS_FLOOR[act][0] - floor) / 17.0, len(deck) / 40.0,
        sum(1 for c in deck if (c.get("upgrades") or 0) > 0) / n,
        types.count("Attack") / n, types.count("Skill") / n, types.count("Power") / n,
        min(sum(1 for t in types if t in ("Curse", "Status")), 10) / 5.0,
        (sum(costs) / len(costs) if costs else 0.0) / 3.0, (run.get("ascension") or 0) / 10.0,
        # 资源与模式
        sum(1 for x in slots if x) / 5.0, sum(1 for x in slots if not x) / 5.0, len(p.get("relics") or []) / 25.0,
        1.0 if run.get("gameMode") == "Dread" else 0.0, 1.0 if cur.get("secondBoss") else 0.0,
        1.0 if (obs.get("screenKind") == "card_select" and (obs.get("screen") or {}).get("inCombat")) else 0.0,
    ]
    f += map_summary(obs.get("map") or {})
    cf = list(combat_feats) if combat_feats is not None else [0.0] * N_COMBAT_FEATS
    assert len(cf) == N_COMBAT_FEATS
    f += cf
    assert len(f) == F_MACRO_GLOBAL, len(f)
    return f


def omni_tokens(obs: dict) -> list[tuple[str, str]]:
    """(slot_type, 实体键) 列表：本幕接下来 2 个未打精英、本幕首领、第三幕首领与第二首领、恐惧模式的下一幕 / 最终幕领域。"""
    om = obs.get("omniscient") or {}
    acts = om.get("acts") or []
    a = (obs.get("run") or {}).get("act") or 1
    cur = _cur_act(obs)
    out = []
    el = cur.get("elite") or []
    k = int(cur.get("eliteVisited") or 0)
    for j, e in enumerate(el[k:k + 2]):
        out.append((f"act_elite_{j + 1}", "ENC:" + e))
    if cur.get("boss"):
        out.append(("act_boss", "ENC:" + cur["boss"]))
    if len(acts) >= 3:
        if acts[2].get("boss"):
            out.append(("act3_boss", "ENC:" + acts[2]["boss"]))
        if acts[2].get("secondBoss"):
            out.append(("act3_second_boss", "ENC:" + acts[2]["secondBoss"]))
    if a < len(acts) and acts[a].get("dominion"):
        out.append(("dominion_next", "DOM:" + acts[a]["dominion"]))
    if len(acts) >= 3 and a < 3 and acts[2].get("dominion"):
        out.append(("dominion_final", "DOM:" + acts[2]["dominion"]))
    if len(acts) >= 3 and (acts[2].get("secondBoss") or acts[2].get("boss")):
        out.append(("final_boss", "ENC:" + (acts[2].get("secondBoss") or acts[2].get("boss"))))
    return out[:MAX_OMNI]


def elite_ids(obs: dict, vocab: Vocab) -> np.ndarray:
    """本幕接下来两只未打精英的实体行号（与 omni_tokens 的 act_elite_1 / act_elite_2 同一口径；没有的补 0）。
    只给 ELITE_SIDE_MODES 的旁路用（策略输入 v2）。"""
    out = np.zeros(N_ELITE_SIDE, np.int32)
    for st, key in omni_tokens(obs):
        if st in ("act_elite_1", "act_elite_2"):
            out[int(st[-1]) - 1] = vocab.entity("ENC", key.split(":", 1)[1])
    return out


def ahead_boss_ids(obs: dict, vocab: Vocab) -> np.ndarray:
    """前方首领旁路（策略输入 v3 的 ahead 组）的两个实体行号，空 = 0：
    - 槽 0 = 第二幕首领 acts[1].boss：只在第一幕非空（到了第二幕它就是 act_boss，注意力序列里已经有）；
      标准模式也照给（标准模式第一幕同样看不到第二幕首领）。
    - 槽 1 = 第三幕第一只首领 acts[2].boss：只在第一 / 二幕、且第三幕有第二只首领（恐惧模式）时非空。
      到了第三幕它就是 act_boss；标准模式没有第二只首领时 final_boss 取的就是 acts[2].boss，两种情况都已看得到，不重复给。
    所以两个槽位只给 boss_dom 看不到的首领；置零消融量的就是这部分额外信息。观测里没有对应幕或首领时为 0。"""
    out = np.zeros(N_AHEAD_SIDE, np.int32)
    acts = (obs.get("omniscient") or {}).get("acts") or []
    a = (obs.get("run") or {}).get("act") or 1
    if a == 1 and len(acts) >= 2 and acts[1].get("boss"):
        out[0] = vocab.entity("ENC", acts[1]["boss"])
    if a < 3 and len(acts) >= 3 and acts[2].get("boss") and acts[2].get("secondBoss"):
        out[1] = vocab.entity("ENC", acts[2]["boss"])
    return out


def _cur_act_idx(obs):
    return max(1, int((obs.get("run") or {}).get("act") or 1))


def normal_ids(obs: dict, vocab: Vocab) -> np.ndarray:
    """本幕接下来 N_NORMAL_SIDE 场未打小怪（acts[本幕].normal 从 normalVisited 起，与精英旁路同一口径）的实体行号，没有的补 0。"""
    out = np.zeros(N_NORMAL_SIDE, np.int32)
    cur = _cur_act(obs)
    nl = cur.get("normal") or []
    k = int(cur.get("normalVisited") or 0)
    for j, e in enumerate(nl[k:k + N_NORMAL_SIDE]):
        if e:
            out[j] = vocab.entity("ENC", e)
    return out


def relic_bag_ids(obs: dict, vocab: Vocab) -> np.ndarray:
    """遗物袋：RELIC_BAG_SLOTS 每个（袋, 稀有度, 位置）一个槽位，取 relicBags[袋].relic_id_lists[稀有度][位置]（ID 去掉 `RELIC.`
    前缀接主干实体表 RELIC:<ID>）；袋空、没有这个列表、或列表短到这个位置会和队首重叠（倒数第二要求长度 ≥ 2）时 0。
    槽位位置本身区分袋、稀有度与队首 / 队尾（投影按槽位分块）。"""
    out = np.zeros(len(RELIC_BAG_SLOTS), np.int32)
    bags = (obs.get("omniscient") or {}).get("relicBags") or {}
    for j, (bag, rar, pos) in enumerate(RELIC_BAG_SLOTS):
        lst = ((bags.get(bag) or {}).get("relic_id_lists") or {}).get(rar) or []
        if len(lst) < (1 if pos >= -1 else -pos) or pos >= len(lst):
            continue
        rid = lst[pos]
        if rid:
            rid = str(rid)
            out[j] = vocab.entity("RELIC", rid.split(".", 1)[1] if rid.startswith("RELIC.") else rid)
    return out


def event_queue_ids(obs: dict, vocab: Vocab) -> np.ndarray:
    """本幕问号房事件队列：acts[本幕].events 从 eventsVisited 起的前 N_EVQ_SIDE 个事件，查策略头的 a_event 表（表外 = UNK）；没有的补 0。"""
    out = np.zeros(N_EVQ_SIDE, np.int32)
    if "a_event" not in vocab.index:
        return out
    cur = _cur_act(obs)
    el = cur.get("events") or []
    k = int(cur.get("eventsVisited") or 0)
    for j, e in enumerate(el[k:k + N_EVQ_SIDE]):
        if e:
            out[j] = vocab.lookup("a_event", e)
    return out


def next_ancient_id(obs: dict, vocab: Vocab) -> np.ndarray:
    """下一幕的先古之民 acts[本幕].ancient（本幕 = 第 a 幕时取 acts[a]，0 起下标）查 omni_ancient 表（表外 = UNK）；
    最后一幕没有下一幕、观测里没有、或词表没有这张表时 0。"""
    out = np.zeros(1, np.int32)
    if "omni_ancient" not in vocab.index:
        return out
    acts = (obs.get("omniscient") or {}).get("acts") or []
    a = _cur_act_idx(obs)
    if a < len(acts) and acts[a].get("ancient"):
        out[0] = vocab.lookup("omni_ancient", acts[a]["ancient"])
    return out


def side_inputs(obs: dict, vocab: Vocab) -> dict:
    """策略输入 v3 的五组旁路输入（字段名见 SIDE_GROUPS）。全部算出来放进状态；模型只读自己 pcfg 里开着的组。"""
    return {"x_ahead": ahead_boss_ids(obs, vocab), "x_normal": normal_ids(obs, vocab), "x_relic": relic_bag_ids(obs, vocab),
            "x_evq": event_queue_ids(obs, vocab), "x_ancient": next_ancient_id(obs, vocab)}


def linear_features(obs: dict, g_cont: np.ndarray, v0: dict) -> list[float]:
    """残差基线的线性输入（LIN_NAMES 的顺序）。g_cont 是 global_cont 的结果，v0 是 scoring.node_scores 的结果。"""
    run = obs.get("run") or {}
    act = int(run.get("act") or 1)
    g = g_cont
    return [float(g[0]), float(g[5]), float(act == 2), float(act == 3), float(g[8]), float(g[9]), float(g[10]),
            float(g[11]), float(g[12]), float(g[13]), float(g[14]), float(g[18]), float(g[2]), float(g[3]),
            float(v0["_deck_score"]) / 50.0, (float(v0["total"]) - 100.0) / 50.0]


def encode_state(obs: dict, cat: Catalog, vocab: Vocab, table: CardTable, combat_feats: list[float] | None = None,
                 source: str | None = None, v0: dict | None = None) -> dict:
    """观测 → 紧凑编码（不补齐；牌以 CardTable 行号表示）。全知字段总是编进来，消融在批处理时按开关屏蔽。
    source：来源 / 策略名（beam 或贪心策略名；推理时填想要条件化的那一个）。v0：scoring.node_scores 的结果（线性项用）。"""
    run = obs.get("run") or {}
    p = obs.get("player") or {}
    cur = _cur_act(obs)
    acts = (obs.get("omniscient") or {}).get("acts") or []
    final_boss = None
    if len(acts) >= 3:
        final_boss = acts[2].get("secondBoss") or acts[2].get("boss")
    g_cat = [
        vocab.lookup("character", run.get("character")),
        vocab.lookup("game_mode", run.get("gameMode")),
        vocab.lookup("screen_kind", obs.get("screenKind")),
        vocab.dominion(cur.get("dominion")),
        vocab.entity("ENC", cur.get("boss")),
        vocab.entity("ENC", final_boss),
        vocab.lookup("source", source) if source else 0,
    ]
    slots = list(p.get("potionSlots") or [])[:N_POT]
    slots += [None] * (N_POT - len(slots))
    p_id, p_rar, p_cont = [], [], []
    for pid in slots:
        if not pid:
            p_id.append(PAD), p_rar.append(PAD), p_cont.append([0.0, 0.0])
            continue
        meta = cat.potions.get(pid) or {}
        mv = first_numeric_var(meta.get("vars"))
        p_id.append(vocab.entity("POT", pid))
        p_rar.append(vocab.lookup("rarity", meta.get("rarity")) if meta else UNK)
        p_cont.append([0.0 if mv is None else mv / 20.0, 1.0 if meta.get("vars") else 0.0])
    deck = list(p.get("deck") or [])
    if len(deck) > MAX_CARDS:
        warnings.warn(f"牌组 {len(deck)} 张，超过 {MAX_CARDS}，按顺序截断", stacklevel=2)
        deck = deck[:MAX_CARDS]
    c_tok = [table.intern(card_key(c)) for c in deck]
    r_id, r_rar, r_cont = [], [], []
    for x in (p.get("relics") or [])[:MAX_RELICS]:
        meta = cat.relics.get(x.get("id")) or {}
        ctr = x.get("counter")
        r_id.append(vocab.entity("RELIC", x.get("id")))
        r_rar.append(vocab.lookup("rarity", meta.get("rarity")) if meta else UNK)
        r_cont.append([math.log1p(min(x.get("stack") or 1, 20)), (min(ctr, 50) / 10.0) if isinstance(ctr, (int, float)) else 0.0,
                       1.0 if isinstance(ctr, (int, float)) else 0.0, 1.0 if meta.get("vars") else 0.0])
    g_cont = np.array(global_cont(obs, cat, combat_feats), np.float32)
    # 遭遇走共享实体表；领域不在实体表里，走 dominion 表（o_dom）
    o_id, o_slot, o_dom = [], [], []
    for st, key in omni_tokens(obs):
        pre, k = key.split(":", 1)
        o_id.append(vocab.entity("ENC", k) if pre == "ENC" else PAD)
        o_dom.append(vocab.dominion(k) if pre == "DOM" else PAD)
        o_slot.append(vocab.lookup("slot_type", st))
    return {
        "g_cat": np.array(g_cat, np.int32),
        "g_cont": g_cont,
        "x_lin": np.array(linear_features(obs, g_cont, v0), np.float32) if v0 is not None else np.zeros(F_LIN, np.float32),
        "p_id": np.array(p_id, np.int32), "p_rar": np.array(p_rar, np.int32),
        "p_cont": np.array(p_cont, np.float32).reshape(N_POT, F_POT),
        "c_tok": np.array(c_tok, np.int32),
        "r_id": np.array(r_id, np.int32), "r_rar": np.array(r_rar, np.int32),
        "r_cont": np.array(r_cont, np.float32).reshape(len(r_id), F_RELIC),
        "o_id": np.array(o_id, np.int32), "o_slot": np.array(o_slot, np.int32), "o_dom": np.array(o_dom, np.int32),
    }


def omni_slot_ids(vocab: Vocab, mode: str) -> set[int]:
    """全知模式 → 允许的 slot_type 行号集合。"""
    return {vocab.lookup("slot_type", x) for x in OMNI_SLOTS[mode]}


def collate_states(items: list[dict], ctab: dict, omni_ids: set[int] | None = None, use_combat: bool = False,
                   omni_dropout: float = 0.0, rng: np.random.Generator | None = None, device=None) -> dict:
    """collate_states_np 的 PyTorch 包装（训练用）。"""
    import torch

    out = collate_states_np(items, ctab, omni_ids, use_combat, omni_dropout, rng)
    t = {k: torch.from_numpy(np.ascontiguousarray(v)) for k, v in out.items()}
    if device is not None:
        t = {k: v.to(device) for k, v in t.items()}
    return t


def collate_states_np(items: list[dict], ctab: dict, omni_ids: set[int] | None = None, use_combat: bool = False,
                      omni_dropout: float = 0.0, rng: np.random.Generator | None = None) -> dict:
    """一批补齐成张量。ctab：`CardTable.arrays` 的结果（numpy）。
    omni_ids：允许的 OMNI slot_type 行号（`omni_slot_ids`）；None = 全部；空集 = 全知消融（OMNI 全无效、GLOBAL 最终首领嵌入置 0）。
    omni_dropout：训练时每个 OMNI token 以此概率失效（需要 rng）。
    use_combat=False：9 维威胁特征强制 0。总长 1+5+D+R+O 补到 8 的倍数（补在 OMNI 段）。纯 NumPy。"""
    B = len(items)
    no_omni = omni_ids is not None and len(omni_ids) == 0
    D = max(1, max(len(e["c_tok"]) for e in items))
    R = max(1, max(len(e["r_id"]) for e in items))
    O = 1 if no_omni else max(1, max(len(e["o_id"]) for e in items))
    L = 1 + N_POT + D + R + O
    O += (-L) % 8
    g_cat = np.stack([e["g_cat"] for e in items]).astype(np.int64)
    g_cont = np.stack([e["g_cont"] for e in items])
    if no_omni:
        g_cat[:, G_CAT_FINAL_BOSS] = PAD
    if not use_combat:
        g_cont = g_cont.copy()
        g_cont[:, COMBAT_FEAT_OFFSET:] = 0.0
    c_tok = np.zeros((B, D), np.int64)
    r_id = np.zeros((B, R), np.int64)
    r_rar = np.zeros((B, R), np.int64)
    r_cont = np.zeros((B, R, F_RELIC), np.float32)
    o_id = np.zeros((B, O), np.int64)
    o_slot = np.zeros((B, O), np.int64)
    o_dom = np.zeros((B, O), np.int64)
    c_valid = np.zeros((B, D), bool)
    r_valid = np.zeros((B, R), bool)
    o_valid = np.zeros((B, O), bool)
    for i, e in enumerate(items):
        n = len(e["c_tok"])
        c_tok[i, :n] = e["c_tok"]
        c_valid[i, :n] = True
        n = len(e["r_id"])
        r_id[i, :n], r_rar[i, :n], r_cont[i, :n] = e["r_id"], e["r_rar"], e["r_cont"]
        r_valid[i, :n] = True
        if not no_omni:
            n = len(e["o_id"])
            o_id[i, :n], o_slot[i, :n], o_dom[i, :n] = e["o_id"], e["o_slot"], e["o_dom"]
            keep = np.ones(n, bool) if omni_ids is None else np.isin(e["o_slot"], list(omni_ids))
            if omni_dropout > 0 and rng is not None and n:
                keep &= rng.random(n) >= omni_dropout
            o_valid[i, :n] = keep
    x_lin = np.stack([e["x_lin"] if "x_lin" in e else np.zeros(F_LIN, np.float32) for e in items])
    x_tel = np.stack([e["x_tel"] if "x_tel" in e else np.zeros(F_TEL, np.float32) for e in items])
    # 精英旁路（只有 ELITE_SIDE_MODES 的模型用；其余模型不读这一项）；全知消融时为 0
    x_elite = np.zeros((B, N_ELITE_SIDE), np.int64)
    if not no_omni:
        for i, e in enumerate(items):
            if "x_elite" in e:
                x_elite[i] = e["x_elite"]
    # 策略输入 v4 的状态输入：接下来那位先古之民与 3 个选项（全知，消融时 0）、牌组结构统计（不是全知）；旧状态没有 = 0
    from .peek_features import F_DECK, N_ANCOPT
    x_ancopt = np.zeros((B, 1 + 2 * N_ANCOPT), np.int64)
    x_deck = np.zeros((B, F_DECK), np.float32)
    for i, e in enumerate(items):
        if "x_ancopt" in e and not no_omni:
            x_ancopt[i] = e["x_ancopt"]
        if "x_deck" in e:
            x_deck[i] = e["x_deck"]
    # 策略输入 v3 的旁路组（只有 pcfg 里开了对应组的模型读）；全知消融时全 0
    sides = {}
    for key, n, _ in SIDE_GROUPS.values():
        x = np.zeros((B, n), np.int64)
        if not no_omni:
            for i, e in enumerate(items):
                if key in e:
                    x[i] = e[key]
        sides[key] = x
    out = {
        "g_cat": g_cat, "g_cont": g_cont, "x_lin": x_lin, "x_tel": x_tel, "x_elite": x_elite, **sides,
        "x_ancopt": x_ancopt, "x_deck": x_deck,
        "p_id": np.stack([e["p_id"] for e in items]).astype(np.int64),
        "p_rar": np.stack([e["p_rar"] for e in items]).astype(np.int64),
        "p_cont": np.stack([e["p_cont"] for e in items]),
        "p_valid": np.stack([e["p_id"] for e in items]) != PAD,
        "c_id": ctab["id"][c_tok], "c_type": ctab["type"][c_tok], "c_rar": ctab["rar"][c_tok],
        "c_ench": ctab["ench"][c_tok], "c_affl": ctab["affl"][c_tok], "c_cont": ctab["cont"][c_tok], "c_valid": c_valid,
        "r_id": r_id, "r_rar": r_rar, "r_cont": r_cont, "r_valid": r_valid,
        "o_id": o_id, "o_slot": o_slot, "o_dom": o_dom, "o_valid": o_valid,
    }
    return out
