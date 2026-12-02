"""切分与同源相关样本的去重 / 降权（规格 3.5）。

- 组键 `sha256("{game_mode}:{seed}")` 前 4 字节 % 100：0..84 训练、85..94 验证、95..99 测试。
  同一颗种子（不论哪个角色、哪种局外策略、束搜索哪个分支）一定落在同一侧。组键不带角色：同名种子
  跨角色共享地图与部分局外结构（设计方意见，`docs/plan/route-followup-2.md`）。
- 簇 `(game_mode, character, seed, act, encounter)`：精确去重 → 每簇最多 K_MAX 条 → 权重 1/sqrt(m_kept)；
  另给 `w_cw = 1/m_kept`（每簇总权 1），验证报表的 cluster_weighted 口径用它。
- 束搜索的样本（`source` 为 beam_final / beam_other）走同一套：同一局所有分支同一颗种子 → 同一个组、同一侧；
  同一局同一幕同一遭遇的兄弟分支战斗落在同一个簇里，受同一个每簇上限与降权。按来源的计数记在
  `stats["src:<来源>:<项>"]`，含束搜索样本的簇数 `beam:clusters`、其中被上限截过的簇数 `beam:clusters_capped`。
- 每簇上限按来源分别计（缺省，`per_source=True`，2026-12-02 起）：贪心（greedy）与束搜索（beam_final + beam_other）
  各自最多 K_MAX 条，所以一个混了两种来源的簇最多留 2·K_MAX 条，权重仍按这个簇实际留下的条数 m 算。
  原来两种来源共用一个上限，束搜索的兄弟分支会把同簇的贪心样本挤掉；要旧行为传 `per_source=False`。
"""
from __future__ import annotations

import hashlib
import math
from collections import Counter, defaultdict

K_MAX = 4
SPLIT_NAMES = ("train", "val", "test")


def group_of(s: dict) -> tuple:
    return (s.get("game_mode"), s.get("seed"))


def group_bucket(game_mode, seed) -> int:
    h = hashlib.sha256(f"{game_mode}:{seed}".encode()).digest()
    return int.from_bytes(h[:4], "big") % 100


def split_of_bucket(b: int) -> str:
    if b < 85:
        return "train"
    if b < 95:
        return "val"
    return "test"


def cluster_of(s: dict) -> tuple:
    return (s.get("game_mode"), s.get("character"), s.get("seed"), s.get("act"), s.get("encounter"))


def dedup_signature(s: dict) -> tuple:
    deck = tuple(sorted(
        repr((c.get("id"), int(c.get("upgrades") or 0), (c.get("enchantment") or {}).get("id"),
              (c.get("enchantment") or {}).get("amount"), c.get("affliction"), c.get("growth")))
        for c in s["deck"]
    ))
    relics = tuple(sorted(repr((r["id"], r.get("stack", 1), r.get("counter", 0))) for r in s["relics"]))
    return (s["hp"], s["maxHp"], deck, relics, tuple(s.get("potion_slots") or []))


def _pick_cluster(items: list[dict], k: int) -> list[dict]:
    """去重后仍多于 k 条：优先 1 条败局，其余按 y_hp 分位均匀选。"""
    items = sorted(items, key=lambda s: s["combat_id"] or "")
    losses = [s for s in items if s["y_win"] < 0.5]
    wins = sorted([s for s in items if s["y_win"] >= 0.5], key=lambda s: (s["y_hp"], s["combat_id"] or ""))
    keep = []
    if losses:
        keep.append(losses[0])
        losses = losses[1:]
    need = k - len(keep)
    if len(wins) <= need:
        keep += wins
        keep += losses[: k - len(keep)]
    elif need > 0:
        if need == 1:
            picks = [len(wins) // 2]
        else:
            picks = sorted({round(i * (len(wins) - 1) / (need - 1)) for i in range(need)})
        keep += [wins[i] for i in picks]
    return keep


def _src(s: dict) -> str:
    return s.get("source") or "greedy"


def _src_family(s: dict) -> str:
    """每簇上限的分组：贪心一组，束搜索（最终轨迹 + 其它分支）一组。"""
    return "greedy" if _src(s) == "greedy" else "beam"


def split_and_weight(samples: list[dict], holdout_seeds: set | None = None, k_max: int = K_MAX,
                     stats: Counter | None = None, per_source: bool = True) -> dict[str, list[dict]]:
    """返回 {train, val, test}，每条样本加 split / group / cluster / w / w_cw / m_kept 字段。"""
    stats = stats if stats is not None else Counter()
    holdout_seeds = holdout_seeds or set()
    clusters = defaultdict(list)
    for s in samples:
        if s.get("seed") in holdout_seeds:
            stats["holdout_removed"] += 1
            continue
        clusters[cluster_of(s)].append(s)
    out = {k: [] for k in SPLIT_NAMES}
    for ck in sorted(clusters, key=lambda c: tuple(str(x) for x in c)):
        items = sorted(clusters[ck], key=lambda s: s["combat_id"] or "")
        seen = {}
        for s in items:
            sig = dedup_signature(s)
            if sig in seen:
                stats["dedup_exact"] += 1
                stats[f"src:{_src(s)}:dedup_exact"] += 1
                continue
            seen[sig] = s
        uniq = list(seen.values())
        if per_source:
            fam = defaultdict(list)
            for s in uniq:
                fam[_src_family(s)].append(s)
            kept = []
            for fk in sorted(fam):
                g = fam[fk]
                kept += g if len(g) <= k_max else _pick_cluster(g, k_max)
        else:
            kept = uniq if len(uniq) <= k_max else _pick_cluster(uniq, k_max)
        stats["cap_dropped"] += len(uniq) - len(kept)
        kept_ids = {id(s) for s in kept}
        for s in uniq:
            if id(s) not in kept_ids:
                stats[f"src:{_src(s)}:cap_dropped"] += 1
        for s in kept:
            stats[f"src:{_src(s)}:kept"] += 1
        stats["clusters"] += 1
        if any(_src(s) != "greedy" for s in items):
            # 束搜索的簇：含束搜索样本的簇数、其中触发每簇上限的簇数
            stats["beam:clusters"] += 1
            stats["beam:clusters_capped"] += len(uniq) > len(kept)
        m = len(kept)
        gk = (ck[0], ck[2])  # 簇 (模式, 角色, 种子, 幕, 遭遇) → 组 (模式, 种子)
        sp = split_of_bucket(group_bucket(*gk))
        for s in kept:
            s["split"] = sp
            s["group"] = "|".join(str(x) for x in gk)
            s["cluster"] = "|".join(str(x) for x in ck)
            s["m_kept"] = m
            s["w"] = 1.0 / math.sqrt(m)
            s["w_cw"] = 1.0 / m
            out[sp].append(s)
    for k in SPLIT_NAMES:
        stats[f"n_{k}"] = len(out[k])
        stats[f"groups_{k}"] = len({s["group"] for s in out[k]})
        for s in out[k]:
            stats[f"src:{_src(s)}:n_{k}"] += 1
    return out


def source_table(stats: Counter) -> list[dict]:
    """把 stats 里 `src:<来源>:<项>` 的计数整理成每个来源一行（数据集统计与文档用）。"""
    rows = []
    for o in ("greedy", "beam_final", "beam_other"):
        r = {"source": o}
        for k in ("records", "kept_after_filter", "dedup_exact", "cap_dropped", "kept", "n_train", "n_val", "n_test"):
            r[k] = stats.get(f"src:{o}:{k}", 0)
        if any(v for k, v in r.items() if k != "source"):
            rows.append(r)
    return rows


def assert_no_leak(splits: dict[str, list[dict]]):
    g = {k: {s["group"] for s in v} for k, v in splits.items()}
    assert not (g["train"] & g["val"]), f"训练 / 验证有共同的组：{sorted(g['train'] & g['val'])[:5]}"
    assert not (g["train"] & g["test"]), f"训练 / 测试有共同的组：{sorted(g['train'] & g['test'])[:5]}"
    assert not (g["val"] & g["test"]), f"验证 / 测试有共同的组：{sorted(g['val'] & g['test'])[:5]}"
    seeds = {k: {s["seed"] for s in v} for k, v in splits.items()}
    ov = {f"seed_overlap_{a}_{b}": sorted(seeds[a] & seeds[b]) for a, b in (("train", "val"), ("train", "test"), ("val", "test"))}
    # 组键已不带角色，同名种子不论角色都在同一侧。仍可能撞上的只有「同一种子名用在两种模式下」。
    for k, v in ov.items():
        assert not v, f"{k}：{len(v)} 个种子名跨集（同名种子用在了不同模式下？）：{v[:5]}"
    return {k: len(v) for k, v in ov.items()}
