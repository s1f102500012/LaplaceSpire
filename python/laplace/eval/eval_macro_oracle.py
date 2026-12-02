"""局外估值头的离线评测（规格 3 第 4.6 节价值部分）：只用按种子 K 折的折外预测（或留出种子上的预测）。

对照（同一批留出状态上算）：
- V_0：束搜索的手写节点总分 `search/scoring.node_scores(...)["total"]`；V_0 牌组分 `_deck_score`（只看牌组）；
  它们是分数不是概率，AUROC 直接用；ECE 用训练折上拟合的一维逻辑回归（Platt）换成概率后再算；
- 只用生命比例；只用层数；生命比例 + 层数 + 角色的逻辑回归（训练折上拟合，同样的样本权重）。

切片：束搜索轨迹与贪心轨迹分开；全程 / 第 1~11、12~33、34~47 层 / 第一、二、三幕。
权重：每个切片里「按种子等权」（每颗种子在该切片的样本总权为 1）。
指标：V_win 对 y_win 的 AUROC 与 ECE；对 y_r48（打到第三幕首领）的 AUROC；同层内 AUROC（逐层算再平均）；
折间波动：每折单独算一遍，报均值 ± 标准差。

v1.1 另加：
- (a) 同种子不同束搜索版本一胜一负：同一颗种子、同一幕、同一层上两局都有状态时比较分数，报「通关那一局分数更高」的比例
  （逐层计数，另报按局对的多数票）；
- (b) 按层区分度曲线：每层（或每几层一段）的 AUROC；
- 辅助头拟合：每路的 Pearson 相关、R²、MAE（折外，按来源分开）。
`--character DEFECT` 只看一个角色；`--split holdout` 评留出种子（每折模型的预测取平均，波动是各折模型之间的）。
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
AUX = {"a_boss": "y_boss_loss", "a_next": "y_next_loss", "a_elite": "y_elite_loss"}
FLOOR_BUCKETS = [(1, 5), (6, 11), (12, 17), (18, 23), (24, 28), (29, 33), (34, 39), (40, 44), (45, 47), (48, 49)]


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


def _parse_run(x: str) -> tuple[str, str, str]:
    """`名字=目录` 或 `名字=目录:变体`（变体 = 预测文件名里的后缀，缺省同名字）。"""
    name, rest = x.split("=", 1)
    if ":" in rest and not os.path.isdir(rest):
        d, var = rest.rsplit(":", 1)
    else:
        d, var = rest, name
    return name, d, var


def load_preds(run_dir: str, variant: str, n: int, n_folds: int, prefix: str = "oof") -> dict:
    """折外（prefix=oof）：每条样本只来自一个折；留出（prefix=hold）：各折取平均，另返回每折的 p_win。"""
    keys = ("p_win", "p_r48", "p_act", "p_prog", "logit_win") + tuple(AUX)
    acc = {k: np.zeros(n) for k in keys}
    cnt = np.zeros(n)
    per_fold = {}
    for k in range(n_folds):
        p = os.path.join(run_dir, f"{prefix}_fold{k}_{variant}.npz")
        if not os.path.exists(p):
            continue
        z = np.load(p)
        idx = z["idx"]
        t = float(z["t_win"])
        vals = {"logit_win": z["v_win_logit"], "p_win": sigmoid(z["v_win_logit"] / t), "p_r48": sigmoid(z["v_r48_logit"]),
                "p_act": sigmoid(z["v_act_logit"]), "p_prog": sigmoid(z["v_prog"])}
        for a in AUX:
            vals[a] = z[a] if a in z.files else np.full(len(idx), np.nan)
        for kk, v in vals.items():
            acc[kk][idx] += v
        cnt[idx] += 1
        pf = np.full(n, np.nan)
        pf[idx] = vals["p_win"]
        per_fold[k] = pf
    out = {k: np.where(cnt > 0, acc[k] / np.maximum(cnt, 1), np.nan) for k in keys}
    out["_per_fold"] = per_fold
    return out


def baseline_scores(S: dict, train_mask_of, test_mask_of, folds_iter, label: str) -> dict:
    """每折在训练部分拟合、在测试部分预测：hp、floor、lr_hp_floor_char、v0_platt、v0deck_platt。"""
    n = len(S["floor"])
    hp, fl, v0 = S["hp_frac"], S["floor"] / 50.0, S["v0_total"]
    ch = np.stack([(S["character"] == c).astype(float) for c in CHARS], 1)
    feats = {"hp": hp[:, None], "floor": fl[:, None], "lr_hp_floor_char": np.hstack([hp[:, None], fl[:, None], ch]),
             "v0_platt": (v0[:, None] - 100.0) / 50.0, "v0deck_platt": S["v0_deck"][:, None] / 50.0}
    if S.get("x_lin") is not None:
        # v1.1 残差基线的线性项全集（生命、层数、幕、牌组汇总、V_0 牌组分与总分、角色、来源）单独拟合：看网络残差到底加了多少
        srcs = sorted(set(S["source"]))
        sr = np.stack([(S["source"] == x).astype(float) for x in srcs], 1)
        feats["lin_full"] = np.hstack([S["x_lin"], ch, sr])
        if S.get("x_tel") is not None:
            xt = S["x_tel"]
            feats["lin_full_tel"] = np.hstack([S["x_lin"], xt, ch, sr])
            if xt.shape[1] >= 8:  # v1.2 修正后：第 5 维真用药数、第 7 维已打战斗场数，各去掉一维看贡献
                feats["lin_full_tel_nopot"] = np.hstack([S["x_lin"], np.delete(xt, 5, 1), ch, sr])
                feats["lin_full_tel_nocomb"] = np.hstack([S["x_lin"], np.delete(xt, 7, 1), ch, sr])
    y, w = S[label], S["w"]
    out = {k: np.full(n, np.nan) for k in feats}
    for k in folds_iter:
        te, tr = test_mask_of(k), train_mask_of(k)
        if not te.any() or not tr.any():
            continue
        for name, X in feats.items():
            beta = fit_logreg(X[tr], y[tr], w[tr])
            out[name][te] = apply_logreg(beta, X[te])
    return out


def sample_arrays(cache) -> dict:
    smp = cache["samples"]
    runs = cache["runs"]
    S = {
        "family": np.array([s["family"] for s in smp]),
        "seed_key": np.array([s["seed_key"] for s in smp]),
        "fold": np.array([s["fold"] for s in smp]),
        "floor": np.array([s["floor"] for s in smp], dtype=float),
        "act": np.array([s["act"] for s in smp]),
        "hp_frac": np.array([s["hp_frac"] for s in smp]),
        "v0_total": np.array([s["v0_total"] for s in smp]),
        "v0_deck": np.array([s.get("v0_deck", np.nan) for s in smp], dtype=float),
        "y_win": np.array([s["y_win"] for s in smp]),
        "y_r48": np.array([s["y_r48"] for s in smp]),
        "w": np.array([s["w"] for s in smp]),
        "character": np.array([runs[s["run"]]["character"] for s in smp]),
        "run": np.array([s["run"] for s in smp]),
        "version": np.array([runs[s["run"]]["version"] for s in smp]),
        "source": np.array([s.get("source", "") for s in smp]),
        "x_lin": np.stack([s["x_lin"] for s in smp]).astype(np.float64) if "x_lin" in smp[0] else None,
        "x_tel": np.stack([s["x_tel"] for s in smp]).astype(np.float64) if "x_tel" in smp[0] else None,
    }
    for lab in AUX.values():
        S[lab] = np.array([s.get(lab, np.nan) for s in smp], dtype=float)
    return S


def version_pairs(S, scores: dict, m_eval) -> dict:
    """(a) 同一颗种子、不同束搜索版本一胜一负：同幕同层都有状态时比较分数（同层多条取均值）。"""
    m = m_eval & (S["family"] == "beam")
    by = defaultdict(dict)  # (seed, run) -> {(act, floor): [idx]}
    runs_of_seed = defaultdict(set)
    for i in np.where(m)[0]:
        by[(S["seed_key"][i], S["run"][i])].setdefault((S["act"][i], S["floor"][i]), []).append(i)
        runs_of_seed[S["seed_key"][i]].add(S["run"][i])
    res = {}
    for name, sc in scores.items():
        per_act = defaultdict(lambda: {"floor_cmp": 0, "floor_ok": 0.0, "pairs": 0, "pairs_ok": 0.0})
        for seed, rs in runs_of_seed.items():
            rs = sorted(rs)
            for i in range(len(rs)):
                for j in range(i + 1, len(rs)):
                    a, b = rs[i], rs[j]
                    ia = next(iter(next(iter(by[(seed, a)].values()))))
                    ib = next(iter(next(iter(by[(seed, b)].values()))))
                    if S["version"][ia] == S["version"][ib] or S["y_win"][ia] == S["y_win"][ib]:
                        continue
                    win, lose = (a, b) if S["y_win"][ia] > S["y_win"][ib] else (b, a)
                    for act in (1, 2, 3):
                        common = [k for k in by[(seed, win)] if k[0] == act and k in by[(seed, lose)]]
                        if not common:
                            continue
                        ok = 0.0
                        for k in common:
                            sw = np.nanmean(sc[by[(seed, win)][k]])
                            sl = np.nanmean(sc[by[(seed, lose)][k]])
                            ok += 1.0 if sw > sl else (0.5 if sw == sl else 0.0)
                        d = per_act[act]
                        d["floor_cmp"] += len(common)
                        d["floor_ok"] += ok
                        d["pairs"] += 1
                        d["pairs_ok"] += 1.0 if ok > len(common) / 2 else (0.5 if ok == len(common) / 2 else 0.0)
        res[name] = {f"act{a}": {"pairs": d["pairs"], "pair_acc": d["pairs_ok"] / d["pairs"] if d["pairs"] else None,
                                 "floor_cmp": d["floor_cmp"], "floor_acc": d["floor_ok"] / d["floor_cmp"] if d["floor_cmp"] else None}
                     for a, d in sorted(per_act.items())}
    return res


def floor_curve(S, scores: dict, m_eval, label="y_win") -> list[dict]:
    """(b) 按层段的 AUROC（每段内按种子等权）。"""
    rows = []
    for fam in ("beam", "greedy"):
        for lo, hi in FLOOR_BUCKETS:
            m0 = m_eval & (S["family"] == fam) & (S["floor"] >= lo) & (S["floor"] <= hi)
            if m0.sum() == 0:
                continue
            r = {"family": fam, "floors": f"{lo}-{hi}", "n": int(m0.sum()), "seeds": int(len(np.unique(S["seed_key"][m0])))}
            for name, sc in scores.items():
                m = m0 & np.isfinite(sc)
                r[name] = weighted_auroc(sc[m], S[label][m], seed_equal_weights(S["seed_key"][m])) if m.any() else None
            rows.append(r)
    return rows


def aux_fit(S, preds: dict, m_eval) -> list[dict]:
    rows = []
    for name, P in preds.items():
        for h, lab in AUX.items():
            if h not in P:
                continue
            for fam in ("beam", "greedy"):
                y, p = S[lab], P[h]
                m = m_eval & (S["family"] == fam) & np.isfinite(y) & np.isfinite(p)
                if m.sum() < 10:
                    continue
                yy, pp = y[m], p[m]
                r2 = 1 - ((yy - pp) ** 2).sum() / max(((yy - yy.mean()) ** 2).sum(), 1e-12)
                rows.append({"model": name, "head": h, "family": fam, "n": int(m.sum()), "pearson": float(np.corrcoef(yy, pp)[0, 1]),
                             "r2": float(r2), "mae": float(np.abs(yy - pp).mean()), "y_mean": float(yy.mean()),
                             "mae_const": float(np.abs(yy - np.median(yy)).mean())})
    return rows


def evaluate(cache, runs: list[tuple[str, str, str]], n_folds: int = 5, character: str | None = None, split: str = "oof",
             holdout_seeds: set | None = None, only_folds: list[int] | None = None) -> dict:
    assign(cache, n_folds, holdout_seeds=holdout_seeds, character=character)
    S = sample_arrays(cache)
    n = len(S["floor"])
    if split == "oof":
        m_eval = (S["fold"] >= 0) if not only_folds else np.isin(S["fold"], only_folds)
        folds_iter = only_folds or range(n_folds)
        train_mask_of = lambda k: (S["fold"] >= 0) & (S["fold"] != k)
        test_mask_of = lambda k: S["fold"] == k
        prefix = "oof"
    else:
        m_eval = S["fold"] == -1
        folds_iter = [0]
        train_mask_of = lambda k: S["fold"] >= 0
        test_mask_of = lambda k: S["fold"] == -1
        prefix = "hold"
    preds = {name: load_preds(d, var, n, n_folds, prefix) for name, d, var in runs}
    methods = {f"model_{name}": {"y_win": P["p_win"], "y_r48": P["p_r48"], "_r48_by_win": P["p_win"]} for name, P in preds.items()}
    base = {lab: baseline_scores(S, train_mask_of, test_mask_of, folds_iter, lab) for lab in ("y_win", "y_r48")}
    raw = {"v0": S["v0_total"], "v0_deck": S["v0_deck"], "hp": S["hp_frac"], "floor": S["floor"]}
    rows = []
    slices = [(f, sk, SEGMENTS[sk], None) for f in ("beam", "greedy") for sk in SEGMENTS]
    slices += [(f, a, None, ACTS[a]) for f in ("beam", "greedy") for a in ACTS]
    fold_arr = S["fold"]
    _std_cache = {}

    def fold_std(score):
        """折外预测按折标准化（每折在本次评测范围内减均值除标准差）后再拼接：去掉各折模型的整体偏移 / 尺度差。"""
        key = id(score)
        if key not in _std_cache:
            z = np.full(n, np.nan)
            for k in range(n_folds):
                mk = m_eval & (fold_arr == k) & np.isfinite(score)
                if mk.sum() > 1:
                    v = score[mk].astype(np.float64)
                    lv = np.log(np.clip(v, 1e-6, 1 - 1e-6) / np.clip(1 - v, 1e-6, 1)) if (v.min() >= 0 and v.max() <= 1) else v
                    z[mk] = (lv - lv.mean()) / max(lv.std(), 1e-9)
            _std_cache[key] = z
        return _std_cache[key]

    for fam, sname, seg, act in slices:
        m0 = m_eval & (S["family"] == fam)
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
            cand["V0_deck"] = (raw["v0_deck"], base[lab]["v0deck_platt"])
            cand["hp_only"] = (raw["hp"], base[lab]["hp"])
            cand["floor_only"] = (raw["floor"], base[lab]["floor"])
            cand["LR(hp+floor+char)"] = (base[lab]["lr_hp_floor_char"], base[lab]["lr_hp_floor_char"])
            if "lin_full" in base[lab]:
                cand["LR(线性项全集)"] = (base[lab]["lin_full"], base[lab]["lin_full"])
            if "lin_full_tel" in base[lab]:
                cand["LR(线性项全集+遥测)"] = (base[lab]["lin_full_tel"], base[lab]["lin_full_tel"])
            for kk, nm in (("lin_full_tel_nopot", "LR(+遥测 去用药数)"), ("lin_full_tel_nocomb", "LR(+遥测 去战斗场数)")):
                if kk in base[lab]:
                    cand[nm] = (base[lab][kk], base[lab][kk])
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
                     "auroc_foldstd": weighted_auroc(fold_std(score)[m], y, w) if split == "oof" else None,
                     "auroc_within_floor": within_floor_auroc(score[m], y, w, S["floor"][m]),
                     "ece": ece(prob[m], y, w) if prob is not None else None}
                fa = []
                if split == "oof":
                    for k in range(n_folds):
                        mk_ = fold_arr[m] == k
                        if mk_.sum() == 0:
                            continue
                        a = weighted_auroc(score[m][mk_], y[mk_], seed_equal_weights(S["seed_key"][m][mk_]))
                        if a is not None:
                            fa.append(a)
                elif name.startswith("model_") and "(v_win)" not in name and lab == "y_win":
                    for pf in preds[name[len("model_"):]]["_per_fold"].values():
                        mm = m & np.isfinite(pf)
                        a = weighted_auroc(pf[mm], S[lab][mm], seed_equal_weights(S["seed_key"][mm])) if mm.any() else None
                        if a is not None:
                            fa.append(a)
                r["fold_auroc"] = fa
                r["fold_mean"] = float(np.mean(fa)) if fa else None
                r["fold_std"] = float(np.std(fa, ddof=1)) if len(fa) > 1 else None
                rows.append(r)
    curve_scores = {k: v["y_win"] for k, v in methods.items()}
    curve_scores.update({"V0": raw["v0"], "V0_deck": raw["v0_deck"], "LR(hp+floor+char)": base["y_win"]["lr_hp_floor_char"]})
    if "lin_full" in base["y_win"]:
        curve_scores["LR(线性项全集)"] = base["y_win"]["lin_full"]
    return {"rows": rows, "n_samples": int(m_eval.sum()), "character": character, "split": split,
            "version_pairs": version_pairs(S, curve_scores, m_eval), "floor_curve": floor_curve(S, curve_scores, m_eval),
            "aux_fit": aux_fit(S, preds, m_eval)}


def fmt(x, nd=3):
    return "—" if x is None else f"{x:.{nd}f}"


def to_markdown(res: dict, label: str, slices=None) -> str:
    rows = [r for r in res["rows"] if r["label"] == label and (slices is None or r["slice"] in slices)]
    out = ["| 来源 | 切片 | 方法 | 状态数 | 种子(正) | AUROC | 按折标准化后合并 | 折均±标准差 | 同层内 AUROC | ECE |",
           "|---|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        fm = "—" if r["fold_mean"] is None else f"{r['fold_mean']:.3f}±{fmt(r['fold_std'])}"
        out.append(f"| {r['family']} | {r['slice']} | {r['method']} | {r['n']} | {r['seeds']}({r['pos_seeds']}) | {fmt(r['auroc'])} | {fmt(r.get('auroc_foldstd'))} | {fm} | "
                   f"{fmt(r['auroc_within_floor'])} | {fmt(r['ece'])} |")
    return "\n".join(out)


def extra_markdown(res: dict) -> str:
    out = ["## (a) 同种子不同束搜索版本一胜一负：通关那局分数更高的比例", "| 方法 | 幕 | 局对 | 多数票正确率 | 同层比较数 | 逐层正确率 |",
           "|---|---|---:|---:|---:|---:|"]
    for name, d in res["version_pairs"].items():
        for act, x in d.items():
            out.append(f"| {name} | {act} | {x['pairs']} | {fmt(x['pair_acc'])} | {x['floor_cmp']} | {fmt(x['floor_acc'])} |")
    curve = res["floor_curve"]
    if curve:
        names = [k for k in curve[0] if k not in ("family", "floors", "n", "seeds")]
        out += ["", "## (b) 按层段 AUROC（V_win 对 y_win）", "| 来源 | 层 | 状态数 | 种子 | " + " | ".join(names) + " |",
                "|---|---|---:|---:|" + "---:|" * len(names)]
        for r in curve:
            out.append(f"| {r['family']} | {r['floors']} | {r['n']} | {r['seeds']} | " + " | ".join(fmt(r[k]) for k in names) + " |")
    if res["aux_fit"]:
        out += ["", "## 辅助头拟合（折外）", "| 模型 | 头 | 来源 | 状态数 | Pearson | R² | MAE | 常数 MAE | 均值 |", "|---|---|---|---:|---:|---:|---:|---:|---:|"]
        for r in res["aux_fit"]:
            out.append(f"| {r['model']} | {r['head']} | {r['family']} | {r['n']} | {fmt(r['pearson'])} | {fmt(r['r2'])} | {fmt(r['mae'])} | "
                       f"{fmt(r['mae_const'])} | {fmt(r['y_mean'])} |")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="局外估值头离线评测（折外预测 / 留出种子）")
    ap.add_argument("--cache", required=True)
    ap.add_argument("--run", action="append", default=[],
                    help="名字=训练输出目录[:变体]（可多次）；变体是预测文件名后缀（v1 是 full / no_omni，v1.1 是 boss / full / none）")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--character", default=None)
    ap.add_argument("--split", default="oof", choices=["oof", "holdout"])
    ap.add_argument("--holdout-seeds", default=None)
    ap.add_argument("--allow-holdout", action="store_true", help="评测入口：允许样本里有留出种子（LHO-）")
    ap.add_argument("--only-folds", default=None, help="逗号分隔：只评这些折（训练没跑完全部折时用，对照也只在这些折上算）")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    cache = load_cache(a.cache)
    from ..data import holdout as _ho
    _ho.check([r.get("seed") for r in cache["runs"]], "评测 eval_macro_oracle", allow=a.allow_holdout)
    hold = None
    if a.holdout_seeds:
        with open(a.holdout_seeds) as f:
            hold = {x.strip() for x in f if x.strip()}
    of = [int(x) for x in a.only_folds.split(",")] if a.only_folds else None
    res = evaluate(cache, [_parse_run(x) for x in a.run], a.folds, a.character, a.split, hold, of)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "eval_macro.json"), "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    md = ["## V_win 对 y_win（是否通关）", to_markdown(res, "y_win"), "", "## 对 y_r48（是否打到第三幕首领，第 48 层）",
          to_markdown(res, "y_r48"), "", extra_markdown(res)]
    with open(os.path.join(a.out, "eval_macro.md"), "w") as f:
        f.write("\n".join(md) + "\n")
    print("\n".join(md))




# ---------------------------------------------------------------- 辅助头线性探针（v1.2 修正后，Gemini 的两条建议）


def aux_probe(cache, n_folds: int = 5, character: str | None = None, l2: float = 1e-2) -> list[dict]:
    """只用线性项（岭回归，训练折拟合、测试折预测）看三路辅助目标的折外 Pearson：
    基线 = 线性项（x_lin + 角色 + 来源）；+遥测；+遥测+本幕首领独热（建议 a）。
    首领掉血另报「只对活着打完该首领的样本回归」（建议 b：y = 1.2 的战死样本掩掉）。
    两种口径：全部状态；每局每幕只取首领战前最后一个状态（该幕有首领目标的样本里步号最大的一条）。"""
    from ..models.macro_features import G_CAT_SOURCE

    assign(cache, n_folds, character=character)
    smp = [s for s in cache["samples"] if s["fold"] >= 0]
    fold = np.array([s["fold"] for s in smp])
    w = np.array([s["w"] for s in smp])
    fam = np.array([s["family"] for s in smp])
    xl = np.stack([s["x_lin"] for s in smp]).astype(np.float64)
    xt = np.stack([s["x_tel"] for s in smp]).astype(np.float64)

    def onehot(v):
        u = {x: i for i, x in enumerate(sorted(set(v)))}
        o = np.zeros((len(v), len(u)))
        o[np.arange(len(v)), [u[x] for x in v]] = 1
        return o

    ch = onehot([int(s["g_cat"][0]) for s in smp])
    sr = onehot([int(s["g_cat"][G_CAT_SOURCE]) for s in smp])
    boss = onehot([int(s["g_cat"][4]) for s in smp])
    designs = {"线性项": np.hstack([xl, ch, sr]), "+遥测": np.hstack([xl, xt, ch, sr]),
               "+遥测+首领独热(a)": np.hstack([xl, xt, ch, sr, boss])}
    # 首领战前最后一个状态
    last = np.zeros(len(smp), bool)
    best = {}
    for i, s in enumerate(smp):
        if np.isfinite(s.get("y_boss_loss", np.nan)):
            k = (s["run"], s["act"])
            if k not in best or s["step"] > smp[best[k]]["step"]:
                best[k] = i
    last[list(best.values())] = True
    targets = {lab: np.array([s.get(lab, np.nan) for s in smp], dtype=np.float64) for lab in AUX.values()}
    yb = targets["y_boss_loss"].copy()
    yb[yb >= 1.2 - 1e-9] = np.nan
    targets["y_boss_loss(活着打完,b)"] = yb
    rows = []
    for lab, y in targets.items():
        for dn, X in designs.items():
            pred = np.full(len(smp), np.nan)
            for k in range(n_folds):
                tr = (fold != k) & np.isfinite(y)
                te = fold == k
                if tr.sum() <= X.shape[1] or not te.any():
                    continue
                A = np.hstack([X[tr], np.ones((tr.sum(), 1))])
                H = (A * w[tr][:, None]).T @ A + l2 * np.eye(A.shape[1])
                beta = np.linalg.solve(H, (A * w[tr][:, None]).T @ y[tr])
                pred[te] = np.hstack([X[te], np.ones((te.sum(), 1))]) @ beta
            for scope, ms in (("全部状态", np.ones(len(smp), bool)), ("首领战前最后一状态", last)):
                for f in ("beam", "greedy"):
                    m = ms & (fam == f) & np.isfinite(y) & np.isfinite(pred)
                    if m.sum() < 10:
                        continue
                    rows.append({"target": lab, "design": dn, "scope": scope, "family": f, "n": int(m.sum()),
                                 "pearson": float(np.corrcoef(y[m], pred[m])[0, 1])})
    return rows


def aux_probe_main(argv=None):
    ap = argparse.ArgumentParser(description="辅助目标的线性探针（折外 Pearson）")
    ap.add_argument("--cache", required=True)
    ap.add_argument("--character", default=None)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    rows = aux_probe(load_cache(a.cache), character=a.character)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "aux_probe.json"), "w") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    out = ["| 目标 | 线性输入 | 口径 | 来源 | 状态数 | Pearson |", "|---|---|---|---|---:|---:|"]
    out += [f"| {r['target']} | {r['design']} | {r['scope']} | {r['family']} | {r['n']} | {r['pearson']:.3f} |" for r in rows]
    with open(os.path.join(a.out, "aux_probe.md"), "w") as f:
        f.write("\n".join(out) + "\n")
    print("\n".join(out))


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "aux-probe":
        aux_probe_main(sys.argv[2:])
    else:
        main()
