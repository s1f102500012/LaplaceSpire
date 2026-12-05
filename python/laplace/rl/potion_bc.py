"""药水取舍的热启动（规则当老师）：只训药水取舍支路（macro_policy.POTION_MODULES），其它参数冻结，所以其它决策的输出逐位不变。

    # 1. 采样：用升级后、还没热启动的检查点（potion_bc=0，动作仍由底座的稀有度规则出）跑局，记下每个药水决策点
    python -m laplace.rl.potion_bc collect --policy <检查点目录>/policy --out <数据目录> --games 700 --procs 3 [--catalog <目录文件>]
    # 2. 训练：真实决策态 + 换药水 ID 扩增，交叉熵（标签平滑）；按种子留 10% 真实态验收，同意率 < 门槛就停下、不写检查点
    #    同价值的换法算同一个选择（policy_dataset.potion_equiv）：目标在等价类里均分，取最大落在等价类里就算一致
    python -m laplace.rl.potion_bc train --run-dir <小文件目录> --data <数据目录>      # 就地改 state.json 指向的检查点
    python -m laplace.rl.potion_bc train --ckpt <检查点目录> --out <新目录> --data <数据目录>

采样与 PPO 采样同一条路（rollout.play_game、dispatch_dynamic、存档保护 guard.Guard、--peek），只是不写逐步记录，
改写 NeuralPolicy.potion_log：每个决策点 {obs, keys, fields, teacher（规则的选择）, tel}。
扩增：决策只看药水 ID、栏状态与少量状态量，把栏里 / 奖励里的药水按稀有度分层随机换掉，按规则重算候选与标签。
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import shutil
import time
import zlib

import numpy as np

from .ppo_pilot import COMBAT_BUDGET_S, CALL_TIMEOUT_S, load_ckpt, log, save_ckpt
from .rollout import ShellExec


# ---------------------------------------------------------------- 采样

class PotionExec(ShellExec):
    """一个采样进程：打一局（不写逐步记录），把药水决策点写进 rec/<种子>.json.gz，摘要里只留个数。"""

    def run(self, job):
        from ..host_client.client import ShellDied
        from ..host_client.runner import _close_quietly, _new_shell, load_catalog
        from .rollout import _guard_opts, play_game

        c, idx = self.c, self.idx
        seed, tau = job[0], job[1]
        try:
            budget_ms, call_timeout_s = _guard_opts(c.get("guard_opts"))
            if self.sh is None:
                self.sh = _new_shell(c["scratch"], idx)
                self.sh.call_timeout_s = call_timeout_s
                self.n_sh = 0
            if self.catalog is None:
                self.catalog = load_catalog(self.sh, c["scratch"], c["cat_path"])
            g, _ = play_game(self.sh, seed, c["prefix"], tau, self.catalog, mode=c["mode"], record=False,
                             peek=bool(c.get("peek")), combat_budget_ms=budget_ms, potion_record=True)
        except ShellDied as e:
            g = {"seed": seed, "tau": tau, "crash": repr(e)[:300]}
        except Exception as e:
            g = {"seed": seed, "tau": tau, "crash": repr(e)[:300]}
        recs = g.pop("potion_rec", None) or []
        g["n_potion_rec"] = len(recs)
        if not g.get("crash"):
            p = os.path.join(c["rec_dir"], f"{seed}.json.gz")
            with gzip.open(p + ".tmp", "wt", encoding="utf-8") as f:
                json.dump({"seed": seed, "game": g, "recs": recs}, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(p + ".tmp", p)
        with open(os.path.join(c["scratch"], f"games-{idx}.jsonl"), "a") as f:
            f.write(json.dumps(g, ensure_ascii=False) + "\n")
        self.n_sh += 1
        if g.get("crash") or g.get("error") or g.get("aborted") or self.n_sh >= c["recycle"] or not self.sh.alive():
            _close_quietly(self.sh)
            self.sh = None
        return g


def cmd_collect(a):
    from ..data import holdout
    from ..host_client import guard
    from .rollout import dispatch_dynamic

    out = os.path.abspath(a.out)
    rec_dir = os.path.join(out, "rec")
    scratch = os.path.join(out, "scratch")
    os.makedirs(rec_dir, exist_ok=True)
    os.makedirs(scratch, exist_ok=True)
    prefix = os.path.abspath(a.policy)
    with open(prefix + ".json") as f:
        meta = json.load(f)
    if meta.get("potion_bc"):
        raise SystemExit(f"{prefix} 已经热启动过（potion_bc=1）：采样要用还交给规则的检查点")
    seeds = [f"{a.seed_prefix}-{i:05d}" for i in range(1, a.games + 1)]
    holdout.check(seeds, "potion_bc 采样种子")
    holdout.check_dev(seeds, "potion_bc 采样种子")
    todo = [s for s in seeds if not os.path.exists(os.path.join(rec_dir, f"{s}.json.gz"))]
    log(f"药水热启动采样：{len(seeds)} 局（已有 {len(seeds) - len(todo)}，这次打 {len(todo)}），{a.procs} 个外壳，策略 {os.path.basename(prefix)}")
    common = {"prefix": prefix, "scratch": scratch, "cat_path": os.path.abspath(a.catalog) if a.catalog else None, "mode": a.mode,
              "recycle": a.recycle, "peek": not a.no_peek, "rec_dir": rec_dir,
              "guard_opts": {"combat_budget_ms": int(COMBAT_BUDGET_S * 1000), "call_timeout_s": CALL_TIMEOUT_S}}
    t0 = time.time()
    done = [0]

    def on_done(j, g):
        done[0] += 1
        if done[0] % 25 == 0 or done[0] == len(todo):
            log(f"  {done[0]}/{len(todo)} 局，{time.time() - t0:.0f} 秒")

    with guard.Guard(f"potion-bc {out}") as gd:
        allr = dispatch_dynamic([(s, a.tau, False, 0) for s in todo], a.procs, common, PotionExec, on_done=on_done)
    if not gd.ok:
        raise SystemExit("存档比对有差异，停下：" + "\n".join(gd.report))
    n_crash = sum(1 for g in allr if g.get("crash"))
    rep = {"games": len(allr), "crash": n_crash, "potion_points": int(sum(g.get("n_potion_rec", 0) for g in allr)),
           "rule_swaps": int(sum(g.get("potion_rule_swaps", 0) for g in allr)), "wall_s": round(time.time() - t0, 1),
           "guard": gd.report}
    with open(os.path.join(out, f"collect-{time.strftime('%Y%m%d-%H%M%S')}.json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    log("采样完成：" + json.dumps({k: v for k, v in rep.items() if k != "guard"}, ensure_ascii=False))


# ---------------------------------------------------------------- 扩增

RARITY_GROUPS = ("Common", "Uncommon", "Rare", "other")


def potion_pool(raw_cat):
    """目录里的药水按稀有度分组（W_P 表外的稀有度归 other，价值 0）。"""
    pool = {g: [] for g in RARITY_GROUPS}
    for p in raw_cat.get("potions", []):
        if p.get("id"):
            r = p.get("rarity")
            pool[r if r in pool else "other"].append(p["id"])
    return {g: sorted(v) for g, v in pool.items() if v}


def pending_at(obs, pos, value):
    """obs 里位置 pos（[(i, j)]，决策点上的被挡奖励）的药水，按 HeuristicPolicy.potion_pending 的次序排好。"""
    rewards = (obs.get("screen") or {}).get("rewards") or []
    pend = []
    for i, j in pos:
        r = rewards[i]
        x = r if j is None else (r.get("rewards") or [])[j]
        pend.append({"i": i, "j": j, "potion": x["potion"], "value": value(x["potion"])})
    pend.sort(key=lambda d: (-d["value"], d["i"], -1 if d["j"] is None else d["j"]))
    return pend


def augment(rec, pool, value, rng, p_swap=0.7):
    """一条真实决策态 → 一条换了药水 ID 的决策态（栏里与被挡奖励里的药水各以 p_swap 的概率按稀有度分层随机换）。
    返回 {obs, fields, teacher, tel}；换完之后没有候选（不应出现）返回 None。"""
    from ..data.policy_dataset import potion_fields, potion_teacher

    obs = rec["obs"]
    pos = sorted({(f["i"], f["j"]) for f in rec["fields"] if f.get("cat") == "potion_swap"}, key=lambda t: (t[0], -1 if t[1] is None else t[1]))
    groups = list(pool)

    def draw(pid):
        if rng.random() >= p_swap:
            return pid
        g = groups[rng.integers(len(groups))]
        return pool[g][rng.integers(len(pool[g]))]

    pl = dict(obs.get("player") or {})
    pl["potionSlots"] = [draw(x) if x else x for x in (pl.get("potionSlots") or [])]
    scr = dict(obs.get("screen") or {})
    rw = [dict(r) for r in scr.get("rewards") or []]
    for i, j in pos:
        if j is None:
            rw[i]["potion"] = draw(rw[i]["potion"])
        else:
            kids = [dict(x) for x in rw[i].get("rewards") or []]
            kids[j]["potion"] = draw(kids[j]["potion"])
            rw[i]["rewards"] = kids
    scr["rewards"] = rw
    o2 = dict(obs, player=pl, screen=scr)
    _, fields = potion_fields(o2, pending_at(o2, pos, value), value)
    if not fields:
        return None
    return {"obs": o2, "fields": fields, "teacher": potion_teacher(fields), "tel": rec["tel"]}


def load_recs(dirs):
    out = []
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, "rec", "*.json.gz")) + glob.glob(os.path.join(d, "*.json.gz"))):
            with gzip.open(p, "rt") as f:
                g = json.load(f)
            for k, r in enumerate(g["recs"]):
                out.append(dict(r, seed=g["seed"], k=k))
    return out


def is_val_seed(seed, frac=0.1):
    """按种子留出验收集（crc32，跨进程 / 机器稳定）。"""
    return zlib.crc32(str(seed).encode()) % 1000 < int(frac * 1000)


# ---------------------------------------------------------------- 训练

def encode_items(recs, cat, vocab, table, scat, acat, ver):
    """chosen = 规则真正执行的候选（potion_teacher）；teacher_mask = 它的等价类（学习目标与同意率按这个算）。"""
    from ..data.policy_dataset import potion_teacher_mask
    from ..models.policy_features import encode_policy_step

    items = []
    for r in recs:
        st, acts = encode_policy_step(r["obs"], r["fields"], r["tel"], cat, vocab, table, scat, acat, ver=ver)
        items.append({"state": st, "actions": acts, "chosen": int(r["teacher"]), "teacher_mask": potion_teacher_mask(r["fields"])})
    return items


def potion_params(model):
    from ..models.macro_policy import POTION_MODULES

    return [(n, p) for n, p in model.named_parameters() if n.split(".")[0] in POTION_MODULES]


def agreement(model, items, ctab, omni_ids, bs=256, strict=False):
    """取最大落在老师等价类里的比例、老师等价类总概率的平均对数（policy_dataset.potion_equiv）。
    strict=True：旧口径，只认规则真正执行的那一个候选（chosen）。"""
    import torch

    from ..train.train_macro_policy import batch_of
    from .ppo_fast import teacher_masks
    from .ppo_pilot import teacher_bool

    if not items:
        return None, None
    hit, lps = 0, []
    model.eval()
    with torch.no_grad():
        for s0 in range(0, len(items), bs):
            it = items[s0:s0 + bs]
            lp = model(batch_of(it, ctab, omni_ids, "cpu"))["logp"]
            if strict:
                tm = torch.zeros_like(lp, dtype=torch.bool).scatter(1, torch.tensor([x["chosen"] for x in it])[:, None], True)
            else:
                tm = teacher_bool(teacher_masks(it), lp.shape[1])
            hit += int(tm.gather(1, lp.argmax(-1)[:, None]).sum())
            lps.append(torch.logsumexp(torch.where(tm, lp, torch.full_like(lp, -torch.inf)), -1).numpy())
    return hit / len(items), float(np.concatenate(lps).mean())


def train_bc(model, items, ctab, omni_ids, epochs, lr, bs, seed, eps=None, log_fn=None):
    """只训药水取舍支路；其它参数 requires_grad=False（结束后恢复）。前向用 eval 模式（不加 dropout，冻结部分的输出逐位固定）。"""
    import torch

    from ..train.train_macro_policy import batch_of
    from .ppo_fast import teacher_masks
    from .ppo_pilot import teacher_bool, teacher_kl

    pp = potion_params(model)
    if not pp:
        raise SystemExit("模型没有药水取舍支路：先 ppo_pilot upgrade --potion-swap")
    keep = {n: p.requires_grad for n, p in model.named_parameters()}
    names = {n for n, _ in pp}
    for n, p in model.named_parameters():
        p.requires_grad_(n in names)
    opt = torch.optim.AdamW([p for _, p in pp], lr=lr, weight_decay=0.0)
    rng = np.random.default_rng(seed)
    hist = []
    try:
        model.eval()
        for ep in range(epochs):
            perm = rng.permutation(len(items))
            tot, n = 0.0, 0
            for s0 in range(0, len(perm), bs):
                it = [items[i] for i in perm[s0:s0 + bs]]
                b = batch_of(it, ctab, omni_ids, "cpu")
                o = model(b)
                loss = teacher_kl(o["logp"], b["a_valid"], teacher_bool(teacher_masks(it), o["logp"].shape[1]), eps)
                opt.zero_grad()
                loss.backward()
                opt.step()
                tot += float(loss.detach()) * len(it)
                n += len(it)
            hist.append(tot / max(1, n))
            if log_fn:
                log_fn(ep, hist[-1])
    finally:
        for n, p in model.named_parameters():
            p.requires_grad_(keep[n])
    return hist


def cmd_train(a):
    import torch

    from ..data import holdout
    from ..data.catalog import Catalog
    from ..models.macro_features import CardTable, omni_slot_ids
    from ..policies.heuristic import Catalog as HCatalog
    from ..search.scoring import Cat, apply_valuation_dict
    from .ppo_pilot import OMNI

    torch.set_num_threads(a.threads)
    torch.manual_seed(a.seed)
    state = sp = None
    if a.run_dir:
        sp = os.path.join(a.run_dir, "state.json")
        state = json.load(open(sp))
        src = os.path.join(a.run_dir, state["ckpt"])
        dst = src
    else:
        if not a.ckpt or not a.out:
            raise SystemExit("train 要 --run-dir，或 --ckpt 与 --out")
        src, dst = a.ckpt, a.out
        if os.path.exists(dst):
            raise SystemExit(f"{dst} 已经存在，不覆盖")
    model, vocab, card_value, extra = load_ckpt(src)
    if not model.pcfg.potion_swap or not extra.get("potion_swap"):
        raise SystemExit(f"{src} 没有药水取舍支路：先 ppo_pilot upgrade --potion-swap")
    if extra.get("potion_bc") and not a.force:
        raise SystemExit(f"{src} 已经热启动过（potion_bc=1）；要重来加 --force")
    dirs = [x for x in a.data.split(",") if x]
    cat_file = a.catalog or next((p for d in dirs for p in (os.path.join(d, "scratch", "catalog.json"),) if os.path.exists(p)), None)
    if not cat_file:
        raise SystemExit("找不到目录文件：给 --catalog，或用 collect 的输出目录（scratch/catalog.json）")
    raw_cat = json.load(open(cat_file))
    value = HCatalog(raw_cat).potion_value
    recs = load_recs(dirs)
    holdout.check([r["seed"] for r in recs], "potion_bc 训练数据")
    holdout.check_dev([r["seed"] for r in recs], "potion_bc 训练数据")
    from ..data.policy_dataset import potion_teacher
    bad = [r for r in recs if r.get("teacher") is None or r["teacher"] != potion_teacher(r["fields"])]
    if bad:
        raise SystemExit(f"{len(bad)} 条决策态没有老师标签，或与按候选重算的不一致")
    val = [r for r in recs if is_val_seed(r["seed"], a.val_frac)]
    trn = [r for r in recs if not is_val_seed(r["seed"], a.val_frac)]
    rng = np.random.default_rng(a.seed)
    pool = potion_pool(raw_cat)
    aug_trn = [x for r in trn for _ in range(a.aug) for x in (augment(r, pool, value, rng),) if x is not None]
    aug_val = [x for r in val for _ in range(a.aug_val) for x in (augment(r, pool, value, rng),) if x is not None]
    ver = int(extra.get("feat_ver", 1))
    cat = Catalog(raw_cat)
    scat, acat = Cat(raw_cat), apply_valuation_dict(Cat(raw_cat), card_value)
    table = CardTable()
    t0 = time.time()
    it_trn = encode_items(trn + aug_trn, cat, vocab, table, scat, acat, ver)
    it_val = encode_items(val, cat, vocab, table, scat, acat, ver)
    it_aval = encode_items(aug_val, cat, vocab, table, scat, acat, ver)
    it_real = it_trn[:len(trn)]
    ctab = table.arrays(cat, vocab)
    omni_ids = omni_slot_ids(vocab, extra.get("omni", OMNI))
    keep_rate = lambda rs: float(np.mean([r["fields"][r["teacher"]]["cat"] == "potion_keep" for r in rs])) if rs else None
    n_seeds = len({r["seed"] for r in recs})
    log(f"决策态 {len(recs)} 条（{n_seeds} 局）：训练 {len(trn)} + 扩增 {len(aug_trn)}，验收 {len(val)}（扩增验收 {len(aug_val)}）；"
        f"老师选 keep 的比例 真实 {keep_rate(recs):.3f} / 扩增 {keep_rate(aug_trn) or 0:.3f}；编码 {time.time() - t0:.0f} 秒")
    before = {"val": agreement(model, it_val, ctab, omni_ids)}
    frozen0 = {n: p.detach().clone() for n, p in model.named_parameters() if n not in {m for m, _ in potion_params(model)}}
    hist = train_bc(model, it_trn, ctab, omni_ids, a.epochs, a.lr, a.batch, a.seed,
                    log_fn=lambda ep, l: log(f"  第 {ep + 1}/{a.epochs} 遍：损失 {l:.4f}"))
    changed = [n for n, p in model.named_parameters() if n in frozen0 and not torch.equal(p, frozen0[n])]
    if changed:
        raise SystemExit(f"冻结的参数变了：{changed[:5]}")
    ag_val, lp_val = agreement(model, it_val, ctab, omni_ids)
    ag_aval, lp_aval = agreement(model, it_aval, ctab, omni_ids)
    ag_trn, lp_trn = agreement(model, it_real, ctab, omni_ids)
    strict = {k: agreement(model, it, ctab, omni_ids, strict=True)[0] for k, it in (("val", it_val), ("val_aug", it_aval),
                                                                                     ("train_real", it_real))}
    n_multi = lambda its: int(sum(bin(x["teacher_mask"]).count("1") > 1 for x in its))
    rep = {"agree_rule": "equiv", "agree_strict": strict,
           "n_equiv_multi": {"val": n_multi(it_val), "val_aug": n_multi(it_aval), "train": n_multi(it_trn)},
           "n_games": n_seeds, "n_real": len(recs), "n_train_real": len(trn), "n_train_aug": len(aug_trn), "n_val": len(val),
           "n_val_aug": len(aug_val), "val_seeds": len({r["seed"] for r in val}), "keep_rate_real": keep_rate(recs),
           "agree_val": ag_val, "logp_val": lp_val, "agree_val_aug": ag_aval, "logp_val_aug": lp_aval,
           "agree_train_real": ag_trn, "logp_train_real": lp_trn, "agree_val_before": before["val"][0],
           "loss": [round(x, 5) for x in hist], "epochs": a.epochs, "lr": a.lr, "aug": a.aug, "smooth": None,
           "frozen_params_unchanged": len(frozen0), "min_agree": a.min_agree, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    from ..data.policy_dataset import POTION_SMOOTH
    rep["smooth"] = POTION_SMOOTH
    log("热启动结果：" + json.dumps({k: v for k, v in rep.items() if k != "loss"}, ensure_ascii=False))
    if ag_val is None or ag_val < a.min_agree:
        raise SystemExit(f"验收同意率 {ag_val} < {a.min_agree}：停下，不写检查点（不放开其它参数，按方案先汇报）")
    extra = dict(extra, potion_bc=1, potion_bc_report={k: v for k, v in rep.items() if k != "loss"})
    tmp = dst.rstrip("/") + ".bc-tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    save_ckpt(tmp, model, vocab, card_value, extra)
    if os.path.exists(os.path.join(src, "optim.pt")):
        shutil.copy2(os.path.join(src, "optim.pt"), os.path.join(tmp, "optim.pt"))   # 优化器状态原样（药水组仍无状态，PPO 从头记）
    if dst == src:
        bak = src.rstrip("/") + ".bak-bc0"
        if os.path.exists(bak):
            raise SystemExit(f"{bak} 已经存在，不覆盖")
        os.replace(src, bak)
    os.replace(tmp, dst)
    if state is not None:
        shutil.copy(sp, sp + ".bak-bc0")
        state.setdefault("upgrades", []).append({"potion_bc": 1, "ckpt": state["ckpt"], "agree_val": ag_val, "agree_val_strict": strict["val"], "n_val": len(val),
                                                  "time": time.strftime("%Y-%m-%d %H:%M:%S")})
        json.dump(state, open(sp + ".tmp", "w"), indent=1)
        os.replace(sp + ".tmp", sp)
    log(f"写好 {dst}（potion_bc=1）")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("collect")
    c.add_argument("--policy", required=True, help="导出前缀（<检查点目录>/policy），要是 potion_bc=0 的检查点")
    c.add_argument("--out", required=True)
    c.add_argument("--games", type=int, default=700)
    c.add_argument("--procs", type=int, default=3)
    c.add_argument("--seed-prefix", default="POTBC-DEFECT")
    c.add_argument("--tau", type=float, default=1.0)
    c.add_argument("--mode", default="Dread")
    c.add_argument("--catalog", default=None)
    c.add_argument("--recycle", type=int, default=25)
    c.add_argument("--no-peek", action="store_true", help="不取外壳预看（缺省取，与云上训练的 --peek 一致）")
    t = sp.add_parser("train")
    t.add_argument("--run-dir", default=None, help="就地：state.json 指向的检查点（原目录备份成 <检查点>.bak-bc0）")
    t.add_argument("--ckpt", default=None)
    t.add_argument("--out", default=None)
    t.add_argument("--data", required=True, help="collect 的输出目录，逗号分隔可给多个")
    t.add_argument("--catalog", default=None)
    t.add_argument("--aug", type=int, default=10, help="每条训练真实态扩增几条")
    t.add_argument("--aug-val", type=int, default=5)
    t.add_argument("--val-frac", type=float, default=0.1)
    t.add_argument("--epochs", type=int, default=8)
    t.add_argument("--lr", type=float, default=3e-3)
    t.add_argument("--batch", type=int, default=256)
    t.add_argument("--min-agree", type=float, default=0.95)
    t.add_argument("--seed", type=int, default=7)
    t.add_argument("--threads", type=int, default=4)
    t.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    {"collect": cmd_collect, "train": cmd_train}[a.cmd](a)


if __name__ == "__main__":
    main()
