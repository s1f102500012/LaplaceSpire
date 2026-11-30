#!/usr/bin/env python3
"""社区对局包 → 原局恢复的辅助脚本（Python 3 标准库，建议 -I 运行）。

子命令:

    extract  <下载目录> <工程根目录> <目标目录>
        把 23 个批次包里的内层对局包按 sessionId 去重，逐个解到 <目标目录>/<批次>-<条目>/（各自新建，
        目标目录必须不存在）。同时写 <目标目录>/index.json：每场的来源、alsoIn、版本，以及包里记录的
        参考数字（旧求解器第 1 回合预测、「更优路线」预测及其比较起点回合）。
        zip 一律当不可信数据：成员名逐个校验、限制大小、只写文件不执行任何内容。

    compare  <录制的 replay-state.json> <恢复出的 replay-state.json> [恢复出的续用戳.txt]
        按字段名逐项比较两份 replay-state（第 1 回合可操作时），打印 JSON 报告。

    report   <restore 输出目录> <bundles 目录>
        对每场跑 compare（第 1 回合 + combat_start），给出一致性等级与纠正记录，打印 JSON。

    import-check <sts2> <restore 输出目录> <输出.json>
        对每个 root.json 跑一次不带动作的 `sts2 step`，记录 Rust 内核能否导入。

    manifest <report.json> <restore 输出目录> <bundles/index.json> <corpus/restored> [import-check.json]
        复制根状态与宿主请求到 corpus/restored/{roots,host-requests}/，写 manifest.json（含包里的参考数字）。

参考数字来自 v0.111.0 的游戏数值与 0.44–0.50 的旧求解器，比较起点也不一定是第 1 回合，只能当参考。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import zipfile
from collections import Counter, OrderedDict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import convert_community_bundles as C  # noqa: E402  (同目录脚本，复用读包与索引逻辑)

POTION_HP = 9
REF_NOTE = ("仅供参考：v0.111.0 游戏数值、CombatSolver 0.44–0.50 旧求解器在原局上的预测；"
            "「更优路线」的比较起点可能不是第 1 回合；不能当标准答案与当前求解器直接比较")


# ---------------------------------------------------------------- extract

def safe_extract(inner: zipfile.ZipFile, dest: str) -> int:
    os.makedirs(dest)  # 必须是新目录
    root = os.path.realpath(dest)
    n = 0
    for info in inner.infolist():
        name = info.filename
        if name.endswith("/"):
            continue
        if not C.member_is_sane(name) or ":" in name:
            raise C.Unsafe(f"不安全的成员名: {name!r}")
        out = os.path.realpath(os.path.join(root, name))
        if not out.startswith(root + os.sep):
            raise C.Unsafe(f"成员解到目录外: {name!r}")
        data = C.safe_read(inner, name)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "xb") as f:
            f.write(data)
        n += 1
    return n


def result_brief(r: dict) -> OrderedDict:
    keep = ("checkpointId", "eventCursor", "scope", "startTurnNumber", "battleHpLostSoFar",
            "projectedBattleHpLost", "combatEndedTurn", "deathTurn", "boundaryReason",
            "potionCount", "battlePotionsUsedSoFar")
    return OrderedDict((k, r.get(k)) for k in keep if k in r)


def comparison_turns(se: dict) -> dict:
    """static-evidence 里几种写法的「比较起点回合」。"""
    out = OrderedDict()
    if not isinstance(se, dict):
        return out
    for key in ("manualProjectionComparison", "comparison"):
        c = se.get(key)
        if isinstance(c, dict) and ("originalTurnNumber" in c or "currentTurnNumber" in c):
            out["originalTurnNumber"] = c.get("originalTurnNumber")
            out["currentTurnNumber"] = c.get("currentTurnNumber")
            out["from"] = key
            break
    sc = se.get("searchComparison")
    if isinstance(sc, dict):
        for side in ("before", "after"):
            if isinstance(sc.get(side), dict):
                out[f"searchComparison.{side}"] = OrderedDict(
                    (k, sc[side].get(k)) for k in ("startTurnNumber", "projectedBattleHpLost", "potionCount",
                                                   "battlePotionsUsedSoFar"))
    for key in ("originalResults", "improvedResults"):
        rs = se.get(key)
        if isinstance(rs, list) and rs and isinstance(rs[0], dict):
            out[key] = [result_brief(r) for r in rs[:2]]
    adj = se.get("adjustment")
    if isinstance(adj, dict):
        out["adjustment"] = OrderedDict((k, adj.get(k)) for k in (
            "previousProjectedBattlePotionCount", "currentProjectedBattlePotionCount", "additionalPotionCount",
            "potionAdjustedHpReduction"))
    return out


def build_reference(cp: dict, ranking_rows: list, theme_hl: dict | None, se_list: list) -> OrderedDict:
    results = [r for r in cp.get("searchResults", []) if isinstance(r, dict)]
    ref = OrderedDict()
    ref["note"] = REF_NOTE
    t1 = [r for r in results if r.get("startTurnNumber") == 1 and r.get("eventCursor") == 0]
    ref["oldSolverTurn1"] = result_brief(t1[0]) if t1 else None
    ref["ranking"] = [OrderedDict((k, r[k]) for k in ("rank", "version", "beforeProjectedHpLoss",
                                                      "afterProjectedHpLoss", "projectedReduction", "verification"))
                      for r in ranking_rows]
    ref["indexHpLoss"] = theme_hl
    # 「更优路线」：排名表的 after 值对应的那条搜索结果；排名表没有时取折算战损最小的一条。
    improved = None
    after = int(ranking_rows[0]["afterProjectedHpLoss"]) if ranking_rows else None
    before = int(ranking_rows[0]["beforeProjectedHpLoss"]) if ranking_rows else None
    if after is None and theme_hl:
        after, before = theme_hl.get("after"), theme_hl.get("before")
    if after is not None:
        cands = [r for r in results if r.get("projectedBattleHpLost") == after]
        improved = cands[-1] if cands else None
    if improved is None and results:
        improved = min(results, key=lambda r: (r.get("projectedBattleHpLost") or 0) + POTION_HP * (r.get("potionCount") or 0))
    ref["improved"] = result_brief(improved) if improved else None
    ref["improvedSource"] = ("searchResults 中与排名表/索引 after 值相同的一条" if after is not None and improved
                             and improved.get("projectedBattleHpLost") == after else "searchResults 折算最小的一条")
    ref["rankingBefore"] = before
    ref["rankingAfter"] = after
    ref["comparisonTurns"] = [comparison_turns(se) for se in se_list if isinstance(se, dict)]
    ref["searchResults"] = [result_brief(r) for r in results]
    return ref


def cmd_extract(dl: str, project_root: str, dest: str) -> int:
    if os.path.exists(dest):
        sys.exit(f"目标目录已存在: {dest}（每次解到新目录）")
    os.makedirs(dest)
    idx, report_meta, batch_issue, task_to_batch, theme_issue, theme_hploss = C.load_index(
        os.path.join(dl, "community-task-index.json"))
    ranking = C.load_ranking(os.path.join(dl, "optimization-ranking.csv"))

    # 各条目的 static-evidence（外层包，按条目名）
    evidence: dict[tuple[str, str], object] = {}
    for fn in sorted(os.listdir(dl)):
        bm = C.BATCH_ZIP.match(fn)
        if not bm:
            continue
        with zipfile.ZipFile(os.path.join(dl, fn)) as outer:
            for n in outer.namelist():
                parts = n.split("/")
                if len(parts) == 2 and parts[1] == "static-evidence.json" and C.ENTRY_NAME.match(parts[0]):
                    try:
                        evidence[(bm.group(1), parts[0])] = C.safe_json(outer, n)
                    except Exception:
                        pass

    sessions: "OrderedDict[str, dict]" = OrderedDict()
    problems = []
    archives = 0
    for batch, entry, rid, inner, problem in C.iter_reports(dl, task_to_batch):
        if inner is None:
            problems.append({"batch": batch, "entry": entry, "reportId": rid, "problem": problem})
            continue
        archives += 1
        occ = OrderedDict([("batch", batch), ("entry", entry), ("reportId", rid)])
        names = set(inner.namelist())
        sid = report_meta.get(rid, {}).get("sessionId")
        if not sid and C.SESSION_JSON in names:
            try:
                sid = C.safe_json(inner, C.SESSION_JSON).get("sessionId")
            except Exception:
                sid = None
        key = sid or f"report:{rid}"
        if key in sessions:
            sessions[key]["occurrences"].append(occ)
            continue
        sessions[key] = {"sessionId": sid, "occurrences": [occ], "inner": inner}

    entries = []
    for key, s in sessions.items():
        first = s["occurrences"][0]
        tag = f"{first['batch']}-{first['entry']}"
        if not re.match(r"^[A-Za-z0-9-]{1,40}$", tag):
            problems.append({"tag": tag, "problem": "标签格式不对"})
            continue
        rec = OrderedDict()
        rec["tag"] = tag
        rec["dir"] = tag
        rec["source"] = OrderedDict([("batch", first["batch"]), ("entry", first["entry"]),
                                     ("reportId", first["reportId"]), ("sessionId", s["sessionId"]),
                                     ("alsoIn", s["occurrences"][1:])])
        inner = s["inner"]
        try:
            rec["files"] = safe_extract(inner, os.path.join(dest, tag))
        except Exception as e:  # noqa: BLE001
            rec["extractError"] = str(e)
            entries.append(rec)
            continue
        meta = report_meta.get(first["reportId"], {})
        gv = sv = None
        try:
            gv = C.safe_json(inner, C.RELEASE_INFO).get("version")
        except Exception:
            pass
        try:
            rj = C.safe_json(inner, C.REPORT_JSON)
            sv = rj.get("modVersion")
            gv = gv or rj.get("gameVersion")
            comb = rj.get("combat") or {}
            rec["character"] = comb.get("characterId")
            rec["encounterId"] = comb.get("encounterId")
            rec["encounterType"] = comb.get("encounterType")
            rec["ascension"] = comb.get("ascension")
        except Exception:
            pass
        rec["gameVersion"] = gv or meta.get("gameVersion")
        rec["solverVersion"] = sv or meta.get("version")
        rec["character"] = rec.get("character") or meta.get("characterId")
        rec["encounterId"] = rec.get("encounterId") or meta.get("encounterId")
        try:
            cp = C.safe_json(inner, "replay/checkpoint.json")
        except Exception as e:  # noqa: BLE001
            rec["reference"] = None
            rec["referenceError"] = str(e)
            entries.append(rec)
            continue
        rids = list(dict.fromkeys(o["reportId"] for o in s["occurrences"]))
        rows = [ranking[r] for r in rids if r in ranking]
        theme_hl = next((theme_hploss[o["entry"]] for o in s["occurrences"] if o["entry"] in theme_hploss), None)
        se_list = [evidence.get((o["batch"], o["entry"])) for o in s["occurrences"]]
        rec["reference"] = build_reference(cp, rows, theme_hl, se_list)
        entries.append(rec)

    out = OrderedDict([("schemaVersion", 1), ("batchZips", sum(1 for f in os.listdir(dl) if C.BATCH_ZIP.match(f))),
                       ("reportArchives", archives), ("uniqueSessions", len(sessions)),
                       ("problems", problems), ("entries", entries)])
    with open(os.path.join(dest, "index.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"{archives} 份报告 → {len(sessions)} 场去重对局 → {dest}；问题 {len(problems)}")
    return 0


# ---------------------------------------------------------------- compare

# 不算战斗状态的键（时间、编号、诊断用的截断标记等）。
IGNORE_KEYS = {"capturedAt", "netId", "playerNetId", "petOwnerNetId", "settings", "effectivePolicy", "searchProfiles",
               "resultSummary", "route", "history", "historyScope", "restorableScope", "exactContinuationState"}
# 牌、模型等对象的字段里和状态无关的部分。
IGNORE_FIELD_SUFFIXES = ("._isActivating", "._vfxTint")


def norm_key(k: str) -> str:
    return k


def walk(a, b, path: str, out: list, only_a: list, only_b: list):
    if isinstance(a, dict) and isinstance(b, dict):
        if a.get("diagnosticOnly") or b.get("diagnosticOnly"):
            return
        for k in a:
            if k in IGNORE_KEYS or k.endswith(IGNORE_FIELD_SUFFIXES):
                continue
            if k not in b:
                only_a.append(f"{path}.{k}")
                continue
            walk(a[k], b[k], f"{path}.{k}", out, only_a, only_b)
        for k in b:
            if k not in a and k not in IGNORE_KEYS and not k.endswith(IGNORE_FIELD_SUFFIXES):
                only_b.append(f"{path}.{k}")
        return
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append((path, f"len {len(a)}", f"len {len(b)}"))
        for i, (x, y) in enumerate(zip(a, b)):
            walk(x, y, f"{path}[{i}]", out, only_a, only_b)
        return
    if a != b:
        out.append((path, a, b))


def card_label(c: dict) -> str:
    s = f"{c.get('id')}+{c.get('currentUpgradeLevel')}"
    if c.get("enchantment"):
        s += f"@{c['enchantment'].get('id')}{c['enchantment'].get('amount')}"
    return s


# 不代表战斗状态的差异：按路径（去下标）归类。归不进来的一律算「状态差异」。
NOISE_RULES = [
    # 模型表的排序号随版本变（v0.111.0 → v0.114.0 新增了模型），不参与结算。
    ("modelTableOrder", re.compile(r"\.<(Entry|Category)SortingId>k__BackingField$")),
    # 懒加载缓存、界面用的文案/图标路径：录制时被界面读过就有值，离线宿主没读过就是空。
    ("lazyCacheOrUi", re.compile(r"\.(CardModel\._pool|CardModel\._tags|CardModel\._titleLocString|PowerModel\._resolvedBigIconPath|"
                                 r"RelicModel\._resolvedBigIconPath|EnchantmentModel\._iconPath|PotionModel\._dynamicVars|RelicModel\._dynamicVars)$"
                                 r"|_extraHoverTips|LocString")),
    # 离线恢复不经过地图点，RunState.ActFloor 为 0（totalFloor 一致）。
    ("actFloor", re.compile(r"(^\.actFloor$|<ActFloor>k__BackingField$)")),
    # 战斗内部的「全部牌」登记表（含已离场、被引用的牌），挂在每个生物的 CombatState 引用下面，随生成/替换的牌变；不是牌堆。
    ("combatCardRegistry", re.compile(r"<CombatState>k__BackingField\._allCards")),
    # 版本差：怪物招式状态机的定义、牌的动态变量（改名/新增/类型）——两版游戏定义不同，不是恢复造成的。
    ("versionDefinition", re.compile(r"(_moveStateMachine\.<States>k__BackingField|CardModel\._dynamicVars|\.dynamicVars\.[A-Za-z]+\.runtimeType$)")),
    # 跑局里的房间编号计数器，不参与战斗结算。
    ("runBookkeeping", re.compile(r"<NextRoomId>k__BackingField$")),
    # 存档迁移：v0.111.0 的 custom 模式（无修饰）改成 standard 才能反序列化。
    ("saveMigration", re.compile(r"<GameMode>k__BackingField$")),
]


def noise_kind(path: str) -> str | None:
    p = re.sub(r"\[\d+\]", "[]", path)
    for kind, rx in NOISE_RULES:
        if rx.search(p):
            return kind
    return None


def classify(path: str) -> str:
    p = re.sub(r"\[\d+\]", "[]", path)
    if p.startswith(".players[].piles[]"):
        return "piles"
    if p.startswith(".players[].rng") or p.startswith(".runRng"):
        return "rng"
    if p.startswith(".players[].relics"):
        return "relics"
    if p.startswith(".players[].potions"):
        return "potions"
    if p.startswith(".players[].orbs"):
        return "orbs"
    if p.startswith(".players[]"):
        return "player"
    if p.startswith(".creatures[].powers"):
        return "powers"
    if p.startswith(".creatures[]"):
        return "creatures"
    if p.startswith(".combatRules"):
        return "combatRules"
    return "other"


# ---------------------------------------------------------------- 续用戳按字段比

CARD_LIST_FIELDS = {"H", "D", "X", "C"}
KW_ADDED = re.compile(r"\|keywordsAdded=[^/|]*\|keywordsRemoved=[^/|]*\|dupe=(True|False)")


def stamp_fields(s: str) -> "OrderedDict[str, str]":
    out = OrderedDict()
    for f in s.split(";"):
        k, _, v = f.partition("=")
        out[k] = v
    return out


def norm_card(c: str) -> str:
    """把 0.4x 与 1.0.6 的单牌写法规范到两版共有的部分（只去写法差异，不去数值）：
    - 第 4 段 1.0.6 多了「:本回合额外重放次数」；
    - 1.0.6 多了 |keywordsAdded=…|keywordsRemoved=…|dupe=… 与空的 /stars=-1:0[]；
    - 附魔段 0.4x 多一个布尔尾巴（GLAM:1:0:False）；
    - 第 7 段：0.4x 是「本回合会保留」（含保留关键词），1.0.6 只记单回合保留；牌带 Retain 关键词时这一段不比。"""
    c = KW_ADDED.sub("", c)
    c = re.sub(r"\|cost-state=[^/]*", "", c)  # 1.0.6 才写的本地费用修正摘要（结构化比较里另比 _localModifiers）
    c = re.sub(r"/stars=-?\d+:\d+\[[^\]]*\]", "", c)  # 星耗段两版写法不一致（结构化比较里另比 _temporaryStarCosts）
    seg = c.split("/")
    if len(seg) > 3:
        seg[3] = seg[3].split(":")[0]
    if len(seg) > 9:
        parts = seg[9].split(":")
        if len(parts) == 4 and parts[3] in ("True", "False"):
            seg[9] = ":".join(parts[:3])
    kw = next((x for x in seg if x.startswith("keywords=[")), "")
    if len(seg) > 6 and "Retain" in kw:
        seg[6] = "R"
    return "/".join(seg)


def norm_relic_counters(v: str) -> str:
    """1.0.6 把计数全为 0 的遗物也写进 relicCounters（如 BYRDPIP/0/0），0.4x 不写。"""
    items = [x for x in v.split(",") if x]
    keep = [x for x in items if not all(p == "0" for p in x.split("/")[1:])]
    return ",".join(sorted(keep))


CARD_SPLIT = re.compile(r",(?=[A-Z0-9_]+\+\d+/)")


def split_cards(v: str) -> list[str]:
    v = v[:-1] if v.endswith(",") else v
    return [x for x in CARD_SPLIT.split(v) if x]


def compare_stamps(expected: str, actual: str) -> OrderedDict:
    E, A = stamp_fields(expected), stamp_fields(actual)
    rep = OrderedDict()
    rep["onlyRecorded"] = [k for k in E if k not in A]
    rep["onlyRestored"] = [k for k in A if k not in E]
    same, diff = [], OrderedDict()
    for k in E:
        if k not in A:
            continue
        a, b = E[k], A[k]
        if k == "relicCounters":
            a, b = norm_relic_counters(a), norm_relic_counters(b)
        if k in CARD_LIST_FIELDS or (k.startswith(("H", "D")) and len(k) <= 2):
            ca = [norm_card(x) for x in split_cards(a)]
            cb = [norm_card(x) for x in split_cards(b)]
            a, b = ",".join(ca), ",".join(cb)
            if a != b:
                cards = []
                for i, (x, y) in enumerate(zip(ca, cb)):
                    if x != y:
                        xs, ys = x.split("/"), y.split("/")
                        cards.append(OrderedDict([("index", i), ("card", xs[0]),
                                                  ("segments", [[j, xs[j], ys[j]] for j in range(min(len(xs), len(ys))) if xs[j] != ys[j]])]))
                if len(ca) != len(cb):
                    cards.append({"count": [len(ca), len(cb)]})
                diff[k] = OrderedDict([("cards", cards)])
                continue
        if a == b:
            same.append(k)
        else:
            diff[k] = OrderedDict([("recorded", E[k][:300]), ("restored", A[k][:300])])
    rep["sameCount"] = len(same)
    rep["diff"] = diff
    return rep


def compare_states(rec: dict, live: dict) -> OrderedDict:
    out: list = []
    only_rec: list = []
    only_live: list = []
    walk(rec, live, "", out, only_rec, only_live)
    noise = Counter()
    real = []
    for p, a, b in out:
        k = noise_kind(p)
        if k:
            noise[k] += 1
        else:
            real.append((p, a, b))
    by_kind = Counter(classify(p) for p, _, _ in real)
    report = OrderedDict()
    report["stateDiffCount"] = len(real)
    report["stateDiffByKind"] = OrderedDict(sorted(by_kind.items()))
    report["stateDiffs"] = [OrderedDict([("path", p), ("recorded", a), ("restored", b)]) for p, a, b in real[:200]]
    report["noiseDiffs"] = OrderedDict(sorted(noise.items()))
    # 只在一侧有的字段：多为版本新增/改名，按去下标后的路径汇总。
    report["onlyRecorded"] = sorted(Counter(re.sub(r"\[\d+\]", "[]", p) for p in only_rec).items())
    report["onlyRestored"] = sorted(Counter(re.sub(r"\[\d+\]", "[]", p) for p in only_live).items())
    # 牌堆逐张顺序（牌名+升级+附魔）
    piles = OrderedDict()
    rp = {x["pile"]: x["cards"] for x in rec["players"][0]["piles"]}
    lp = {x["pile"]: x["cards"] for x in live["players"][0]["piles"]}
    for name in rp:
        a = [card_label(c) for c in rp[name]]
        b = [card_label(c) for c in lp.get(name, [])]
        piles[name] = OrderedDict([("orderEqual", a == b), ("multisetEqual", Counter(a) == Counter(b)),
                                   ("count", [len(a), len(b)])])
        if a != b:
            piles[name]["recorded"] = a
            piles[name]["restored"] = b
    report["piles"] = piles
    return report


def cmd_compare(rec_path: str, live_path: str, live_stamp: str | None = None) -> int:
    with open(rec_path, encoding="utf-8-sig") as f:
        rec = json.load(f)
    with open(live_path, encoding="utf-8-sig") as f:
        live = json.load(f)
    rep = compare_states(rec, live)
    if live_stamp:
        with open(live_stamp, encoding="utf-8") as f:
            rep["stamp"] = compare_stamps(rec["exactContinuationState"], f.read())
    json.dump(rep, sys.stdout, ensure_ascii=False, indent=1, default=str)
    print()
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 4 and argv[0] == "extract":
        return cmd_extract(argv[1], argv[2], argv[3])
    if len(argv) in (3, 4) and argv[0] == "compare":
        return cmd_compare(*argv[1:])
    if len(argv) == 3 and argv[0] == "report":
        return cmd_report(argv[1], argv[2])
    if len(argv) in (5, 6) and argv[0] == "manifest":
        return cmd_manifest(*argv[1:])
    if len(argv) == 4 and argv[0] == "import-check":
        return cmd_import_check(*argv[1:])
    print(__doc__)
    return 2


def load_json(path: str):
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def stage_summary(res: dict) -> OrderedDict:
    """第零/一/二级各做了什么（从 result.json 摘）。"""
    rep = res.get("report") or {}
    out = OrderedDict()
    s1 = (rep.get("stage1") or {}).get("piles", {}).get("Draw") or {}
    out["combatStartDraw"] = s1.get("afterUpgradeFix", s1).get("result") if s1 else None
    out["upgradeFix"] = s1.get("upgradeFix") or []
    s2 = res.get("stage2")
    moved = []
    if s2:
        if s2.get("across") == "moved":
            moved.append("跨堆挪牌")
        for pile in ("Hand", "Draw"):
            p = s2.get(pile) or {}
            if p.get("generatedReplaced") and not str(p["generatedReplaced"][0]).startswith("skip"):
                moved.append(f"{pile}换生成牌:{'; '.join(p['generatedReplaced'])}")
            if p.get("alreadyInOrder") is False:
                moved.append(f"{pile}重排")
    out["stage2"] = moved if s2 else None
    out["saveMigrations"] = rep.get("saveMigrations") or []
    return out


CARD_DEF_PATH = re.compile(r"^\.players\[\]\.piles\[\]\.cards\[\]\.(dynamicVars\.|energyCost\.(canonical|withModifiers)$|keywords|canonicalStarCost$|starCostWithModifiers$)")


def classify_level(res: dict, t1: dict | None) -> tuple[str, list[str]]:
    """一致性等级：
    exact        第 1 回合可操作时，结构化比较（去掉噪声类）与续用戳（规范写法后）都没有差异；
    versionOnly  只剩同一张牌（同 ID、同升级、同位置）的定义差异：动态变量数值/名字、费用、关键词——推断为 v0.111.0→v0.114.0 的牌改动；
    partial      还有别的差异（遗物、敌人、楼层、费用修正等），逐条列在 reasons；
    noTurn1Ref   恢复成功但包里没有第 1 回合可操作时的检查点（只能核对 combat_start）。"""
    if not res.get("restored"):
        return "failed", [res.get("error") or "恢复失败"]
    if t1 is None:
        return "noTurn1Ref", ["包里第一个可搜索检查点不在第 1 回合开局（玩家先手动出过牌）"]
    reasons = []
    card_def = []
    for d in t1["stateDiffs"]:
        p = re.sub(r"\[\d+\]", "[]", d["path"])
        if CARD_DEF_PATH.search(p):
            card_def.append(p)
        else:
            reasons.append(f"{p}: {str(d['recorded'])[:60]} -> {str(d['restored'])[:60]}")
    for k, v in t1["stamp"]["diff"].items():
        if "cards" in v and all("card" in c for c in v["cards"]):
            for c in v["cards"]:
                card_def.append(f"stamp.{k}:{c['card']}")
        else:
            reasons.append(f"stamp.{k}")
    if not all(x["orderEqual"] for x in t1["piles"].values()):
        reasons.insert(0, "牌堆逐张顺序不一致")
    if reasons:
        return "partial", reasons + sorted(set(card_def))
    if card_def:
        return "versionOnly", sorted(set(card_def))
    return "exact", []


def corrections(res: dict) -> list[str]:
    """偏离「v0.114.0 自然开战」的纠正（洗牌顺序与洗牌流本身是基本手段，不列）。"""
    out = []
    rep = res.get("report") or {}
    out += [f"存档迁移: {m}" for m in rep.get("saveMigrations") or []]
    s1 = rep.get("stage1") or {}
    d = (s1.get("piles") or {}).get("Draw") or {}
    out += [f"开战升级对齐: {u}" for u in d.get("upgradeFix") or []]
    rr = s1.get("runRng")
    if rr and rr != "无变化":
        # 洗牌流是基本手段；up_front/unknown_map_point/treasure_room_relics 上游恢复流程本来就按 combat_start 覆盖，不算新纠正。
        changed = [x for x in rr.split("; ") if not x.startswith(("shuffle ", "up_front ", "unknown_map_point ", "treasure_room_relics "))]
        if changed:
            out.append("开战随机数流对齐: " + "; ".join(changed))
    s2 = res.get("stage2")
    if s2:
        if s2.get("across") == "moved":
            out.append("第 1 回合跨堆挪牌")
        for pile in ("Hand", "Draw"):
            p = s2.get(pile) or {}
            g = p.get("generatedReplaced") or []
            if g and not str(g[0]).startswith("skip"):
                out.append(f"第 1 回合替换生成牌({pile}): " + "; ".join(g))
            if p.get("alreadyInOrder") is False:
                out.append(f"第 1 回合重排({pile})")
        rr2 = s2.get("runRng")
        if rr2 and rr2 != "无变化":
            out.append("第 1 回合随机数流对齐: " + rr2)
        if s2.get("costs"):
            out.append(f"第 1 回合费用修正按录制恢复 {s2['costs']} 张")
    return out


def cmd_report(restore_out: str, bundles_dir: str) -> int:
    rows = []
    for tag in sorted(os.listdir(restore_out)):
        rp = os.path.join(restore_out, tag, "result.json")
        if not os.path.isfile(rp):
            continue
        res = load_json(rp)
        row = OrderedDict([("tag", tag), ("restored", res.get("restored")), ("error", res.get("error"))])
        if res.get("restored"):
            row["stages"] = stage_summary(res)
            if res.get("recordedReplayState"):
                cmp = compare_states(load_json(os.path.join(bundles_dir, tag, res["recordedReplayState"])),
                                     load_json(os.path.join(restore_out, tag, "restored-replay-state.json")))
                rec = load_json(os.path.join(bundles_dir, tag, res["recordedReplayState"]))
                with open(os.path.join(restore_out, tag, "restored-stamp.txt"), encoding="utf-8") as f:
                    cmp["stamp"] = compare_stamps(rec["exactContinuationState"], f.read())
                row["turn1"] = cmp
                with open(os.path.join(restore_out, tag, "compare-turn1.json"), "w", encoding="utf-8") as f:
                    json.dump(cmp, f, ensure_ascii=False, indent=1, default=str)
            if res.get("recordedCombatStart"):
                cmp0 = compare_states(load_json(os.path.join(bundles_dir, tag, res["recordedCombatStart"])),
                                      load_json(os.path.join(restore_out, tag, "restored-combat-start.json")))
                row["combatStart"] = OrderedDict([("stateDiffCount", cmp0["stateDiffCount"]),
                                                  ("stateDiffByKind", cmp0["stateDiffByKind"]),
                                                  ("piles", {k: v["orderEqual"] for k, v in cmp0["piles"].items()}),
                                                  ("stateDiffs", cmp0["stateDiffs"][:20])])
        row["level"], row["levelReasons"] = classify_level(res, row.get("turn1"))
        row["corrections"] = corrections(res) if res.get("restored") else []
        rows.append(row)
    json.dump(rows, sys.stdout, ensure_ascii=False, indent=1, default=str)
    print()
    return 0


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "x").lower()).strip("-") or "x"


def count_potions(root: dict) -> int:
    return sum(1 for p in root.get("player", {}).get("potionSlots", []) if p)


def folded_ref(start_hp: int, start_potions: int, r: dict | None):
    """把包里一条预测换成折算终局生命的下界：打赢 = 开战生命 - 预测战损 - 9 × 用药数；预测阵亡记 -9 × 开战持有瓶数。
    预测战损是整场毛战损（含比较起点之前已掉的血，被治疗回来的不抵扣），所以实际终局生命 ≥ 这个值；
    同口径的比较请用 versus_report.py --manifest（当前求解器的 ProjectedBattleHpLost 与包里同一个字段）。"""
    if not r or r.get("projectedBattleHpLost") is None:
        return None
    if r.get("deathTurn") is not None:
        return -POTION_HP * start_potions
    return start_hp - int(r["projectedBattleHpLost"]) - POTION_HP * int(r.get("potionCount") or 0)


# 根状态里不该出现的玩家标识类字段（出现就报错，不导出）。
PRIVATE_KEYS = {"netId", "playerNetId", "steamId", "accountId", "userName", "playerName", "capturedAt", "createdAt",
                "startedAt", "endedAt", "settings", "logs", "path"}


def private_hits(o, path="") -> list[str]:
    hits = []
    if isinstance(o, dict):
        for k, v in o.items():
            if k in PRIVATE_KEYS:
                hits.append(f"{path}.{k}")
            hits += private_hits(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            hits += private_hits(v, f"{path}[{i}]")
    elif isinstance(o, str) and ("/Users/" in o or "\\Users\\" in o or "AppData" in o):
        hits.append(f"{path}=<本机路径>")
    return hits


def cmd_manifest(report_path: str, restore_out: str, index_path: str, corpus_dir: str, import_check: str | None = None) -> int:
    report = {r["tag"]: r for r in load_json(report_path)}
    index = load_json(index_path)
    imports = load_json(import_check) if import_check else {}
    roots_dir = os.path.join(corpus_dir, "roots")
    req_dir = os.path.join(corpus_dir, "host-requests")
    for d in (roots_dir, req_dir):
        os.makedirs(d, exist_ok=True)
        for f in os.listdir(d):
            if f.endswith(".json"):
                os.remove(os.path.join(d, f))
    entries = []
    funnel = Counter()
    for e in index["entries"]:
        tag = e["tag"]
        rep_row = report.get(tag, {})
        res_path = os.path.join(restore_out, tag, "result.json")
        res = load_json(res_path) if os.path.isfile(res_path) else {}
        name = f"{slug(tag)}-{slug(e.get('character'))}-{slug(e.get('encounterId'))}"
        rec = OrderedDict()
        rec["name"] = name
        rec["source"] = e["source"]
        rec["character"] = e.get("character")
        rec["encounterId"] = e.get("encounterId")
        rec["encounterType"] = e.get("encounterType")
        rec["roomType"] = res.get("roomType")
        rec["ascension"] = e.get("ascension")
        rec["recordedGameVersion"] = e.get("gameVersion")
        rec["recordedSolverVersion"] = e.get("solverVersion")
        rec["restored"] = bool(res.get("restored"))
        rec["level"] = rep_row.get("level", "failed")
        rec["levelReasons"] = rep_row.get("levelReasons", [res.get("error")] if res.get("error") else [])
        rec["corrections"] = rep_row.get("corrections", [])
        rec["turnAtRoot"] = res.get("turn")
        rec["phaseAtRoot"] = res.get("phase")
        rec["startHp"] = res.get("startHp")
        rec["startMaxHp"] = res.get("startMaxHp")
        rec["root"] = None
        rec["hostRequest"] = None
        rec["usable"] = False
        rec["unusableReason"] = None
        funnel["sessions"] += 1
        if rec["restored"]:
            funnel["restored"] += 1
            if rec["level"] == "exact":
                funnel["turn1Exact"] += 1
            if rec["level"] in ("exact", "versionOnly"):
                funnel["turn1ExactOrVersionOnly"] += 1
        root_src = os.path.join(restore_out, tag, "root.json")
        req_src = os.path.join(restore_out, tag, "host-request.json")
        start_potions = None
        if os.path.isfile(root_src):
            root = load_json(root_src)
            start_potions = count_potions(root)
            hits = private_hits(root)
            if hits:
                rec["unusableReason"] = "根状态里有疑似玩家标识字段，未导出: " + ", ".join(hits[:5])
            elif rec["phaseAtRoot"] != "Play":
                rec["unusableReason"] = f"根不在出牌阶段（{rec['phaseAtRoot']}），导出会丢待选项"
            else:
                shutil.copyfile(root_src, os.path.join(roots_dir, name + ".json"))
                rec["root"] = f"roots/{name}.json"
                funnel["rootExported"] += 1
                imp = imports.get(tag)
                rec["rustImport"] = imp
                if imp and imp.get("ok"):
                    rec["usable"] = True
                    funnel["rustImportOk"] += 1
                else:
                    rec["unusableReason"] = f"sts2 step 导入失败: {imp.get('error') if imp else '未检查'}"
        rec["startPotions"] = start_potions
        if os.path.isfile(req_src) and rec["root"]:
            req = load_json(req_src)
            if not private_hits(req):
                shutil.copyfile(req_src, os.path.join(req_dir, name + ".json"))
                rec["hostRequest"] = f"host-requests/{name}.json"
                funnel["hostRequestExported"] += 1
        elif res.get("hostRequestError"):
            rec["hostRequestError"] = res["hostRequestError"]
        ref = e.get("reference") or {}
        sh = rec["startHp"]
        refo = OrderedDict()
        refo["note"] = REF_NOTE
        refo["oldSolverTurn1"] = ref.get("oldSolverTurn1")
        refo["improved"] = ref.get("improved")
        refo["improvedFromTurn"] = (ref.get("improved") or {}).get("startTurnNumber")
        refo["improvedSource"] = ref.get("improvedSource")
        refo["rankingBefore"] = ref.get("rankingBefore")
        refo["rankingAfter"] = ref.get("rankingAfter")
        refo["ranking"] = ref.get("ranking")
        refo["comparisonTurns"] = ref.get("comparisonTurns")
        if sh is not None and start_potions is not None:
            # 预测战损是毛战损（被治疗回来的不抵扣；如 O009 预测 91 > 开战生命 79 仍是打赢），所以这是折算终局生命的下界。
            refo["foldedLowerBoundOldSolverTurn1"] = folded_ref(sh, start_potions, ref.get("oldSolverTurn1"))
            refo["foldedLowerBoundImproved"] = folded_ref(sh, start_potions, ref.get("improved"))
        rec["reference"] = refo
        entries.append(rec)
    out = OrderedDict([
        ("schemaVersion", 1),
        ("source", "CombatSolver 社区任务资料（发布页标签 community-tasks-2026-10-02），MIT"),
        ("kernelGameVersion", "v0.114.0"),
        ("notes", [
            "根状态在本机 v0.114.0 的真游戏逻辑上恢复（上游离线宿主 --replay-bundle 的恢复流程 + 牌序/洗牌流还原），第 1 回合可操作时抓取。",
            "录制版本 v0.111.0：同一张牌/同一个怪的数值可能已变，见 level=versionOnly 的 levelReasons。",
            "reference 里的数字来自 v0.111.0 与旧求解器 0.44–0.50，只能当参考，不是标准答案。",
        ]),
        ("funnel", OrderedDict(sorted(funnel.items()))),
        ("entries", entries),
    ])
    with open(os.path.join(corpus_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(json.dumps(out["funnel"], ensure_ascii=False))
    return 0


def cmd_import_check(sts2: str, restore_out: str, out_path: str) -> int:
    """对每个 root.json 跑一次不带动作的 sts2 step，看 Rust 内核能不能导入。"""
    import subprocess
    import tempfile
    res = OrderedDict()
    with tempfile.TemporaryDirectory() as td:
        for tag in sorted(os.listdir(restore_out)):
            root_path = os.path.join(restore_out, tag, "root.json")
            if not os.path.isfile(root_path):
                continue
            req = os.path.join(td, "req.json")
            with open(req, "w", encoding="utf-8") as f:
                json.dump({"state": load_json(root_path), "actions": []}, f)
            p = subprocess.run([sts2, "step", req], capture_output=True, text=True, timeout=120)
            try:
                resp = json.loads(p.stdout)
                ok = resp.get("outcome") == "Ok"
                res[tag] = {"ok": ok, "error": None if ok else f"{resp.get('errorCode')}: {resp.get('error')}"}
            except Exception:  # noqa: BLE001
                res[tag] = {"ok": False, "error": (p.stderr or p.stdout)[:300]}
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(f"{sum(1 for v in res.values() if v['ok'])}/{len(res)} 导入成功")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
