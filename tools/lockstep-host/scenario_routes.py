#!/usr/bin/env python3
"""把 --versus 在随机场景上写下的 Rust 路线整理成 --replay-scenario-routes 的路线文件。

用法：
  python3 -I tools/lockstep-host/scenario_routes.py build --versus-dir DIR (--seed S | --spec-dir SPECS) [--fights 50] [--phase all]
      [--max-turns 30] [--config rust-prod] [--tags T1,T2 | 全部有 rustroute 的场] [--sts2 target/release/sts2]
      --work WORKDIR -o routes.json

每场：
  - root：DIR/requests/<配置>/<场>.json 平铺成根状态（同 tools/batch_bench.py prepare-host），写 WORKDIR/roots/<场>.json；
  - actions：`sts2 teacher-convert <请求> DIR/rustroute/<配置>/<场>.json` 在 Rust 内核上把宿主轨迹解析成 PlannedAction；
  - claim：rustroute 里 Rust 自称的终局（胜负、终局生命、最大生命），用药取结果行的 claimPotions；
  - scenario：{fights, seed, phase, maxTurns, index}，index 是结果行的 fight；给 --spec-dir 时是 {spec: <规格文件>}。
--seed / --fights / --phase / --max-turns 必须与那次 --versus 的参数相同，场景才是同一个。
"""
import argparse
import json
import os
import subprocess
import sys

HOST_KEYS = ("characterId", "ascension", "gameMode", "dominionId", "runModelIds", "encounterIsWeak",
             "initialEncounterMonsterCount", "totalFloor", "hasMurderousModifier", "actIndex", "mapCol", "mapRow")


def cmd_build(a):
    rows = {}
    with open(os.path.join(a.versus_dir, "results.jsonl"), encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                rows[r["tag"]] = r
    rdir = os.path.join(a.versus_dir, "rustroute", a.config)
    qdir = os.path.join(a.versus_dir, "requests", a.config)
    tags = a.tags.split(",") if a.tags else sorted(f[:-5] for f in os.listdir(rdir) if f.endswith(".json"))
    os.makedirs(os.path.join(a.work, "roots"), exist_ok=True)
    os.makedirs(os.path.join(a.work, "convert"), exist_ok=True)
    routes, skipped = [], []
    for tag in tags:
        row = rows.get(tag)
        rp, qp = os.path.join(rdir, tag + ".json"), os.path.join(qdir, tag + ".json")
        if row is None or not os.path.exists(rp) or not os.path.exists(qp):
            skipped.append(f"{tag}: 没有结果行 / rustroute / 请求")
            continue
        with open(qp, encoding="utf-8") as f:
            req = json.load(f)
        root = dict(req["liveState"])
        for k in HOST_KEYS:
            if k in req:
                root[k] = req[k]
        root_path = os.path.abspath(os.path.join(a.work, "roots", tag + ".json"))
        with open(root_path, "w", encoding="utf-8") as f:
            json.dump(root, f, ensure_ascii=False)
        conv = os.path.join(a.work, "convert", tag + ".json")
        p = subprocess.run([a.sts2, "teacher-convert", qp, rp, "--json-out", conv], capture_output=True, text=True)
        if p.returncode != 0 or not os.path.exists(conv):
            skipped.append(f"{tag}: teacher-convert 失败 {p.stderr.strip()[:200]}")
            continue
        with open(conv, encoding="utf-8") as f:
            c = json.load(f)
        if not c.get("ok"):
            skipped.append(f"{tag}: teacher-convert 未走通 {c.get('converted')}/{c.get('total')}")
            continue
        with open(rp, encoding="utf-8") as f:
            term = json.load(f)["terminal"]
        rr = row.get(a.config) or {}
        routes.append({
            "name": tag, "source": a.config,
            "scenario": ({"spec": os.path.abspath(os.path.join(a.spec_dir, tag + ".json"))} if a.spec_dir
                         else {"fights": a.fights, "seed": a.seed, "phase": a.phase, "maxTurns": a.max_turns, "index": row["fight"]}),
            "root": root_path, "actions": c["actions"],
            "claim": {
                "won": bool(term["allEnemiesDead"] and not term["playerDead"]), "finalHp": term["playerHp"],
                "maxHp": term["playerMaxHp"], "potionsUsed": rr.get("claimPotions"),
                "startPotions": row.get("startPotions"), "outstandingStolen": term.get("outstandingStolenResource"),
                "handCount": term.get("handCount"), "stars": term.get("stars"),
            },
        })
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump({"routes": routes}, f, ensure_ascii=False)
    print(f"写了 {len(routes)} 条路线到 {a.output}；跳过 {len(skipped)}")
    for s in skipped:
        print("  跳过", s)
    return 0 if routes else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--versus-dir", required=True)
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--seed", type=int)
    g.add_argument("--spec-dir", help="--versus --specs 的场：规格文件所在目录（文件名 = 场名.json）")
    b.add_argument("--fights", type=int, default=50)
    b.add_argument("--phase", default="all")
    b.add_argument("--max-turns", type=int, default=30)
    b.add_argument("--config", default="rust-prod")
    b.add_argument("--tags")
    b.add_argument("--sts2", default="target/release/sts2")
    b.add_argument("--work", required=True)
    b.add_argument("-o", "--output", required=True)
    a = ap.parse_args()
    return cmd_build(a)


if __name__ == "__main__":
    sys.exit(main())
