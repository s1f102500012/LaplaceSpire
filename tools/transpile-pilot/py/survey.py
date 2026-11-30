"""M4：能力（Powers）与遗物（Relics）重写的战斗钩子方法，用同一个提升器做 M0 级调查。

只统计方法名与内核 HookSlot 同名的重写（即战斗内钩子），不生成代码。
用法：python3 survey.py <ast 目录> <api_map.tsv> <仓库根>
"""
import collections
import json
import os
import re
import sys

import astlib as A
import lift
import vocab


def hook_slots(root):
    src = open(os.path.join(root, "sts2-types/src/hooks.rs"), encoding="utf-8").read()
    m = re.search(r"pub enum HookSlot \{(.*?)\n\}", src, re.S)
    return set(re.findall(r"^\s+([A-Z]\w*)", m.group(1), re.M))


def stmt_count(stmts):
    n = 0
    for s in stmts or []:
        n += 1
        for k in ("then", "else", "body"):
            if isinstance(s.get(k), list):
                n += stmt_count(s[k])
    return n


def main():
    ast_dir, amap_path, root = sys.argv[1:4]
    amap = vocab.load_map(amap_path)
    card_vocab = set()
    cards = json.load(open(os.path.join(os.path.dirname(ast_dir.rstrip("/")), "ir", "cards.json"), encoding="utf-8"))
    for c in cards:
        card_vocab.update(c["vocab"])
    slots = hook_slots(root) | {"TryModifyStarCost"}
    out = {}
    for cat, entity in (("powers", "Power"), ("relics", "Relic")):
        d = A.load(os.path.join(ast_dir, f"{cat}.json"))
        n_methods = 0
        ok_struct = 0
        ok_full = 0
        ok_card_vocab = 0
        issues = collections.Counter()
        key_status = collections.Counter()
        new_keys = collections.Counter()
        call_sites = collections.Counter()
        classes_full = 0
        classes_with_hooks = 0
        stmts_total = 0
        stmts_ok = 0
        for cl in d["classes"]:
            hooks = [m for m in cl["methods"] if "override" in m["modifiers"] and m["name"] in slots and m.get("body") is not None]
            if not hooks:
                continue
            classes_with_hooks += 1
            cls_ok = True
            for m in hooks:
                n_methods += 1
                body, iss, ctx = lift.lift_method(cl, m, entity)
                keys = sorted(set(f"{a}:{b}" for a, b in ctx.vocab))
                for i in iss:
                    issues[i["cat"]] += 1
                st = not iss
                bad = [k for k in keys if amap.get(k, {"status": "未登记"})["status"] not in vocab.OK_STATUS]
                for k in keys:
                    key_status[amap.get(k, {"status": "未登记"})["status"]] += 1
                    if k not in card_vocab:
                        new_keys[k] += 1
                for n in A.walk(body):
                    if "api" in n:
                        call_sites["api:" + n["api"]] += 1
                ok_struct += st
                ok_full += st and not bad
                ok_card_vocab += st and all(k in card_vocab for k in keys)
                cls_ok = cls_ok and st and not bad
                # 语句级：顶层与嵌套语句里，不含未登记/无对应键的比例
                total = stmt_count(body)
                stmts_total += total
                for s in A.walk(body):
                    pass
                bad_stmts = sum(1 for s in body if s.get("s") == "unsupported")
                stmts_ok += total - bad_stmts
            classes_full += cls_ok
        sites = sum(call_sites.values())
        mapped_sites = sum(v for k, v in call_sites.items() if amap.get(k, {"status": "未登记"})["status"] in vocab.OK_STATUS)
        in_card_sites = sum(v for k, v in call_sites.items() if k in card_vocab)
        res = {
            "classes_with_combat_hooks": classes_with_hooks,
            "hook_methods": n_methods,
            "structural_ok": ok_struct,
            "structural_and_mapped": ok_full,
            "structural_and_only_card_vocab": ok_card_vocab,
            "classes_fully_ok": classes_full,
            "api_call_sites": sites,
            "api_call_sites_mapped": mapped_sites,
            "api_call_sites_in_card_vocab": in_card_sites,
            "top_level_statements": stmts_total,
            "issues": dict(issues.most_common()),
            "key_status": dict(key_status),
            "new_keys_top": new_keys.most_common(30),
            "distinct_new_keys": len(new_keys),
        }
        out[cat] = res
        print(f"== {cat}")
        for k, v in res.items():
            if k not in ("new_keys_top", "issues"):
                print(f"  {k}: {v}")
        print("  issues:", res["issues"])
        print("  new keys (not seen in cards):", res["distinct_new_keys"])
        for k, v in res["new_keys_top"][:20]:
            print(f"    {v:3d} {k}")
    json.dump(out, open(os.path.join(os.path.dirname(ast_dir.rstrip("/")), "survey.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
