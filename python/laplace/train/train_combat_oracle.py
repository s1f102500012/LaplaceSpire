"""战斗代理模型训练入口（规格 4.3 / 5）：数据管线 → 词表 → 成员训练（早停、温度缩放）→ 对照基线 →
保存 / 重载核对 → 分层评测报表 → 推理接口试跑。

在 python/ 目录下（要有 torch 的解释器）：

    python -m laplace.train.train_combat_oracle --smoke \\
        --logs <战斗日志目录或文件> [...] --catalog <catalog.json（formatVersion 2）> --out ../target/oracle/smoke

`--smoke` 用规格第 5 节的最小配置（d_model 64、2 层、batch 64、5 epoch、2 个成员 + 5 epoch 基线），
另做单批过拟合、切分泄漏、保存重载、空桶容错等冒烟检查，结果写 `smoke_checks.json`。
不带 `--smoke` 是正式配置（3 成员、最多 30 epoch、早停）。运行产物（检查点、样本缓存、报表）都在 --out 下，不入库。

正则化：`--dropout`（缺省 0.05）与 `--weight-decay`（缺省 1e-2）是 v1 的原值，不传时与已有检查点 / 结果逐位可复现。
设计方建议训练量 3 万场以下取 dropout 0.10~0.15、weight_decay 3e-2（`docs/plan/route-followup-2.md`）。
成员与对照基线用同一组正则化。
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import pickle
import platform
import time
import warnings
from collections import Counter

import numpy as np
import torch

from ..data.catalog import Catalog
from ..data.combat_dataset import NEXT_ROOM_TYPES, F_GLOBAL_CONT, collate, encode, iter_batches, load_records, prepare
from ..data.splits import assert_no_leak, split_and_weight
from ..data.vocab import UNK, build_vocab
from ..eval.eval_combat_oracle import build_report, predict_arrays, to_markdown, write_report
from ..models.combat_oracle import SMOKE_OVERRIDES, OracleConfig, build_model, load_member, save_member
from .losses import LOSS_KEYS, fit_temperature, irreducible_floor, total_loss

MEMBER_SEEDS = [101, 202, 303]
DEFAULT_WEIGHT_DECAY = 1e-2
UNK_MASK_P = 0.01
NEXT_ROOM_DROP_P = 0.30


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- 训练期增强


def augment(b: dict, gen: torch.Generator) -> dict:
    """CPU 上做：牌 / 遗物 / 药水的实体 ID 以 1% 换成 <UNK>；30% 的样本整段清零下一层房型。"""
    b = dict(b)
    for k, vk in (("c_id", "c_valid"), ("r_id", "r_valid"), ("p_id", "p_valid")):
        m = (torch.rand(b[k].shape, generator=gen) < UNK_MASK_P) & b[vk]
        if m.any():
            b[k] = torch.where(m, torch.full_like(b[k], UNK), b[k])
    drop = torch.rand(b["g_cont"].shape[0], generator=gen) < NEXT_ROOM_DROP_P
    if drop.any():
        g = b["g_cont"].clone()
        g[drop, F_GLOBAL_CONT:F_GLOBAL_CONT + len(NEXT_ROOM_TYPES)] = 0.0
        b["g_cont"] = g
    return b


def to_dev(b: dict, dev) -> dict:
    return {k: v.to(dev) for k, v in b.items()}


# ---------------------------------------------------------------- 训练一个模型


def lr_lambda_factory(total: int, warmup_frac: float = 0.05, lr: float = 1e-3, lr_min: float = 1e-5):
    warm = max(1, int(total * warmup_frac))

    def f(step):
        if step < warm:
            return (step + 1) / warm
        p = min(1.0, (step - warm) / max(1, total - warm))
        return (lr_min + 0.5 * (lr - lr_min) * (1 + math.cos(math.pi * p))) / lr

    return f


@torch.no_grad()
def eval_loss(model, enc, dev, weight_key="w_cw", bs=512) -> dict:
    model.eval()
    tot, parts, W = 0.0, Counter(), 0.0
    for i in range(0, len(enc), bs):
        b = collate(enc[i: i + bs], dev)
        out = model(b)
        for k, v in out.items():
            if not torch.isfinite(v).all():
                raise FloatingPointError(f"验证输出 {k} 出现 NaN / Inf")
        l, p = total_loss(out, b, weight_key)
        w = float(b[weight_key].sum())
        tot += float(l) * w
        for k in LOSS_KEYS:
            parts[k] += float(p[k]) * w
        W += w
    W = max(W, 1e-8)
    return {"total": tot / W, **{k: parts[k] / W for k in LOSS_KEYS}}


def train_one(kind, cfg, train_enc, val_enc, dev, seed, epochs, batch_size, patience=5, max_minutes=None, tag="",
              weight_decay=DEFAULT_WEIGHT_DECAY):
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    gen = torch.Generator().manual_seed(seed)
    model = build_model(kind, cfg).to(dev)
    n_params = sum(p.numel() for p in model.parameters())
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=weight_decay)
    steps_per_epoch = math.ceil(len(train_enc) / batch_size)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lr_lambda_factory(steps_per_epoch * epochs))
    best = (float("inf"), None, -1)
    hist = []
    bad = 0
    t0 = time.time()
    for ep in range(epochs):
        model.train()
        acc, n, gmax = Counter(), 0, 0.0
        for items in iter_batches(train_enc, batch_size, rng):
            b = to_dev(augment(collate(items), gen), dev)
            out = model(b)
            loss, parts = total_loss(out, b, "w")
            if not torch.isfinite(loss):
                raise FloatingPointError(f"{tag} 第 {ep} 轮训练损失非有限：{parts}")
            opt.zero_grad(set_to_none=True)
            loss.backward()
            gn = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            if not torch.isfinite(gn):
                raise FloatingPointError(f"{tag} 第 {ep} 轮梯度范数非有限")
            gmax = max(gmax, float(gn))
            opt.step()
            sched.step()
            acc["total"] += loss.item()
            for k in LOSS_KEYS:
                acc[k] += float(parts[k])
            n += 1
        tr = {k: v / max(n, 1) for k, v in acc.items()}
        va = eval_loss(model, val_enc, dev, "w_cw")
        va_raw = eval_loss(model, val_enc, dev, "w")
        hist.append({"epoch": ep, "train": tr, "val_cw": va, "val_w": va_raw, "grad_norm_max": gmax, "sec": round(time.time() - t0, 1)})
        log(f"{tag} ep{ep} train {tr['total']:.4f} val_cw {va['total']:.4f} (win {va['win']:.3f} hp {va['hp']:.3f} pot {va['pot']:.3f}) |g|max {gmax:.2f}")
        if va["total"] < best[0] - 1e-6:
            best = (va["total"], copy.deepcopy({k: v.detach().cpu() for k, v in model.state_dict().items()}), ep)
            bad = 0
        else:
            bad += 1
            if bad >= patience:
                log(f"{tag} 早停于 ep{ep}（最好 ep{best[2]}）")
                break
        if max_minutes and (time.time() - t0) / 60 > max_minutes:
            log(f"{tag} 到时限 {max_minutes} 分钟，停")
            break
    model.load_state_dict(best[1])
    model.eval()
    return model, {"history": hist, "best_epoch": best[2], "best_val_cw": best[0], "n_params": n_params,
                   "sec": round(time.time() - t0, 1)}


def fit_member_temperature(model, val_enc, val_samples, dev):
    pa = predict_arrays([(model, 1.0)], val_enc, dev)
    y = np.array([s["y_win"] for s in val_samples])
    w = np.array([s["w_cw"] for s in val_samples])
    return fit_temperature(pa["logits"][0], y, w)


# ---------------------------------------------------------------- 冒烟检查


def overfit_check(cfg, enc, dev, steps=100, n=64, seed=7) -> dict:
    """固定 64 条样本训 100 步（无增强、无 dropout），总损失应下降 ≥ 80%。"""
    torch.manual_seed(seed)
    c = copy.deepcopy(cfg)
    c.dropout = 0.0
    model = build_model("oracle", c).to(dev)
    model.train()
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=0.0)
    b = collate(enc[:n], dev)
    floor = irreducible_floor(b, "w")
    first = last = None
    curve = []
    for i in range(steps):
        out = model(b)
        loss, _ = total_loss(out, b, "w")
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step()
        v = loss.item()
        first = v if first is None else first
        last = v
        if i % 10 == 0 or i == steps - 1:
            curve.append(round(v, 4))
    drop = 1.0 - last / first
    excess_drop = 1.0 - (last - floor) / max(first - floor, 1e-8)
    return {"first": first, "last": last, "drop_raw": drop, "floor_hl_entropy": floor, "drop_excess": excess_drop,
            "pass": excess_drop >= 0.80, "pass_raw": drop >= 0.80, "curve": curve, "n": min(n, len(enc))}


def reload_check(path, model, enc, dev) -> dict:
    m2, _, _ = load_member(path, dev)
    model.eval()
    with torch.no_grad():
        b = collate(enc[:256], dev)
        o1, o2 = model(b), m2(b)
        diff = max(float((o1[k] - o2[k]).abs().max()) for k in o1)
    return {"max_abs_diff": diff, "pass": diff < 1e-5}


def empty_bucket_check(samples, pred, base) -> dict:
    """取验证集里的全胜子集（0 败局）出报表，AUROC 应记为 None 而不是崩溃。"""
    idx = [i for i, s in enumerate(samples) if s["y_win"] >= 0.5][:200]
    if not idx:
        return {"pass": None, "note": "验证集没有胜场"}
    sub = [samples[i] for i in idx]
    sp = {k: (v[idx] if isinstance(v, np.ndarray) and v.ndim >= 1 and v.shape[0] == len(samples) else v) for k, v in pred.items() if k not in ("logits", "p_win_members")}
    sb = None if base is None else {k: (v[idx] if isinstance(v, np.ndarray) and v.ndim >= 1 and v.shape[0] == len(samples) else v) for k, v in base.items() if k not in ("logits", "p_win_members")}
    rep = build_report(sub, sp, sb, title="全胜子集")
    md = to_markdown(rep)
    au = rep["overall"]["cluster_weighted"]["auroc_win"]
    return {"pass": au is None and "N/A" in md, "auroc_win": au, "n": len(sub)}


# ---------------------------------------------------------------- 主流程


def build_data(args, stats):
    recs = load_records(args.logs, macro_join=not args.no_macro_join, stats=stats)
    if not recs:
        raise SystemExit(f"--logs 里没有找到战斗日志：{args.logs}")
    samples = prepare(recs, stats)
    holdout = set()
    if args.holdout_seeds:
        with open(args.holdout_seeds) as f:
            holdout = {l.strip() for l in f if l.strip() and not l.startswith("#")}
    splits = split_and_weight(samples, holdout, stats=stats)
    return splits


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--logs", nargs="+", required=True, help="战斗日志目录（递归找 *.combat.jsonl）或文件")
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--device", default="mps" if torch.backends.mps.is_available() else "cpu")
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--members", type=int, default=None)
    ap.add_argument("--epochs", type=int, default=None)
    ap.add_argument("--batch-size", type=int, default=None)
    ap.add_argument("--patience", type=int, default=5)
    ap.add_argument("--holdout-seeds", default=None, help="每行一颗种子名，永远不进数据集")
    ap.add_argument("--no-macro-join", action="store_true", help="不从局外轨迹补领域 / 遗物层数与计数")
    ap.add_argument("--no-baseline", action="store_true")
    ap.add_argument("--max-minutes", type=float, default=None, help="每个模型的训练时限")
    ap.add_argument("--subsample", type=float, default=0.9, help="每个成员对训练集的无放回子采样比例")
    ap.add_argument("--dropout", type=float, default=None,
                    help=f"Transformer 块与基线的 dropout（缺省 {OracleConfig.dropout}；3 万场以下建议 0.10~0.15）")
    ap.add_argument("--weight-decay", type=float, default=DEFAULT_WEIGHT_DECAY,
                    help=f"AdamW 权重衰减（缺省 {DEFAULT_WEIGHT_DECAY}；3 万场以下建议 3e-2）")
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    if os.path.exists(os.path.join(args.out, "member_0.pt")):
        raise SystemExit(f"{args.out} 里已有检查点，不覆盖；换一个 --out")
    dev = torch.device(args.device)
    warnings.simplefilter("once")
    T0 = time.time()
    stats = Counter()
    cat = Catalog.load(args.catalog)
    if not cat.has_vars:
        log("警告：静态目录没有数值（formatVersion 1？），数值特征全部按缺失处理")

    splits = build_data(args, stats)
    leak = assert_no_leak(splits)
    log("数据：", dict(stats))
    with open(os.path.join(args.out, "samples.pkl"), "wb") as f:
        pickle.dump(splits, f)

    vocab = build_vocab(cat, splits["train"], verbose=True)
    vocab.save(os.path.join(args.out, "vocab.json"))
    vocab.warn_oov = False
    enc = {k: [encode(s, cat, vocab) for s in v] for k, v in splits.items()}
    oov = vocab.oov_report()
    vocab.oov.clear()
    log("词表外：", oov)

    n_train = len(enc["train"])
    reg = {} if args.dropout is None else {"dropout": args.dropout}
    if args.smoke:
        cfg = OracleConfig.from_vocab(vocab, **SMOKE_OVERRIDES, **reg)
        members = args.members or 2
        epochs = args.epochs or 5
        bs = args.batch_size or 64
    else:
        cfg = OracleConfig.from_vocab(vocab, **reg)
        members = args.members or 3
        epochs = args.epochs or 30
        bs = args.batch_size or (256 if n_train >= 10000 else 64)
    meta = {
        "config": cfg.__dict__, "members": members, "epochs": epochs, "batch_size": bs, "weight_decay": args.weight_decay, "device": str(dev),
        "torch": torch.__version__, "python": platform.python_version(), "smoke": args.smoke,
        "data_stats": dict(stats), "leak_check": leak, "oov_encode": oov,
        "label_stats": {k: {"n": len(v), "losses": int(sum(1 for s in v if s["y_win"] < 0.5)),
                            "clusters": len({s["cluster"] for s in v}), "groups": len({s["group"] for s in v})}
                        for k, v in splits.items()},
    }
    checks = {"leak": {"pass": True, **leak}}
    if len(enc["val"]) == 0 or n_train == 0:
        raise SystemExit("训练集或验证集为空")

    if args.smoke:
        log("单批过拟合检查…")
        checks["overfit"] = overfit_check(cfg, enc["train"], dev)
        log("过拟合：", checks["overfit"])

    member_info = []
    trained = []
    for i in range(members):
        seed = MEMBER_SEEDS[i % len(MEMBER_SEEDS)] + 1000 * (i // len(MEMBER_SEEDS))
        r = np.random.default_rng(seed)
        k = max(1, int(round(args.subsample * n_train)))
        sub = [enc["train"][j] for j in sorted(r.choice(n_train, k, replace=False))]
        model, info = train_one("oracle", cfg, sub, enc["val"], dev, seed, epochs, bs, args.patience, args.max_minutes, tag=f"成员{i}",
                                weight_decay=args.weight_decay)
        t, nll = fit_member_temperature(model, enc["val"], splits["val"], dev)
        info.update({"seed": seed, "n_train": len(sub), "t_win": t, "val_nll_after_T": nll})
        path = os.path.join(args.out, f"member_{i}.pt")
        save_member(path, model, t, {"seed": seed})
        member_info.append(info)
        trained.append((model, t))
        log(f"成员{i} 温度 T={t:.3f}")

    base_model, base_info = None, None
    if not args.no_baseline:
        bcfg = copy.deepcopy(cfg)
        base_model, base_info = train_one("baseline", bcfg, enc["train"], enc["val"], dev, MEMBER_SEEDS[0], epochs, bs, args.patience, args.max_minutes, tag="基线",
                                         weight_decay=args.weight_decay)
        bt, bnll = fit_member_temperature(base_model, enc["val"], splits["val"], dev)
        base_info.update({"t_win": bt, "val_nll_after_T": bnll})
        save_member(os.path.join(args.out, "baseline.pt"), base_model, bt, {"seed": MEMBER_SEEDS[0]})

    checks["reload"] = reload_check(os.path.join(args.out, "member_0.pt"), trained[0][0], enc["val"], dev)
    log("重载核对：", checks["reload"])

    notes = [f"同机有其它负载；耗时只当量级。设备 {dev}，torch {torch.__version__}。",
             "冒烟配置（规格第 5 节），数据量太少，只判断链路是否正确，不据此下性能结论。" if args.smoke else "正式配置。",
             f"正则化：dropout {cfg.dropout}，weight_decay {args.weight_decay}。"]
    reports = {}
    for sp in ("val", "test"):
        if not enc[sp]:
            continue
        pred = predict_arrays(trained, enc[sp], dev)
        base = predict_arrays([(base_model, base_info["t_win"])], enc[sp], dev) if base_model is not None else None
        rep = build_report(splits[sp], pred, base, title=f"{os.path.basename(os.path.normpath(args.out))} / {sp}", notes=notes,
                           n_train=len(splits["train"]), split=sp)
        write_report(rep, args.out, f"eval_report_{sp}")
        reports[sp] = rep
        if sp == "val":
            if args.smoke:
                checks["empty_bucket"] = empty_bucket_check(splits["val"], pred, base)
            ow = rep["overall"]["cluster_weighted"]
            if rep.get("data_volume"):
                log("数据量判据：", rep["data_volume"]["line"])
            log(f"验证集（cluster_weighted）：auroc {ow.get('auroc_win')} ece {ow.get('ece_win')} hp_mae {ow.get('hp_mae')} 基线 {ow.get('baseline_hp_mae')} gain {ow.get('mae_gain%')}")

    # 推理接口试跑：用测试样本里的真实观测造查询
    checks["predict_batch"] = predict_batch_check(args.out, cat, dev)

    all_finite = all(np.isfinite(h["train"]["total"]) and np.isfinite(h["val_cw"]["total"]) and np.isfinite(h["grad_norm_max"])
                     for info in member_info + ([base_info] if base_info else []) for h in info["history"])
    checks["finite"] = {"pass": bool(all_finite)}
    meta.update({"members_info": member_info, "baseline_info": base_info, "checks": checks,
                 "total_sec": round(time.time() - T0, 1)})
    with open(os.path.join(args.out, "train_meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1, default=float)
    with open(os.path.join(args.out, "smoke_checks.json" if args.smoke else "checks.json"), "w") as f:
        json.dump(checks, f, ensure_ascii=False, indent=1, default=float)
    log("检查：", {k: v.get("pass") for k, v in checks.items()})
    log(f"合计 {time.time() - T0:.0f} s")


def predict_batch_check(out_dir, cat, dev) -> dict:
    from ..models.combat_oracle import CombatOracleEnsemble
    from ..models.query import CombatQuery

    here = os.path.dirname(os.path.abspath(__file__))
    obs_path = os.path.join(here, "..", "..", "tests", "data", "map.json")
    if not os.path.exists(obs_path):
        return {"pass": None, "note": "没有观测样本"}
    with open(obs_path) as f:
        obs = json.load(f)["observation"]
    ens = CombatOracleEnsemble.load(out_dir, cat, device=dev)
    qs = [CombatQuery(obs=obs, encounter=e) for e in ["NIBBITS_WEAK", "BYGONE_EFFIGY_ELITE"]]
    boss = [e for e, m in cat.encounters.items() if m.get("roomType") == "Boss"][:1]
    qs += [CombatQuery(obs=obs, encounter=boss[0], target_act=2, override_hp=int(0.8 * obs["player"]["maxHp"]))] if boss else []
    qs += [CombatQuery(obs=obs, encounter="NOT_A_REAL_ENCOUNTER")]
    preds = ens.predict_batch(qs)
    ok = len(preds) == len(qs) and all(0 <= p.p_win <= 1 and np.isfinite(p.hp_loss_mean) and abs(sum(p.hp_loss_probs) - 1) < 1e-3 for p in preds)
    return {"pass": bool(ok), "n": len(preds), "sample": [{"encounter": q.encounter, "p_win": p.p_win, "p_win_std": p.p_win_std,
                                                          "hp_loss_mean": p.hp_loss_mean, "potion_used_probs": p.potion_used_probs}
                                                         for q, p in zip(qs, preds)], "oov": preds[0].oov if preds else {}}


if __name__ == "__main__":
    main()
