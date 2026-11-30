#!/usr/bin/env python3
"""指纹工具自测：在反编译源码的副本上做「不该报警」与「应该报警」的改动，检查指纹与 diff 报告。

用法（仓库根）：python3 tools/source-fingerprint/selftest.py <反编译根目录> [--work 目录]

只把用到的十来个类文件拷到 --work（默认 target/source-fingerprint/selftest/，不入库），原始反编译目录只读。
每个用例：拷一份基线 → 按正则改一处 → 重新 snapshot → 与基线 diff → 核对是否报警、报在哪个子块。
本文件只含改动用的短匹配串，不含源码段落。退出码：全部通过为 0，否则为 1。
"""

import argparse
import os
import re
import shutil
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fp  # noqa: E402

M = "MegaCrit.Sts2.Core."
FILES = {
    "Bash": "Models.Cards/Bash.cs",
    "BouncingFlask": "Models.Cards/BouncingFlask.cs",
    "Offering": "Models.Cards/Offering.cs",
    "NoxiousFumesPower": "Models.Powers/NoxiousFumesPower.cs",
    "TemporaryStrengthPower": "Models.Powers/TemporaryStrengthPower.cs",
    "FlexPotionPower": "Models.Powers/FlexPotionPower.cs",
    "PenNib": "Models.Relics/PenNib.cs",
    "FlexPotion": "Models.Potions/FlexPotion.cs",
    "AxeRubyRaider": "Models.Monsters/AxeRubyRaider.cs",
    "PowerCmd": "Commands/PowerCmd.cs",
}


def sub(pattern, repl, count=1, flags=0):
    """返回一个改动函数；匹配次数不等于 count（count=0 表示至少一次）就报错，防止改动悄悄落空。"""
    def f(text):
        n = len(re.findall(pattern, text, flags))
        if (count and n != count) or n == 0:
            raise AssertionError(f"pattern {pattern!r} matched {n} times, expected {count or '>=1'}")
        return re.sub(pattern, repl, text, flags=flags)
    return f


def move_method_to_top(cls, method_re):
    def f(text):
        m = re.search(method_re, text, re.S)
        assert m, method_re
        text = text[:m.start()] + text[m.end():]
        head = f"class {cls} : "
        i = text.index("{", text.index(head)) + 2
        return text[:i] + m.group(0).strip("\n") + "\n\n" + text[i:]
    return f


def seq(*fs):
    def f(text):
        for g in fs:
            text = g(text)
        return text
    return f


ADD_HOOK = ("\n\tpublic override Task AfterTurnEnd(PlayerChoiceContext choiceContext, CombatSide side)\n"
            "\t{\n\t\treturn Task.CompletedTask;\n\t}\n}")
ADD_VFX = (r"\g<0>\t\tNCombatRoom.Instance?.CombatVfxContainer.AddChildSafely(NPowerUpVfx.CreateNormal(base.Owner.Creature));\n"
           "\t\tFlash();\n")

# (编号, 说明, 文件, 改动, 期望)；期望 None = 不该报警；否则 [(实体键, 子块前缀)…]，子块前缀以 "dep:" 开头表示基类变化，
# 以 "engine:" 开头表示引擎层变化（类.成员前缀）。
INSENSITIVE = [
    ("I01", "改局部变量名（牌）", "BouncingFlask", sub(r"\benemy\b", "foe", 0)),
    ("I02", "改局部变量名（两处，牌）", "BouncingFlask", seq(sub(r"\btargetNode\b", "tn", 0), sub(r"\blastPos\b", "p0", 0))),
    ("I03", "改参数名", "Bash", sub(r"\bchoiceContext\b", "ctx", 0)),
    ("I04", "显式类型改 var", "BouncingFlask", sub(r"Creature enemy =", "var enemy =")),
    ("I05", "加注释与空行", "Bash", seq(
        sub(r"(OnPlay\(PlayerChoiceContext choiceContext, CardPlay cardPlay\)\n\t\{\n)", r"\1\t\t// 注释\n\n\n"),
        sub(r"ValueProp\.Move\),", r"ValueProp.Move), /* 块注释 */"),
        sub(r"(class Bash : CardModel\n\{\n)", r"\1\t/// <summary>文档注释</summary>\n\n"))),
    ("I06", "调整成员顺序（牌）", "Bash", move_method_to_top("Bash", r"\n\tprotected override void OnUpgrade\(\)\n\t\{\n.*?\n\t\}\n")),
    ("I07", "调整成员顺序（怪物）", "AxeRubyRaider",
     move_method_to_top("AxeRubyRaider", r"\n\tprivate async Task BigSwingMove\(.*?\n\t\}\n")),
    ("I08", "改动画调用参数（怪物）", "AxeRubyRaider", sub(r'WithAttackerAnim\("Attack", 0\.5f\)', 'WithAttackerAnim("Cast", 0.8f)', 2)),
    ("I09", "改音效（牌的命中音效）", "Bash", sub(r'"blunt_attack\.mp3"', '"heavy_attack.mp3"')),
    ("I10", "改受击音效类型（怪物）", "AxeRubyRaider", sub(r"DamageSfxType\.Armor", "DamageSfxType.Fur")),
    ("I11", "改提示框（牌）", "Bash", sub(r"HoverTipFactory\.FromPower<VulnerablePower>\(\)", "HoverTipFactory.FromPower<WeakPower>()")),
    ("I12", "改描述本地化键（基类能力）", "TemporaryStrengthPower", sub(r"TEMPORARY_STRENGTH_POWER\.description", "TEMPORARY_STRENGTH_POWER.desc2")),
    ("I13", "改等待时长（牌）", "BouncingFlask", sub(r"Cmd\.Wait\(0\.5f\)", "Cmd.Wait(1.5f)")),
    ("I14", "遗物钩子里加特效与闪光", "PenNib", sub(r"\t\tNotifyAttackPlayed\(\);\n", ADD_VFX)),
    ("I15", "改特效颜色与等待（能力）", "NoxiousFumesPower",
     seq(sub(r'"83eb85"', '"ff0000"'), sub(r"CustomScaledWait\(0\.2f, 0\.4f\)", "CustomScaledWait(0.3f, 0.5f)"))),
    ("I16", "base./this. 限定与括号", "Bash",
     seq(sub(r"base\.DynamicVars", "DynamicVars", 0), sub(r"base\.Owner", "this.Owner", 0), sub(r"UpgradeValueBy\(2m\)", "UpgradeValueBy((2m))"))),
    ("I17", "表达式体改块体（怪物数值属性）", "AxeRubyRaider",
     sub(r"private int SwingDamage => (.*?);", r"private int SwingDamage\n\t{\n\t\tget\n\t\t{\n\t\t\treturn \1;\n\t\t}\n\t}")),
]

SENSITIVE = [
    ("S01", "牌：改伤害数值", "Bash", sub(r"new DamageVar\(8m", "new DamageVar(9m"), [("card/Bash", "vars:CanonicalVars")]),
    ("S02", "牌：改升级增量", "Bash", sub(r"Damage\.UpgradeValueBy\(2m\)", "Damage.UpgradeValueBy(3m)"), [("card/Bash", "upgrade:OnUpgrade")]),
    ("S03", "牌：改费用", "Bash", sub(r"base\(2, CardType\.Attack", "base(1, CardType.Attack"), [("card/Bash", "meta:.ctor")]),
    ("S04", "牌：改目标类型", "Bash", sub(r"TargetType\.AnyEnemy\)", "TargetType.AllEnemies)"), [("card/Bash", "meta:.ctor")]),
    ("S05", "牌：删一条效果调用", "Bash", sub(r"\n\t\tawait PowerCmd\.Apply<VulnerablePower>\([^\n]*\);", ""), [("card/Bash", "hook:OnPlay")]),
    ("S06", "牌：多重写一个钩子", "Bash", sub(r"\n\}\s*$", ADD_HOOK), [("card/Bash", "hook:AfterTurnEnd")]),
    ("S07", "牌：条件取反", "BouncingFlask", sub(r"if \(enemy == null\)", "if (enemy != null)"), [("card/BouncingFlask", "hook:OnPlay")]),
    ("S08", "牌：改关键词", "Offering", sub(r"CardKeyword\.Exhaust", "CardKeyword.Retain"), [("card/Offering", "meta:CanonicalKeywords")]),
    ("S09", "能力：改叠加方式", "NoxiousFumesPower", sub(r"PowerStackType\.Counter", "PowerStackType.Single"), [("power/NoxiousFumesPower", "meta:StackType")]),
    ("S10", "能力：改增减益类型", "NoxiousFumesPower", sub(r"PowerType\.Buff", "PowerType.Debuff"), [("power/NoxiousFumesPower", "meta:Type")]),
    ("S11", "能力：条件取反", "NoxiousFumesPower", sub(r"if \(!participants\.Contains\(base\.Owner\)\)", "if (participants.Contains(base.Owner))"),
     [("power/NoxiousFumesPower", "hook:AfterSideTurnStart")]),
    ("S12", "能力：改施加层数表达式", "NoxiousFumesPower", sub(r"HittableEnemies, base\.Amount,", "HittableEnemies, base.Amount + 1m,"),
     [("power/NoxiousFumesPower", "hook:AfterSideTurnStart")]),
    ("S13", "基类：改基类钩子（符号）", "TemporaryStrengthPower", sub(r"-Sign \* base\.Amount", "Sign * base.Amount"),
     [("power/FlexPotionPower", "dep:power/TemporaryStrengthPower:hook:AfterSideTurnEnd")]),
    ("S14", "基类：改基类元数据", "TemporaryStrengthPower", sub(r"PowerStackType\.Counter", "PowerStackType.Single"),
     [("power/FlexPotionPower", "dep:power/TemporaryStrengthPower:meta:StackType")]),
    ("S15", "遗物：改触发阈值", "PenNib", sub(r"&& AttacksPlayed == 9\)", "&& AttacksPlayed == 4)"),
     [("relic/PenNib", "hook:ModifyDamageMultiplicative")]),
    ("S16", "遗物：改计数取模（辅助属性）", "PenNib", sub(r"value % 10;", "value % 5;"), [("relic/PenNib", "helper:AttacksPlayed")]),
    ("S17", "遗物：删一个钩子", "PenNib", sub(r"\n\tpublic override Task AfterCardPlayed\(.*?\n\t\}\n", "\n", 1, re.S),
     [("relic/PenNib", "hook:AfterCardPlayed")]),
    ("S18", "药水：改目标类型", "FlexPotion", sub(r"TargetType\.AnyPlayer", "TargetType.AnyEnemy"), [("potion/FlexPotion", "meta:TargetType")]),
    ("S19", "药水：改数值", "FlexPotion", sub(r"PowerVar<StrengthPower>\(5m\)", "PowerVar<StrengthPower>(6m)"), [("potion/FlexPotion", "vars:CanonicalVars")]),
    ("S20", "怪物：改血量", "AxeRubyRaider", sub(r"ToughEnemies, 21, 20", "ToughEnemies, 25, 20"), [("monster/AxeRubyRaider", "meta:MinInitialHp")]),
    ("S21", "怪物：改伤害", "AxeRubyRaider", sub(r"DeadlyEnemies, 13, 12", "DeadlyEnemies, 14, 12"), [("monster/AxeRubyRaider", "vars:BigSwingDamage")]),
    ("S22", "怪物：改招式顺序", "AxeRubyRaider", sub(r"moveState3\.FollowUpState = moveState;", "moveState3.FollowUpState = moveState2;"),
     [("monster/AxeRubyRaider", "hook:GenerateMoveStateMachine")]),
    ("S23", "怪物：删招式里的格挡", "AxeRubyRaider", sub(r"\n\t\tawait CreatureCmd\.GainBlock\([^\n]*\);", ""),
     [("monster/AxeRubyRaider", "helper:SwingMove")]),
    ("S24", "怪物：改招式 ID 字符串", "AxeRubyRaider", sub(r'new MoveState\("BIG_SWING"', 'new MoveState("BIG_SWING_X"'),
     [("monster/AxeRubyRaider", "hook:GenerateMoveStateMachine")]),
    ("S25", "引擎：改 PowerCmd.Apply 的条件", "PowerCmd", sub(r"amount == 0m \|\|", "amount < 0m ||"),
     [(None, "engine:Commands.PowerCmd:helper:Apply(PlayerChoiceContext,PowerModel")]),
]


def snapshot(root, out, work):
    fp.cmd_snapshot(types.SimpleNamespace(decompiled=root, out=out, work=work, game_version="selftest",
                                          release_info=None, decompiler="selftest"))
    return fp.json.load(open(out, encoding="utf-8"))


def make_root(src_root, dst, mutate=None, which=None):
    if os.path.exists(dst):
        shutil.rmtree(dst)
    for k, rel in FILES.items():
        nsdir, fn = rel.split("/")
        d = os.path.join(dst, M + nsdir)
        os.makedirs(d, exist_ok=True)
        text = open(os.path.join(src_root, M + nsdir, fn), encoding="utf-8").read()
        if mutate and k == which:
            new = mutate(text)
            assert new != text, "mutation did not change text"
            text = new
        open(os.path.join(d, fn), "w", encoding="utf-8").write(text)


def flagged_blocks(item):
    out = [b["block"] for b in item.get("blocks", [])]
    for d in item.get("deps_changed", []):
        out += [f"dep:{d['dep']}:{b['block']}" for b in d.get("blocks", [])] or [f"dep:{d['dep']}"]
    return out


META_FIELDS = {"format", "game_version", "game_version_source", "assembly_informational_version", "decompiler",
               "decompiled_lang_version", "release_commit"}
SAFE = re.compile(r"^[\w.:/<>,?`()\[\]~#+\-*&|!=]*$")
PARAM_MOD = re.compile(r"\b(out|ref|in|this|params|scoped|readonly) ")
LIT = re.compile(r'"((?:[^"\\\n]|\\.)*)"')


def check_snapshot(path, src_root):
    """快照入库前的检查：叶子字符串只能是哈希、标识符或签名；并与源码里的字符串字面量求交集。"""
    snap = fp.json.load(open(path, encoding="utf-8"))
    leaves = set()

    def walk(o, top=None):
        if isinstance(o, dict):
            for k, v in o.items():
                leaves.add(k)
                walk(v, top or k)
        elif isinstance(o, list):
            for v in o:
                walk(v, top)
        elif isinstance(o, str) and top not in META_FIELDS:
            leaves.add(o)
    walk(snap)
    bad = sorted(x for x in leaves if not SAFE.match(PARAM_MOD.sub("", x)))
    lits = set()
    for ns in list(fp.CATEGORIES.values()) + fp.ENGINE:
        d = os.path.join(src_root, M + ns)
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if fn.endswith(".cs"):
                lits.update(m for m in LIT.findall(open(os.path.join(d, fn), encoding="utf-8").read()) if len(m) >= 3)
    toks = set()
    for x in leaves:
        toks.update(t for t in re.split(r"[^\w]+", x) if t)
    inter = sorted((leaves | toks) & lits)
    print(f"快照检查：叶子字符串 {len(leaves)} 个，不符合「哈希/标识符/签名」字符集的 {len(bad)} 个{(': ' + str(bad[:10])) if bad else ''}；"
          f"源码字符串字面量 {len(lits)} 个，与快照中名字重合的 {len(inter)} 个")
    if inter:
        print("  重合项（都是单个标识符：恰好与类名/成员名同名的字面量，如 DynamicVars 的键名、nameof 产生的名字）：" + ", ".join(inter[:60])
              + ("…" if len(inter) > 60 else ""))
    multi = [x for x in inter if not re.fullmatch(r"\w+", x)]
    if multi:
        print(f"  其中不是单个标识符的 {len(multi)} 个（不能入库）：{multi[:20]}")
    return not bad and not multi


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("decompiled")
    ap.add_argument("--work", default=os.path.join(fp.REPO, "target", "source-fingerprint", "selftest"))
    ap.add_argument("--check-snapshot", help="只检查这份快照里有没有源码原文（入库前用），不跑改动用例")
    a = ap.parse_args()
    if a.check_snapshot:
        sys.exit(0 if check_snapshot(a.check_snapshot, os.path.abspath(a.decompiled)) else 1)
    src = os.path.abspath(a.decompiled)
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    quiet = open(os.devnull, "w")
    real_err = sys.stderr

    def run(tag, mutate=None, which=None):
        root = os.path.join(work, "roots", tag)
        make_root(src, root, mutate, which)
        sys.stderr = quiet
        try:
            return snapshot(root, os.path.join(work, f"{tag}.json"), os.path.join(work, "w", tag))
        finally:
            sys.stderr = real_err

    base = run("base")
    base2 = run("base2")
    fails = []
    stable = fp.json.dumps(base, sort_keys=True) == fp.json.dumps(base2, sort_keys=True)
    print(f"稳定性：同一副本两次 snapshot {'逐字相同' if stable else '不同！'}（{base['stats']['entities_total']} 个实体）")
    if not stable:
        fails.append("stability")

    print("\n不该报警的改动：")
    for cid, desc, which, mut in INSENSITIVE:
        S = run(cid, mut, which)
        R = fp.diff_snapshots(base, S)
        beh = [c["key"] for c in R["changed"] if not c.get("presentation_only")]
        pres = [c["key"] for c in R["changed"] if c.get("presentation_only")]
        ok = not beh and not R["engine"] and not R["added"] and not R["removed"]
        print(f"  {cid} {'通过' if ok else '误报'}  {desc}" + (f"  报警：{beh} {[e['class'] for e in R['engine']]}" if not ok else "")
              + (f"  （表现子块变化：{', '.join(pres)}）" if pres else ""))
        if not ok:
            fails.append(cid)

    print("\n应该报警的改动：")
    for cid, desc, which, mut, expect in SENSITIVE:
        S = run(cid, mut, which)
        R = fp.diff_snapshots(base, S)
        beh = {c["key"]: c for c in R["changed"] if not c.get("presentation_only")}
        problems, got = [], []
        for ent, prefix in expect:
            if prefix.startswith("engine:"):
                cls, mem = prefix[len("engine:"):].split(":", 1)
                e = next((x for x in R["engine"] if x["class"] == cls), None)
                got = [f"{cls}:{m['member']}" for m in (e["members"] if e else [])]
                if not e or not any(m["member"].startswith(mem) for m in e["members"]):
                    problems.append(f"引擎层没报到 {prefix}")
                continue
            if ent not in beh:
                problems.append(f"{ent} 没报警")
                continue
            got = flagged_blocks(beh[ent])
            if not any(g.startswith(prefix) for g in got):
                problems.append(f"子块不对：期望 {prefix}，报的是 {got}")
        extra = sorted(set(beh) - {e for e, _ in expect})
        if extra:
            problems.append(f"额外报警 {extra}")
        ok = not problems
        parts = ""
        if expect[0][0] in beh:
            parts = f"部分 {beh[expect[0][0]]['parts']}，分数 {beh[expect[0][0]]['score']}"
        print(f"  {cid} {'通过' if ok else '失败'}  {desc}  → {', '.join(got)}  {parts}" + (f"  问题：{problems}" if problems else ""))
        if not ok:
            fails.append(cid)

    n = 1 + len(INSENSITIVE) + len(SENSITIVE)
    print(f"\n合计 {n} 项，失败 {len(fails)}：{fails}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
