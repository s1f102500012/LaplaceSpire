#!/usr/bin/env python3
"""药水「留存价值」小模型（只用标准库）。

  extract  把 sts2 potion-marginal 的原始 JSONL（tools/potion_marginal.py run 的输出）整理成逐瓶一行的 CSV。
  validate 在恢复语料的宿主请求里改药水定价，逐场跑 sts2 solve-host（并发 1、墙钟上限）；vsummary 汇总原始数字。
  model    读 CSV，按房间类型取单场边际价值分布，倒推（动态规划）一瓶药留到后面若干场再用的期望价值，
           打印留存价值表与敏感性分析（Markdown）。

用法：
  python3 -I tools/potion_option_value.py extract --corpus community=<community.jsonl> --corpus restored=<restored.jsonl> \\
      --manifest corpus/community/manifest.json --manifest corpus/restored/manifest.json -o corpus/potion-option-value/rows.csv
  python3 -I tools/potion_option_value.py model corpus/potion-option-value/rows.csv [--grouping function|tier] [--noise 1.87]
  python3 -I tools/potion_option_value.py validate [--overrides '{"SwiftPotion": 5}'] [--credit 5] -o 结果.jsonl
  python3 -I tools/potion_option_value.py vsummary 基准.jsonl 结果.jsonl ...

模型（详见 docs/POTION-OPTION-VALUE-2026-11-30.md）：
  状态 = (第几幕, 本幕剩余普通战 n, 剩余精英战 e, 是否持有目标药 h, 其它药 m 瓶)，n = e = 0 时下一场是首领。
  下一场是精英的概率 e/(n+e)。每场每瓶药的「这一场用掉能省多少血」从该房间类型的经验分布里独立抽取
  （目标药按组乘一个系数；救命样本记 S 点血）；决策是这一场用哪几瓶（多瓶独立可加）。
  战后按房间类型的掉落概率得一瓶「普通药」，药水栏满则拿不到。首领战后：幕内假设 = 剩下的药作废；
  跨幕假设 = 带进下一幕，直到第 3 幕首领。
  价格（= 求解器这一场该给这瓶药定的机会成本）= 打完本场（含本场掉落）后「留着」与「用掉」的期望价值之差。
"""

import argparse
import csv
import json
import os
import random
import statistics
import sys
from functools import lru_cache

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import potion_marginal as pm  # noqa: E402  同目录：复用 JSONL 还原与「取最好」规则

# 功能分组（依据：反编译源码里各药水 OnUse 调用的命令，见文档 2.5）。没列到的归「其它」。
GROUPS = {
    "伤害减益": ["FirePotion", "ExplosiveAmpoule", "FoulPotion", "WeakPotion", "VulnerablePotion",
             "PoisonPotion", "PotionOfDoom", "BeetleJuice"],
    "格挡": ["BlockPotion", "DexterityPotion", "SpeedPotion", "HeartOfIron", "Fortifier"],
    "增益": ["StrengthPotion", "FlexPotion", "FyshOil", "MazalethsGift", "FocusPotion",
           "GigantificationPotion", "StarPotion", "BlessingOfTheForge", "Duplicator"],
    "过牌回能": ["EnergyPotion", "SwiftPotion", "CureAll", "RadiantTincture", "Clarity", "GlowwaterPotion",
             "BottledPotential", "GamblersBrew", "LiquidMemories", "DistilledChaos", "TouchOfInsanity",
             "StableSerum", "Ashwater"],
    "生成牌": ["AttackPotion", "SkillPotion", "PowerPotion", "ColorlessPotion", "EntropicBrew"],
    "回血": ["BloodPotion", "RegenPotion", "FruitJuice"],
}
GROUP_OF = {p: g for g, ps in GROUPS.items() for p in ps}
ROOMS = ("Monster", "Elite", "Boss")
ROOM_ZH = {"Monster": "普通", "Elite": "精英", "Boss": "首领"}

# ---------------------------------------------------------------- extract


def load_manifests(paths):
    meta = {}
    for p in paths:
        for e in json.load(open(p, encoding="utf-8"))["entries"]:
            name = e.get("name") or (os.path.basename(e["scenario"])[:-5] if e.get("scenario") else None)
            if not name:
                continue
            m = meta.setdefault(name, {})
            for k in ("character", "ascension", "actIndex"):
                if e.get(k) is not None and k not in m:
                    m[k] = e[k]
    return meta


def cmd_extract(a):
    meta = load_manifests(a.manifest)
    out_rows, add_pairs, beam_diffs = [], [], []
    for spec in a.corpus:
        label, _, path = spec.partition("=")
        res = pm.to_results(path)
        for root in res["roots"]:
            runs = root["runs"]
            if root.get("error") or any(r.get("error") and not r.get("replayOk") for r in runs):
                continue
            normal = [r for r in runs if r["variant"] == "normal"]
            if not normal:
                continue
            nb_solver = pm.best(normal, pm.by_solver)
            m = meta.get(root["name"], {})
            # 恢复语料的根没有幕序号（导入后为 0），幕取社区清单同名场景的；社区语料取根自己的。
            act = root["actIndex"] if label == "community" else m.get("actIndex", "")
            singles = []
            # 搜索噪声：同一变体两个束宽（社区 96 / 64）都赢时终局生命之差
            by_task = {}
            for r in runs:
                if r.get("won") is not None and not r.get("error"):
                    by_task.setdefault((r["variant"], r.get("slot")), {})[r["beam"]] = r
            for v in by_task.values():
                if len(v) >= 2:
                    a0, a1 = sorted(v)[-2:]
                    if v[a0]["won"] and v[a1]["won"]:
                        beam_diffs.append(abs(v[a0]["finalHp"] - v[a1]["finalHp"]))
            for p in root["potions"]:
                allowed = normal + [r for r in runs if r["variant"] == "force" and r.get("slot") == p["slot"]]
                dis = [r for r in runs if r["variant"] == "disable" and r.get("slot") == p["slot"]]
                ab, db = pm.best(allowed, pm.by_hp), pm.best(dis, pm.by_hp)
                if ab is None or db is None:
                    continue
                marginal = ab["finalHp"] - db["finalHp"] if ab["won"] and db["won"] else ""
                singles.append(marginal)
                out_rows.append({
                    "corpus": label, "root": root["name"], "room": root["roomType"], "act": act,
                    "ascension": m.get("ascension", ""), "character": m.get("character", ""),
                    "slot": p["slot"], "potion": p["id"], "tier": p["value"], "group": GROUP_OF.get(p["id"], "其它"),
                    "drank": int(p["slot"] in nb_solver["consumedSlots"]),
                    "usedInAllowed": int(p["slot"] in ab.get("consumedSlots", [])),
                    "marginal": marginal, "save": int(ab["won"] and not db["won"]),
                    "bothLost": int(not ab["won"] and not db["won"]), "anomaly": int(not ab["won"] and db["won"]),
                    "disabledFinalHp": db["finalHp"], "maxHp": root["maxHp"],
                    "allowedCfg": f"{ab['variant']}@{ab['beam']}", "disabledCfg": f"disable@{db['beam']}",
                })
            # 可加性检查：开战药水全部禁用的损失 vs 各瓶单独禁用的损失之和（只取都能比的根）
            alld = [r for r in runs if r["variant"] == "allDisabled"]
            nb_hp, adb = pm.best(normal + [r for r in runs if r["variant"] == "force"], pm.by_hp), pm.best(alld, pm.by_hp)
            if len(root["potions"]) > 1 and adb and nb_hp and nb_hp["won"] and adb["won"] and "" not in singles \
                    and len(singles) == len(root["potions"]):
                add_pairs.append((nb_hp["finalHp"] - adb["finalHp"], sum(singles)))
    os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
    with open(a.output, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0]))
        w.writeheader()
        w.writerows(out_rows)
    print(f"写出 {len(out_rows)} 行 → {a.output}")
    if add_pairs:
        joint, ssum = sum(x for x, _ in add_pairs), sum(y for _, y in add_pairs)
        print(f"可加性（多瓶的根 {len(add_pairs)} 个）：全部禁用损失合计 {joint}，单瓶损失之和合计 {ssum}，"
              f"比值 {joint / ssum:.2f}" if ssum else "")
    if beam_diffs:
        print(f"束宽间噪声（同一变体两个束宽都赢，{len(beam_diffs)} 对）：|差| 均值 {statistics.fmean(beam_diffs):.2f}，"
              f"中位数 {statistics.median(beam_diffs)}，非零 {sum(d > 0 for d in beam_diffs)} 对")
    return 0

# ---------------------------------------------------------------- model


def load_rows(path):
    rows = list(csv.DictReader(open(path, encoding="utf-8")))
    for r in rows:
        for k in ("tier", "drank", "usedInAllowed", "save", "bothLost", "anomaly", "disabledFinalHp", "maxHp"):
            r[k] = int(r[k])
        r["marginal"] = None if r["marginal"] == "" else int(r["marginal"])
        r["bossKind"] = ("final" if r["act"] == "2" else "act" if r["act"] in ("0", "1") else "?") \
            if r["room"] == "Boss" else ""
    return rows


def sample_value(r, treatment, concave):
    """一行 → (省下的血, 是否救命)。救命单列；两边都输、或「允许反而输」记 0。"""
    if r["save"]:
        return 0.0, 1
    x = r["marginal"]
    if x is None:
        return 0.0, 0
    if treatment == "clip":            # 截零：负值记 0，最好路线没用这瓶的（纯搜索噪声）记 0
        x = max(0, x) if r["usedInAllowed"] else 0
    elif treatment == "shrink":        # 去噪：在截零基础上再减去噪声幅度（没用这瓶时 |边际| 的均值）
        x = max(0.0, x - NOISE[0]) if r["usedInAllowed"] else 0  # 噪声幅度用 --noise（束宽间 |差| 均值）
    if concave and x:
        # 凹效用 u(h) = 2·sqrt(0.6·M·h)：在 60% 最大生命处斜率为 1，越低越值钱
        h, m = r["disabledFinalHp"], r["maxHp"]
        x = 2 * (0.6 * m) ** 0.5 * ((h + x) ** 0.5 - h ** 0.5)
    return float(x), 0


NOISE = [0.0]
TIER_KEY = {9: "9 档", 14: "14 档", 18: "18 档", 17: "回血（特殊）"}


def key_of(r, grouping):
    if grouping == "tier":
        return "回血（特殊）" if r["potion"] == "BloodPotion" else TIER_KEY.get(r["tier"], f"{r['tier']} 档")
    return r["group"]


class Model:
    def __init__(self, rows, grouping="function", treatment="keep", save_hp=30.0, concave=False,
                 cap=2, plan=((6, 2), (5, 2), (4, 2)), drop=None, w_actboss=1.0, w_final=0.0,
                 cross_act=True, draws=600, seed=1, scale=1.0, n0=10.0):
        self.cap, self.plan, self.cross = cap, plan, cross_act
        self.drop = drop or {"Monster": 0.5, "Elite": 0.625, "Boss": 0.5}
        self.save_hp, self.scale = save_hp, scale
        self.w = {"Monster": 1.0, "Elite": 1.0, "actBoss": w_actboss, "finalBoss": w_final}
        self.samples = {room: [sample_value(r, treatment, concave) for r in rows if r["room"] == room] for room in ROOMS}
        mu = {room: statistics.fmean(x for x, _ in s) for room, s in self.samples.items()}
        allmean = statistics.fmean(x for s in self.samples.values() for x, _ in s)
        # 组系数 k_g = (Σx + n0·m̄) / (Σ 同房间的总体均值 + n0·m̄)：按房间构成对齐后与总体的比值，向 1 收缩
        self.k = {}
        for g in sorted({key_of(r, grouping) for r in rows}):
            gr = [r for r in rows if key_of(r, grouping) == g]
            sx = sum(sample_value(r, treatment, concave)[0] for r in gr)
            se = sum(mu[r["room"]] for r in gr)
            self.k[g] = (sx + n0 * allmean) / (se + n0 * allmean)
        rng = random.Random(seed)
        self.idx = {room: [[rng.randrange(len(self.samples[room])) for _ in range(cap + 1)] for _ in range(draws)]
                    for room in ROOMS}
        self.group = None

    def val(self, room, i, k):
        x, s = self.samples[room][i]
        return (k * x * self.scale) + s * self.save_hp

    def weight(self, room, act):
        if room != "Boss":
            return self.w[room]
        return self.w["finalBoss"] if act == len(self.plan) - 1 else self.w["actBoss"]

    def set_group(self, g):
        self.group = g
        self.V.cache_clear()

    def after(self, act, n, e, room, h, m):
        """打完 act 幕的一场 room 之后（尚未掉落）的状态值，含掉落。"""
        if room == "Boss":
            if not self.cross or act + 1 >= len(self.plan):
                return 0.0
            nxt = lambda hh, mm: self.V(act + 1, *self.plan[act + 1], hh, mm)
        else:
            nn, ee = (n - 1, e) if room == "Monster" else (n, e - 1)
            nxt = lambda hh, mm: self.V(act, nn, ee, hh, mm)
        p = self.drop[room] if (room != "Boss" or self.cross) else 0.0
        if h + m < self.cap and p > 0:
            return p * nxt(h, m + 1) + (1 - p) * nxt(h, m)
        return nxt(h, m)

    def fight(self, act, n, e, room, h, m):
        k, w = self.k[self.group], self.weight(room, act)
        cont = {(hh, mm): self.after(act, n, e, room, hh, mm) for hh in range(h + 1) for mm in range(m + 1)}
        tot = 0.0
        for d in self.idx[room]:
            xg = self.val(room, d[0], k) * w if h else 0.0
            xs = sorted((self.val(room, j, 1.0) * w for j in d[1:1 + m]), reverse=True)
            best = -1e18
            for t in range(h + 1):
                acc = t * xg
                for u in range(m + 1):
                    if u:
                        acc += xs[u - 1]
                    v = acc + cont[(h - t, m - u)]
                    if v > best:
                        best = v
            tot += best
        return tot / len(self.idx[room])

    @lru_cache(maxsize=None)
    def V(self, act, n, e, h, m):
        if n + e == 0:
            return self.fight(act, n, e, "Boss", h, m)
        pe = e / (n + e)
        v = 0.0
        if n:
            v += (1 - pe) * self.fight(act, n, e, "Monster", h, m)
        if e:
            v += pe * self.fight(act, n, e, "Elite", h, m)
        return v

    def price(self, act, n, e, room, full):
        """本场（act 幕、房间 room、本场之后还剩 n 普通 e 精英）给目标药的机会成本：留着 − 用掉（都含本场掉落）。"""
        m = self.cap - 1 if full else 0
        if room == "Boss":
            n0, e0 = 0, 0
        else:
            n0, e0 = (n + 1, e) if room == "Monster" else (n, e + 1)
        return self.after(act, n0, e0, room, 1, m) - self.after(act, n0, e0, room, 0, m)


def fmt(x):
    return "—" if x is None else f"{x:.1f}"


def data_tables(rows, grouping):
    print("## 数据：样本量与单场边际价值（全部样本；救命不进均值）\n")
    keys = sorted({key_of(r, grouping) for r in rows})
    print("| 分组 | " + " | ".join(f"{ROOM_ZH[r]} n / 用上 / 救命 / 均值(保留负) / 均值(截零)" for r in ROOMS) + " |")
    print("|---|" + "---|" * len(ROOMS))
    for g in keys + ["合计"]:
        cells = []
        for room in ROOMS:
            sub = [r for r in rows if r["room"] == room and (g == "合计" or key_of(r, grouping) == g)]
            meas = [r for r in sub if r["marginal"] is not None]
            keep = statistics.fmean(r["marginal"] for r in meas) if meas else None
            clip = statistics.fmean(sample_value(r, "clip", False)[0] for r in meas) if meas else None
            cells.append(f"{len(sub)} / {sum(r['usedInAllowed'] for r in sub)} / {sum(r['save'] for r in sub)} / "
                         f"{fmt(keep)} / {fmt(clip)}")
        print(f"| {g} | " + " | ".join(cells) + " |")
    print()


def run_model(a):
    rows = load_rows(a.rows)
    unused = [abs(r["marginal"]) for r in rows if r["marginal"] is not None and not r["usedInAllowed"]]
    NOISE[0] = a.noise if a.noise is not None else statistics.fmean(unused)
    print(f"最好路线没用这瓶时 |边际价值| 的均值（{len(unused)} 个）：{statistics.fmean(unused):.2f}；"
          f"去噪处理减去的噪声幅度：{NOISE[0]:.2f}\n")
    data_tables(rows, a.grouping)
    base = dict(grouping=a.grouping, treatment="keep", save_hp=30.0, cap=2, draws=a.draws)

    def table(title, **kw):
        cfg = dict(base, **kw)
        mdl = Model(rows, **cfg)
        print(f"### {title}\n")
        print("组系数 k：" + "，".join(f"{g} {k:.2f}" for g, k in mdl.k.items()) + "\n")
        states = [("第 1 幕，本场普通，之后 6 普 2 精", 0, 6, 2, "Monster"),
                  ("第 1 幕，本场普通，之后 3 普 1 精", 0, 3, 1, "Monster"),
                  ("第 1 幕，本场普通，之后 1 普 0 精", 0, 1, 0, "Monster"),
                  ("第 1 幕，本场普通，之后直接首领", 0, 0, 0, "Monster"),
                  ("第 1 幕首领当场", 0, 0, 0, "Boss"),
                  ("第 2 幕首领当场", 1, 0, 0, "Boss"),
                  ("第 3 幕，本场普通，之后 3 普 1 精", 2, 3, 1, "Monster")]
        print("| 分组 | " + " | ".join(s[0] for s in states) + " |")
        print("|---|" + "---|" * len(states))
        out = {}
        for g in mdl.k:
            mdl.set_group(g)
            cells = []
            for name, act, n, e, room in states:
                pe, pf = mdl.price(act, n, e, room, False), mdl.price(act, n, e, room, True)
                out[(g, name)] = (pe, pf)
                cells.append(f"{pe:.1f} / {pf:.1f}")
            print(f"| {g} | " + " | ".join(cells) + " |")
        print("\n（每格：空栏 / 满栏；单位：普通战原始生命）\n")
        return out

    print("## 留存价值（= 本场该给这瓶药的机会成本）\n")
    res = {"base": table("基准：保留负值、救命 S=30、线性、栏位 2、跨幕、幕末首领生命权重 1、终局首领 0", )}
    if a.quick:
        return 0
    res["inact"] = table("幕内假设（首领后剩药作废）", cross_act=False)
    res["clip"] = table("截零（负值与没用上的记 0）", treatment="clip")
    res["shrink"] = table("去噪（截零后再减噪声幅度）", treatment="shrink")
    for s in (0.0, 60.0, 100.0):
        res[f"S{s:g}"] = table(f"救命 S={s:g}", save_hp=s)
    res["concave"] = table("凹效用 u=2·sqrt(0.6·M·h)", concave=True)
    res["cap3"] = table("栏位 3（进阶 < 4）", cap=3)
    res["solverboss"] = table("首领生命按求解器权重（幕末 0.35、终局 0.2）", w_actboss=0.35, w_final=0.2)
    res["half"] = table("单场价值 ×0.5（语料偏难的折扣）", scale=0.5)
    res["elite0"] = table("每幕 0 精英（6/5/4 普通）", plan=((6, 0), (5, 0), (4, 0)))
    res["drop40"] = table("掉落概率 0.4 / 0.525", drop={"Monster": 0.4, "Elite": 0.525, "Boss": 0.4})
    if a.json:
        json.dump({k: {f"{g}|{s}": v for (g, s), v in t.items()} for k, t in res.items()},
                  open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return 0


# ---------------------------------------------------------------- validate（小规模验证）
# sts2 bench 的策略文件按「键必须已存在」合并，空的 potionHpThresholdOverrides 映射里加不进键，
# 所以验证改用模组在游戏里走的入口 sts2 solve-host：在恢复语料的宿主请求（模组默认设置映射出的生产策略）
# 里直接改 policy.potionHpThresholdOverrides / predictPotionReward 与请求级 potionRewardReplacementHpCredit。

TIER14 = ["DistilledChaos", "Clarity", "RadiantTincture", "CureAll", "LiquidMemories", "BottledPotential",
          "TouchOfInsanity"]
TIER18 = ["GlowwaterPotion", "SwiftPotion", "GamblersBrew", "Duplicator", "OrobicAcid", "PotOfGhouls"]  # 龙涎香另算，不覆盖
EXCLUDE = {"q010-o041-ironclad-hunter-killer-normal"}  # 单个动作内长连锁、不受节点上限约束（见 METRIC-REFINE 文档）


def snake(pid):
    import re
    return re.sub(r"(?<!^)(?=[A-Z])", "_", pid).upper()


def cmd_validate(a):
    """逐个宿主请求子进程跑 sts2 solve-host（并发 1、墙钟上限），结果逐条追加到 JSONL，可续跑。"""
    import subprocess
    import tempfile
    over = json.loads(a.overrides) if a.overrides else {}
    tmp = tempfile.mkdtemp(prefix="pov-")
    done = set()
    if os.path.exists(a.output):
        done = {json.loads(line)["name"] for line in open(a.output, encoding="utf-8") if line.strip()}
    files = sorted(f for f in os.listdir(a.requests) if f.endswith(".json") and f[:-5] not in EXCLUDE)
    for i, f in enumerate(files):
        name = f[:-5]
        if name in done:
            continue
        gb = pm.free_gb()
        if gb is not None and gb < 3:
            print(f"空闲 + 非活跃内存 {gb:.1f} GB < 3 GB，停下（可续跑）")
            return 1
        req = json.load(open(os.path.join(a.requests, f), encoding="utf-8"))
        req["policy"]["potionHpThresholdOverrides"] = {snake(k): v for k, v in over.items()}
        if a.credit is not None:
            req["policy"]["predictPotionReward"] = True
            req["potionRewardReplacementHpCredit"] = a.credit
        req["maxDegreeOfParallelism"] = min(req.get("maxDegreeOfParallelism", 4), 4)
        rq, rs = os.path.join(tmp, "req.json"), os.path.join(tmp, "resp.json")
        json.dump(req, open(rq, "w", encoding="utf-8"))
        rec = {"name": name, "overrides": over, "credit": a.credit,
               "start": [p for p in req["liveState"]["player"]["potionSlots"] if p]}
        try:
            subprocess.run([a.sts2, "solve-host", rq, "-o", rs], capture_output=True, timeout=a.timeout, check=True)
            resp = json.load(open(rs, encoding="utf-8"))
            res = resp.get("result") or {}
            t = res.get("terminal") or {}
            rec.update(outcome=resp["outcome"], won=bool(t.get("allEnemiesDead") and not t.get("playerDead")),
                       hp=t.get("playerHp"), uses=[u["id"] for u in res.get("potionUses", [])],
                       nodes=res.get("expandedNodes"))
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as ex:
            rec["error"] = type(ex).__name__
        with open(a.output, "a", encoding="utf-8") as fo:
            fo.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"[{i + 1}/{len(files)}] {name} {rec.get('error') or ('胜' if rec['won'] else '负')} 终局 {rec.get('hp')}",
              flush=True)
    return 0


def tier_of_id(mid):
    mid = mid.split(".")[-1]
    t18, t14 = {snake(x) for x in TIER18}, {snake(x) for x in TIER14}
    return "18" if mid in t18 else "14" if mid in t14 else "回血" if mid in ("BLOOD_POTION", "AMBERGRIS") else "9"


def cmd_vsummary(a):
    print("| 结果 | 根 | 胜 | 负 | 出错 | 终局生命合计（胜的根） | 用掉的开战药 9 / 14 / 18 / 回血 | 生成药 |")
    print("|---|---|---|---|---|---|---|---|")
    per = {}
    for path in a.results:
        recs = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
        won = lost = err = hp = gen = 0
        used = {"9": 0, "14": 0, "18": 0, "回血": 0}
        for rec in recs:
            if rec.get("error") or rec.get("outcome") != "Succeeded":
                err += 1
                continue
            won += rec["won"]
            lost += not rec["won"]
            hp += rec["hp"] if rec["won"] else 0
            start = [p.split(".")[-1] for p in rec["start"]]
            for u in rec["uses"]:
                u = u.split(".")[-1]
                if u in start:
                    start.remove(u)
                    used[tier_of_id(u)] += 1
                else:
                    gen += 1
            per.setdefault(rec["name"], {})[path] = (rec["won"], rec["hp"], len(rec["uses"]))
        print(f"| {os.path.basename(path)} | {len(recs)} | {won} | {lost} | {err} | {hp} | "
              f"{used['9']} / {used['14']} / {used['18']} / {used['回血']} | {gen} |")
    b = a.results[0]
    for path in a.results[1:]:
        diffs = [(n, v[b], v[path]) for n, v in per.items() if b in v and path in v and v[b] != v[path]]
        print(f"\n{os.path.basename(path)} 相对 {os.path.basename(b)}：结果不同的根 {len(diffs)} 个（胜负 终局生命 用药数）")
        for n, x, y in sorted(diffs):
            print(f"  {n}: {'胜' if x[0] else '负'} {x[1]} {x[2]} → {'胜' if y[0] else '负'} {y[1]} {y[2]}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract")
    e.add_argument("--corpus", action="append", required=True, help="标签=JSONL 路径，可多次")
    e.add_argument("--manifest", action="append", default=[], help="语料 manifest.json，可多次")
    e.add_argument("-o", "--output", required=True)
    m = sub.add_parser("model")
    m.add_argument("rows")
    m.add_argument("--grouping", choices=["function", "tier"], default="function")
    m.add_argument("--draws", type=int, default=1500)
    m.add_argument("--quick", action="store_true", help="只算基准表")
    m.add_argument("--noise", type=float, help="去噪处理减去的点数（extract 打印的束宽间 |差| 均值）")
    m.add_argument("--json")
    v = sub.add_parser("validate", help="改药水定价后用 solve-host 跑一遍恢复语料（并发 1）")
    v.add_argument("--sts2", default="target/release/sts2")
    v.add_argument("--requests", default="corpus/restored/host-requests")
    v.add_argument("--overrides", help="逐种定价 JSON，键用 Rust 枚举名，如 '{\"SwiftPotion\": 5}'")
    v.add_argument("--credit", type=int, help="打开掉落预测并把满栏抵扣设成这个数")
    v.add_argument("--timeout", type=int, default=120)
    v.add_argument("-o", "--output", required=True)
    s = sub.add_parser("vsummary", help="汇总 validate 的结果（原始数字，第一份为基准）")
    s.add_argument("results", nargs="+")
    a = ap.parse_args()
    return {"extract": cmd_extract, "model": run_model, "validate": cmd_validate, "vsummary": cmd_vsummary}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
