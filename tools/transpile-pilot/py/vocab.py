"""M0：从 IR 统计词汇表、对应表覆盖、控制流与数值表达式形态、忽略表。

用法：python3 vocab.py <ir/cards.json> <api_map.tsv> [--json 输出路径]
"""
import collections
import json
import sys

import astlib as A

OK_STATUS = {"一一对应", "需适配", "IR构造", "表现"}


def load_map(path):
    m = {}
    for line in open(path, encoding="utf-8"):
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.rstrip("\n").split("\t")
        m[parts[0]] = {"status": parts[1], "kernel": parts[2] if len(parts) > 2 else "", "note": parts[3] if len(parts) > 3 else ""}
    return m


def stmt_kinds(stmts, out, depth=0):
    for s in stmts or []:
        out[s["s"]] += 1
        for key in ("then", "else", "body", "before_damage"):
            if isinstance(s.get(key), list):
                stmt_kinds(s[key], out, depth + 1)


def expr_shape(e):
    """数值表达式的形态（只看一层）。"""
    if not isinstance(e, dict):
        return "?"
    for k in ("num", "var", "calc", "local", "bin", "cond", "api", "read", "linq", "cast", "neg", "varref", "upgraded"):
        if k in e:
            if k == "var":
                return "var.int" if e.get("int") else "var"
            if k == "bin":
                return f"bin({e['bin']})"
            return k
    return next(iter(e.keys()), "?")


def amount_args(card):
    """收集「数量」位置的表达式：攻击伤害/次数、PowerCmd.Apply 的数量、GainBlock/Draw/GainEnergy 的数量。"""
    out = []
    for n in A.walk(card.get("on_play") or []):
        if n.get("s") == "attack":
            out.append(("attack.dmg", expr_shape(n["dmg"])))
            out.append(("attack.hits", expr_shape(n["hits"])))
        api = n.get("api")
        if api in ("PowerCmd.Apply", "CreatureCmd.GainBlock", "CardPileCmd.Draw", "PlayerCmd.GainEnergy", "PlayerCmd.GainStars",
                   "CreatureCmd.Damage", "ForgeCmd.Forge", "OstyCmd.Summon"):
            pos = [a for a in n["args"] if not a.get("name")]
            idx = {"PowerCmd.Apply": 2, "CreatureCmd.GainBlock": 1, "CardPileCmd.Draw": 1, "PlayerCmd.GainEnergy": 0,
                   "PlayerCmd.GainStars": 0, "CreatureCmd.Damage": 2, "ForgeCmd.Forge": 0, "OstyCmd.Summon": 1}[api]
            if len(pos) > idx:
                out.append((api, expr_shape(pos[idx]["e"])))
    return out


def main():
    cards = json.load(open(sys.argv[1], encoding="utf-8"))
    amap = load_map(sys.argv[2])
    use = collections.Counter()  # 键 → 用到它的牌数
    calls = collections.Counter()  # 键 → 出现次数（api）
    for c in cards:
        for v in c["vocab"]:
            use[v] += 1
        for n in A.walk(c.get("on_play") or []):
            if "api" in n:
                calls["api:" + n["api"]] += 1
            if n.get("s") == "attack":
                calls["api:DamageCmd.Attack"] += 1
    kinds = collections.Counter(k.split(":")[0] for k in use)
    print(f"distinct vocabulary keys: {len(use)}  {dict(kinds)}")
    status_keys = collections.defaultdict(list)
    for k in use:
        st = amap.get(k, {"status": "未登记"})["status"]
        status_keys[st].append(k)
    api_keys = [k for k in use if k.startswith("api:")]
    api_status = collections.Counter(amap.get(k, {"status": "未登记"})["status"] for k in api_keys)
    print("api keys by status:", dict(api_status), "total", len(api_keys))
    read_keys = [k for k in use if k.startswith("read:")]
    print("read keys by status:", dict(collections.Counter(amap.get(k, {"status": "未登记"})["status"] for k in read_keys)), "total", len(read_keys))
    # 调用次数加权
    tot_calls = sum(calls.values())
    w = collections.Counter()
    for k, n in calls.items():
        w[amap.get(k, {"status": "未登记"})["status"]] += n
    print(f"api call sites: {tot_calls}; by status: {dict(w)}")
    top = calls.most_common()
    acc = 0
    for i, (k, n) in enumerate(top, 1):
        acc += n
        if i in (10, 20, 30):
            print(f"  top {i} api keys cover {acc / tot_calls:.1%} of call sites")
    # 每张牌：词汇完整（全部键在对应表里且不是「无对应」）
    vocab_ok = 0
    struct_ok = 0
    both = 0
    block = collections.Counter()
    by_pool = collections.defaultdict(lambda: [0, 0, 0])
    for c in cards:
        s_ok = not c["issues"]
        bad = [k for k in c["vocab"] if amap.get(k, {"status": "未登记"})["status"] not in OK_STATUS]
        v_ok = not bad
        for k in bad:
            block[(amap.get(k, {"status": "未登记"})["status"], k)] += 1
        struct_ok += s_ok
        vocab_ok += v_ok
        both += s_ok and v_ok
        p = by_pool[c["pool"]]
        p[0] += 1
        p[1] += s_ok
        p[2] += s_ok and v_ok
    n = len(cards)
    print(f"cards {n}: structural {struct_ok} ({struct_ok / n:.1%}), vocab-mapped {vocab_ok} ({vocab_ok / n:.1%}), both {both} ({both / n:.1%})")
    for p, (a, b, c_) in sorted(by_pool.items(), key=lambda x: -x[1][0]):
        print(f"  {p:12s} {a:4d}  structural {b:4d}  full {c_:4d} ({c_ / a:.0%})")
    print("vocab blockers (cards):")
    for (st, k), cnt in block.most_common(40):
        print(f"  {cnt:3d} {st:4s} {k}")
    # 控制流
    sk = collections.Counter()
    cf_cards = collections.Counter()
    straight = 0
    lambdas = 0
    for c in cards:
        k = collections.Counter()
        stmt_kinds(c.get("on_play") or [], k)
        sk.update(k)
        flow = {x for x in k if x in ("if", "foreach", "repeat", "while", "return")}
        for x in flow:
            cf_cards[x] += 1
        if c.get("on_play") is not None and not flow:
            straight += 1
        lambdas += sum(1 for nn in A.walk(c.get("on_play") or []) if "lambda" in nn)
    print("IR statement kinds:", dict(sk))
    print("cards using control flow:", dict(cf_cards), "straight-line OnPlay:", straight, "lambdas:", lambdas)
    shapes = collections.Counter()
    for c in cards:
        for pos, sh in amount_args(c):
            shapes[(pos, sh)] += 1
    print("amount expression shapes:")
    for (pos, sh), cnt in sorted(shapes.items(), key=lambda x: (x[0][0], -x[1])):
        print(f"  {pos:24s} {sh:10s} {cnt}")
    ign = collections.Counter()
    for c in cards:
        for x in c["ignored"]:
            ign[x] += 1
    print(f"ignored presentation keys: {len(ign)} distinct")
    for k, v in ign.most_common(25):
        print(f"  {v:4d} {k}")
    up = collections.Counter()
    for c in cards:
        for u in c["upgrade"]:
            up[u["op"]] += 1
    print("upgrade ops:", dict(up))
    if "--json" in sys.argv:
        out = {
            "use": use, "calls": calls, "status_keys": {k: sorted(v) for k, v in status_keys.items()},
            "ignored": ign, "stmt_kinds": sk,
        }
        json.dump(out, open(sys.argv[sys.argv.index("--json") + 1], "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
