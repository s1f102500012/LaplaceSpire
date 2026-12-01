#!/usr/bin/env python3
"""上机自检：自检不过就不许开始采数据（run_shard.sh 会检查本脚本写的通过标记）。

    python3 tools/cloud/selfcheck.py --out target/cloud/selfcheck-<时间> [--jobs 2] [--procs 2]
    python3 tools/cloud/selfcheck.py --out … --write-reference     # 只在 macOS 参考机上：内核或外壳改了之后更新参考数字

在仓库根目录运行（先 source target/cloud/env.sh，或在 macOS 本机直接跑）。两步：
1. 战斗语料：tools/batch_bench.py 用生产配置（PROD --dop 1，不限时）跑 corpus/community/scenarios 的 64 根，
   与 tools/cloud/reference/community-prod.json 逐根比对：胜负、节点数、转移数、v2 修正终局生命、掉血、动作序列散列；
   以及合计（64 根 64 胜、v2 1887.15、总节点 4859161——macOS arm64 参考机的数字）。任何一根不同都算不过。
2. 整局：经保护层用贪心启发式（Balanced，进阶 10）跑 2 局，要求 0 局崩溃 / 出错 / 中止、0 场终局比较对不上，
   且与 tools/cloud/reference/selfcheck-runs.json 的胜负、幕、层、战斗数、局外步数、牌组逐值相同（跨平台整局一致）。
通过时写 target/cloud/SELFCHECK_OK.json（含外壳构建指纹）；构建一变，标记就失效，要重跑自检。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from laplace.collect import common as C  # noqa: E402

REF_DIR = os.path.join(ROOT, "tools/cloud/reference")
REF_CORPUS = os.path.join(REF_DIR, "community-prod.json")
REF_RUNS = os.path.join(REF_DIR, "selfcheck-runs.json")
MARKER = os.path.join(ROOT, "target/cloud/SELFCHECK_OK.json")
CORPUS = "corpus/community/scenarios"
RUNS = [("IRONCLAD", "CLOUDCHK1", "Balanced"), ("SILENT", "CLOUDCHK2", "Balanced")]
RUN_FIELDS = ("won", "act", "floor", "combats", "steps", "deck", "death", "death_room_type", "mismatch_combats")
ROOT_FIELDS = ("won", "hpLost", "nodesExpanded", "transitionCount")


def actions_sha(actions):
    return hashlib.sha256(json.dumps(actions, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def corpus_view(res):
    roots = {}
    for r in res["roots"]:
        if r.get("error"):
            roots[r["name"]] = {"error": r["error"]}
            continue
        v = {k: r.get(k) for k in ROOT_FIELDS}
        v["v2Centi"] = r["metricV2"]["adjustedCenti"]
        v["actions"] = actions_sha(r.get("actions"))
        roots[r["name"]] = v
    s = res["summary"]
    return {"summary": {"roots": s["roots"], "won": s["won"], "errors": s["errors"], "nodesTotal": s["nodesTotal"],
                        "adjustedFinalHpV2TotalCenti": s["adjustedFinalHpV2TotalCenti"], "replayIssues": s["replayIssues"]},
            "roots": roots}


def step_corpus(out, jobs):
    d = os.path.join(out, "corpus")
    sts2 = os.path.join(ROOT, "target/release/sts2")
    cmd = [sys.executable, "-I", "tools/batch_bench.py", "run", "--sts2", sts2, "--config", "x=PROD --dop 1",
           "--corpus", CORPUS, "--out-dir", d, "--jobs", str(jobs), "--quiet"]
    t0 = time.time()
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    with open(os.path.join(out, "corpus.log"), "w") as f:
        f.write(p.stdout + p.stderr)
    res = C.read_json(os.path.join(d, "x.json"))
    if p.returncode != 0 or not res:
        return {"ok": False, "error": f"batch_bench 退出码 {p.returncode}（见 corpus.log）"}, None
    view = corpus_view(res)
    view["wall_s"] = round(time.time() - t0, 1)
    return view, res


def compare_corpus(view, ref):
    diffs = []
    for k, v in ref["summary"].items():
        if view["summary"].get(k) != v:
            diffs.append(f"合计 {k}: {view['summary'].get(k)} != 参考 {v}")
    for name, rv in ref["roots"].items():
        got = view["roots"].get(name)
        if got is None:
            diffs.append(f"{name}: 缺")
            continue
        for k, v in rv.items():
            if got.get(k) != v:
                diffs.append(f"{name} {k}: {got.get(k)} != 参考 {v}")
    for name in view["roots"]:
        if name not in ref["roots"]:
            diffs.append(f"{name}: 参考里没有")
    return diffs


def step_runs(out, procs):
    from laplace.host_client.runner import run_batch
    d = os.path.join(out, "runs")
    t0 = time.time()
    summary = run_batch(d, RUNS, procs=procs, asc=10, mode="Standard")
    recs = {}
    for fn in sorted(os.listdir(d)):
        if fn.startswith("runs-") and fn.endswith(".jsonl"):
            for r in C.read_jsonl(os.path.join(d, fn)):
                recs[r["seed"]] = r
    return {"guard_ok": summary.get("guard_ok"), "wall_s": round(time.time() - t0, 1),
            "runs": {s: {k: recs.get(s, {}).get(k) for k in RUN_FIELDS + ("error", "crash", "aborted", "divergent_combats",
                                                                          "solver_error_combats", "rss_mb", "wall_s")}
                     for _, s, _ in RUNS}}


def check_runs(rv, ref):
    problems = []
    if rv["guard_ok"] is not True:
        problems.append("保护层报告有差异（或没有完成比对）")
    for s, r in rv["runs"].items():
        if r.get("crash") or r.get("error") or r.get("aborted"):
            problems.append(f"{s}: 崩溃 / 出错 / 中止：{r.get('crash') or r.get('error') or r.get('aborted')}")
        if r.get("mismatch_combats"):
            problems.append(f"{s}: 终局比较对不上 {r['mismatch_combats']} 场")
        if ref:
            for k in RUN_FIELDS:
                if r.get(k) != ref["runs"][s].get(k):
                    problems.append(f"{s} {k}: {r.get(k)!r} != 参考 {ref['runs'][s].get(k)!r}")
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--jobs", type=int, default=2, help="语料求解并发（batch_bench 上限 3）")
    ap.add_argument("--procs", type=int, default=2, help="整局自检的外壳进程数")
    ap.add_argument("--skip-corpus", action="store_true", help="只用于排查；跳过时不写通过标记")
    ap.add_argument("--write-reference", action="store_true", help="把这次结果写成参考（只在 macOS 参考机上用）")
    a = ap.parse_args()
    out = os.path.abspath(a.out)
    if os.path.exists(out):
        raise SystemExit(f"{out} 已存在，换一个目录（不覆盖已有结果）")
    os.makedirs(out)
    build = C.build_fingerprint()
    report = {"time": C.now_iso(), "machine": C.machine_info(), "code": C.code_version(), "build": build}
    if build["missing"]:
        report["pass"] = False
        report["problems"] = [f"构建指纹缺文件：{build['missing']}（先跑 remote_setup.sh / source target/cloud/env.sh）"]
        C.write_json(os.path.join(out, "selfcheck.json"), report)
        print(json.dumps(report["problems"], ensure_ascii=False))
        return 2
    problems = []
    ref_corpus = C.read_json(REF_CORPUS)
    ref_runs = C.read_json(REF_RUNS)
    if not a.skip_corpus:
        print("[selfcheck] 1/2 战斗语料 64 根（生产配置）…", flush=True)
        view, _ = step_corpus(out, a.jobs)
        report["corpus"] = {"summary": view.get("summary"), "wall_s": view.get("wall_s"), "error": view.get("error")}
        if view.get("error"):
            problems.append(view["error"])
        elif a.write_reference:
            C.write_json(REF_CORPUS, {"note": "macOS arm64 参考机的结果；tools/cloud/selfcheck.py --write-reference 生成",
                                      "code": report["code"], "machine": {k: report["machine"][k] for k in ("platform", "machine")},
                                      **view, "wall_s": None})
        elif not ref_corpus:
            problems.append("没有参考文件 tools/cloud/reference/community-prod.json")
        else:
            d = compare_corpus(view, ref_corpus)
            report["corpus"]["diffs"] = d
            problems += [f"语料：{x}" for x in d[:50]]
        print(f"[selfcheck]   {json.dumps(report['corpus'].get('summary'), ensure_ascii=False)}  不同 {len(report['corpus'].get('diffs', []))} 处", flush=True)
    print("[selfcheck] 2/2 整局 2 局（Balanced，进阶 10，经保护层）…", flush=True)
    rv = step_runs(out, a.procs)
    report["runs"] = rv
    if a.write_reference:
        C.write_json(REF_RUNS, {"note": "macOS arm64 参考机的结果；tools/cloud/selfcheck.py --write-reference 生成",
                                "code": report["code"], "runs": {s: {k: r.get(k) for k in RUN_FIELDS} for s, r in rv["runs"].items()}})
        ref_runs = None
    p = check_runs(rv, ref_runs)
    problems += [f"整局：{x}" for x in p]
    if not ref_runs and not a.write_reference:
        problems.append("没有参考文件 tools/cloud/reference/selfcheck-runs.json")
    report["problems"] = problems
    report["pass"] = not problems and not a.skip_corpus
    C.write_json(os.path.join(out, "selfcheck.json"), report)
    if report["pass"]:
        C.write_json(MARKER, {"fingerprint": build["fingerprint"], "selfcheck": out, "time": report["time"],
                              "machine": report["machine"], "code": report["code"]})
    for x in problems[:60]:
        print("[selfcheck] 不过：", x)
    print(f"[selfcheck] {'通过' if report['pass'] else '没通过'}  构建指纹 {build['fingerprint']}  报告 {os.path.join(out, 'selfcheck.json')}")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
