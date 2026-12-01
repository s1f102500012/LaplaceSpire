"""多任务损失（规格 4.2）与胜率温度缩放（规格 4.3）。全部 float32。"""
from __future__ import annotations

import math

import numpy as np
import torch
import torch.nn.functional as F

from ..models.combat_oracle import HP_EDGES

HL_SIGMA = 0.75 * 0.03
W_WIN, W_HP, W_POT, W_MAXHP, W_GOLD = 2.0, 1.0, 1.0, 0.3, 0.2
LOSS_KEYS = ("win", "hp", "pot", "maxhp", "gold")


def hl_gauss_targets(y: torch.Tensor, edges: torch.Tensor, sigma: float = HL_SIGMA) -> torch.Tensor:
    """HL-Gauss 软标签：以 y 为中心、sigma 的正态分布在各桶上的概率（按落在边界内的总量归一）。"""
    cdf = 0.5 * (1.0 + torch.erf((edges[None, :] - y[:, None]) / (sigma * math.sqrt(2.0))))
    p = cdf[:, 1:] - cdf[:, :-1]
    return p / p.sum(-1, keepdim=True).clamp_min(1e-8)


def per_sample_losses(out: dict, b: dict) -> dict:
    """各项逐样本损失（未乘权重、未掩码），形状 [B]。"""
    edges = torch.as_tensor(HP_EDGES, device=out["hp_logits"].device)
    l_win = F.binary_cross_entropy_with_logits(out["win_logit"], b["y_win"], reduction="none")
    tgt = hl_gauss_targets(b["y_hp"], edges)
    l_hp = -(tgt * F.log_softmax(out["hp_logits"], -1)).sum(-1)
    pb = F.binary_cross_entropy_with_logits(out["pot_logits"], b["y_pot"], reduction="none")
    l_pot = (pb * b["m_pot"]).sum(-1) / b["m_pot"].sum(-1).clamp_min(1.0)
    l_maxhp = F.huber_loss(out["maxhp"], b["y_maxhp"], reduction="none", delta=1.0)
    l_gold = F.huber_loss(out["gold"], b["y_gold"], reduction="none", delta=1.0)
    return {"win": l_win, "hp": l_hp, "pot": l_pot, "maxhp": l_maxhp, "gold": l_gold}


def total_loss(out: dict, b: dict, weight_key: str = "w") -> tuple[torch.Tensor, dict]:
    """L_i = 2 BCE_win + y_win (HL + 药水 + 0.3 Huber_maxhp + 0.2 Huber_gold)，按样本权重加权平均。

    返回（总损失，各分项的加权平均：胜负项按全部权重平均，其余按胜场权重平均，便于读数）。
    """
    ls = per_sample_losses(out, b)
    w = b[weight_key]
    m = b["y_win"]
    has_pot = (b["m_pot"].sum(-1) > 0).to(w.dtype)
    li = W_WIN * ls["win"] + m * (W_HP * ls["hp"] + W_POT * ls["pot"] + W_MAXHP * ls["maxhp"] + W_GOLD * ls["gold"])
    wsum = w.sum().clamp_min(1e-8)
    total = (w * li).sum() / wsum
    wm = (w * m).sum().clamp_min(1e-8)
    wp = (w * m * has_pot).sum().clamp_min(1e-8)
    parts = {
        "win": ((w * ls["win"]).sum() / wsum).detach(),
        "hp": ((w * m * ls["hp"]).sum() / wm).detach(),
        "pot": ((w * m * has_pot * ls["pot"]).sum() / wp).detach(),
        "maxhp": ((w * m * ls["maxhp"]).sum() / wm).detach(),
        "gold": ((w * m * ls["gold"]).sum() / wm).detach(),
    }
    return total, parts


def irreducible_floor(b: dict, weight_key: str = "w") -> float:
    """总损失里不可约的部分：HL-Gauss 软标签自身的熵（胜场，乘 W_HP，按样本权重平均）。

    掉血项是对软标签的交叉熵，完美拟合时也只能降到软标签的熵（sigma = 0.75 桶宽时约 1 nat），
    所以「单批过拟合下降 ≥ 80%」要对「总损失 − 这个下限」算，否则判据本身达不到。
    """
    edges = torch.as_tensor(HP_EDGES, device=b["y_hp"].device)
    tgt = hl_gauss_targets(b["y_hp"], edges)
    h = -(tgt * torch.log(tgt.clamp_min(1e-12))).sum(-1)
    w = b[weight_key]
    return float((w * b["y_win"] * W_HP * h).sum() / w.sum().clamp_min(1e-8))


def fit_temperature(logits: np.ndarray, y: np.ndarray, w: np.ndarray | None = None,
                    lo: float = 0.5, hi: float = 3.0, n: int = 251) -> tuple[float, float]:
    """网格搜索标量温度 T ∈ [lo, hi]，最小化加权 NLL（numpy float64）。返回 (T, nll)。"""
    logits = np.asarray(logits, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    w = np.ones_like(y) if w is None else np.asarray(w, dtype=np.float64)
    if len(y) == 0 or w.sum() <= 0:
        return 1.0, float("nan")
    best = (1.0, float("inf"))
    for t in np.linspace(lo, hi, n):
        z = logits / t
        nll = np.logaddexp(0, z) - y * z  # = BCE with logits
        v = float((w * nll).sum() / w.sum())
        if v < best[1] - 1e-12:
            best = (float(t), v)
    return best
