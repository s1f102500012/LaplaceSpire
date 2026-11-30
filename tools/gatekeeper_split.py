#!/usr/bin/env python3
"""守门语料（corpus/gatekeeper/）的分类与调试集 / 保留集 / 守门集划分（只用 Python 3 标准库，
用 python3 -I 在工程根目录运行）。

输入：manifest.json 与生产配置的两遍批跑结果（tools/batch_bench.py 写的 prod-r0.json / prod-r3.json，
走宿主请求 prepare-host 的根）。输出：划分文件（默认 corpus/gatekeeper/split.json），并打印分类与分布。

分类（每根）：
  trivial   平凡：两遍都打赢、零掉血（hpLost == 0）、零付费用药（metricV2.rootPotionsConsumed == 0）、
            最大生命不变，且搜索在根上的闭包证明（sts2 bench 的 closureHealingCertified 与
            closureGrowthZeroCertified，即 sts2_search::pruning::ClosureCertificate）判定
            「战斗中不可能回血、不可能加最大生命」。此时终局生命已是开战生命、开战药水一瓶没喝，
            没有比它更好的结果（v2 不会更高），所以留少量做防退步守门即可。
  lost      生产配置两遍都输：败局救援的现成样本。
  error     任一遍出错或超时（不进任何集，单独列出）。
  nontrivial 其余全部（含 lost），不按当前遗憾挑选，全部进评测集。

划分（nontrivial 根，调试集 : 保留集 ≈ 1 : 1）：
  分组  同一「生成单元」的根不跨集：按遭遇（同一遭遇 ID）与卡组模板（synergy / high-risk-synergy 的
        专项场景名，去掉 hr_ / synergy_ 前缀与场次后缀；两个 phase 里同名的模板是同一套卡组）做
        并查集，连通的根是一组。sweep 类的场次卡组来自按种子洗过的卡池顺序抽取，场次之间近似独立。
  强制  --force-debug 名单里的根（划分前逐根看过结果或追踪过的）连同所在整组先放进调试集。
  分层  按组大小从大到小（同大小按随机种子洗牌后的次序），每组放进使两集差距最小的一边，再做
        局部搜索（单组换边、两组互换，代价下降就接受）；差距 = Σ_维度 权重 × Σ_取值
        (调试集计数 − 保留集计数)² + 根数差²，维度与权重：房间类型 2、角色 1、phase 1、
        难度桶 2（prod-r3 的结果：输 / 掉血 0 / 1–5 / 6–15 / 16–30 / 31+）。
守门集：平凡根里按房间类型比例（最大余数法）随机抽 --gatekeeper-size 根（默认 40），其余平凡根不用。

用法：
  python3 -I tools/gatekeeper_split.py --r0 target/gk/full/prod-r0.json --r3 target/gk/full/prod-r3.json \\
      [-o corpus/gatekeeper/split.json] [--seed 20261201] [--gatekeeper-size 40]
  python3 -I tools/gatekeeper_split.py --check corpus/gatekeeper/split.json --r0 … --r3 …   # 重算并比对
"""

import argparse
import collections
import json
import os
import random
import re
import sys

DEFAULT_SEED = 20261201
DIMS = ("roomType", "character", "phase", "hpBucket")


def load_results(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    return {r["name"]: r for r in d["roots"]}, d


def hp_bucket(r):
    if r is None or r.get("error"):
        return "错误"
    if not r["metricWon"]:
        # 战斗假人事件（BATTLEWORN_DUMMY_EVENT_*）的时限内没打完记 EventDefeat：不是死亡，单列一桶
        return "输·时限" if r.get("termination") == "EventDefeat" else "输"
    h = r["hpLost"]
    for hi, lab in ((0, "0"), (5, "1-5"), (15, "6-15"), (30, "16-30")):
        if h <= hi:
            return lab
    return "31+"


def is_flawless(r):
    """打赢、零掉血、零付费用药、最大生命不变。"""
    m = r.get("metricV2") or {}
    return (r["metricWon"] and r["hpLost"] == 0 and m.get("rootPotionsConsumed") == 0
            and m.get("maxHpEnd") == m.get("maxHpStart"))


def no_heal_source(r):
    """搜索的闭包证明：战斗中不可能回血、不可能加最大生命。旧格式结果没有这两个字段时按「有来源」处理（保守）。"""
    return r.get("closureHealingCertified") is True and r.get("closureGrowthZeroCertified") is True


def classify(name, r0, r3):
    if r0 is None or r3 is None or r0.get("error") or r3.get("error"):
        return "error"
    if not r0["metricWon"] and not r3["metricWon"]:
        return "lost"
    if is_flawless(r0) and is_flawless(r3) and no_heal_source(r0) and no_heal_source(r3):
        return "trivial"
    return "nontrivial"


def template_of(e):
    if "synergy" not in e.get("scenarioPhase", ""):
        return None
    t = re.sub(r"^(hr_)?synergy_", "", e["tag"])
    return re.sub(r"_\d+$", "", t)


def groups_of(entries):
    """并查集：同遭遇、同卡组模板的根连成一组。返回 {根名: 组键}。"""
    par = {}

    def find(x):
        par.setdefault(x, x)
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            par[max(ra, rb)] = min(ra, rb)

    for e in entries:
        n = "R:" + e["name"]
        find(n)
        union(n, "E:" + e["encounter"])
        t = template_of(e)
        if t:
            union(n, "T:" + t)
    comp = {e["name"]: find("R:" + e["name"]) for e in entries}
    # 组键取组内字典序最小的遭遇 / 模板键，便于阅读
    keys = collections.defaultdict(set)
    for x in par:
        if not x.startswith("R:"):
            keys[find(x)].add(x)
    return {n: min(keys[c]) if keys[c] else c for n, c in comp.items()}


def counts(rows):
    c = {d: collections.Counter() for d in DIMS}
    for r in rows:
        for d in DIMS:
            c[d][r[d]] += 1
    return c


DIM_WEIGHTS = {"roomType": 2, "character": 1, "phase": 1, "hpBucket": 2}


def imbalance(ca, cb, na, nb):
    s = (na - nb) ** 2
    for d in DIMS:
        for k in set(ca[d]) | set(cb[d]):
            s += DIM_WEIGHTS[d] * (ca[d][k] - cb[d][k]) ** 2
    return s


def side_cost(by_g, side_of):
    rows = {"debug": [], "holdout": []}
    for g, sd in side_of.items():
        rows[sd].extend(by_g[g])
    return imbalance(counts(rows["debug"]), counts(rows["holdout"]), len(rows["debug"]), len(rows["holdout"]))


def improve(by_g, side_of, fixed, max_rounds=50):
    """贪心之后的局部搜索：反复尝试把一组换边、或两边各一组互换，代价下降就接受，直到没有改进。
    遍历次序固定（组键排序），结果可复现。"""
    cur = side_cost(by_g, side_of)
    movable = sorted(g for g in side_of if g not in fixed)
    for _ in range(max_rounds):
        improved = False
        for g in movable:
            side_of[g] = "holdout" if side_of[g] == "debug" else "debug"
            c = side_cost(by_g, side_of)
            if c < cur:
                cur, improved = c, True
            else:
                side_of[g] = "holdout" if side_of[g] == "debug" else "debug"
        for i, g1 in enumerate(movable):
            for g2 in movable[i + 1:]:
                if side_of[g1] == side_of[g2]:
                    continue
                side_of[g1], side_of[g2] = side_of[g2], side_of[g1]
                c = side_cost(by_g, side_of)
                if c < cur:
                    cur, improved = c, True
                else:
                    side_of[g1], side_of[g2] = side_of[g2], side_of[g1]
        if not improved:
            break
    return side_of


def balanced_group_split(rows, group, seed, force_debug=()):
    """rows: [{name, roomType, character, phase, hpBucket}]；返回 (debug 名单, holdout 名单)。
    force_debug：必须进调试集的根名（逐根看过的根）；它们所在的整组先放进调试集，再平衡其余各组。"""
    rng = random.Random(seed)
    by_g = collections.defaultdict(list)
    for r in rows:
        by_g[group[r["name"]]].append(r)
    forced_g = {group[n] for n in force_debug if n in group}
    gkeys = sorted(by_g)
    rng.shuffle(gkeys)
    gkeys.sort(key=lambda g: -len(by_g[g]))  # 稳定排序：同大小保留洗牌次序
    gkeys = [g for g in gkeys if g in forced_g] + [g for g in gkeys if g not in forced_g]
    sets = {"debug": [], "holdout": []}
    cnt = {"debug": counts([]), "holdout": counts([])}
    for g in gkeys:
        members = by_g[g]
        if g in forced_g:
            sets["debug"].extend(members)
            for r in members:
                for d in DIMS:
                    cnt["debug"][d][r[d]] += 1
            continue
        cost = {}
        for side in ("debug", "holdout"):
            other = "holdout" if side == "debug" else "debug"
            c_side = {d: cnt[side][d].copy() for d in DIMS}
            for r in members:
                for d in DIMS:
                    c_side[d][r[d]] += 1
            n_side = len(sets[side]) + len(members)
            cost[side] = imbalance(c_side, cnt[other], n_side, len(sets[other]))
        if cost["debug"] == cost["holdout"]:
            side = rng.choice(("debug", "holdout"))
        else:
            side = min(cost, key=cost.get)
        sets[side].extend(members)
        for r in members:
            for d in DIMS:
                cnt[side][d][r[d]] += 1
    side_of = {g: ("debug" if by_g[g][0] in sets["debug"] else "holdout") for g in by_g}
    side_of = improve(by_g, side_of, forced_g)
    debug = sorted(r["name"] for g in by_g if side_of[g] == "debug" for r in by_g[g])
    holdout = sorted(r["name"] for g in by_g if side_of[g] == "holdout" for r in by_g[g])
    return debug, holdout


def stratified_sample(rows, key, k, seed):
    """按 key 比例（最大余数法）抽 k 根。"""
    rng = random.Random(seed)
    by = collections.defaultdict(list)
    for r in sorted(rows, key=lambda r: r["name"]):
        by[r[key]].append(r)
    k = min(k, len(rows))
    quota = {s: k * len(v) / len(rows) for s, v in by.items()}
    take = {s: int(q) for s, q in quota.items()}
    rest = k - sum(take.values())
    for s in sorted(quota, key=lambda s: (-(quota[s] - take[s]), s))[:rest]:
        take[s] += 1
    out = []
    for s in sorted(by):
        out += rng.sample(by[s], take[s])
    return sorted(r["name"] for r in out)


def dist(rows, names):
    sub = [r for r in rows if r["name"] in names]
    c = counts(sub)
    return {"roots": len(sub), **{d: dict(sorted(c[d].items())) for d in DIMS},
            "gameMode": dict(sorted(collections.Counter(r["gameMode"] for r in sub).items()))}


def build(a):
    with open(a.manifest, encoding="utf-8") as f:
        man = json.load(f)
    entries = man["entries"]
    r0, h0 = load_results(a.r0)
    r3, h3 = load_results(a.r3)
    rows = []
    for e in entries:
        n = e["name"]
        x0, x3 = r0.get(n), r3.get(n)
        rows.append({"name": n, "roomType": e["roomType"], "character": e["character"], "phase": e["phase"],
                     "gameMode": e["gameMode"], "hpBucket": hp_bucket(x3), "class": classify(n, x0, x3)})
    by_class = collections.defaultdict(list)
    for r in rows:
        by_class[r["class"]].append(r["name"])
    pool = [r for r in rows if r["class"] in ("nontrivial", "lost")]
    group = groups_of([e for e in entries if e["name"] in {r["name"] for r in pool}])
    force = []
    if a.force_debug:
        with open(a.force_debug, encoding="utf-8") as f:
            force = json.load(f)["forceDebug"]
    debug, holdout = balanced_group_split(pool, group, a.seed, [x["key"] for x in force])
    triv = [r for r in rows if r["class"] == "trivial"]
    gk = stratified_sample(triv, "roomType", a.gatekeeper_size, a.seed)
    sets = {"debug": debug, "holdout": holdout, "gatekeeper": gk}
    ngroups = len(set(group.values()))
    cross = [g for g in set(group.values())
             if {("d" if n in set(debug) else "h") for n in group if group[n] == g} == {"d", "h"}]
    assert not cross, f"组跨集：{cross}"
    out = {
        "schemaVersion": 1,
        "generatedBy": "tools/gatekeeper_split.py",
        "seed": a.seed,
        "rule": ("非平凡根（含两遍都输的根）全部进评测集，按生成单元（同遭遇 / 同卡组模板的并查集连通分量，"
                 f"{ngroups} 组）分组、按房间类型 / 角色 / phase / 难度桶（prod-r3 掉血）加权平衡（贪心 + 局部搜索）分成调试集与保留集；"
                 f"平凡根按房间类型比例随机抽 {len(gk)} 根做守门集，其余平凡根不用；出错的根不进任何集"),
        "classification": {
            "trivial": "两遍都胜、零掉血、零付费用药、最大生命不变，且根上闭包证明为「战斗中不可能回血、不可能加最大生命」"
                       "（sts2 bench 的 closureHealingCertified / closureGrowthZeroCertified）",
            "lost": "生产配置不重解（prod-r0）与重解 3 回合（prod-r3）都输",
            "nontrivial": "其余（含 lost）",
            "hpBucket": "prod-r3 的结果：输 / 输·时限（战斗假人事件时限内没打完，termination=EventDefeat）/ 掉血 0 / 1-5 / 6-15 / 16-30 / 31+",
        },
        "inputs": {"manifest": os.path.relpath(a.manifest),
                   "r0": {"config": h0.get("batchConfig"), "summary": h0.get("summary")},
                   "r3": {"config": h3.get("batchConfig"), "summary": h3.get("summary")},
                   "rootForm": "host-requests（tools/batch_bench.py prepare-host 平铺成根，isNonFinalAct3Boss 写旁置策略）"},
        "forcedDebug": [{**x, "group": group.get(x["key"]), "inPool": x["key"] in group} for x in force],
        "counts": {k: len(v) for k, v in sorted(by_class.items())},
        "sets": sets,
        "lost": sorted(by_class.get("lost", [])),
        "errors": sorted(by_class.get("error", [])),
        "trivialUnused": sorted(set(by_class.get("trivial", [])) - set(gk)),
        "groups": {n: group[n] for n in sorted(group)},
        "distribution": {
            "all": dist(rows, {r["name"] for r in rows}),
            "trivial": dist(rows, set(by_class.get("trivial", []))),
            "nontrivial": dist(rows, {r["name"] for r in pool}),
            "lost": dist(rows, set(by_class.get("lost", []))),
            "debug": dist(rows, set(debug)),
            "holdout": dist(rows, set(holdout)),
            "gatekeeper": dist(rows, set(gk)),
        },
    }
    return out


def print_report(s, r0p, r3p):
    print(f"分类: {s['counts']}")
    for k in ("all", "trivial", "nontrivial", "lost", "debug", "holdout", "gatekeeper"):
        d = s["distribution"][k]
        print(f"\n[{k}] {d['roots']} 根")
        for dim in ("phase", "roomType", "character", "gameMode", "hpBucket"):
            print(f"  {dim}: {d[dim]}")
    print(f"\n生成单元 {len(set(s['groups'].values()))} 组；调试集 {len(s['sets']['debug'])}、保留集 "
          f"{len(s['sets']['holdout'])}、守门集 {len(s['sets']['gatekeeper'])}；出错 {len(s['errors'])}")
    # r0 对 r3：只给合计（逐根差异只对调试集 / 守门集列名字）
    r0, _ = load_results(r0p)
    r3, _ = load_results(r3p)

    def v2(r):
        return r["metricV2"]["adjustedCenti"] / 100

    def key(r):
        return (r["metricWon"], r["metricV2"]["adjustedCenti"], r["finalHp"])

    for title, names in (("全部", sorted(r0)), ("非平凡", s["sets"]["debug"] + s["sets"]["holdout"]),
                         ("调试集", s["sets"]["debug"]), ("保留集", s["sets"]["holdout"])):
        better = worse = 0
        gain = loss = 0.0
        flips_up = flips_down = 0
        for n in names:
            a, b = r0.get(n), r3.get(n)
            if not a or not b or a.get("error") or b.get("error"):
                continue
            if key(b) > key(a):
                better += 1
                gain += v2(b) - v2(a)
                flips_up += b["metricWon"] and not a["metricWon"]
            elif key(b) < key(a):
                worse += 1
                loss += v2(a) - v2(b)
                flips_down += a["metricWon"] and not b["metricWon"]
        print(f"r3 对 r0 [{title} {len(names)}]：更好 {better} 根（v2 合计 +{gain:.2f}，其中由负转胜 {flips_up}），"
              f"更差 {worse} 根（−{loss:.2f}，由胜转负 {flips_down}），净 {gain - loss:+.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", default="corpus/gatekeeper/manifest.json")
    ap.add_argument("--r0", required=True, help="生产配置不重解的批跑结果（batch_bench.py 写的 .json）")
    ap.add_argument("--r3", required=True, help="生产配置重解 3 回合的批跑结果")
    ap.add_argument("-o", "--output", default="corpus/gatekeeper/split.json")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--gatekeeper-size", type=int, default=40)
    ap.add_argument("--force-debug", default="corpus/gatekeeper/force-debug.json",
                    help="必须进调试集的根（逐根看过的），{forceDebug: [{key: 根名, reason}]}；整组随之进调试集")
    ap.add_argument("--check", help="重算并与这个划分文件比对 sets（不写文件）")
    a = ap.parse_args()
    s = build(a)
    print_report(s, a.r0, a.r3)
    if a.check:
        with open(a.check, encoding="utf-8") as f:
            old = json.load(f)
        same = old["sets"] == s["sets"]
        print(f"\n与 {a.check} 的 sets {'一致' if same else '不一致'}")
        return 0 if same else 1
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"\n已写入 {a.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
