"""生成 sts2-content/src/cards/thrash_vars.rs：每张攻击牌 Damage / OstyDamage 动态变量的基础值与每级升级增量。

用法: python3 -I tools/gen_thrash_vars.py <反编译根目录> > sts2-content/src/cards/thrash_vars.rs

原版 Thrash.OnPlay 读被消耗牌的 CalculatedDamage（优先）、Damage、OstyDamage。CalculatedDamage
的牌与战斗中会改写 Damage 的牌由各角色分区手写，不进这张表。
"""
import os,re,sys
D=os.path.join(sys.argv[1],"MegaCrit.Sts2.Core.Models.Cards")
def block_after(src, start):
    i = src.find("{", start)
    if i < 0: return ""
    d=0
    for j in range(i,len(src)):
        if src[j]=="{": d+=1
        elif src[j]=="}":
            d-=1
            if d==0: return src[i+1:j]
    return ""
res={}; anomalies=[]
for fn in sorted(os.listdir(D)):
    if not fn.endswith(".cs"): continue
    s=open(os.path.join(D,fn)).read()
    m=re.search(r":\s*base\((-?\d+)\s*,\s*CardType\.(\w+)",s)
    if not m or m.group(2)!="Attack": continue
    name=fn[:-3]
    cv_i=s.find("CanonicalVars")
    cv=s[cv_i:s.find(";",cv_i)] if cv_i>=0 else ""
    if "CalculatedDamageVar" in cv:
        res[name]=("calc",None,None); continue
    dm=re.search(r'new\s+DamageVar\(\s*(\"[^\"]*\"\s*,\s*)?(-?\d+(?:\.\d+)?)m?',cv)
    om=re.search(r'new\s+OstyDamageVar\(\s*(\"[^\"]*\"\s*,\s*)?(-?\d+(?:\.\d+)?)m?',cv)
    up_i=s.find("void OnUpgrade")
    up=block_after(s,up_i) if up_i>=0 else ""
    if dm and not dm.group(1):
        key="Damage"; base=dm.group(2)
        u=re.findall(r'DynamicVars(?:\.Damage|\["Damage"\])\.UpgradeValueBy\((-?\d+(?:\.\d+)?)m?\)',up)
    elif om and not om.group(1):
        key="OstyDamage"; base=om.group(2)
        u=re.findall(r'DynamicVars(?:\.OstyDamage|\["OstyDamage"\])\.UpgradeValueBy\((-?\d+(?:\.\d+)?)m?\)',up)
    else:
        res[name]=("none",None,None); anomalies.append((name,"no var",cv[:200])); continue
    if len(u)>1: anomalies.append((name,"multi upg",u))
    if re.search(r'\b(if|switch|\?)\b',up) and ("Damage" in up): anomalies.append((name,"cond upg",up.strip()[:200]))
    res[name]=(key,base,u[0] if u else "0")

for a in anomalies: print("//", a, file=sys.stderr)
# MadScience 的类型在构造时不是 Attack（TinkerTimeType 决定），单独补上
ms=open(os.path.join(D,"MadScience.cs")).read()
m=re.search(r'new\s+DamageVar\(\s*(-?\d+)m?',ms)
res["MadScience"]=("Damage",m.group(1),"0")
def dec(x):
    v=float(x); assert v==int(v), x; return int(v)
print("// 由 tools/gen_thrash_vars.py 从 v0.114.0 反编译源码生成，勿手改。")
print("// 每项：(基础值, 每级升级增量)；Thrash 消耗非 CalculatedDamage 的攻击牌时读它。")
print("use sts2_types::{CardId, Dec};")
print()
print("pub fn static_damage_var(id: CardId, upgrade_level: i32) -> Option<Dec> {")
print("    let (base, per_upgrade) = match id {")
for name in sorted(res):
    k,b,u=res[name]
    if k not in ("Damage","OstyDamage"): continue
    print(f"        CardId::{name} => ({dec(b)}, {dec(u)}),")
print("        _ => return None,")
print("    };")
print("    Some(Dec::from_i32(base + per_upgrade * upgrade_level))")
print("}")
