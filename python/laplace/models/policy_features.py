"""局外动作策略头的候选动作特征（训练与推理共用；纯 NumPy，不 import torch）。

只管六类局外决策界面（card_reward、map、rest_site、shop / fake_merchant、event、非战斗内的 card_select），且合法动作 ≥ 2；
`is_policy_step` 判定。输入是外壳的合法动作条目（`legal_actions` 的元素，带 kind / key 与结构化字段）；数据抽取那边的
「规范化动作」只要保留这些字段（kind、card / item / upgrades / index / entryKind / cost / col / row / pointType /
optionId / option / event / textKey / proceed），本模块就能直接吃。

每个候选动作编成：
- a_kind：动作类别（ACTION_KINDS）；a_ent：主干共享实体表里的实体（牌 / 遗物 / 药水；其余 0）；
- a_meta：少量元信息（地图格类型、休息处选项、商店条目类别、选牌情境、卡牌奖励的替代项、事件选项序号 / 继续）；
- a_event：事件 ID（目录里的事件表）；a_ctok：牌键表行号（牌类动作；与状态里的牌共用 CardTable，走主干的 c_proj）；
- a_cont（12 维）：0 card_val / 5，1 牌组同名张数 / 3，2 升级次数 / 2，3 价格 / 300，4 价格 / 金币（裁到 3），5 买后余钱 / 300，
  6~10 地图：从该格出发的可达子图摘要（精英 / 休息 / 商店 / 问号 / 最少战斗数）；休息处：生命比例、下一格是否首领、可升级牌比例；
  跳过 / 离开 / 确认：牌组张数 / 40、金币 / 300；11 选项序号 / 6；
  12~15 只给离店（shop_leave / fake_merchant_leave）：买得起的遗物数 / 2、买得起且 card_val ≥ 2.5 的牌数 / 3、是否买得起删牌、(48 − 层数) / 48。
"""
from __future__ import annotations

import numpy as np

from ..data.vocab import PAD, UNK, Vocab
from .macro_features import CardTable, card_key, map_summary

POLICY_SCREENS = ("card_reward", "map", "rest_site", "shop", "fake_merchant", "event", "card_select")
ACTION_KINDS = ["card_reward_pick", "card_reward_alt", "card_select_pick", "card_select_add", "card_select_confirm",
                "card_select_none", "event", "map", "rest", "rest_leave", "shop_buy", "shop_remove", "shop_leave", "fake_merchant_buy",
                "fake_merchant_leave"]
META_TOKENS = (["pt:" + x for x in ("Monster", "Elite", "Unknown", "RestSite", "Shop", "Treasure", "Boss", "Ancient")]
               + ["rest:" + x for x in ("HEAL", "SMITH", "RESTORE", "LIFT", "DIG", "CLONE", "RECALL", "TOKE", "COOK")]
               + ["ek:" + x for x in ("card", "relic", "potion", "card_removal")]
               + ["ctx:" + x for x in ("FromDeckForUpgrade", "FromDeckForRemoval", "FromDeckForTransformation",
                                        "FromSimpleGridForRewards", "FromHandForDiscard", "FromChooseACardScreen",
                                        "FromDeckForEnchantment", "FromDeckGeneric")]
               + ["alt:" + x for x in ("Skip", "Reroll", "SingingBowl")]
               + [f"opt:{i}" for i in range(8)] + ["proceed", "src:reward"])
F_ACONT = 16
CARD_VAL_GOOD = 2.5


def shop_opportunity(obs: dict, scat) -> dict:
    """离店的机会成本（训练端、采样端、坏样本判定与商店指标共用）：货架上还买得起的遗物数、买得起且 card_val ≥ 2.5 的牌数、
    是否还买得起删牌、(48 − 层数) / 48。只看 stocked 的条目，价格 ≤ 当前金币算买得起。"""
    from ..search.scoring import card_val

    scr = obs.get("screen") or {}
    gold = (obs.get("player") or {}).get("gold") or 0
    relics = cards = 0
    removal = False
    any_afford = False
    for e in scr.get("shop") or []:
        if not e.get("stocked", True) or (e.get("cost") or 0) > gold:
            continue
        any_afford = True
        k = e.get("kind")
        if k == "relic":
            relics += 1
        elif k == "card" and e.get("card") and card_val(e["card"], scat) >= CARD_VAL_GOOD:
            cards += 1
        elif k == "card_removal":
            removal = True
    floor = ((obs.get("run") or {}).get("floor")) or 0
    return {"relics": relics, "good_cards": cards, "removal": removal, "floors_left": max(0, 48 - floor) / 48.0,
            "any": any_afford, "gold": gold}


def build_policy_vocab(base: Vocab, cat) -> Vocab:
    """在估值头词表上追加 a_kind / a_meta / a_event 三张表（原有各表不变，可直接用估值头检查点初始化主干）。"""
    tables = dict(base.tables)
    tables["a_kind"] = ["<PAD>", "<UNK>"] + ACTION_KINDS
    tables["a_meta"] = ["<PAD>", "<UNK>"] + META_TOKENS
    events = sorted({e["id"] for e in (getattr(cat, "data", {}) or {}).get("events", []) if e.get("id")})
    tables["a_event"] = ["<PAD>", "<UNK>"] + events
    v = Vocab(tables, base.keywords, base.var_groups, dict(base.meta, policy=1))
    v.warn_oov = False
    return v


def is_policy_step(obs: dict, legal: list) -> bool:
    """与采样端同一份判定：`policy_dataset.decision_view`（6 类界面、战斗内选牌除外、规范化后 > 1 个动作）。"""
    from ..data.policy_dataset import decision_view

    dv, _ = decision_view((obs or {}).get("screenKind"), (obs or {}).get("screen") or {}, legal or [])
    return dv is not None


def _screen_card(obs, a):
    """优先用界面里的完整牌对象（带升级 / 附魔），没有就用动作条目里的 card / item。"""
    scr = obs.get("screen") or {}
    idx = a.get("index")
    for key in ("cards", "options"):
        arr = scr.get(key)
        if isinstance(arr, list) and isinstance(idx, int) and 0 <= idx < len(arr) and isinstance(arr[idx], dict) and arr[idx].get("id"):
            return arr[idx]
    cid = a.get("card") or a.get("item")
    return {"id": cid, "upgrades": a.get("upgrades") or 0} if cid else None


def _norm_card(c, cat):
    meta = cat.cards.get(c.get("id")) or {}
    out = dict(c)
    out.setdefault("type", meta.get("type"))
    out.setdefault("rarity", meta.get("rarity"))
    if out.get("type") is None:
        out["type"] = meta.get("type")
    if out.get("rarity") is None:
        out["rarity"] = meta.get("rarity")
    return out


def action_features(a: dict, obs: dict, cat, vocab: Vocab, table: CardTable, scat) -> dict:
    from ..search.scoring import card_val

    kind = a.get("kind")
    p = obs.get("player") or {}
    deck = p.get("deck") or []
    gold = p.get("gold") or 0
    cont = np.zeros(F_ACONT, np.float32)
    ent, meta, event, ctok = PAD, PAD, PAD, 0

    def m(tok):
        return vocab.lookup("a_meta", tok)

    card = None
    if a.get("card_obj"):
        card = dict(a["card_obj"])
    elif kind in ("card_reward_pick", "card_select_pick", "card_select_add") or (kind == "shop_buy" and a.get("entryKind") == "card"):
        card = _screen_card(obs, a) if kind != "shop_buy" else {"id": a.get("item"), "upgrades": a.get("upgrades") or 0}
    if card and card.get("id"):
        card = _norm_card(card, cat)
        ent = vocab.entity("CARD", card["id"])
        ctok = table.intern(card_key(card))
        cont[0] = card_val(card, scat) / 5.0
        cont[1] = sum(1 for c in deck if c.get("id") == card["id"]) / 3.0
        cont[2] = min(int(card.get("upgrades") or 0), 4) / 2.0
    if kind in ("shop_buy", "fake_merchant_buy", "shop_remove"):
        cost = float(a.get("cost") or 0)
        cont[3] = cost / 300.0
        cont[4] = min(cost / max(1.0, gold), 3.0)
        cont[5] = (gold - cost) / 300.0
        ek = a.get("entryKind") or ("relic" if kind == "fake_merchant_buy" else ("card_removal" if kind == "shop_remove" else None))
        meta = m("ek:" + ek) if ek else PAD
        if ek == "relic":
            ent = vocab.entity("RELIC", a.get("item"))
        elif ek == "potion":
            ent = vocab.entity("POT", a.get("item"))
    if kind == "card_reward_pick":
        meta = m("src:reward")
    elif kind == "card_reward_alt":
        meta = m("alt:" + str(a.get("option")))
    elif kind in ("card_select_pick", "card_select_add", "card_select_confirm", "card_select_none"):
        ctx = ((obs.get("screen") or {}).get("context") or {}).get("kind")
        meta = m("ctx:" + str(ctx)) if ctx else PAD
    elif kind == "map":
        meta = m("pt:" + str(a.get("pointType")))
        mp = dict(obs.get("map") or {})
        mp["current"] = f"{a.get('col')},{a.get('row')}"
        cont[6:11] = map_summary(mp)
    elif kind == "rest":
        meta = m("rest:" + str(a.get("optionId")))
        cont[6] = (p.get("hp") or 0) / max(1, p.get("maxHp") or 1)
        mp = obs.get("map") or {}
        cur = mp.get("current")
        nodes = {f"{n['col']},{n['row']}": n for n in mp.get("nodes") or []}
        nxt = [nodes.get(c, {}).get("type") for c in (nodes.get(cur, {}).get("children") or [])]
        cont[7] = 1.0 if "Boss" in nxt else 0.0
        cont[8] = sum(1 for c in deck if not c.get("upgrades") and c.get("type") not in ("Curse", "Status")) / max(1, len(deck))
    elif kind == "event":
        event = vocab.lookup("a_event", a.get("event"))
        meta = m("proceed") if a.get("proceed") else m(f"opt:{min(int(a.get('option') or 0), 7)}")
    if kind in ("card_reward_alt", "card_select_confirm", "card_select_none", "shop_leave", "fake_merchant_leave", "rest_leave"):
        cont[6] = len(deck) / 40.0
        cont[7] = gold / 300.0
    if kind in ("shop_leave", "fake_merchant_leave"):
        op = shop_opportunity(obs, scat)
        cont[12] = min(op["relics"], 5) / 2.0
        cont[13] = min(op["good_cards"], 7) / 3.0
        cont[14] = 1.0 if op["removal"] else 0.0
        cont[15] = op["floors_left"]
    for k in ("index", "option", "entry"):
        if isinstance(a.get(k), int):
            cont[11] = min(a[k], 12) / 6.0
            break
    return {"a_kind": vocab.lookup("a_kind", kind), "a_ent": ent, "a_meta": meta, "a_event": event, "a_ctok": ctok, "a_cont": cont}


def collate_actions_np(action_lists: list[list[dict]], ctab: dict) -> dict:
    """每个状态一组变长候选 → 补齐到批内最大候选数 M；a_valid 标出真实槽位。牌类动作按 a_ctok 查牌键表。"""
    B = len(action_lists)
    M = max(1, max(len(x) for x in action_lists))
    out = {k: np.zeros((B, M), np.int64) for k in ("a_kind", "a_ent", "a_meta", "a_event", "a_ctok")}
    out["a_cont"] = np.zeros((B, M, F_ACONT), np.float32)
    out["a_valid"] = np.zeros((B, M), bool)
    for i, acts in enumerate(action_lists):
        for j, a in enumerate(acts):
            for k in ("a_kind", "a_ent", "a_meta", "a_event", "a_ctok"):
                out[k][i, j] = a[k]
            out["a_cont"][i, j] = a["a_cont"]
            out["a_valid"][i, j] = True
    t = out["a_ctok"]
    out["a_ctype"] = ctab["type"][t]
    out["a_crar"] = ctab["rar"][t]
    out["a_ccont"] = ctab["cont"][t]
    out["a_iscard"] = (t > 0)
    return out


def _parse_ench(e):
    if not e:
        return None
    eid, _, amt = str(e).partition("x")
    try:
        amt = int(amt)
    except ValueError:
        amt = None
    return {"id": eid, "amount": amt}


def fields_to_action(f: dict) -> dict:
    """抽取模块 `policy_dataset.decision_view` 给的结构化字段 → action_features 能吃的动作条目。
    训练端与采样端都只经过这一步（不再看原始动作的位置下标），两端特征逐项相同。"""
    k = f.get("cat")
    a = {"kind": k}
    if k in ("card_reward_pick", "card_select_pick", "card_select_add"):
        a["card_obj"] = {"id": f.get("card"), "upgrades": f.get("upgrades") or 0, "enchantment": _parse_ench(f.get("ench"))}
    elif k == "card_reward_alt":
        a["option"] = f.get("option")
    elif k == "map":
        a.update(col=f.get("col"), row=f.get("row"), pointType=f.get("room"))
    elif k == "rest":
        a["optionId"] = f.get("option")
    elif k in ("shop_buy", "fake_merchant_buy"):
        a.update(entryKind=f.get("entry_kind"), item=f.get("item"), cost=f.get("cost"))
    elif k == "event":
        a.update(event=f.get("event"), option=f.get("option"), proceed=f.get("proceed"), textKey=f.get("text_key"))
    elif k == "card_select_confirm":
        a["count"] = f.get("count")
    return a
