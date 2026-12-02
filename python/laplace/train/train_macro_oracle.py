"""训练局外估值头（规格 3 第 4.5 节 (1) 的价值损失；排序头这次不做）。

按种子 K 折：第 k 折做测试、第 k+1 折做验证（早停看验证集 V_win 加权 AUROC，温度在验证集上拟合），其余训练；
每折把测试折的预测写成「折外预测」，评测脚本 `eval/eval_macro_oracle.py` 只读这些折外预测。
`--variants full,no_omni`：no_omni 去掉 OMNI_UPCOMING 序列与 GLOBAL 里的最终首领嵌入（全知消融）。

损失：w · (BCE(v_win) + 0.5·Huber(σ(v_prog), y_prog, δ=0.1) + 0.5·BCE(v_act) + 0.5·BCE(v_r48))，
w = w_src（束搜索 1.0 / 贪心 0.25）× 同种子防主导 1/sqrt(max(1, M/30))。

用法（数据路径一律走参数）：
  python -m laplace.train.train_macro_oracle --cache target/macro-oracle/cache.pkl --catalog <catalog-v2.json> \
      --out target/macro-oracle/run1 [--smoke]
"""
from __future__ import annotations

import argparse
import copy
import json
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
from ..models.macro_features import CardTable, build_macro_vocab, collate_states
from ..models.macro_oracle import SMOKE_OVERRIDES, MacroConfig, MacroOracleNet, load_member, save_member, write_json
from .losses import fit_temperature

UNK_MASK_P = 0.01
LABELS = ("y_win", "y_prog", "y_act", "y_r48")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def pick_device(name: str | None = None):
    if name:
        return torch.device(name)
    return torch.device("mps") if torch.backends.mps.is_available() else torch.device("cpu")


def batch_of(items, ctab, use_omni, dev, gen=None):
    b = collate_states(items, ctab, use_omni=use_omni)
    if gen is not None:
        for k, vk in (("c_id", "c_valid"), ("r_id", "r_valid"), ("p_id", "p_valid")):
            m = (torch.rand(b[k].shape, generator=gen) < UNK_MASK_P) & b[vk]
            if m.any():
                b[k] = torch.where(m, torch.full_like(b[k], UNK), b[k])
    for k in LABELS + ("w",):
        if k in items[0]:
            b[k] = torch.tensor([float(s[k]) for s in items], dtype=torch.float32)
    return {k: v.to(dev) for k, v in b.items()}


def value_loss(out, b, weight_key="w"):
    w = b[weight_key]
    l_win = F.binary_cross_entropy_with_logits(out["v_win_logit"], b["y_win"], reduction="none")
    l_prog = F.huber_loss(torch.sigmoid(out["v_prog"]), b["y_prog"], delta=0.1, reduction="none")
    l_act = F.binary_cross_entropy_with_logits(out["v_act_logit"], b["y_act"], reduction="none")
    l_r48 = F.binary_cross_entropy_with_logits(out["v_r48_logit"], b["y_r48"], reduction="none")
    per = l_win + 0.5 * l_prog + 0.5 * l_act + 0.5 * l_r48
    W = w.sum().clamp_min(1e-8)
    parts = {"win": float((w * l_win).sum().detach() / W), "prog": float((w * l_prog).sum().detach() / W),
             "act": float((w * l_act).sum().detach() / W), "r48": float((w * l_r48).sum().detach() / W)}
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


@torch.no_grad()
def predict(model, samples, ctab, use_omni, dev, bs=512) -> dict:
    model.eval()
    outs = {k: [] for k in ("v_win_logit", "v_prog", "v_act_logit", "v_r48_logit")}
    for items in iter_batches(samples, bs):
        o = model(batch_of(items, ctab, use_omni, dev))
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


def train_one(cfg, train, val, ctab, use_omni, dev, seed, epochs, bs, patience, wd, tag="", max_minutes=None):
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    gen = torch.Generator().manual_seed(seed)
    model = MacroOracleNet(cfg).to(dev)
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=wd)
    spe = math.ceil(len(train) / bs)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lr_factory(spe * epochs))
    yv = np.array([s["y_win"] for s in val])
    wv = np.array([s["w"] for s in val])
    best, hist, bad, t0 = (-1.0, None, -1), [], 0, time.time()
    for ep in range(epochs):
        model.train()
        tot, n = 0.0, 0
        for items in iter_batches(train, bs, rng):
            b = batch_of(items, ctab, use_omni, dev, gen)
            loss, parts = value_loss(model(b), b)
            if not torch.isfinite(loss):
                raise FloatingPointError(f"{tag} ep{ep} 训练损失非有限 {parts}")
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            sched.step()
            tot += float(loss)
            n += 1
        pv = predict(model, val, ctab, use_omni, dev)
        auc = weighted_auroc(pv["v_win_logit"], yv, wv) or 0.0
        hist.append({"epoch": ep, "train_loss": tot / max(n, 1), "val_auroc_win": auc, "sec": round(time.time() - t0, 1)})
        log(f"{tag} ep{ep} train {tot / max(n, 1):.4f} val AUROC(win) {auc:.4f} {time.time() - t0:.0f}s")
        if auc > best[0] + 1e-5:
            best = (auc, copy.deepcopy({k: v.detach().cpu() for k, v in model.state_dict().items()}), ep)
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
    pv = predict(model, val, ctab, use_omni, dev)
    t_win, _ = fit_temperature(pv["v_win_logit"], yv, wv)
    return model, t_win, {"history": hist, "best_epoch": best[2], "best_val_auroc": best[0], "t_win": t_win,
                          "n_params": sum(p.numel() for p in model.parameters())}


# ---------------------------------------------------------------- 冒烟检查


def overfit_check(cfg, samples, ctab, dev, steps=150, n=64) -> dict:
    torch.manual_seed(7)
    c = copy.deepcopy(cfg)
    c.dropout = 0.0
    m = MacroOracleNet(c).to(dev)
    opt = torch.optim.AdamW(m.parameters(), lr=2e-3, weight_decay=0.0)
    items = samples[:n]
    b = batch_of(items, ctab, True, dev)
    first = None
    # 超额损失：减去标签本身的熵下限（二元标签 0；y_prog 的 Huber 下限 0）
    for i in range(steps):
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


def reload_check(path, model, samples, ctab, use_omni, dev) -> dict:
    m2, _, _ = load_member(path, dev)
    a = predict(model, samples[:128], ctab, use_omni, dev)["v_win_logit"]
    b = predict(m2, samples[:128], ctab, use_omni, dev)["v_win_logit"]
    err = float(np.abs(a - b).max()) if len(a) else 0.0
    return {"max_abs_err": err, "ok": err == 0.0}


def main(argv=None):
    ap = argparse.ArgumentParser(description="训练局外估值头（按种子 K 折）")
    ap.add_argument("--cache", required=True)
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--only-folds", default=None, help="逗号分隔，只跑这些折")
    ap.add_argument("--variants", default="full,no_omni")
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--patience", type=int, default=3)
    ap.add_argument("--batch-size", type=int, default=128)
    ap.add_argument("--seed", type=int, default=101)
    ap.add_argument("--max-minutes", type=float, default=None, help="每个模型的时限")
    ap.add_argument("--d-model", type=int, default=128, help="小档 128 / 标准档 192")
    ap.add_argument("--n-layers", type=int, default=3)
    ap.add_argument("--dropout", type=float, default=0.12)
    ap.add_argument("--weight-decay", type=float, default=3e-2)
    ap.add_argument("--device", default=None)
    ap.add_argument("--smoke", action="store_true")
    a = ap.parse_args(argv)
    dev = pick_device(a.device)
    t0 = time.time()
    cache = load_cache(a.cache)
    cat = Catalog.load(a.catalog)
    vocab = build_macro_vocab(cat)
    table = CardTable()
    table.keys = list(cache["card_keys"])
    ctab = table.arrays(cat, vocab)
    assign(cache, a.folds)
    samples = cache["samples"]
    for i, s in enumerate(samples):
        s["_i"] = i
    leak = assert_folds_no_leak(samples)
    log(f"样本 {len(samples)}，种子 {leak['seeds']}，牌键 {len(table)}，设备 {dev}")
    cfg = MacroConfig.from_vocab(vocab, d_model=a.d_model, n_layers=a.n_layers, n_heads=4, d_ff=3 * a.d_model,
                                 dropout=a.dropout)
    epochs, bs = a.epochs, a.batch_size
    if a.smoke:
        for k, v in SMOKE_OVERRIDES.items():
            setattr(cfg, k, v)
        epochs = 2
    os.makedirs(a.out, exist_ok=True)
    vocab.save(os.path.join(a.out, "macro_vocab.json"))
    report = {"cfg": cfg.__dict__, "n_samples": len(samples), "seeds": leak["seeds"], "folds": a.folds, "members": []}
    if a.smoke:
        sub = [s for s in samples if s["fold"] != 0][:512]
        report["overfit"] = overfit_check(cfg, sub, ctab, dev)
        log("单批过拟合", report["overfit"])
    folds = [int(x) for x in a.only_folds.split(",")] if a.only_folds else list(range(a.folds))
    variants = a.variants.split(",")
    for k in folds:
        sp = fold_split(samples, k, a.folds)
        assert_split_no_leak(sp)
        if a.smoke:
            sp = {kk: v[: (1024 if kk == "train" else 256)] for kk, v in sp.items()}
        for var in variants:
            use_omni = var != "no_omni"
            tag = f"fold{k}/{var}"
            model, t_win, info = train_one(cfg, sp["train"], sp["val"], ctab, use_omni, dev, a.seed, epochs, bs,
                                           a.patience, a.weight_decay, tag, a.max_minutes)
            path = os.path.join(a.out, f"member_fold{k}_{var}.pt")
            save_member(path, model, t_win, {"fold": k, "variant": var})
            pt = predict(model, sp["test"], ctab, use_omni, dev)
            idx = np.array([s["_i"] for s in sp["test"]], dtype=np.int64)
            np.savez(os.path.join(a.out, f"oof_fold{k}_{var}.npz"), idx=idx, t_win=t_win, **pt)
            info.update({"fold": k, "variant": var, "n_train": len(sp["train"]), "n_val": len(sp["val"]),
                         "n_test": len(sp["test"])})
            if a.smoke:
                info["reload"] = reload_check(path, model, sp["val"], ctab, use_omni, dev)
                log("保存 / 重载", info["reload"])
            report["members"].append(info)
            write_json(os.path.join(a.out, "train_report.json"), report)
    report["sec"] = round(time.time() - t0, 1)
    if a.smoke:
        ok = report["overfit"]["ok"] and all(m["reload"]["ok"] for m in report["members"])
        report["smoke_ok"] = ok
        log("冒烟", "通过" if ok else "未通过")
    write_json(os.path.join(a.out, "train_report.json"), report)


if __name__ == "__main__":
    main()
