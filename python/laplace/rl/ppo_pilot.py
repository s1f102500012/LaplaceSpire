"""PPO 试点总入口（恐惧模式故障机器人；策略头只管局外决策，战斗交给求解器）。

    # 一次性：从模仿策略做热启动检查点（加领域词表、价值头、omni=boss_dom）
    python -m laplace.rl.ppo_pilot init --from <policy-r1 训练目录> --ckpt policy.pt --catalog <catalog.json> --out <初始化目录>
    # 旧格式检查点 → 策略输入 v2（事件选项内容、地图下游走法、精英旁路；升级前后输出严格不变）
    python -m laplace.rl.ppo_pilot upgrade --from <旧检查点目录> --out <新目录> [--omni boss_dom_elite]
    # v1 / v2 检查点 → 策略输入 v3（五组全知旁路：前方首领、本幕小怪、遗物袋队首、本幕事件队列、下一幕先古之民）
    python -m laplace.rl.ppo_pilot upgrade --from <检查点目录> --out <新目录> --omni boss_dom_elite_omni [--groups ahead,relic]
    #   （--omni boss_dom_elite_ahead = 只开前方首领一组；--groups 另选任意子集，覆盖模式缺省）
    #   或就地接着一个训练目录续训（轮号与种子编号不重来）：upgrade --run-dir <小文件目录> [--omni ...]，然后 run ... --resume
    # v3 检查点 → 策略输入 v4（外壳预看四组 pk_map / pk_rew / pk_ev / pk_sel、先古之民选项 anc_opt、牌组统计 deck；--groups4 另选子集）
    python -m laplace.rl.ppo_pilot upgrade --from <v3 检查点目录> --out <新目录> --omni boss_dom_elite_omni4 [--groups4 pk_map,deck]
    #   v4 的采样要加 run --peek（选路 / 事件步取外壳预看）；不加时预看三组的输入全 0
    # 奖励界面的药水取舍交给策略网络：就地加零初始化支路（<ckpt>-v5），再用规则热启动（rl/potion_bc.py），之后 run --resume
    python -m laplace.rl.ppo_pilot upgrade --run-dir <小文件目录> --potion-swap
    #   退火期：药水组 lr × --potion-lr-mult（前 --potion-boost-rounds 轮）、老师 KL --potion-kl-coef（--potion-kl-rounds 轮内衰减到 0）
    # 训练（可断点续跑）
    python -m laplace.rl.ppo_pilot run --init <初始化目录> --out <小文件目录> --scratch <大文件目录> \\
        --rounds 10 --games-per-round 2000 --eval-games 200 --procs 60 [--resume]

每轮：用当前策略（导出 npz，纯 NumPy 推理）采 N 局训练局（tau=1，种子 DRT-DEFECT-<轮>-<序号>）+ M 局评测局（tau=0，固定种子
DRV-DEFECT-001..M）→ 读训练局的策略步、按当前模型重新编码 → GAE（λ，折扣 1，只在策略步上）→ PPO 若干 epoch（近似 KL 超过阈值提前停）
→ 存检查点、导出 npz → 写 metrics.jsonl 一行 → 清掉 scratch 里这一轮的整局数据。

--out 只放小文件（state.json、metrics.jsonl、ckpt/最近两轮的 policy.pt 与导出、rounds/<轮>.json 每轮摘要）；--resume 只依赖 --out。
--scratch 放整局数据（每轮更新完清掉）。
--resume 只能从上一轮写好的检查点接着跑；加 --spot 时轮内进度也能续（已完成的对局分块落盘到 --out 的 partial/，被杀后
把 --out 还原到任何机器上 --resume 就接着这一轮，见 rl/spot.py）。--eval-every N：只在 k % N == 0 的轮打评测局。
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import shutil
import time

import numpy as np

DOMINIONS = ["AEONGLASS_DOMINION", "CEREMONIAL_BEAST_DOMINION", "INSATIABLE_DOMINION", "KAISER_CRAB_DOMINION", "KIN_DOMINION",
             "KNOWLEDGE_DEMON_DOMINION", "LAGAVULIN_MATRIARCH_DOMINION", "QUEEN_DOMINION", "SOUL_FYSH_DOMINION",
             "TEST_SUBJECT_DOMINION", "VANTOM_DOMINION", "WATERFALL_GIANT_DOMINION"]
OMNI = "boss_dom"
# 健壮性兜底的缺省值。COMBAT_BUDGET_S：云上旧日志里单次求解 p99 约 150 秒、最长约 410 秒，且都是一段打完，
# 300 秒只拦住重解 / 败局接续越滚越长的战斗，一段打完的战斗不受影响。CALL_TIMEOUT_S：本机最慢一场战斗（第二幕精英单次求解
# 262 秒）按云上约慢 3.3 倍折算约 870 秒，留一倍余量；只用来收拾真正卡死的外壳。
COMBAT_BUDGET_S = 300.0
CALL_TIMEOUT_S = 1800.0


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- 检查点

def save_ckpt(d, model, vocab, card_value, extra, opt=None):
    import torch

    from ..models.macro_policy import save_policy
    from ..models.policy_np import export

    os.makedirs(d, exist_ok=True)
    vocab.save(os.path.join(d, "policy_vocab.json"))
    with open(os.path.join(d, "card_value.json"), "w") as f:
        json.dump(card_value, f, ensure_ascii=False)
    save_policy(os.path.join(d, "policy.pt"), model, extra)
    if opt is not None:
        torch.save(opt.state_dict(), os.path.join(d, "optim.pt"))
    export(os.path.join(d, "policy.pt"), os.path.join(d, "policy"))


def load_ckpt(d):
    from ..data.vocab import Vocab
    from ..models.macro_policy import load_policy

    model, extra = load_policy(os.path.join(d, "policy.pt"))
    vocab = Vocab.load(os.path.join(d, "policy_vocab.json"))
    card_value = json.load(open(os.path.join(d, "card_value.json")))
    return model, vocab, card_value, extra


def param_groups(model, lr, potion_mult=1.0):
    """优化器的参数分组。没有药水取舍支路的模型：一个平铺的参数列表（与以前逐字相同）。有的：两组，
    第 0 组 = 原有参数，第 1 组 = 药水取舍支路（macro_policy.POTION_MODULES，注册在最后）、组上记 potion=True 与 lr_mult。
    两种写法里参数的先后次序相同，所以优化器状态里的参数下标也相同（regroup_optim_state 可在两者之间换）。"""
    from ..models.macro_policy import POTION_MODULES

    named = [(n, p) for n, p in model.named_parameters() if p.requires_grad]
    tail = [i for i, (n, _) in enumerate(named) if n.split(".")[0] in POTION_MODULES]
    if not tail:
        return [p for _, p in named]
    if tail != list(range(len(named) - len(tail), len(named))):
        raise ValueError("药水取舍支路的参数不在最后：参数注册顺序不对")
    head = [p for _, p in named[:tail[0]]]
    return [{"params": head}, {"params": [p for _, p in named[tail[0]:]], "lr": lr * potion_mult, "lr_mult": potion_mult, "potion": True}]


def make_opt(model, lr, wd, potion_mult=1.0):
    import torch

    return torch.optim.AdamW(param_groups(model, lr, potion_mult), lr=lr, weight_decay=wd)


def regroup_optim_state(sd: dict, opt) -> dict:
    """优化器状态的分组换成 opt 当前的分组（参数总数相同、先后次序不变；参数下标与各参数的动量 / 步数原样保留）。
    各组的超参取原状态第 0 组的，再补上 opt 当前组上的 potion / lr_mult 标记（lr 由 load_optim 随后设回）。"""
    flat = [i for g in sd["param_groups"] for i in g["params"]]
    sizes = [len(g["params"]) for g in opt.param_groups]
    if len(flat) != sum(sizes):
        raise ValueError(f"优化器状态的参数个数 {len(flat)} 与模型 {sum(sizes)} 对不上")
    hp = {k: v for k, v in sd["param_groups"][0].items() if k not in ("params", "potion", "lr_mult")}
    groups, o = [], 0
    for g, n in zip(opt.param_groups, sizes):
        ng = dict(hp, params=flat[o:o + n])
        for k in ("potion", "lr_mult"):
            if k in g:
                ng[k] = g[k]
        groups.append(ng)
        o += n
    return {"state": sd["state"], "param_groups": groups}


def load_optim(opt, path, lr, wd, potion_mult=None):
    """接上检查点的优化器状态（Adam 动量与步数），再把每个 param_group 的 lr / weight_decay 设回本次给的值
    （load_state_dict 会把旧检查点里的 lr / weight_decay 一起写回，不设回的话命令行 --lr / --wd 不生效）。
    药水取舍组（potion=True）的 lr = lr × potion_mult（None = 用组上记的 lr_mult）。保存时的分组与 opt 不同
    （例如升级前一组、升级后两组）时先按参数次序换组（regroup_optim_state）。
    返回检查点里原来的 (lr, weight_decay)；没有状态文件时返回 None。形状对不上时照旧抛异常，由调用方决定。"""
    import torch

    if not os.path.exists(path):
        return None
    sd = torch.load(path)
    if len(sd["param_groups"]) != len(opt.param_groups):
        sd = regroup_optim_state(sd, opt)
    opt.load_state_dict(sd)
    old = (opt.param_groups[0].get("lr"), opt.param_groups[0].get("weight_decay"))
    for g in opt.param_groups:
        m = 1.0
        if g.get("potion"):
            m = float(g.get("lr_mult", 1.0) if potion_mult is None else potion_mult)
            g["lr_mult"] = m
        g["lr"] = lr * m
        g["weight_decay"] = wd
    return old


def cmd_init(a):
    """模仿策略 → 热启动检查点：dominion 表加 12 种领域（新行置零）、加价值头（最后一层零初始化）、omni 改 boss_dom。"""
    from ..data.vocab import Vocab
    from ..models.macro_policy import extend_dominion, load_policy

    model, extra = load_policy(os.path.join(a.src, a.ckpt))
    vocab = Vocab.load(os.path.join(a.src, "policy_vocab.json"))
    card_value = json.load(open(os.path.join(a.src, "card_value.json")))
    new = extend_dominion(model, vocab, DOMINIONS)
    model.add_value_head()
    args0 = {k: (os.path.basename(v) if isinstance(v, str) and (os.path.isabs(v) or "/" in v) else v)
             for k, v in ((extra or {}).get("args") or {}).items()}      # 不把本机路径带进检查点
    extra = dict(extra or {}, args=args0, omni=OMNI, ppo_init=os.path.basename(os.path.normpath(a.src)) + "/" + a.ckpt, dominions_added=new)
    save_ckpt(a.out, model, vocab, card_value, extra)
    log(f"热启动检查点 → {a.out}；新增领域 {len(new)} 种；n_dominion = {vocab.size('dominion')}")


OMNI_V2 = "boss_dom_elite"


def expand_optim_state(old_sd: dict, n_old: int, n_new: int, n_tail: int = 0) -> dict:
    """旧优化器状态 → 新模型（新参数都注册在原有参数之后、原有参数形状不变）：原有参数的动量与步数原样保留，
    新参数没有状态（AdamW 第一次见到梯度时从 0 起，偏差修正按它自己的步数）。
    n_tail > 0：最后 n_tail 个参数（药水取舍支路）单独成第 1 组（potion=True、lr_mult 1，见 param_groups）。
    旧状态可以已经分了组（参数次序不变，先拉平）。"""
    groups = old_sd["param_groups"]
    old_ids = [i for g in groups for i in g["params"]]
    if len(old_ids) != n_old:
        raise ValueError(f"优化器状态的参数个数 {[len(g['params']) for g in groups]} 与旧模型 {n_old} 对不上")
    g = {k: v for k, v in groups[0].items() if k not in ("potion", "lr_mult")}
    ids = old_ids + list(range(max(old_ids) + 1, max(old_ids) + 1 + n_new - n_old))
    if not n_tail:
        return {"state": dict(old_sd["state"]), "param_groups": [dict(g, params=ids)]}
    return {"state": dict(old_sd["state"]),
            "param_groups": [dict(g, params=ids[:n_new - n_tail]), dict(g, params=ids[n_new - n_tail:], lr_mult=1.0, potion=True)]}


def resolve_groups(omni, groups=None) -> list[str]:
    """要开的 v3 旁路组：--groups（逗号分隔或列表）优先，否则按全知模式的缺省（SIDE_GROUPS_BY_MODE；不在表里 = 不开）。
    返回按 SIDE_GROUPS 固定顺序排好的列表。"""
    from ..models.macro_features import SIDE_GROUPS, SIDE_GROUPS_BY_MODE

    if groups:
        gs = [x.strip() for x in (groups.split(",") if isinstance(groups, str) else groups) if x.strip()]
        bad = [g for g in gs if g not in SIDE_GROUPS]
        if bad:
            raise SystemExit(f"不认识的旁路组 {bad}（可选 {list(SIDE_GROUPS)}）")
    else:
        gs = SIDE_GROUPS_BY_MODE.get(omni, ())
    return [g for g in SIDE_GROUPS if g in gs]


def resolve_groups4(omni, groups4=None) -> list[str]:
    """要开的 v4 组：--groups4 优先，否则按全知模式缺省（V4_GROUPS_BY_MODE）。按 V4_GROUPS 固定顺序返回。"""
    from ..models.macro_features import V4_GROUPS_BY_MODE
    from ..models.macro_policy import V4_GROUPS

    if groups4:
        gs = [x.strip() for x in (groups4.split(",") if isinstance(groups4, str) else groups4) if x.strip()]
        bad = [g for g in gs if g not in V4_GROUPS]
        if bad:
            raise SystemExit(f"不认识的 v4 组 {bad}（可选 {list(V4_GROUPS)}）")
    else:
        gs = V4_GROUPS_BY_MODE.get(omni, ())
    return [g for g in V4_GROUPS if g in gs]


def upgrade_ckpt(src, out, omni=OMNI_V2, option_keys=None, groups=None, groups4=None, potion=False, potion_round0=None):
    """旧检查点目录 → 新输入结构的检查点目录。返回报告 dict。缺什么补什么，新支路全部零初始化（升级前后输出逐位相同）：
    - feat_ver 1 → 词表加 a_optkey 表（选项键，data/event_option_keys.json）、模型加 v2 候选动作支路；
    - 目标 omni 在 ELITE_SIDE_MODES（boss_dom_elite / boss_dom_elite_ahead）而模型还没有精英旁路 → 加精英旁路；
    - 升到 v3 时先加候选牌附魔 / 苦难嵌入（词表加 cand_ench / cand_affl 两张小表），再加旁路组；
    - v3 旁路组（resolve_groups：--groups 或模式缺省；boss_dom_elite_omni = 五组全开）里模型还没有的 → 逐组加，
      ancient 组另在词表加 omni_ancient 表；有任何 v3 组时 feat_ver 记 3，否则记 2。
      已有 v3 组时只能往 SIDE_GROUPS 顺序的后面加（参数注册顺序要与构造函数一致，优化器状态才对得上），否则报错；
    - v4 组（resolve_groups4：--groups4 或模式缺省；boss_dom_elite_omni4 = 六组全开）里模型还没有的 → 逐组加（注册在 v3 参数之后，
      已有 v4 组时同样只能往后加、且之后不能再加 v3 组）；pk_map 另在词表加 peek_room 表；有任何 v4 组时 feat_ver 记 4；
    - extra 记 feat_ver、omni、upgraded_from、omni_before（多次升级时 upgraded_from / omni_before 记最近一次的来源）；
    - potion=True：奖励界面的药水取舍（词表 a_kind 表末尾加 POTION_ACTION_KINDS、模型加零初始化的 add_potion_swap 支路，
      注册在所有参数之后）；extra 记 potion_swap=1、potion_bc=0（还没热启动：采样端照旧交给底座的稀有度规则，见 rl/potion_bc.py）、
      potion_round0（从第几轮起训这类决策；退火的学习率倍数与老师 KL 按它算，None = 第一次 run 时记成当轮）；
    - optim.pt：原有参数的状态原样保留、新参数无状态（expand_optim_state；药水取舍支路单独成第 1 组）；旧目录没有 optim.pt 就不写。
    什么都不用加（目标结构与现有相同）时报错退出。"""
    import torch

    from ..models.macro_features import ANCIENTS, ELITE_SIDE_MODES, OMNI_SLOTS, SIDE_GROUPS
    from ..models.macro_policy import POTION_MODULES, V4_GROUPS
    from ..models.peek_features import PEEK_ROOMS
    from ..models.policy_features import CAND_AFFLICTIONS, CAND_ENCHANTMENTS, FEAT_VER, FEAT_VER_ELITE, FEAT_VER_V3, load_option_keys

    model, vocab, card_value, extra = load_ckpt(src)
    fv_old = int((extra or {}).get("feat_ver", 1))
    if omni not in OMNI_SLOTS:
        raise SystemExit(f"不认识的全知模式 {omni}")
    n_old = sum(1 for p in model.parameters() if p.requires_grad)
    added, n_keys = [], None
    if fv_old < 2:
        keys = load_option_keys(option_keys)
        n_keys = len(keys)
        vocab.tables["a_optkey"] = ["<PAD>", "<UNK>"] + keys
        vocab.index["a_optkey"] = {t: i for i, t in enumerate(vocab.tables["a_optkey"])}
        model.add_inputs2(vocab.size("a_optkey"))
        added.append("inputs2")
    if omni in ELITE_SIDE_MODES and not model.pcfg.elite_side:
        model.add_elite_side()
        added.append("elite_side")
    have = [g for g in SIDE_GROUPS if model.side_on(g)]
    # 只加药水取舍（全知模式不变、没另给组）：旁路组保持检查点现有的（模式缺省可能比当年升级时选的子集多）
    keep_groups = potion and omni == (extra or {}).get("omni") and not groups and not groups4
    want = have if keep_groups else resolve_groups(omni, groups)
    new_g = [g for g in want if g not in have]
    if want and not model.pcfg.n_cand_ench:
        # v3 的候选牌附魔 / 苦难嵌入：参数注册在旁路组之前，所以只能在还没有旁路组时加
        if have:
            raise SystemExit(f"已有旁路组 {have} 但没有候选牌附魔嵌入：参数顺序会对不上，请从 v2 检查点重新升级")
        for tab, lst in (("cand_ench", CAND_ENCHANTMENTS), ("cand_affl", CAND_AFFLICTIONS)):
            vocab.tables[tab] = ["<PAD>", "<UNK>"] + list(lst)
            vocab.index[tab] = {t: i for i, t in enumerate(vocab.tables[tab])}
        model.add_cand_mods(vocab.size("cand_ench"), vocab.size("cand_affl"))
        added.append("cand_mods")
    order = list(SIDE_GROUPS)
    have4 = [g for g in V4_GROUPS if model.v4_on(g)]
    if new_g and have4:
        raise SystemExit(f"已有 v4 组 {have4}，不能再加 v3 组 {new_g}（参数顺序会对不上），请从 v3 检查点重新升级")
    if new_g and have and min(order.index(g) for g in new_g) < max(order.index(g) for g in have):
        raise SystemExit(f"已有旁路组 {have}，要加的 {new_g} 排在它们前面：参数顺序会和构造函数对不上，请从更早的检查点一次升级")
    for g in new_g:
        n_anc = 0
        if g == "ancient":
            vocab.tables["omni_ancient"] = ["<PAD>", "<UNK>"] + list(ANCIENTS)
            vocab.index["omni_ancient"] = {t: i for i, t in enumerate(vocab.tables["omni_ancient"])}
            n_anc = vocab.size("omni_ancient")
        model.add_side(g, n_ancient=n_anc)
        added.append(g)
    want4 = have4 if keep_groups else resolve_groups4(omni, groups4)
    new4 = [g for g in want4 if g not in have4]
    order4 = list(V4_GROUPS)
    if new4 and have4 and min(order4.index(g) for g in new4) < max(order4.index(g) for g in have4):
        raise SystemExit(f"已有 v4 组 {have4}，要加的 {new4} 排在它们前面：参数顺序会对不上，请从 v3 检查点一次升级")
    for g in new4:
        n_room = 0
        if g == "pk_map":
            vocab.tables["peek_room"] = ["<PAD>", "<UNK>"] + list(PEEK_ROOMS)
            vocab.index["peek_room"] = {t: i for i, t in enumerate(vocab.tables["peek_room"])}
            n_room = vocab.size("peek_room")
        if g == "anc_opt" and not (model.pcfg.n_ancient and model.pcfg.n_a_optkey):
            raise SystemExit("anc_opt 组要先有 v3 的 ancient 组（omni_ancient 表）与 v2 的选项键表")
        model.add_v4(g, n_peek_room=n_room)
        added.append(g)
    n_tail = 0
    if potion and not model.pcfg.potion_swap:
        from ..models.policy_features import POTION_ACTION_KINDS
        tab = vocab.tables["a_kind"]
        if len(tab) != model.pcfg.n_a_kind or any(k in tab for k in POTION_ACTION_KINDS):
            raise SystemExit(f"a_kind 表（{len(tab)} 行）与模型（{model.pcfg.n_a_kind}）对不上，或已有药水取舍的种类")
        tab.extend(POTION_ACTION_KINDS)
        vocab.index["a_kind"] = {t: i for i, t in enumerate(tab)}
        model.add_potion_swap(1 + len(POTION_ACTION_KINDS))
        added.append("potion_swap")
        n_tail = sum(1 for n, p in model.named_parameters() if p.requires_grad and n.split(".")[0] in POTION_MODULES)
    elif model.pcfg.potion_swap and (new_g or new4 or "inputs2" in added or "elite_side" in added or "cand_mods" in added):
        raise SystemExit("已有药水取舍支路（注册在最后），不能再加别的输入支路：请从加药水之前的检查点升级")
    if not added:
        raise SystemExit(f"{src} 已经是策略输入 v{fv_old}（omni={(extra or {}).get('omni')}），升到 omni={omni} 不用再加支路")
    groups_now = [g for g in SIDE_GROUPS if model.side_on(g)]
    groups4_now = [g for g in V4_GROUPS if model.v4_on(g)]
    fv_new = FEAT_VER if groups4_now else (FEAT_VER_V3 if groups_now else max(fv_old, FEAT_VER_ELITE))
    n_new = sum(1 for p in model.parameters() if p.requires_grad)
    extra = dict(extra or {}, feat_ver=fv_new, omni=omni, upgraded_from=os.path.basename(os.path.normpath(src)),
                 omni_before=(extra or {}).get("omni", OMNI))
    if groups_now:
        extra["side_groups"] = groups_now
    if groups4_now:
        extra["v4_groups"] = groups4_now
    if "potion_swap" in added:
        extra.update(potion_swap=1, potion_bc=0)
        if potion_round0 is not None:
            extra["potion_round0"] = int(potion_round0)
    save_ckpt(out, model, vocab, card_value, extra)
    rep = {"from": os.path.basename(os.path.normpath(src)), "feat_ver_before": fv_old, "feat_ver": fv_new, "omni": omni,
           "added": added, "side_groups": groups_now, "v4_groups": groups4_now, "n_optkey": n_keys, "params_old": n_old,
           "params_new": n_new, "optim": None}
    op = os.path.join(src, "optim.pt")
    if os.path.exists(op):
        sd = expand_optim_state(torch.load(op, map_location="cpu"), n_old, n_new, n_tail)
        opt = make_opt(model, 1e-4, 0.0)
        opt.load_state_dict(sd)              # 形状核对：对不上就在这里报错
        torch.save(opt.state_dict(), os.path.join(out, "optim.pt"))
        rep["optim"] = (f"expanded {n_old} -> {n_new}（原有参数状态保留 {len(sd['state'])} 个，新参数无状态"
                        + (f"；药水取舍 {n_tail} 个参数单独成组" if n_tail else "") + "）")
    return rep


def _upgrade_omni(a, ckpt_dir):
    """--omni 没给时：只加药水取舍（--potion-swap）就沿用检查点现有的全知模式，否则按以前的缺省 boss_dom_elite。"""
    if a.omni:
        return a.omni
    if getattr(a, "potion_swap", False):
        with open(os.path.join(ckpt_dir, "policy.json")) as f:
            return json.load(f).get("omni", OMNI)
    return OMNI_V2


def cmd_upgrade(a):
    potion = bool(getattr(a, "potion_swap", False))
    if a.run_dir:
        # 就地：把训练目录当前检查点升级成 <ckpt>-v<新版本>，state.json 指过去（原文件备份成 state.json.bak-v<旧版本>）。
        # 只加药水取舍时新目录叫 <ckpt>-v5、备份叫 state.json.bak-potion，并把 state 的 next_round 记成 potion_round0
        from ..models.policy_features import FEAT_VER, FEAT_VER_ELITE, FEAT_VER_V3

        sp = os.path.join(a.run_dir, "state.json")
        state = json.load(open(sp))
        src = os.path.join(a.run_dir, state["ckpt"])
        omni = _upgrade_omni(a, src)
        g4 = getattr(a, "groups4", None)
        fv_to = (FEAT_VER if resolve_groups4(omni, g4) else
                 FEAT_VER_V3 if resolve_groups(omni, getattr(a, "groups", None)) else FEAT_VER_ELITE)
        dst_rel = state["ckpt"].rstrip("/") + ("-v5" if potion else f"-v{fv_to}")
        if os.path.exists(os.path.join(a.run_dir, dst_rel)):
            raise SystemExit(f"{dst_rel} 已经存在，不覆盖")
        rep = upgrade_ckpt(src, os.path.join(a.run_dir, dst_rel), omni, a.option_keys, getattr(a, "groups", None), g4,
                           potion=potion, potion_round0=state.get("next_round") if potion else None)
        shutil.copy(sp, sp + (".bak-potion" if potion else f".bak-v{rep['feat_ver_before']}"))
        state["ckpt"] = dst_rel
        up = {"from": os.path.basename(src), "to": dst_rel, "feat_ver": rep["feat_ver"], "omni": rep["omni"],
              "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        if potion:
            up["potion_swap"] = 1
        state.setdefault("upgrades", []).append(up)
        json.dump(state, open(sp + ".tmp", "w"), indent=1)
        os.replace(sp + ".tmp", sp)
        rep["run_dir_ckpt"] = dst_rel
    else:
        if not a.src or not a.out:
            raise SystemExit("upgrade 要 --from 与 --out（或 --run-dir）")
        rep = upgrade_ckpt(a.src, a.out, _upgrade_omni(a, a.src), a.option_keys, getattr(a, "groups", None),
                           getattr(a, "groups4", None), potion=potion)
    log("升级完成：" + json.dumps(rep, ensure_ascii=False))


# ---------------------------------------------------------------- 学习端

def encode_games(paths, model_vocab, cat, raw_cat, card_value, feat_ver=1, procs=1):
    """训练局文件 → (items, per_game)；items 每个策略步一条（状态、候选、所选下标、采样端对数概率、局号）。
    编码与采样端同一个函数（policy_features.encode_policy_step），feat_ver 取检查点 extra 里的策略输入版本。
    procs > 1：分块多进程编码（ppo_fast.encode_games_mp；items / games / 牌键表与单进程逐位相同）。"""
    from ..models.macro_features import CardTable
    from ..search.scoring import Cat, apply_valuation_dict
    from .ppo_fast import encode_chunk, encode_games_mp

    if procs > 1 and len(paths) > 1:
        return encode_games_mp(paths, model_vocab, raw_cat, card_value, feat_ver, procs)
    scat = Cat(raw_cat)
    acat = apply_valuation_dict(Cat(raw_cat), card_value)
    table = CardTable()
    items, games = encode_chunk(0, paths, model_vocab, cat, scat, acat, feat_ver, table)
    return items, games, table


def forward_all(model, items, ctab, omni_ids, bs=256, store=None):
    """store（ppo_fast.StepStore）给了就从整轮预补齐的数组取批（逐位相同），否则逐批 batch_of。"""
    import torch

    from ..train.train_macro_policy import batch_of

    lps, vals = [], []
    model.eval()
    with torch.no_grad():
        for i in range(0, len(items) if store is None else store.n, bs):
            if store is not None:
                from .ppo_fast import eval_chunk
                lp, v = eval_chunk(model, store, i, bs)
                lps.append(lp)
                vals.append(v)
                continue
            it = items[i:i + bs]
            o = model(batch_of(it, ctab, omni_ids, "cpu"))
            idx = torch.tensor([x["chosen"] for x in it])
            lps.append(o["logp"].gather(1, idx[:, None]).squeeze(1).numpy())
            vals.append(o["value"].numpy())
    return np.concatenate(lps), np.concatenate(vals)


def ppo_update(model, opt, items, games, ctab, omni_ids, a, timing=None):
    """一轮 PPO 更新。提速开关（a 上没有的按缺省）：
    - a.prebatch（缺省 True）：整轮预补齐一次（ppo_fast.StepStore），每个小批只做索引裁剪；与逐批 batch_of 逐位相同；
    - a.update_procs（缺省 1 = 关）：> 1 时数据并行（ppo_fast.DataParallel；数学上同一个梯度，数值不逐位相同，见该模块说明）。
    timing：给一个 dict 就往里写各阶段耗时（秒）。"""
    import torch

    tm = timing if timing is not None else {}
    t0 = time.perf_counter()
    W = max(1, int(getattr(a, "update_procs", 1) or 1))
    from .ppo_fast import teacher_masks
    if W > 1 and float(getattr(a, "potion_kl_now", 0.0) or 0.0) > 0 and (teacher_masks(items) > 0).any():
        raise SystemExit("药水取舍的老师 KL 只在单进程更新里实现：去掉 --update-procs，或 --potion-kl-rounds 0")
    prebatch = getattr(a, "prebatch", True) or W > 1
    store = dp = None
    th0 = torch.get_num_threads()
    if prebatch and len(items):
        from .ppo_fast import StepStore
        store = StepStore.build(items, ctab, omni_ids)
    tm["prebatch_s"] = time.perf_counter() - t0
    if W > 1 and len(items):
        from .ppo_fast import DataParallel
        dp = DataParallel(model, store, W, torch.get_num_threads(), int(a.seed))
        tm["dp_start_s"] = time.perf_counter() - t0 - tm["prebatch_s"]
    try:
        return _ppo_update(model, opt, items, games, ctab, omni_ids, a, store, dp, tm)
    finally:
        if dp is not None:
            dp.close(th0)


def _ppo_update(model, opt, items, games, ctab, omni_ids, a, store, dp, tm):
    import torch

    from ..train.train_macro_policy import batch_of
    from .ppo import explained_variance, gae, kl_window_stop, ppo_losses

    t0 = time.perf_counter()
    lp_now, v_old = dp.forward_all() if dp is not None else forward_all(model, items, ctab, omni_ids, store=store)
    tm["forward_all_s"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    lp_old = np.array([x["logp_old"] for x in items])
    lp_err = float(np.abs(lp_now - lp_old).max()) if len(items) else 0.0
    adv = np.zeros(len(items))
    ret = np.zeros(len(items))
    for g in games:
        r = np.array([items[i]["r"] for i in range(g["lo"], g["hi"])])
        ad, rt = gae(r, v_old[g["lo"]:g["hi"]], 1.0, a.lam)
        adv[g["lo"]:g["hi"]] = ad
        ret[g["lo"]:g["hi"]] = rt
    if getattr(a, "seed_baseline", False):
        from .ppo import seed_baseline_offsets
        off = seed_baseline_offsets([g["seed"] for g in games], [g["ret"] for g in games], [v_old[g["lo"]] for g in games])
        for g, o in zip(games, off):
            adv[g["lo"]:g["hi"]] -= o
    ev = explained_variance(v_old, ret)
    stats = {"lp_parity_max_abs": lp_err, "explained_var": ev, "n_steps": len(items), "n_games": len(games),
             "early_stop_reason": None}
    rng = np.random.default_rng(a.seed)
    hist = []
    stop = False
    from .ppo_fast import teacher_masks
    teacher = teacher_masks(items)          # 老师选择的等价类位掩码（0 = 不是药水取舍步）
    kl_coef = float(getattr(a, "potion_kl_now", 0.0) or 0.0)
    n_pot = int((teacher > 0).sum())
    if n_pot:
        # 药水取舍步：采样所选落在老师等价类里的比例（更新后取最大的一致率在末尾补）
        ch = np.array([it["chosen"] for it in items], np.int64)[teacher > 0]
        stats["potion"] = {"n_steps": n_pot, "sampled_agree": float(np.mean((teacher[teacher > 0] >> ch) & 1)), "kl_coef": kl_coef}
    pkl = []
    tm["gae_s"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    model.train()
    for ep in range(a.epochs):
        perm = rng.permutation(len(items))
        kls = []
        for s0 in range(0, len(perm), a.minibatch):
            ix = perm[s0:s0 + a.minibatch]
            ad = torch.tensor(adv[ix], dtype=torch.float32)
            if a.norm_adv and len(ix) > 1:
                ad = (ad - ad.mean()) / (ad.std() + 1e-8)
            if dp is not None:
                opt.zero_grad()
                S = dp.step_grads(ix, ad, lp_old[ix], ret[ix], a.clip, a.vf_coef, a.ent_coef)
                h = {k: v / len(ix) for k, v in S.items()}
            else:
                if store is not None:
                    b = store.batch(ix)
                    chosen = torch.from_numpy(store.a["chosen"][ix])
                else:
                    it = [items[i] for i in ix]
                    b = batch_of(it, ctab, omni_ids, "cpu")
                    chosen = torch.tensor([x["chosen"] for x in it])
                o = model(b)
                L = ppo_losses(o["logp"], b["a_valid"], chosen,
                               torch.tensor(lp_old[ix], dtype=torch.float32), ad, torch.tensor(ret[ix], dtype=torch.float32),
                               o["value"], a.clip)
                loss = L["policy"] + a.vf_coef * L["value"] - a.ent_coef * L["entropy"]
                tix = teacher[ix]
                if kl_coef > 0 and (tix > 0).any():
                    m = torch.from_numpy(tix > 0)
                    kl = teacher_kl(o["logp"][m], b["a_valid"][m], teacher_bool(tix[tix > 0], o["logp"].shape[1]))
                    loss = loss + kl_coef * kl
                    pkl.append(float(kl.detach()))
                opt.zero_grad()
                loss.backward()
                h = {k: float(v.detach()) for k, v in L.items()}
            torch.nn.utils.clip_grad_norm_(model.parameters(), a.max_grad_norm)
            opt.step()
            hist.append(h)
            kls.append(h["approx_kl"])
            if kl_window_stop(kls, a.target_kl):     # 最近 10 个小批的均值（单个 256 样本的估计噪声太大）
                stop = True
                break
        if stop or (a.target_kl and np.mean(kls) > a.target_kl):
            stats["early_stop_epoch"] = ep
            stats["early_stop_reason"] = "window" if stop else "epoch_mean"
            break
    model.eval()
    tm["minibatch_loop_s"] = time.perf_counter() - t0
    for k in ("policy", "value", "entropy", "approx_kl", "approx_kl_k1", "clipfrac"):
        stats[k] = float(np.mean([h[k] for h in hist])) if hist else None
    stats["kl_batch_max"] = float(max(h["approx_kl"] for h in hist)) if hist else None
    stats["minibatches"] = len(hist)
    stats["adv_mean"], stats["adv_std"] = float(adv.mean()), float(adv.std())
    if n_pot:
        stats["potion"]["teacher_kl"] = float(np.mean(pkl)) if pkl else None
        if store is not None:
            stats["potion"]["argmax_agree"] = potion_argmax_agree(model, store, teacher)
    return stats


def teacher_bool(masks, M):
    """老师等价类位掩码 (B,) → 布尔张量 (B, M)。"""
    import torch

    from .ppo_fast import mask_bool

    return torch.from_numpy(mask_bool(masks, M))


def teacher_kl(logp, valid, t, eps=None):
    """KL(老师 ‖ 策略) 的均值。老师 = 稀有度规则的选择做标签平滑：1 − ε 在等价类里均分（policy_dataset.potion_equiv），
    合法候选均分 ε。logp / valid (B, M)；t：等价类布尔 (B, M)，或单个老师下标 (B,)（= 单元素类）。"""
    import torch

    from ..data.policy_dataset import POTION_SMOOTH

    eps = POTION_SMOOTH if eps is None else eps
    v = valid.to(logp.dtype)
    n = v.sum(-1, keepdim=True)
    if t.dim() == 1:
        t = torch.zeros_like(valid).scatter(1, t[:, None], True)
    tm = (t & valid).to(logp.dtype)
    q = eps * v / n + (1.0 - eps) * tm / tm.sum(-1, keepdim=True)
    lp = torch.where(valid, logp, torch.zeros_like(logp))
    lq = torch.where(q > 0, torch.log(q.clamp_min(1e-12)), torch.zeros_like(q))
    return (q * (lq - lp)).sum(-1).mean()


def potion_argmax_agree(model, store, teacher, bs=256):
    """更新后的模型在药水取舍步上取最大落在稀有度规则等价类里的比例。teacher：等价类位掩码（0 = 不是药水取舍步）。"""
    import torch

    ix = np.nonzero(teacher > 0)[0]
    if not len(ix):
        return None
    hit = 0
    model.eval()
    with torch.no_grad():
        for s0 in range(0, len(ix), bs):
            q = ix[s0:s0 + bs]
            lp = model(store.batch(q))["logp"]
            hit += int(((teacher[q] >> lp.argmax(-1).numpy()) & 1).sum())
    return hit / len(ix)


# ---------------------------------------------------------------- 统计

def summarize_games(gs):
    ok = [g for g in gs if not g.get("crash")]
    n = len(ok)
    if not n:
        return {"n": 0, "crash": len(gs)}
    from .ppo import progress_return
    fl = [49 if g["won"] else g["max_floor"] for g in ok]
    pot = {}
    if any("potion_steps" in g for g in ok):
        # 药水取舍（只有做这类决策的模型才有这几项）
        pot = {"potion_steps_per_game": float(np.mean([g.get("potion_steps", 0) for g in ok])),
               "potion_swaps_per_game": float(np.mean([g.get("potion_swaps", 0) for g in ok])),
               "potion_take_missing": int(sum(g.get("potion_take_missing", 0) for g in ok))}
    return {**pot, "n": n, "crash": len(gs) - n, "wins": sum(g["won"] for g in ok), "win": sum(g["won"] for g in ok) / n,
            "reach17": sum(f >= 17 for f in fl), "reach33": sum(f >= 33 for f in fl), "reach48": sum(f >= 48 for f in fl),
            "mean_floor49": float(np.mean(fl)),
            "mean_floor": float(np.mean([g["max_floor"] for g in ok])),
            "pass_act1": sum(g["max_act"] >= 2 for g in ok) / n, "pass_act2": sum(g["max_act"] >= 3 for g in ok) / n,
            "pass_act3a": sum(g["max_floor"] >= 49 or g["won"] for g in ok) / n,
            "mean_return": float(np.mean([progress_return(g["max_floor"], g["max_act"], g["won"]) for g in ok])),
            "wall_s_per_game": float(np.mean([g["wall_s"] for g in ok])),
            "mismatch_combats": int(sum(g.get("mismatch_combats", 0) for g in ok)),
            "solver_error_combats": int(sum(g.get("solver_error_combats", 0) for g in ok)),
            "over_budget_combats": int(sum(g.get("over_budget_combats", 0) for g in ok)),
            "errors": sum(1 for g in ok if g.get("error") or g.get("aborted")),
            "policy_steps_per_game": float(np.mean([g.get("policy_steps", 0) for g in ok]))}


# ---------------------------------------------------------------- 主循环

def guard_opts(a):
    """命令行 → rollout 的健壮性选项（旧 state.json 里的参数没有这两项时按缺省）。0 = 不设。"""
    b = getattr(a, "combat_budget_s", 0) or 0
    t = getattr(a, "call_timeout_s", 0) or 0
    return {"combat_budget_ms": int(b * 1000) or None, "call_timeout_s": float(t) or None}


# 新开关（--eval-every、--spot 等）取缺省值时不写进 state.json 的 args（与加这些开关之前的输出逐字相同）
NEW_RUN_DEFAULTS = {"eval_every": 1, "skip_final_eval": False, "train_seed_prefix": "DRT-DEFECT", "eval_seed_prefix": "DRV-DEFECT",
                    "spot": False, "chunk_s": 150.0, "chunk_games": 0, "spot_heartbeat_s": 30.0,
                    "potion_lr_mult": 10.0, "potion_boost_rounds": 5, "potion_kl_coef": 0.1, "potion_kl_rounds": 5}
UPDATE_ARG_KEYS = ("lr", "wd", "epochs", "minibatch", "clip", "lam", "vf_coef", "ent_coef", "target_kl", "max_grad_norm", "norm_adv",
                   "seed", "prebatch", "update_procs", "seed_baseline", "threads", "encode_procs", "catalog", "train_seed_prefix",
                   "potion_lr_mult", "potion_boost_rounds", "potion_kl_coef", "potion_kl_rounds")


def _round_jobs(a, k, eval_seeds):
    """第 k 轮的任务表与训练种子。--eval-every N：只有 k % N == 0 的轮带评测局（缺省 1 = 每轮都带）。"""
    G = max(1, a.seed_repeat)
    train_seeds = [f"{a.train_seed_prefix}-{k:03d}-{i:05d}" for i in range(1, a.games_per_round // G + 1)]
    ev = eval_seeds if k % max(1, a.eval_every) == 0 else []
    # 同一颗种子 G 遍：采样编号 0..G-1（NeuralPolicy 的随机数按采样编号独立）；遍与遍交错排进队列
    jobs = [(s, 1.0, True, j) for j in range(G) for s in train_seeds] + [(s, 0.0, False, 0) for s in ev]
    return jobs, train_seeds, ev, G


def _spot_rollout(a, k, tag, jobs, ckpt_rel, scratch, rp_kw, live, **rr_kw):
    """--spot 的采样：打开（或还原）这一轮的分块进度，只打还没落盘的局，返回 (按不中断时同一顺序排好的结果, guard 报告, RoundProgress)。"""
    from . import spot
    from .rollout import run_round, static_order

    fp = spot.fingerprint({"jobs": [spot.job_key(j) for j in jobs], "ckpt": ckpt_rel, "tag": tag, "mode": a.mode,
                           "peek": bool(getattr(a, "peek", False)), "presets": rr_kw.get("train_presets"),
                           "guard": rr_kw.get("guard_opts")})
    rp = spot.RoundProgress(a.out, tag, scratch, fp, chunk_s=a.chunk_s, chunk_games=a.chunk_games, log=log, **rp_kw)
    live[:] = [rp]
    done = rp.open()
    with rp.lock:                       # 心跳线程也在写清单
        rp.m["n_jobs"] = len(jobs)
    keys = [spot.job_key(j) for j in jobs]
    if not rp.rollout_done:
        todo = [j for j, kk in enumerate(keys) if kk not in done]
        rp.phase("rollout")
        gr = []
        if todo:
            if done:
                log(f"{tag}：{len(done)} 局已落盘，接着打剩下的 {len(todo)} 局")
            sub = [jobs[j] for j in todo]
            _, gd = run_round(sub, os.path.join(a.out, ckpt_rel, "policy"), scratch, a.procs, a.catalog,
                              on_done=lambda j, g: rp.add(keys[todo[j]], g), **rr_kw)
            if not gd["guard_ok"]:
                rp.flush()
                raise SystemExit("存档比对有差异，停下：" + "\n".join(gd["guard"]))
            gr = gd["guard"]
        rp.finish_rollout(gr)
        done = rp.results()
    else:
        log(f"{tag}：采样中断前已完成（{len(done)} 局），直接进学习端")
    missing = [kk for kk in keys if kk not in done]
    if missing:
        raise spot.SpotError(f"{tag}：还有 {len(missing)} 局没有结果（如 {missing[:3]}）")
    allr = [done[keys[j]] for j in static_order(len(jobs), a.procs)]
    guard = [ln for seg in rp.m.get("guard", []) for ln in (seg or [])]
    return allr, guard, rp


def _save_ckpt_spot(dst, *args):
    """--spot：先写 <dst>.tmp 再改名，任何时刻被杀都不会留下「目录在、文件不全」的检查点。"""
    from . import spot

    tmp = dst + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    save_ckpt(tmp, *args)
    spot.kill_point("ckpt_tmp_written")
    shutil.rmtree(dst, ignore_errors=True)
    os.replace(tmp, dst)


def _write_json_spot(p, obj):
    from . import spot
    spot.atomic_write_json(p, obj)


def potion_schedule(a, extra, k):
    """第 k 轮药水取舍组的 (学习率倍数, 老师 KL 系数)。没有药水取舍支路的检查点：(1, 0)。
    since = k − potion_round0（升级时记的起训轮；没记 = 本轮）：since < --potion-boost-rounds 时倍数 = --potion-lr-mult，否则 1；
    KL 系数 = --potion-kl-coef × max(0, 1 − since / --potion-kl-rounds)（线性衰减到 0；rounds ≤ 0 = 不加）。"""
    if not (extra or {}).get("potion_swap"):
        return 1.0, 0.0
    r0 = extra.get("potion_round0")
    since = max(0, k - (k if r0 is None else int(r0)))
    mult = float(getattr(a, "potion_lr_mult", 1.0)) if since < int(getattr(a, "potion_boost_rounds", 0)) else 1.0
    kr = int(getattr(a, "potion_kl_rounds", 0))
    kl = float(getattr(a, "potion_kl_coef", 0.0)) * max(0.0, 1.0 - since / kr) if kr > 0 else 0.0
    return mult, kl


def cmd_run(a):
    import torch

    torch.set_num_threads(a.threads)
    a.out, a.scratch = os.path.abspath(a.out), os.path.abspath(a.scratch)   # 外壳的工作目录不同：路径一律用绝对路径
    a.catalog = os.path.abspath(a.catalog) if a.catalog else None
    SPOT = bool(getattr(a, "spot", False))
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.scratch, exist_ok=True)
    state_p = os.path.join(a.out, "state.json")
    state = json.load(open(state_p)) if (a.resume and os.path.exists(state_p)) else None
    if state is None:
        if os.path.exists(os.path.join(a.out, "metrics.jsonl")) and not a.resume:
            raise SystemExit(f"{a.out} 里已有 metrics.jsonl：续跑请加 --resume，重来请换目录")
        ck0 = os.path.join(a.out, "ckpt", "r000")
        shutil.copytree(a.init, ck0, dirs_exist_ok=True)
        state = {"next_round": 0, "ckpt": "ckpt/r000",
                 "args": {k2: v for k2, v in vars(a).items() if not (k2 in NEW_RUN_DEFAULTS and v == NEW_RUN_DEFAULTS[k2])}}
        json.dump(state, open(state_p + ".tmp", "w"), indent=1)
        os.replace(state_p + ".tmp", state_p)
    log(f"从第 {state['next_round']} 轮开始（检查点 {state['ckpt']}）")
    eval_seeds = [f"{a.eval_seed_prefix}-{i:03d}" for i in range(1, a.eval_games + 1)]
    cat_path = a.catalog
    rp_kw = {"hb_s": a.spot_heartbeat_s} if SPOT else {}
    live = []          # --spot：当前轮的 RoundProgress（异常退出时停掉心跳线程）
    try:
        _run_loop(a, state, state_p, eval_seeds, cat_path, rp_kw, live, SPOT)
    finally:
        for rp in live:
            rp.close()


def _run_loop(a, state, state_p, eval_seeds, cat_path, rp_kw, live, SPOT):
    import torch

    from ..data import holdout
    from ..data.catalog import Catalog
    from ..models.macro_features import omni_slot_ids
    from .rollout import run_round

    if SPOT:
        from . import spot
    while state["next_round"] <= a.rounds:
        k = state["next_round"]
        if k == a.rounds:                 # 最后一轮更新之后：只评测最终策略（不采训练局、不更新）
            if state.get("final_eval_round") == k or not eval_seeds or a.skip_final_eval:
                break
            ckd = os.path.join(a.out, state["ckpt"])
            scratch = os.path.join(a.scratch, f"r{k:03d}-final")
            shutil.rmtree(scratch, ignore_errors=True)
            t0 = time.time()
            rr_kw = dict(mode=a.mode, recycle=a.recycle, dispatch=getattr(a, "dispatch", "static"),
                         peek=getattr(a, "peek", False), guard_opts=guard_opts(a))
            jobs = [(s, 0.0, False) for s in eval_seeds]
            rp = None
            if SPOT:
                tag = f"r{k:03d}-final"
                spot.clean_partials(a.out, tag)
                allr, guard_rep, rp = _spot_rollout(a, k, tag, jobs, state["ckpt"], scratch, rp_kw, live, **rr_kw)
                gd = {"guard_ok": True, "guard": guard_rep}
            else:
                allr, gd = run_round(jobs, os.path.join(ckd, "policy"), scratch, a.procs, a.catalog, **rr_kw)
            if not gd["guard_ok"]:
                raise SystemExit("存档比对有差异，停下：" + "\n".join(gd["guard"]))
            row = {"round": k, "ckpt_used": state["ckpt"], "train": None, "eval": summarize_games(allr), "update": None,
                   "t_rollout_s": round(time.time() - t0, 1), "final_eval": True, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
            if SPOT:
                sm = rp.summary()
                row["t_rollout_s"] = sm["t"].get("rollout", row["t_rollout_s"])
                row["n_interrupts"] = sm["n_interrupts"]
                row["spot"] = sm
            os.makedirs(os.path.join(a.out, "rounds"), exist_ok=True)
            rj = {"row": row, "eval_games": allr, "guard": gd["guard"]}
            if SPOT:
                _write_json_spot(os.path.join(a.out, "rounds", f"r{k:03d}-final.json"), rj)
                spot.atomic_append_jsonl(os.path.join(a.out, "metrics.jsonl"), row,
                                         lambda r: r.get("round") == k and bool(r.get("final_eval")))
            else:
                with open(os.path.join(a.out, "rounds", f"r{k:03d}-final.json"), "w") as f:
                    json.dump(rj, f, ensure_ascii=False)
                with open(os.path.join(a.out, "metrics.jsonl"), "a") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            state["final_eval_round"] = k
            json.dump(state, open(state_p + ".tmp", "w"), indent=1)
            os.replace(state_p + ".tmp", state_p)
            if SPOT:
                rp.remove()
            if not a.keep_scratch:
                shutil.rmtree(scratch, ignore_errors=True)
            log(f"最终策略评测：通关 {row['eval'].get('wins')}/{row['eval'].get('n')}、层 {row['eval'].get('mean_floor49')}")
            break
        ckd = os.path.join(a.out, state["ckpt"])
        prefix = os.path.join(ckd, "policy")
        scratch = os.path.join(a.scratch, f"r{k:03d}")
        shutil.rmtree(scratch, ignore_errors=True)      # 上次中断留下的半轮数据作废，这一轮重采（--spot 时从 partial/ 的块还原）
        jobs, train_seeds, ev_seeds, G = _round_jobs(a, k, eval_seeds)
        holdout.check(train_seeds, "ppo_pilot 训练种子")
        holdout.check_dev(train_seeds, "ppo_pilot 训练种子")
        # 评测局与训练局交错（评测局先排进队列前段，免得最后几个进程只剩长局）
        t0 = time.time()
        log(f"第 {k} 轮：采样 {len(train_seeds)} 局训练 + {len(ev_seeds)} 局评测，{a.procs} 个外壳")
        presets = {k2: v for k2, v in (("Elite", a.train_preset_elite), ("Boss", a.train_preset_boss)) if v}
        rr_kw = dict(mode=a.mode, recycle=a.recycle, train_presets=presets or None, dispatch=getattr(a, "dispatch", "static"),
                     peek=getattr(a, "peek", False), guard_opts=guard_opts(a))
        rp = None
        if SPOT:
            tag = f"r{k:03d}"
            spot.clean_partials(a.out, tag)
            allr, guard_rep, rp = _spot_rollout(a, k, tag, jobs, state["ckpt"], scratch, rp_kw, live, **rr_kw)
            gd = {"guard_ok": True, "guard": guard_rep}
        else:
            allr, gd = run_round(jobs, prefix, scratch, a.procs, cat_path, **rr_kw)
        t_roll = time.time() - t0
        if not gd["guard_ok"]:
            raise SystemExit("存档比对有差异，停下：" + "\n".join(gd["guard"]))
        n_crash = sum(1 for g in allr if g.get("crash"))
        if n_crash > 0.2 * len(allr):
            raise SystemExit(f"这一轮 {n_crash}/{len(allr)} 局崩溃（如 {next(g['crash'] for g in allr if g.get('crash'))}），停下")
        tr = [g for g in allr if g.get("tau") == 1.0]
        ev = [g for g in allr if g.get("tau") == 0.0]
        # 学习端
        t1 = time.time()
        if SPOT:
            rp.phase("encode")
            log(f"SPOT_PHASE encode r{k:03d}")
        model, vocab, card_value, extra = load_ckpt(ckd)
        cat_file = cat_path or os.path.join(scratch, "catalog.json")
        raw_cat = json.load(open(cat_file))
        cat = Catalog(raw_cat)
        paths = sorted(glob.glob(os.path.join(scratch, "games", f"{a.train_seed_prefix}-*.json.gz")))
        from .ppo_fast import auto_procs
        items, games, table = encode_games(paths, vocab, cat, raw_cat, card_value, int(extra.get("feat_ver", 1)),
                                           procs=auto_procs(getattr(a, "encode_procs", 1)))
        holdout.check_dev([g["seed"] for g in games], "ppo_pilot 训练局")
        ctab = table.arrays(cat, vocab)
        omni_ids = omni_slot_ids(vocab, extra.get("omni", OMNI))
        pmult, a.potion_kl_now = potion_schedule(a, extra, k)
        if model.pcfg.potion_swap and extra.get("potion_round0") is None:
            extra["potion_round0"] = k                 # 第一次训药水取舍的轮（存进这一轮写出的检查点，之后各轮按它算退火）
            pmult, a.potion_kl_now = potion_schedule(a, extra, k)
        opt = make_opt(model, a.lr, a.wd, pmult)
        op = os.path.join(ckd, "optim.pt")
        old_hp = None
        try:
            old_hp = load_optim(opt, op, a.lr, a.wd, potion_mult=pmult)
        except Exception as e:  # 形状对不上（例如热启动检查点没有优化器状态）就从头来
            opt = make_opt(model, a.lr, a.wd, pmult)
            log(f"优化器状态没接上：{e!r}")
        g0 = opt.param_groups[0]
        log(f"优化器：生效 lr {g0['lr']:g}、weight_decay {g0['weight_decay']:g}"
            + (f"（检查点里原为 lr {old_hp[0]:g}、weight_decay {old_hp[1]:g}）" if old_hp else "（无优化器状态，从头来）"))
        if model.pcfg.potion_swap:
            gp = next(g for g in opt.param_groups if g.get("potion"))
            n_st = sum(1 for p in gp["params"] if p in opt.state)
            log(f"药水取舍组：lr {gp['lr']:g}（×{gp['lr_mult']:g}）、{len(gp['params'])} 个参数（{n_st} 个有 Adam 状态）；"
                f"老师 KL 系数 {a.potion_kl_now:g}；从第 {extra['potion_round0']} 轮起训（本轮第 {k} 轮）")
        t_enc = time.time() - t1
        upd_tm = {}
        if SPOT:
            rp.phase("update")
            log(f"SPOT_PHASE update r{k:03d}")
            spot.kill_point("update_begin")
            torch.manual_seed(spot.round_torch_seed(a.seed, k))   # dropout 掩码只取决于（seed, 轮号），续跑与一口气跑完相同
        st = ppo_update(model, opt, items, games, ctab, omni_ids, a, timing=upd_tm)
        st["timing"] = {k: round(v, 2) for k, v in upd_tm.items()}
        t_upd = time.time() - t1 - t_enc
        nk = f"ckpt/r{k + 1:03d}"
        if SPOT:
            spot.kill_point("update_done")
            rp.phase("save")
            _save_ckpt_spot(os.path.join(a.out, nk), model, vocab, card_value, dict(extra, ppo_round=k + 1), opt)
            spot.kill_point("ckpt_saved")
        else:
            save_ckpt(os.path.join(a.out, nk), model, vocab, card_value, dict(extra, ppo_round=k + 1), opt)
        row = {"round": k, "ckpt_used": state["ckpt"], "train": summarize_games(tr), "eval": summarize_games(ev), "update": st,
               "train_presets": presets or "auto", "seed_repeat": G, "seed_baseline": bool(a.seed_baseline),
               "t_rollout_s": round(t_roll, 1), "t_encode_s": round(t_enc, 1), "t_update_s": round(t_upd, 1),
               "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        if not ev_seeds:
            row["eval"]["skipped"] = True          # --eval-every：这一轮没打评测局
        if SPOT:
            sm = rp.summary()
            row["t_rollout_s"] = sm["t"].get("rollout", 0.0)
            row["t_encode_s"] = sm["t"].get("encode", round(t_enc, 1))
            row["t_update_s"] = round(sm["t"].get("update", t_upd) + sm["t"].get("save", 0.0), 1)
            row["n_interrupts"] = sm["n_interrupts"]
            sm["update_args"] = {x: getattr(a, x, None) for x in UPDATE_ARG_KEYS}
            sm["this_segment"] = {"t_encode_s": round(t_enc, 1), "t_update_s": round(t_upd, 1)}
            row["spot"] = sm
        os.makedirs(os.path.join(a.out, "rounds"), exist_ok=True)
        rj = {"row": row, "train_games": tr, "eval_games": ev, "guard": gd["guard"]}
        if SPOT:
            _write_json_spot(os.path.join(a.out, "rounds", f"r{k:03d}.json"), rj)
            spot.kill_point("rounds_written")
            spot.atomic_append_jsonl(os.path.join(a.out, "metrics.jsonl"), row,
                                     lambda r: r.get("round") == k and not r.get("final_eval"))
            spot.kill_point("metrics_written")
        else:
            with open(os.path.join(a.out, "rounds", f"r{k:03d}.json"), "w") as f:
                json.dump(rj, f, ensure_ascii=False)
            with open(os.path.join(a.out, "metrics.jsonl"), "a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        old = state["ckpt"]
        state.update(next_round=k + 1, ckpt=nk)
        json.dump(state, open(state_p + ".tmp", "w"), indent=1)
        os.replace(state_p + ".tmp", state_p)
        if SPOT:
            spot.kill_point("state_written")
            rp.remove()
        # 只留最近两轮的检查点（r000 热启动另外留着）
        for d in sorted(glob.glob(os.path.join(a.out, "ckpt", "r*"))):
            b = os.path.basename(d)
            if b not in ("r000", os.path.basename(nk), os.path.basename(old)):
                shutil.rmtree(d, ignore_errors=True)
        if not a.keep_scratch:
            shutil.rmtree(scratch, ignore_errors=True)
        log(f"第 {k} 轮完成：训练通关 {row['train'].get('win')}、层 {row['train'].get('mean_floor')}；评测通关 {row['eval'].get('win')}、"
            f"层 {row['eval'].get('mean_floor')}；KL {st.get('approx_kl')}、熵 {st.get('entropy')}、对数概率最大误差 {st['lp_parity_max_abs']:.2e}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    i = sp.add_parser("init")
    i.add_argument("--from", dest="src", required=True)
    i.add_argument("--ckpt", default="policy.pt")
    i.add_argument("--out", required=True)
    u = sp.add_parser("upgrade", help="旧格式检查点 → 策略输入 v2 / v3（输出严格不变）")
    u.add_argument("--from", dest="src", default=None, help="旧检查点目录（policy.pt、policy_vocab.json、card_value.json[、optim.pt]）")
    u.add_argument("--out", default=None, help="新检查点目录")
    u.add_argument("--run-dir", default=None, help="就地升级一个 run 的小文件目录（state.json 指向的当前检查点），之后 run --resume")
    u.add_argument("--omni", default=None, help="升级后的全知模式（缺省 boss_dom_elite = boss_dom + 精英旁路 = v2；"
                   "boss_dom_elite_omni = 再加 v3 五组全知旁路 = v3；boss_dom_elite_ahead = v3 只开前方首领；boss_dom = 不开精英；"
                   "只给 --potion-swap 时缺省沿用检查点现有的模式）")
    u.add_argument("--potion-swap", action="store_true",
                   help="加奖励界面的药水取舍（零初始化，输出不变；之后要先 rl.potion_bc 热启动，采样端才把这类决策交给网络）")
    u.add_argument("--groups", default=None, help="v3 旁路组，逗号分隔（ahead,normal,relic,evq,ancient 的任意子集；缺省按 --omni）")
    u.add_argument("--groups4", default=None, help="v4 组，逗号分隔（pk_map,pk_rew,pk_ev,pk_sel,anc_opt,deck 的任意子集；缺省按 --omni，"
                   "boss_dom_elite_omni4 = 六组全开）")
    u.add_argument("--option-keys", default=None, help="选项键表文件（缺省 python/laplace/data/event_option_keys.json）")
    r = sp.add_parser("run")
    r.add_argument("--init", required=True, help="init 子命令的输出目录（第一次运行时复制进 OUT/ckpt/r000）")
    r.add_argument("--out", required=True, help="小文件：state / metrics / 检查点（续跑只依赖这里）")
    r.add_argument("--scratch", required=True, help="大文件：每轮的整局数据（每轮更新完清掉）")
    r.add_argument("--rounds", type=int, default=10)
    r.add_argument("--games-per-round", type=int, default=2000)
    r.add_argument("--eval-games", type=int, default=200)
    r.add_argument("--procs", type=int, default=3)
    r.add_argument("--recycle", type=int, default=25, help="每个外壳跑这么多局换新")
    r.add_argument("--dispatch", choices=("dynamic", "static"), default="dynamic",
                   help="采样派发：dynamic = 共享队列谁空闲谁领（评测局先发）；static = 原来的静态分片（退回用）")
    r.add_argument("--mode", default="Dread")
    r.add_argument("--catalog", default=None, help="静态目录文件（缺省由外壳导出到 scratch）")
    r.add_argument("--resume", action="store_true")
    r.add_argument("--peek", action="store_true", help="选路 / 事件的策略步先取外壳预看（策略输入 v4 要；缺省关，见 rl/rollout.py）")
    r.add_argument("--keep-scratch", action="store_true")
    r.add_argument("--threads", type=int, default=8, help="学习端 torch 线程数（--update-procs > 1 时是各进程合计）")
    r.add_argument("--encode-procs", type=int, default=0, help="编码训练局的进程数（0 = 自动 min(16, CPU 数)；1 = 单进程；结果与单进程逐位相同）")
    r.add_argument("--update-procs", type=int, default=1,
                   help="PPO 更新的数据并行进程数（缺省 1 = 关）。>1 时每个小批按长度排序切成这么多份并行算梯度：小批组成与损失不变，"
                        "但浮点求和顺序、补齐长度与 dropout 掩码变了，数值不再与单进程逐位相同")
    r.add_argument("--no-prebatch", dest="prebatch", action="store_false",
                   help="不做整轮预补齐、退回逐个小批 batch_of（结果逐位相同，只是慢一点；对账用）")
    r.add_argument("--lr", type=float, default=1e-4)
    r.add_argument("--wd", type=float, default=0.0)
    r.add_argument("--epochs", type=int, default=3)
    r.add_argument("--minibatch", type=int, default=256)
    r.add_argument("--clip", type=float, default=0.2)
    r.add_argument("--lam", type=float, default=0.95)
    r.add_argument("--vf-coef", type=float, default=0.5)
    r.add_argument("--ent-coef", type=float, default=0.02)
    r.add_argument("--target-kl", type=float, default=0.02)
    r.add_argument("--max-grad-norm", type=float, default=1.0)
    r.add_argument("--no-norm-adv", dest="norm_adv", action="store_false")
    r.add_argument("--seed", type=int, default=7)
    r.add_argument("--train-preset-elite", default=None, help="训练局的精英战改用这个求解预设（如 fast-w48-n20k；缺省 auto；评测局一律 auto）")
    r.add_argument("--train-preset-boss", default=None, help="训练局的首领战改用这个求解预设（缺省 auto）")
    r.add_argument("--seed-repeat", type=int, default=1, help="每颗训练种子打 G 遍（种子数 = games-per-round / G）")
    r.add_argument("--combat-budget-s", type=float, default=COMBAT_BUDGET_S,
                   help="单场战斗墙钟兜底（秒，0 = 不设）：超了之后新开的重解 / 接续段改用 fast-normal，战斗记 over_budget")
    r.add_argument("--call-timeout-s", type=float, default=CALL_TIMEOUT_S,
                   help="单次外壳请求墙钟上限（秒，0 = 不设）：超时杀掉外壳、这一局记崩溃、换新外壳")
    r.add_argument("--seed-baseline", action="store_true", help="同种子多遍时，优势减去只依赖种子的修正量（公式见 rl/ppo.seed_baseline_offsets）")
    r.add_argument("--eval-every", type=int, default=1,
                   help="只在轮号 k %% N == 0 的轮打评测局（缺省 1 = 每轮都打）；最后一轮之后的最终评测照旧")
    r.add_argument("--skip-final-eval", action="store_true", help="跑到 --rounds 时不做最终评测（自检用）")
    r.add_argument("--train-seed-prefix", default="DRT-DEFECT", help="训练种子前缀（种子 = <前缀>-<轮>-<序号>；自检用 DRX-DEFECT）")
    r.add_argument("--eval-seed-prefix", default="DRV-DEFECT", help="评测种子前缀（种子 = <前缀>-<序号>）")
    r.add_argument("--spot", action="store_true",
                   help="轮内断点续跑（抢占式机器）：已完成的对局分块落盘到 OUT/partial/，被杀后还原 OUT 再 --resume 接着这一轮跑；"
                        "每轮更新前按（--seed, 轮号）设 torch 种子。见 rl/spot.py")
    r.add_argument("--chunk-s", type=float, default=150.0, help="--spot：攒够这么多秒就落一块（0 = 不按时间）")
    r.add_argument("--chunk-games", type=int, default=0, help="--spot：攒够这么多局就落一块（0 = 不按局数）")
    r.add_argument("--spot-heartbeat-s", type=float, default=30.0, help="--spot：阶段计时写进清单的间隔（秒）")
    # 奖励界面的药水取舍（只对 upgrade --potion-swap 过的检查点起作用；按 since = 轮号 − potion_round0 算，见 potion_schedule）
    r.add_argument("--potion-lr-mult", type=float, default=10.0, help="药水取舍组的学习率倍数（since < --potion-boost-rounds 时）")
    r.add_argument("--potion-boost-rounds", type=int, default=5, help="药水取舍组用 --potion-lr-mult 的轮数（之后倍数 1）")
    r.add_argument("--potion-kl-coef", type=float, default=0.1, help="药水取舍步对老师（稀有度规则，平滑标签）的 KL 系数起点")
    r.add_argument("--potion-kl-rounds", type=int, default=5, help="老师 KL 系数线性衰减到 0 所用的轮数（≤ 0 = 不加）")
    a = ap.parse_args(argv)
    {"init": cmd_init, "run": cmd_run, "upgrade": cmd_upgrade}[a.cmd](a)


if __name__ == "__main__":
    main()
