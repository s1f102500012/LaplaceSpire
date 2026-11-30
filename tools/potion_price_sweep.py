#!/usr/bin/env python3
"""药水定价扫描：把搜索质量与药水定价分开看（只用 Python 3 标准库，用 python3 -I 在工程根目录运行）。

子命令：
  gen      为语料里每根写一份策略覆盖 <输出目录>/<根名>.json，交给 tools/batch_bench.py --root-policy-dir：
             --factor F   开战药水栏里每种药水的价格 = round(内核计价 × F)（四舍五入，夹在 0–100），
                          写进 potionHpThresholdOverrides（「药水 ID → 价格」，覆盖内核计价，见
                          sts2-search/src/eval.rs strategic_hp_cost_for_root）；F = 0 即「随便喝」
             --disabled   potionPolicy = Disabled（开战药水全部禁用；战斗中生成的药不受影响）
           内核计价在这里按 eval.rs 复刻（9 / 14 / 18 三档，龙涎香 max(18, ⌈40% 最大生命⌉)，
           血药 max(9, ⌊20% 最大生命⌋ + 1)，药水形石头 0），只用来决定覆盖值。
  summary  对若干份批跑结果（名字=路径）报告不折算的原始结果：胜/负、终局生命合计、
           用掉的开战药水瓶数（按内核计价三档分开）、终局剩余的开战药水，并给出相邻两遍之间
           「每多喝一瓶药换多少终局生命」。

用法：
  python3 -I tools/potion_price_sweep.py gen --corpus corpus/community/scenarios --factor 0.5 -o target/x/f050
  python3 -I tools/potion_price_sweep.py summary --corpus corpus/community/scenarios x0.5=a.json x1.0=b.json ...
"""

import argparse
import json
import os
import sys

HIGH = {"Ambergris", "GlowwaterPotion", "SwiftPotion", "GamblersBrew", "Duplicator", "OrobicAcid", "PotOfGhouls"}
ELEVATED = {"DistilledChaos", "Clarity", "RadiantTincture", "CureAll", "LiquidMemories", "BottledPotential",
            "TouchOfInsanity"}


def camel(pid):
    """POTION.SWIFT_POTION → SwiftPotion；场景里已经是 SwiftPotion 的原样返回。"""
    if not pid.startswith("POTION."):
        return pid
    return "".join(w.capitalize() for w in pid[len("POTION."):].split("_"))


def base_price(pid, max_hp):
    if pid == "PotionShapedRock":
        return 0
    if pid == "Ambergris":
        return max(18, (max_hp * 4 + 9) // 10)
    if pid == "BloodPotion":
        return max(9, max_hp * 20 // 100 + 1)
    if pid in HIGH:
        return 18
    if pid in ELEVATED:
        return 14
    return 9


def tier(pid, max_hp):
    if pid == "BloodPotion":
        return "血药"
    p = base_price(pid, max_hp)
    return {9: "9", 14: "14", 18: "18", 0: "0"}.get(p, "18")


def load_belt(path):
    """返回 (开战药水栏 [ID 或 None]，最大生命)。场景文件或根状态都行。"""
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    if "deck" in d and "enemies" in d:
        return [camel(p) if p else None for p in d.get("potions") or []], d.get("maxHp", 80)
    pl = d["player"]
    return [camel(p) if p else None for p in pl.get("potionSlots") or []], pl["maxHp"]


def corpus_files(d):
    return sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".json") and not f.endswith(".policy.json"))


def cmd_gen(a):
    os.makedirs(a.output, exist_ok=True)
    n = 0
    for path in corpus_files(a.corpus):
        name = os.path.basename(path)[:-5]
        belt, max_hp = load_belt(path)
        if a.disabled:
            pol = {"potionPolicy": "Disabled"}
        else:
            ov = {}
            for pid in belt:
                if pid:
                    ov[pid] = max(0, min(100, int(base_price(pid, max_hp) * a.factor + 0.5)))
            pol = {"potionHpThresholdOverrides": ov}
        with open(os.path.join(a.output, name + ".json"), "w", encoding="utf-8") as f:
            json.dump(pol, f)
        n += 1
    print(f"已写 {n} 根到 {a.output}")
    return 0


def consumed_start_potions(belt, actions, root_consumed):
    """开战药水里被用掉的（按栏位 + ID 对上 UsePotion；同一栏位只认第一次，之后是生成的药）。
    对不上的余数（如瓶装妖精自动触发）记为「其它」。返回 [药水 ID 或 '其它']。"""
    left = {i: p for i, p in enumerate(belt) if p}
    used = []
    for act in actions:
        if act.get("kind") != "UsePotion":
            continue
        i = act.get("potionSlot")
        if i in left and act.get("potionId") == left[i]:
            used.append(left.pop(i))
    extra = max(0, (root_consumed or 0) - len(used))
    return used + ["其它"] * extra


def cmd_summary(a):
    belts = {}
    for path in corpus_files(a.corpus):
        belts[os.path.basename(path)[:-5]] = load_belt(path)
    rows = []
    per_root = {}
    for arg in a.bench:
        label, path = arg.split("=", 1)
        with open(path, encoding="utf-8") as f:
            b = json.load(f)
        row = {"label": label, "roots": 0, "won": 0, "lost": 0, "errors": 0, "finalHpTotal": 0,
               "startPotions": 0, "used": {"9": 0, "14": 0, "18": 0, "血药": 0, "0": 0, "其它": 0}, "usedTotal": 0,
               "leftStart": 0, "nodesTotal": 0}
        for r in b["roots"]:
            row["roots"] += 1
            if r.get("error"):
                row["errors"] += 1
                continue
            belt, max_hp = belts[r["name"]]
            won = bool(r.get("metricWon", r["won"]))
            row["won" if won else "lost"] += 1
            row["finalHpTotal"] += r["finalHp"] if won else 0
            row["nodesTotal"] += r["nodesExpanded"]
            held = sum(1 for p in belt if p)
            row["startPotions"] += held
            used = consumed_start_potions(belt, r["actions"], r["metricV2"]["rootPotionsConsumed"])
            for pid in used:
                row["used"][pid if pid == "其它" else tier(pid, max_hp)] += 1
            row["usedTotal"] += len(used)
            # 没打赢按「药水全丢」，剩余记 0
            row["leftStart"] += (held - len(used)) if won else 0
            per_root.setdefault(r["name"], {})[label] = {"won": won, "finalHp": r["finalHp"] if won else 0,
                                                        "used": len(used)}
        rows.append(row)
    print(f"{'遍':<10} {'胜':>3} {'负':>3} {'错':>3} {'终局生命合计':>10} {'用药':>5} {'9档':>4} {'14档':>4} {'18档':>4} "
          f"{'血药':>4} {'其它':>4} {'剩余开战药':>8} {'节点合计':>11}")
    for r in rows:
        u = r["used"]
        print(f"{r['label']:<10} {r['won']:>3} {r['lost']:>3} {r['errors']:>3} {r['finalHpTotal']:>10} {r['usedTotal']:>5} "
              f"{u['9']:>4} {u['14']:>4} {u['18']:>4} {u['血药']:>4} {u['其它']:>4} {r['leftStart']:>8} {r['nodesTotal']:>11}")
    print("\n相邻两遍（只算两遍都赢、都没出错的根）：")
    for x, y in zip(rows, rows[1:]):
        dh = dp = n = 0
        flips = []
        for name, d in per_root.items():
            if x["label"] in d and y["label"] in d:
                p, q = d[x["label"]], d[y["label"]]
                if p["won"] != q["won"]:
                    flips.append(f"{name}（{x['label']} {'胜' if p['won'] else '负'} → {y['label']} {'胜' if q['won'] else '负'}）")
                    continue
                if p["won"]:
                    n += 1
                    dh += p["finalHp"] - q["finalHp"]
                    dp += p["used"] - q["used"]
        marg = f"{dh / dp:.2f}" if dp else "—"
        print(f"  {x['label']} → {y['label']}：{n} 根，{x['label']} 多喝 {dp} 瓶，终局生命多 {dh}，每瓶 {marg}"
              + (f"；胜负翻转 {len(flips)}: {', '.join(flips)}" if flips else ""))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"rows": rows, "perRoot": per_root}, f, ensure_ascii=False, indent=1)
            f.write("\n")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--corpus", required=True)
    g.add_argument("-o", "--output", required=True)
    m = g.add_mutually_exclusive_group(required=True)
    m.add_argument("--factor", type=float)
    m.add_argument("--disabled", action="store_true")
    s = sub.add_parser("summary")
    s.add_argument("--corpus", required=True, help="语料目录（取开战药水栏与最大生命）")
    s.add_argument("bench", nargs="+", help="名字=批跑结果.json，按价格从低到高排")
    s.add_argument("--json")
    a = ap.parse_args()
    return cmd_gen(a) if a.cmd == "gen" else cmd_summary(a)


if __name__ == "__main__":
    sys.exit(main())
