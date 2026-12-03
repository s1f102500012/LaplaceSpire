"""PPO 试点总入口（恐惧模式故障机器人；策略头只管局外决策，战斗交给求解器）。

    # 一次性：从模仿策略做热启动检查点（加领域词表、价值头、omni=boss_dom）
    python -m laplace.rl.ppo_pilot init --from <policy-r1 训练目录> --ckpt policy.pt --catalog <catalog.json> --out <初始化目录>
    # 训练（可断点续跑）
    python -m laplace.rl.ppo_pilot run --init <初始化目录> --out <小文件目录> --scratch <大文件目录> \\
        --rounds 10 --games-per-round 2000 --eval-games 200 --procs 60 [--resume]

每轮：用当前策略（导出 npz，纯 NumPy 推理）采 N 局训练局（tau=1，种子 DRT-DEFECT-<轮>-<序号>）+ M 局评测局（tau=0，固定种子
DRV-DEFECT-001..M）→ 读训练局的策略步、按当前模型重新编码 → GAE（λ，折扣 1，只在策略步上）→ PPO 若干 epoch（近似 KL 超过阈值提前停）
→ 存检查点、导出 npz → 写 metrics.jsonl 一行 → 清掉 scratch 里这一轮的整局数据。

--out 只放小文件（state.json、metrics.jsonl、ckpt/最近两轮的 policy.pt 与导出、rounds/<轮>.json 每轮摘要）；--resume 只依赖 --out。
--scratch 放整局数据（每轮更新完清掉）。
"""
from __future__ import annotations

import argparse
import glob
import gzip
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


# ---------------------------------------------------------------- 学习端

def encode_games(paths, model_vocab, cat, raw_cat, card_value):
    """训练局文件 → (items, per_game)；items 每个策略步一条（状态、候选、所选下标、采样端对数概率、局号）。"""
    from ..models.macro_features import CardTable, encode_state
    from ..models.policy_features import action_features, fields_to_action
    from ..search.scoring import Cat, apply_valuation_dict, node_scores
    from .ppo import step_rewards

    scat = Cat(raw_cat)
    acat = apply_valuation_dict(Cat(raw_cat), card_value)
    table = CardTable()
    items, games = [], []
    for gi, p in enumerate(paths):
        with gzip.open(p, "rt") as f:
            g = json.load(f)
        rec = g.pop("steps_rec")
        if not rec:
            continue
        r = step_rewards([tuple(s["prog"]) for s in rec], (g["max_floor"], g["max_act"], g["won"]))
        start = len(items)
        for s, rt in zip(rec, r):
            obs = s["obs"]
            st = encode_state(obs, cat, model_vocab, table, source="beam", v0=node_scores(obs, scat))
            st["x_tel"] = np.asarray(s["tel"], np.float32)
            acts = [action_features(fields_to_action(f), obs, cat, model_vocab, table, acat) for f in s["fields"]]
            items.append({"state": st, "actions": acts, "chosen": int(s["chosen"]), "logp_old": float(s["logp"]), "r": float(rt),
                          "game": gi, "screen": s.get("screen")})
        games.append({"seed": g["seed"], "lo": start, "hi": len(items), "ret": float(r.sum())})
    return items, games, table


def forward_all(model, items, ctab, omni_ids, bs=256):
    import torch

    from ..train.train_macro_policy import batch_of

    lps, vals = [], []
    model.eval()
    with torch.no_grad():
        for i in range(0, len(items), bs):
            it = items[i:i + bs]
            o = model(batch_of(it, ctab, omni_ids, "cpu"))
            idx = torch.tensor([x["chosen"] for x in it])
            lps.append(o["logp"].gather(1, idx[:, None]).squeeze(1).numpy())
            vals.append(o["value"].numpy())
    return np.concatenate(lps), np.concatenate(vals)


def ppo_update(model, opt, items, games, ctab, omni_ids, a):
    import torch

    from ..train.train_macro_policy import batch_of
    from .ppo import explained_variance, gae, kl_window_stop, ppo_losses

    lp_now, v_old = forward_all(model, items, ctab, omni_ids)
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
    model.train()
    for ep in range(a.epochs):
        perm = rng.permutation(len(items))
        kls = []
        for s0 in range(0, len(perm), a.minibatch):
            ix = perm[s0:s0 + a.minibatch]
            it = [items[i] for i in ix]
            b = batch_of(it, ctab, omni_ids, "cpu")
            o = model(b)
            ad = torch.tensor(adv[ix], dtype=torch.float32)
            if a.norm_adv and len(ix) > 1:
                ad = (ad - ad.mean()) / (ad.std() + 1e-8)
            L = ppo_losses(o["logp"], b["a_valid"], torch.tensor([x["chosen"] for x in it]),
                           torch.tensor(lp_old[ix], dtype=torch.float32), ad, torch.tensor(ret[ix], dtype=torch.float32),
                           o["value"], a.clip)
            loss = L["policy"] + a.vf_coef * L["value"] - a.ent_coef * L["entropy"]
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), a.max_grad_norm)
            opt.step()
            hist.append({k: float(v.detach()) for k, v in L.items()})
            kls.append(float(L["approx_kl"]))
            if kl_window_stop(kls, a.target_kl):     # 最近 10 个小批的均值（单个 256 样本的估计噪声太大）
                stop = True
                break
        if stop or (a.target_kl and np.mean(kls) > a.target_kl):
            stats["early_stop_epoch"] = ep
            stats["early_stop_reason"] = "window" if stop else "epoch_mean"
            break
    model.eval()
    for k in ("policy", "value", "entropy", "approx_kl", "approx_kl_k1", "clipfrac"):
        stats[k] = float(np.mean([h[k] for h in hist])) if hist else None
    stats["kl_batch_max"] = float(max(h["approx_kl"] for h in hist)) if hist else None
    stats["minibatches"] = len(hist)
    stats["adv_mean"], stats["adv_std"] = float(adv.mean()), float(adv.std())
    return stats


# ---------------------------------------------------------------- 统计

def summarize_games(gs):
    ok = [g for g in gs if not g.get("crash")]
    n = len(ok)
    if not n:
        return {"n": 0, "crash": len(gs)}
    from .ppo import progress_return
    fl = [49 if g["won"] else g["max_floor"] for g in ok]
    return {"n": n, "crash": len(gs) - n, "wins": sum(g["won"] for g in ok), "win": sum(g["won"] for g in ok) / n,
            "reach17": sum(f >= 17 for f in fl), "reach33": sum(f >= 33 for f in fl), "reach48": sum(f >= 48 for f in fl),
            "mean_floor49": float(np.mean(fl)),
            "mean_floor": float(np.mean([g["max_floor"] for g in ok])),
            "pass_act1": sum(g["max_act"] >= 2 for g in ok) / n, "pass_act2": sum(g["max_act"] >= 3 for g in ok) / n,
            "pass_act3a": sum(g["max_floor"] >= 49 or g["won"] for g in ok) / n,
            "mean_return": float(np.mean([progress_return(g["max_floor"], g["max_act"], g["won"]) for g in ok])),
            "wall_s_per_game": float(np.mean([g["wall_s"] for g in ok])),
            "mismatch_combats": int(sum(g.get("mismatch_combats", 0) for g in ok)),
            "solver_error_combats": int(sum(g.get("solver_error_combats", 0) for g in ok)),
            "errors": sum(1 for g in ok if g.get("error") or g.get("aborted")),
            "policy_steps_per_game": float(np.mean([g.get("policy_steps", 0) for g in ok]))}


# ---------------------------------------------------------------- 主循环

def cmd_run(a):
    import torch

    from ..data import holdout
    from ..data.catalog import Catalog
    from ..models.macro_features import omni_slot_ids
    from .rollout import run_round

    torch.set_num_threads(a.threads)
    a.out, a.scratch = os.path.abspath(a.out), os.path.abspath(a.scratch)   # 外壳的工作目录不同：路径一律用绝对路径
    a.catalog = os.path.abspath(a.catalog) if a.catalog else None
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.scratch, exist_ok=True)
    state_p = os.path.join(a.out, "state.json")
    state = json.load(open(state_p)) if (a.resume and os.path.exists(state_p)) else None
    if state is None:
        if os.path.exists(os.path.join(a.out, "metrics.jsonl")) and not a.resume:
            raise SystemExit(f"{a.out} 里已有 metrics.jsonl：续跑请加 --resume，重来请换目录")
        ck0 = os.path.join(a.out, "ckpt", "r000")
        shutil.copytree(a.init, ck0, dirs_exist_ok=True)
        state = {"next_round": 0, "ckpt": "ckpt/r000", "args": vars(a)}
        json.dump(state, open(state_p, "w"), indent=1)
    log(f"从第 {state['next_round']} 轮开始（检查点 {state['ckpt']}）")
    eval_seeds = [f"DRV-DEFECT-{i:03d}" for i in range(1, a.eval_games + 1)]
    cat_path = a.catalog
    while state["next_round"] <= a.rounds:
        k = state["next_round"]
        if k == a.rounds:                 # 最后一轮更新之后：只评测最终策略（不采训练局、不更新）
            if state.get("final_eval_round") == k or not eval_seeds:
                break
            ckd = os.path.join(a.out, state["ckpt"])
            scratch = os.path.join(a.scratch, f"r{k:03d}-final")
            shutil.rmtree(scratch, ignore_errors=True)
            t0 = time.time()
            allr, gd = run_round([(s, 0.0, False) for s in eval_seeds], os.path.join(ckd, "policy"), scratch, a.procs, a.catalog,
                                 mode=a.mode, recycle=a.recycle, dispatch=getattr(a, "dispatch", "static"))
            if not gd["guard_ok"]:
                raise SystemExit("存档比对有差异，停下：" + "\n".join(gd["guard"]))
            row = {"round": k, "ckpt_used": state["ckpt"], "train": None, "eval": summarize_games(allr), "update": None,
                   "t_rollout_s": round(time.time() - t0, 1), "final_eval": True, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
            os.makedirs(os.path.join(a.out, "rounds"), exist_ok=True)
            with open(os.path.join(a.out, "rounds", f"r{k:03d}-final.json"), "w") as f:
                json.dump({"row": row, "eval_games": allr, "guard": gd["guard"]}, f, ensure_ascii=False)
            with open(os.path.join(a.out, "metrics.jsonl"), "a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            state["final_eval_round"] = k
            json.dump(state, open(state_p + ".tmp", "w"), indent=1)
            os.replace(state_p + ".tmp", state_p)
            if not a.keep_scratch:
                shutil.rmtree(scratch, ignore_errors=True)
            log(f"最终策略评测：通关 {row['eval'].get('wins')}/{row['eval'].get('n')}、层 {row['eval'].get('mean_floor49')}")
            break
        ckd = os.path.join(a.out, state["ckpt"])
        prefix = os.path.join(ckd, "policy")
        scratch = os.path.join(a.scratch, f"r{k:03d}")
        shutil.rmtree(scratch, ignore_errors=True)      # 上次中断留下的半轮数据作废，这一轮重采
        G = max(1, a.seed_repeat)
        train_seeds = [f"DRT-DEFECT-{k:03d}-{i:05d}" for i in range(1, a.games_per_round // G + 1)]
        holdout.check(train_seeds, "ppo_pilot 训练种子")
        holdout.check_dev(train_seeds, "ppo_pilot 训练种子")
        # 同一颗种子 G 遍：采样编号 0..G-1（NeuralPolicy 的随机数按采样编号独立）；遍与遍交错排进队列
        jobs = [(s, 1.0, True, j) for j in range(G) for s in train_seeds] + [(s, 0.0, False, 0) for s in eval_seeds]
        # 评测局与训练局交错（评测局先排进队列前段，免得最后几个进程只剩长局）
        t0 = time.time()
        log(f"第 {k} 轮：采样 {len(train_seeds)} 局训练 + {len(eval_seeds)} 局评测，{a.procs} 个外壳")
        presets = {k2: v for k2, v in (("Elite", a.train_preset_elite), ("Boss", a.train_preset_boss)) if v}
        allr, gd = run_round(jobs, prefix, scratch, a.procs, cat_path, mode=a.mode, recycle=a.recycle, train_presets=presets or None,
                             dispatch=getattr(a, "dispatch", "static"))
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
        model, vocab, card_value, extra = load_ckpt(ckd)
        cat_file = cat_path or os.path.join(scratch, "catalog.json")
        raw_cat = json.load(open(cat_file))
        cat = Catalog(raw_cat)
        paths = sorted(glob.glob(os.path.join(scratch, "games", "DRT-*.json.gz")))
        items, games, table = encode_games(paths, vocab, cat, raw_cat, card_value)
        holdout.check_dev([g["seed"] for g in games], "ppo_pilot 训练局")
        ctab = table.arrays(cat, vocab)
        omni_ids = omni_slot_ids(vocab, extra.get("omni", OMNI))
        opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=a.lr, weight_decay=a.wd)
        op = os.path.join(ckd, "optim.pt")
        if os.path.exists(op):
            try:
                opt.load_state_dict(torch.load(op))
            except Exception as e:  # 形状对不上（例如热启动检查点没有优化器状态）就从头来
                log(f"优化器状态没接上：{e!r}")
        t_enc = time.time() - t1
        st = ppo_update(model, opt, items, games, ctab, omni_ids, a)
        t_upd = time.time() - t1 - t_enc
        nk = f"ckpt/r{k + 1:03d}"
        save_ckpt(os.path.join(a.out, nk), model, vocab, card_value, dict(extra, ppo_round=k + 1), opt)
        row = {"round": k, "ckpt_used": state["ckpt"], "train": summarize_games(tr), "eval": summarize_games(ev), "update": st,
               "train_presets": presets or "auto", "seed_repeat": G, "seed_baseline": bool(a.seed_baseline),
               "t_rollout_s": round(t_roll, 1), "t_encode_s": round(t_enc, 1), "t_update_s": round(t_upd, 1),
               "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        os.makedirs(os.path.join(a.out, "rounds"), exist_ok=True)
        with open(os.path.join(a.out, "rounds", f"r{k:03d}.json"), "w") as f:
            json.dump({"row": row, "train_games": tr, "eval_games": ev, "guard": gd["guard"]}, f, ensure_ascii=False)
        with open(os.path.join(a.out, "metrics.jsonl"), "a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        old = state["ckpt"]
        state.update(next_round=k + 1, ckpt=nk)
        json.dump(state, open(state_p + ".tmp", "w"), indent=1)
        os.replace(state_p + ".tmp", state_p)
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
    r.add_argument("--keep-scratch", action="store_true")
    r.add_argument("--threads", type=int, default=8, help="学习端 torch 线程数")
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
    r.add_argument("--seed-baseline", action="store_true", help="同种子多遍时，优势减去只依赖种子的修正量（公式见 rl/ppo.seed_baseline_offsets）")
    a = ap.parse_args(argv)
    {"init": cmd_init, "run": cmd_run}[a.cmd](a)


if __name__ == "__main__":
    main()
