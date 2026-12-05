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

策略输入 v2（`feat_ver = 2`，检查点 extra 里记；旧检查点没有这一项 = 1，特征与 v1 逐项相同）另加：
- 事件选项认内容：a_optkey（选项键表：事件 ID + 页 + 选项名，`option_key`）；a_xent / a_xctok（选项文本键末段对上目录的
  遗物 / 药水 ID 就接到主干共享实体表；牌只对「不在事件表里」的事件（先古之民类）才认，免得 LIFT / GUILTY 这类选项名撞上牌名）；
- 地图候选格的下游走法：a_cont2（F_ACONT2 = 11 维，`macro_features.map_paths`），只给 kind == map，其余候选全 0。
v2 的新输入在模型里各走一条零初始化的支路（a_optkey 嵌入、ev_proj、a_proj2），升级时输出严格不变。

策略输入 v3（`feat_ver = 3`）只在状态上加五组全知旁路输入（`macro_features.side_inputs`，组定义见 SIDE_GROUPS）：
x_ahead 前方首领（第二幕首领、第三幕第一只首领）、x_normal 本幕接下来 3 场小怪、x_relic 13 个遗物袋槽位（队首与 player 袋队尾）、
x_evq 本幕接下来 3 个问号房事件、x_ancient 下一幕先古之民；候选动作的特征与 v2 逐项相同。
模型里每组一条零初始化的旁路（pcfg 各组单独开关）。v3 另给每个候选牌带附魔 / 苦难的行号（a_cmench / a_cmaffl，
单开的 cand_ench / cand_affl 表），模型里走零初始化的嵌入加到候选动作 token 上。

策略输入 v4（`feat_ver = 4`）：外壳「预看」给的紧邻下一步的准确结果（`peek_features`；步记录键 peek，没有 = 全 0）：
- 选路候选：a_pkroom 真实房型（peek_room 表）、a_pkevt 问号房的真实事件（a_event 表行号）、a_pkent 货架遗物 / 牌 / 药水、宝箱遗物、
  遭遇（MAP_SEGS，主干实体表行号）、a_pkcont（F_PKMAP 维）；战斗格的战后奖励 a_rwent（REW_SEGS）、a_rwcont（F_PKREW 维）；
- 事件 / 休息处候选：选完之后得失的牌 / 遗物 / 药水 a_eoent（EV_SEGS）与生命 / 金币等变化 a_eocont（F_PKEV 维）；
  选项引出选牌时另带展开汇总（增益最大的 4 个结果牌 + 候选数 / 最大 / 平均增益，peek_features.select_summary）；
- 选牌候选：「只选它」之后的结果牌 a_slctok（牌键表，与候选牌同一表示）+ 附魔 a_slench（cand_ench 表）+ a_slent（SEL_SEGS）
  + a_slcont（F_PKSEL 维）；可多选的界面置空；
- 状态：x_ancopt 接下来那位先古之民与它的 3 个选项（观测 omniscient.acts[i].ancientOptions）、x_deck 牌组结构统计（F_DECK 维）。
模型里各组一条零初始化的支路（pcfg 各组单独开关），v3 → v4 升级前后输出逐位相同；候选与状态的 v3 特征逐项不变。
"""
from __future__ import annotations

import numpy as np

from ..data.vocab import PAD, UNK, Vocab
from .macro_features import F_MAP_PATH, CardTable, card_key, elite_ids, encode_state, map_paths, map_summary, side_inputs

POLICY_SCREENS = ("card_reward", "map", "rest_site", "shop", "fake_merchant", "event", "card_select")
ACTION_KINDS = ["card_reward_pick", "card_reward_alt", "card_select_pick", "card_select_add", "card_select_confirm",
                "card_select_none", "event", "map", "rest", "rest_leave", "shop_buy", "shop_remove", "shop_leave", "fake_merchant_buy",
                "fake_merchant_leave"]
# 奖励界面的药水取舍（policy_dataset.potion_view）：升级（ppo_pilot upgrade --potion-swap）时追加在 a_kind 表末尾，
# 新建词表（build_policy_vocab）不带，所以旧检查点与新建检查点的 a_kind 表都与以前相同
POTION_ACTION_KINDS = ["potion_swap", "potion_keep"]
F_PS = 6                  # 药水取舍候选的连续特征（a_pscont），见 potion_action_features
META_TOKENS = (["pt:" + x for x in ("Monster", "Elite", "Unknown", "RestSite", "Shop", "Treasure", "Boss", "Ancient")]
               + ["rest:" + x for x in ("HEAL", "SMITH", "RESTORE", "LIFT", "DIG", "CLONE", "RECALL", "TOKE", "COOK")]
               + ["ek:" + x for x in ("card", "relic", "potion", "card_removal")]
               + ["ctx:" + x for x in ("FromDeckForUpgrade", "FromDeckForRemoval", "FromDeckForTransformation",
                                        "FromSimpleGridForRewards", "FromHandForDiscard", "FromChooseACardScreen",
                                        "FromDeckForEnchantment", "FromDeckGeneric")]
               + ["alt:" + x for x in ("Skip", "Reroll", "SingingBowl")]
               + [f"opt:{i}" for i in range(8)] + ["proceed", "src:reward"])
F_ACONT = 16
F_ACONT2 = F_MAP_PATH
FEAT_VER = 4              # 当前最新的策略输入版本；旧检查点（extra 里没有 feat_ver）按 1
FEAT_VER_V3 = 3           # 只升到 v3 结构（不加 v4 支路）时检查点记的版本
FEAT_VER_ELITE = 2        # 只升到 v2 结构（不加 v3 旁路组）时检查点记的版本
CARD_VAL_GOOD = 2.5
X_KEYS = ("a_xent", "a_xctok", "a_optkey")      # v2 的整数字段
X_KEYS3 = ("a_cmench", "a_cmaffl")               # v3 的整数字段：候选牌的附魔 / 苦难（cand_ench / cand_affl 表的行号）
X_KEYS4_INT = ("a_pkroom", "a_pkevt", "a_slctok", "a_slench")   # v4 的标量整数字段
X_KEYS4_VEC = {"a_pkent": ("S_MAP", np.int64), "a_pkcont": ("F_PKMAP", np.float32), "a_rwent": ("S_REW", np.int64),
               "a_rwcont": ("F_PKREW", np.float32), "a_eoent": ("S_EV", np.int64), "a_eocont": ("F_PKEV", np.float32),
               "a_slent": ("S_SEL", np.int64), "a_slcont": ("F_PKSEL", np.float32)}
# 候选牌附魔表（主干实体表里没有 ENCH:/AFFL: 行，查过去全是 UNK，所以单开小表）：r029 的 286 局里见过的 15 种附魔；
# 苦难在样本里一次没出现过，表里只有 <PAD> / <UNK>（有苦难就记 UNK）。表外的记 UNK。
CAND_ENCHANTMENTS = ["ADROIT", "CORRUPTED", "GLAM", "INSTINCT", "MOMENTUM", "NIMBLE", "PERFECT_FIT", "ROYALLY_APPROVED", "SHARP",
                     "SLITHER", "SOWN", "SPIRAL", "SWIFT", "TEZCATARAS_EMBER", "VIGOROUS"]
CAND_AFFLICTIONS: list[str] = []


def card_mod_ids(card, vocab: Vocab) -> tuple[int, int]:
    """候选牌的 (附魔, 苦难) 在 cand_ench / cand_affl 表里的行号；没有附魔 / 苦难、或词表没有这两张表（未升级）时 0。"""
    out = []
    for fld, tab, pre in (("enchantment", "cand_ench", "ENCHANTMENT."), ("affliction", "cand_affl", "AFFLICTION.")):
        m = (card or {}).get(fld)
        mid = m.get("id") if isinstance(m, dict) else m
        if not mid or tab not in vocab.index:
            out.append(PAD)
            continue
        mid = str(mid)
        out.append(vocab.lookup(tab, mid[len(pre):] if mid.startswith(pre) else mid))
    return out[0], out[1]


def option_key(event, text_key):
    """事件选项键（选项键表的词）：文本键本身以事件 ID 开头（如 NEOW.pages.INITIAL.options.WINGED_BOOTS）就用它，
    否则（PROCEED 这类通用键）前面补「事件 ID.」。没有文本键返回 None。"""
    if not text_key:
        return None
    tk = str(text_key)
    ev = str(event or "")
    return tk if (ev and tk.startswith(ev + ".")) else f"{ev}.{tk}"


def option_tail(text_key):
    """选项名：文本键里 `.options.` 之后的那一段（没有就取最后一段）。"""
    if not text_key:
        return None
    tk = str(text_key)
    if ".options." in tk:
        return tk.split(".options.", 1)[1].split(".", 1)[0]
    return tk.rsplit(".", 1)[-1]


def option_entity(event, text_key, vocab: Vocab):
    """选项名对上的目录实体：返回 (前缀, ID) 或 None。遗物 → 药水优先；牌只在事件不在 a_event 表里（先古之民类）时才认。"""
    tail = option_tail(text_key)
    if not tail:
        return None
    for pre in ("RELIC", "POT"):
        if vocab.index["entity"].get(f"{pre}:{tail}") is not None:
            return pre, tail
    if vocab.index["entity"].get(f"CARD:{tail}") is not None and vocab.index["a_event"].get(event) is None:
        return "CARD", tail
    return None


def load_option_keys(path=None) -> list[str]:
    """选项键表（不含 <PAD> / <UNK>）：data/event_option_keys.json 的 static（游戏本地化里枚举的事件选项）∪ observed
    （已有日志里见过的选项，主要是先古之民给遗物的选项），排序去重。确定性；升级时写进 policy_vocab.json，随检查点走。"""
    import json
    import os

    if path is None:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "event_option_keys.json")
    with open(path) as f:
        d = json.load(f)
    return sorted(set(d.get("static") or []) | set(d.get("observed") or []))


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


def action_features(a: dict, obs: dict, cat, vocab: Vocab, table: CardTable, scat, ver: int = 1, peek=None) -> dict:
    """ver：策略输入版本（1 = 原样；2 = 另加事件选项内容与地图下游走法；3、4 见文件头）。peek：外壳预看的紧凑记录（v4 才读）。"""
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
    if kind in POTION_ACTION_KINDS:
        ent = vocab.entity("POT", a.get("new")) if kind == "potion_swap" else PAD
    out = {"a_kind": vocab.lookup("a_kind", kind), "a_ent": ent, "a_meta": meta, "a_event": event, "a_ctok": ctok, "a_cont": cont}
    if kind in POTION_ACTION_KINDS:
        out.update(potion_action_features(a, obs, vocab))
    if ver >= 2:
        cont2 = np.zeros(F_ACONT2, np.float32)
        xent, xctok, okey = PAD, 0, PAD
        if kind == "map":
            cont2[:] = map_paths(obs.get("map") or {}, a.get("col"), a.get("row"))
        elif kind == "event" and not a.get("proceed"):
            tk = a.get("textKey")
            ok = option_key(a.get("event"), tk)
            okey = vocab.lookup("a_optkey", ok) if ok else PAD
            m_ = option_entity(a.get("event"), tk, vocab)
            if m_ is not None:
                xent = vocab.entity(m_[0], m_[1])
                if m_[0] == "CARD":
                    xctok = table.intern(card_key(_norm_card({"id": m_[1], "upgrades": 0}, cat)))
        out.update(a_xent=xent, a_xctok=xctok, a_optkey=okey, a_cont2=cont2)
    if ver >= 3:
        me, ma = card_mod_ids(card, vocab) if (card and card.get("id")) else (PAD, PAD)
        out.update(a_cmench=me, a_cmaffl=ma)
    if ver >= 4:
        from .peek_features import event_peek, map_peek, reward_peek, select_peek
        room, evt, pkent, pkcont = map_peek(peek, a, obs, vocab)
        rwent, rwcont = reward_peek(peek, a, obs, vocab)
        eoent, eocont = event_peek(peek, a, vocab, scat)
        slctok, slench, slent, slcont = select_peek(peek, a, card if (card and card.get("id")) else None, cat, vocab, table, scat)
        out.update(a_pkroom=room, a_pkevt=evt, a_pkent=pkent, a_pkcont=pkcont, a_rwent=rwent, a_rwcont=rwcont, a_eoent=eoent,
                   a_eocont=eocont, a_slctok=slctok, a_slench=slench, a_slent=slent, a_slcont=slcont)
    return out


def potion_action_features(a: dict, obs: dict, vocab: Vocab) -> dict:
    """药水取舍候选（kind ∈ POTION_ACTION_KINDS）的专用输入，模型里走零初始化的 ps 支路（MacroPolicyNet.add_potion_swap）：
    a_psent = [新药水, 旧药水] 的实体行号（swap：要领的 / 要丢的；keep：被挡药水里最好的 / 手上最差的）；
    a_pscont（F_PS 维）：0 新药水价值 / 10，1 旧药水价值 / 10，2 差 / 10（价值 = W_P 按稀有度），3 药水栏数 / 5，
    4 (48 − 层数) / 48，5 三层内有精英 / 首领。其它候选没有这两个键（collate 时补 0）。"""
    from ..policies.heuristic import danger_within

    floor = ((obs.get("run") or {}).get("floor")) or 0
    vn, vo = float(a.get("v_new") or 0), float(a.get("v_old") or 0)
    cont = np.array([vn / 10.0, vo / 10.0, (vn - vo) / 10.0, float(a.get("n_slots") or 0) / 5.0, max(0, 48 - floor) / 48.0,
                     1.0 if danger_within(obs, 3) else 0.0], np.float32)
    ent = np.array([vocab.entity("POT", a.get("new")), vocab.entity("POT", a.get("old"))], np.int64)
    return {"a_psent": ent, "a_pscont": cont}


def encode_policy_step(obs: dict, fields: list, tel, cat, vocab: Vocab, table: CardTable, scat, acat, ver: int = 1,
                       source: str = "beam", peek=None) -> tuple[dict, list]:
    """一个策略步的完整编码（状态 + 候选），训练端（ppo_pilot.encode_games）与采样端（policy_np.NpMacroPolicy.encode）
    都只调这一个函数。scat：状态 V_0 的估值口径（不带开关）；acat：候选 card_val 的口径（检查点的 card_value）。
    ver ≥ 2 时状态里另带 x_elite（精英旁路的两个实体行号；只有 ELITE_SIDE_MODES 的模型读）；
    ver ≥ 3 时另带 v3 的五组旁路输入（side_inputs；模型只读 pcfg 里开着的组）；
    ver ≥ 4 时状态另带 x_ancopt / x_deck，候选另带外壳预看特征（peek = 步记录的 peek 键，None = 没有预看，对应特征全 0）。"""
    # v0=None：x_lin（node_scores 的线性基线输入）只有估值头 MacroOracleNet.forward 读，策略网络只走 enc.encode、从不读它，
    # 这里不再算 node_scores（x_lin 给全 0，键照旧存在）；scat 参数保留以免改调用方
    st = encode_state(obs, cat, vocab, table, source=source, v0=None)
    st["x_tel"] = np.asarray(tel if tel is not None else np.zeros(8), np.float32)
    if ver >= 2:
        st["x_elite"] = elite_ids(obs, vocab)
    if ver >= 3:
        st.update(side_inputs(obs, vocab))
    if ver >= 4:
        from .peek_features import ancient_options_ids, deck_stats
        st["x_ancopt"] = ancient_options_ids(obs, vocab)
        st["x_deck"] = deck_stats(obs, cat)
    acts = [action_features(fields_to_action(f, ver), obs, cat, vocab, table, acat, ver=ver, peek=peek) for f in fields]
    return st, acts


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
    # v2：有一个候选带 v2 字段就整批都带（同一个检查点的候选版本一致）
    if any("a_cont2" in a for acts in action_lists for a in acts):
        for k in X_KEYS:
            out[k] = np.zeros((B, M), np.int64)
        out["a_cont2"] = np.zeros((B, M, F_ACONT2), np.float32)
        for i, acts in enumerate(action_lists):
            for j, a in enumerate(acts):
                for k in X_KEYS:
                    out[k][i, j] = a.get(k, 0)
                if "a_cont2" in a:
                    out["a_cont2"][i, j] = a["a_cont2"]
        t = out["a_xctok"]
        out["a_xctype"] = ctab["type"][t]
        out["a_xcrar"] = ctab["rar"][t]
        out["a_xccont"] = ctab["cont"][t]
        out["a_xiscard"] = (t > 0)
    # v3：候选牌的附魔 / 苦难行号（同上，有一个候选带就整批都带）
    if any("a_cmench" in a for acts in action_lists for a in acts):
        for k in X_KEYS3:
            out[k] = np.zeros((B, M), np.int64)
        for i, acts in enumerate(action_lists):
            for j, a in enumerate(acts):
                for k in X_KEYS3:
                    out[k][i, j] = a.get(k, 0)
    # 药水取舍（同上，有一个候选带就整批都带；其它候选全 0）
    if any("a_psent" in a for acts in action_lists for a in acts):
        out["a_psent"] = np.zeros((B, M, 2), np.int64)
        out["a_pscont"] = np.zeros((B, M, F_PS), np.float32)
        for i, acts in enumerate(action_lists):
            for j, a in enumerate(acts):
                if "a_psent" in a:
                    out["a_psent"][i, j] = a["a_psent"]
                    out["a_pscont"][i, j] = a["a_pscont"]
    # v4：外壳预看（同上，有一个候选带就整批都带；不带的候选全 0）
    if any("a_pkent" in a for acts in action_lists for a in acts):
        from . import peek_features as pf
        for k in X_KEYS4_INT:
            out[k] = np.zeros((B, M), np.int64)
        for k, (dim, dt) in X_KEYS4_VEC.items():
            out[k] = np.zeros((B, M, getattr(pf, dim)), dt)
        for i, acts in enumerate(action_lists):
            for j, a in enumerate(acts):
                if "a_pkent" not in a:
                    continue
                for k in X_KEYS4_INT:
                    out[k][i, j] = a[k]
                for k in X_KEYS4_VEC:
                    out[k][i, j] = a[k]
        t = out["a_slctok"]
        out["a_slcid"] = ctab["id"][t]
        out["a_slctype"] = ctab["type"][t]
        out["a_slcrar"] = ctab["rar"][t]
        out["a_slccont"] = ctab["cont"][t]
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


def _card_obj_v3(f: dict, cid) -> dict:
    """策略输入 v3：fields 里的升级 / 附魔 / 苦难 / 成长全带上（旧步记录没有这几项时按缺省：0 / 无 / 无 / None）。"""
    return {"id": cid, "upgrades": f.get("upgrades") or 0, "enchantment": _parse_ench(f.get("ench")),
            "affliction": _parse_ench(f.get("affl")), "growth": f.get("growth")}


def fields_to_action(f: dict, ver: int = 1) -> dict:
    """抽取模块 `policy_dataset.decision_view` 给的结构化字段 → action_features 能吃的动作条目。
    训练端与采样端都只经过这一步（不再看原始动作的位置下标），两端特征逐项相同。
    ver < 3 时与以前逐项相同（fields 里新加的升级 / 附魔 / 苦难 / 成长一概不读）；ver ≥ 3 时商店牌与各类候选牌都带上它们。"""
    k = f.get("cat")
    a = {"kind": k}
    if k in ("card_reward_pick", "card_select_pick", "card_select_add"):
        if ver >= 3:
            a["card_obj"] = _card_obj_v3(f, f.get("card"))
        else:
            # 以前选牌的 fields 里没有 ench：ver < 3 时照旧当作无附魔（现在 fields 里有了也不读），保证 v2 逐位不变
            ench = _parse_ench(f.get("ench")) if k == "card_reward_pick" else None
            a["card_obj"] = {"id": f.get("card"), "upgrades": f.get("upgrades") or 0, "enchantment": ench}
    elif k == "card_reward_alt":
        a["option"] = f.get("option")
    elif k == "map":
        a.update(col=f.get("col"), row=f.get("row"), pointType=f.get("room"))
    elif k == "rest":
        a["optionId"] = f.get("option")
    elif k in ("shop_buy", "fake_merchant_buy"):
        a.update(entryKind=f.get("entry_kind"), item=f.get("item"), cost=f.get("cost"))
        if ver >= 3 and f.get("entry_kind") == "card" and f.get("item"):
            a["card_obj"] = _card_obj_v3(f, f.get("item"))
    elif k == "event":
        a.update(event=f.get("event"), option=f.get("option"), proceed=f.get("proceed"), textKey=f.get("text_key"))
    elif k == "card_select_confirm":
        a["count"] = f.get("count")
    elif k in POTION_ACTION_KINDS:
        a.update(new=f.get("new"), old=f.get("old"), v_new=f.get("v_new") or 0, v_old=f.get("v_old") or 0, n_slots=f.get("n_slots") or 0)
    return a
