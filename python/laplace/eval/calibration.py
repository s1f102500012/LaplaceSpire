"""可靠性曲线、ECE、AUROC、Brier（规格 6.2）。纯 numpy float64，带样本权重；单类时 AUROC 记 None。"""
from __future__ import annotations

import numpy as np

MAIN_EDGES = np.linspace(0.0, 1.0, 11)
FINE_BINS = [(0.95, 0.99), (0.99, 1.0)]


def _arr(x):
    return np.asarray(x, dtype=np.float64).reshape(-1)


def _w(w, n):
    return np.ones(n, dtype=np.float64) if w is None else _arr(w)


def weighted_auroc(p, y, w=None):
    """加权 Mann–Whitney：正例权重 × 负例权重的成对比较，同分记一半。只有一类时返回 None。"""
    p, y = _arr(p), _arr(y)
    w = _w(w, len(p))
    pos, neg = y >= 0.5, y < 0.5
    wp, wn = w[pos].sum(), w[neg].sum()
    if len(p) == 0 or wp <= 0 or wn <= 0:
        return None
    order = np.argsort(p, kind="mergesort")
    ps, ys, ws = p[order], y[order], w[order]
    uniq, start = np.unique(ps, return_index=True)
    ends = np.append(start[1:], len(ps))
    neg_below = 0.0
    acc = 0.0
    for s, e in zip(start, ends):
        yy, ww = ys[s:e], ws[s:e]
        pos_w = ww[yy >= 0.5].sum()
        neg_w = ww[yy < 0.5].sum()
        acc += pos_w * (neg_below + 0.5 * neg_w)
        neg_below += neg_w
    return float(acc / (wp * wn))


def brier(p, y, w=None):
    p, y = _arr(p), _arr(y)
    if len(p) == 0:
        return None
    w = _w(w, len(p))
    return float((w * (p - y) ** 2).sum() / w.sum())


def reliability(p, y, w=None):
    """10 个等宽桶 + 2 个高置信细桶。返回 (ece, bins)；bins 每项 {lo, hi, n, weight, p_mean, y_mean, kind}。"""
    p, y = _arr(p), _arr(y)
    w = _w(w, len(p))
    bins = []
    W = w.sum()
    ece = 0.0
    for i in range(10):
        lo, hi = MAIN_EDGES[i], MAIN_EDGES[i + 1]
        m = (p >= lo) & ((p < hi) if i < 9 else (p <= hi))
        bins.append(_bin(p, y, w, m, lo, hi, "main"))
        if m.any() and W > 0:
            ece += w[m].sum() / W * abs(bins[-1]["p_mean"] - bins[-1]["y_mean"])
    for lo, hi in FINE_BINS:
        m = (p >= lo) & ((p < hi) if hi < 1.0 else (p <= hi))
        bins.append(_bin(p, y, w, m, lo, hi, "fine"))
    return (float(ece) if len(p) and W > 0 else None), bins


def _bin(p, y, w, m, lo, hi, kind):
    ws = w[m].sum()
    return {
        "lo": float(lo), "hi": float(hi), "kind": kind, "n": int(m.sum()), "weight": float(ws),
        "p_mean": float((w[m] * p[m]).sum() / ws) if ws > 0 else None,
        "y_mean": float((w[m] * y[m]).sum() / ws) if ws > 0 else None,
    }


def ece(p, y, w=None):
    return reliability(p, y, w)[0]


def weighted_quantile(x, q, w=None):
    x = _arr(x)
    if len(x) == 0:
        return None
    w = _w(w, len(x))
    o = np.argsort(x)
    x, w = x[o], w[o]
    c = np.cumsum(w) - 0.5 * w
    c /= w.sum()
    return float(np.interp(q, c, x))


def weighted_mean(x, w=None):
    x = _arr(x)
    if len(x) == 0:
        return None
    w = _w(w, len(x))
    return float((w * x).sum() / w.sum()) if w.sum() > 0 else None
