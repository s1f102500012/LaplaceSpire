"""束搜索的打分（规格第 3.2、3.3 节）：单卡粗分、节点四项评分、去重键、小生境配额截断、地图分叉候选。

全部是纯函数（只依赖观测、静态目录与参数），不起外壳；单元测试在 python/tests/test_search.py。
权重都是规格里的初值，照用。确定性：排序一律带上「出现次序」作最后一键，不用内置 hash()。
"""
import hashlib
import json

from ..policies.heuristic import PARAMS, route_scores

# ---------------------------------------------------------------- 静态目录

class Cat:
    """静态目录（catalog 命令导出的 formatVersion 2）的只读索引。"""

    def __init__(self, data):
        data = data or {}
        self.cards = {c["id"]: c for c in data.get("cards", []) if "id" in c}
        self.relics = {r["id"]: r for r in data.get("relics", []) if "id" in r}
        self.potions = {p["id"]: p for p in data.get("potions", []) if "id" in p}
        self.raw = data
        # 估值开关（apply_valuation_knobs 设置；缺省全关，card_val / 遗物分与原来逐字相同）
        self.rarity_fix = False
        self.card_prior, self.card_prior_weight, self.card_prior_merge = None, 0.0, (True, True)
        self.relic_prior, self.relic_prior_weight = None, 0.0
        self.card_bonus, self.card_bonus_weight = None, 0.0


# ---------------------------------------------------------------- 单卡粗分

RARITY_VAL = {"Rare": 3.0, "Uncommon": 2.0, "Common": 1.0, "Basic": -1.5, "Curse": -4.0, "Status": -4.0, "Quest": -4.0}
# --rarity-fix：RARITY_VAL 漏掉的稀有度，取 heuristic.RARITY_BASE 的值
RARITY_FIX = {"Ancient": 3.0, "Event": 2.0}
# 经验先验（laplace.train.fit_prior 的输出）换算成分值的比例：增量的单位是「到达第 48 层的概率」。
# 单卡：+0.05 → +1.0 分（普通→罕见一档稀有度）；遗物：+0.07 → +7 分（W_R 普通 7 → 稀有 14 一档）。
CARD_PRIOR_SCALE = 20.0
RELIC_PRIOR_SCALE = 100.0


def load_prior(spec):
    """spec = "FILE" 或 "FILE@act2|act3|combined"（缺省 combined）。返回 (cards|relics 各自的 {键: 增量}, 合并规则)。"""
    path, _, part = spec.partition("@")
    with open(path) as f:
        d = json.load(f)
    part = part or "combined"
    meta = d.get("meta") or {}
    merge = (meta.get("merge_upgrades", True), meta.get("merge_enchant", True))
    return ({e["id"]: e["delta"] for e in (d.get("cards") or {}).get(part) or []},
            {e["id"]: e["delta"] for e in (d.get("relics") or {}).get(part) or []}, merge)


def apply_valuation_knobs(cat, rarity_fix=False, card_prior=None, card_prior_weight=1.0, relic_prior=None,
                          relic_prior_weight=1.0, card_bonus=None, card_bonus_weight=1.0):
    """把 --rarity-fix / --card-prior / --relic-prior 装到 Cat 上（card_val 与遗物分从 cat 读）。全缺省时什么都不读、不改。"""
    cat.rarity_fix = bool(rarity_fix)
    if card_prior:
        cards, _, merge = load_prior(card_prior)
        cat.card_prior, cat.card_prior_weight, cat.card_prior_merge = cards, card_prior_weight, merge
    if relic_prior:
        _, relics, _ = load_prior(relic_prior)
        cat.relic_prior, cat.relic_prior_weight = relics, relic_prior_weight
    if card_bonus:
        # --card-bonus：{牌 id: 加分}（文件里 cards 字段，或整个文件就是这个字典），card_val += w × 加分
        with open(card_bonus) as f:
            d = json.load(f)
        cat.card_bonus = dict(d.get("cards", d)) if isinstance(d, dict) else {}
        cat.card_bonus = {k: float(v) for k, v in cat.card_bonus.items() if isinstance(v, (int, float))}
        cat.card_bonus_weight = card_bonus_weight
    return cat


def valuation_dict(rarity_fix=False, card_prior=None, card_prior_weight=1.0, card_bonus=None, card_bonus_weight=1.0) -> dict:
    """把束搜索的选牌估值开关（--rarity-fix / --card-prior / --card-bonus）展开成一个自包含的字典（先验、补丁内容直接嵌进去），
    策略头训练端写进训练目录、导出时写进 <前缀>.json，采样端用 apply_valuation_dict 复原同一口径的 card_val。"""
    d = {"rarity_fix": bool(rarity_fix)}
    if card_prior:
        cards, _, merge = load_prior(card_prior)
        d.update(card_prior=cards, card_prior_merge=list(merge), card_prior_weight=card_prior_weight)
    if card_bonus:
        with open(card_bonus) as f:
            b = json.load(f)
        b = dict(b.get("cards", b)) if isinstance(b, dict) else {}
        d.update(card_bonus={k: float(v) for k, v in b.items() if isinstance(v, (int, float))}, card_bonus_weight=card_bonus_weight)
    return d


def apply_valuation_dict(cat, d: dict | None):
    """valuation_dict 的逆：装到 Cat 上（缺省 / None 时什么都不改）。"""
    if not d:
        return cat
    cat.rarity_fix = bool(d.get("rarity_fix"))
    if d.get("card_prior"):
        cat.card_prior, cat.card_prior_weight = dict(d["card_prior"]), float(d.get("card_prior_weight", 1.0))
        cat.card_prior_merge = tuple(d.get("card_prior_merge") or (True, True))
    if d.get("card_bonus"):
        cat.card_bonus, cat.card_bonus_weight = dict(d["card_bonus"]), float(d.get("card_bonus_weight", 1.0))
    return cat


def prior_card_key(c, merge=(True, True)):
    k = c.get("id")
    if not merge[0] and (c.get("upgrades") or 0) > 0:
        k += "+" + str(c.get("upgrades"))
    if not merge[1] and c.get("enchantment"):
        e = c["enchantment"]
        k += "#" + str(e.get("id") if isinstance(e, dict) else e)
    return k


def relic_val(r, cat):
    """单件遗物分：W_R[稀有度]（先古一律 10），--relic-prior 时加 w × RELIC_PRIOR_SCALE × 收缩增量。"""
    s = W_R.get((cat.relics.get(r.get("id")) or {}).get("rarity"), 0)
    if getattr(cat, "relic_prior", None):
        s += cat.relic_prior_weight * RELIC_PRIOR_SCALE * cat.relic_prior.get(r.get("id"), 0.0)
    return s
COST_VAL = {"0": 0.6, "1": 0.4, "2": 0.1, "X": 0.3}


def _keywords(k):
    if not k:
        return set()
    if isinstance(k, list):
        return {x.strip() for x in k}
    return {x.strip() for x in str(k).split(",") if x.strip()}


def _int_cost(cost):
    try:
        return int(cost)
    except (TypeError, ValueError):
        return None


def card_meta(c, cat):
    """返回 (费用字符串, 关键字集合, 变量字典, 费用是否被升级改过)；升级过的牌取对应升级级别的数值。"""
    meta = cat.cards.get(c.get("id")) or {}
    up = c.get("upgrades") or 0
    cost, kw, vs, changed = meta.get("cost"), meta.get("keywords"), meta.get("vars") or {}, False
    ups = meta.get("upgrades") or []
    if up > 0 and ups:
        u = ups[min(up, len(ups)) - 1]
        cost, kw, vs, changed = u.get("cost", cost), u.get("keywords", kw), u.get("vars") or vs, bool(u.get("costChanged"))
    return cost, _keywords(kw), vs, changed


ENCHANT_BONUS = 1.0         # 带附魔的牌的加分（命令行 --enchant-bonus）


def card_val(c, cat, cards_mult=1.0, enchant_bonus=ENCHANT_BONUS):
    """规格「单卡静态粗分」。c 是观测里的牌对象（id/upgrades/type/rarity/enchantment/affliction）。
    cards_mult：恐惧模式塞牌类领域时过牌（CardsVar）权重的倍数。enchant_bonus：带附魔（任何附魔）的加分。"""
    meta = cat.cards.get(c.get("id")) or {}
    rarity = c.get("rarity") or meta.get("rarity")
    ctype = c.get("type") or meta.get("type")
    up = c.get("upgrades") or 0
    s = RARITY_VAL.get(rarity, RARITY_FIX.get(rarity, 0.0) if getattr(cat, "rarity_fix", False) else 0.0)
    cost, kw, vs, changed = card_meta(c, cat)
    s += 0.8 * min(up, 3) + (0.6 if changed else 0.0)
    if c.get("enchantment"):
        s += enchant_bonus
    if c.get("affliction"):
        s -= 1.5
    cs = None if cost is None else str(cost)
    if cs in COST_VAL:
        s += COST_VAL[cs]
    else:
        ic = _int_cost(cs)
        if ic is not None and ic >= 3:
            s -= 0.4
    if "Innate" in kw:
        s += 0.2
    if "Retain" in kw:
        s += 0.3
    if "Unplayable" in kw and ctype not in ("Curse", "Status"):
        s -= 0.5
    ic = _int_cost(cs)
    eff = max(1, ic if ic is not None else 1)
    by_t = {}
    for name in sorted(vs):
        v = vs[name] or {}
        t = v.get("t") or ""
        by_t.setdefault(t, []).append(v.get("v") or 0)
    if max(by_t.get("DamageVar", [0])) / eff >= 9:
        s += 0.6
    if max(by_t.get("BlockVar", [0])) / eff >= 8:
        s += 0.6
    if "CardsVar" in by_t:
        s += 0.5 * min(max(by_t["CardsVar"]), 3) * cards_mult
    if max(by_t.get("EnergyVar", [0])) > 0:
        s += 0.8
    if any(t.startswith("PowerVar:") for t in by_t):
        s += 0.5
    if getattr(cat, "card_prior", None):
        s += cat.card_prior_weight * CARD_PRIOR_SCALE * cat.card_prior.get(prior_card_key(c, cat.card_prior_merge), 0.0)
    if getattr(cat, "card_bonus", None):
        s += cat.card_bonus_weight * cat.card_bonus.get(c.get("id"), 0.0)
    return s


# ---------------------------------------------------------------- 节点四项评分

W_R = {"Boss": 18, "Rare": 14, "Uncommon": 10, "Event": 10, "Ancient": 10, "Shop": 9, "Common": 7, "Starter": 0}
W_P = {"Rare": 10, "Uncommon": 7, "Common": 5}
DECK_SOFT = (18, 23, 27)
ACT_W = {1: (0.45, 0.40, 0.15), 2: (0.40, 0.45, 0.15), 3: (0.35, 0.50, 0.15)}
# 规模分 S_scale 里遗物分、牌组分的系数（缺省即规格初值；命令行 --relic-coef / --deck-coef 可改，只影响局外排序）
RELIC_COEF = 1.6
DECK_COEF = 1.5
# 生存分 S_surv 进总分时的整体乘数（命令行 --surv-coef）；只改它在 S_total 里的权重，S_surv 本身与按它排的小生境名额不变
SURV_COEF = 1.0


def _dom(obs):
    return ((obs.get("run") or {}).get("dominion") or "").upper().replace("_", "")


def dominion_flags(obs):
    """(生存加成类：每回合掉血 / 第 2 回合三重减益, 塞牌类)。领域 ID 形如 SOUL_FYSH_DOMINION。"""
    d = _dom(obs)
    return ("INSATIABLE" in d or "QUEEN" in d), ("AEONGLASS" in d or "SOULFYSH" in d)


def node_scores(obs, cat, relic_coef=RELIC_COEF, deck_coef=DECK_COEF, surv_coef=SURV_COEF, enchant_bonus=ENCHANT_BONUS):
    """返回 {total, surv, scale, tempo} 与中间量。只用观测与静态目录。
    relic_coef / deck_coef：S_scale 里遗物分、牌组分的系数（S_tempo 里牌组分的 2.0 不受影响）。
    surv_coef：S_surv 进 S_total 时的乘数（返回的 surv 仍是原始生存分）。
    enchant_bonus：传给 card_val 的附魔加分（牌组分里每张带附魔的牌）。"""
    run = obs.get("run") or {}
    p = obs.get("player") or {}
    act = max(1, min(3, run.get("act") or 1))
    dread = run.get("gameMode") == "Dread"
    surv_dom, cards_dom = dominion_flags(obs) if dread else (False, False)
    cards_mult = 1.5 if cards_dom else 1.0
    hp, mhp = p.get("hp") or 0, p.get("maxHp") or 0
    hp_frac = max(0, hp) / max(1, mhp)
    deck = p.get("deck") or []
    vals = [card_val(c, cat, cards_mult, enchant_bonus) for c in deck]
    n_deck = len(deck)
    n_curse = sum(1 for c in deck if c.get("type") in ("Curse", "Status"))
    n_basic = sum(1 for c in deck if c.get("rarity") == "Basic")
    relic_score = sum(relic_val(r, cat) for r in p.get("relics") or [])
    potion_score = sum(W_P.get((cat.potions.get(x) or {}).get("rarity"), 0) for x in p.get("potionSlots") or [] if x)
    if dread:
        potion_score *= 1.3
    if vals:
        top = sorted(vals, reverse=True)[:10]
        deck_score = 4.0 * sum(vals) / len(vals) + 6.0 * sum(top) / len(top)
    else:
        deck_score = 0.0
    deck_score += -1.8 * max(0, n_deck - DECK_SOFT[act - 1]) - 4.5 * n_curse - 1.2 * n_basic
    gold = p.get("gold") or 0
    hpw = hp_frac ** 0.7
    surv = (130.0 if dread else 100.0) * hpw + 0.6 * mhp + 1.5 * potion_score
    if surv_dom:
        surv += 15.0 * hpw
    scale = relic_coef * relic_score + deck_coef * deck_score + 0.08 * gold
    tempo = 2.0 * deck_score - 1.5 * n_deck + 0.12 * gold + 0.8 * potion_score
    a, b, c = ACT_W[act]
    total = a * surv_coef * surv + b * scale + c * tempo
    return {"total": total, "surv": surv, "scale": scale, "tempo": tempo,
            "_deck_score": deck_score, "_relic_score": relic_score, "_potion_score": potion_score}


def rounded(scores, nd=4):
    return {k: round(v, nd) for k, v in scores.items() if not k.startswith("_")}


# ---------------------------------------------------------------- 去重键

def dedup_key(obs):
    """规格第 3.3 节的束内去重键（返回可 JSON 化的列表；比较用 json 文本）。"""
    run = obs.get("run") or {}
    p = obs.get("player") or {}
    deck = [(c.get("id"), c.get("upgrades") or 0,
             [c["enchantment"]["id"], c["enchantment"].get("amount")] if c.get("enchantment") else None,
             c.get("affliction"))
            for c in p.get("deck") or []]
    deck = sorted(deck, key=lambda t: json.dumps(t))
    relics = sorted(((r.get("id"), r.get("stack")) for r in p.get("relics") or []), key=lambda t: json.dumps(t))
    pots = sorted(x for x in p.get("potionSlots") or [] if x)
    return [run.get("act"), (obs.get("map") or {}).get("current"), [list(x) for x in deck], [list(x) for x in relics], pots,
            (p.get("gold") or 0) // 25]


def key_text(k):
    return json.dumps(k, ensure_ascii=False, separators=(",", ":"))


def deduplicate(nodes, by_total=False):
    """nodes：按任务次序排好的候选（每个有 .obs、.scores、.order）。碰撞时按 (hp, gold, S_total, -order) 保留最优；
    by_total（--dedup-by-total）为真时改按 (S_total, hp, gold, -order)。返回 (保留的, 被去重的)，保留的维持原次序。"""
    best = {}
    for n in nodes:
        k = key_text(n.dedup)
        p = n.obs.get("player") or {}
        hp, gold = p.get("hp") or 0, p.get("gold") or 0
        rank = (n.scores["total"], hp, gold, -n.order) if by_total else (hp, gold, n.scores["total"], -n.order)
        if k not in best or rank > best[k][0]:
            best[k] = (rank, n)
    keep_ids = {id(v[1]) for v in best.values()}
    kept = [n for n in nodes if id(n) in keep_ids]
    pruned = [n for n in nodes if id(n) not in keep_ids]
    for n in pruned:
        n.prune_reason = "dedup"
        n.dup_of = best[key_text(n.dedup)][1].branch_id
    return kept, pruned


# ---------------------------------------------------------------- 小生境配额

NICHE_ORDER = ("total", "surv", "scale", "tempo")
QUOTAS = {
    (4, "Standard"): {"total": 2, "surv": 1, "scale": 1, "tempo": 0},
    (4, "Dread"): {"total": 2, "surv": 1, "scale": 1, "tempo": 0},
    (6, "Standard"): {"total": 2, "surv": 1, "scale": 2, "tempo": 1},
    (6, "Dread"): {"total": 2, "surv": 2, "scale": 1, "tempo": 1},
}


def quotas_for(beam_width, b_cur, game_mode, stage, stage2_keep_scale=False):
    """当前层的配额。降级 2 级：只留 S_total 与 S_surv 各 1（其余由 S_total 补齐到 b_cur）；3 级：只留 S_total 1 个。
    stage2_keep_scale（--stage2-keep-scale）：降级 2 级改留 S_total 与 S_scale 各 1。"""
    if stage >= 3 or b_cur == 1:
        return {"total": 1}
    if stage >= 2:
        return {"total": 1, "scale": 1} if stage2_keep_scale else {"total": 1, "surv": 1}
    q = QUOTAS.get((beam_width, game_mode))
    if q is None:
        # 规格只给了 B=4 / B=6；其余宽度：S_total 占一半（向上取整），其余三项轮流分
        q = {"total": (beam_width + 1) // 2, "surv": 0, "scale": 0, "tempo": 0}
        rest = beam_width - q["total"]
        for i in range(rest):
            q[("surv", "scale", "tempo")[i % 3]] += 1
    return dict(q)


def select_by_niches(nodes, b_cur, quotas):
    """nodes：去重后的候选（维持任务次序，.order 越小越靠前）。按 NICHE_ORDER 依次按各自分数选够配额（不重复），
    不足的由 S_total 补齐到 b_cur。返回 (幸存者（按入选次序）, 被截掉的（维持原次序）)。"""
    chosen = []
    taken = set()
    for niche in NICHE_ORDER:
        q = quotas.get(niche, 0)
        if q <= 0:
            continue
        ranked = sorted(nodes, key=lambda n: (-n.scores[niche], n.order))
        got = 0
        for n in ranked:
            if got >= q or len(chosen) >= b_cur:
                break
            if id(n) in taken:
                continue
            n.niche = niche
            chosen.append(n)
            taken.add(id(n))
            got += 1
    if len(chosen) < b_cur:
        for n in sorted(nodes, key=lambda n: (-n.scores["total"], n.order)):
            if len(chosen) >= b_cur:
                break
            if id(n) in taken:
                continue
            n.niche = "total_fill"
            chosen.append(n)
            taken.add(id(n))
    pruned = [n for n in nodes if id(n) not in taken]
    for n in pruned:
        n.prune_reason = "beam_cut"
    return chosen, pruned


def rank_diagnostics(deduped, survivors):
    """淘汰诊断（写进每条去重后分支）：rank_in_layer（去重后按 S_total 的名次，从 1 起）、niche_ranks（四项各自的名次）；
    被截断的分支另记 beam_cutoff_score：各小生境入选者里该项的最低分（分数线；total_fill 记在 total 一项的补齐线里）。"""
    ranks = {}
    for niche in NICHE_ORDER:
        for i, n in enumerate(sorted(deduped, key=lambda n: (-n.scores[niche], n.order))):
            ranks.setdefault(id(n), {})[niche] = i + 1
    cut = {}
    for n in survivors:
        niche = "total" if n.niche == "total_fill" else n.niche
        key = n.niche
        v = n.scores[niche]
        cut[key] = round(min(cut.get(key, v), v), 4)
    for n in deduped:
        n.rank_in_layer = ranks[id(n)]["total"]
        n.niche_ranks = ranks[id(n)]
        n.beam_cutoff_score = dict(cut) if n.prune_reason == "beam_cut" else None
    return cut


# ---------------------------------------------------------------- 地图分叉候选

PREFERRED_SECOND = ("Elite", "Shop", "RestSite")


def rank_map_options(obs, peek_nodes, limit=3):
    """规格 map 一行：① 路线 DP 最高分格；② 房型不同的次高分格（优先 Elite / Shop / RestSite）；③ 剩余不同房型最高分格。
    peek_nodes：peek nodes 的结果（每项 coord / roomType）。返回 [(动作键, 坐标, 真实房型, DP 分)]，最多 limit 项。
    DP 分用启发式 Balanced 的路线分（policies/heuristic.route_scores）。"""
    coords = [n["coord"] for n in peek_nodes if n.get("coord")]
    if not coords:
        return []
    rt = {n["coord"]: n.get("roomType") or n.get("screen") or "?" for n in peek_nodes if n.get("coord")}
    sc = route_scores(obs, coords, PARAMS["Balanced"])
    order = {c: i for i, c in enumerate(coords)}
    ranked = sorted(coords, key=lambda c: (-sc[c], order[c]))
    out = diverse_pick(ranked, rt, limit)
    return [(f"map:{c}", c, rt[c], round(sc[c], 4)) for c in out[:limit]]


def rank_map_options_first(obs, peek_nodes, first, limit=3):
    """--policy-prior 的地图排序：第一名固定为 first（策略概率最高的格），其余名额在剩余格里按原路线分（同 rank_map_options）
    用 diverse_pick 的房型去重规则取。first 不在候选里时等于 rank_map_options。"""
    coords = [n["coord"] for n in peek_nodes if n.get("coord")]
    if not coords or first not in coords:
        return rank_map_options(obs, peek_nodes, limit)
    rt = {n["coord"]: n.get("roomType") or n.get("screen") or "?" for n in peek_nodes if n.get("coord")}
    sc = route_scores(obs, coords, PARAMS["Balanced"])
    order = {c: i for i, c in enumerate(coords)}
    ranked = [first] + sorted([c for c in coords if c != first], key=lambda c: (-sc[c], order[c]))
    out = diverse_pick(ranked, rt, limit)
    return [(f"map:{c}", c, rt[c], round(sc[c], 4)) for c in out[:limit]]


def diverse_pick(ranked, rt, limit=3):
    """rank_map_options 的房型去重规则：① 排第一的格；② 房型与①不同的次高格（优先 Elite / Shop / RestSite）；
    ③ 房型与①②都不同的最高格。ranked：按分从高到低的坐标；rt：坐标 → 房型。--scout-lock-width 也用这一份。"""
    if not ranked:
        return []
    out = [ranked[0]]
    if limit >= 2:
        others = [c for c in ranked if rt[c] != rt[out[0]]]
        pref = [c for c in others if rt[c] in PREFERRED_SECOND]
        if pref or others:
            out.append((pref or others)[0])
    if limit >= 3 and len(out) == 2:
        rest = [c for c in ranked if c not in out and rt[c] not in (rt[out[0]], rt[out[1]])]
        if rest:
            out.append(rest[0])
    return out[:limit]


# ---------------------------------------------------------------- 同战缓存键

_VOLATILE = ("runId", "step", "save")


def combat_cache_key(obs, preset="auto"):
    """Python 侧找候选路线用的键：去掉 runId / step / save（含存档时间）后整份观测的 sha256（加档位）。
    精确与否由外壳按根指纹最终校验（cached_route 对不上会被拒绝并照常求解）。"""
    o = {k: v for k, v in obs.items() if k not in _VOLATILE}
    scr = o.get("screen") or {}
    o["screen"] = {"encounter": scr.get("encounter"), "roomType": scr.get("roomType")}
    h = hashlib.sha256((json.dumps(o, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "|" + preset).encode())
    return h.hexdigest()[:32]


def state_summary(obs):
    """BranchRec 的 state_before / state_after：便于读的摘要。"""
    run = obs.get("run") or {}
    p = obs.get("player") or {}
    return {
        "act": run.get("act"), "floor": run.get("floor"), "actFloor": run.get("actFloor"), "map": (obs.get("map") or {}).get("current"),
        "hp": p.get("hp"), "maxHp": p.get("maxHp"), "gold": p.get("gold"),
        "deck": [c.get("id") + (f"+{c['upgrades']}" if c.get("upgrades") else "") for c in p.get("deck") or []],
        "relics": [r.get("id") for r in p.get("relics") or []],
        "potions": list(p.get("potionSlots") or []),
        # 全知上下文：当前生效的领域、本幕领域与本幕首领（第三幕双首领两只都列）
        "dominion": run.get("dominion"), "act_dominion": _act(obs).get("dominion"),
        "upcoming_boss": [b for b in (_act(obs).get("boss"), _act(obs).get("secondBoss")) if b],
    }


def _act(obs):
    acts = (obs.get("omniscient") or {}).get("acts") or []
    a = (obs.get("run") or {}).get("act") or 1
    return acts[a - 1] if 0 < a <= len(acts) else {}
