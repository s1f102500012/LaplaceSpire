"""策略头当束搜索先验（--policy-prior <导出前缀> --policy-topk K，缺省关；设计见 docs/plan/policy-head-v1.md 第 8 节）。

- 推理只走 laplace.models.policy_np.load_policy（纯 NumPy）；规范化动作用 policy_dataset.decision_view，与训练端同一条路径。
- 卡牌奖励：按策略概率取前 K 个规范化动作展开（「跳过」在前 K 内也展开）。
- 休息处 / 事件：候选集合的产生方式不变，只把排序换成策略概率（事件在按 event_cap 截断之前重排）。商店不改。
- 地图：第一名取策略概率最高的格，其余名额在剩余格里按原路线分、用 rank_map_options 的房型去重规则（scoring.diverse_pick）保留多样性。
- 遥测：节点的 tel（父节点 tel + 本房间已打的战斗，口径 search/oracle_tel.combat_record / telemetry_list）。
- 调用失败（异常）退回原排序并计数。模块只在开关打开时才被 import；模型加载一次、各外壳线程共用，调用加锁（确定性不依赖线程次序）。
"""
from __future__ import annotations

import threading
import time

_REG = {}
_REG_LOCK = threading.Lock()


def get_prior(path, catalog_data, loader=None):
    """同一导出前缀全进程只加载一次。loader 供测试注入（缺省 policy_np.load_policy）。"""
    with _REG_LOCK:
        p = _REG.get(path)
        if p is None:
            p = PolicyPrior(path, catalog_data, loader)
            _REG[path] = p
        return p


class PolicyPrior:
    def __init__(self, path, catalog_data, loader=None):
        if loader is None:
            from ..models.policy_np import load_policy as loader
        self.scorer = loader(path, catalog=catalog_data)
        self.lock = threading.Lock()
        self.reset_stats()

    def reset_stats(self):
        self.st = {"calls": 0, "fails": 0, "changed": {}}
        self.ms = 0.0

    def stats(self):
        return {"calls": self.st["calls"], "fails": self.st["fails"], "changed": dict(sorted(self.st["changed"].items()))}

    def mark_changed(self, screen, changed):
        if changed:
            self.st["changed"][screen] = self.st["changed"].get(screen, 0) + 1

    def probs(self, resp, tel_records=None):
        """resp（外壳响应）→ (keys, fields, raw2i, probs)；不是策略界面 / 单选 / 打分返回 None 时为 None；异常记失败返回 None。"""
        from ..data.policy_dataset import decision_view
        from .oracle_tel import telemetry_list

        screen = resp["screen"]
        obs = resp["observation"]
        legal = resp.get("legal_actions") or []
        dv, _ = decision_view(screen, obs.get("screen") or {}, legal)
        if dv is None:
            return None
        keys, fields, raw2i = dv
        with self.lock:
            t0 = time.time()
            try:
                kw = {}
                if getattr(self.scorer, "wants_tel", False):
                    kw["tel"] = telemetry_list(list(tel_records or []), int(((obs.get("run") or {}).get("act")) or 1))
                if getattr(self.scorer, "wants_peek", False):
                    kw["peek"] = resp.get("peek")    # 策略输入 v4：调用方放进响应里的外壳预看（没有 = None，特征按「没有」）
                p = self.scorer(obs, screen, keys, fields, **kw)
                self.st["calls"] += 1
            except Exception:
                self.st["fails"] += 1
                p = None
            self.ms += (time.time() - t0) * 1000
        if p is None or len(p) != len(keys):
            return None
        return keys, fields, raw2i, [float(x) for x in p]

    def raw_prob(self, pr):
        """(keys, fields, raw2i, probs) → {原始键: 概率}。"""
        keys, fields, raw2i, p = pr
        return {k: p[i] for k, i in raw2i.items()}


def card_reward_candidates(prior, resp, k, tel_records):
    """卡牌奖励：策略概率前 K 个规范化动作 → [(标签, 原始键, 概率)]；标签 skip / pick / alt。失败返回 None（调用方退回原逻辑）。"""
    from ..data.policy_dataset import raw_key_for

    pr = prior.probs(resp, tel_records)
    if pr is None:
        return None
    keys, fields, raw2i, p = pr
    legal = resp.get("legal_actions") or []
    order = sorted(range(len(keys)), key=lambda i: (-p[i], i))[:max(1, k)]
    out = []
    for i in order:
        rk = raw_key_for(i, legal, raw2i)
        kind = fields[i].get("cat")
        a = next((x for x in legal if x.get("key") == rk), {})
        lab = "skip" if kind == "card_reward_alt" and a.get("option") == "Skip" else ("pick" if kind == "card_reward_pick" else "alt")
        out.append((lab, rk, round(p[i], 6)))
    return out


def reorder_by_prob(prior, resp, items, key_of, tel_records):
    """按策略概率给 items 重排（key_of(item) = 原始动作键）；同概率保持原次序。失败返回 None。"""
    pr = prior.probs(resp, tel_records)
    if pr is None:
        return None
    rp = prior.raw_prob(pr)
    idx = {id(x): j for j, x in enumerate(items)}
    return sorted(items, key=lambda x: (-rp.get(key_of(x), -1.0), idx[id(x)]))


def map_first_coord(prior, resp, tel_records):
    """地图界面：策略概率最高的可走格坐标（"c,r"）；失败返回 None。"""
    pr = prior.probs(resp, tel_records)
    if pr is None:
        return None
    keys, fields, raw2i, p = pr
    i = max(range(len(keys)), key=lambda j: (p[j], -j))
    f = fields[i]
    if f.get("col") is None or f.get("row") is None:
        return None
    return f"{f['col']},{f['row']}"
