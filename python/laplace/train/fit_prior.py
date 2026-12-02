"""单卡 / 遗物「经验先验」的拟合（不需要 torch）。

在 python/ 目录下：

    python3 -m laplace.train.fit_prior --out ../target/prior/defect.json [--character DEFECT] \\
        [--target reach48|won|composite] [--boss-weight 0.5] [--split-upgrades] [--split-enchant] \\
        DIR [DIR ...]

DIR 可以是贪心采集批（目录下有 index.jsonl，日志路径相对它）或束搜索批（目录下任意深度有
Standard|Dread/<角色>/<种子>/summary.json 与 best_trajectory.macro.jsonl）；两种可以混着给，递归查找。

口径：
- 持有：取固定时点的牌组 / 遗物——进第 2 幕那一刻（act2）与进第 3 幕那一刻（act3）各算一份，只统计走到该时点的局。
  时点状态取宏观日志里第一个 act ≥ 该幕的观测。束搜索批只有最终分支的轨迹（best_trajectory），即最终分支沿途的状态。
- 目标：reach48 = 之后到达第 48 层（或通关）；won = 通关；composite = (reach48 + w × (1 − 本幕首领掉血比例)) / (1 + w)，
  w 即 --boss-weight，只用有战斗日志、打过本幕首领或死在本幕之前的局（没打到首领的局掉血记 1）。
  另报：通关率、本幕首领掉血比例（相对同来源均值的原始差，不收缩）。
- 来源分层：贪心按策略名（含 @扰动概率）各算一份、束搜索按批次（目录名去掉 g0/g1 这类分片）各算一份；
  每份内部用贝塔-二项经验贝叶斯：先验均值 = 该来源该时点的总体均值 p0，先验强度 m（各来源合并估一个）由
  各条目持有率的组间方差减去二项噪声（矩估计）得到；后验均值 (k + m·p0)/(n + m)，增量 = 后验均值 − p0，
  标准误 = 原始率的抽样标准误 sqrt(p0(1−p0)/n)。各来源的增量再按逆方差合并。
  注意：束搜索的不同开关组常用同一批种子，彼此并不独立，逆方差合并会高估把握。
- 一致性：贪心族与束搜索族各自合并后，两族持有数都 ≥ --consistency-min-n 的条目里，原始增量（k/n − p0）同号的比例。
- combined：同一条目 act2 / act3 两个时点的增量按逆方差合并（两时点并不独立，只当摘要用）；束搜索 --card-prior 读它。

**选择偏差扣不干净**：贪心本来就按手写 card_val 选牌，「持有某牌」与策略、种子、前面的运气都相关；分层只去掉了
策略之间的差别，去不掉「什么局会拿到这张牌」。增量是关联，不是因果。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re

_ACT_RE = re.compile(r'"act":\s*(\d+)')
_STEP_RE = re.compile(r'"kind":\s*"step"')
CAVEAT = ("持有与结果的关联，不是因果：贪心按手写 card_val 选牌，束搜索按估值选牌，什么局能拿到某张牌本身与结果相关；"
          "按策略来源分层只去掉了来源之间的差别，选择偏差扣不干净。")


# ---------------------------------------------------------------- 读取

def card_key(c, merge_upgrades=True, merge_enchant=True):
    k = c.get("id")
    if not merge_upgrades and (c.get("upgrades") or 0) > 0:
        k += "+" + str(c.get("upgrades"))
    if not merge_enchant and c.get("enchantment"):
        e = c["enchantment"]
        k += "#" + str(e.get("id") if isinstance(e, dict) else e)
    return k


def snapshots_at_acts(lines, acts=(2, 3)):
    """lines：宏观日志的行（字符串）。返回 {幕: observation}：每个幕取第一个 act ≥ 该幕的 step 观测。
    只对需要的行做 json 解析（step 行开头几百字符里就有 "act":N）。"""
    want = sorted(acts)
    out = {}
    for line in lines:
        if not want:
            break
        if not _STEP_RE.search(line, 0, 80):
            continue
        m = _ACT_RE.search(line, 0, 400)
        if not m:
            continue
        a = int(m.group(1))
        if a < want[0]:
            continue
        obs = json.loads(line).get("observation") or {}
        while want and a >= want[0]:
            out[want.pop(0)] = obs
    return out


def holdings(obs, merge_upgrades=True, merge_enchant=True):
    p = obs.get("player") or {}
    cards = {card_key(c, merge_upgrades, merge_enchant) for c in p.get("deck") or [] if c.get("id")}
    relics = {r.get("id") for r in p.get("relics") or [] if r.get("id")}
    return cards, relics


def boss_loss_by_act(combat_path):
    """{幕: 掉血比例}：本幕所有首领战 (开战生命 − 战末生命) / 开战生命上限之和；战败战末生命记 0。没有日志返回 None。"""
    if not combat_path or not os.path.exists(combat_path):
        return None
    out = {}
    with open(combat_path) as f:
        for line in f:
            c = json.loads(line)
            if c.get("room_type") != "Boss":
                continue
            st = c.get("start") or {}
            end = c.get("at_combat_end") or {}
            won = c.get("live_won", True)
            hp0, mhp = st.get("hp") or 0, st.get("maxHp") or 1
            hp1 = (end.get("hp") or 0) if won else 0
            a = c.get("act")
            out[a] = out.get(a, 0.0) + max(0, hp0 - hp1) / max(1, mhp)
    return out


def _read_lines(path):
    with open(path) as f:
        for line in f:
            yield line


def iter_greedy(root, character):
    idx = os.path.join(root, "index.jsonl")
    with open(idx) as f:
        for line in f:
            x = json.loads(line)
            if x.get("character") != character or x.get("status") != "ok":
                continue
            logs = x.get("logs") or []
            macro = next((l for l in logs if l.endswith(".macro.jsonl")), None)
            combat = next((l for l in logs if l.endswith(".combat.jsonl")), None)
            if not macro or not os.path.exists(os.path.join(root, macro)):
                continue
            yield {"source": "greedy:" + str(x.get("policy")), "family": "greedy", "seed": x.get("seed"),
                   "won": bool(x.get("won")), "floor": x.get("floor") or 0,
                   "macro": os.path.join(root, macro), "combat": os.path.join(root, combat) if combat else None}


def _beam_label(root, run_dir):
    rel = os.path.relpath(run_dir, root).split(os.sep)
    i = next((j for j, p in enumerate(rel) if p in ("Standard", "Dread")), len(rel))
    parts = [p for p in rel[:i] if not re.fullmatch(r"g\d+", p)]
    return "/".join(parts) or os.path.basename(os.path.normpath(root))


def iter_beam(root, character):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        if "summary.json" not in filenames or os.path.basename(os.path.dirname(dirpath)) != character:
            continue
        macro = os.path.join(dirpath, "best_trajectory.macro.jsonl")
        if not os.path.exists(macro):
            continue
        with open(os.path.join(dirpath, "summary.json")) as f:
            s = json.load(f)
        if s.get("crash"):
            continue
        yield {"source": "beam:" + _beam_label(root, dirpath), "family": "beam", "seed": s.get("seed"),
               "won": bool(s.get("won")), "floor": s.get("best_floor") or 0,
               "macro": macro, "combat": os.path.join(dirpath, "best_trajectory.combat.jsonl")}


def iter_runs(dirs, character):
    for d in dirs:
        greedy = False
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames.sort()
            if "index.jsonl" in filenames:
                greedy = True
                yield from iter_greedy(dirpath, character)
                dirnames[:] = []      # 贪心批的日志在它下面，不再往下找
        if not greedy:
            yield from iter_beam(d, character)


def load_records(dirs, character, acts=(2, 3), merge_upgrades=True, merge_enchant=True):
    """每局一条：{source, family, won, reach48, boss_loss: {幕: 比例}|None, at: {幕: (cards, relics)}}。"""
    recs = []
    seen = set()
    for r in iter_runs(dirs, character):
        if r["macro"] in seen:
            continue
        seen.add(r["macro"])
        snaps = snapshots_at_acts(_read_lines(r["macro"]), acts)
        recs.append({"source": r["source"], "family": r["family"], "seed": r["seed"], "won": r["won"],
                     "reach48": bool(r["won"] or r["floor"] >= 48),
                     "boss_loss": boss_loss_by_act(r["combat"]),
                     "at": {a: holdings(o, merge_upgrades, merge_enchant) for a, o in snaps.items()}})
    return recs


# ---------------------------------------------------------------- 估计

def target_value(rec, act, target="reach48", boss_weight=0.5):
    if target == "won":
        return 1.0 if rec["won"] else 0.0
    y = 1.0 if rec["reach48"] else 0.0
    if target == "reach48":
        return y
    bl = rec.get("boss_loss")
    if bl is None:
        return None
    loss = min(1.0, bl.get(act, 1.0))
    return (y + boss_weight * (1.0 - loss)) / (1.0 + boss_weight)


M_MAX = 10000.0


def _pq(p0):
    return max(p0 * (1 - p0), 0.01)


def fit_strength(items):
    """贝塔-二项先验强度 m 的矩估计，跨来源合并估一个 m。items：[(n, k, p0, N)]，p0 / N 是该条目所在来源的
    总体均值与局数。持有者是同一来源 N 局里的 n 局（不放回），原始增量 r − p0 的方差约为
    p0(1−p0)(1/n − 1/N) + V(1 − n/N)²，V = p0(1−p0)/(m+1) 是条目真实率的组间方差，于是
    1/(m+1) = Σ[n(r − p0)²/(p0(1−p0)) − (1 − n/N)] / Σ n(1 − n/N)²。
    结果夹在 [2, 10000]（≤ 0 时取上限：看不出条目之间的差别，全部收缩到均值）。"""
    items = [(n, k, p0, N) for n, k, p0, N in items if 0 < n < N]
    num = sum(n * (k / n - p0) ** 2 / _pq(p0) - (1 - n / N) for n, k, p0, N in items)
    den = sum(n * (1 - n / N) ** 2 for n, k, p0, N in items)
    if not items or num <= 0 or den <= 0:
        return M_MAX
    return min(M_MAX, max(2.0, den / num - 1))


def shrink(n, k, p0, m):
    """返回 (后验均值, 增量, 标准误)。后验均值 (k + m·p0)/(n + m)；标准误取原始率的抽样标准误 sqrt(p0(1−p0)/n)
    （不用后验标准差：m 很大时它会小得不真实），合并来源时当逆方差权重。"""
    p = (k + m * p0) / (n + m)
    return p, p - p0, math.sqrt(_pq(p0) / n)


def ivw(pairs):
    """[(增量, 标准误)] → (合并增量, 合并标准误)。"""
    pairs = [(d, s) for d, s in pairs if s and s > 0]
    if not pairs:
        return None, None
    w = [1 / s ** 2 for _, s in pairs]
    return sum(wi * d for wi, (d, _) in zip(w, pairs)) / sum(w), 1 / math.sqrt(sum(w))


def estimate(recs, act, kind, target="reach48", boss_weight=0.5, consistency_min_n=10):
    """kind：0 = 牌，1 = 遗物。返回 ({id: 记录}, 元信息)。"""
    by_src = {}
    for r in recs:
        if act not in r["at"]:
            continue
        y = target_value(r, act, target, boss_weight)
        if y is None:
            continue
        by_src.setdefault(r["source"], []).append((r, y))
    per_item = {}
    meta = {"sources": {}}
    fam_counts = {}
    counted = []
    for src, rows in sorted(by_src.items()):
        fam = rows[0][0]["family"]
        p0 = sum(y for _, y in rows) / len(rows)
        bl_rows = [r["boss_loss"].get(act) for r, _ in rows if r.get("boss_loss") and r["boss_loss"].get(act) is not None]
        bl0 = sum(bl_rows) / len(bl_rows) if bl_rows else None
        cnt = {}
        for r, y in rows:
            for i in sorted(r["at"][act][kind]):      # 排序：求和次序固定，结果与 PYTHONHASHSEED 无关
                c = cnt.setdefault(i, [0, 0.0, 0, []])
                c[0] += 1
                c[1] += y
                c[2] += 1 if r["won"] else 0
                b = (r.get("boss_loss") or {}).get(act)
                if b is not None:
                    c[3].append(b)
        counted.append((src, fam, len(rows), p0, bl0, cnt))
    m = fit_strength([(c[0], c[1], p0, nrows) for _, _, nrows, p0, _, cnt in counted for _, c in sorted(cnt.items())])
    meta["prior_strength"] = round(m, 2)
    for src, fam, nrows, p0, bl0, cnt in counted:
        meta["sources"][src] = {"family": fam, "runs": nrows, "p0": round(p0, 4)}
        for i, (n, k, wins, bls) in sorted(cnt.items()):
            _, d, se = shrink(n, k, p0, m)
            e = per_item.setdefault(i, {"by_source": {}})
            e["by_source"][src] = {"n": n, "k": k, "p0": p0, "delta": d, "se": se, "raw_delta": k / n - p0,
                                   "won": wins, "boss_loss_delta": (sum(bls) / len(bls) - bl0) if bls and bl0 is not None else None}
            f = fam_counts.setdefault(i, {}).setdefault(fam, [0, 0.0, 0.0])
            f[0] += n
            f[1] += k
            f[2] += n * p0
    out = {}
    agree = total = 0
    for i, e in sorted(per_item.items()):
        bs = e["by_source"]
        d, se = ivw([(v["delta"], v["se"]) for v in bs.values()])
        n = sum(v["n"] for v in bs.values())
        k = sum(v["k"] for v in bs.values())
        bld = [(v["boss_loss_delta"], v["n"]) for v in bs.values() if v["boss_loss_delta"] is not None]
        fam = {f: (c[1] - c[2]) / c[0] for f, c in fam_counts[i].items() if c[0] >= consistency_min_n}
        consistent = None
        if "greedy" in fam and "beam" in fam and fam["greedy"] != 0 and fam["beam"] != 0:
            consistent = (fam["greedy"] > 0) == (fam["beam"] > 0)
            total += 1
            agree += 1 if consistent else 0
        out[i] = {"id": i, "n": n, "rate": round(k / n, 4), "delta": round(d, 5), "se": round(se, 5),
                  "won_rate": round(sum(v["won"] for v in bs.values()) / n, 4),
                  "boss_loss_delta": round(sum(b * w for b, w in bld) / sum(w for _, w in bld), 4) if bld else None,
                  "family_raw_delta": {f: round(v, 4) for f, v in fam.items()}, "consistent": consistent,
                  "by_source": {s: {"n": v["n"], "delta": round(v["delta"], 5), "se": round(v["se"], 5)} for s, v in bs.items()}}
    meta["consistency"] = {"items_compared": total, "agree": agree, "rate": round(agree / total, 4) if total else None,
                           "min_n": consistency_min_n}
    return out, meta


def combine_acts(per_act):
    """{幕: {id: 记录}} → {id: {id, n, delta, se}}：两时点增量逆方差合并。"""
    ids = set()
    for d in per_act.values():
        ids |= set(d)
    out = {}
    for i in sorted(ids):
        rows = [d[i] for d in per_act.values() if i in d]
        dd, se = ivw([(r["delta"], r["se"]) for r in rows])
        out[i] = {"id": i, "n": sum(r["n"] for r in rows), "delta": round(dd, 5), "se": round(se, 5)}
    return out


def fit(dirs, character="DEFECT", target="reach48", boss_weight=0.5, merge_upgrades=True, merge_enchant=True,
        acts=(2, 3), consistency_min_n=10):
    recs = load_records(dirs, character, acts, merge_upgrades, merge_enchant)
    res = {"meta": {"character": character, "target": target, "boss_weight": boss_weight if target == "composite" else None,
                    "merge_upgrades": merge_upgrades, "merge_enchant": merge_enchant, "runs": len(recs),
                    "runs_by_source": {}, "acts": list(acts), "caveat": CAVEAT, "delta_unit": "目标概率（0~1）的增量"},
           "cards": {}, "relics": {}}
    for r in recs:
        res["meta"]["runs_by_source"][r["source"]] = res["meta"]["runs_by_source"].get(r["source"], 0) + 1
    for kind, name in ((0, "cards"), (1, "relics")):
        per_act = {}
        for a in acts:
            items, meta = estimate(recs, a, kind, target, boss_weight, consistency_min_n)
            per_act[a] = items
            res[name][f"act{a}"] = sorted(items.values(), key=lambda e: (-e["delta"], e["id"]))
            res["meta"].setdefault("estimates", {})[f"{name}.act{a}"] = meta
        res[name]["combined"] = sorted(combine_acts(per_act).values(), key=lambda e: (-e["delta"], e["id"]))
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--character", default="DEFECT")
    ap.add_argument("--target", choices=("reach48", "won", "composite"), default="reach48")
    ap.add_argument("--boss-weight", type=float, default=0.5, help="composite 目标里首领少掉血的权重")
    ap.add_argument("--split-upgrades", action="store_true", help="升级版与未升级版分开算（缺省合并）")
    ap.add_argument("--split-enchant", action="store_true", help="带附魔的按附魔分开算（缺省合并）")
    ap.add_argument("--consistency-min-n", type=int, default=10)
    a = ap.parse_args(argv)
    res = fit(a.dirs, a.character, a.target, a.boss_weight, not a.split_upgrades, not a.split_enchant,
              consistency_min_n=a.consistency_min_n)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    m = res["meta"]
    print(json.dumps({"runs": m["runs"], "runs_by_source": m["runs_by_source"],
                      "consistency": {k: v["consistency"] for k, v in m["estimates"].items()}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
