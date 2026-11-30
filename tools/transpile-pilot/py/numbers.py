"""M1 数值比对：IR 提出的数值（变量基础值/升级值、元数据、升级规则）对照内核。

两边：
  - 元数据：IR 的构造函数实参与属性 ↔ sts2-types/src/generated_ids.rs 的 CARD_META_TABLE（按 CardId 枚举顺序）。
  - 数值：IR 里 OnPlay 实际用到的变量（含计算变量的基数/增量）与字面量 ↔ sts2-content/src/cards/*.rs
    on_play / on_play_resume 里该牌臂的 `if upg { A } else { B }` 数对与整数字面量。
  - 升级规则：IR 的费用增量、关键词增删 ↔ on_upgrade 里该牌所在臂的写法。

这是与 tools/check_card_numbers.py 独立的做法：那边从 C# 文本正则出发，这边从 IR 出发，只用 IR 实际引用的变量。
用法：python3 numbers.py <ir/cards.json> <仓库根> [-v]
"""
import collections
import json
import os
import re
import sys

import astlib as A

CARD_FILES = ["ironclad", "silent", "defect", "regent", "necrobinder", "fool", "colorless_special"]

KW_RUST = {"Exhaust": "EXHAUST", "Innate": "INNATE", "Retain": "RETAIN", "Ethereal": "ETHEREAL", "Sly": "SLY",
           "Unplayable": "UNPLAYABLE", "Eternal": "ETERNAL"}
TARGET_RUST = {"Self": "SelfTarget"}


def card_ids(root):
    src = open(os.path.join(root, "sts2-types/src/generated_ids.rs"), encoding="utf-8").read()
    m = re.search(r"pub enum CardId \{(.*?)\n\}", src, re.S)
    ids = {}
    for x in m.group(1).splitlines():
        mm = re.match(r"^\s+([A-Z]\w*)\s*=\s*(\d+),?$", x)
        if mm:
            ids[int(mm.group(2))] = mm.group(1)
    return [ids[i] for i in sorted(ids)]


def meta_table(root):
    src = open(os.path.join(root, "sts2-types/src/generated_ids.rs"), encoding="utf-8").read()
    i = src.index("pub static CARD_META_TABLE")
    rows = re.findall(r"CardMeta \{ (.*?) \},?\n", src[i:i + 2_000_000])
    ids = card_ids(root)
    out = {}
    for cid, row in zip(ids, rows):
        d = {}
        for k, v in re.findall(r"(\w+): ([^,]+(?:\([^)]*\))*(?:\.union\([^)]*\))*)", row):
            d[k] = v.strip()
        out[cid] = d
    return out


def rust_arms(root, fn_name):
    """各卡牌文件里 fn_name 函数体的臂：CardId → 臂文本（同一牌在多个模式里共享臂时都指向同一文本）。"""
    arms = collections.defaultdict(str)
    for f in CARD_FILES:
        src = open(os.path.join(root, f"sts2-content/src/cards/{f}.rs"), encoding="utf-8").read()
        for m in re.finditer(rf"\npub fn {fn_name}\(", src):
            start = m.start()
            nxt = re.search(r"\n(pub )?fn \w+", src[start + 10:])
            body = src[start: start + 10 + (nxt.start() if nxt else len(src))]
            # 臂头：行首 8 个空格 + CardId::X (| CardId::Y)* =>
            heads = list(re.finditer(r"\n {8}((?:CardId::\w+\s*\|\s*)*CardId::\w+)\s*=>", body))
            for j, h in enumerate(heads):
                end = heads[j + 1].start() if j + 1 < len(heads) else len(body)
                text = body[h.end(): end]
                for cid in re.findall(r"CardId::(\w+)", h.group(1)):
                    arms[cid] += text
    return arms


def rust_numbers(text):
    pairs = set()
    for a, b in re.findall(r"if upg \{\s*(-?\d+)\s*\} else \{\s*(-?\d+)\s*\}", text):
        pairs.add((int(b), int(a)))
    for a, b in re.findall(r"if upg \{\s*Dec::from_i32\((-?\d+)\)\s*\} else \{\s*Dec::from_i32\((-?\d+)\)\s*\}", text):
        pairs.add((int(b), int(a)))
    lits = set(int(x) for x in re.findall(r"(?<![\w.])(-?\d+)(?![\w.])", text))
    for name, v in (("ONE", 1), ("TWO", 2), ("ZERO", 0), ("HALF", None)):
        if f"Dec::{name}" in text and v is not None:
            lits.add(v)
    if "Dec::NEGATIVE_ONE" in text:
        lits.add(-1)
    return pairs, lits


def num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f == int(f) else f


def used_vars(card):
    if any(i["where"] == "OnPlay" for i in card["issues"]):
        # OnPlay 没能完整提取时，被跳过的语句里可能引用任何变量：退回到全部声明的变量
        return {v["name"] for v in card["vars"]}
    names = set()
    for n in A.walk(card.get("on_play") or []):
        for k in ("var", "varref", "calc"):
            if isinstance(n.get(k), str):
                names.add(n[k])
    # 计算变量依赖它的基数/增量变量
    byname = {v["name"]: v for v in card["vars"]}
    for n in list(names):
        v = byname.get(n)
        if v and v["kind"].startswith("Calculated"):
            for dep in ("CalculationBase", "CalculationExtra", "ExtraDamage"):
                if dep in byname:
                    names.add(dep)
    return names


def ir_pairs(card):
    """(变量名, 基础, 升级后)；只列 OnPlay 用到的。"""
    deltas = collections.defaultdict(float)
    for u in card["upgrade"]:
        if u["op"] == "var":
            deltas[u["name"]] += float(u["delta"])
    out = []
    used = used_vars(card)
    for v in card["vars"]:
        if v["name"] not in used:
            continue
        b = num(v["base"])
        if b is None:
            continue
        out.append((v["name"], b, num(b + deltas.get(v["name"], 0))))
    # cond(upgraded, a, b) 形式的字面量对
    byname = {v["name"]: v for v in card["vars"]}
    for n in A.walk(card.get("on_play") or []):
        if "cond" in n and isinstance(n["cond"], dict) and n["cond"].get("upgraded") and "num" in n["t"] and "num" in n["f"]:
            out.append(("cond", num(n["f"]["num"]), num(n["t"]["num"])))
        # if (IsUpgraded) { x += k } → (0, k)；if (IsUpgraded) { CardCmd.Upgrade(生成牌) } → (0, 1)
        if n.get("s") == "if" and n["c"].get("upgraded"):
            for m in A.walk(n["then"]):
                if m.get("s") == "set" and m["op"] == "+=" and "num" in m["e"]:
                    out.append(("upg-bonus", 0, num(m["e"]["num"])))
                if m.get("api") == "CardCmd.Upgrade":
                    out.append(("upg-generated", 0, 1))
        # -var → (-基础, -升级后)
        if "neg" in n and isinstance(n["neg"], dict) and "var" in n["neg"]:
            for name, b, u in list(out):
                if name == n["neg"]["var"]:
                    out.append(("neg:" + name, -b, -u))
    return out


def ir_literals(card):
    s = set()
    for n in A.walk(card.get("on_play") or []):
        if "num" in n and isinstance(n["num"], str):
            v = num(n["num"])
            if v is not None:
                s.add(v)
    return s


def main():
    cards = json.load(open(sys.argv[1], encoding="utf-8"))
    root = sys.argv[2]
    verbose = "-v" in sys.argv
    meta = meta_table(root)
    play_arms = rust_arms(root, "on_play")
    resume_arms = rust_arms(root, "on_play_resume")
    upg_arms = rust_arms(root, "on_upgrade")
    findings = []
    stats = collections.Counter()

    # ---- 元数据
    for c in cards:
        cid = c["id"]
        m = meta.get(cid)
        if not m:
            findings.append(("meta", cid, "Rust 无此 CardId", ""))
            continue
        im = c["meta"]
        stats["meta_cards"] += 1
        checks = []
        cost = 0 if im.get("x_cost") is True else im.get("cost")
        checks.append(("cost", str(cost), m.get("canonical_energy_cost")))
        checks.append(("type", f"CardType::{im.get('type')}", m.get("card_type")))
        checks.append(("rarity", f"CardRarity::{im.get('rarity')}", m.get("rarity")))
        checks.append(("target", f"TargetType::{TARGET_RUST.get(im.get('target'), im.get('target'))}", m.get("target_type")))
        checks.append(("star_cost", str(im.get("star_cost", -1)), m.get("canonical_star_cost")))
        checks.append(("max_upgrade", str(im.get("max_upgrade", 1)), m.get("max_upgrade_level")))
        kws = sorted(KW_RUST.get(k, k.upper()) for k in im.get("keywords", []))
        rk = m.get("base_keywords", "")
        rkw = sorted(re.findall(r"CardKeywords::(\w+)", rk.replace("empty", "")))
        rkw = [x for x in rkw if x != "empty"]
        checks.append(("keywords", ",".join(kws), ",".join(rkw)))
        bad = [(k, a, b) for k, a, b in checks if a != b]
        stats["meta_fields"] += len(checks)
        stats["meta_mismatch_fields"] += len(bad)
        if bad:
            stats["meta_mismatch_cards"] += 1
            for k, a, b in bad:
                findings.append(("meta", cid, k, f"IR={a} Rust={b}"))

    # ---- 数值
    for c in cards:
        cid = c["id"]
        if c.get("on_play") is None:
            continue
        text = play_arms.get(cid, "") + resume_arms.get(cid, "")
        if not text:
            stats["no_rust_arm"] += 1
            findings.append(("value", cid, "no-arm", "on_play 里找不到该牌的臂（可能用辅助函数或通配臂）"))
            continue
        stats["value_cards"] += 1
        rpairs, rlits = rust_numbers(text)
        pairs = ir_pairs(c)
        matched_rust_pairs = set()
        card_bad = False
        for name, b, u in pairs:
            stats["ir_values"] += 1
            if name in ("CalculationBase", "CalculationExtra", "ExtraDamage") and b == u and b in (0, 1):
                stats["const_trivial"] += 1  # 计算变量的恒等系数（基数 0、每单位 1），Rust 通常直接写计数
                continue
            if name == "upg-generated" and (b, u) not in rpairs:
                stats["upg_generated_other_form"] += 1  # Rust 用 if upg { card::upgrade(..) } 而不是数对
                continue
            if b != u:
                if (b, u) in rpairs:
                    matched_rust_pairs.add((b, u))
                    stats["pair_ok"] += 1
                else:
                    alt = [p for p in rpairs if p[0] == b]
                    if alt:
                        findings.append(("value", cid, name, f"升级值不同：IR {b}→{u}，Rust {alt}"))
                        card_bad = True
                        stats["pair_diff"] += 1
                    elif b in rlits and u in rlits:
                        stats["pair_split"] += 1  # 两个数都在，写法不是 if upg 数对
                    else:
                        findings.append(("value", cid, name, f"IR {b}→{u} 在 Rust 臂里没找到"))
                        card_bad = True
                        stats["pair_missing"] += 1
            else:
                if b in rlits:
                    stats["const_ok"] += 1
                else:
                    findings.append(("value", cid, name, f"IR 常量 {b} 在 Rust 臂里没找到"))
                    stats["const_missing"] += 1
                    card_bad = True
        lits = ir_literals(c)
        ir_vals = {b for _, b, _ in pairs} | {u for _, _, u in pairs} | lits
        for p in sorted(rpairs - matched_rust_pairs):
            if p[0] == p[1]:
                continue
            # Rust 有升级数对、IR 没有同一对
            if not any((b, u) == p for _, b, u in pairs):
                findings.append(("value", cid, "rust-pair", f"Rust 有 if upg {{{p[1]}}} else {{{p[0]}}}，IR 没有对应的升级变量"))
                stats["rust_pair_extra"] += 1
                card_bad = True
        stats["value_cards_flagged"] += card_bad

    # ---- 升级规则
    for c in cards:
        cid = c["id"]
        text = upg_arms.get(cid, "")
        for u in c["upgrade"]:
            if u["op"] == "cost":
                stats["upg_cost"] += 1
                if "base_energy_cost - 1" in text or "base_energy_cost -= 1" in text or "base_energy_cost" in text:
                    stats["upg_cost_ok"] += 1
                else:
                    findings.append(("upgrade", cid, "cost", f"IR 费用 {u['delta']}，on_upgrade 里没有该牌的费用改动"))
            if u["op"] in ("keyword_add", "keyword_remove"):
                stats["upg_kw"] += 1
                kw = KW_RUST.get(u["kw"], u["kw"].upper())
                verb = "insert" if u["op"] == "keyword_add" else "remove"
                if re.search(rf"{verb}\(CardKeywords::{kw}\)", text):
                    stats["upg_kw_ok"] += 1
                else:
                    findings.append(("upgrade", cid, u["op"], f"IR {verb} {kw}，on_upgrade 里没找到"))

    print(json.dumps(stats, ensure_ascii=False))
    kinds = collections.Counter((f[0], f[2] if f[0] != "value" else re.sub(r"[\d\-→ ,()\[\]]+", "#", f[3])[:30]) for f in findings)
    print(f"findings: {len(findings)}")
    for f in findings:
        if verbose or f[0] != "value" or "升级值不同" in f[3] or "rust-pair" == f[2]:
            print("  ", *f)
    out = os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "numbers.json")
    json.dump({"stats": stats, "findings": findings}, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
