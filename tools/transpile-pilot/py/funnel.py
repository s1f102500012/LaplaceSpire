"""各牌池的漏斗表：总数 → 有 OnPlay → 结构可提取 → 接口全部认识 → 成功生成 → 被有效测到 → 完全一致。

用法：python3 funnel.py <ir/cards.json> <api_map.tsv> <gen report.json> <harness json> [--min-eff N] [--md]

- 结构可提取：OnPlay 的 IR 没有 unsupported 语句；
- 接口全部认识：再要求词汇键都在对应表里、且不是「无对应」/「未登记」（与 vocab.py 同口径）；
- 被有效测到：至少 N 个用例（默认 1）里手写实现的结果与「什么也不做」基线不同；
- 完全一致：被有效测到，且全部用例导出状态一致。
"""
import collections
import json
import sys

import vocab

ORDER = ["Ironclad", "Silent", "Defect", "Regent", "Necrobinder", "Fool", "Colorless", "Token", "Event", "Status",
         "Curse", "Quest", "Deprecated"]


def main():
    cards = json.load(open(sys.argv[1], encoding="utf-8"))
    amap = vocab.load_map(sys.argv[2])
    rep = json.load(open(sys.argv[3], encoding="utf-8"))
    har = json.load(open(sys.argv[4], encoding="utf-8"))
    min_eff = int(sys.argv[sys.argv.index("--min-eff") + 1]) if "--min-eff" in sys.argv else 1
    gen = set(rep["generated"])
    rows = collections.OrderedDict((p, collections.Counter()) for p in ORDER)
    weak = []
    for c in cards:
        r = rows.setdefault(c["pool"], collections.Counter())
        r["总数"] += 1
        if c.get("on_play") is None:
            continue
        r["有 OnPlay"] += 1
        s_ok = not c["issues"]
        v_ok = all(amap.get(k, {"status": "未登记"})["status"] in vocab.OK_STATUS for k in c["vocab"])
        r["结构可提取"] += s_ok
        r["接口全部认识"] += s_ok and v_ok
        if c["id"] not in gen:
            continue
        r["成功生成"] += 1
        h = har.get(c["id"])
        if not h:
            continue
        any_ally = "AnyAlly" in str(c.get("meta", {}).get("target"))
        if any_ally:
            # 游戏要求存活的玩家生物 ≥ 2 才能打出（单人战斗打不出）；内核引擎把召唤物也算队友，测到的用例不是合法局面
            weak.append((c["id"], c["pool"], h["effective"], h["cases"], h["same"], "AnyAlly"))
        elif h["effective"] >= min_eff:
            r["被有效测到"] += 1
            r["完全一致"] += h["same"]
        else:
            weak.append((c["id"], c["pool"], h["effective"], h["cases"], h["same"], ""))
        r["生成里不一致"] += not h["same"]
    cols = ["总数", "有 OnPlay", "结构可提取", "接口全部认识", "成功生成", "被有效测到", "完全一致", "生成里不一致"]
    tot = collections.Counter()
    for r in rows.values():
        tot.update(r)
    rows["合计"] = tot
    if "--md" in sys.argv:
        print("| 牌池 | " + " | ".join(cols) + " |")
        print("|---|" + "---|" * len(cols))
        for p, r in rows.items():
            print(f"| {p} | " + " | ".join(str(r[c]) for c in cols) + " |")
    else:
        print(f"{'pool':12s}" + "".join(f"{c:>8s}" for c in cols))
        for p, r in rows.items():
            print(f"{p:12s}" + "".join(f"{r[c]:8d}" for c in cols))
    print(f"\n生成了但没被有效测到（有效用例 < {min_eff}，或 AnyAlly 单人打不出）：{len(weak)}")
    for w in weak:
        print(f"  {w[0]:22s} {w[1]:12s} eff {w[2]}/{w[3]} {'SAME' if w[4] else 'DIFF'} {w[5]}")


if __name__ == "__main__":
    main()
