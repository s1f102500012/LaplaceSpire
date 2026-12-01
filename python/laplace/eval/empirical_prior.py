"""从一批对局统计每张牌的「带收缩的经验推进分」，生成叠加到粗评分里的数据文件（规格第 2 节「自动经验自举」）。

python3 -m laplace.eval.empirical_prior DIR [DIR ...] --out ../target/m0/card_empirical_prior.json [--k 8] [--per-floor 0.2] [--clip 2.0]

做法：
- 只用走到死亡或通关的局（中止的局不用）；每局取终局牌组里出现过的牌 ID（同一局多张只算一次）。
- 总体均值 mu = 这些局走到的总层数的平均；牌 c 的原始差 d_c = mean(持有 c 的局的层数) - mu。
- 按出现次数向 0 收缩：s_c = n_c / (n_c + k) * d_c。
- 终局牌组有「活得越久、拿的牌越多」的选择偏差（几乎每张非基础牌的 d_c 都偏正）。为了让分数表示「比一张典型的入手牌好多少」，
  再减去全部非基础 / 非诅咒牌按出现次数加权的 s_c 均值（文档里写为对规格的补充）。
- 换算成粗评分的单位：每层 per_floor 分（缺省 0.2，即 5 层 = 1 分），截断到 ±clip。
统计用的对局与评测用的对局必须分开（评测用另一批种子）。
"""
import argparse
import collections
import json

from .summarize import load, outcome


def build(rows, k=8.0, per_floor=0.2, clip=2.0, catalog=None):
    fin = [r for r in rows if outcome(r) != "aborted" and r.get("deck")]
    if not fin:
        raise SystemExit("没有可用的对局")
    mu = sum(r.get("floor") or 0 for r in fin) / len(fin)
    floors = collections.defaultdict(list)
    for r in fin:
        for cid in set(r["deck"]):
            floors[cid].append(r.get("floor") or 0)
    raw = {}
    for cid, fs in floors.items():
        n = len(fs)
        raw[cid] = (n, n / (n + k) * (sum(fs) / n - mu))
    excl = set()
    if catalog:
        for c in catalog.get("cards", []):
            if c.get("rarity") in ("Basic", "Curse", "Status") or c.get("type") in ("Curse", "Status"):
                excl.add(c.get("id"))
    w = [(n, s) for cid, (n, s) in raw.items() if cid not in excl]
    center = sum(n * s for n, s in w) / sum(n for n, _ in w) if w else 0.0
    scores = {cid: round(max(-clip, min(clip, (s - center) * per_floor)), 4) for cid, (n, s) in raw.items() if cid not in excl}
    return {
        "_说明": "M0 经验推进分（laplace.eval.empirical_prior 生成；叠加到 card_score）",
        "params": {"k": k, "per_floor": per_floor, "clip": clip}, "runs": len(fin), "mean_floor": round(mu, 3),
        "center": round(center, 4), "counts": {cid: n for cid, (n, _) in raw.items()}, "scores": scores,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--k", type=float, default=8.0)
    ap.add_argument("--per-floor", type=float, default=0.2)
    ap.add_argument("--clip", type=float, default=2.0)
    ap.add_argument("--catalog", default=None)
    ap.add_argument("--exclude-policy", default="simple-v1", help="不参与统计的策略（缺省去掉对照策略）")
    a = ap.parse_args()
    rows = [r for r in load(a.dirs) if r.get("policy") not in set(a.exclude_policy.split(","))]
    cat = json.load(open(a.catalog)) if a.catalog else None
    d = build(rows, a.k, a.per_floor, a.clip, cat)
    with open(a.out, "w") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    top = sorted(d["scores"].items(), key=lambda t: -t[1])
    print(f"对局 {d['runs']}，均值层数 {d['mean_floor']}，牌 {len(d['scores'])} 种；最高 {top[:8]}；最低 {top[-8:]}")


if __name__ == "__main__":
    main()
