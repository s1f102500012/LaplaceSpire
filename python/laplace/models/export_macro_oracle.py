"""把局外估值头导出成纯 NumPy 推理用的 `<名字>.npz` + `<名字>.json`（格式见 macro_oracle_np.py）。

两种来源：
1. 训练检查点（需要 PyTorch，只在本机导出时用）：
   python -m laplace.models.export_macro_oracle --ckpt <训练输出目录>/member_fold0_boss.pt --out <输出前缀>
   同目录的 macro_vocab.json、train_report.json 自动读取（全知模式、是否用来源 / 遥测）。导出 A、B 两档。
2. 安全线性模型（不需要 PyTorch）：在样本缓存上拟合受限逻辑回归，只用 V_0 牌组分、升级比例、遗物数、生命比例、最大生命、
   金币、诅咒数与 8 维遥测（不用攻击 / 技能 / 能力占比与 V_0 总分，它们共线、符号不稳），每个来源一个截距：
   python -m laplace.models.export_macro_oracle --safe-linear --cache <cache.pkl> --catalog <catalog-v2.json> --out <输出前缀> \
       [--clamp-wrong-sign]
   报告每项系数与先验方向；--clamp-wrong-sign 把符号与先验相反的项钳为 0 后重拟合。只导出 A 档。
"""
from __future__ import annotations

import argparse
import json
import os

import numpy as np

from .macro_features import F_LIN, F_TEL, LIN_NAMES

TEL_NAMES = ["act_mean_loss", "has_act_combat", "last_boss_loss", "has_boss", "elites_cum", "potions_cum", "zero_loss_frac",
             "combats_cum"]
# 安全线性模型的输入与先验方向（+1 越大越好、-1 越大越差、0 不设先验）
SAFE_LIN = {"v0_deck": 1, "upgraded_frac": 1, "relic_cnt": 1, "hp_frac": 1, "max_hp": 1, "gold": 1, "curse_cnt": -1}
SAFE_TEL = {"act_mean_loss": -1, "has_act_combat": 0, "last_boss_loss": -1, "has_boss": 0, "elites_cum": 1, "potions_cum": 0,
            "zero_loss_frac": 1, "combats_cum": 1}


def _write(out, W: dict, meta: dict):
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    np.savez(out + ".npz", **{k: np.asarray(v, np.float32) for k, v in W.items()})
    with open(out + ".json", "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)


def export_ckpt(ckpt: str, out: str, source: str = "beam") -> dict:
    import torch

    d = os.path.dirname(os.path.abspath(ckpt))
    ck = torch.load(ckpt, map_location="cpu", weights_only=False)
    with open(os.path.join(d, "macro_vocab.json")) as f:
        vocab = json.load(f)
    args = {}
    rp = os.path.join(d, "train_report.json")
    if os.path.exists(rp):
        with open(rp) as f:
            args = json.load(f).get("args") or {}
    extra = ck.get("extra") or {}
    omni = str(extra.get("omni", "boss")).replace("_ft", "")
    W = {k: v.detach().cpu().numpy() for k, v in ck["state"].items()}
    meta = {"format": 1, "modes": ["lin", "full"], "cfg": ck["cfg"], "vocab": vocab, "omni": omni,
            "use_source": bool(extra.get("use_source", not args.get("no_source", False))),
            "use_tel": not args.get("no_telemetry", False) and not args.get("v11_compat", False),
            "source": source, "t_win": float(ck["t_win"]), "t_lin": 1.0, "lin_names": LIN_NAMES, "tel_names": TEL_NAMES,
            "notes": f"from {os.path.basename(d)}/{os.path.basename(ckpt)}"}
    _write(out, W, meta)
    return meta


def fit_safe_linear(cache: dict, cat, clamp_wrong_sign=False, l2=1e-2, n_folds=5) -> dict:
    from ..data.macro_dataset import assign
    from ..eval.calibration import weighted_auroc
    from ..eval.eval_macro_oracle import apply_logreg, fit_logreg, seed_equal_weights
    from .macro_features import G_CAT_SOURCE, build_macro_vocab

    sources = sorted({r.get("source") for r in cache["runs"] if r.get("source")})
    vocab = build_macro_vocab(cat, sources=sources)
    assign(cache, n_folds)
    smp = cache["samples"]
    xl = np.stack([s["x_lin"] for s in smp]).astype(np.float64)
    xt = np.stack([s["x_tel"] for s in smp]).astype(np.float64)
    li = [LIN_NAMES.index(k) for k in SAFE_LIN]
    names = list(SAFE_LIN) + list(SAFE_TEL)
    prior = np.array(list(SAFE_LIN.values()) + list(SAFE_TEL.values()))
    X0 = np.hstack([xl[:, li], xt])
    src_ids = np.array([int(s["g_cat"][G_CAT_SOURCE]) for s in smp])
    us = sorted(set(src_ids.tolist()))
    S = np.zeros((len(smp), len(us)))
    S[np.arange(len(smp)), [us.index(i) for i in src_ids]] = 1
    y = np.array([s["y_win"] for s in smp])
    w = np.array([s["w"] for s in smp])
    fold = np.array([s["fold"] for s in smp])
    keep = np.ones(len(names), bool)

    def fit(mask_rows, keep):
        X = np.hstack([X0[:, keep], S])
        # 每个来源一个截距：不再另加全局截距（fit_logreg 自带一个，与来源独热共线，靠 l2 定住）
        return fit_logreg(X[mask_rows], y[mask_rows], w[mask_rows], l2=l2), X

    beta, X = fit(np.ones(len(smp), bool), keep)
    coef = dict(zip(names, beta[:len(names)]))
    wrong = [n for n, p, b in zip(names, prior, beta[:len(names)]) if p != 0 and np.sign(b) == -p]
    if clamp_wrong_sign and wrong:
        keep = np.array([n not in wrong for n in names])
        beta, X = fit(np.ones(len(smp), bool), keep)
    # 折外区分度（与评测脚本同口径：每切片按种子等权）
    oof = np.full(len(smp), np.nan)
    for k in range(n_folds):
        b_, Xk = fit(fold != k, keep)
        oof[fold == k] = apply_logreg(b_, Xk[fold == k])
    fam = np.array([s["family"] for s in smp])
    fl = np.array([s["floor"] for s in smp])
    sk = np.array([s["seed_key"] for s in smp])
    auc = {}
    for f in ("beam", "greedy"):
        for nm, (lo, hi) in (("all", (0, 99)), ("f12-33", (12, 33))):
            m = (fam == f) & (fl >= lo) & (fl <= hi)
            auc[f"{f}:{nm}"] = weighted_auroc(oof[m], y[m], seed_equal_weights(sk[m]))
    # 拼成导出格式：线性项权重（其余位置 0）、遥测权重、角色 0、来源截距
    full = np.zeros(len(names))
    full[keep] = beta[:keep.sum()]
    src_b = beta[keep.sum():keep.sum() + len(us)] + beta[-1]
    lin_w = np.zeros(F_LIN)
    for j, k in enumerate(SAFE_LIN):
        lin_w[LIN_NAMES.index(k)] = full[j]
    tel_w = full[len(SAFE_LIN):]
    nh = 7
    W = {"lin.weight": np.zeros((nh, F_LIN)), "lin.bias": np.zeros(nh), "lin_tel.weight": np.zeros((nh, F_TEL)),
         "lin_char.weight": np.zeros((vocab.size("character"), nh)), "lin_src.weight": np.zeros((vocab.size("source"), nh))}
    W["lin.weight"][0] = lin_w
    W["lin_tel.weight"][0] = tel_w
    for i, sid in enumerate(us):
        W["lin_src.weight"][sid, 0] = src_b[i]
    meta = {"format": 1, "modes": ["lin"], "cfg": {"n_character": vocab.size("character"), "n_source": vocab.size("source")},
            "vocab": vocab.to_json(), "omni": "none", "use_source": True, "use_tel": True, "source": "beam", "t_lin": 1.0,
            "lin_names": LIN_NAMES, "tel_names": TEL_NAMES,
            "notes": "safe linear: " + ", ".join(names) + ("; clamped: " + ",".join(wrong) if clamp_wrong_sign and wrong else "")}
    report = {"coef": {k: float(v) for k, v in coef.items()}, "prior": dict(zip(names, prior.tolist())), "wrong_sign": wrong,
              "clamped": bool(clamp_wrong_sign and wrong), "final_coef": dict(zip(names, full.tolist())),
              "source_intercepts": {vocab.tables["source"][sid]: float(src_b[i]) for i, sid in enumerate(us)}, "oof_auroc": auc}
    return {"W": W, "meta": meta, "report": report, "oof": oof, "fold": fold}


def save_oof(res: dict, out_dir: str, n_folds: int = 5) -> None:
    """安全线性模型的折外预测写成训练脚本同格式的 oof_fold{k}_lin.npz，供 eval_macro_oracle --run 名字=目录:lin 并排。
    只有通关头有意义：r48 / act / prog 三个头填同一个通关 logit，评测时只看 y_win 的行。"""
    os.makedirs(out_dir, exist_ok=True)
    p = np.clip(res["oof"], 1e-6, 1 - 1e-6)
    logit = np.log(p / (1 - p)).astype(np.float32)
    for k in range(n_folds):
        idx = np.nonzero(res["fold"] == k)[0]
        np.savez(os.path.join(out_dir, f"oof_fold{k}_lin.npz"), idx=idx.astype(np.int64), t_win=1.0, v_win_logit=logit[idx],
                 v_r48_logit=logit[idx], v_act_logit=logit[idx], v_prog=logit[idx])


def main(argv=None):
    ap = argparse.ArgumentParser(description="导出局外估值头给纯 NumPy 推理")
    ap.add_argument("--out", required=True, help="输出前缀（写 <前缀>.npz 与 <前缀>.json）")
    ap.add_argument("--ckpt", default=None)
    ap.add_argument("--safe-linear", action="store_true")
    ap.add_argument("--cache", default=None)
    ap.add_argument("--catalog", default=None)
    ap.add_argument("--clamp-wrong-sign", action="store_true")
    ap.add_argument("--oof-out", default=None, help="--safe-linear：另把折外预测写到这个目录（oof_fold{k}_lin.npz），给评测脚本并排")
    a = ap.parse_args(argv)
    if a.safe_linear:
        from ..data.catalog import Catalog
        from ..data.macro_dataset import load_cache

        res = fit_safe_linear(load_cache(a.cache), Catalog.load(a.catalog), a.clamp_wrong_sign)
        _write(a.out, res["W"], res["meta"])
        if a.oof_out:
            save_oof(res, a.oof_out)
        with open(a.out + ".report.json", "w") as f:
            json.dump(res["report"], f, ensure_ascii=False, indent=1)
        print(json.dumps(res["report"], ensure_ascii=False, indent=1))
    else:
        meta = export_ckpt(a.ckpt, a.out)
        print(json.dumps({k: v for k, v in meta.items() if k not in ("vocab", "cfg")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
