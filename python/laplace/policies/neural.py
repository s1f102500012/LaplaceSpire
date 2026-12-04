"""策略头驱动的局外策略（采样端）。六类决策界面且规范化后合法动作 > 1 时，按打分函数给的概率按温度采样（或取最大）；
其余界面与战斗照旧交给启发式底座 / 求解器。过滤与规范化直接用 data/policy_dataset.py 的 decision_view，与训练端同一份代码。

策略名写法（与「底层策略@扰动概率」并列）：

    Neural:<模型>[@参数,...][#g=<G> | #s=<K>]

- <模型>：stub-uniform（均匀随机桩）、stub-cardval（按 card_val 做 softmax 的启发式桩），或模型导出文件前缀（交给
  load_scorer：laplace.models.policy_np.load_policy(前缀)，由模型那边实现）。
- 参数（逗号分隔，可省）：tau=<温度>（缺省 1.0；tau=0 取最大）、base=<启发式底座>（缺省 Balanced，可 GreedyElite / ThinDeck；
  底座的扰动率按它自己的参数，四个旧名里只有 EpsilonExplore 非 0，不建议当底座）。
- #g=<G>：每颗种子跑 G 条，采样编号 0..G-1（runner 展开；collect 的一个作业 = 一颗种子 G 条）；#s=<K>：只跑采样编号 K（缺省 0）。

随机数：无状态 u01(种子, 观测步号, "neural:<采样编号>")（heuristic.u01 同一个散列）。同一（种子、采样编号、策略、温度）逐字可重跑，
不同采样编号互相独立。打分函数必须是确定性的（同观测同输出）。

逐步记录（runner 把 policy.step_extra() 并进每步 extra）：extra.pol = {policy_step, sample, tau, 以及策略步上的 keys（规范化键）、
chosen（下标）、logp（温度后分布上所选动作的对数概率）、probs（打分函数原始概率，未加温度）}。
"""
from __future__ import annotations

import collections
import time
import math
import re

from ..data.policy_dataset import decision_view, policy_logp, raw_key_for, sample_index, tempered
from .heuristic import HeuristicPolicy, u01

NEURAL_PREFIX = "Neural:"
LOOP_CAP = 30          # 同一层同一（界面, 合法动作集合）反复出现这么多次后改交启发式（防策略在可反复选的事件里打转）
_NAME_RE = re.compile(r"^Neural:(?P<model>[^@#]+)(?:@(?P<params>[^#]*))?(?:#(?P<gs>[gs])=(?P<n>\d+))?$")


def is_neural(name):
    return isinstance(name, str) and name.startswith(NEURAL_PREFIX)


def parse_name(name):
    """策略名 → {model, tau, base, g, s}。写错抛 ValueError。"""
    m = _NAME_RE.match(name or "")
    if not m:
        raise ValueError(f"策略名 {name!r} 不合 Neural:<模型>[@tau=..,base=..][#g=G|#s=K] 的写法")
    out = {"model": m.group("model"), "tau": 1.0, "base": "Balanced", "g": 1, "s": 0}
    for kv in filter(None, (m.group("params") or "").split(",")):
        k, _, v = kv.partition("=")
        if k == "tau":
            out["tau"] = float(v)
            if out["tau"] < 0:
                raise ValueError("tau 不能为负")
        elif k == "base":
            from .heuristic import policy_params
            policy_params(v)
            out["base"] = v
        else:
            raise ValueError(f"策略名 {name!r}：不认识的参数 {k}")
    if m.group("gs") == "g":
        out["g"] = int(m.group("n"))
        if out["g"] < 1:
            raise ValueError("g 至少 1")
    elif m.group("gs") == "s":
        out["s"] = int(m.group("n"))
    return out


def sample_names(name):
    """带 #g=G 的名字展开成 G 个单采样名（#s=0..G-1）；其余原样返回一个。"""
    if not is_neural(name):
        return [name]
    p = parse_name(name)
    base = re.sub(r"#[gs]=\d+$", "", name)
    if p["g"] > 1 or "#g=" in name:
        return [f"{base}#s={k}" for k in range(p["g"])]
    return [f"{base}#s={p['s']}"]


# ---------------------------------------------------------------- 打分函数（桩与模型）

class UniformScorer:
    name = "stub-uniform"

    def __call__(self, obs, screen, keys, fields):
        return [1.0 / len(keys)] * len(keys)


class CardValScorer:
    """启发式桩：每个动作一个分数（牌 → card_val；商店的牌按 card_val 减价格/100；其余 0），softmax。只为有一个非平凡的分布可测。"""
    name = "stub-cardval"

    def __init__(self, catalog):
        from ..search.scoring import Cat
        self.cat = Cat(catalog)

    def score(self, f):
        from ..search.scoring import card_val
        cat = f.get("cat")
        if cat in ("card_reward_pick", "card_select_pick", "card_select_add"):
            return card_val({"id": f.get("card"), "upgrades": f.get("upgrades") or 0}, self.cat)
        if cat in ("shop_buy", "fake_merchant_buy") and f.get("entry_kind") == "card":
            return card_val({"id": f.get("item")}, self.cat) - (f.get("cost") or 0) / 100.0
        return 0.0

    def __call__(self, obs, screen, keys, fields):
        s = [self.score(f) for f in fields]
        m = max(s)
        e = [math.exp(v - m) for v in s]
        z = sum(e)
        return [v / z for v in e]


def load_scorer(model, catalog=None):
    """模型名 → 打分函数 scorer(obs, screen, keys, fields) → 概率列表（与 keys 等长、和为 1）或 None（交给启发式）。"""
    if model == "stub-uniform":
        return UniformScorer()
    if model == "stub-cardval":
        return CardValScorer(catalog)
    from ..models.policy_np import load_policy      # 模型那边提供（约定见 docs/plan/policy-head-data.md「采样端」）
    return load_policy(model, catalog=catalog)


# ---------------------------------------------------------------- 策略

class NeuralPolicy:
    def __init__(self, name, catalog, seed="", empirical=None, scorer=None):
        p = parse_name(name)
        if p["g"] > 1:
            raise ValueError("NeuralPolicy 一次只跑一个采样编号：先用 sample_names 展开 #g=G")
        self.name = name
        self.cfg = p
        self.seed = seed
        self.sample = p["s"]
        self.tau = p["tau"]
        self.base = HeuristicPolicy(p["base"], catalog, seed=seed, empirical=empirical)
        self.scorer = scorer if scorer is not None else load_scorer(p["model"], catalog)
        self.stats = collections.Counter()
        self.seen = collections.Counter()
        self._extra = None
        self.tel = []    # 本局已打的战斗（search/oracle_tel.combat_record），在线累计战斗遥测用

    def observe_combat(self, log):
        """runner 每打完一场战斗调一次（combat_log）；遥测口径与训练端同一份代码（search/oracle_tel.py）。"""
        from ..search.oracle_tel import combat_record
        self.tel.append(combat_record(log))

    def telemetry(self, obs):
        from ..search.oracle_tel import telemetry_list
        return telemetry_list(self.tel, int(((obs.get("run") or {}).get("act")) or 1))

    @property
    def run_tag(self):
        """写进 run_id / 日志文件名的短标签（不含 / : @ # 这些字符）。"""
        model = re.sub(r"[^A-Za-z0-9_.]", "_", self.cfg["model"].rsplit("/", 1)[-1])
        return f"Neural_{model}_t{self.tau:g}_{self.cfg['base']}_s{self.sample}".replace("@", "e")

    def step_extra(self):
        """上一步要并进 extra 的字段（runner 调用）。"""
        return {"pol": self._extra} if self._extra is not None else {}

    def act(self, resp, peek=None):
        obs = resp["observation"]
        legal = resp["legal_actions"]
        screen = resp["screen"]
        scr = obs.get("screen") or {}
        self._extra = None
        dv, _ = decision_view(screen, scr, legal)
        if dv is not None and screen == "card_reward" and self.base.forced_card:
            dv = None          # 不许跳过的奖励组被迫重开的卡牌奖励：交给启发式（它必选一张）
            self.stats["forced_card_to_base"] += 1
        if dv is not None:
            sig = ((obs.get("run") or {}).get("floor"), screen, tuple(a["key"] for a in legal))
            self.seen[sig] += 1
            if self.seen[sig] > LOOP_CAP:
                self.stats[f"loop_fallback:{screen}"] += 1
                dv = None
        if dv is not None:
            keys, fields, raw2i = dv
            t_inf = time.perf_counter()
            kw = {}
            if getattr(self.scorer, "wants_tel", False):
                kw["tel"] = self.telemetry(obs)
            if getattr(self.scorer, "wants_peek", False):
                kw["peek"] = resp.get("peek")      # 策略输入 v4：调用方（rollout）放进响应里的外壳预看，没有 = None
            probs = self.scorer(obs, screen, keys, fields, **kw)
            self.stats["infer_us"] += int((time.perf_counter() - t_inf) * 1e6)   # 推理耗时（只进 runs 记录，不进逐步日志）
            if probs is not None:
                probs = [float(x) for x in probs]
                if len(probs) != len(keys) or abs(sum(probs) - 1.0) > 1e-6 or min(probs) < 0:
                    raise ValueError(f"打分函数返回的概率不合法：{len(probs)} 个、和 {sum(probs)}（{screen}）")
                dist = tempered(probs, self.tau)
                i = sample_index(dist, u01(self.seed, obs.get("step"), f"neural:{self.sample}"))
                key = raw_key_for(i, legal, raw2i)
                self._extra = {"policy_step": True, "sample": self.sample, "tau": self.tau, "keys": keys, "chosen": i,
                               "logp": policy_logp(probs, self.tau, i), "probs": probs}
                self.stats[f"policy_step:{screen}"] += 1
                self._sync_base(resp, key)
                return key
            self.stats[f"scorer_none:{screen}"] += 1
        key = self.base.act(resp, peek=peek)
        self._extra = {"policy_step": False, "sample": self.sample, "tau": self.tau}
        return key

    def _sync_base(self, resp, key):
        """策略替启发式做了决定时，补上启发式自己会记的状态（跳过的卡牌奖励不再重开）。"""
        if resp["screen"] == "card_reward" and key.startswith("card_reward:alt:"):
            pend = getattr(self.base, "_pending_card_reward", None)
            if pend is not None:
                self.base.card_skipped.add(pend)
        if resp["screen"] == "card_reward":
            self.base.forced_card = False
