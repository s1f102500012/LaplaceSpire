#!/usr/bin/env python3
"""守门语料：把 --export-gatekeeper 的原始导出整理进 corpus/gatekeeper/。

  python3 -I tools/gatekeeper_corpus.py build target/gatekeeper/raw corpus/gatekeeper

读 RAW/rows.jsonl（每场一行），只收两种形式都导出成功的场，复制 roots/ 与 host-requests/，写 manifest.json。
抽样规则由导出批次决定（见 corpus/gatekeeper/README.md），本脚本不再抽样。
"""
import json
import os
import shutil
import sys
from collections import Counter


def build(raw, out):
    rows = [json.loads(l) for l in open(os.path.join(raw, "rows.jsonl"), encoding="utf-8") if l.strip()]
    seen = {}
    for r in rows:  # 同一场多次导出时取最后一次
        seen[r["file"]] = r
    rows = sorted(seen.values(), key=lambda r: (r["seed"], r["phase"], r["fight"]))
    os.makedirs(os.path.join(out, "roots"), exist_ok=True)
    os.makedirs(os.path.join(out, "host-requests"), exist_ok=True)
    entries, skipped = [], Counter()
    for r in rows:
        f = r["file"]
        root = os.path.join(raw, "roots", f)
        req = os.path.join(raw, "host-requests", f)
        if r.get("error"):
            skipped[r["error"][:60]] += 1
            continue
        if not os.path.exists(root):
            skipped["无根状态:" + str(r.get("captureError"))[:50]] += 1
            continue
        if not os.path.exists(req):
            skipped["无宿主请求:" + str(r.get("hostRequestError"))[:50]] += 1
            continue
        shutil.copyfile(root, os.path.join(out, "roots", f))
        shutil.copyfile(req, os.path.join(out, "host-requests", f))
        char = r.get("character", "")
        entries.append({
            "name": f[:-5], "root": "roots/" + f, "hostRequest": "host-requests/" + f,
            "seed": r["seed"], "phase": r["phase"], "fight": r["fight"], "scenarioPhase": r.get("scenarioPhase"),
            "tag": r.get("tag"), "character": char, "encounter": r.get("encounter"), "roomType": r.get("roomType"),
            "gameMode": r.get("gameMode"), "dominion": r.get("dominion"), "ascension": r.get("ascension"),
            "monsters": r.get("monsters"), "actIndex": r.get("actIndex"), "mapCol": r.get("mapCol"), "mapRow": r.get("mapRow"),
            "startHp": r.get("startHp"), "startMaxHp": r.get("startMaxHp"), "hostBudgetMs": r.get("hostBudgetMs"),
        })
    man = {
        "schemaVersion": 1,
        "source": "tools/lockstep-host --export-gatekeeper（上游 FuzzScenarioGenerator 随机阵容，开战到第 1 回合可操作时抓取）",
        "notes": "随机生成的阵容，不是真实对局。roots/ 给 sts2 solve / bench；host-requests/ 给 sts2 solve-host。",
        "sampling": [
            {"seed": 4026, "phase": "sweep", "generated": 200, "fights": "0-79"},
            {"seed": 7001, "phase": "sweep", "generated": 200, "fights": "0-79"},
            {"seed": 7002, "phase": "sweep", "generated": 200, "fights": "0-79"},
            {"seed": 4026, "phase": "high-risk", "generated": 200, "fights": "0-49（高风险清扫）, 100-129（高风险协同）"},
            {"seed": 4026, "phase": "synergy", "generated": 58, "fights": "0-28"},
            {"seed": 7003, "phase": "all", "generated": 150, "fights": "0-49"},
        ],
        "count": len(entries),
        "skipped": dict(skipped),
        "byPhase": dict(Counter(e["phase"] for e in entries)),
        "byCharacter": dict(Counter(e["character"] for e in entries)),
        "byRoomType": dict(Counter(str(e["roomType"]) for e in entries)),
        "byGameMode": dict(Counter(e["gameMode"] for e in entries)),
        "entries": entries,
    }
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(man, fh, ensure_ascii=False, indent=1)
    print(json.dumps({k: man[k] for k in ["count", "skipped", "byPhase", "byCharacter", "byRoomType", "byGameMode"]}, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "build":
        print(__doc__)
        sys.exit(2)
    build(sys.argv[2], sys.argv[3])
