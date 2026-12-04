"""策略输入 v2 / v3 / v4 新支路的置零消融：把检查点里扩输入新增的支路分别置零，导出只评测用的变体检查点目录。

    python -m laplace.rl.ablate_inputs2 --ckpt <feat_ver 2 或 3 检查点目录> --out <输出根目录> [--only zero_ahead zero_v3 ...]

在输出根目录下写变体（每个都是完整检查点目录，可直接当 `ppo_pilot run --init` 用）：
- zero_all     检查点里有的扩输入支路（v2 + v3）全部置零
- zero_event   v2 事件选项支路：选项键嵌入 a_optkey + 选项名实体投影 ev_proj
- zero_map     v2 地图候选格下游走法支路 a_proj2
- zero_elite   v2 精英序列旁路 elite_proj
- zero_v3      v3 新增的全部置零（五组旁路 + 候选牌附魔嵌入；检查点里有几样置几样）
- zero_ahead   v3 前方首领 ahead_proj（两个槽位一起：第二幕首领 + 第三幕第一只首领）
- zero_normal  v3 本幕小怪 normal_proj
- zero_relic   v3 遗物袋队首 relic_proj
- zero_evq     v3 本幕事件队列 evq_emb（独立嵌入）
- zero_ancient v3 下一幕先古之民 ancient_emb
- zero_cand    v3 候选牌附魔 / 苦难嵌入 a_ench_emb + a_affl_emb
- zero_v4      v4 新增的全部置零（检查点里有几组置几组）
- zero_pk_map  v4 选路候选预看（pk_room_emb、pk_evt_emb、pk_map_proj、pk_map_cont）
- zero_pk_rew  v4 战斗格战后奖励（pk_rew_proj、pk_rew_cont）
- zero_pk_ev   v4 事件 / 休息处选项选完之后（pk_ev_proj、pk_ev_cont）
- zero_pk_sel  v4 选牌候选选完之后（pk_sel_card、pk_sel_ench、pk_sel_proj、pk_sel_cont）
- zero_anc_opt v4 接下来那位先古之民与 3 个选项（anc_who_emb、anc_opt_emb、anc_rel_proj）
- zero_deck    v4 牌组结构统计 deck_proj
v3 / v4 各组检查点里没有就自动跳过那一臂（v2 检查点只导出 zero_all / zero_event / zero_map / zero_elite）。--only 只导出列出的变体。
（支路参数按模块名前缀取，前缀下的全部数组都置零；这几个模块都没有偏置，见 macro_policy.add_inputs2 / add_elite_side / add_side。）

policy.pt 与 policy.npz 同时改、改的是同一组数组；policy.json、policy_vocab.json、card_value.json 等其余文件原样复制；
optim.pt 不复制（只评测：`run --rounds 0` 不读优化器状态）。policy.pt 的 extra 另记 ablation = 变体名，目录里另写 ablation.json。
写完逐个回读核对：置零的数组全 0，其余数组与原检查点逐位相同，pt 与 npz 逐位一致。

只评测（不训练）的调用：
    python -m laplace.rl.ppo_pilot run --init <变体目录> --out <新目录> --scratch <目录> --rounds 0 --eval-games 200 ...
--rounds 0 时主循环第一轮就是「最后一轮之后」：只用 --init 的策略跑 DRV-DEFECT-001..N（tau=0）、metrics.jsonl 写一行 final_eval。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil

import numpy as np

BRANCHES = {
    "event": ("a_optkey.", "ev_proj."),
    "map": ("a_proj2.",),
    "elite": ("elite_proj.",),
    "ahead": ("ahead_proj.",),
    "normal": ("normal_proj.",),
    "relic": ("relic_proj.",),
    "evq": ("evq_emb.",),
    "ancient": ("ancient_emb.",),
    "cand": ("a_ench_emb.", "a_affl_emb."),
    "pk_map": ("pk_room_emb.", "pk_evt_emb.", "pk_map_proj.", "pk_map_cont."),
    "pk_rew": ("pk_rew_proj.", "pk_rew_cont."),
    "pk_ev": ("pk_ev_proj.", "pk_ev_cont."),
    "pk_sel": ("pk_sel_card.", "pk_sel_ench.", "pk_sel_proj.", "pk_sel_cont."),
    "anc_opt": ("anc_who_emb.", "anc_opt_emb.", "anc_rel_proj."),
    "deck": ("deck_proj.",),
}
V3_BRANCHES = ("ahead", "normal", "relic", "evq", "ancient", "cand")
V4_BRANCHES = ("pk_map", "pk_rew", "pk_ev", "pk_sel", "anc_opt", "deck")
VARIANTS = {
    "zero_all": ("event", "map", "elite") + V3_BRANCHES + V4_BRANCHES,
    "zero_event": ("event",),
    "zero_map": ("map",),
    "zero_elite": ("elite",),
    "zero_v3": V3_BRANCHES,
    **{f"zero_{b}": (b,) for b in V3_BRANCHES},
    "zero_v4": V4_BRANCHES,
    **{f"zero_{b}": (b,) for b in V4_BRANCHES},
}
# 检查点里可以没有的支路：缺了就跳过只含它们的变体（zero_all / zero_v3 / zero_v4 只置零检查点里有的支路）
OPTIONAL_BRANCHES = set(V3_BRANCHES) | set(V4_BRANCHES)
SKIP_FILES = {"policy.pt", "policy.npz", "optim.pt"}


def v2_new_param_names(ck) -> list[str]:
    """按代码定：同一 ocfg / pcfg 分别建「扩输入支路全关」与「检查点本身」的模型，状态字典多出来的键就是 v2 / v3 新增参数。"""
    from ..models.macro_oracle import MacroConfig
    from ..models.macro_policy import INPUT_PCFG_KEYS, MacroPolicyNet, PolicyConfig

    p_on = dict(ck["pcfg"])
    p_off = {k: v for k, v in p_on.items() if k not in INPUT_PCFG_KEYS}
    k_on = set(MacroPolicyNet(MacroConfig(**ck["ocfg"]), PolicyConfig(**p_on)).state_dict())
    k_off = set(MacroPolicyNet(MacroConfig(**ck["ocfg"]), PolicyConfig(**p_off)).state_dict())
    return sorted(k_on - k_off)


def branch_params(names, branch) -> list[str]:
    return [k for k in names if k.startswith(BRANCHES[branch])]


def rms(a) -> float:
    a = np.asarray(a, np.float64)
    return float(np.sqrt(np.mean(a * a))) if a.size else 0.0


def make_variant(src, dst, name, keys, ck, z):
    import torch

    os.makedirs(dst, exist_ok=True)
    for f in sorted(os.listdir(src)):
        p = os.path.join(src, f)
        if f in SKIP_FILES or not os.path.isfile(p):
            continue
        shutil.copy2(p, os.path.join(dst, f))
    state = {k: (torch.zeros_like(v) if k in keys else v) for k, v in ck["state"].items()}
    ck2 = dict(ck, state=state, extra=dict(ck.get("extra") or {}, ablation=name))
    torch.save(ck2, os.path.join(dst, "policy.pt"))
    np.savez(os.path.join(dst, "policy.npz"), **{k: (np.zeros_like(z[k]) if k in keys else z[k]) for k in z.files})
    with open(os.path.join(dst, "ablation.json"), "w") as f:
        json.dump({"variant": name, "branches": sorted({b for b in VARIANTS[name] if branch_params(sorted(keys), b)}),
                   "zeroed": sorted(keys),
                   "source": os.path.basename(os.path.normpath(src))}, f, ensure_ascii=False, indent=1)


def verify_variant(src_ck, src_z, dst, keys) -> dict:
    """回读：置零数组全 0；其余数组与原检查点逐位相同；pt 与 npz 逐位一致；pt / npz 键集合不变。"""
    import torch

    ck = torch.load(os.path.join(dst, "policy.pt"), map_location="cpu", weights_only=False)
    z = np.load(os.path.join(dst, "policy.npz"))
    bad = []
    if set(ck["state"]) != set(src_ck["state"]) or set(z.files) != set(src_z.files):
        bad.append("键集合变了")
    for k, v in ck["state"].items():
        a = v.detach().cpu().numpy()
        if k in keys:
            if a.any() or z[k].any():
                bad.append(f"{k} 没有全 0")
        else:
            if not np.array_equal(a, src_ck["state"][k].detach().cpu().numpy()):
                bad.append(f"{k}（pt）与原检查点不同")
            if not np.array_equal(z[k], src_z[k]):
                bad.append(f"{k}（npz）与原检查点不同")
        if a.dtype == z[k].dtype and not np.array_equal(a, z[k]):
            bad.append(f"{k} pt 与 npz 不一致")
        elif a.dtype != z[k].dtype and not np.array_equal(a.astype(np.float32), z[k]):
            bad.append(f"{k} pt 与 npz 不一致（换成 float32 后）")
    return {"ok": not bad, "problems": bad}


def ablate(ckpt, out, only=None) -> dict:
    """only：只导出这些变体（None = 全部）。"""
    import torch

    ck = torch.load(os.path.join(ckpt, "policy.pt"), map_location="cpu", weights_only=False)
    z = np.load(os.path.join(ckpt, "policy.npz"))
    zd = {k: z[k] for k in z.files}
    fv = int((ck.get("extra") or {}).get("feat_ver", 1))
    new = v2_new_param_names(ck)
    if fv < 2 or not new:
        raise SystemExit(f"{ckpt} 不是策略输入 v2 / v3 检查点（feat_ver={fv}、扩输入新增参数 {len(new)} 个），没有可置零的支路")
    if set(ck["state"]) != set(zd):
        raise SystemExit(f"policy.pt 与 policy.npz 的键不一致：{sorted(set(ck['state']) ^ set(zd))}")
    for k in ck["state"]:
        if not np.array_equal(ck["state"][k].detach().cpu().numpy().astype(np.float32), zd[k]):
            raise SystemExit(f"原检查点的 policy.pt 与 policy.npz 在 {k} 上不一致，先重新导出")
    rep = {"ckpt": os.path.basename(os.path.normpath(ckpt)), "feat_ver": fv, "v2_new_params": new,
           "already_zero_in_source": [k for k in new if not zd[k].any()], "branches": {}, "variants": {}}
    covered = set()
    for b in BRANCHES:
        ks = branch_params(new, b)
        covered |= set(ks)
        rep["branches"][b] = [{"name": k, "shape": list(zd[k].shape), "numel": int(zd[k].size), "rms_before": rms(zd[k])} for k in ks]
    rep["uncovered_v2_params"] = sorted(set(new) - covered)
    os.makedirs(out, exist_ok=True)
    if only:
        bad = sorted(set(only) - set(VARIANTS))
        if bad:
            raise SystemExit(f"不认识的变体 {bad}（可选 {sorted(VARIANTS)}）")
    rep["skipped_variants"] = {}
    for name, bs in VARIANTS.items():
        if only and name not in only:
            continue
        missing = [b for b in bs if not branch_params(new, b)]
        if missing and set(missing) <= OPTIONAL_BRANCHES and len(missing) == len(bs):
            rep["skipped_variants"][name] = f"检查点里没有支路 {missing}"
            continue
        if [b for b in missing if b not in OPTIONAL_BRANCHES]:
            raise SystemExit(f"{name}：支路 {[b for b in missing if b not in OPTIONAL_BRANCHES]} 在检查点里找不到参数")
        keys = set(k for b in bs for k in branch_params(new, b))
        dst = os.path.join(out, name)
        make_variant(ckpt, dst, name, keys, ck, z)
        chk = verify_variant(ck, z, dst, keys)
        rep["variants"][name] = {"zeroed": [{"name": k, "numel": int(zd[k].size), "rms_before": rms(zd[k])} for k in sorted(keys)],
                                 "numel_total": int(sum(zd[k].size for k in keys)), "verify": chk}
        if not chk["ok"]:
            raise SystemExit(f"{name} 回读核对失败：{chk['problems'][:5]}")
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(description="策略输入 v2 / v3 新支路置零消融：导出 zero_all / zero_event / zero_map / zero_elite / zero_v3 / v3 各组变体检查点")
    ap.add_argument("--ckpt", required=True, help="feat_ver 2 或 3 检查点目录（policy.pt、policy.npz、policy.json 等）")
    ap.add_argument("--out", required=True, help="输出根目录（下建各变体目录）")
    ap.add_argument("--only", nargs="+", default=None, help="只导出这些变体（如 --only zero_v3 zero_relic）")
    a = ap.parse_args(argv)
    rep = ablate(a.ckpt, a.out, a.only)
    print(f"源检查点 {rep['ckpt']}（feat_ver {rep['feat_ver']}）；扩输入新增参数 {len(rep['v2_new_params'])} 个：{rep['v2_new_params']}")
    if rep["already_zero_in_source"]:
        print(f"  其中源检查点里本来就全 0 的：{rep['already_zero_in_source']}")
    for name, v in rep["variants"].items():
        print(f"{name}：置零 {len(v['zeroed'])} 个数组、共 {v['numel_total']} 个元素；回读核对 {'通过' if v['verify']['ok'] else '失败'}")
        for x in v["zeroed"]:
            print(f"    {x['name']:<22} {x['numel']:>8} 个元素  置零前 RMS {x['rms_before']:.6g}")
    for name, why in rep["skipped_variants"].items():
        print(f"{name}：跳过（{why}）")
    print(f"没有被任何变体覆盖的扩输入新增参数：{rep['uncovered_v2_params'] or '无'}")
    with open(os.path.join(a.out, "ablation_report.json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
