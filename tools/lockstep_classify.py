#!/usr/bin/env python3
"""锁步对拍覆盖批次（target/lockstep/cov-*）的实质发散按类别签名归类（docs/LOCKSTEP-COVERAGE-2026-11-30.md 第 3 节）。
规则是按本轮人工归因写死的启发式：H1（选牌副本映射）只按「有选牌 + 只涉及牌堆」判，
个别场（GamblersBrew、IronClub）在文档里手工改判为未归因。用法：python3 -I tools/lockstep_classify.py
"""
import json,glob,os,collections,re
import sys
root=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),'target','lockstep')+'/'
SHOTS={'HOBBLING_SHOT','FOOLISH_SHOT','DIVINE_SHOT','HEAVY_SHOT','REPEAT_SHOT','THE_SHOT','TWIN_SHOT','QUICK_SHOT','SKY_SHOT','DISTILLED_CHAOS','TRICK_SHOT','BLOSSOM_SHOT','MELODIC_SHOT'}
cats=collections.defaultdict(list)
for sp in sorted(glob.glob(root+'cov-*/summary.json')):
    b=os.path.basename(os.path.dirname(sp)); s=json.load(open(sp))
    steps={}
    for l in open(os.path.dirname(sp)+'/steps.jsonl'):
        r=json.loads(l); steps[(r['Fight'],r['Step'])]=r
    for e in s['Divergences']:
        r=steps[(e['Fight'],e['Step'])]
        cls=set(c.split('[')[0] for c in e['Classes'])
        cd=r.get('CostDetails') or []
        ent=e['Entity']; tag=e['Tag']
        if cls=={'creatures.*.powers'} and ent in SHOTS: k='K1 射击击杀后给死者挂 ImpaledPower'
        elif cd and all('live=E-1' in x for x in cd) and all(c.endswith('(实际费用)') for c in e['Classes']): k='K2 不可打出牌费用 -1 对 0'
        elif any('Niche' in c for c in cls) and 'axebot' in tag: k='K3 Axebot 重生多掷 Niche'
        elif ent=='RATTLE': k='K4 Gigantification 不作用于 Osty 牌攻击'
        elif 'insatiable' in tag and any('结局' in c for c in cls): k='K5 SandpitPower 归零不击杀玩家'
        elif ent=='THRASH': k='K6 Thrash 只认铁甲攻击牌伤害'
        elif cls=={'player.energy'}: k='K7 LoopPower 被动受触发次数加成'
        elif ent=='BLADE_SYMPHONY': k='K8 BladeSymphony 空实现（多人专属牌）'
        elif r['ChoiceSpecs']>0 and all(re.match(r'player\.(hand|draw|discard|exhaust)',c) for c in cls): k='H1 选牌：同 ID 同升级多张时选中副本的映射（对拍器）'
        else: k='U 未归因'
        cats[k].append(f"{b}:f{e['Fight']}s{e['Step']}:{ent}:{'|'.join(sorted(cls))}")
for k in sorted(cats):
    v=cats[k]; print(len(v),k)
    if k.startswith('U') or k.startswith('H1'):
        for x in v: print('    ',x[:170])
