#!/usr/bin/env python3
"""核对 inventory.json 是否仍与代码对得上。

对每条清单：读取 file 的 [line_start, line_end] 行（前后各放宽 --slack 行），
检查 keywords 中的每个字面串是否都出现在该范围内。缺失即视为清单过期。

用法（在仓库根目录）：
    python3 tools/eval-inventory/check.py            # 只报告过期条目
    python3 tools/eval-inventory/check.py -v         # 逐条打印
    python3 tools/eval-inventory/check.py --slack 20 # 允许行号漂移 20 行
    python3 tools/eval-inventory/check.py --group H01_power_setup_table
退出码：0 全部通过；1 有过期条目；2 清单或文件读不到。
仅用标准库。
"""
import argparse
import collections
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inventory", default=os.path.join(HERE, "inventory.json"))
    ap.add_argument("--slack", type=int, default=0, help="行范围前后放宽的行数")
    ap.add_argument("--group", default=None, help="只查某一组")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    try:
        with open(args.inventory, encoding="utf-8") as f:
            rows = json.load(f)
    except OSError as e:
        print(f"读不到清单: {e}", file=sys.stderr)
        return 2

    cache = {}
    stale = []
    per_group = collections.Counter()
    for r in rows:
        if args.group and r["group"] != args.group:
            continue
        per_group[r["group"]] += 1
        path = os.path.join(ROOT, r["file"])
        if path not in cache:
            try:
                with open(path, encoding="utf-8") as f:
                    cache[path] = f.read().splitlines()
            except OSError as e:
                print(f"{r['id']}: 读不到 {r['file']}: {e}", file=sys.stderr)
                return 2
        lines = cache[path]
        lo = max(1, r["line_start"] - args.slack)
        hi = min(len(lines), r["line_end"] + args.slack)
        text = "\n".join(lines[lo - 1:hi])
        missing = [k for k in (r.get("keywords") or []) if k not in text]
        ok = not missing and r["line_end"] <= len(lines)
        if not ok:
            stale.append((r, missing))
        if args.verbose:
            mark = "ok   " if ok else "STALE"
            print(f"{mark} {r['id']} {r['group']} {r['file']}:{r['line_start']}-{r['line_end']}"
                  + (f" 缺 {missing}" if missing else ""))

    for r, missing in stale:
        if not args.verbose:
            print(f"STALE {r['id']} {r['group']} {r['file']}:{r['line_start']}-{r['line_end']} 缺 {missing}")
    total = sum(per_group.values())
    print(f"共 {total} 条，过期 {len(stale)} 条")
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
