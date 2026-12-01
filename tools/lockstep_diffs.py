#!/usr/bin/env python3
"""汇总锁步对拍的差异明细（OUT/diffs.jsonl，--lockstep 连走模式写出）。

用法：
  python3 -I tools/lockstep_diffs.py summary target/lockstep/cg1-*/ [--layer Other,Book] [--examples 4]
      每个差异类：步数、处数、涉及的批次/场、前几种（Rust 值, 真游戏值）组合与出现的动作。
  python3 -I tools/lockstep_diffs.py steps target/lockstep/cg1-*/ --cls 'semanticHistory.actorEvents'
      列出含这一类的每一步（批次 场 步 回合 动作 实体）与该类的全部差异项。
  python3 -I tools/lockstep_diffs.py exits target/lockstep/cg1-*/
      「没比到」的出口表：跳过（按原因）、只比结局、提前结束的场与其后未执行的步、补充抓取。
"""
import argparse
import collections
import glob
import json
import os
import sys


def load_dirs(patterns):
    dirs = []
    for p in patterns:
        dirs.extend(sorted(glob.glob(p)))
    return [d.rstrip('/') for d in dirs if os.path.isdir(d)]


def iter_diffs(dirs, terminal=False):
    """terminal=False 只给逐步比较的行；True 只给战斗结束那一步的终局比较行。"""
    for d in dirs:
        f = os.path.join(d, 'diffs.jsonl')
        if not os.path.exists(f):
            continue
        with open(f, encoding='utf-8') as fh:
            for line in fh:
                row = json.loads(line)
                if bool(row.get('terminal')) != terminal:
                    continue
                row['batch'] = os.path.basename(d)
                yield row


def short(v):
    if isinstance(v, dict) and 'kind' in v:
        vals = {k: x for k, x in v.items() if k != 'kind'}
        if len(vals) == 1:
            return f"{v['kind']}:{json.dumps(next(iter(vals.values())), ensure_ascii=False)}"
        return json.dumps(v, ensure_ascii=False, sort_keys=True)
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def cmd_summary(a):
    layers = set(a.layer.split(',')) if a.layer else None
    steps = collections.Counter()
    occ = collections.Counter()
    fights = collections.defaultdict(set)
    pairs = collections.defaultdict(collections.Counter)
    kinds = collections.defaultdict(collections.Counter)
    layer_of = {}
    for row in iter_diffs(load_dirs(a.dirs), a.terminal):
        seen = set()
        for x in row['diffs']:
            if layers and x['layer'] not in layers:
                continue
            c = x['cls']
            layer_of[c] = x['layer']
            occ[c] += 1
            if c not in seen:
                steps[c] += 1
                seen.add(c)
                kinds[c][f"{row['kind']}:{row['entity']}"] += 1
            fights[c].add((row['batch'], row['fight']))
            pairs[c][(x['kind'], short(x.get('rust')), short(x.get('live')))] += 1
    out = []
    for c, n in steps.most_common():
        out.append({
            'cls': c, 'layer': layer_of[c], 'steps': n, 'occurrences': occ[c], 'fights': len(fights[c]),
            'pairs': [{'kind': k, 'rust': r, 'live': l, 'n': m} for (k, r, l), m in pairs[c].most_common(a.examples)],
            'actions': kinds[c].most_common(a.examples),
        })
    if a.json:
        json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
        return
    for e in out:
        print(f"[{e['layer']}] {e['steps']:5} 步 {e['occurrences']:5} 处 {e['fights']:3} 场  {e['cls']}")
        for p in e['pairs']:
            print(f"        {p['n']:4}x {p['kind']}  rust={p['rust'][:110]}  live={p['live'][:110]}")
        print(f"        动作: {', '.join(f'{k}({n})' for k, n in e['actions'])}")


def cmd_steps(a):
    for row in iter_diffs(load_dirs(a.dirs), a.terminal):
        hits = [x for x in row['diffs'] if x['cls'] == a.cls or x['cls'].startswith(a.cls + '[') or x['cls'].startswith(a.cls + '.')]
        if not hits:
            continue
        print(f"{row['batch']} f{row['fight']:02d} s{row['step']} t{row['turn']} {row['kind']} {row['entity']} +{row['sinceAnchor']} norm={row.get('norm')}")
        for x in hits[: a.max]:
            print(f"    {x['kind']} {x['path']}  rust={short(x.get('rust'))[:160]}  live={short(x.get('live'))[:160]}")


def cmd_exits(a):
    skipped = collections.Counter()
    outcome_only = 0
    compared = 0
    total = 0
    early = collections.Counter()
    supp = collections.Counter()
    unsupported = collections.Counter()
    fail = collections.Counter()
    for d in load_dirs(a.dirs):
        s = json.load(open(os.path.join(d, 'summary.json'), encoding='utf-8'))
        total += s['TotalSteps']
        compared += s['Compared']
        outcome_only += s['OutcomeOnlyCompared']
        for k, v in s['Skipped'].items():
            skipped[k] += v
        for k, v in s.get('EarlyEndReasons', {}).items():
            early[k] += v
        for k, v in s.get('CaptureSupplementApplied', {}).items():
            supp[k] += v
        for k, v in s.get('UpstreamCaptureUnsupported', {}).items():
            unsupported[k] += v
        for k, v in s.get('CaptureFailByType', {}).items():
            fail[k] += v
    res = {
        'totalSteps': total, 'compared': compared, 'outcomeOnly': outcome_only, 'skipped': dict(skipped.most_common()),
        'earlyEnd': dict(early), 'upstreamUnsupported': dict(unsupported), 'captureSupplementApplied': dict(supp),
        'captureFail': dict(fail),
    }
    json.dump(res, sys.stdout, ensure_ascii=False, indent=1)
    print()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('summary')
    p.add_argument('dirs', nargs='+')
    p.add_argument('--layer')
    p.add_argument('--examples', type=int, default=4)
    p.add_argument('--json', action='store_true')
    p.add_argument('--terminal', action='store_true', help='只看战斗结束那一步的终局比较')
    p = sub.add_parser('steps')
    p.add_argument('dirs', nargs='+')
    p.add_argument('--cls', required=True)
    p.add_argument('--max', type=int, default=12)
    p.add_argument('--terminal', action='store_true')
    p = sub.add_parser('exits')
    p.add_argument('dirs', nargs='+')
    a = ap.parse_args()
    {'summary': cmd_summary, 'steps': cmd_steps, 'exits': cmd_exits}[a.cmd](a)


if __name__ == '__main__':
    main()
