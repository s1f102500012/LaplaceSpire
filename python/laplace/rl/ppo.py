"""PPO 试点的纯数学部分：塑形回报、半马尔可夫 GAE、PPO 损失（GAE 与回报是纯 NumPy，损失要 torch）。

回报（参照 AlphaDefect 的整局奖励，不给血量 / 遗物 / 升级）：每到达一层 +0.02；过第一幕首领 +0.1、第二幕首领 +0.5、
第三幕第一只首领 +1.5、通关 +4。折扣 1。

「进度」只看到达的最高层与幕：过第一幕首领 ⇔ 到了第 2 幕；过第二幕首领 ⇔ 到了第 3 幕；过第三幕第一只首领 ⇔ 到了第 49 层
（第三幕第二只首领那一层）；通关 ⇔ 结局 victory。策略步 t 的即时回报 = 下一个策略步（或局末）时的累计回报 − 本步时的累计回报，
即两次决策之间发生的进度都记在前一个决策上（半马尔可夫；折扣 1，所以不需要按经过的时间折算）。
"""
from __future__ import annotations

import numpy as np

FLOOR_R = 0.02
BOSS_R = (0.1, 0.5, 1.5)
WIN_R = 4.0
ACT3_SECOND_BOSS_FLOOR = 49


def progress_return(max_floor: int, max_act: int, won: bool) -> float:
    """到当前为止的累计塑形回报。max_floor = 到达过的最高层（第 1 层算到达 1 层）。"""
    r = FLOOR_R * max(0, int(max_floor or 0))
    if (max_act or 1) >= 2:
        r += BOSS_R[0]
    if (max_act or 1) >= 3:
        r += BOSS_R[1]
    if (max_floor or 0) >= ACT3_SECOND_BOSS_FLOOR or won:
        r += BOSS_R[2]
    if won:
        r += WIN_R
    return r


def step_rewards(step_progress: list[tuple[int, int]], final: tuple[int, int, bool]) -> np.ndarray:
    """step_progress：每个策略步当时的 (到达过的最高层, 最高幕)；final：局末 (最高层, 最高幕, 是否通关)。
    返回每个策略步的即时回报（和 = 局末累计回报 − 第一个策略步时的累计回报）。"""
    cum = [progress_return(f, a, False) for f, a in step_progress] + [progress_return(*final)]
    return np.diff(np.asarray(cum, np.float64))


def gae(rewards: np.ndarray, values: np.ndarray, gamma: float = 1.0, lam: float = 0.95) -> tuple[np.ndarray, np.ndarray]:
    """一局的 GAE：values[t] = V(s_t)，局末之后的价值为 0（终局）。返回 (优势, 回报目标 = 优势 + 价值)。"""
    T = len(rewards)
    adv = np.zeros(T, np.float64)
    last = 0.0
    for t in range(T - 1, -1, -1):
        nv = values[t + 1] if t + 1 < T else 0.0
        delta = rewards[t] + gamma * nv - values[t]
        last = delta + gamma * lam * last
        adv[t] = last
    return adv, adv + np.asarray(values, np.float64)


def ppo_losses(logp_all, valid, chosen, logp_old, adv, ret, value, clip=0.2):
    """logp_all (B, M)：当前策略在各候选上的对数概率（非法槽位 ≈ −1e9）；valid (B, M) 布尔；chosen / logp_old / adv / ret (B,)；
    value (B,)。返回 dict：policy（裁剪替代损失，取负）、value（0.5 不在这里乘）、entropy（只在合法候选上）、approx_kl、approx_kl_k1、clipfrac。
    approx_kl 用 k3 估计量 mean((r − 1) − log r)：无偏、逐样本非负，方差远小于 k1；
    approx_kl_k1 = mean(logp_old − logp)（早先几轮用的写法，留着对账）。"""
    import torch

    lp = logp_all.gather(1, chosen[:, None]).squeeze(1)
    ratio = torch.exp(lp - logp_old)
    s1 = ratio * adv
    s2 = torch.clamp(ratio, 1 - clip, 1 + clip) * adv
    pol = -torch.min(s1, s2).mean()
    vl = ((value - ret) ** 2).mean()
    p = torch.exp(logp_all) * valid
    ent = -(p * torch.where(valid, logp_all, torch.zeros_like(logp_all))).sum(-1).mean()
    with torch.no_grad():
        log_r = lp - logp_old
        kl = ((ratio - 1) - log_r).mean()
        kl1 = (-log_r).mean()
        cf = ((ratio - 1).abs() > clip).float().mean()
    return {"policy": pol, "value": vl, "entropy": ent, "approx_kl": kl, "approx_kl_k1": kl1, "clipfrac": cf}


def ppo_loss_sums(logp_all, valid, chosen, logp_old, adv, ret, value, clip=0.2):
    """ppo_losses 的「求和」写法（数据并行用：各份的和相加再除以整批大小 = ppo_losses 的均值）。键与 ppo_losses 相同；
    policy / value / entropy 带梯度，其余不带。"""
    import torch

    lp = logp_all.gather(1, chosen[:, None]).squeeze(1)
    ratio = torch.exp(lp - logp_old)
    pol = -torch.min(ratio * adv, torch.clamp(ratio, 1 - clip, 1 + clip) * adv).sum()
    vl = ((value - ret) ** 2).sum()
    p = torch.exp(logp_all) * valid
    ent = -(p * torch.where(valid, logp_all, torch.zeros_like(logp_all))).sum()
    with torch.no_grad():
        log_r = lp - logp_old
        kl = ((ratio - 1) - log_r).sum()
        kl1 = (-log_r).sum()
        cf = ((ratio - 1).abs() > clip).float().sum()
    return {"policy": pol, "value": vl, "entropy": ent, "approx_kl": kl, "approx_kl_k1": kl1, "clipfrac": cf}


KL_WINDOW = 10


def kl_window_stop(kls, target_kl, window: int = KL_WINDOW) -> bool:
    """单个小批的刹车：最近 window 个小批的 approx_kl 均值 > 1.5 × target_kl 才停；不足 window 个不判。"""
    if not target_kl or len(kls) < window:
        return False
    return float(np.mean(kls[-window:])) > 1.5 * target_kl


def explained_variance(pred: np.ndarray, target: np.ndarray) -> float:
    v = float(np.var(target))
    return float("nan") if v == 0 else 1.0 - float(np.var(target - pred)) / v


def seed_baseline_offsets(seed_keys, totals, v0) -> np.ndarray:
    """同种子多遍（--seed-repeat G --seed-baseline）的方差缩减：每局一个只依赖种子的修正量
        off_g = b_s − V̄_s，  b_s = 该种子 G 遍的塑形总回报均值，V̄_s = 该种子 G 遍第一个策略步的价值均值。
    该局每个策略步的优势减去 off_g（回报目标不改，价值头照常回归真实回报）。λ = 1 时第一步优势 = R_g − V(s_0)，
    修正后 = (R_g − b_s) − (V(s_0) − V̄_s)，同一颗种子各遍之和为 0：比较的是同一颗种子上不同决策带来的差，
    种子本身难易被这个经验均值吸收（价值头在开局看不出的种子难度也包括在内）。只有一遍的种子修正量为 0。"""
    seed_keys = list(seed_keys)
    totals = np.asarray(totals, np.float64)
    v0 = np.asarray(v0, np.float64)
    off = np.zeros(len(seed_keys))
    groups = {}
    for i, s in enumerate(seed_keys):
        groups.setdefault(s, []).append(i)
    for idx in groups.values():
        if len(idx) < 2:
            continue
        off[idx] = totals[idx].mean() - v0[idx].mean()
    return off
