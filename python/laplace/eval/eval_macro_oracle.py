"""局外估值头的离线评测（规格 3 第 4.6 节价值部分）：只用按种子 K 折的折外预测。

对照（同一批留出状态上算）：
- V_0：束搜索的手写节点总分 `search/scoring.node_scores(...)["total"]`（抽样本时已算好存进缓存；四个分量都能从观测与目录算出）；
  它是分数不是概率，AUROC 直接用；ECE 用训练折上拟合的一维逻辑回归（Platt）换成概率后再算；
- 只用生命比例；只用层数；生命比例 + 层数 + 角色的逻辑回归（训练折上拟合，同样的样本权重）。

切片：束搜索轨迹与贪心轨迹分开；全程 / 第 1~11、12~33、34~47 层 / 第一、二、三幕。
权重：每个切片里「按种子等权」（每颗种子在该切片的样本总权为 1）。
指标：V_win 对 y_win 的 AUROC 与 ECE；以及对 y_r48（打到第三幕首领）的 AUROC（模型另报 v_r48 头）；
另给「同层内 AUROC」：逐层算 AUROC 再按种子权重平均，去掉「层数越高越像赢」的混杂，最接近束搜索在同一深度比较分支的用法。
折间波动：每折单独算一遍，报均值 ± 标准差（折内种子少，单折数字噪声大）。
"""
from __future__ import annotations

import argparse
import json
import os
from collections import defaultdict

import numpy as np

from ..data.macro_dataset import assign, load_cache
from .calibration import ece, weighted_auroc

SEGMENTS = {"all": (0, 99), "f01-11": (1, 11), "f12-33": (12, 33), "f34-47": (34, 47)}
ACTS = {"act1": 1, "act2": 2, "act3": 3}
CHARS = ["DEFECT", "FOOL", "IRONCLAD", "NECROBINDER", "REGENT", "SILENT"]


def sigmoid(x):
    return 1.0 / (1.0 + np.exp(-np.clip(x, -40, 40)))


def fit_logreg(X, y, w, l2=1e-3, iters=50):
    """带权逻辑回归（牛顿法，numpy float64），返回系数（最后一维是截距）。"""
    X = np.hstack([X, np.ones((len(X), 1))])
    beta = np.zeros(X.shape[1])
    w = w / w.mean()
    for _ in range(iters):
        p = sigmoid(X @ beta)
        g = X.T @ (w * (p - y)) + l2 * beta
        H = (X * (w * p * (1 - p))[:, None]).T @ X + l2 * np.eye(X.shape[1])
        step = np.linalg.solve(H, g)
        beta -= step
        if np.abs(step).max() < 1e-8:
            break
    return beta


def apply_logreg(beta, X):
    return sigmoid(np.hstack([X, np.ones((len(X), 1))]) @ beta)


def seed_equal_weights(seed_keys: np.ndarray) -> np.ndarray:
    u, inv, cnt = np.unique(seed_keys, return_inverse=True, return_counts=True)
    return 1.0 / cnt[inv]


def within_floor_auroc(score, y, w, floors):
    tot, acc = 0.0, 0.0
    for f in np.unique(floors):
        m = floors == f
        a = weighted_auroc(score[m], y[m], w[m])
        if a is None:
            continue
        ww = w[m].sum()
        acc += a * ww
        tot += ww
    return acc / tot if tot > 0 else None


def load_oof(run_dir: str, variant: str, n: int, n_folds: int) -> dict:
    out = {k: np.full(n, np.nan) for k in ("p_win", "p_r48", "p_act", "p_prog", "logit_win")}
    for k in range(n_folds):
        p = os.path.join(run_dir, f"oof_fold{k}_{variant}.npz")
        if not os.path.exists(p):
            continue
        z = np.load(p)
        idx = z["idx"]
        t = float(z["t_win"])
        out["logit_win"][idx] = z["v_win_logit"]
        out["p_win"][idx] = sigmoid(z["v_win_logit"] / t)
        out["p_r48"][idx] = sigmoid(z["v_r48_logit"])
        out["p_act"][idx] = sigmoid(z["v_act_logit"])
        out["p_prog"][idx] = sigmoid(z["v_prog"])
    return out


def baseline_scores(S: dict, folds: np.ndarray, n_folds: int, label: str) -> dict:
    """每折在其余折上拟合，返回折外概率：hp、floor、lr_hp_floor_char、v0_platt。"""
    n = len(folds)
    hp, fl, v0 = S["hp_frac"], S["floor"] / 50.0, S["v0_total"]
    ch = np.stack([(S["character"] == c).astype(float) for c in CHARS], 1)
    feats = {"hp": hp[:, None], "floor": fl[:, None], "lr_hp_floor_char": np.hstack([hp[:, None], fl[:, None], ch]),
             "v0_platt": (v0[:, None] - 100.0) / 50.0}
    y, w = S[label], S["w"]
    out = {k: np.full(n, np.nan) for k in feats}
    for k in range(n_folds):
        te, tr = folds == k, folds != k
        if not te.any():
            continue
        for name, X in feats.items():
            beta = fit_logreg(X[tr], y[tr], w[tr])
            out[name][te] = apply_logreg(beta, X[te])
    return out


def evaluate(cache, runs: dict[str, str], n_folds: int = 5) -> dict:
    assign(cache, n_folds)
    smp = cache["samples"]
    runs_meta = cache["runs"]
    S = {
        "family": np.array([s["family"] for s in smp]),
        "seed_key": np.array([s["seed_key"] for s in smp]),
        "fold": np.array([s["fold"] for s in smp]),
        "floor": np.array([s["floor"] for s in smp], dtype=float),
        "act": np.array([s["act"] for s in smp]),
        "hp_frac": np.array([s["hp_frac"] for s in smp]),
        "v0_total": np.array([s["v0_total"] for s in smp]),
        "y_win": np.array([s["y_win"] for s in smp]),
        "y_r48": np.array([s["y_r48"] for s in smp]),
        "w": np.array([s["w"] for s in smp]),
        "character": np.array([runs_meta[s["run"]]["character"] for s in smp]),
    }
    n = len(smp)
    methods = {}
    for var, d in runs.items():
        oof = load_oof(d, var, n, n_folds)
        methods[f"model_{var}"] = {"y_win": oof["p_win"], "y_r48": oof["p_r48"], "_r48_by_win": oof["p_win"]}
    base = {lab: baseline_scores(S, S["fold"], n_folds, lab) for lab in ("y_win", "y_r48")}
    # 原始分数（AUROC 用）：V_0、hp、floor 用原始值；逻辑回归用概率
    raw = {"v0": S["v0_total"], "hp": S["hp_frac"], "floor": S["floor"]}
    rows = []
    slices = [(f, sk, SEGMENTS[sk], None) for f in ("beam", "greedy") for sk in SEGMENTS]
    slices += [(f, a, None, ACTS[a]) for f in ("beam", "greedy") for a in ACTS]
    for fam, sname, seg, act in slices:
        m0 = S["family"] == fam
        if seg is not None:
            m0 &= (S["floor"] >= seg[0]) & (S["floor"] <= seg[1])
        if act is not None:
            m0 &= S["act"] == act
        for lab in ("y_win", "y_r48"):
            cand = {}
            for mk, mv in methods.items():
                cand[mk] = (mv[lab], mv[lab])
                if lab == "y_r48":
                    cand[mk + "(v_win)"] = (mv["_r48_by_win"], None)
            cand["V0"] = (raw["v0"], base[lab]["v0_platt"])
            cand["hp_only"] = (raw["hp"], base[lab]["hp"])
            cand["floor_only"] = (raw["floor"], base[lab]["floor"])
            cand["LR(hp+floor+char)"] = (base[lab]["lr_hp_floor_char"], base[lab]["lr_hp_floor_char"])
            for name, (score, prob) in cand.items():
                m = m0 & np.isfinite(score)
                if prob is not None:
                    m &= np.isfinite(prob)
                if m.sum() == 0:
                    continue
                w = seed_equal_weights(S["seed_key"][m])
                y = S[lab][m]
                r = {"family": fam, "slice": sname, "label": lab, "method": name, "n": int(m.sum()),
                     "seeds": int(len(np.unique(S["seed_key"][m]))), "pos_seeds": int(len(np.unique(S["seed_key"][m][y > 0.5]))),
                     "auroc": weighted_auroc(score[m], y, w),
                     "auroc_within_floor": within_floor_auroc(score[m], y, w, S["floor"][m]),
                     "ece": ece(prob[m], y, w) if prob is not None else None}
                fa = []
                for k in range(n_folds):
                    mk_ = S["fold"][m] == k
                    if mk_.sum() == 0:
                        continue
                    a = weighted_auroc(score[m][mk_], y[mk_], seed_equal_weights(S["seed_key"][m][mk_]))
                    if a is not None:
                        fa.append(a)
                r["fold_auroc"] = fa
                r["fold_mean"] = float(np.mean(fa)) if fa else None
                r["fold_std"] = float(np.std(fa, ddof=1)) if len(fa) > 1 else None
                rows.append(r)
    return {"rows": rows, "n_samples": n}


def fmt(x, nd=3):
    return "—" if x is None else f"{x:.{nd}f}"


def to_markdown(res: dict, label: str, slices=None) -> str:
    rows = [r for r in res["rows"] if r["label"] == label and (slices is None or r["slice"] in slices)]
    out = ["| 来源 | 切片 | 方法 | 状态数 | 种子(正) | AUROC | 折均±标准差 | 同层内 AUROC | ECE |", "|---|---|---|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        fm = "—" if r["fold_mean"] is None else f"{r['fold_mean']:.3f}±{fmt(r['fold_std'])}"
        out.append(f"| {r['family']} | {r['slice']} | {r['method']} | {r['n']} | {r['seeds']}({r['pos_seeds']}) | {fmt(r['auroc'])} | {fm} | "
                   f"{fmt(r['auroc_within_floor'])} | {fmt(r['ece'])} |")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="局外估值头离线评测（折外预测）")
    ap.add_argument("--cache", required=True)
    ap.add_argument("--run", action="append", default=[], help="变体=训练输出目录（可多次），如 full=target/macro-oracle/cv5-full")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    cache = load_cache(a.cache)
    runs = dict(x.split("=", 1) for x in a.run)
    res = evaluate(cache, runs, a.folds)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "eval_macro.json"), "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    md = ["## V_win 对 y_win（是否通关）", to_markdown(res, "y_win"), "", "## 对 y_r48（是否打到第三幕首领，第 48 层）",
          to_markdown(res, "y_r48")]
    with open(os.path.join(a.out, "eval_macro.md"), "w") as f:
        f.write("\n".join(md) + "\n")
    print("\n".join(md))


if __name__ == "__main__":
    main()
