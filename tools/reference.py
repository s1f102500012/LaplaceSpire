#!/usr/bin/env python3
"""社区语料「已知最好结果」参照表与遗憾值工具（只用 Python 3 标准库，用 python3 -I 运行）。

子命令：
  build   按一组束宽批跑语料、逐条回放验证、写参照表
  regret  给一次 bench 结果算相对参照表的遗憾值
  merge   把任意若干份 bench 结果并进参照表（某根更好就替换，记录来源配置），写到 -o 指定的新文件

结果来源：新版 sts2 bench（及 solve --json）在进程内回放、自带 finalHp / potionsUsed /
potionsHeldAtStart / adjustedFinalHp 等终局字段（口径与本文件相同，Rust 侧常量在
sts2-cli/src/outcome.rs）。结果带这些字段时直接用，不再外部回放（finalHpSource 记为
inProcessReplay；开局带待选项的根也有真实值）；旧格式结果仍按下面的外部回放处理。

口径（--metric，默认 v2；三者都写进参照表，排序与遗憾按所选口径）：
  v2          adjustedFinalHpV2 = sts2 结果里 metricV2.adjustedCenti / 100：终局生命 + 药水栏价值差，
              每瓶药的价值取内核计价，带求解器整场结算的修正（见 sts2 compare --help、
              sts2-cli/src/outcome.rs）。旧格式结果 / 旧参照表没有这个字段时，用
              sts2 evaluate 在进程内回放动作序列现算（不在 Python 里另抄药水价值表）
  v2-literal  adjustedFinalHpV2Literal：字面定义「终局生命 + 终局药水价值 − 开战药水价值」
  v1          下面的「折算终局生命」（每瓶 9 点）

v1 指标（口径集中在本文件开头的常量与 metric()，要改口径改这里）：
  终局生命      打赢时为回放到战斗结束瞬间玩家的 currentHp；没打赢记 0
  用药瓶数      max(动作序列里 UsePotion 的条数, 开战与终局药水栏的净减少数)：
                主动喝药之外，把自动触发的药水（如瓶装妖精）也算上；战斗中生成又喝掉的药也算
  折算终局生命  打赢时 = 终局生命 − 9 × 用药瓶数
                没打赢 = −9 × 开战时持有的药水瓶数（「生命归零、药水全丢」），
                保证任何一场胜利都不低于失败（照字面「没打赢记 0」时，靠喝药险胜会排在失败后面）
  排序          先胜负（胜在前），再所选口径的折算终局生命高、原始终局生命高、节点数少、束宽小

回放：sts2 new 建根，sts2 step 一次性回放整条动作序列。bench 结果里的动作是
sts2_search::PlannedAction，转成 sts2-ffi 的 OracleActionJson：
  PlayCard / EndTurn    原样（字段名一致）
  UsePotion             去掉 potionId（OracleActionJson 没有这个字段）
  TurnSetup{choices}    每个 choices[i] 转成一条 ResumeChoice{selectedIndices: choices[i]}
另做一次「去掉最后一个动作」的回放，确认战斗恰好在最后一个动作结束（step 遇到战斗结束会
忽略剩下的动作，只回放一次看不出来）。

已知回放不了的情况：根状态停在待决选择上（如赌博筹码，搜索第一步是 TurnSetup）。sts2 new
导出的 LiveStateJson 不带待决选择（导入时 pending 固定为 None），ResumeChoice 报
「no pending choice to resume」。这类根退回搜索统计：终局生命取下界 max(startHp − hpLost, 1)，
标为 lowerBoundFromHpLost。

用法（工程根目录）：
  python3 -I tools/reference.py build [--sts2 BIN] [--scenarios DIR] [--metric v2] [-o corpus/community/reference.json]
  python3 -I tools/reference.py regret [名字=]<bench结果.json>... [--reference …] [--set debug|holdout|gatekeeper] [--no-detail]
  python3 -I tools/reference.py resplit --reference <参照表> --split batch --split-overrides corpus/split-overrides.json --in-place
  python3 -I tools/reference.py merge <bench结果.json>... -o <新参照表.json> [--reference ...] [--metric v2]
"""

import argparse
import concurrent.futures
import datetime
import json
import os
import subprocess
import sys
import tempfile
import time

DEFAULT_BEAMS = [10, 20, 30, 45, 60, 90, 120, 180, 240, 360, 480]
DEFAULT_NODES = 2_000_000
DEFAULT_DOP = 4
POTION_HP_COST = 9  # 上游社区口径：每多用一瓶药折 9 点生命
METRIC_VERSION = 2
METRIC_FIELDS = {"v1": "adjustedFinalHp", "v2": "adjustedFinalHpV2", "v2-literal": "adjustedFinalHpV2Literal"}
METRIC = "v2"  # 由命令行 --metric 设定


# ---------------------------------------------------------------- 指标


def metric(won, final_hp, potions, start_potions):
    """返回 (终局生命, 折算终局生命)。口径见文件头。"""
    if not won:
        return 0, -POTION_HP_COST * start_potions
    return final_hp, final_hp - POTION_HP_COST * potions


def value(r, metric=None):
    """一条结果在所选口径下的折算终局生命（点生命）。"""
    return r[METRIC_FIELDS[metric or METRIC]]


def v2_fields(m):
    """sts2 结果里的 metricV2 → 参照表用的 v2 字段。"""
    return {"adjustedFinalHpV2": round(m["adjustedCenti"] / 100, 2),
            "adjustedFinalHpV2Literal": round(m["literalCenti"] / 100, 2)}


ROOM_TITLES = (("Monster", "普通"), ("Elite", "精英"), ("Boss", "首领"))
_ROOM_CACHE = {}


def scenario_room_type(path):
    """场景 / 根文件里的 roomType（Monster / Elite / Boss）；读不到返回 None。"""
    if path not in _ROOM_CACHE:
        try:
            with open(path, encoding="utf-8") as f:
                _ROOM_CACHE[path] = json.load(f).get("roomType")
        except (OSError, ValueError):
            _ROOM_CACHE[path] = None
    return _ROOM_CACHE[path]


def room_breakdown(items):
    """按房间类型分栏汇总。items: [{roomType, won, v2, literal, regret, hpScalePercent}]（regret 只计正部分前的原值）。
    返回 {普通 / 精英 / 首领 / 非首领: {roots, won, v2Total, literalTotal, regret, regretRoots}}；
    首领栏另有 regretRestored = Σ 遗憾 × 100 / hpScalePercent（还原成原始生命量纲的辅助数字，
    缺折算比例的根计入 restoredMissing）。"""
    out = {}
    groups = [(t, {k}) for k, t in ROOM_TITLES] + [("非首领", {"Monster", "Elite"})]
    for title, kinds in groups:
        sub = [x for x in items if x["roomType"] in kinds]
        pos = [x for x in sub if x["regret"] > 0]
        d = {"roots": len(sub), "won": sum(bool(x["won"]) for x in sub),
             "v2Total": round(sum(x["v2"] for x in sub), 2),
             "literalTotal": round(sum(x["literal"] or 0 for x in sub), 2),
             "regret": round(sum(x["regret"] for x in pos), 2), "regretRoots": len(pos)}
        if title == "首领":
            d["regretRestored"] = round(sum(x["regret"] * 100 / x["hpScalePercent"] for x in pos
                                            if x.get("hpScalePercent")), 2)
            d["restoredMissing"] = sum(not x.get("hpScalePercent") for x in pos)
        out[title] = d
    other = [x for x in items if x["roomType"] not in {"Monster", "Elite", "Boss"}]
    if other:
        out["未知房间"] = {"roots": len(other)}
    return out


def print_room_breakdown(rows_by_label):
    """rows_by_label: {轨 / 配置名: room_breakdown(...) 的结果}。"""
    print("  按房间类型（v2 合计 / 字面版合计（辅助，不参与排序） / 遗憾 / 有遗憾根 / 胜；"
          "首领栏的「还原」= Σ 遗憾 ÷ 生命折算比例，辅助数字）")
    for title in ("普通", "精英", "首领", "非首领"):
        first = next(iter(rows_by_label.values()))
        print(f"   [{title} {first[title]['roots']} 根]")
        for lb, bd in rows_by_label.items():
            d = bd[title]
            extra = (f"  还原 {d['regretRestored']}" + (f"（缺比例 {d['restoredMissing']} 根）" if d["restoredMissing"] else "")
                     if title == "首领" else "")
            print(f"     {lb:<16} v2 {d['v2Total']:>9}  字面 {d['literalTotal']:>9}  遗憾 {d['regret']:>8} / "
                  f"{d['regretRoots']:>3}  胜 {d['won']:>3}{extra}")


def sidecar_policy(scen_path):
    """根文件旁的 <名字>.policy.json（tools/batch_bench.py prepare-host 从宿主请求写的
    isNonFinalAct3Boss 等），存在时 evaluate 也要带上，v2 才与批跑一致。"""
    p = scen_path[:-5] + ".policy.json"
    return p if os.path.exists(p) else None


def cli_evaluate(sts2, scen_path, actions, tmp_dir):
    """sts2 evaluate 在进程内回放 actions，返回它的完整 JSON（终局字段 + metricV2）。"""
    fd, path = tempfile.mkstemp(prefix="eval-", suffix=".json", dir=tmp_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(actions, f)
        cmd = [sts2, "evaluate", scen_path, "--actions", path]
        pol = sidecar_policy(scen_path)
        if pol:
            cmd += ["--policy", pol]
        p = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        os.unlink(path)
    if p.returncode != 0:
        raise RuntimeError(f"sts2 evaluate {scen_path} 失败: {p.stderr.strip()}")
    return json.loads(p.stdout)


def cli_v2(sts2, scen_path, actions, tmp_dir):
    """用 sts2 evaluate 在进程内回放 actions，取 v2 字段（旧格式结果 / 旧参照表补算用）。"""
    return v2_fields(cli_evaluate(sts2, scen_path, actions, tmp_dir)["metricV2"])


def ensure_v2(sts2, entry, scen_path, tmp_dir):
    """参照表条目没有 v2 字段时现算补上（就地修改）。"""
    if "adjustedFinalHpV2" not in entry:
        entry.update(cli_v2(sts2, scen_path, entry["actions"], tmp_dir))
    return entry


def rank_key(r):
    """越小越好。r 需要 won / 所选口径的折算值 / finalHp / nodesExpanded / beam。"""
    return (
        0 if r["won"] else 1,
        -value(r),
        -r["finalHp"],
        r["nodesExpanded"],
        r.get("beam", 0),
    )


# ---------------------------------------------------------------- 回放


def convert_actions(planned):
    out = []
    for a in planned:
        k = a["kind"]
        if k == "TurnSetup":
            for c in a.get("choices") or []:
                out.append({"kind": "ResumeChoice", "selectedIndices": c})
        elif k == "UsePotion":
            out.append(
                {
                    "kind": "UsePotion",
                    "potionSlot": a["potionSlot"],
                    "targetHandle": a.get("targetHandle"),
                    "choices": a.get("choices"),
                }
            )
        elif k == "PlayCard":
            out.append(
                {
                    "kind": "PlayCard",
                    "cardHandle": a["cardHandle"],
                    "targetHandle": a.get("targetHandle"),
                    "choices": a.get("choices"),
                }
            )
        elif k == "EndTurn":
            out.append({"kind": "EndTurn", "choices": a.get("choices")})
        else:
            raise ValueError(f"不认识的动作种类: {k}")
    return out


def ensure_root(sts2, scenario_path, roots_dir):
    """sts2 new 建根，缓存在 roots_dir；返回根状态（dict）。"""
    os.makedirs(roots_dir, exist_ok=True)
    name = os.path.splitext(os.path.basename(scenario_path))[0]
    out = os.path.join(roots_dir, name + ".json")
    if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(scenario_path):
        p = subprocess.run([sts2, "new", scenario_path, "-o", out], capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(f"sts2 new {scenario_path} 失败: {p.stderr.strip()}")
    with open(out, encoding="utf-8") as f:
        return json.load(f)


def run_step(sts2, state, actions, tmp_dir):
    fd, req = tempfile.mkstemp(prefix="step-", suffix=".json", dir=tmp_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"state": state, "actions": actions}, f)
        p = subprocess.run([sts2, "step", req], capture_output=True, text=True)
    finally:
        os.unlink(req)
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"outcome": "Error", "error": (p.stderr or p.stdout).strip()[:500]}


def filled_slots(player):
    return sum(1 for s in player.get("potionSlots") or [] if s)


def replay(sts2, root, planned, tmp_dir, claimed=None):
    """回放一条动作序列。claimed 为 bench 记录（含 won / hpLost），给出时逐项核对。

    返回 dict：ok（能走通且恰好在最后一个动作结束战斗或停在非终局）、outcome、won、
    finalHp（回放终态 currentHp）、maxHp、hpLostReplay（终态 cumulativeHpLost − 根）、
    potionsUsed、potionSlotsConsumed、issues（不一致列表）。
    """
    issues = []
    potions = sum(1 for a in planned if a["kind"] == "UsePotion")
    explicit = potions
    try:
        acts = convert_actions(planned)
    except ValueError as e:
        return {"ok": False, "outcome": "ConvertError", "won": None, "finalHp": None,
                "potionsUsed": potions, "issues": [str(e)]}
    resp = run_step(sts2, root, acts, tmp_dir)
    outcome = resp.get("outcome")
    res = {"ok": False, "outcome": outcome, "won": resp.get("won"), "finalHp": None,
           "maxHp": None, "hpLostReplay": None, "potionsUsed": potions,
           "potionSlotsConsumed": None, "issues": issues}
    if outcome in ("Error", "Unsupported") or not resp.get("state"):
        issues.append(f"回放失败: {resp.get('errorCode')} {resp.get('error')}")
        return res
    p = resp["state"]["player"]
    rp = root["player"]
    res["finalHp"] = p["currentHp"]
    res["maxHp"] = p["maxHp"]
    res["hpLostReplay"] = p["cumulativeHpLost"] - rp["cumulativeHpLost"]
    res["potionSlotsConsumed"] = filled_slots(rp) - filled_slots(p)
    res["usePotionActions"] = explicit
    res["potionsUsed"] = potions = max(explicit, res["potionSlotsConsumed"])
    if outcome == "NeedsChoice":
        issues.append("回放停在待决选择上（动作序列里的 choices 不够用）")
    if outcome == "CombatEnded" and planned:
        pre = run_step(sts2, root, convert_actions(planned[:-1]), tmp_dir)
        if pre.get("outcome") == "CombatEnded":
            issues.append("战斗在最后一个动作之前就结束了，后面的动作被忽略")
        elif pre.get("outcome") in ("Error", "Unsupported"):
            issues.append(f"去掉最后一个动作的回放失败: {pre.get('error')}")
    replay_won = outcome == "CombatEnded" and bool(resp.get("won"))
    if claimed is not None:
        if bool(claimed["won"]) != replay_won:
            issues.append(f"胜负不一致: 搜索 {'胜' if claimed['won'] else '负'}，回放 "
                          f"{outcome}{'/胜' if replay_won else ''}")
        if claimed["won"] and res["hpLostReplay"] != claimed["hpLost"]:
            issues.append(f"hpLost 不一致: 搜索 {claimed['hpLost']}，回放累计掉血 {res['hpLostReplay']}")
    if res["potionSlotsConsumed"] != explicit:
        # 不算失败：战斗中生成药水、自动触发的药水（如瓶装妖精）都会让两者不同
        res["potionNote"] = f"UsePotion {explicit} 条，药水栏实际少了 {res['potionSlotsConsumed']} 瓶"
    res["ok"] = not issues
    res["won"] = replay_won
    return res


def has_final_fields(rec):
    return all(k in rec for k in ("finalHp", "potionsUsed", "potionsHeldAtStart", "adjustedFinalHp", "metricWon"))


def evaluate_inprocess(rec):
    """新格式 bench 记录 → 指标（不回放）。按本文件的 metric() 重算一遍，口径不一致直接报错。"""
    won = bool(rec["metricWon"])
    final_hp, adj = metric(won, rec["finalHp"], rec["potionsUsed"], rec["potionsHeldAtStart"])
    if (final_hp, adj) != (rec["finalHp"], rec["adjustedFinalHp"]):
        raise ValueError(f"{rec.get('name')}: 结果里的终局字段与 reference.py 的口径不一致："
                         f"记录 ({rec['finalHp']}, {rec['adjustedFinalHp']})，重算 ({final_hp}, {adj})")
    rp = rec.get("replay") or {}
    replay = {"ok": bool(rp.get("ok")), "issues": list(rp.get("issues") or []), "outcome": rp.get("outcome"),
              "usePotionActions": rp.get("usePotionActions"), "potionSlotsConsumed": rp.get("potionSlotsConsumed")}
    if rp.get("usePotionActions") != rp.get("potionSlotsConsumed"):
        replay["potionNote"] = (f"UsePotion {rp.get('usePotionActions')} 条，"
                                f"药水栏实际少了 {rp.get('potionSlotsConsumed')} 瓶")
    src = rec.get("finalHpSource")
    extra = v2_fields(rec["metricV2"]) if rec.get("metricV2") else {}
    if rec.get("metricV2"):
        extra["hpScalePercent"] = rec["metricV2"].get("hpScalePercent")
    return {
        **extra,
        "startPotions": rec["potionsHeldAtStart"],
        "won": won,
        "finalHp": final_hp,
        "potionsUsed": rec["potionsUsed"],
        "adjustedFinalHp": adj,
        "nodesExpanded": rec.get("nodesExpanded"),
        "termination": rec.get("termination"),
        "searchWon": rec.get("won"),
        "hpLost": rec.get("hpLost"),
        "finalHpSource": "inProcessReplay" if src == "replay" else src,
        "replay": replay,
    }


def evaluate_record(sts2, roots_cache, scen_path, rec, tmp_dir):
    """bench 的一根记录 → 回放 + 指标。"""
    root = roots_cache[scen_path]
    start_potions = filled_slots(root["player"])
    rp = replay(sts2, root, rec["actions"], tmp_dir, claimed=rec)
    if rp["finalHp"] is not None and rp["outcome"] not in ("Error", "Unsupported"):
        won = rp["won"]
        final_hp_src = rp["finalHp"]
        source = "replay"
    else:
        # 回放走不通：退回搜索统计。startHp − hpLost 是终局生命的下界（战斗中回血只会更高），
        # 打赢时至少 1；用药按 UsePotion 条数。都标成估计值。
        won = rec["won"]
        final_hp_src = max(rec["startHp"] - rec["hpLost"], 1)
        source = "lowerBoundFromHpLost"
    final_hp, adj = metric(won, final_hp_src, rp["potionsUsed"], start_potions)
    return {
        **cli_v2(sts2, scen_path, rec["actions"], tmp_dir),
        "startPotions": start_potions,
        "won": won,
        "finalHp": final_hp,
        "potionsUsed": rp["potionsUsed"],
        "adjustedFinalHp": adj,
        "nodesExpanded": rec["nodesExpanded"],
        "termination": rec["termination"],
        "searchWon": rec["won"],
        "hpLost": rec["hpLost"],
        "finalHpSource": source,
        "replay": {k: v for k, v in rp.items() if k not in ("won", "potionsUsed")},
    }


def load_roots_parallel(sts2, scen_paths, roots_dir, jobs):
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        futs = {p: ex.submit(ensure_root, sts2, p, roots_dir) for p in scen_paths}
        return {p: f.result() for p, f in futs.items()}


def evaluate_bench(sts2, bench, scen_dir, roots_dir, tmp_dir, jobs):
    """返回 {根名: 评估结果}。scen_dir 给出时按根名找场景，否则用 bench 记录的 path。"""
    recs = [r for r in bench["roots"] if not r.get("error")]
    out = {r["name"]: evaluate_inprocess(r) for r in recs if has_final_fields(r)}
    recs = [r for r in recs if not has_final_fields(r)]
    paths = {}
    for r in recs:
        paths[r["name"]] = os.path.join(scen_dir, r["name"] + ".json") if scen_dir else r["path"]
    roots = load_roots_parallel(sts2, sorted(set(paths.values())), roots_dir, jobs) if recs else {}
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        futs = {r["name"]: ex.submit(evaluate_record, sts2, roots, paths[r["name"]], r, tmp_dir) for r in recs}
        for n, f in futs.items():
            out[n] = f.result()
    errors = [r["name"] for r in bench["roots"] if r.get("error")]
    return out, errors


# ---------------------------------------------------------------- build


def run_bench(sts2, scen_dir, beam, nodes, dop, out_path):
    t0 = time.time()
    p = subprocess.run(
        [sts2, "bench", scen_dir, "--beam", str(beam), "--nodes", str(nodes), "--dop", str(dop), "-o", out_path],
        capture_output=True, text=True,
    )
    wall = time.time() - t0
    with open(out_path + ".txt", "w", encoding="utf-8") as f:
        f.write(p.stdout)
        f.write(p.stderr)
    if p.returncode != 0 and not os.path.exists(out_path):
        raise RuntimeError(f"bench --beam {beam} 失败: {p.stderr.strip()}")
    return wall


def cmd_build(a):
    work = a.work_dir
    os.makedirs(work, exist_ok=True)
    tmp_dir = os.path.join(work, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    roots_dir = os.path.join(work, "roots")
    beams = [int(x) for x in a.beams.split(",")]
    per_beam = {}
    beam_meta = {}
    for w in beams:
        path = os.path.join(work, f"bench-b{w}.json")
        wall = None
        reuse = False
        if a.reuse and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                b = json.load(f)
            s = b["search"]
            reuse = (s["beamWidth"], s["maxNodes"], s["timeBudgetMs"]) == (w, a.nodes, 0)
        if not reuse:
            print(f"bench 束宽 {w} ...", flush=True)
            wall = run_bench(a.sts2, a.scenarios, w, a.nodes, a.dop, path)
            with open(path, encoding="utf-8") as f:
                b = json.load(f)
        lim = [(r["name"], r["termination"]) for r in b["roots"]
               if not r.get("error") and r["termination"] not in ("None", "HpTarget")]
        beam_meta[w] = {
            "benchFile": os.path.relpath(path),
            "wallSeconds": round(wall, 2) if wall is not None else None,
            "elapsedMsTotal": b["summary"]["elapsedMsTotal"],
            "nodesTotal": b["summary"]["nodesTotal"],
            "limitTerminations": lim,
            "terminations": sorted({r["termination"] for r in b["roots"] if not r.get("error")}),
        }
        print(f"  回放验证束宽 {w} ...", flush=True)
        ev, errs = evaluate_bench(a.sts2, b, a.scenarios, roots_dir, tmp_dir, a.jobs)
        beam_meta[w]["errors"] = errs
        per_beam[w] = (b, ev)
        if wall is not None and wall > a.stop_after_seconds and w != beams[-1]:
            print(f"束宽 {w} 墙钟 {wall:.0f}s 超过 {a.stop_after_seconds}s，后面的束宽不再跑", flush=True)
            beams = beams[: beams.index(w) + 1]
            break

    names = sorted({n for _, (b, ev) in per_beam.items() for n in ev})
    roots_out = []
    for n in names:
        rows = []
        start = None
        for w in beams:
            b, ev = per_beam[w]
            if n not in ev:
                continue
            rec = next(r for r in b["roots"] if r["name"] == n)
            start = (rec["startHp"], rec["startMaxHp"])
            e = dict(ev[n])
            e["beam"] = w
            e["actions"] = rec["actions"]
            rows.append(e)
        best = min(rows, key=rank_key)
        roots_out.append({
            "name": n,
            "scenario": os.path.relpath(os.path.join(a.scenarios, n + ".json")),
            "startHp": start[0],
            "startMaxHp": start[1],
            "startPotions": rows[0]["startPotions"],
            "best": {
                "won": best["won"],
                "finalHp": best["finalHp"],
                "potionsUsed": best["potionsUsed"],
                "adjustedFinalHp": best["adjustedFinalHp"],
                "adjustedFinalHpV2": best.get("adjustedFinalHpV2"),
                "adjustedFinalHpV2Literal": best.get("adjustedFinalHpV2Literal"),
                "beam": best["beam"],
                "beamsAchievingBest": [r["beam"] for r in rows
                                       if rank_key(r)[:3] == rank_key(best)[:3]],
                "nodesExpanded": best["nodesExpanded"],
                "replayVerified": best["replay"]["ok"],
                "finalHpSource": best["finalHpSource"],
                "actions": best["actions"],
            },
            "perBeam": {
                str(r["beam"]): {
                    "won": r["won"],
                    "finalHp": r["finalHp"],
                    "potionsUsed": r["potionsUsed"],
                    "adjustedFinalHp": r["adjustedFinalHp"],
                    "adjustedFinalHpV2": r.get("adjustedFinalHpV2"),
                    "adjustedFinalHpV2Literal": r.get("adjustedFinalHpV2Literal"),
                    "nodesExpanded": r["nodesExpanded"],
                    "termination": r["termination"],
                    "hpLost": r["hpLost"],
                    "replayVerified": r["replay"]["ok"],
                    "finalHpSource": r["finalHpSource"],
                    **({"replayIssues": r["replay"]["issues"]} if r["replay"]["issues"] else {}),
                    **({"potionNote": r["replay"]["potionNote"]} if r["replay"].get("potionNote") else {}),
                }
                for r in rows
            },
            "replayVerifiedAllBeams": all(r["replay"]["ok"] for r in rows),
        })

    ref = {
        "formatVersion": 1,
        "generatedBy": "python3 -I tools/reference.py build",
        "generatedOn": datetime.date.today().isoformat(),
        "search": {"beams": beams, "maxNodes": a.nodes, "dop": a.dop, "timeBudgetMs": 0,
                   "command": "sts2 bench <scenarios> --beam W --nodes %d --dop %d" % (a.nodes, a.dop)},
        "scenarioDir": os.path.relpath(a.scenarios),
        "metric": {
            "version": METRIC_VERSION,
            "rankedBy": METRIC,
            "adjustedFinalHpV2": "sts2 结果 metricV2.adjustedCenti / 100（v2 默认口径，见 sts2 compare --help）",
            "adjustedFinalHpV2Literal": "sts2 结果 metricV2.literalCenti / 100（v2 字面口径）",
            "finalHp": "打赢时为 sts2 step 回放到战斗结束瞬间玩家的 currentHp；没打赢记 0",
            "potionsUsed": "max(UsePotion 条数, 开战与终局药水栏净减少数)；含自动触发（瓶装妖精）与战斗中生成又喝掉的药",
            "potionHpCost": POTION_HP_COST,
            "adjustedFinalHp": "打赢时 finalHp − potionHpCost × potionsUsed；没打赢为 −potionHpCost × startPotions（口径选择，见 docs/eval/reference-table-v1.md）",
            "finalHpSource": "inProcessReplay = sts2 bench 进程内回放实测；replay = sts2 step 外部回放实测；lowerBoundFromHpLost = 回放走不通，用 max(startHp − hpLost, 1) 作下界估计",
            "ranking": f"胜在前 → {METRIC_FIELDS[METRIC]} 高 → finalHp 高 → nodesExpanded 少 → 束宽小",
            "regret": f"参照的 {METRIC_FIELDS[METRIC]} − 本次的",
        },
        "beams": {str(w): beam_meta[w] for w in beams},
        "roots": roots_out,
    }
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(ref, f, ensure_ascii=False, indent=1)
        f.write("\n")
    nv = sum(len(r["perBeam"]) for r in roots_out)
    bad = sum(1 for r in roots_out for v in r["perBeam"].values() if not v["replayVerified"])
    print(f"参照表已写入 {a.output}：{len(roots_out)} 根 × {len(beams)} 档，回放 {nv} 条，未通过 {bad} 条")
    for w in beams:
        m = beam_meta[w]
        if m["limitTerminations"]:
            print(f"  束宽 {w} 有根以上限终止: {m['limitTerminations']}")


# ---------------------------------------------------------------- regret


SET_TITLES = (("debug", "调试集"), ("holdout", "保留集"), ("gatekeeper", "守门集"))


def regret_rows(a, ref, bench, tmp_dir):
    ev, errors = evaluate_bench(a.sts2, bench, a.scenarios, os.path.join(a.work_dir, "roots"), tmp_dir, a.jobs)
    refs = {r["name"]: r for r in ref["roots"]}
    rows = []
    missing = []
    for n, e in sorted(ev.items()):
        r = refs.get(n)
        if r is None:
            missing.append(n)
            continue
        b = r["best"]
        if METRIC != "v1":
            ensure_v2(a.sts2, b, r.get("scenario") or os.path.join(a.scenarios, n + ".json"), tmp_dir)
        rows.append({
            "name": n,
            "metric": METRIC,
            "regret": round(value(b) - value(e), 2),
            "won": e["won"], "refWon": b["won"],
            "adjustedFinalHp": value(e), "refAdjustedFinalHp": value(b),
            "finalHp": e["finalHp"], "potionsUsed": e["potionsUsed"],
            "refFinalHp": b["finalHp"], "refPotionsUsed": b["potionsUsed"], "refBeam": b.get("sourceLabel", b.get("beam")),
            # 把遗憾拆开看：血的差距（参照终局生命 − 本次，原始生命、不折算）与药的差距（本次多用的瓶数）
            "finalHpGap": b["finalHp"] - e["finalHp"],
            "extraPotions": e["potionsUsed"] - b["potionsUsed"],
            "nodesExpanded": e["nodesExpanded"],
            "beatsReference": rank_key({**e, "beam": 0})[:3] < rank_key({**b, "beam": 0})[:3],
            "replayVerified": e["replay"]["ok"],
            "replayIssues": e["replay"]["issues"],
            "finalHpSource": e["finalHpSource"],
            "roomType": scenario_room_type(r.get("scenario") or os.path.join(a.scenarios, n + ".json")),
            "hpScalePercent": e.get("hpScalePercent") or r.get("hpScalePercent"),
            "literal": e.get("adjustedFinalHpV2Literal"),
        })
    return rows, missing, errors


def regret_detail(a, ref, label, path, bench, rows, missing, errors):
    s = bench.get("search", {})
    if s.get("timeBudgetMs"):
        print(f"警告: 这次批跑设了时间预算 {s['timeBudgetMs']} ms，结果随机器负载变化")
    total = round(sum(r["regret"] for r in rows), 2)
    print(f"口径: {METRIC}（{METRIC_FIELDS[METRIC]}）")
    print(f"批跑 [{label}]: {path}  束宽 {s.get('beamWidth')}  节点上限 {s.get('maxNodes')}"
          + (f"  逐回合重解 {bench['refineTurns']}" if bench.get("refineTurns") is not None else ""))
    print(f"参照: {a.reference}（{ref['generatedOn']}，束宽 {ref['search']['beams']}）"
          + (f"  只看 {a.set}" if a.set else ""))
    print(f"根数 {len(rows)}  遗憾合计 {total}  平均 {total / len(rows):.2f}" if rows else "没有可比的根")
    won = sum(r["won"] for r in rows)
    rwon = sum(r["refWon"] for r in rows)
    print(f"胜 {won} / 参照胜 {rwon}；参照胜而本次负 {sum(r['refWon'] and not r['won'] for r in rows)} 根，"
          f"本次胜而参照负 {sum(r['won'] and not r['refWon'] for r in rows)} 根")
    print(f"零遗憾 {sum(r['regret'] == 0 for r in rows)} 根，节点合计 {sum(r['nodesExpanded'] for r in rows)}")
    pos = [r for r in rows if r["regret"] > 0]
    print(f"有遗憾的 {len(pos)} 根：原始终局生命差合计 {sum(r['finalHpGap'] for r in pos)}（参照 − 本次），"
          f"用药瓶数差合计 {sum(r['extraPotions'] for r in pos):+d}（本次 − 参照）；"
          f"全部根：生命差 {sum(r['finalHpGap'] for r in rows)}，用药差 {sum(r['extraPotions'] for r in rows):+d}")
    if a.no_detail:
        return total
    beat = [r for r in rows if r["beatsReference"]]
    if beat:
        print(f"\n!!! {len(beat)} 根超过了参照（参照该更新了）:")
        for r in beat:
            print(f"  {r['name']}: 本次 {'胜' if r['won'] else '负'} 终局 {r['finalHp']} 药 {r['potionsUsed']} "
                  f"折算 {r['adjustedFinalHp']}  参照 {'胜' if r['refWon'] else '负'} 终局 {r['refFinalHp']} "
                  f"药 {r['refPotionsUsed']} 折算 {r['refAdjustedFinalHp']}（束宽 {r['refBeam']}）")
    print(f"\n遗憾最大的 {a.top} 根（生命差 = 参照终局生命 − 本次；用药差 = 本次 − 参照）:")
    print(f"  {'遗憾':>6} {'生命差':>6} {'用药差':>6}  根")
    for r in sorted(rows, key=lambda r: (-r["regret"], r["name"]))[: a.top]:
        if r["regret"] <= 0:
            break
        print(f"  {r['regret']:>6} {r['finalHpGap']:>6} {r['extraPotions']:>+6}  {r['name']}: 本次 {'胜' if r['won'] else '负'} "
              f"终局 {r['finalHp']} 药 {r['potionsUsed']}  参照 {'胜' if r['refWon'] else '负'} 终局 {r['refFinalHp']} "
              f"药 {r['refPotionsUsed']}（来源 {r['refBeam']}）")
    bad = [r for r in rows if not r["replayVerified"]]
    if bad:
        print(f"\n回放未通过 {len(bad)} 根（终局生命来源见 finalHpSource）:")
        for r in bad:
            print(f"  {r['name']}: {'; '.join(r['replayIssues'])}（{r['finalHpSource']}）")
    if missing:
        print(f"\n参照表里没有的根 {len(missing)}: {', '.join(missing)}")
    if errors:
        print(f"\n批跑出错的根 {len(errors)}: {', '.join(errors)}")
    return total


def set_summary(rows, names):
    sub = [r for r in rows if r["name"] in names]
    return {"roots": len(sub), "won": sum(r["won"] for r in sub),
            "lostWhereRefWon": sum(r["refWon"] and not r["won"] for r in sub),
            "regret": round(sum(r["regret"] for r in sub), 2),
            "regretRoots": sum(r["regret"] > 0 for r in sub),
            "nodesTotal": sum(r["nodesExpanded"] or 0 for r in sub)}


def cmd_regret(a):
    """一份或多份结果（如「不重解」prod-r0 与「重解后」prod-r3 两条轨）相对参照的遗憾；
    最后按 全部 / 调试集 / 保留集 / 守门集 把各条轨并排汇总。"""
    with open(a.reference, encoding="utf-8") as f:
        ref = json.load(f)
    os.makedirs(a.work_dir, exist_ok=True)
    tmp_dir = os.path.join(a.work_dir, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    split = ref.get("split") or {}
    if a.split_file:
        split = split_from_file(a.split_file, [r["name"] for r in ref["roots"]])
    allowed = None
    if a.set:
        if a.set not in split:
            print(f"错误: 参照表 / 划分文件里没有 {a.set} 集", file=sys.stderr)
            return 2
        allowed = set(split[a.set])
    tracks = []
    for i, arg in enumerate(a.bench):
        label, path = split_label(arg)
        with open(path, encoding="utf-8") as f:
            bench = json.load(f)
        rows, missing, errors = regret_rows(a, ref, bench, tmp_dir)
        if allowed is not None:
            rows = [r for r in rows if r["name"] in allowed]
            missing = [n for n in missing if n in allowed]
            errors = [n for n in errors if n in allowed]
        if i:
            print("\n" + "=" * 60)
        total = regret_detail(a, ref, label, path, bench, rows, missing, errors)
        tracks.append({"label": label, "bench": path, "regretTotal": total,
                       "finalHpGapTotal": sum(r["finalHpGap"] for r in rows),
                       "extraPotionsTotal": sum(r["extraPotions"] for r in rows),
                       "roots": rows, "missing": missing, "errors": errors})
    sets = [("all", "全部", {r["name"] for r in ref["roots"]} if allowed is None else allowed)]
    sets += [(k, t, set(split[k]) & (allowed if allowed is not None else set(split[k])))
             for k, t in SET_TITLES if split.get(k)]
    summary = {}
    print(f"\n汇总（{METRIC} 遗憾 / 有遗憾根数 / 胜；每行一条轨）")
    print(f"{'轨':<14} " + " ".join(f"{t + f'({len(ns)})':<26}" for _, t, ns in sets if ns))
    for t in tracks:
        cells = []
        for k, _, ns in sets:
            if not ns:
                continue
            sm = set_summary(t["roots"], ns)
            summary.setdefault(t["label"], {})[k] = sm
            cells.append(f"{sm['regret']:>8} / {sm['regretRoots']:>3} / 胜 {sm['won']:<5}")
        print(f"{t['label']:<14} " + " ".join(f"{c:<26}" for c in cells))
    for k, t, ns in sets:
        if not ns:
            continue
        print(f"\n[{t} {len(ns)} 根]")
        bd = {}
        for tr in tracks:
            items = [{"roomType": r["roomType"], "won": r["won"], "v2": r["adjustedFinalHp"],
                      "literal": r["literal"], "regret": r["regret"], "hpScalePercent": r["hpScalePercent"]}
                     for r in tr["roots"] if r["name"] in ns]
            bd[tr["label"]] = room_breakdown(items)
            summary.setdefault(tr["label"], {})[k]["byRoomType"] = bd[tr["label"]]
        print_room_breakdown(bd)
    if len(tracks) == 2:
        a0, a1 = ({r["name"]: r for r in t["roots"]} for t in tracks)
        common_n = sorted(set(a0) & set(a1))
        better = [n for n in common_n if a1[n]["regret"] < a0[n]["regret"]]
        worse = [n for n in common_n if a1[n]["regret"] > a0[n]["regret"]]
        print(f"\n{tracks[1]['label']} 对 {tracks[0]['label']}（{len(common_n)} 根）：更好 {len(better)} 根"
              f"（合计 {round(sum(a0[n]['regret'] - a1[n]['regret'] for n in better), 2)}），"
              f"更差 {len(worse)} 根（合计 {round(sum(a1[n]['regret'] - a0[n]['regret'] for n in worse), 2)}）")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            out = {"reference": a.reference, "metric": METRIC, "set": a.set, "summary": summary, "tracks": tracks}
            if len(tracks) == 1:  # 与旧格式兼容的顶层字段
                out.update({"bench": tracks[0]["bench"], "regretTotal": tracks[0]["regretTotal"],
                            "finalHpGapTotal": tracks[0]["finalHpGapTotal"],
                            "extraPotionsTotal": tracks[0]["extraPotionsTotal"], "roots": tracks[0]["roots"],
                            "missing": tracks[0]["missing"], "errors": tracks[0]["errors"]})
            json.dump(out, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"\n逐根结果已写入 {a.json}")
    return 0


# ---------------------------------------------------------------- merge


def bench_config(path, bench):
    s = bench.get("search", {})
    cfg = {"benchFile": os.path.relpath(path), "beamWidth": s.get("beamWidth"), "maxNodes": s.get("maxNodes"),
           "timeBudgetMs": s.get("timeBudgetMs"), "dop": s.get("dop")}
    if bench.get("policy") is not None:
        cfg["policy"] = bench["policy"]
    for k in ("policyFile", "bossPolicyFile", "refineTurns", "batchConfig", "batchCorpus"):
        if bench.get(k) is not None:
            cfg[k] = bench[k]
    return cfg


def split_label(arg):
    """「名字=路径」或「路径」（名字取文件名去扩展名）。"""
    if "=" in arg and not os.path.exists(arg):
        name, path = arg.split("=", 1)
        return name, path
    return os.path.splitext(os.path.basename(arg))[0], arg


def git_commit():
    try:
        rev = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--",
                                "sts2-types", "sts2-kernel", "sts2-content", "sts2-search", "sts2-ffi"],
                               capture_output=True, text=True).stdout.strip()
        return rev + ("（内核包有未提交改动）" if dirty else "")
    except OSError:
        return None


def batch_of(name):
    """根名的对局批次（q001-q04-… → q001）。"""
    return name.split("-", 1)[0]


def origin_key(name):
    """根名的「原局」键：前两段、小写（q003-o008-defect-… → q003-o008）。社区语料与恢复语料
    同一原局的根前两段相同（恢复语料个别根名大写，如 Q008-O034），所以按这个键对齐两份语料。"""
    return "-".join(name.lower().split("-")[:2])


def load_split_overrides(path):
    """强制移入调试集的名单（如 corpus/split-overrides.json）：
    {"forceDebug": [{"key": "q003-o008", "reason": "…"}, …]}，key 按 origin_key 匹配。"""
    if not path:
        return []
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    out = []
    for e in d.get("forceDebug", []):
        if not e.get("key") or not e.get("reason"):
            raise ValueError(f"{path}: forceDebug 每条都要有 key 与 reason：{e}")
        out.append({"key": e["key"].lower(), "reason": e["reason"]})
    return out


def make_split(names, method, overrides=None, overrides_file=None):
    """调试集 / 保留集划分。batch：按对局批次排序后交替分（同一批次的根只落在一边；两份语料
    批次相同，所以同一原局在两份语料里落在同一边）。interleave：按根名排序后交替。
    overrides（load_split_overrides 的结果）：原局键命中的根无论按规则落在哪边，都移进调试集
    （被逐步追踪、拆开看过的根不能留在保留集）；名单是两份语料共用的，同一原局两边一致。"""
    names = sorted(names)
    if method == "batch":
        batches = sorted({batch_of(n) for n in names})
        debug_b = set(batches[0::2])
        debug = [n for n in names if batch_of(n) in debug_b]
        rule = "按对局批次（名字第一段）排序后交替：第 1、3、5…个批次进调试集，其余进保留集"
    else:
        debug = names[0::2]
        rule = "按根名排序后交替：第 1、3、5…根进调试集"
    forced = []
    if overrides:
        dset = set(debug)
        for o in overrides:
            hit = [n for n in names if origin_key(n) == o["key"]]
            moved = [n for n in hit if n not in dset]
            dset.update(hit)
            forced.append({"key": o["key"], "reason": o["reason"], "roots": hit, "movedFromHoldout": moved})
        debug = [n for n in names if n in dset]
        rule += "；再把强制名单（forcedDebug）里原局键命中的根移进调试集"
    hold = [n for n in names if n not in set(debug)]
    out = {"method": method, "rule": rule, "debug": debug, "holdout": hold}
    if overrides is not None:
        out["forcedDebug"] = forced
        if overrides_file:
            out["overridesFile"] = overrides_file
    return out


def split_from_file(path, names):
    """守门语料等用独立脚本写好的划分文件（tools/gatekeeper_split.py 的 split.json）：
    取其中 sets 下的 debug / holdout / gatekeeper 名单，只保留参照表里有的根。"""
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    have = set(names)
    out = {"method": "file", "rule": d.get("rule", ""), "splitFile": os.path.relpath(path)}
    for k, v in d["sets"].items():
        out[k] = sorted(n for n in v if n in have)
    missing = sorted(have - {n for v in d["sets"].values() for n in v})
    if missing:
        out["unassigned"] = missing
    return out


def apply_split(ref, a):
    names = [r["name"] for r in ref["roots"]]
    if getattr(a, "split_file", None):
        ref["split"] = split_from_file(a.split_file, names)
    elif a.split:
        ov = load_split_overrides(a.split_overrides)
        ref["split"] = make_split(names, a.split, ov if a.split_overrides else None,
                                  os.path.relpath(a.split_overrides) if a.split_overrides else None)


def cmd_resplit(a):
    """只重写参照表的 split（成绩、候选、来源一概不动）。"""
    with open(a.reference, encoding="utf-8") as f:
        ref = json.load(f)
    old = ref.get("split") or {}
    apply_split(ref, a)
    new = ref["split"]
    out = a.output or a.reference
    if os.path.abspath(out) == os.path.abspath(a.reference) and not a.in_place:
        print("错误: 要覆盖参照表本身请加 --in-place（或用 -o 写到别处）", file=sys.stderr)
        return 2
    with open(out, "w", encoding="utf-8") as f:
        json.dump(ref, f, ensure_ascii=False, indent=1)
        f.write("\n")
    for k in ("debug", "holdout", "gatekeeper"):
        if k in new or k in old:
            o, n = set(old.get(k, [])), set(new.get(k, []))
            print(f"{k}: {len(o)} → {len(n)} 根" + (f"；移入 {sorted(n - o)}" if n - o else "")
                  + (f"；移出 {sorted(o - n)}" if o - n else ""))
    print(f"已写入 {out}（只改了 split）")
    return 0


def cand_summary(c):
    return {k: c.get(k) for k in ("won", "finalHp", "potionsUsed", "adjustedFinalHp", "adjustedFinalHpV2",
                                  "adjustedFinalHpV2Literal", "nodesExpanded", "replayVerified")}


def teacher_candidates(a, tmp_dir):
    """C# 老师路线（corpus/restored/teacher-csharp.json）在当前内核上进程内回放、打分。
    只取已验证的路线：--teacher-actions actions 看 verified，hostActions 看 hostVerified。"""
    with open(a.teacher, encoding="utf-8") as f:
        t = json.load(f)
    flag = "verified" if a.teacher_actions == "actions" else "hostVerified"
    out, skipped = {}, []
    todo = []
    for r in t["roots"]:
        scen = os.path.join(a.scenarios, r["name"] + ".json")
        if not r.get(flag) or not r.get(a.teacher_actions) or not os.path.exists(scen):
            skipped.append(r["name"])
            continue
        todo.append((r["name"], scen, r[a.teacher_actions]))

    def one(item):
        n, scen, acts = item
        try:
            return n, evaluate_inprocess(cli_evaluate(a.sts2, scen, acts, tmp_dir)), acts, None
        except (RuntimeError, ValueError, KeyError) as e:
            return n, None, acts, str(e)

    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for n, e, acts, err in ex.map(one, todo):
            if err:
                skipped.append(f"{n}（{err[:80]}）")
            else:
                out[n] = (e, acts)
    return out, skipped, {"teacherFile": os.path.relpath(a.teacher), "actionsField": a.teacher_actions,
                          "verifiedFlag": flag}


def legacy_bench_record(name, best, ev):
    """旧参照表一根的最好路线 + 它在当前内核上的 sts2 evaluate 结果 → 一条 bench 记录（新格式终局字段，
    merge 走 evaluate_inprocess，不再回放）。回放不通过时记 error，merge 不采用、记在出错里。"""
    rec = {"name": name, "actions": best["actions"], "nodesExpanded": best.get("nodesExpanded"),
           "legacySourceLabel": best.get("sourceLabel")}
    if ev is None or not (ev.get("replay") or {}).get("ok"):
        rp = (ev or {}).get("replay") or {}
        rec["error"] = f"旧路线在当前内核上回放不通过（outcome {rp.get('outcome')}，issues {rp.get('issues')}）"
        return rec
    rec.update(ev)
    rec["name"] = name
    return rec


def cmd_legacy_bench(a):
    """把旧参照表（如 V2）每根的最好路线在当前内核上回放，写成 merge 能并入的 bench 格式结果。"""
    with open(a.reference, encoding="utf-8") as f:
        old = json.load(f)
    os.makedirs(a.work_dir, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="legacy-", dir=a.work_dir)

    def one(r):
        scen = os.path.join(a.scenarios, r["name"] + ".json")
        if not os.path.exists(scen):
            return None
        try:
            ev = cli_evaluate(a.sts2, scen, r["best"]["actions"], tmp_dir)
        except (RuntimeError, ValueError) as e:
            rec = legacy_bench_record(r["name"], r["best"], None)
            rec["error"] = f"旧路线在当前内核上回放失败：{str(e)[:160]}"
            return rec
        return legacy_bench_record(r["name"], r["best"], ev)

    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        recs = [x for x in ex.map(one, old["roots"]) if x is not None]
    recs.sort(key=lambda r: r["name"])
    out = {"formatVersion": 1, "search": {}, "legacyReference": a.label or os.path.relpath(a.reference),
           "legacyKernelCommit": old.get("kernelCommit"), "roots": recs}
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    bad = [r for r in recs if r.get("error")]
    print(f"已写 {a.output}：{len(recs)} 根，回放通过 {len(recs) - len(bad)}，不通过 {len(bad)}"
          + "".join(f"\n  {r['name']}: {r['error']}" for r in bad))
    return 0


def cmd_merge(a):
    if a.fresh:
        ref = {"formatVersion": 2, "roots": []}
    else:
        with open(a.reference, encoding="utf-8") as f:
            ref = json.load(f)
        if os.path.abspath(a.output) == os.path.abspath(a.reference) and not a.in_place:
            print("错误: -o 与 --reference 相同；确实要覆盖参照表请加 --in-place", file=sys.stderr)
            return 2
    os.makedirs(a.work_dir, exist_ok=True)
    tmp_dir = os.path.join(a.work_dir, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    refs = {r["name"]: r for r in ref["roots"]}
    log = []
    configs = {}

    def consider(label, cfg, n, e, actions, rec):
        """把一个候选并进第 n 根；返回 'added' / 'replaced' / 'unverified' / None。"""
        cand = {
            "won": e["won"], "finalHp": e["finalHp"], "potionsUsed": e["potionsUsed"],
            "adjustedFinalHp": e["adjustedFinalHp"],
            "adjustedFinalHpV2": e.get("adjustedFinalHpV2"),
            "adjustedFinalHpV2Literal": e.get("adjustedFinalHpV2Literal"),
            "beam": cfg.get("beamWidth"), "sourceLabel": label,
            "beamsAchievingBest": [cfg.get("beamWidth")], "nodesExpanded": e["nodesExpanded"],
            "replayVerified": e["replay"]["ok"], "finalHpSource": e["finalHpSource"],
            "actions": actions, "source": cfg,
        }
        r = refs.get(n)
        if r is None:
            start_hp = rec.get("startHp") if rec else None
            refs[n] = r = {"name": n, "scenario": os.path.relpath(os.path.join(a.scenarios, n + ".json")),
                           "startHp": start_hp, "startMaxHp": rec.get("startMaxHp") if rec else None,
                           "startPotions": e["startPotions"], "best": None, "candidates": {},
                           "replayVerifiedAllBeams": e["replay"]["ok"]}
        r.setdefault("candidates", {})[label] = cand_summary(cand)
        if r.get("roomType") is None:
            r["roomType"] = scenario_room_type(r.get("scenario") or os.path.join(a.scenarios, n + ".json"))
        if r.get("hpScalePercent") is None and e.get("hpScalePercent") is not None:
            r["hpScalePercent"] = e["hpScalePercent"]
        if r.get("startHp") is None and rec:
            r["startHp"], r["startMaxHp"] = rec.get("startHp"), rec.get("startMaxHp")
        old = r.get("best")
        if old is None:
            r["best"] = cand
            return "added", None
        if not e["replay"]["ok"] and not a.allow_unverified:
            return ("unverified" if rank_key({**cand, "beam": 0})[:3] < rank_key({**old, "beam": 0})[:3] else None), None
        if METRIC != "v1":
            ensure_v2(a.sts2, old, r.get("scenario") or os.path.join(a.scenarios, n + ".json"), tmp_dir)
        if rank_key({**cand, "beam": 0})[:3] < rank_key({**old, "beam": 0})[:3]:
            keys = ("won", "finalHp", "potionsUsed", "adjustedFinalHp", "adjustedFinalHpV2", "adjustedFinalHpV2Literal",
                    "sourceLabel")
            r["best"] = cand
            return "replaced", {"name": n, "metric": METRIC, "from": {k: old.get(k) for k in keys},
                                "to": {k: cand.get(k) for k in keys}}
        return None, None

    def report(path, label, replaced, added, skipped_unverified, errors):
        f = METRIC_FIELDS[METRIC]
        gain = round(sum((x["to"][f] or 0) - (x["from"][f] or 0) for x in replaced), 2)
        print(f"{label}（{path}）: 替换 {len(replaced)} 根（{METRIC} 合计 +{gain}），新增 {len(added)} 根"
              + (f"，出错 {len(errors)} 根" if errors else "")
              + (f"，回放未通过而未采用 {len(skipped_unverified)} 根: {', '.join(skipped_unverified)}" if skipped_unverified else ""),
              flush=True)

    for arg in a.bench:
        label, path = split_label(arg)
        with open(path, encoding="utf-8") as f:
            bench = json.load(f)
        cfg = bench_config(path, bench)
        cfg["label"] = label
        if cfg["timeBudgetMs"]:
            print(f"警告: {path} 设了时间预算 {cfg['timeBudgetMs']} ms，结果不可复现", flush=True)
        ev, errors = evaluate_bench(a.sts2, bench, a.scenarios, os.path.join(a.work_dir, "roots"), tmp_dir, a.jobs)
        recs = {r["name"]: r for r in bench["roots"] if not r.get("error")}
        replaced, added, skipped_unverified = [], [], []
        for n, e in sorted(ev.items()):
            what, x = consider(label, cfg, n, e, recs[n]["actions"], recs[n])
            if what == "added":
                added.append(n)
            elif what == "replaced":
                replaced.append(x)
            elif what == "unverified":
                skipped_unverified.append(n)
        report(path, label, replaced, added, skipped_unverified, errors)
        configs[label] = {**{k: v for k, v in cfg.items() if k != "policy"}, "summary": bench.get("summary"),
                          "errors": {r["name"]: r["error"] for r in bench["roots"] if r.get("error")}}
        log.append({"label": label, "benchFile": cfg["benchFile"], "replaced": replaced, "added": added,
                    "skippedUnverified": skipped_unverified, "errors": errors,
                    "mergedOn": datetime.date.today().isoformat()})
    if a.teacher:
        tc, skipped, tcfg = teacher_candidates(a, tmp_dir)
        cfg = {"label": "csharp-teacher", **tcfg, "beamWidth": None}
        replaced, added, unv = [], [], []
        for n, (e, acts) in sorted(tc.items()):
            what, x = consider("csharp-teacher", cfg, n, e, acts, None)
            if what == "added":
                added.append(n)
            elif what == "replaced":
                replaced.append(x)
            elif what == "unverified":
                unv.append(n)
        report(a.teacher, "csharp-teacher", replaced, added, unv, [])
        configs["csharp-teacher"] = {**cfg, "evaluated": len(tc), "skipped": skipped}
        log.append({"label": "csharp-teacher", "benchFile": tcfg["teacherFile"], "replaced": replaced,
                    "added": added, "skippedUnverified": unv, "skipped": skipped,
                    "mergedOn": datetime.date.today().isoformat()})
    ref["roots"] = [refs[n] for n in sorted(refs)]
    if a.fresh:
        ref.update({
            "generatedBy": "tools/reference.py merge --fresh",
            "generatedOn": datetime.date.today().isoformat(),
            "kernelCommit": git_commit(),
            "metric": {"version": METRIC_VERSION, "ordering": METRIC,
                       "note": "排序先胜负，再所选口径（v2 = metricV2.adjustedCenti/100），再原始终局生命；"
                               "adjustedFinalHpV2 / adjustedFinalHpV2Literal / adjustedFinalHp(v1) 都记"},
            "command": "python3 -I tools/reference.py " + " ".join(sys.argv[1:]),
            "scenarioDir": os.path.relpath(a.scenarios),
            "search": {"beams": "见 candidateConfigs"},
            "candidateConfigs": configs,
        })
        if a.notes:
            ref["notes"] = a.notes
    else:
        ref.setdefault("candidateConfigs", {}).update(configs)
    apply_split(ref, a)
    ref.setdefault("merges", []).extend(log)
    counts = {}
    for r in ref["roots"]:
        counts[r["best"].get("sourceLabel", "?")] = counts.get(r["best"].get("sourceLabel", "?"), 0) + 1
    ref["bestSourceCounts"] = dict(sorted(counts.items(), key=lambda kv: -kv[1]))
    with open(a.output, "w", encoding="utf-8") as f:
        json.dump(ref, f, ensure_ascii=False, indent=1)
        f.write("\n")
    total = round(sum(value(r["best"]) for r in ref["roots"]), 2)
    print(f"已写入 {a.output}：{len(ref['roots'])} 根，参照合计（{METRIC}）{total}；最好来源 {ref['bestSourceCounts']}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--sts2", default="target/queen-rel/release/sts2", help="sts2 二进制路径")
    common.add_argument("--scenarios", default="corpus/community/scenarios", help="场景目录")
    common.add_argument("--work-dir", default="target/reference", help="临时文件目录")
    common.add_argument("--jobs", type=int, default=4, help="回放并发数")
    common.add_argument("--metric", default="v2", choices=sorted(METRIC_FIELDS), help="排序与遗憾用的口径，默认 v2")

    b = sub.add_parser("build", parents=[common], help="批跑各束宽、回放验证、写参照表")
    b.add_argument("-o", "--output", default="corpus/community/reference.json")
    b.add_argument("--beams", default=",".join(map(str, DEFAULT_BEAMS)))
    b.add_argument("--nodes", type=int, default=DEFAULT_NODES)
    b.add_argument("--dop", type=int, default=DEFAULT_DOP)
    b.add_argument("--reuse", action="store_true", help="工作目录里已有参数相同的 bench 结果就不重跑")
    b.add_argument("--stop-after-seconds", type=float, default=300.0,
                   help="某档墙钟超过这个秒数就不再跑更大的束宽")

    r = sub.add_parser("regret", parents=[common], help="算一次 bench 结果相对参照表的遗憾值")
    r.add_argument("bench", nargs="+", help="sts2 bench 输出的结果 JSON，可给多份（名字=路径），"
                   "如 prod-r0=… prod-r3=… 两条轨并排汇总")
    r.add_argument("--reference", default="corpus/community/reference.json")
    r.add_argument("--top", type=int, default=10)
    r.add_argument("--set", choices=["debug", "holdout", "gatekeeper"],
                   help="只看某一集（按参照表的 split 或 --split-file）；保留集请配 --no-detail 只看合计")
    r.add_argument("--split-file", help="用划分文件代替参照表里的 split")
    r.add_argument("--no-detail", action="store_true", help="不列逐根明细（看保留集时用）")
    r.add_argument("--json", help="逐根结果另存为 JSON")

    m = sub.add_parser("merge", parents=[common], help="把若干份 bench 结果并进参照表，写到新文件")
    m.add_argument("bench", nargs="+", help="sts2 bench / policy-lab 输出的结果 JSON（新旧格式都行）")
    m.add_argument("--reference", default="corpus/community/reference.json")
    m.add_argument("-o", "--output", required=True, help="合并后的参照表写到哪里")
    m.add_argument("--in-place", action="store_true", help="允许 -o 与 --reference 相同")
    m.add_argument("--allow-unverified", action="store_true", help="回放未通过的结果也可以替换参照")
    m.add_argument("--fresh", action="store_true", help="不读 --reference，从空表开始，顶层写内核提交、口径、命令")
    m.add_argument("--teacher", help="C# 老师路线文件（teacher-csharp.json），回放打分后作为候选 csharp-teacher")
    m.add_argument("--teacher-actions", default="actions", choices=["actions", "hostActions"],
                   help="老师路线取哪个字段：根状态导入用 actions，宿主请求（prepare-host 的根）用 hostActions")
    m.add_argument("--notes", help="写进参照表顶层的说明")

    lg = sub.add_parser("legacy-bench", parents=[common],
                        help="旧参照表的最好路线在当前内核上回放，写成能 merge 并入的 bench 格式（如候选 v2-legacy）")
    lg.add_argument("--reference", required=True, help="旧参照表（如 git show 3b3b472:corpus/community/reference.json 的副本）")
    lg.add_argument("--label", help="记进输出的旧表来源说明（默认旧表路径）")
    lg.add_argument("-o", "--output", required=True)

    rs = sub.add_parser("resplit", parents=[common], help="只重写参照表的调试集 / 保留集划分，成绩部分不动")
    rs.add_argument("--reference", required=True)
    rs.add_argument("-o", "--output", help="默认写回 --reference（需 --in-place）")
    rs.add_argument("--in-place", action="store_true")
    for sp in (m, rs):
        sp.add_argument("--split", choices=["batch", "interleave"], help="写调试集 / 保留集划分")
        sp.add_argument("--split-overrides", help="强制移入调试集的名单（如 corpus/split-overrides.json，带原因）")
        sp.add_argument("--split-file", help="直接用划分文件（如 corpus/gatekeeper/split.json）的 sets")

    a = ap.parse_args()
    global METRIC
    METRIC = a.metric
    if a.cmd == "build":
        cmd_build(a)
    elif a.cmd == "resplit":
        sys.exit(cmd_resplit(a))
    elif a.cmd == "merge":
        sys.exit(cmd_merge(a))
    elif a.cmd == "legacy-bench":
        sys.exit(cmd_legacy_bench(a))
    else:
        sys.exit(cmd_regret(a))


if __name__ == "__main__":
    main()
