"""`*.combat.jsonl` 解析、过滤、归一化、张量映射与打包（规格 3.1 / 3.3 / 3.4）。

流程：`load_records`（读文件、同名日志去重、可选的局外轨迹补字段）→ `filter_reason`（规格 3.1）
→ `normalize_record`（统一成与推理端相同的「开战局面」字典 + 标签）→ `encode`（numpy，单样本不补齐）
→ `collate`（torch，一批补齐到 8 的倍数）。

推理端（`models/query.py`）把局外观测补全成同一种「开战局面」字典，再走同一个 `encode`，保证训练与推理同一套映射。
"""
from __future__ import annotations

import glob
import json
import os
import warnings
from collections import Counter, defaultdict

import numpy as np

from .catalog import Catalog, first_numeric_var
from .vocab import N_KEYWORDS, PAD, UNK, VAR_CLIP, Vocab

L_MAX = 128
N_POT = 5
F_GLOBAL_CONT = 13
NEXT_ROOM_TYPES = ["Monster", "Elite", "Boss", "Shop", "RestSite", "Unknown", "Treasure"]
F_GLOBAL = F_GLOBAL_CONT + len(NEXT_ROOM_TYPES)
F_POT = 2
F_RELIC = 4
GLOBAL_CAT_FIELDS = ["character", "game_mode", "dominion", "encounter", "room_type", "encounter_class"]

HP_LO, HP_HI = -0.20, 1.00


# ---------------------------------------------------------------- 读文件


def expand_log_paths(inputs: list[str], exclude: tuple[str, ...] = ("poisoned",)) -> list[str]:
    """目录递归找 `*.combat.jsonl`；文件原样。路径里含 exclude 子串的跳过。"""
    out = []
    for p in inputs:
        if os.path.isdir(p):
            out += glob.glob(os.path.join(p, "**", "*.combat.jsonl"), recursive=True)
        elif os.path.isfile(p):
            out.append(p)
        else:
            out += glob.glob(p, recursive=True)
    return sorted({p for p in out if not any(x in p for x in exclude)})


def dedup_log_files(paths: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """同名日志（同一局在不同批次目录里重跑）只留行数最多的一份（同数取路径字典序最小）。"""
    by_name = defaultdict(list)
    for p in paths:
        by_name[os.path.basename(p)].append(p)
    keep, dropped = [], []
    for name in sorted(by_name):
        ps = by_name[name]
        if len(ps) == 1:
            keep.append(ps[0])
            continue
        counts = []
        for p in ps:
            with open(p) as f:
                counts.append((-sum(1 for _ in f), p))
        counts.sort()
        keep.append(counts[0][1])
        dropped += [(p, counts[0][1]) for _, p in counts[1:]]
    return keep, dropped


def _macro_combat_steps(macro_path: str, wanted: set[int]) -> dict[int, dict]:
    """从局外轨迹里取「待解战斗那一步」的观测摘要：当前领域、遗物层数 / 计数、牌组 ID 序列（用来核对对得上）。

    只解析 combat_log_id 非空的行（整份观测很大，其它行跳过）。
    """
    out = {}
    if not wanted or not os.path.isfile(macro_path):
        return out
    with open(macro_path) as f:
        for line in f:
            if '"combat_log_id": null' in line or '"combat_log_id":null' in line or '"combat_log_id"' not in line:
                continue
            r = json.loads(line)
            if r.get("kind") != "step" or r.get("step") not in wanted:
                continue
            obs = r.get("observation") or {}
            run = obs.get("run") or {}
            pl = obs.get("player") or {}
            saved = pl.get("saved") or {}
            counters = []
            for x in saved.get("relics") or []:
                ints = ((x.get("props") or {}).get("ints")) or []
                counters.append((str(x.get("id", "")).split(".", 1)[-1], ints[0]["value"] if ints else None))
            out[r["step"]] = {
                "combat_log_id": r.get("combat_log_id"),
                "dominion": run.get("dominion"),
                "relics": pl.get("relics"),
                "relic_counters": counters,
                "deck_ids": [c.get("id") for c in pl.get("deck") or []],
            }
    return out


def enrich_from_macro(records: list[dict], macro_path: str, stats: Counter):
    """日志缺字段时从同一局的局外轨迹补：顶层 `dominion`、`start.relics` 的层数与计数。

    只在字段缺失时补（日志里有了就不碰，新字段出现后自动以日志为准）；补之前核对轨迹那一步的
    combat_log_id 与牌组 ID 序列和战斗日志一致，对不上不补并计数。
    """
    need = [r for r in records if ("dominion" not in r) or any(isinstance(x, str) for x in r["start"].get("relics", []))]
    if not need:
        return
    idx = _macro_combat_steps(macro_path, {r.get("macro_step") for r in need})
    for r in need:
        m = idx.get(r.get("macro_step"))
        if m is None:
            stats["macro_join:missing_step"] += 1
            continue
        if m["combat_log_id"] != r.get("combat_id") or m["deck_ids"] != [c.get("id") for c in r["start"]["deck"]]:
            stats["macro_join:mismatch"] += 1
            continue
        if "dominion" not in r:
            r["dominion"] = m["dominion"] if r.get("game_mode") == "Dread" else None
            r["_dominion_from"] = "macro"
            stats["macro_join:dominion"] += 1
        rel = r["start"].get("relics", [])
        if rel and all(isinstance(x, str) for x in rel):
            obs_rel = m["relics"] or []
            if [x.get("id") if isinstance(x, dict) else x for x in obs_rel] == rel:
                cnt = m["relic_counters"]
                new = []
                for i, x in enumerate(obs_rel):
                    d = {"id": x["id"], "stack": x.get("stack", 1)}
                    if i < len(cnt) and cnt[i][0] == x["id"] and cnt[i][1] is not None:
                        d["counter"] = cnt[i][1]
                    new.append(d)
                r["start"]["relics"] = new
                r["_relics_from"] = "macro"
                stats["macro_join:relics"] += 1
            else:
                stats["macro_join:relic_mismatch"] += 1


def load_records(inputs: list[str], macro_join: bool = True, stats: Counter | None = None) -> list[dict]:
    """读入全部战斗记录（未过滤）。每条附 `_source`（文件名，不含目录）。"""
    stats = stats if stats is not None else Counter()
    paths, dropped = dedup_log_files(expand_log_paths(inputs))
    stats["files"] += len(paths)
    stats["files_dup_dropped"] += len(dropped)
    out = []
    for p in paths:
        with open(p) as f:
            recs = [json.loads(l) for l in f if l.strip()]
        for r in recs:
            r["_source"] = os.path.basename(p)
        if macro_join:
            enrich_from_macro(recs, p[: -len(".combat.jsonl")] + ".macro.jsonl", stats)
        out += recs
    stats["records"] += len(out)
    return out


# ---------------------------------------------------------------- 过滤与归一化


def potion_slots_of(r: dict) -> list:
    slots = r.get("start_potion_slots")
    if slots is None:
        slots = (r.get("start") or {}).get("potionSlots")
    return list(slots or [])


def filter_reason(r: dict) -> str | None:
    """规格 3.1，返回丢弃原因（None = 保留）。"""
    if r.get("abort") is not None:
        return "abort"
    if r.get("divergence") is True:
        return "divergence"
    if r.get("terminal_summary_ok") is False:
        return "terminal_summary_not_ok"
    lw = r.get("live_won")
    if not isinstance(lw, bool):
        return "live_won_not_bool"
    apc = r.get("afterPostCombat") or {}
    if lw and (apc.get("hp") is None or apc.get("maxHp") is None):
        return "won_missing_afterPostCombat"
    st = r.get("start") or {}
    if (st.get("maxHp") or 0) <= 0:
        return "bad_maxHp"
    if not st.get("deck"):
        return "empty_deck"
    return None


def _relic_obj(x) -> dict:
    if isinstance(x, str):
        return {"id": x, "stack": 1, "counter": 0}
    return {"id": x.get("id"), "stack": x.get("stack", 1) or 1, "counter": x.get("counter", 0) or 0}


def normalize_record(r: dict) -> dict:
    """战斗日志一条 → 「开战局面」字典（与推理端共用）+ 标签 + 元数据。"""
    st = r["start"]
    slots = potion_slots_of(r)
    won = bool(r["live_won"])
    apc = r.get("afterPostCombat") or {}
    max_hp = st["maxHp"]
    used = r.get("potions_used") or []
    pot_used = [0.0] * N_POT
    pot_mask = [0.0] * N_POT
    for s in range(min(N_POT, len(slots))):
        if slots[s] is not None and won and s < len(used) and used[s] is not None:
            pot_used[s] = 1.0 if used[s] is True else 0.0
            pot_mask[s] = 1.0
    if won:
        y_hp = float(np.clip((st["hp"] - apc["hp"]) / max(1, max_hp), HP_LO, HP_HI))
        y_maxhp = (apc["maxHp"] - max_hp) / 5.0
        y_gold = ((apc.get("gold") if apc.get("gold") is not None else st.get("gold", 0)) - st.get("gold", 0)) / 50.0
    else:
        y_hp = y_maxhp = y_gold = 0.0
    return {
        # 开战局面
        "character": r.get("character"),
        "game_mode": r.get("game_mode"),
        "dominion": r.get("dominion"),
        "encounter": r.get("encounter"),
        "room_type": r.get("room_type"),
        "encounter_class": r.get("encounter_class"),
        "act": r.get("act"),
        "floor": r.get("floor"),
        "act_floor": r.get("act_floor"),
        "ascension": r.get("ascension"),
        "hp": st["hp"],
        "maxHp": max_hp,
        "gold": st.get("gold", 0),
        "deck": st["deck"],
        "relics": [_relic_obj(x) for x in st.get("relics", [])],
        "potion_slots": slots,
        "parent_room": r.get("parent_room"),
        "next_room_types": r.get("next_room_types"),
        # 标签
        "y_win": 1.0 if won else 0.0,
        "y_hp": y_hp,
        "y_pot": pot_used,
        "m_pot": pot_mask,
        "y_maxhp": float(y_maxhp),
        "y_gold": float(y_gold),
        # 元数据
        "combat_id": r.get("combat_id"),
        "run_id": r.get("run_id"),
        "seed": r.get("seed"),
        "dominion_known": "dominion" in r,
    }


def prepare(records: list[dict], stats: Counter | None = None) -> list[dict]:
    stats = stats if stats is not None else Counter()
    out = []
    for r in records:
        why = filter_reason(r)
        if why:
            stats["drop:" + why] += 1
            continue
        out.append(normalize_record(r))
    stats["kept_after_filter"] += len(out)
    return out


# ---------------------------------------------------------------- 张量映射


def _num(s) -> float | None:
    try:
        return float(int(str(s)))
    except (TypeError, ValueError):
        return None


def card_features(card: dict, cat: Catalog, vocab: Vocab) -> list[float]:
    """规格 3.3 (C) 的连续部分：费用 5 + 关键词 10 + 变量分组 + 实例态 4。"""
    view = cat.card_view(card)
    feats = [0.0] * vocab.n_card_feats
    if view is not None:
        kws = set(view.keywords)
        cost = view.cost
        feats[0] = 1.0 if cost == "X" else 0.0
        feats[1] = 1.0 if (cost == "-1" or "Unplayable" in kws) else 0.0
        c = _num(cost)
        feats[2] = c / 4.0 if (c is not None and c >= 0) else 0.0
        feats[3] = 1.0 if view.star_cost is not None else 0.0
        sc = _num(view.star_cost)
        feats[4] = sc / 4.0 if (sc is not None and sc >= 0) else 0.0
        for i, k in enumerate(vocab.keywords):
            if k is not None and k in kws:
                feats[5 + i] = 1.0
        base = 5 + N_KEYWORDS
        sums = [0.0] * len(vocab.var_groups)
        for v in view.vars.values():
            t = v.get("t") if isinstance(v, dict) else None
            x = v.get("v") if isinstance(v, dict) else None
            if t is None or not isinstance(x, (int, float)) or isinstance(x, bool):
                continue
            for gi, (_, types, _scale) in enumerate(vocab.var_groups):
                if t in types or any(p.endswith(":") and t.startswith(p) for p in types):
                    sums[gi] += float(x)
                    break
        for gi, (_, _, scale) in enumerate(vocab.var_groups):
            feats[base + gi] = float(np.clip(sums[gi] / scale, *VAR_CLIP))
    inst = 5 + N_KEYWORDS + len(vocab.var_groups)
    ench = card.get("enchantment") or {}
    aff = card.get("affliction")
    feats[inst] = min(int(card.get("upgrades") or 0), 5) / 5.0
    feats[inst + 1] = float(ench.get("amount") or 0) / 5.0
    feats[inst + 2] = float((aff.get("amount") or 0) if isinstance(aff, dict) else 0) / 5.0
    feats[inst + 3] = float(card.get("growth") or 0) / 20.0
    return feats


def _affl_id(a):
    if a is None:
        return None
    return a.get("id") if isinstance(a, dict) else str(a)


def _truncate_deck(deck: list[dict], n_relics: int) -> tuple[list[dict], int]:
    """序列超过 L_MAX 时去掉多余的牌：先从后往前去基础牌，再从后往前去其它牌。"""
    room = L_MAX - 1 - N_POT - n_relics
    if len(deck) <= room:
        return deck, 0
    drop = len(deck) - room
    keep = list(range(len(deck)))
    for i in reversed(range(len(deck))):
        if drop == 0:
            break
        if deck[i].get("rarity") == "Basic":
            keep.remove(i)
            drop -= 1
    while drop > 0:
        keep.pop()
        drop -= 1
    return [deck[i] for i in keep], len(deck) - len(keep)


def encode(s: dict, cat: Catalog, vocab: Vocab, with_labels: bool = True) -> dict:
    """「开战局面」字典 → 单样本 numpy 数组（不补齐）。"""
    relics = s["relics"][: L_MAX - 1 - N_POT - 1]
    deck, n_trunc = _truncate_deck(list(s["deck"]), len(relics))
    if n_trunc:
        warnings.warn(f"{s.get('combat_id')}: 序列超过 {L_MAX}，截掉 {n_trunc} 张牌", stacklevel=2)
    slots = list(s.get("potion_slots") or [])[:N_POT]
    slots += [None] * (N_POT - len(slots))
    max_hp = s["maxHp"]
    n_pots = sum(1 for x in (s.get("potion_slots") or []) if x is not None)
    n_empty = sum(1 for x in (s.get("potion_slots") or []) if x is None)

    def f(x, d, default=0.0):
        return default if x is None else x / d

    g_cont = [
        f(s.get("act"), 3),
        f(s.get("floor"), 55),
        f(s.get("act_floor"), 18),
        f(s.get("ascension"), 10),
        float(np.clip(s["hp"] / max(1, max_hp), 0.0, 1.5)),
        s["hp"] / 100.0,
        max_hp / 100.0,
        min(s.get("gold") or 0, 1000) / 300.0,
        len(s["deck"]) / 30.0,
        len(s["relics"]) / 15.0,
        n_pots / 5.0,
        n_empty / 5.0,
        1.0 if s.get("parent_room") is not None else 0.0,
    ]
    nrt = set(s.get("next_room_types") or [])
    g_cont += [1.0 if t in nrt else 0.0 for t in NEXT_ROOM_TYPES]
    g_cat = [
        vocab.lookup("character", s.get("character")),
        vocab.lookup("game_mode", s.get("game_mode")),
        vocab.dominion(s.get("dominion")),
        vocab.entity("ENC", s.get("encounter")),
        vocab.lookup("room_type", s.get("room_type")),
        vocab.lookup("encounter_class", s.get("encounter_class")),
    ]
    p_id, p_rar, p_cont, p_valid = [], [], [], []
    for pid in slots:
        if pid is None:
            p_id.append(PAD), p_rar.append(PAD), p_cont.append([0.0, 0.0]), p_valid.append(False)
            continue
        meta = cat.potions.get(pid) or {}
        mv = first_numeric_var(meta.get("vars"))
        p_id.append(vocab.entity("POT", pid))
        p_rar.append(vocab.lookup("rarity", meta.get("rarity")) if meta else UNK)
        p_cont.append([0.0 if mv is None else mv / 20.0, 1.0 if meta.get("vars") else 0.0])
        p_valid.append(True)
    c_id, c_type, c_rar, c_ench, c_affl, c_cont = [], [], [], [], [], []
    for c in deck:
        c_id.append(vocab.entity("CARD", c.get("id")))
        c_type.append(vocab.lookup("card_type", c.get("type")))
        c_rar.append(vocab.lookup("rarity", c.get("rarity")))
        c_ench.append(vocab.entity("ENCH", (c.get("enchantment") or {}).get("id")))
        c_affl.append(vocab.entity("AFFL", _affl_id(c.get("affliction"))))
        c_cont.append(card_features(c, cat, vocab))
    r_id, r_rar, r_cont = [], [], []
    for x in relics:
        meta = cat.relics.get(x["id"]) or {}
        mv = first_numeric_var(meta.get("vars"))
        r_id.append(vocab.entity("RELIC", x["id"]))
        r_rar.append(vocab.lookup("rarity", meta.get("rarity")) if meta else UNK)
        r_cont.append([
            min(x.get("stack") or 1, 5) / 5.0,
            min(x.get("counter") or 0, 20) / 10.0,
            0.0 if mv is None else mv / 10.0,
            1.0 if meta.get("vars") else 0.0,
        ])
    out = {
        "g_cat": np.array(g_cat, dtype=np.int64),
        "g_cont": np.array(g_cont, dtype=np.float32),
        "p_id": np.array(p_id, dtype=np.int64),
        "p_rar": np.array(p_rar, dtype=np.int64),
        "p_cont": np.array(p_cont, dtype=np.float32).reshape(N_POT, F_POT),
        "p_valid": np.array(p_valid, dtype=bool),
        "c_id": np.array(c_id, dtype=np.int64),
        "c_type": np.array(c_type, dtype=np.int64),
        "c_rar": np.array(c_rar, dtype=np.int64),
        "c_ench": np.array(c_ench, dtype=np.int64),
        "c_affl": np.array(c_affl, dtype=np.int64),
        "c_cont": np.array(c_cont, dtype=np.float32).reshape(len(deck), vocab.n_card_feats),
        "r_id": np.array(r_id, dtype=np.int64),
        "r_rar": np.array(r_rar, dtype=np.int64),
        "r_cont": np.array(r_cont, dtype=np.float32).reshape(len(relics), F_RELIC),
        "max_hp": np.float32(max_hp),
    }
    if with_labels:
        out.update({
            "y_win": np.float32(s["y_win"]),
            "y_hp": np.float32(s["y_hp"]),
            "y_pot": np.array(s["y_pot"], dtype=np.float32),
            "m_pot": np.array(s["m_pot"], dtype=np.float32),
            "y_maxhp": np.float32(s["y_maxhp"]),
            "y_gold": np.float32(s["y_gold"]),
            "w": np.float32(s.get("w", 1.0)),
            "w_cw": np.float32(s.get("w_cw", 1.0)),
        })
    return out


def seq_len(e: dict) -> int:
    return 1 + N_POT + len(e["c_id"]) + len(e["r_id"])


def collate(items: list[dict], device=None) -> dict:
    """一批补齐：牌补到批内最大张数，遗物补到使总长 1+5+D+R 为 8 的倍数。"""
    import torch

    B = len(items)
    D = max(1, max(len(e["c_id"]) for e in items))
    R = max(len(e["r_id"]) for e in items)
    L = 1 + N_POT + D + R
    R += (-L) % 8
    Fc = items[0]["c_cont"].shape[1]

    def pad_int(key, n):
        a = np.zeros((B, n), dtype=np.int64)
        for i, e in enumerate(items):
            a[i, : len(e[key])] = e[key]
        return a

    def pad_cont(key, n, f):
        a = np.zeros((B, n, f), dtype=np.float32)
        for i, e in enumerate(items):
            if len(e[key]):
                a[i, : len(e[key])] = e[key]
        return a

    def valid(key, n):
        a = np.zeros((B, n), dtype=bool)
        for i, e in enumerate(items):
            a[i, : len(e[key])] = True
        return a

    out = {
        "g_cat": np.stack([e["g_cat"] for e in items]),
        "g_cont": np.stack([e["g_cont"] for e in items]),
        "p_id": np.stack([e["p_id"] for e in items]),
        "p_rar": np.stack([e["p_rar"] for e in items]),
        "p_cont": np.stack([e["p_cont"] for e in items]),
        "p_valid": np.stack([e["p_valid"] for e in items]),
        "c_id": pad_int("c_id", D),
        "c_type": pad_int("c_type", D),
        "c_rar": pad_int("c_rar", D),
        "c_ench": pad_int("c_ench", D),
        "c_affl": pad_int("c_affl", D),
        "c_cont": pad_cont("c_cont", D, Fc),
        "c_valid": valid("c_id", D),
        "r_id": pad_int("r_id", R),
        "r_rar": pad_int("r_rar", R),
        "r_cont": pad_cont("r_cont", R, F_RELIC),
        "r_valid": valid("r_id", R),
        "max_hp": np.array([e["max_hp"] for e in items], dtype=np.float32),
    }
    if "y_win" in items[0]:
        for k in ["y_win", "y_hp", "y_maxhp", "y_gold", "w", "w_cw"]:
            out[k] = np.array([e[k] for e in items], dtype=np.float32)
        out["y_pot"] = np.stack([e["y_pot"] for e in items])
        out["m_pot"] = np.stack([e["m_pot"] for e in items])
    t = {k: torch.from_numpy(np.ascontiguousarray(v)) for k, v in out.items()}
    if device is not None:
        t = {k: v.to(device) for k, v in t.items()}
    return t


def iter_batches(encoded: list[dict], batch_size: int, rng: np.random.Generator | None = None, bucket: int = 20):
    """打乱后按长度分桶（每 batch_size*bucket 条内按长度排序再切批，批次顺序再打乱）；rng 为空时按原顺序。"""
    idx = np.arange(len(encoded))
    if rng is None:
        for i in range(0, len(idx), batch_size):
            yield [encoded[j] for j in idx[i: i + batch_size]]
        return
    rng.shuffle(idx)
    batches = []
    chunk = batch_size * bucket
    for i in range(0, len(idx), chunk):
        part = sorted(idx[i: i + chunk], key=lambda j: seq_len(encoded[j]))
        batches += [part[k: k + batch_size] for k in range(0, len(part), batch_size)]
    order = rng.permutation(len(batches))
    for b in order:
        yield [encoded[j] for j in batches[b]]
