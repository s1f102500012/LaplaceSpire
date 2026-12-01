#!/usr/bin/env python3
"""通用批跑脚本：每个（配置，根）单独一个 `sts2 bench` 进程，带墙钟上限，逐根追加到 JSONL、可续跑，
跑完拼成与 `sts2 bench -o` 相同格式的结果 JSON（只用 Python 3 标准库，用 python3 -I 在工程根目录运行）。

与 tools/divergence_audit.py bench 的区别：配置不写死，用命令行给出；支持每根额外的策略覆盖
（恢复语料从宿主请求取的 isNonFinalAct3Boss），支持在同一配置下重复跑（--tag 区分）。

配置写法（--config 名字=参数串，可重复）：参数串原样传给 sts2 bench，`PROD` 展开为
`--policy tools/policy-lab/policies/prod.json --boss-policy tools/policy-lab/policies/prod-boss.json`。例：
  --config 'prod-r3=PROD --refine-turns 3'
  --config 'ad90=--policy tools/policy-lab/policies/pf-adaptive.json --beam 90 --nodes 2000000 --refine-turns 3'

语料：
  --corpus DIR          目录下的 *.json（场景或根状态），按名字排序
  --host-roots DIR      由 `prepare-host` 子命令生成的根目录（每根旁边有 <名字>.policy.json 时，
                        把它与配置的策略合并后传给 sts2；用于宿主请求里的 isNonFinalAct3Boss）
  --root-policy-dir D   每根另合并 D/<根名>.json（如 tools/potion_price_sweep.py gen 写的逐根药水价格覆盖）

子命令：
  run           批跑
  prepare-host  把 corpus/restored/host-requests/*.json 转成带 actIndex/mapCol/mapRow 的根状态文件
                （sts2 的根状态导入会还原这三个键），isNonFinalAct3Boss 为 true 的另写 <名字>.policy.json

内存：开跑每个求解前检查 vm_stat（Linux 上 /proc/meminfo 的 MemAvailable）的空闲 + 非活跃内存，低于 --min-free-gb（默认 3）就等。
每个求解经 /usr/bin/time -l 运行（只在 macOS 上；Linux 上不记），峰值常驻内存记进结果（maxRssMb）；超过 --max-rss-gb（默认 4）
的根照常落盘，但之后不再开新的求解，脚本以退出码 3 结束（停下来报告，避免拖垮同机任务）。
"""

import argparse
import concurrent.futures
import json
import os
import shlex
import subprocess
import sys
import threading
import time

POL_DIR = "tools/policy-lab/policies"
PROD_ARGS = ["--policy", f"{POL_DIR}/prod.json", "--boss-policy", f"{POL_DIR}/prod-boss.json"]


TIME_BIN = "/usr/bin/time"
MAX_JOBS = 3


def max_rss_mb(stderr):
    """/usr/bin/time -l（macOS）输出里的 maximum resident set size（字节）→ MB；没有时 None。"""
    for line in (stderr or "").splitlines():
        if "maximum resident set size" in line:
            try:
                return round(int(line.split()[0]) / 2**20)
            except ValueError:
                return None
    return None


def strip_time(stderr):
    """去掉 /usr/bin/time -l 追加在末尾的统计（从「… real … user … sys」那行起）。"""
    lines = (stderr or "").splitlines()
    for i, line in enumerate(lines):
        t = line.split()
        if len(t) >= 6 and t[1] == "real" and t[3] == "user":
            return "\n".join(lines[:i])
    return stderr or ""


def free_gb():
    if sys.platform.startswith("linux"):  # Linux 没有 vm_stat：用 /proc/meminfo 的 MemAvailable
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) / 2**20
        except OSError:
            pass
        return 99.0
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    except OSError:
        return 99.0
    page = 16384
    vals = {}
    for line in out.splitlines():
        if "page size of" in line:
            page = int(line.split("page size of")[1].split()[0])
        elif ":" in line:
            k, v = line.split(":", 1)
            try:
                vals[k.strip()] = int(v.strip().rstrip("."))
            except ValueError:
                pass
    return (vals.get("Pages free", 0) + vals.get("Pages inactive", 0)) * page / 2**30


def wait_memory(min_gb):
    while True:
        g = free_gb()
        if g >= min_gb:
            return
        print(f"  空闲 + 非活跃内存 {g:.1f} GB < {min_gb} GB，等 20 秒", flush=True)
        time.sleep(20)


def parse_config(spec):
    name, _, rest = spec.partition("=")
    args = []
    for tok in shlex.split(rest):
        args += PROD_ARGS if tok == "PROD" else [tok]
    return name.strip(), args


def merge_policy(base, over):
    out = dict(base)
    for k, v in over.items():
        out[k] = merge_policy(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def with_root_policy(args, extra_policy, tmp_dir, key):
    """把每根的额外策略合并进配置的 --policy / --boss-policy（没有时新建）。返回新参数表。"""
    if not extra_policy:
        return args
    out, i, seen = [], 0, False
    while i < len(args):
        a = args[i]
        if a in ("--policy", "--boss-policy"):
            with open(args[i + 1], encoding="utf-8") as f:
                pol = merge_policy(json.load(f), extra_policy)
            p = os.path.join(tmp_dir, f"{key}{a.replace('-', '_')}.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump(pol, f)
            out += [a, p]
            seen = seen or a == "--policy"
            i += 2
        else:
            out.append(a)
            i += 1
    if not seen:
        p = os.path.join(tmp_dir, f"{key}__policy.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(extra_policy, f)
        out += ["--policy", p]
    return out


def summarize(roots):
    s = {"roots": len(roots), "won": 0, "lost": 0, "errors": 0, "hpLostTotal": 0, "nodesTotal": 0,
         "elapsedMsTotal": 0, "adjustedFinalHpTotal": 0, "adjustedFinalHpV2TotalCenti": 0, "replayIssues": 0}
    for r in roots:
        if r.get("error"):
            s["errors"] += 1
            continue
        s["won" if r["won"] else "lost"] += 1
        s["hpLostTotal"] += r["hpLost"]
        s["nodesTotal"] += r["nodesExpanded"]
        s["elapsedMsTotal"] += r["elapsedMs"]
        s["adjustedFinalHpTotal"] += r["adjustedFinalHp"]
        s["adjustedFinalHpV2TotalCenti"] += r["metricV2"]["adjustedCenti"]
        s["replayIssues"] += 0 if r["replay"]["ok"] else 1
    return s


def corpus_files(a):
    d = a.host_roots or a.corpus
    files = sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".json") and not f.endswith(".policy.json"))
    exclude = set(a.exclude.split(",")) if a.exclude else set()
    only = set(a.only_roots.split(",")) if a.only_roots else None
    return [f for f in files if os.path.basename(f)[:-5] not in exclude and (only is None or os.path.basename(f)[:-5] in only)]


def cmd_run(a):
    out_dir = a.out_dir
    tmp = os.path.join(out_dir, "tmp")
    os.makedirs(tmp, exist_ok=True)
    configs = [parse_config(c) for c in a.config]
    files = corpus_files(a)
    lock = threading.Lock()
    done, headers, tasks = {}, {}, []
    for n, _ in configs:
        jl = os.path.join(out_dir, f"{n}.jsonl")
        recs = []
        if os.path.exists(jl):
            with open(jl, encoding="utf-8") as f:
                recs = [json.loads(x) for x in f if x.strip()]
        done[n] = {r["root"]["name"]: r for r in recs}
        headers[n] = next((r["header"] for r in recs if r.get("header")), None)
    for f in files:  # 按根交错，两个配置同时推进，便于中途看
        for n, args in configs:
            if os.path.basename(f)[:-5] not in done[n]:
                tasks.append((n, args, f))
    print(f"配置 {[n for n, _ in configs]}，{len(files)} 根，待跑 {len(tasks)}，并发 {a.jobs}，每根上限 {a.timeout} 秒", flush=True)

    def one(item):
        n, args, path = item
        name = os.path.basename(path)[:-5]
        key = f"{n}--{name}"
        out = os.path.join(tmp, f"{key}.json")
        extra = None
        pp = path[:-5] + ".policy.json"
        if os.path.exists(pp):
            with open(pp, encoding="utf-8") as f:
                extra = json.load(f)
        rp = os.path.join(a.root_policy_dir, name + ".json") if a.root_policy_dir else None
        if rp and os.path.exists(rp):
            with open(rp, encoding="utf-8") as f:
                extra = merge_policy(extra or {}, json.load(f))
        cmd = [a.sts2, "bench", path, *with_root_policy(args, extra, tmp, key), "-o", out]
        if stop.is_set():
            return
        if sys.platform == "darwin" and os.path.exists(TIME_BIN):  # -l 是 BSD time 的写法，GNU time 不认
            cmd = [TIME_BIN, "-l", *cmd]
        wait_memory(a.min_free_gb)
        t0 = time.time()
        header, root, p = None, None, None
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=a.timeout)
            if os.path.exists(out):
                with open(out, encoding="utf-8") as f:
                    res = json.load(f)
                root = res["roots"][0]
                header = {k: v for k, v in res.items() if k not in ("roots", "summary")}
                os.unlink(out)
            else:
                root = {"name": name, "path": path, "error": (strip_time(p.stderr).strip().splitlines() or ["?"])[-1]}
        except subprocess.TimeoutExpired:
            root = {"name": name, "path": path, "error": f"超时（墙钟 {a.timeout} 秒）", "timeout": True}
        root["wallSeconds"] = round(time.time() - t0, 1)
        rss = max_rss_mb(p.stderr) if p is not None else None
        if rss is not None:
            root["maxRssMb"] = rss
            if rss > a.max_rss_gb * 1024:
                print(f"!!! {n} {name}: 峰值常驻内存 {rss} MB 超过 {a.max_rss_gb} GB，停止开新的求解", flush=True)
                stop.set()
        with lock:
            with open(os.path.join(out_dir, f"{n}.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"root": root, "header": header}, ensure_ascii=False) + "\n")
            done[n][name] = {"root": root, "header": header}
            if header and headers[n] is None:
                headers[n] = header
            msg = root.get("error") or f"{'胜' if root['won'] else '负'} v2 {root['metricV2']['adjustedCenti'] / 100:g} 节点 {root['nodesExpanded']}"
            if not a.quiet:
                print(f"{n} {name}: {msg}（{root['wallSeconds']:.0f} s）", flush=True)

    stop = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(one, tasks))
    for n, args in configs:
        roots = sorted((r["root"] for r in done[n].values()), key=lambda r: r["name"])
        hdr = dict(headers[n] or {"formatVersion": 1})
        hdr["batchConfig"] = " ".join(args)
        hdr["batchCorpus"] = a.host_roots or a.corpus
        res = {**hdr, "roots": roots, "summary": summarize(roots)}
        with open(os.path.join(out_dir, f"{n}.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
            f.write("\n")
        sm = res["summary"]
        print(f"{n}: 胜 {sm['won']} 负 {sm['lost']} 错误 {sm['errors']}  v2 {sm['adjustedFinalHpV2TotalCenti'] / 100:g}  "
              f"节点 {sm['nodesTotal']}  耗时 {sm['elapsedMsTotal'] / 1000:.0f} s", flush=True)
    if stop.is_set():
        print("有根峰值常驻内存超限，批跑提前停止（已跑的结果已落盘，可续跑）", flush=True)
        return 3
    return 0


def cmd_prepare_host(a):
    os.makedirs(a.output, exist_ok=True)
    n = 0
    for f in sorted(os.listdir(a.host_requests)):
        if not f.endswith(".json"):
            continue
        with open(os.path.join(a.host_requests, f), encoding="utf-8") as fh:
            req = json.load(fh)
        root = dict(req["liveState"])
        # 根状态文件里宿主元数据与 LiveStateJson 平铺（同 roots/ 的写法）；请求顶层的同名字段优先
        for k in ("characterId", "ascension", "gameMode", "dominionId", "runModelIds", "encounterIsWeak",
                  "initialEncounterMonsterCount", "totalFloor", "hasMurderousModifier", "actIndex", "mapCol", "mapRow"):
            if k in req:
                root[k] = req[k]
        with open(os.path.join(a.output, f), "w", encoding="utf-8") as fh:
            json.dump(root, fh, ensure_ascii=False)
        extra = {}
        if req.get("isNonFinalAct3Boss"):
            extra["isNonFinalAct3Boss"] = True
        pp = os.path.join(a.output, f[:-5] + ".policy.json")
        if extra:
            with open(pp, "w", encoding="utf-8") as fh:
                json.dump(extra, fh)
        elif os.path.exists(pp):
            os.unlink(pp)
        n += 1
    print(f"已写 {n} 根到 {a.output}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--sts2", default="target/release/sts2")
    r.add_argument("--config", action="append", required=True)
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--corpus")
    g.add_argument("--host-roots")
    r.add_argument("--out-dir", required=True)
    r.add_argument("--jobs", type=int, default=2)
    r.add_argument("--timeout", type=int, default=300)
    r.add_argument("--exclude")
    r.add_argument("--only-roots")
    r.add_argument("--min-free-gb", type=float, default=3.0)
    r.add_argument("--max-rss-gb", type=float, default=4.0, help="单根峰值常驻内存上限，超过就停止开新的求解")
    r.add_argument("--root-policy-dir", help="每根另合并 DIR/<根名>.json（在根旁 .policy.json 之后）")
    r.add_argument("--quiet", action="store_true")
    p = sub.add_parser("prepare-host")
    p.add_argument("--host-requests", default="corpus/restored/host-requests")
    p.add_argument("-o", "--output", required=True)
    a = ap.parse_args()
    if a.cmd == "run" and a.jobs > MAX_JOBS:
        print(f"并发求解数超过 {MAX_JOBS}（内存约束），改为 {MAX_JOBS}", file=sys.stderr)
        a.jobs = MAX_JOBS
    return cmd_run(a) if a.cmd == "run" else cmd_prepare_host(a)


if __name__ == "__main__":
    sys.exit(main())
