"""训练局外估值头（规格 3 第 4.5 节 (1) 的价值损失；排序头这次不做）。v1.1。

按种子 K 折：第 k 折做测试、第 k+1 折做验证（早停看验证集 V_win AUROC：束搜索与贪心各自按种子等权算、再取平均；
温度在验证集上拟合），其余训练；每折把测试折（与留出种子）的预测写成 `oof_fold{k}_{omni}.npz` / `hold_fold{k}_{omni}.npz`。

v1.1 的改动（开关都在命令行）：
- 来源 / 策略条件（`--no-source` 关）：GLOBAL 加来源嵌入，线性项也带来源；
- 每 epoch 每局随机抽 `--steps-per-run 4,6` 步（`--all-steps` 回到 v1 的整局全进）；
- 残差基线（`--no-residual` 关）：训练前在训练折上拟合线性项，残差头从 0 起步；
- 三路连续辅助头（`--aux-weight`，0 关）：本幕首领掉血、本幕剩余战斗平均掉血、本幕剩余精英平均掉血（Huber δ=0.1，按掩码）；
- 全知槽位 `--omni boss|full|none`（逗号分隔可多跑几种）+ `--omni-dropout 0.5`；
- 束搜索同层兄弟成对排序（`--pair-weight`，0 关）：logistic(v_win(胜方) − v_win(负方))；
- `--character DEFECT` 只用一个角色训练与评测；`--holdout-seeds 文件`（一行一个种子名）整体留出、每折都预测。

用法（数据路径一律走参数）：
  python -m laplace.train.train_macro_oracle --cache target/macro-oracle/cache-v11.pkl --catalog <catalog-v2.json> \
      --out target/macro-oracle/v11 [--character DEFECT] [--smoke]
"""
from __future__ import annotations

import argparse
import copy
import math
import os
import time

import numpy as np
import torch
import torch.nn.functional as F

from ..data.catalog import Catalog
from ..data.macro_dataset import assert_folds_no_leak, assert_split_no_leak, assign, fold_split, load_cache
from ..data.vocab import UNK
from ..eval.calibration import weighted_auroc
from ..models.macro_features import F_LIN, F_TEL, G_CAT_SOURCE, CardTable, build_macro_vocab, collate_states, omni_slot_ids
from ..models.macro_oracle import (AUX_HEADS, BINARY_HEADS, HEADS, SMOKE_OVERRIDES, MacroConfig, MacroOracleNet, load_member,
                                   save_member, write_json)
from .losses import fit_temperature

UNK_MASK_P = 0.01
LABELS = ("y_win", "y_prog", "y_act", "y_r48", "y_boss_loss", "y_next_loss", "y_elite_loss")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def pick_device(name: str | None = None):
    if name:
        return torch.device(name)
    return torch.device("mps") if torch.backends.mps.is_available() else torch.device("cpu")


class Opts:
    """一次训练里批处理相关的开关。"""

    def __init__(self, omni_ids=None, omni_dropout=0.0, use_source=True, aux_weight=0.3, pair_weight=0.1, use_tel=True,
                 lin_lr_mult=0.05, pair_mode="epoch", boss_alive_only=False):
        self.boss_alive_only = boss_alive_only  # 首领掉血辅助目标只对活着打完的样本回归（战死 1.2 掩掉）
        self.use_tel = use_tel
        self.lin_lr_mult = lin_lr_mult
        self.pair_mode = pair_mode  # epoch = v1.2 每轮每对至多一遍；batch16 = v1.1 每批抽 16 对
        self.omni_ids = omni_ids
        self.omni_dropout = omni_dropout
        self.use_source = use_source
        self.aux_weight = aux_weight
        self.pair_weight = pair_weight


def batch_of(items, ctab, opts: Opts, dev, gen=None, rng=None, weight_key="w"):
    train = gen is not None
    b = collate_states(items, ctab, omni_ids=opts.omni_ids, omni_dropout=opts.omni_dropout if train else 0.0, rng=rng)
    if not opts.use_source:
        b["g_cat"][:, G_CAT_SOURCE] = 0
    if not opts.use_tel:
        b["x_tel"] = torch.zeros_like(b["x_tel"])
    if train:
        for k, vk in (("c_id", "c_valid"), ("r_id", "r_valid"), ("p_id", "p_valid")):
            m = (torch.rand(b[k].shape, generator=gen) < UNK_MASK_P) & b[vk]
            if m.any():
                b[k] = torch.where(m, torch.full_like(b[k], UNK), b[k])
    for k in LABELS:
        if k in items[0]:
            b[k] = torch.tensor([float(s[k]) for s in items], dtype=torch.float32)
    if weight_key in items[0]:
        b["w"] = torch.tensor([float(s[weight_key]) for s in items], dtype=torch.float32)
    return {k: v.to(dev) for k, v in b.items()}


def value_loss(out, b, aux_weight=0.3, boss_alive_only=False):
    w = b["w"]
    W = w.sum().clamp_min(1e-8)
    l_win = F.binary_cross_entropy_with_logits(out["v_win_logit"], b["y_win"], reduction="none")
    l_prog = F.huber_loss(torch.sigmoid(out["v_prog"]), b["y_prog"], delta=0.1, reduction="none")
    l_act = F.binary_cross_entropy_with_logits(out["v_act_logit"], b["y_act"], reduction="none")
    l_r48 = F.binary_cross_entropy_with_logits(out["v_r48_logit"], b["y_r48"], reduction="none")
    per = l_win + 0.5 * l_prog + 0.5 * l_act + 0.5 * l_r48
    parts = {"win": float((w * l_win).sum().detach() / W)}
    if aux_weight > 0 and "y_boss_loss" in b:
        for h, lab in AUX_HEADS.items():
            y = b[lab]
            m = torch.isfinite(y)
            if boss_alive_only and h == "a_boss":
                m = m & (y < 1.2 - 1e-6)
            la = F.huber_loss(out[h], torch.where(m, y, torch.zeros_like(y)), delta=0.1, reduction="none") * m
            per = per + aux_weight * la
            parts[h] = float((w * la).sum().detach() / (w * m).sum().clamp_min(1e-8))
    return (w * per).sum() / W, parts


def iter_batches(samples, bs, rng=None, bucket=20):
    idx = np.arange(len(samples))
    if rng is None:
        for i in range(0, len(idx), bs):
            yield [samples[j] for j in idx[i:i + bs]]
        return
    rng.shuffle(idx)
    batches = []
    for i in range(0, len(idx), bs * bucket):
        part = sorted(idx[i:i + bs * bucket], key=lambda j: len(samples[j]["c_tok"]) + len(samples[j]["r_id"]))
        batches += [part[k:k + bs] for k in range(0, len(part), bs)]
    for k in rng.permutation(len(batches)):
        yield [samples[j] for j in batches[k]]


def epoch_samples(by_run: list[list[dict]], rng, steps: tuple[int, int] | None) -> list[dict]:
    """每局随机抽 steps[0]~steps[1] 步（steps 为 None 时整局全进，v1 口径）。抽出的样本带 w = w_run / 抽步数。"""
    out = []
    for run in by_run:
        if steps is None:
            out += run
            continue
        k = min(len(run), int(rng.integers(steps[0], steps[1] + 1)))
        for j in rng.choice(len(run), size=k, replace=False):
            s = dict(run[j])
            s["w_ep"] = s["w_run"]  # 每局每 epoch 的总权 ≈ k × w_run，与局长无关
            out.append(s)
    return out


@torch.no_grad()
def predict(model, samples, ctab, opts: Opts, dev, bs=512) -> dict:
    model.eval()
    outs = {k: [] for k in HEADS}
    for items in iter_batches(samples, bs):
        o = model(batch_of(items, ctab, opts, dev, weight_key="_none"))
        for k in outs:
            v = o[k].float().cpu().numpy()
            if not np.isfinite(v).all():
                raise FloatingPointError(f"预测 {k} 出现 NaN / Inf")
            outs[k].append(v)
    return {k: (np.concatenate(v) if v else np.zeros(0, np.float32)) for k, v in outs.items()}


def lr_factory(total, warm_frac=0.05, lr=1e-3, lr_min=1e-5):
    warm = max(1, int(total * warm_frac))

    def f(step):
        if step < warm:
            return (step + 1) / warm
        p = min(1.0, (step - warm) / max(1, total - warm))
        return (lr_min + 0.5 * (lr - lr_min) * (1 + math.cos(math.pi * p))) / lr

    return f


# ---------------------------------------------------------------- 残差基线：线性项初始化


def _design(samples, n_char, n_src, use_source, use_tel=False):
    X = np.stack([s["x_lin"] for s in samples]).astype(np.float64)
    if use_tel:
        X = np.hstack([X, np.stack([s.get("x_tel", np.zeros(F_TEL, np.float32)) for s in samples]).astype(np.float64)])
    ch = np.zeros((len(samples), n_char))
    ch[np.arange(len(samples)), [int(s["g_cat"][0]) for s in samples]] = 1
    sr = np.zeros((len(samples), n_src))
    if use_source:
        sr[np.arange(len(samples)), [int(s["g_cat"][G_CAT_SOURCE]) for s in samples]] = 1
    return np.hstack([X, ch, sr])


def init_linear(model: MacroOracleNet, train, use_source=True, l2=1e-2, use_tel=False, boss_alive_only=False) -> dict:
    """在训练折上拟合各路线性项：二分类头用带权逻辑回归，v_prog 用 logit 空间岭回归，辅助头用掩码岭回归。"""
    from ..eval.eval_macro_oracle import fit_logreg

    cfg = model.cfg
    X = _design(train, cfg.n_character, cfg.n_source, use_source, use_tel)
    w = np.array([s["w"] for s in train])
    info = {}
    nl, nc = F_LIN, cfg.n_character

    nt = F_TEL if use_tel else 0

    def put(head, beta):
        model.set_linear(head, beta[:nl], beta[nl + nt:nl + nt + nc], beta[nl + nt + nc:-1], beta[-1],
                         w_tel=beta[nl:nl + nt] if nt else None)

    def ridge(Xm, y, wm):
        A = np.hstack([Xm, np.ones((len(Xm), 1))])
        H = (A * wm[:, None]).T @ A + l2 * np.eye(A.shape[1])
        return np.linalg.solve(H, (A * wm[:, None]).T @ y)

    for head, lab in BINARY_HEADS.items():
        y = np.array([s[lab] for s in train])
        put(head, fit_logreg(X, y, w, l2=l2))
    yp = np.clip(np.array([s["y_prog"] for s in train]), 0.02, 0.98)
    put("v_prog", ridge(X, np.log(yp / (1 - yp)), w))
    for head, lab in AUX_HEADS.items():
        y = np.array([s.get(lab, np.nan) for s in train], dtype=np.float64)
        m = np.isfinite(y)
        if boss_alive_only and head == "a_boss":
            m &= y < 1.2 - 1e-6
        if head == "a_boss" and cfg.lin_boss and m.sum() > X.shape[1]:
            ids = np.array([int(s["g_cat"][4]) for s in train])
            u = sorted(set(ids[m].tolist()))
            oh = np.zeros((len(train), len(u)))
            oh[np.arange(len(train)), [u.index(i) if i in u else 0 for i in ids]] = np.isin(ids, u)
            beta = ridge(np.hstack([X, oh])[m], y[m], w[m])
            nb = len(u)
            put(head, np.concatenate([beta[:X.shape[1]], beta[-1:]]))
            with torch.no_grad():
                for j, eid in enumerate(u):
                    model.lin_boss.weight[eid, 0] = float(beta[X.shape[1] + j])
            info["lin_boss_n"] = nb
        elif m.sum() > X.shape[1]:
            put(head, ridge(X[m], y[m], w[m]))
        info[head + "_n"] = int(m.sum())
    return info


def val_score(pv, val) -> float:
    """束搜索与贪心各自按种子等权的 V_win AUROC 的平均（只有一个来源时就是它）。"""
    from ..eval.eval_macro_oracle import seed_equal_weights

    if not val:
        return 0.0
    fam = np.array([s["family"] for s in val])
    y = np.array([s["y_win"] for s in val])
    sk = np.array([s["seed_key"] for s in val])
    scores = []
    for f in ("beam", "greedy"):
        m = fam == f
        if m.sum() == 0:
            continue
        a = weighted_auroc(pv["v_win_logit"][m], y[m], seed_equal_weights(sk[m]))
        if a is not None:
            scores.append(a)
    return float(np.mean(scores)) if scores else 0.0


def train_one(cfg, train, val, pairs_train, ctab, opts: Opts, dev, seed, epochs, bs, patience, wd, steps, tag="",
              max_minutes=None, use_residual_init=True, lr=1e-3, init_state=None):
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    gen = torch.Generator().manual_seed(seed)
    model = MacroOracleNet(cfg).to("cpu")
    if init_state is not None:  # 微调：从预训结果续训，不再重拟合线性项
        model.load_state_dict(init_state)
        lin_info = {"init": "pretrained"}
    else:
        lin_info = (init_linear(model, train, opts.use_source, use_tel=opts.use_tel, boss_alive_only=opts.boss_alive_only)
                    if (cfg.residual and use_residual_init) else {})
    model = model.to(dev)
    by = {}
    for s in train:
        by.setdefault(s["run"], []).append(s)
    by_run = [by[k] for k in sorted(by)]
    n_ep = len(epoch_samples(by_run, np.random.default_rng(0), steps))
    # v1.2：线性项单独一组，权重衰减 0、学习率 = 主干 × lin_lr_mult（0 即冻结）；lin_lr_mult < 0 表示 v1.1 口径（同组）
    lin_params = [p for n, p in model.named_parameters() if n.startswith("lin")]
    body_params = [p for n, p in model.named_parameters() if not n.startswith("lin")]
    if opts.lin_lr_mult < 0:
        groups = [{"params": list(model.parameters()), "lr": lr, "weight_decay": wd}]
    else:
        for p_ in lin_params:
            p_.requires_grad_(opts.lin_lr_mult > 0)
        groups = [{"params": body_params, "lr": lr, "weight_decay": wd}]
        if opts.lin_lr_mult > 0:
            groups.append({"params": lin_params, "lr": lr * opts.lin_lr_mult, "weight_decay": 0.0})
    opt = torch.optim.AdamW(groups, lr=lr)
    spe = math.ceil(n_ep / bs)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lr_factory(spe * epochs, lr=lr, lr_min=lr / 100))
    pv = predict(model, val, ctab, opts, dev)
    v0 = val_score(pv, val)
    log(f"{tag} 线性起点 val {v0:.4f}（每 epoch {n_ep} 条，成对 {len(pairs_train)}）")
    best, hist, bad, t0 = (v0, copy.deepcopy({k: v.detach().cpu() for k, v in model.state_dict().items()}), -1), [], 0, time.time()
    wkey = "w" if steps is None else "w_ep"
    for ep in range(epochs):
        model.train()
        tot, n, pl = 0.0, 0, 0.0
        ep_s = epoch_samples(by_run, rng, steps)
        n_b = max(1, math.ceil(len(ep_s) / bs))
        porder = rng.permutation(len(pairs_train)) if pairs_train else np.zeros(0, int)
        per_b = math.ceil(len(porder) / n_b) if len(porder) else 0
        for bi, items in enumerate(iter_batches(ep_s, bs, rng)):
            b = batch_of(items, ctab, opts, dev, gen, rng, weight_key=wkey)
            loss, parts = value_loss(model(b), b, opts.aux_weight, opts.boss_alive_only)
            if opts.pair_mode == "epoch":
                pi = porder[bi * per_b:(bi + 1) * per_b]  # 每轮每对至多一遍，均摊到各小批
            elif pairs_train:
                pi = rng.choice(len(pairs_train), size=min(16, len(pairs_train)), replace=False)
            else:
                pi = []
            if len(pi) and opts.pair_weight > 0:
                pa = [pairs_train[i]["a"] for i in pi]
                pb = [pairs_train[i]["b"] for i in pi]
                ba = batch_of(pa, ctab, opts, dev, gen, rng, weight_key="_none")
                bb = batch_of(pb, ctab, opts, dev, gen, rng, weight_key="_none")
                lp = F.softplus(-(model(ba)["v_win_logit"] - model(bb)["v_win_logit"])).mean()
                loss = loss + opts.pair_weight * lp
                pl += float(lp)
            if not torch.isfinite(loss):
                raise FloatingPointError(f"{tag} ep{ep} 训练损失非有限 {parts}")
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            sched.step()
            tot += float(loss)
            n += 1
        pv = predict(model, val, ctab, opts, dev)
        sc = val_score(pv, val)
        hist.append({"epoch": ep, "train_loss": tot / max(n, 1), "pair_loss": pl / max(n, 1), "val_score": sc,
                     "sec": round(time.time() - t0, 1)})
        log(f"{tag} ep{ep} train {tot / max(n, 1):.4f} pair {pl / max(n, 1):.3f} val {sc:.4f} {time.time() - t0:.0f}s")
        if sc > best[0] + 1e-5:
            best = (sc, copy.deepcopy({k: v.detach().cpu() for k, v in model.state_dict().items()}), ep)
            bad = 0
        else:
            bad += 1
            if bad >= patience:
                break
        if max_minutes and (time.time() - t0) / 60 > max_minutes:
            log(f"{tag} 到时限")
            break
    model.load_state_dict(best[1])
    model.eval()
    pv = predict(model, val, ctab, opts, dev)
    yv = np.array([s["y_win"] for s in val])
    wv = np.array([s["w"] for s in val])
    t_win, _ = fit_temperature(pv["v_win_logit"], yv, wv)
    return model, t_win, {"history": hist, "best_epoch": best[2], "best_val": best[0], "linear_start_val": v0,
                          "t_win": t_win, "linear_info": lin_info, "n_params": sum(p.numel() for p in model.parameters())}


# ---------------------------------------------------------------- 冒烟检查


def overfit_check(cfg, samples, ctab, dev, steps=150, n=64) -> dict:
    torch.manual_seed(7)
    c = copy.deepcopy(cfg)
    c.dropout = 0.0
    c.residual = False
    m = MacroOracleNet(c).to(dev)
    opt = torch.optim.AdamW(m.parameters(), lr=2e-3, weight_decay=0.0)
    b = batch_of(samples[:n], ctab, Opts(), dev)
    first = None
    for _ in range(steps):
        m.train()
        loss, _ = value_loss(m(b), b)
        if first is None:
            first = float(loss)
        opt.zero_grad()
        loss.backward()
        opt.step()
    m.eval()
    with torch.no_grad():
        last = float(value_loss(m(b), b)[0])
    drop = 1 - last / max(first, 1e-8)
    return {"first": first, "last": last, "drop": drop, "ok": drop >= 0.8}


def reload_check(path, model, samples, ctab, opts, dev) -> dict:
    m2, _, _ = load_member(path, dev)
    a = predict(model, samples[:128], ctab, opts, dev)["v_win_logit"]
    b = predict(m2, samples[:128], ctab, opts, dev)["v_win_logit"]
    err = float(np.abs(a - b).max()) if len(a) else 0.0
    return {"max_abs_err": err, "ok": err == 0.0}


def _save_preds(path, idx, pt, t_win):
    np.savez(path, idx=np.array(idx, dtype=np.int64), t_win=t_win, **pt)


def main(argv=None):
    ap = argparse.ArgumentParser(description="训练局外估值头（按种子 K 折，v1.2）")
    ap.add_argument("--cache", required=True)
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--only-folds", default=None, help="逗号分隔，只跑这些折")
    ap.add_argument("--omni", default="boss", help="全知模式，逗号分隔可多跑：boss / full / none")
    ap.add_argument("--omni-dropout", type=float, default=0.5)
    ap.add_argument("--steps-per-run", default="4,6", help="每 epoch 每局随机抽的步数范围")
    ap.add_argument("--all-steps", action="store_true", help="v1 口径：整局全部样本每 epoch 都进")
    ap.add_argument("--no-source", action="store_true")
    ap.add_argument("--no-residual", action="store_true")
    ap.add_argument("--aux-weight", type=float, default=0.3)
    ap.add_argument("--pair-weight", type=float, default=0.1)
    ap.add_argument("--lin-lr-mult", type=float, default=0.05, help="线性项学习率 = 主干 × 此值，权重衰减 0；0 = 冻结")
    ap.add_argument("--no-telemetry", action="store_true", help="战斗遥测特征置 0（线性项与 GLOBAL 都不用）")
    ap.add_argument("--v11-compat", action="store_true",
                    help="复现 v1.1：线性项与主干同组、每批抽 16 对成对（权 0.5）、不用遥测")
    ap.add_argument("--aux-lin-boss", action="store_true", help="首领掉血辅助头线性项加本幕首领独热（缺省关）")
    ap.add_argument("--boss-aux-alive-only", action="store_true", help="首领掉血辅助目标只对活着打完的样本回归（缺省关）")
    ap.add_argument("--finetune-character", default=None, help="全角色预训到早停后，只用该角色训练折续训（早停看该角色验证折）")
    ap.add_argument("--ft-lr-mult", type=float, default=0.2)
    ap.add_argument("--ft-epochs", type=int, default=15)
    ap.add_argument("--greedy-weight", type=float, default=0.25)
    ap.add_argument("--character", default=None, help="只用这个角色训练与评测，如 DEFECT")
    ap.add_argument("--holdout-seeds", default=None, help="文本文件，一行一个种子名；这些种子不进任何折")
    ap.add_argument("--epochs", type=int, default=40)
    ap.add_argument("--patience", type=int, default=6)
    ap.add_argument("--batch-size", type=int, default=128)
    ap.add_argument("--seed", type=int, default=101)
    ap.add_argument("--max-minutes", type=float, default=None, help="每个模型的时限")
    ap.add_argument("--d-model", type=int, default=128, help="小档 128 / 标准档 192")
    ap.add_argument("--n-layers", type=int, default=3)
    ap.add_argument("--dropout", type=float, default=0.12)
    ap.add_argument("--weight-decay", type=float, default=3e-2)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--device", default=None)
    ap.add_argument("--smoke", action="store_true")
    a = ap.parse_args(argv)
    dev = pick_device(a.device)
    t0 = time.time()
    cache = load_cache(a.cache)
    from ..data import holdout
    holdout.check([r.get("seed") for r in cache["runs"]], "训练 train_macro_oracle")
    holdout.check_dev([r.get("seed") for r in cache["runs"]], "训练 train_macro_oracle")
    cat = Catalog.load(a.catalog)
    sources = sorted({r.get("source") for r in cache["runs"] if r.get("source")})
    vocab = build_macro_vocab(cat, sources=sources)
    table = CardTable()
    table.keys = list(cache["card_keys"])
    ctab = table.arrays(cat, vocab)
    hold = None
    if a.holdout_seeds:
        with open(a.holdout_seeds) as f:
            hold = {x.strip() for x in f if x.strip()}
    assign(cache, a.folds, greedy_weight=a.greedy_weight, holdout_seeds=hold, character=a.character)
    samples = cache["samples"]
    pairs = cache.get("pairs") or []
    for i, s in enumerate(samples):
        s["_i"] = i
    leak = assert_folds_no_leak(samples)
    log(f"样本 {len(samples)}（参与 {sum(s['fold'] >= -1 for s in samples)}），成对 {len(pairs)}，种子 {leak['seeds']}，设备 {dev}")
    cfg = MacroConfig.from_vocab(vocab, d_model=a.d_model, n_layers=a.n_layers, n_heads=4, d_ff=3 * a.d_model,
                                 dropout=a.dropout, residual=not a.no_residual, lin_boss=a.aux_lin_boss)
    epochs = a.epochs
    if a.smoke:
        for k, v in SMOKE_OVERRIDES.items():
            setattr(cfg, k, v)
        epochs = 2
    steps = None if a.all_steps else tuple(int(x) for x in a.steps_per_run.split(","))
    os.makedirs(a.out, exist_ok=True)
    vocab.save(os.path.join(a.out, "macro_vocab.json"))
    report = {"cfg": cfg.__dict__, "args": {k: v for k, v in vars(a).items() if k not in ("cache", "catalog", "out")},
              "n_samples": len(samples), "seeds": leak["seeds"], "folds": a.folds, "members": []}
    if a.smoke:
        sub = [s for s in samples if s["fold"] > 0][:512]
        report["overfit"] = overfit_check(cfg, sub, ctab, dev)
        log("单批过拟合", report["overfit"])
    folds = [int(x) for x in a.only_folds.split(",")] if a.only_folds else list(range(a.folds))
    for k in folds:
        sp = fold_split(samples, k, a.folds)
        assert_split_no_leak(sp)
        vf = (k + 1) % a.folds
        ptrain = [p for p in pairs if p["fold"] >= 0 and p["fold"] not in (k, vf)]
        if a.smoke:
            sp = {kk: v[: (1024 if kk == "train" else 256)] for kk, v in sp.items()}
            ptrain = ptrain[:64]
        for mode in a.omni.split(","):
            if a.v11_compat:
                opts = Opts(omni_slot_ids(vocab, mode), a.omni_dropout, not a.no_source, a.aux_weight, 0.5, use_tel=False,
                            lin_lr_mult=-1, pair_mode="batch16")
            else:
                opts = Opts(omni_slot_ids(vocab, mode), a.omni_dropout, not a.no_source, a.aux_weight, a.pair_weight,
                            use_tel=not a.no_telemetry, lin_lr_mult=a.lin_lr_mult, pair_mode="epoch",
                            boss_alive_only=a.boss_aux_alive_only)
            tag = f"fold{k}/{mode}"
            model, t_win, info = train_one(cfg, sp["train"], sp["val"], ptrain, ctab, opts, dev, a.seed, epochs,
                                           a.batch_size, a.patience, a.weight_decay, steps, tag, a.max_minutes, lr=a.lr)
            path = os.path.join(a.out, f"member_fold{k}_{mode}.pt")
            save_member(path, model, t_win, {"fold": k, "omni": mode, "use_source": not a.no_source})
            _save_preds(os.path.join(a.out, f"oof_fold{k}_{mode}.npz"), [s["_i"] for s in sp["test"]],
                        predict(model, sp["test"], ctab, opts, dev), t_win)
            if sp["holdout"]:
                _save_preds(os.path.join(a.out, f"hold_fold{k}_{mode}.npz"), [s["_i"] for s in sp["holdout"]],
                            predict(model, sp["holdout"], ctab, opts, dev), t_win)
            info.update({"fold": k, "omni": mode, "n_train": len(sp["train"]), "n_val": len(sp["val"]),
                         "n_test": len(sp["test"]), "n_holdout": len(sp["holdout"]), "n_pairs_train": len(ptrain)})
            if a.smoke:
                info["reload"] = reload_check(path, model, sp["val"], ctab, opts, dev)
                log("保存 / 重载", info["reload"])
            report["members"].append(info)
            if a.finetune_character:
                fc = a.finetune_character
                sub = {kk: [x for x in v if x["character"] == fc] for kk, v in sp.items()}
                pft = [x for x in ptrain if x["character"] == fc]
                state = {kk: v.detach().cpu() for kk, v in model.state_dict().items()}
                ft, t_ft, info_ft = train_one(cfg, sub["train"], sub["val"], pft, ctab, opts, dev, a.seed + 1, a.ft_epochs,
                                              a.batch_size, a.patience, a.weight_decay, steps, tag + "/ft-" + fc, a.max_minutes,
                                              lr=a.lr * a.ft_lr_mult, init_state=state)
                save_member(os.path.join(a.out, f"member_fold{k}_{mode}_ft.pt"), ft, t_ft,
                            {"fold": k, "omni": mode, "finetune": fc})
                _save_preds(os.path.join(a.out, f"oof_fold{k}_{mode}_ft.npz"), [s["_i"] for s in sp["test"]],
                            predict(ft, sp["test"], ctab, opts, dev), t_ft)
                if sp["holdout"]:
                    _save_preds(os.path.join(a.out, f"hold_fold{k}_{mode}_ft.npz"), [s["_i"] for s in sp["holdout"]],
                                predict(ft, sp["holdout"], ctab, opts, dev), t_ft)
                info_ft.update({"fold": k, "omni": mode + "_ft", "n_train": len(sub["train"]), "n_val": len(sub["val"])})
                report["members"].append(info_ft)
            write_json(os.path.join(a.out, "train_report.json"), report)
    report["sec"] = round(time.time() - t0, 1)
    if a.smoke:
        ok = report["overfit"]["ok"] and all(m["reload"]["ok"] for m in report["members"] if "reload" in m)
        report["smoke_ok"] = ok
        log("冒烟", "通过" if ok else "未通过")
    write_json(os.path.join(a.out, "train_report.json"), report)


if __name__ == "__main__":
    main()
