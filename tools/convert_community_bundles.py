#!/usr/bin/env python3
"""把 CombatSolver 社区任务资料（路线优化批次包 Q*.zip）转成 sts2 场景语料。

用法（Python 3 标准库，建议 -I 运行）:

    python3 -I tools/convert_community_bundles.py <下载目录> <工程根目录> <输出目录> \
        [--sts2 <sts2 二进制>] [--work <临时目录>]

- <下载目录>：放 Q*.zip、community-task-index.json、optimization-ranking.csv 的目录。
- <工程根目录>：本工程根目录，用来读 sts2-types/src/generated_ids.rs 建 ID 映射。
- <输出目录>：通常是 corpus/community。写入
    scenarios/*.json    能建局的场景（不给 --sts2 时为全部转换成功的场景）
    unbuildable/*.json  转换成功但 `sts2 new` 建不出来的场景
    manifest.json       每场对局的来源、失真清单、跳过原因
- --sts2：给出时对每个场景跑 `sts2 new`，记录建局错误，并把内核根状态与录制的开战快照对比
  （玩家/敌人能力、敌人下一招、星数、卡牌费用与关键词），差异写进失真清单。
- --work：`sts2 new` 导出的根状态放哪里，默认 <工程根目录>/target/community/roots。

zip 一律当不可信数据：不解压到磁盘，只按固定成员名在内存里读，限制单个成员大小，
条目名、报告编号只接受字母数字/十六进制，不拿成员名拼输出路径，不执行任何内容。

转换得到的是「同阵容的新局面」：快照里没有随机数流状态，内核按场景种子重新洗牌、
重新选敌人首招，所以与原局不是逐位复现，包里记录的战损数字不能与本内核结果直接比较。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from collections import OrderedDict

MAX_MEMBER_BYTES = 64 * 1024 * 1024  # 单个成员解压后上限
COMBAT_START = "replay/current/replay-state/000000-combat_start.json"
RELEASE_INFO = "diagnostics/release_info.json"
REPORT_JSON = "report.json"
SESSION_JSON = "replay/current/session.json"
HEX32 = re.compile(r"^[0-9a-f]{32}$")
ENTRY_NAME = re.compile(r"^[A-Za-z0-9]{1,16}$")
BATCH_ZIP = re.compile(r"^(Q\d+)\.zip$")

# 卡牌/遗物字段里属于框架、不代表中途状态的前缀。
CARD_FRAMEWORK_PREFIXES = ("AbstractModel.", "CardModel.")
RELIC_FRAMEWORK_PREFIXES = ("AbstractModel.", "RelicModel.")
# 纯界面/动画用的私有字段，不算状态。
UI_FIELD_SUFFIXES = ("._isActivating", "._vfxTint")

RANKING_NOTE = "仅供参考：CombatSolver 在原游戏原局上的预测战损，不可与本内核结果直接比较"

# 私有字段换名：快照（游戏反射出的字段名）→ 内核读的字段名。只收录核对过内核实现的条目：
#   Pendulum / HappyFlower：内核按 (计数 + 1) % 3 在回合开始推进，快照值都在 0..2，含义相同（推断）
#   VenerableTeaSet：快照「下一场战斗加能量」= 内核 _isArmed（第 1 回合能量重置时兑现并清掉）
#   MadScience：快照 TinkerTime 类型/附加效果 = 内核 _type / <Rider>（快照 props 里的整数编码与内核一致）
FIELD_ALIASES = {
    "Pendulum._turnsSeen": "Pendulum._turnCounter",
    "HappyFlower._turnsSeen": "HappyFlower._turnCounter",
    "VenerableTeaSet._gainEnergyInNextCombat": "VenerableTeaSet._isArmed",
    "MadScience._tinkerTimeType": "MadScience._type",
    "MadScience._tinkerTimeRider": "MadScience.<Rider>k__BackingField",
}
# 内核会读、但快照里的值是本场开战效果或上一回合留下的瞬时值，转过去会和内核开战时自己做的事重复：
#   RedSkull._strengthApplied：快照已经在开战时按生命给了力量并置 true；预置 true 会让内核不再给力量
#   PaelsEye._wasOwnerPartOfLastPlayerTurn、*._attacksPlayedThisTurn：回合内计数，内核回合开始自己重置
TRANSIENT_FIELDS = {
    "RedSkull._strengthApplied",
    "PaelsEye._wasOwnerPartOfLastPlayerTurn",
    "Kusarigama._attacksPlayedThisTurn",
    "OrnamentalFan._attacksPlayedThisTurn",
}
KERNEL_SRC_DIRS = ("sts2-content/src", "sts2-kernel/src", "sts2-search/src")


# ---------------------------------------------------------------- ID 映射

def parse_generated_ids(path: str) -> dict[str, dict[str, str]]:
    """解析 generated_ids.rs：枚举名 -> {大写蛇形条目名: 变体名}。"""
    maps: dict[str, dict[str, str]] = {}
    current_enum = None
    in_model_entry = False
    enum_re = re.compile(r"^pub enum (\w+) \{")
    arm_re = re.compile(r'^\s*Self::(\w+) => "([^"]+)",\s*$')
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = enum_re.match(line)
            if m:
                current_enum = m.group(1)
                in_model_entry = False
                continue
            if "pub const fn model_entry(self)" in line:
                in_model_entry = True
                maps.setdefault(current_enum, {})
                continue
            if in_model_entry:
                a = arm_re.match(line)
                if a:
                    maps[current_enum][a.group(2)] = a.group(1)
                elif line.strip() == "}":
                    in_model_entry = False
    return maps


def load_kernel_field_keys(project_root: str) -> set[str]:
    """内核源码里出现过的私有字段名（形如 "Xxx._yyy" 或 "Xxx.<Yyy>k__BackingField" 的字符串字面量）。"""
    keys: set[str] = set()
    pat = re.compile(r'"([A-Z][A-Za-z0-9]*\.(?:_[A-Za-z0-9]+|<[A-Za-z0-9]+>k__BackingField))"')
    for d in KERNEL_SRC_DIRS:
        for dp, _, fs in os.walk(os.path.join(project_root, d)):
            for fn in fs:
                if fn.endswith(".rs"):
                    with open(os.path.join(dp, fn), encoding="utf-8") as f:
                        keys.update(pat.findall(f.read()))
    return keys


def plain_field_value(v):
    """快照字段值 → 场景 privateFields 的值；场景表达不了的返回 None。"""
    if isinstance(v, bool) or isinstance(v, str):
        return v
    if isinstance(v, int) and -2**31 <= v < 2**31:
        return v
    if isinstance(v, list) and all(isinstance(x, int) and not isinstance(x, bool) for x in v):
        return v
    return None


def map_private_fields(fields: dict, framework_prefixes, kernel_keys: set[str]):
    """返回 (转进场景的 {内核键: 值}, 有意不转的瞬时字段 {键: 值}, 内核不读的 {键: 值})。"""
    moved, transient, not_read = {}, {}, {}
    for k, v in private_fields(fields, framework_prefixes).items():
        target = FIELD_ALIASES.get(k, k)
        pv = plain_field_value(v)
        if k in TRANSIENT_FIELDS:
            transient[k] = v
        elif target in kernel_keys and pv is not None:
            moved[target] = pv
        else:
            not_read[k] = v if pv is not None else "（结构化值）"
    return moved, transient, not_read


# ---------------------------------------------------------------- 安全读 zip

class Unsafe(Exception):
    pass


def safe_read(zf: zipfile.ZipFile, name: str) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > MAX_MEMBER_BYTES:
        raise Unsafe(f"成员 {name} 解压后 {info.file_size} 字节，超过上限")
    with zf.open(info) as fh:
        data = fh.read(MAX_MEMBER_BYTES + 1)
    if len(data) > MAX_MEMBER_BYTES:
        raise Unsafe(f"成员 {name} 实际大小超过上限")
    return data


def safe_json(zf: zipfile.ZipFile, name: str):
    return json.loads(safe_read(zf, name).decode("utf-8-sig"))


def member_is_sane(name: str) -> bool:
    if name.startswith("/") or "\\" in name or "\x00" in name:
        return False
    return ".." not in name.split("/")


# ---------------------------------------------------------------- 索引与排名表

def load_index(path: str):
    with open(path, encoding="utf-8-sig") as f:
        idx = json.load(f)
    report_meta = {r["reportId"]: r for r in idx.get("reports", []) if "reportId" in r}
    batch_issue: dict[str, int] = {}
    task_to_batch: dict[str, str] = {}
    for b in idx.get("batches", []) + idx.get("historicalBatches", []):
        if b.get("issueNumber") is not None:
            batch_issue[b["batchId"]] = b["issueNumber"]
        for t in b.get("taskIds", []) + b.get("themeIds", []):
            task_to_batch.setdefault(t, b["batchId"])
    theme_issue: dict[str, int] = {}
    theme_hploss: dict[str, dict] = {}
    for coll in ("tasks", "themes", "historicalThemes", "historicalTasks"):
        for t in idx.get(coll, []) or []:
            if not isinstance(t, dict):
                continue
            tid = t.get("themeId") or t.get("taskId")
            if tid and t.get("issueNumber") is not None:
                theme_issue.setdefault(tid, t["issueNumber"])
            if tid and isinstance(t.get("hpLoss"), dict):
                theme_hploss.setdefault(tid, t["hpLoss"])
    return idx, report_meta, batch_issue, task_to_batch, theme_issue, theme_hploss


def load_ranking(path: str) -> dict[str, dict]:
    out = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            out[row["reportId"]] = row
    return out


# ---------------------------------------------------------------- 快照 → 场景

def truthy_state(v) -> bool:
    """非「默认空值」：False/0/None/空串/空容器都算默认。"""
    if v in (None, False, 0, "", [], {}):
        return False
    if isinstance(v, (int, float)) and v == 0:
        return False
    return True


def private_fields(fields: dict, framework_prefixes) -> dict:
    out = {}
    for k, v in (fields or {}).items():
        if k.startswith(framework_prefixes) or k.endswith(UI_FIELD_SUFFIXES):
            continue
        if truthy_state(v):
            out[k] = v
    return out


def slug(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return s or "x"


def convert_snapshot(snap: dict, idmaps: dict, seed_fallback: str, kernel_keys: set[str]):
    """返回 (scenario dict 或 None, 失真列表, 未映射 ID 列表, 附加信息)。"""
    distortions: list[dict] = []
    unmapped: list[str] = []

    def m(enum: str, entry: str, what: str):
        v = idmaps.get(enum, {}).get(entry)
        if v is None:
            unmapped.append(f"{what}:{entry}")
        return v

    def add(kind: str, detail):
        distortions.append({"kind": kind, "detail": detail})

    players = snap.get("players") or []
    if len(players) != 1:
        add("multiplayer", f"快照里有 {len(players)} 名玩家，只取第一名")
    p = players[0]
    character = m("CharacterId", p["characterId"], "character")

    deck: list = []
    snap_cards: list[dict] = []  # 与 deck 同序，供建局后对比
    stars = p.get("stars") or 0
    for pile in p.get("piles", []):
        cards = pile.get("cards") or []
        if pile.get("pile") != "Draw" and cards:
            add("nonDrawPileAtStart", f"开战快照 {pile.get('pile')} 堆有 {len(cards)} 张牌，已并入牌组")
        for c in cards:
            cid = m("CardId", c["id"], "card")
            lvl = c.get("currentUpgradeLevel") or 0
            obj = OrderedDict([("id", cid + ("+" if lvl == 1 else ""))])
            if lvl > 1:
                obj["upgrades"] = lvl
            snap_cards.append(c)
            ench = c.get("enchantment")
            if ench:
                eid = m("EnchantmentId", ench.get("id"), "enchantment")
                e = OrderedDict([("id", eid), ("amount", ench.get("amount"))])
                if ench.get("status") not in (None, "Normal"):
                    e["status"] = ench.get("status")
                emoved, _, enot = map_private_fields(ench.get("fields"), ("AbstractModel.", "EnchantmentModel."),
                                                     kernel_keys)
                if emoved:
                    e["privateFields"] = emoved
                if enot:
                    add("enchantmentPrivateStateNotRead", {"card": c["id"], "enchantment": ench.get("id"),
                                                           "fields": enot,
                                                           "note": "内核不读这些附魔字段，没有转"})
                obj["enchantment"] = e
            aff = c.get("affliction")
            if aff:
                aid = aff.get("id") if isinstance(aff, dict) else aff
                amap = m("AfflictionId", aid, "affliction")
                obj["affliction"] = OrderedDict([("id", amap),
                                                 ("amount", aff.get("amount", 1) if isinstance(aff, dict) else 1)])
            moved, transient, not_read = map_private_fields(c.get("fields"), CARD_FRAMEWORK_PREFIXES, kernel_keys)
            if moved:
                obj["privateFields"] = moved
            if not_read or transient:
                add("cardPrivateStateNotRead", {"card": c["id"], "fields": {**not_read, **transient},
                                                "note": "内核不读这些牌字段（多为战斗外效果），没有转"})
            ser = c.get("serialized") or {}
            for k, v in ser.items():
                if k.startswith("save_dict") and truthy_state(v) and any(truthy_state(x) for x in v.values()):
                    add("cardExternalModifiers", {"card": c["id"], "key": k})
            if c.get("canonicalStarCost") != c.get("starCostWithModifiers"):
                if c.get("canonicalStarCost") == -1 and c.get("starCostWithModifiers") == stars:
                    pass  # X 星耗：快照里的值就是当前星数，不是改动
                else:
                    add("cardStarCostModified", {"card": c["id"], "canonical": c.get("canonicalStarCost"),
                                                 "withModifiers": c.get("starCostWithModifiers"),
                                                 "note": "内核没有持久的单牌星耗字段，场景表达不了"})
            if cid is not None:
                deck.append(obj["id"] if len(obj) == 1 else obj)

    relics = []
    for r in p.get("relics", []):
        rid = m("RelicId", r["id"], "relic")
        f = r.get("fields") or {}
        obj = OrderedDict([("id", rid)])
        if r.get("isMelted"):
            obj["isMelted"] = True
        if f.get("RelicModel._isWax"):
            obj["isWax"] = True
        sc = f.get("RelicModel.<StackCount>k__BackingField", 1)
        if sc not in (None, 1):
            obj["stackCount"] = sc
        moved, transient, not_read = map_private_fields(f, RELIC_FRAMEWORK_PREFIXES, kernel_keys)
        if moved:
            obj["privateFields"] = moved
        if transient:
            add("relicPrivateStateTransient", {"relic": r["id"], "fields": transient,
                                               "note": "本场开战效果或回合内的瞬时值，内核开战时自己重算，有意不转"})
        if not_read:
            add("relicPrivateStateNotRead", {"relic": r["id"], "fields": not_read,
                                             "note": "内核不读这些遗物字段（多为战斗外计数），没有转"})
        if rid is not None:
            relics.append(rid if len(obj) == 1 else obj)

    potions = []
    slots = p.get("potions") or []
    potion_slots = p.get("maxPotionCount") or len(slots)
    by_slot = {s.get("slot", i): s for i, s in enumerate(slots)}
    for i in range(max([potion_slots] + [k + 1 for k in by_slot])):
        sl = by_slot.get(i)
        if sl and sl.get("id"):
            potions.append(m("PotionId", sl["id"], "potion"))
        else:
            potions.append(None)
    while potions and potions[-1] is None:
        potions.pop()
    if len(slots) != potion_slots:
        add("potionSlotCount", f"maxPotionCount={p.get('maxPotionCount')}，栏位列表 {len(slots)} 个")

    orbs = (p.get("orbs") or {}).get("items") or []
    if orbs:
        add("playerOrbsAtStart", [o.get("id") for o in orbs])

    enemies = []
    for cr in snap.get("creatures", []):
        if cr.get("side") == "Player":
            if cr.get("monsterId"):
                add("playerSidePet", cr["monsterId"])
            continue
        if not cr.get("isAlive", True):
            add("enemyDeadAtStart", cr.get("monsterId"))
            continue
        mid = m("MonsterId", cr["monsterId"], "monster")
        if cr.get("block"):
            add("enemyBlockAtStart", {"monster": cr["monsterId"], "block": cr["block"]})
        if cr.get("petOwnerNetId") is not None:
            add("enemyIsPet", cr["monsterId"])
        e = {"id": mid, "hp": cr.get("currentHp")}
        if cr.get("currentHp") != cr.get("maxHp"):
            e["maxHp"] = cr.get("maxHp")
        if cr.get("slotName"):
            e["slot"] = cr["slotName"]
        enemies.append(e)

    enc = snap.get("encounterId") or ""
    room = {"Monster": "Monster", "Elite": "Elite", "Boss": "Boss"}.get(snap.get("encounterType"))
    if room is None:
        add("roomType", f"encounterType={snap.get('encounterType')} 不认识，按 Monster")
        room = "Monster"
    if snap.get("roundNumber") != 1:
        add("notRoundOne", f"roundNumber={snap.get('roundNumber')}")

    seed = ((snap.get("runRng") or {}).get("seed")) or seed_fallback
    scenario = OrderedDict([
        ("seed", str(seed)),
        ("character", character),
        ("ascension", snap.get("ascensionLevel") or 0),
        ("roomType", room),
        ("encounterId", enc),
        ("actIndex", snap.get("currentActIndex") or 0),
        ("totalFloor", snap.get("totalFloor") or 1),
        ("currentHp", p.get("currentHp")),
        ("maxHp", p.get("maxHp")),
        ("maxEnergy", p.get("maxEnergy")),
        ("gold", p.get("gold") or 0),
        ("deck", deck),
        ("relics", relics),
        ("potions", potions),
        ("potionSlots", potion_slots),
        ("enemies", enemies),
    ])
    extra = {
        "snapCards": snap_cards,
        "snapPlayerPowers": [(pw["id"], pw.get("amount")) for cr in snap.get("creatures", [])
                             if cr.get("side") == "Player" for pw in cr.get("powers", [])],
        "snapEnemies": [cr for cr in snap.get("creatures", [])
                        if cr.get("side") != "Player" and cr.get("isAlive", True)],
        "snapStars": p.get("stars") or 0,
        "snapRelics": p.get("relics") or [],
        "snapPotionEntries": [(by_slot.get(i) or {}).get("id") for i in range(potion_slots)],
    }
    return scenario, distortions, sorted(set(unmapped)), extra


# ---------------------------------------------------------------- 建局后对比

def strip_prefix(s):
    return s.split(".", 1)[1] if isinstance(s, str) and "." in s else s


def power_list(powers):
    out = []
    for pw in powers or []:
        pid = pw.get("powerId") or pw.get("id")
        out.append((strip_prefix(pid), pw.get("amount")))
    return out


def diff_powers(rec, root):
    """录制与根状态的能力差异：只在录制里 / 只在根里 / 层数不同。"""
    from collections import Counter
    rc, kc = Counter(), Counter()
    for pid, amt in rec:
        rc[pid] += amt or 0
    for pid, amt in root:
        kc[pid] += amt or 0
    only_rec = {k: v for k, v in rc.items() if k not in kc}
    only_root = {k: v for k, v in kc.items() if k not in rc}
    amount = {k: [rc[k], kc[k]] for k in rc if k in kc and rc[k] != kc[k]}
    return only_rec, only_root, amount


def compare_root(root: dict, scenario: dict, extra: dict, add) -> None:
    creatures = root.get("creatures", [])
    player_cr = next((c for c in creatures if c.get("isPlayer")), None)
    if player_cr is not None:
        only_rec, only_root, amount = diff_powers(extra["snapPlayerPowers"], power_list(player_cr.get("powers")))
        if only_rec:
            add("playerPowersLost", {"recordedOnly": only_rec,
                                     "note": "开战快照有、内核根状态没有（场景表达不了）"})
        if amount:
            add("playerPowersAmount", {"recordedVsKernel": amount})
        if only_root:
            add("playerPowersKernelOnly", {"kernelOnly": only_root,
                                           "note": "内核根状态（已过第 1 回合开始）有、开战快照没有；多半是回合开始效果，仅提示"})
    stars_root = (root.get("player") or {}).get("stars", 0)
    if extra["snapStars"] != stars_root:
        add("starsDiffer", {"recorded": extra["snapStars"], "kernelRoot": stars_root,
                            "note": "场景格式没有 stars 字段；内核根状态已过第 1 回合开始"})

    enemies_root = [c for c in creatures if c.get("side") == "Enemy"]
    for i, se in enumerate(extra["snapEnemies"]):
        ke = enemies_root[i] if i < len(enemies_root) else None
        mon = se.get("monsterId")
        if ke is None:
            add("enemyMissingInKernel", mon)
            continue
        if strip_prefix(ke.get("monsterId")) != mon:
            add("enemyOrderDiffers", {"recorded": mon, "kernel": strip_prefix(ke.get("monsterId"))})
            continue
        only_rec, only_root, amount = diff_powers(power_list(se.get("powers")), power_list(ke.get("powers")))
        if only_rec or only_root or amount:
            add("enemyPowersDiffer", {"monster": mon, "recordedOnly": only_rec,
                                      "kernelOnly": only_root, "recordedVsKernel": amount})
        rec_move = se.get("nextMoveId")
        k_move = (ke.get("monster") or {}).get("nextMoveId")
        if rec_move != k_move:
            add("enemyNextMoveDiffers", {"monster": mon, "recorded": rec_move, "kernel": k_move,
                                         "note": "首招由内核按场景种子重新决定"})
        if se.get("maxHp") != ke.get("maxHp"):
            add("enemyMaxHpDiffers", {"monster": mon, "recorded": se.get("maxHp"), "kernel": ke.get("maxHp")})
    if len(enemies_root) > len(extra["snapEnemies"]):
        add("enemyExtraInKernel", [strip_prefix(c.get("monsterId")) for c in enemies_root[len(extra["snapEnemies"]):]])

    # 卡牌：根状态里 handle 1..N 是牌组卡（与场景 deck 同序），比对费用和关键词。
    by_handle = {c.get("handle"): c for c in root.get("cards", [])}
    kw_diffs, cost_diffs = [], []
    for i, sc in enumerate(extra["snapCards"]):
        kc = by_handle.get(i + 1)
        if kc is None or strip_prefix(kc.get("cardId")) != sc["id"]:
            continue
        rec_kw = sorted(sc.get("keywords") or [])
        kws = set(kc.get("localKeywords") or []) | set(kc.get("keywordsAddedFromOutside") or [])
        kws -= set(kc.get("keywordsRemovedFromOutside") or [])
        k_kw = sorted(kws)
        if [k.lower() for k in rec_kw] != [k.lower() for k in k_kw]:
            kw_diffs.append({"card": sc["id"], "recorded": rec_kw, "kernel": k_kw})
        ec = sc.get("energyCost") or {}
        if ec.get("costsX"):
            if not kc.get("costsXEnergy"):
                cost_diffs.append({"card": sc["id"], "recorded": "X", "kernel": kc.get("baseEnergyCost")})
        elif ec.get("withModifiers") != kc.get("baseEnergyCost"):
            cost_diffs.append({"card": sc["id"], "recorded": ec.get("withModifiers"),
                               "kernel": kc.get("baseEnergyCost")})
    if kw_diffs:
        add("cardKeywordsDiffer", kw_diffs)
    if cost_diffs:
        add("cardCostDiffer", cost_diffs)

    # 核对场景里转过去的东西确实进了根状态（不一致说明转换或建局有问题，写进 rootMismatch）。
    bad = []
    for i, sc_ in enumerate(extra["snapCards"]):
        kc = by_handle.get(i + 1)
        if kc is None:
            continue
        se = sc_.get("enchantment")
        ke = kc.get("enchantment")
        rec = (se.get("id"), se.get("amount"), se.get("status") or "Normal") if se else None
        ker = (strip_prefix(ke.get("enchantmentId")), ke.get("amount"), ke.get("status")) if ke else None
        if rec != ker:
            bad.append({"card": sc_["id"], "what": "enchantment", "recorded": rec, "kernel": ker})
    root_relics = root.get("relics") or []
    for i, sr in enumerate(extra["snapRelics"]):
        kr = root_relics[i] if i < len(root_relics) else None
        if kr is None or strip_prefix(kr.get("relicId")) != sr["id"]:
            bad.append({"relic": sr["id"], "what": "relicOrder", "kernel": kr and kr.get("relicId")})
            continue
        f = sr.get("fields") or {}
        rec = (bool(sr.get("isMelted")), bool(f.get("RelicModel._isWax")), f.get("RelicModel.<StackCount>k__BackingField", 1))
        ker = (kr.get("isMelted"), kr.get("isWax"), kr.get("stackCount"))
        if rec != ker:
            bad.append({"relic": sr["id"], "what": "relicFlags", "recorded": rec, "kernel": ker})
    root_potions = [strip_prefix(x) if x else None for x in ((root.get("player") or {}).get("potionSlots") or [])]
    want = list(extra["snapPotionEntries"])
    want += [None] * (len(root_potions) - len(want))
    if root_potions != want:
        bad.append({"what": "potionSlots", "recorded": want, "kernel": root_potions})
    if bad:
        add("rootMismatch", bad)


def keyword_additions(root: dict, extra: dict) -> dict[int, list[str]]:
    """快照里有、内核根状态牌组牌上没有的关键词 → {牌组下标: [关键词]}（第二轮写进 keywordsAdded）。"""
    by_handle = {c.get("handle"): c for c in root.get("cards", [])}
    out = {}
    for i, sc in enumerate(extra["snapCards"]):
        kc = by_handle.get(i + 1)
        if kc is None or strip_prefix(kc.get("cardId")) != sc["id"]:
            continue
        kws = set(kc.get("localKeywords") or []) | set(kc.get("keywordsAddedFromOutside") or [])
        kws -= set(kc.get("keywordsRemovedFromOutside") or [])
        have = {k.lower() for k in kws}
        add = [k[:1].upper() + k[1:].lower() for k in sc.get("keywords") or [] if k.lower() not in have]
        if add:
            out[i] = add
    return out


def classify_new_error(msg: str) -> str:
    if "不认识" in msg or "unknown variant" in msg:
        return "unknown_id"
    if "不支持" in msg or "Unsupported" in msg or "unsupported" in msg or "not implemented" in msg.lower():
        return "kernel_unsupported"
    return "other"


# ---------------------------------------------------------------- 主流程

def iter_reports(dl: str, task_to_batch: dict):
    """逐个产出 (batch, entry, reportId, inner ZipFile, 外层问题列表)。"""
    for fn in sorted(os.listdir(dl)):
        bm = BATCH_ZIP.match(fn)
        if not bm:
            continue
        batch = bm.group(1)
        outer = zipfile.ZipFile(os.path.join(dl, fn))
        names = outer.namelist()
        legacy_task = None
        if "task.json" in names:
            try:
                legacy_task = safe_json(outer, "task.json").get("taskId")
            except Exception:
                legacy_task = None
        for name in names:
            if not name.endswith(".zip"):
                continue
            if not member_is_sane(name):
                yield batch, None, None, None, f"不安全的成员名，已跳过: {name!r}"
                continue
            parts = name.split("/")
            if len(parts) == 2 and parts[0] == "reports":
                entry = legacy_task or batch
            elif len(parts) == 3 and parts[1] == "reports":
                entry = parts[0]
            else:
                yield batch, None, None, None, f"不认识的布局: {name!r}"
                continue
            rid = parts[-1][:-4]
            if not ENTRY_NAME.match(entry or "") or not HEX32.match(rid):
                yield batch, None, None, None, f"条目名或报告编号格式不对: {name!r}"
                continue
            try:
                inner = zipfile.ZipFile(io.BytesIO(safe_read(outer, name)))
            except (Unsafe, zipfile.BadZipFile) as e:
                yield batch, entry, rid, None, f"内层包读不了: {e}"
                continue
            yield batch, entry, rid, inner, None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("download_dir")
    ap.add_argument("project_root")
    ap.add_argument("output_dir")
    ap.add_argument("--sts2", help="sts2 二进制路径；给出时逐个 `sts2 new` 并与快照对比")
    ap.add_argument("--work", help="sts2 new 导出根状态的目录")
    a = ap.parse_args(argv)

    idmaps = parse_generated_ids(os.path.join(a.project_root, "sts2-types/src/generated_ids.rs"))
    kernel_keys = load_kernel_field_keys(a.project_root)
    idx, report_meta, batch_issue, task_to_batch, theme_issue, theme_hploss = load_index(
        os.path.join(a.download_dir, "community-task-index.json"))
    ranking = load_ranking(os.path.join(a.download_dir, "optimization-ranking.csv"))

    out_scn = os.path.join(a.output_dir, "scenarios")
    out_bad = os.path.join(a.output_dir, "unbuildable")
    for d in (out_scn, out_bad):
        os.makedirs(d, exist_ok=True)
        for f in os.listdir(d):  # 只清自己生成的场景文件
            if f.endswith(".json"):
                os.remove(os.path.join(d, f))
    work = a.work or os.path.join(a.project_root, "target", "community", "roots")
    if a.sts2:
        os.makedirs(work, exist_ok=True)

    funnel = OrderedDict([("batchZips", 0), ("reportArchives", 0), ("readableReports", 0),
                          ("uniqueSessions", 0), ("withCombatStart", 0), ("allIdsMapped", 0),
                          ("buildable", None)])
    funnel["batchZips"] = sum(1 for f in os.listdir(a.download_dir) if BATCH_ZIP.match(f))
    outer_problems = []
    sessions: "OrderedDict[str, dict]" = OrderedDict()

    for batch, entry, rid, inner, problem in iter_reports(a.download_dir, task_to_batch):
        if problem and inner is None and rid is None:
            outer_problems.append({"batch": batch, "problem": problem})
            continue
        funnel["reportArchives"] += 1
        occ = {"batch": batch, "entry": entry, "reportId": rid}
        if inner is None:
            sessions.setdefault(f"unreadable:{rid}", {"occurrences": [occ], "skip": problem})
            continue
        funnel["readableReports"] += 1
        names = set(inner.namelist())
        meta = report_meta.get(rid, {})
        sid = meta.get("sessionId")
        if not sid and SESSION_JSON in names:
            try:
                sid = safe_json(inner, SESSION_JSON).get("sessionId")
            except Exception:
                sid = None
        key = sid or f"report:{rid}"
        if key in sessions:
            sessions[key]["occurrences"].append(occ)
            continue
        sessions[key] = {"sessionId": sid, "occurrences": [occ], "inner": inner, "names": names}

    funnel["uniqueSessions"] = len(sessions)
    manifest_entries = []
    used_names: set[str] = set()
    to_build = []

    for key, s in sessions.items():
        first = s["occurrences"][0]
        rid = first["reportId"]
        meta = report_meta.get(rid, {})
        entry_rec = OrderedDict()
        entry_rec["scenario"] = None
        entry_rec["source"] = OrderedDict([
            ("batch", first["batch"]), ("entry", first["entry"]), ("reportId", rid),
            ("sessionId", s.get("sessionId")),
            ("issueNumber", theme_issue.get(first["entry"])
             or batch_issue.get(first["batch"])
             or batch_issue.get(task_to_batch.get(first["entry"], ""))),
            ("alsoIn", [o for o in s["occurrences"][1:]]),
        ])
        entry_rec["skipped"] = False
        entry_rec["skipReason"] = None
        manifest_entries.append(entry_rec)
        if s.get("skip"):
            entry_rec["skipped"], entry_rec["skipReason"] = True, s["skip"]
            continue
        inner, names = s["inner"], s["names"]
        game_version = None
        if RELEASE_INFO in names:
            try:
                game_version = safe_json(inner, RELEASE_INFO).get("version")
            except Exception:
                pass
        solver_version = None
        if REPORT_JSON in names:
            try:
                rj = safe_json(inner, REPORT_JSON)
                solver_version = rj.get("modVersion")
                game_version = game_version or rj.get("gameVersion")
            except Exception:
                pass
        game_version = game_version or meta.get("gameVersion")
        solver_version = solver_version or meta.get("version")
        entry_rec["gameVersion"] = game_version
        entry_rec["solverVersion"] = solver_version
        entry_rec["character"] = meta.get("characterId")
        entry_rec["encounterId"] = meta.get("encounterId")
        rids = list(dict.fromkeys(o["reportId"] for o in s["occurrences"]))
        rows = [ranking[r] for r in rids if r in ranking]
        entry_rec["originalProjection"] = OrderedDict([
            ("note", RANKING_NOTE),
            ("rows", [OrderedDict([("reportId", r["reportId"]), ("rank", int(r["rank"])),
                                   ("beforeProjectedHpLoss", int(r["beforeProjectedHpLoss"])),
                                   ("afterProjectedHpLoss", int(r["afterProjectedHpLoss"])),
                                   ("projectedReduction", int(r["projectedReduction"]))])
                      for r in rows]),
        ])
        if not rows:
            # 排名表里没有这一份报告时，退回索引里该条目（主题/任务）登记的预测战损。
            for o in s["occurrences"]:
                hl = theme_hploss.get(o["entry"])
                if hl:
                    entry_rec["originalProjection"]["indexHpLoss"] = OrderedDict(
                        [("from", f"community-task-index.json 条目 {o['entry']}")]
                        + [(k, hl[k]) for k in ("before", "after", "reduction",
                                                 "additionalPotionCount", "potionAdjustedHpReduction") if k in hl])
                    break
        if COMBAT_START not in names:
            entry_rec["skipped"] = True
            states = sorted(n for n in names if n.startswith("replay/current/replay-state/"))
            entry_rec["skipReason"] = ("没有 000000-combat_start 开战快照"
                                       + (f"（最早的快照是 {states[0].rsplit('/', 1)[-1]}）" if states else "（没有任何快照）"))
            continue
        funnel["withCombatStart"] += 1
        try:
            snap = safe_json(inner, COMBAT_START)
        except Exception as e:
            entry_rec["skipped"], entry_rec["skipReason"] = True, f"开战快照读不了: {e}"
            continue
        scenario, distortions, unmapped, extra = convert_snapshot(snap, idmaps, rid, kernel_keys)
        entry_rec["character"] = snap["players"][0].get("characterId")
        entry_rec["encounterId"] = snap.get("encounterId")
        entry_rec["roomType"] = scenario["roomType"]
        entry_rec["ascension"] = scenario["ascension"]
        entry_rec["actIndex"] = scenario["actIndex"]
        entry_rec["totalFloor"] = scenario["totalFloor"]
        if game_version != "v0.114.0":
            distortions.insert(0, {"kind": "gameVersion",
                                   "detail": f"录制于 {game_version}，内核数值对应 v0.114.0"})
        entry_rec["distortions"] = distortions
        if unmapped:
            entry_rec["skipped"] = True
            entry_rec["skipReason"] = "v0.114.0 映射表里找不到的 ID: " + ", ".join(unmapped)
            entry_rec["unmappedIds"] = unmapped
            continue
        funnel["allIdsMapped"] += 1
        base = "-".join([slug(first["batch"]), slug(first["entry"]), slug(entry_rec["character"] or ""),
                         slug(entry_rec["encounterId"] or "")])
        name = base
        if name in used_names:
            name = f"{base}-{rid[:8]}"
        used_names.add(name)
        fname = name + ".json"
        entry_rec["scenario"] = fname
        path = os.path.join(out_scn, fname)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(scenario, f, ensure_ascii=True, indent=2)
            f.write("\n")
        to_build.append((entry_rec, path, scenario, extra))

    if a.sts2:
        buildable = 0
        for entry_rec, path, scenario, extra in to_build:
            root_path = os.path.join(work, os.path.basename(path))
            proc = subprocess.run([a.sts2, "new", path, "-o", root_path],
                                  capture_output=True, text=True, timeout=300)
            if proc.returncode == 0:
                # 第二轮：快照里有而内核牌上没有的关键词写进 keywordsAdded，重写场景再建一次。
                with open(root_path, encoding="utf-8") as f:
                    adds = keyword_additions(json.load(f), extra)
                if adds:
                    for i, kws in adds.items():
                        c = scenario["deck"][i]
                        c = OrderedDict([("id", c)]) if isinstance(c, str) else c
                        c["keywordsAdded"] = kws
                        scenario["deck"][i] = c
                    entry_rec["distortions"].append({"kind": "cardKeywordsFromSnapshot", "detail": {
                        "cards": {extra["snapCards"][i]["id"]: kws for i, kws in adds.items()},
                        "note": "快照里有、内核牌没有的关键词，已写进 keywordsAdded（来源可能是事件，也可能是版本差异）"}})
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(scenario, f, ensure_ascii=True, indent=2)
                        f.write("\n")
                    proc = subprocess.run([a.sts2, "new", path, "-o", root_path],
                                          capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip()
                entry_rec["build"] = OrderedDict([("ok", False), ("category", classify_new_error(msg)),
                                                  ("error", msg)])
                os.replace(path, os.path.join(out_bad, os.path.basename(path)))
                entry_rec["scenario"] = "unbuildable/" + os.path.basename(path)
                continue
            buildable += 1
            entry_rec["build"] = OrderedDict([("ok", True)])
            entry_rec["scenario"] = "scenarios/" + os.path.basename(path)
            with open(root_path, encoding="utf-8") as f:
                root = json.load(f)

            def add(kind, detail, _d=entry_rec["distortions"]):
                _d.append({"kind": kind, "detail": detail})
            compare_root(root, scenario, extra, add)
        funnel["buildable"] = buildable
    else:
        for entry_rec, path, _, _ in to_build:
            entry_rec["scenario"] = "scenarios/" + os.path.basename(path)

    for e in manifest_entries:
        e["distortionKinds"] = sorted({d["kind"] for d in e.get("distortions", [])})

    manifest = OrderedDict([
        ("schemaVersion", 2),
        ("source", OrderedDict([
            ("repository", "https://github.com/Torch1230/CombatSolver"),
            ("license", "MIT（上游仓库）"),
            ("releaseTag", idx.get("batch")),
            ("material", "发布页公开的社区任务资料：路线优化批次包 Q*.zip、community-task-index.json、optimization-ranking.csv"),
        ])),
        ("kernelGameVersion", "v0.114.0"),
        ("notes", [
            "每个场景是「同阵容的新局面」：开战快照没有随机数流状态，内核按场景种子重新洗牌、重新决定敌人首招，不是原局逐位复现。",
            "originalProjection 是 CombatSolver 在原游戏原局上的预测战损，仅供参考，不可与本内核结果直接比较。",
            "场景已表达：附魔（含数值）、苦痛、多次升级、快照多出的关键词、内核会读的牌与遗物私有字段（含换名）、遗物熔化/蜡制/层数、药水栏位（含空位）、敌人最大生命、*_WEAK 遭遇标志。",
            "场景仍不能表达：开战时已有的能力、星数与充能球、敌人开战能力/格挡/指定首招、单牌星耗改动、内核不读的私有字段、随机数流状态；这些按条目列在 distortions 里。牌与遗物的入组层数内核不读，不转。",
            "带 *KernelOnly / kernel 字样的差异来自内核根状态（已过第 1 回合开始）与开战快照（回合开始前）的时点差，未必是失真。",
        ]),
        ("funnel", funnel),
        ("outerProblems", outer_problems),
        ("entries", manifest_entries),
    ])
    with open(os.path.join(a.output_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps(funnel, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
