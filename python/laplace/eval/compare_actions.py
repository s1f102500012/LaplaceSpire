"""核对确定性：比较两次运行里同一（角色, 种子, 策略）的逐步动作序列（局外轨迹 <run_id>.macro.jsonl）。

python3 -m laplace.eval.compare_actions DIR_A DIR_B
"""
import glob
import json
import os
import sys


def actions(path):
    out = []
    for line in open(path):
        r = json.loads(line)
        if "action" in r:
            out.append((r.get("step"), r.get("screen"), r.get("action")))
    return out


def main():
    a, b = sys.argv[1], sys.argv[2]
    fa = {os.path.basename(p): p for p in glob.glob(os.path.join(a, "**", "*.macro.jsonl"), recursive=True)}
    fb = {os.path.basename(p): p for p in glob.glob(os.path.join(b, "**", "*.macro.jsonl"), recursive=True)}
    same = diff = 0
    for name in sorted(set(fa) & set(fb)):
        x, y = actions(fa[name]), actions(fb[name])
        if x == y:
            same += 1
            print(f"相同 {name}：{len(x)} 步")
        else:
            diff += 1
            k = next((i for i, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
            print(f"不同 {name}：{len(x)} / {len(y)} 步，第 {k} 步起不同：{x[k:k+1]} vs {y[k:k+1]}")
    print(f"相同 {same}，不同 {diff}")
    return 0 if diff == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
