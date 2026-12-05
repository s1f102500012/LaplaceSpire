"""策略头驱动的局外策略（采样端）。六类决策界面且规范化后合法动作 > 1 时，按打分函数给的概率按温度采样（或取最大）；
其余界面与战斗照旧交给启发式底座 / 求解器。过滤与规范化直接用 data/policy_dataset.py 的 decision_view，与训练端同一份代码。
另有药水取舍（奖励界面「栏满 + 有被挡的药水 + 底座已领完其它奖励」，见 policy_dataset.potion_view）：只有模型带
potion_decisions（升级加了药水分支且热启动过）才由打分函数出，否则照旧交给底座的稀有度规则；这类步的 fields 放进 extra。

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

from ..data.policy_dataset import decision_view, policy_logp, potion_teacher, potion_view, raw_key_for, sample_index, tempered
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
        # 奖励界面的药水取舍：打分函数声明会做（potion_decisions，即检查点 potion_swap 且 potion_bc）才交给它，否则底座的稀有度规则
        self.potion_on = bool(getattr(self.scorer, "potion_decisions", False))
        self.potion_record = False     # 采样热启动数据用：模型不做这类决策时，也把决策点（与规则的选择）记进 potion_log
        self.potion_log = []
        self._potion_take = None       # 上一步换药丢掉了旧药水：这一步必须领的那个奖励 (层, i, j)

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
        if screen == "rewards" and (self.potion_on or self.potion_record or self._potion_take is not None):
            key = self._potion_act(resp)
            if key is not None:
                return key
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

    def _potion_act(self, resp):
        """奖励界面的药水取舍（见 policy_dataset.potion_view）。返回动作键；None = 不是决策点，照常往下走。"""
        obs = resp["observation"]
        floor = (obs.get("run") or {}).get("floor")
        take, self._potion_take = self._potion_take, None
        if take is not None and take[0] == floor:
            # 换药的第二步：领选中的那个奖励（不让底座按价值去领别的）
            for a in resp["legal_actions"]:
                if a.get("kind") == "reward_take" and a.get("index") == take[1] and a.get("linkedIndex") == take[2]:
                    self.stats["potion_take"] += 1
                    self._extra = {"policy_step": False, "sample": self.sample, "tau": self.tau}
                    return a["key"]
            self.stats["potion_take_missing"] += 1
        pv = potion_view(resp, self.base)
        if pv is None:
            return None
        keys, fields, raws = pv
        sig = (floor, "rewards", tuple(a["key"] for a in resp["legal_actions"]))
        self.seen[sig] += 1
        if self.seen[sig] > LOOP_CAP:
            self.stats["loop_fallback:rewards"] += 1
            return None
        if not self.potion_on:
            # 只记录（热启动数据）：决策点、候选与规则的选择；动作仍由底座的规则出
            self.potion_log.append({"obs": obs, "keys": keys, "fields": fields, "teacher": potion_teacher(fields),
                                    "tel": self.telemetry(obs), "step": obs.get("step")})
            return None
        t_inf = time.perf_counter()
        kw = {"tel": self.telemetry(obs)} if getattr(self.scorer, "wants_tel", False) else {}
        probs = self.scorer(obs, "rewards", keys, fields, **kw)
        self.stats["infer_us"] += int((time.perf_counter() - t_inf) * 1e6)
        if probs is None:
            self.stats["scorer_none:rewards"] += 1
            return None
        probs = [float(x) for x in probs]
        if len(probs) != len(keys) or abs(sum(probs) - 1.0) > 1e-6 or min(probs) < 0:
            raise ValueError(f"打分函数返回的概率不合法：{len(probs)} 个、和 {sum(probs)}（rewards）")
        dist = tempered(probs, self.tau)
        i = sample_index(dist, u01(self.seed, obs.get("step"), f"neural:{self.sample}"))
        f = fields[i]
        self._extra = {"policy_step": True, "sample": self.sample, "tau": self.tau, "keys": keys, "chosen": i,
                       "logp": policy_logp(probs, self.tau, i), "probs": probs, "fields": fields}
        self.stats["policy_step:rewards"] += 1
        pend = self.base.potion_pending(obs)
        if f["cat"] == "potion_swap":
            # 记下「已为这瓶丢过药」（丢药没生效时不再反复问），下一步领它
            for d in pend:
                if d["i"] == f["i"] and d["j"] == f["j"]:
                    self.base.potion_swapped.add(d["sig"])
            self._potion_take = (floor, f["i"], f["j"])
            self.stats["potion_swap"] += 1
        else:
            for d in pend:              # 都不拿：告诉底座这些药水已经决定不换
                self.base.potion_swapped.add(d["sig"])
            self.stats["potion_keep"] += 1
        return raws[i]

    def _sync_base(self, resp, key):
        """策略替启发式做了决定时，补上启发式自己会记的状态（跳过的卡牌奖励不再重开）。"""
        if resp["screen"] == "card_reward" and key.startswith("card_reward:alt:"):
            pend = getattr(self.base, "_pending_card_reward", None)
            if pend is not None:
                self.base.card_skipped.add(pend)
        if resp["screen"] == "card_reward":
            self.base.forced_card = False
