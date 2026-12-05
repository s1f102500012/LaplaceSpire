"""策略头接进整局束搜索（全部是开关，缺省全关；只在开关打开时才被 import）：

- --policy-actor PREFIX：策略头能决策的界面（地图、卡牌奖励、休息处、商店、事件、牌组选牌）的缺省动作取策略概率最高的动作
  （与 laplace/rl/rollout.play_game 的 tau=0 单趟同一套 NeuralPolicy，含它的启发式底座与防打转），其余界面照旧走底座
  Balanced。策略状态（战斗遥测、底座的跳过记录、防打转计数）随束节点往下传：每条分支从父节点的状态深拷贝一份（同
  rl/policy_retry 的快照续打），所以束宽 1、不分叉时整局与 tau=0 单趟逐步相同。
- --policy-gate G（配 --policy-kmax K、--policy-gate-act3 G3、--policy-gate-ratio R）：分叉界面的候选换成
  「概率最高的动作 + 其余概率 ≥ 门槛（且 ≥ R·p_max）的动作，按概率取前 K 个」。
- --policy-rank：同层留存换成「累计对数概率最高的节点保送 1 席 + 其余按 w·z(V) + (1−w)·z(S_total) + c·z(平均每步 log p)，
  同父最多 parent_cap 个」（select_by_policy）。
- --budget-by-act：预算按幕分（budget_stage_by_act）。
- 策略输入 v4 的检查点（导出 feat_ver ≥ 4，即 PolicyScorer.wants_peek）：rl/rollout.PEEK_SCREENS 里的策略步在打分之前照
  rollout.play_game 取一次外壳预看（attach_peek），放进 resp["peek"]，主线、门控候选、地图候选的打分都用它；叶子地图界面取的
  预看记在策略状态 map_peek 上，子任务恢复同一局面后进格那一步直接复用。v3 及更早的检查点不取，行为不变。
- 做药水取舍的检查点（PolicyScorer.potion_decisions）：ActorScorer 照样声明，奖励界面的药水决策与 rollout 一样交给策略头。

推理只走 laplace.models.policy_np（纯 NumPy）；同一导出前缀全进程只加载一次，调用加锁（各外壳线程共用）。
"""
from __future__ import annotations

import copy
import math
import os
import threading
import time

_REG = {}
_REG_LOCK = threading.Lock()
_INFER_LOCK = threading.Lock()
_MS = [0.0]

GATE_SCREENS = ("card_reward", "rest_site", "shop", "fake_merchant", "event")
LOGP_FLOOR = 1e-12


# ---------------------------------------------------------------- 纯函数（单元测试覆盖）

def ranked_order(probs):
    """概率从高到低；同概率下标小的在前（与 tempered(tau=0) 的取最大规则一致）。"""
    return sorted(range(len(probs)), key=lambda i: (-probs[i], i))


def gate_candidates(probs, gate, kmax, ratio=None, allowed=None):
    """门控候选下标：允许集合里概率最高的动作必入选，其余要 p ≥ gate（给了 ratio 时还要 p ≥ ratio·p_max），按概率取前 kmax 个。
    allowed：可选的下标集合（事件去掉自杀项后剩下的）；None = 全部。返回 [] 表示没有可选项。"""
    order = [i for i in ranked_order(probs) if allowed is None or i in allowed]
    if not order:
        return []
    pmax = probs[order[0]]
    out = [order[0]]
    for i in order[1:]:
        if len(out) >= max(1, kmax):
            break
        if probs[i] >= gate and (ratio is None or probs[i] >= ratio * pmax):
            out.append(i)
    return out


def gate_for_act(act, gate, gate_act3):
    """第三幕（及以后）用更紧的门槛；gate_act3 为 None 时与 gate 相同。"""
    if (act or 1) >= 3 and gate_act3 is not None:
        return gate_act3
    return gate


def zscores(xs):
    """本层内标准化；None 当作均值（z = 0）；标准差为 0 时全 0。"""
    vals = [x for x in xs if x is not None]
    if len(vals) < 2:
        return [0.0] * len(xs)
    m = sum(vals) / len(vals)
    sd = math.sqrt(sum((x - m) ** 2 for x in vals) / len(vals))
    if sd < 1e-12:
        return [0.0] * len(xs)
    return [0.0 if x is None else (x - m) / sd for x in xs]


def select_by_policy(nodes, b_cur, value_mix=0.5, logp_coef=0.25, parent_cap=2):
    """--policy-rank 的同层留存。nodes：去重后的候选（维持任务次序），每个有 .cum_logp、.n_pol、.value、.scores["total"]、
    .parent_id、.order。规则：
      a. 保送 1 席：累计对数概率最高的节点（同分取 order 小的）必留；
      b. 其余按 mix = w·z(V) + (1−w)·z(S_total) + c·z(平均每步 log p) 从高到低（同分取 order 小的）；
      c. 同一父节点（parent_id 不为 None）最多 parent_cap 个（保送席也算）；名额因此填不满时就少留，不放宽；
    返回 (幸存者（保送席在前，其余按 mix 次序）, 被截掉的（维持原次序）, 诊断 dict)。每个节点写 .niche（escort / mix）
    与 .rank_info（mix 及其分量）。"""
    if not nodes:
        return [], [], {"escort": None, "mix_top": None, "escort_is_mix_top": True}
    avg = [(n.cum_logp or 0.0) / n.n_pol if n.n_pol else 0.0 for n in nodes]
    zv = zscores([n.value for n in nodes])
    zs = zscores([n.scores["total"] for n in nodes])
    zl = zscores(avg)
    for n, a, v, s, l in zip(nodes, avg, zv, zs, zl):
        mix = value_mix * v + (1 - value_mix) * s + logp_coef * l
        n.rank_info = {"cum_logp": round(n.cum_logp or 0.0, 6), "avg_logp": round(a, 6), "n_pol": n.n_pol or 0,
                       "value": None if n.value is None else round(n.value, 6), "z_value": round(v, 6), "z_total": round(s, 6),
                       "z_logp": round(l, 6), "mix": round(mix, 6)}
    escort = max(nodes, key=lambda n: (n.cum_logp or 0.0, -n.order))
    by_mix = sorted(nodes, key=lambda n: (-n.rank_info["mix"], n.order))
    chosen, per_parent = [], {}

    def take(n, niche):
        n.niche = niche
        chosen.append(n)
        if n.parent_id is not None:
            per_parent[n.parent_id] = per_parent.get(n.parent_id, 0) + 1

    if b_cur >= 1:
        take(escort, "escort")
    for n in by_mix:
        if len(chosen) >= b_cur:
            break
        if n is escort:
            continue
        if n.parent_id is not None and per_parent.get(n.parent_id, 0) >= parent_cap:
            continue
        take(n, "mix")
    ids = {id(n) for n in chosen}
    pruned = [n for n in nodes if id(n) not in ids]
    for n in pruned:
        n.prune_reason = "beam_cut"
    for i, n in enumerate(by_mix):
        n.rank_info["mix_rank"] = i + 1
    info = {"escort": escort.branch_id, "mix_top": by_mix[0].branch_id, "escort_is_mix_top": escort is by_mix[0],
            "parent_capped": sum(1 for n in by_mix if id(n) not in ids and n.parent_id is not None
                                 and per_parent.get(n.parent_id, 0) >= parent_cap)}
    return chosen, pruned, info


ACT_CAPS = {1: 0.35, 2: 0.70}     # 第一幕累计用到总预算 35%、第二幕累计 70% 时本幕内收紧一档
ACT3_RESERVE = 0.30               # 第三幕起至少还有总预算的 30%
PREBOSS_LAYERS = 3                # 第三幕首领前这么多层内束宽不降到 1


def budget_stage_by_act(used, total, act, act_start_used, prev=0):
    """--budget-by-act 的降级档（0..3，对应 beam.layer_plan 的档位）。prev：本幕内已到的档（换幕时调用方传 0 = 恢复）。
    - 第一 / 二幕：累计 used ≥ ACT_CAPS[幕]·total → 1 档（只收紧一档）；累计已达 total（第三幕的预留被吃光）→ 3 档。
    - 第三幕及以后：本幕预算 = max(total − 进本幕时的 used, 0.30·total)，按本幕已用比例 ≥70% → 1、≥85% → 2、≥100% → 3。
    只升不降（本幕内）。"""
    if not total:
        return prev
    a = act or 1
    if a in ACT_CAPS:
        s = 3 if used >= total else (1 if used >= ACT_CAPS[a] * total else 0)
        return max(prev, s)
    allot = max(total - act_start_used, ACT3_RESERVE * total)
    f = (used - act_start_used) / allot if allot > 0 else 1.0
    s = 3 if f >= 1.0 else 2 if f >= 0.85 else 1 if f >= 0.70 else 0
    return max(prev, s)


def preboss_floor(b_cur, beam_width, act, steps):
    """第三幕首领前 PREBOSS_LAYERS 层内（steps = 束里离首领最近的步数）束宽最少 2（束宽本身 ≥ 2 时）。"""
    if (act or 1) >= 3 and steps is not None and steps <= PREBOSS_LAYERS and beam_width >= 2 and b_cur < 2:
        return 2
    return b_cur


# ---------------------------------------------------------------- 模型与策略状态

def resolve_prefix(path):
    """检查点目录（含 policy.npz）→ <目录>/policy；带 .npz / .json 后缀的去掉后缀。"""
    if os.path.isdir(path) and os.path.exists(os.path.join(path, "policy.npz")):
        return os.path.join(path, "policy")
    if path.endswith((".npz", ".json")):
        return path.rsplit(".", 1)[0]
    return path


def get_model(prefix, catalog_data, loader=None):
    """同一导出前缀全进程只加载一次（PolicyScorer）。loader 供测试注入。"""
    prefix = resolve_prefix(prefix)
    with _REG_LOCK:
        m = _REG.get(prefix)
        if m is None:
            if loader is None:
                from ..models.policy_np import load_policy as loader
            m = loader(prefix, catalog=catalog_data)
            _REG[prefix] = m
        return m


def infer_ms():
    return _MS[0]


def reset_infer_ms():
    _MS[0] = 0.0


def wants_peek(model):
    return bool(getattr(model, "wants_peek", False))


def attach_peek(sh, resp, model, stats=None):
    """策略要外壳预看（wants_peek）且本界面是 rl/rollout 会取预看的策略步（界面在 PEEK_SCREENS、decision_view 给得出候选，
    判定与 rollout.play_game 相同）时调一次 peek_features.fetch_peek，结果放进 resp["peek"]。返回预看或 None。
    外壳的 peek 在保存 / 试走 / 恢复里取完并核对整份存档与之前逐字相同，不改局面（试走撞到致命中止时先恢复再报 run_aborted，照常抛出）。"""
    from ..data.policy_dataset import decision_view
    from ..rl.rollout import PEEK_SCREENS
    screen = resp.get("screen")
    if not wants_peek(model) or screen not in PEEK_SCREENS:
        return None
    if not decision_view(screen, resp["observation"].get("screen") or {}, resp.get("legal_actions") or [])[0]:
        return None
    from ..models.peek_features import fetch_peek
    pk = fetch_peek(sh, resp, stats)
    resp["peek"] = pk
    return pk


def merge_peek_stats(acc, st):
    """fetch_peek 的计数（n / ms / err / err_codes / by_screen）累加进 acc。"""
    for k in ("n", "ms", "err"):
        acc[k] = acc.get(k, 0) + st.get(k, 0)
    for k, v in (st.get("err_codes") or {}).items():
        acc.setdefault("err_codes", {})[k] = acc.get("err_codes", {}).get(k, 0) + v
    for k, v in (st.get("by_screen") or {}).items():
        acc.setdefault("by_screen", {})[k] = acc.get("by_screen", {}).get(k, 0) + v[0]
    return acc


def _probs_value(inner, obs, screen, keys, fields, tel, peek=None):
    kw = {"tel": tel}
    if peek is not None:
        kw["peek"] = peek
    with _INFER_LOCK:
        t0 = time.time()
        try:
            if hasattr(inner, "probs_value"):
                p, v = inner.probs_value(obs, screen, keys, fields, **kw)
            else:
                p, v = inner(obs, screen, keys, fields, **kw), None
        finally:
            _MS[0] += (time.time() - t0) * 1000
    return p, v


class ActorScorer:
    """给 NeuralPolicy 用的打分函数：概率原样来自策略头；decide(screen, keys, fields, probs) 返回要强制选的规范化下标
    （None = 取最大）。强制时返回独热（同 rl/policy_retry.ForcingScorer），NeuralPolicy(tau=0) 就取它。last 记最近一次的
    概率、所选、价值。"""
    wants_tel = True

    def __init__(self, inner):
        self.inner = inner
        self.decide = None
        self.last = None

    @property
    def wants_peek(self):
        return wants_peek(self.inner)

    @property
    def potion_decisions(self):
        return bool(getattr(self.inner, "potion_decisions", False))

    def __call__(self, obs, screen, keys, fields, tel=None, peek=None):
        p, v = _probs_value(self.inner, obs, screen, keys, fields, tel, peek)
        if p is None:
            self.last = None
            return None
        p = [float(x) for x in p]
        top = ranked_order(p)[0]
        idx = self.decide(screen, keys, fields, p) if self.decide is not None else None
        if idx is None or not 0 <= idx < len(p):
            idx = top
        self.last = {"screen": screen, "keys": list(keys), "probs": p, "chosen": idx, "value": v}
        if idx == top:
            return p
        return [1.0 if j == idx else 0.0 for j in range(len(p))]


def new_actor(model, catalog, seed):
    """一局开头的策略状态：NeuralPolicy(tau=0)，打分函数包一层 ActorScorer。catalog：静态目录（dict 或 heuristic.Catalog）。"""
    from ..policies.neural import NeuralPolicy
    return NeuralPolicy("Neural:actor@tau=0", catalog, seed=seed, scorer=ActorScorer(model))


def clone_actor(pol):
    """分支开始时深拷贝父节点的策略状态（模型与目录共享不拷）。"""
    shared = [pol.scorer.inner, pol.base.cat]
    if pol.base.empirical is not None:
        shared.append(pol.base.empirical)
    c = copy.deepcopy(pol, {id(o): o for o in shared})
    c.scorer.decide = None
    c.scorer.last = None
    return c


def probe(pol, resp):
    """不改策略状态地看一眼：本界面若是 NeuralPolicy 会交给策略头的步，返回 (keys, fields, raw2i, probs, value)，否则 None。
    判定条件与 NeuralPolicy.act 相同（规范化后 ≥ 2 个动作、不是被迫重开的卡牌奖励、没到防打转上限）。"""
    from ..data.policy_dataset import decision_view
    from ..policies.neural import LOOP_CAP
    obs = resp["observation"]
    screen = resp["screen"]
    legal = resp.get("legal_actions") or []
    dv, _ = decision_view(screen, obs.get("screen") or {}, legal)
    if dv is None:
        return None
    if screen == "card_reward" and pol.base.forced_card:
        return None
    sig = ((obs.get("run") or {}).get("floor"), screen, tuple(a["key"] for a in legal))
    if pol.seen[sig] + 1 > LOOP_CAP:
        return None
    keys, fields, raw2i = dv
    inner = pol.scorer.inner
    pk = resp.get("peek") if wants_peek(inner) else None
    p, v = _probs_value(inner, obs, screen, keys, fields, pol.telemetry(obs), pk)
    if p is None or len(p) != len(keys):
        return None
    return keys, fields, raw2i, [float(x) for x in p], v


def value_single(pol, resp):
    """规范化后只剩 1 个动作的界面（典型：地图上只有一格可走，decision_view 记 drop_single，probe 返回 None、节点没有 V）上
    额外算一次价值头输出；不改策略状态。别的原因（不是决策界面、防打转上限、≥ 2 个动作）一律 None。
    只给漏杀诊断记录用，不进 --policy-rank 的混合分（排序与以前逐字相同）。"""
    from ..data.policy_dataset import DECISION_SCREENS, canon_legal, is_undo
    screen = resp["screen"]
    if screen not in DECISION_SCREENS:
        return None
    obs = resp["observation"]
    scr = obs.get("screen") or {}
    if screen == "card_select" and scr.get("inCombat"):
        return None
    legal = [a for a in resp.get("legal_actions") or [] if not is_undo(a, scr)]
    keys, fields, _ = canon_legal(legal, scr)
    if len(keys) != 1:
        return None
    inner = pol.scorer.inner
    if not hasattr(inner, "value_single"):
        return None
    with _INFER_LOCK:
        t0 = time.time()
        try:
            return inner.value_single(obs, fields, tel=pol.telemetry(obs))
        finally:
            _MS[0] += (time.time() - t0) * 1000


def can_force(resp, want):
    """want（原始动作键）能否映射到本界面的规范化策略动作。"""
    from ..data.policy_dataset import decision_view
    dv, _ = decision_view(resp["screen"], (resp["observation"].get("screen") or {}), resp.get("legal_actions") or [])
    return dv is not None and want in dv[2]


def act(pol, resp, want=None):
    """走一步：want（原始动作键）能映射到规范化动作时强制选它，否则取策略最大 / 交给底座。返回 (动作键, 策略步信息或 None)；
    策略步信息 = {screen, key（规范化）, logp（所选动作在原始概率下的 log）}。want 映射不到时（宏策略、底座界面）调用方自己处理。"""
    from ..data.policy_dataset import decision_view
    want_i = None
    if want is not None:
        dv, _ = decision_view(resp["screen"], (resp["observation"].get("screen") or {}), resp.get("legal_actions") or [])
        if dv is not None:
            want_i = dv[2].get(want)
    sc = pol.scorer
    sc.decide = (lambda *_: want_i) if want_i is not None else None
    sc.last = None
    try:
        key = pol.act(resp, peek=None)      # peek=None：与 rl/rollout.play_game 相同（底座不试走事件）；策略的预看在 resp["peek"]
    finally:
        sc.decide = None
    ex = pol._extra or {}
    info = None
    if ex.get("policy_step") and sc.last is not None:
        p = sc.last["probs"][sc.last["chosen"]]
        info = {"screen": resp["screen"], "key": sc.last["keys"][sc.last["chosen"]], "logp": math.log(max(p, LOGP_FLOOR))}
    return key, info


def gated_fork_candidates(resp, br, cfg, peek):
    """--policy-gate 下策略界面的分叉候选 [(标签, 原始键, 概率)]（概率从高到低）。不是门控界面时返回 None（调用方走原逻辑）。
    记下本房第一个商店 / 事件界面已看过（之后的页不再分叉，取策略最大）。事件先试走、去掉自杀项（event_banned / 没试走到）。
    返回 1 个候选也有意义：事件的策略最大是自杀项时，调用方用它替换缺省动作。"""
    from ..data.policy_dataset import raw_key_for
    from ..host_client.client import ShellError
    from ..policies.heuristic import event_banned
    screen = resp["screen"]
    if screen not in GATE_SCREENS:
        return None
    obs = resp["observation"]
    legal = resp.get("legal_actions") or []
    if screen == "card_reward":
        if not cfg.card_reward_fork or br.pol.forced_card:
            return []
    elif screen == "rest_site":
        if any(a.get("kind") == "rest_leave" for a in legal):
            return []
    elif screen in ("shop", "fake_merchant"):
        if br.shop_seen:
            return []
        br.shop_seen = True
    elif screen == "event":
        if br.event_seen:
            return []
        br.event_seen = True
    pr = probe(br.actor, resp)
    if pr is None:
        return []
    keys, fields, raw2i, p, _ = pr
    allowed = None
    kmax = cfg.policy_kmax
    if screen == "event":
        try:
            r = peek([{"kind": "event_options"}])
            res = {o["action"]: o for o in r["results"][0]["options"]}
        except ShellError:
            return []
        allowed = set()
        for a in legal:
            i = raw2i.get(a.get("key"))
            o = res.get(a.get("key"))
            if i is not None and o and not event_banned(o):
                allowed.add(i)
        kmax = min(kmax, cfg.event_cap)
    act_no = int(((obs.get("run") or {}).get("act")) or 1)
    g = gate_for_act(act_no, cfg.policy_gate, cfg.policy_gate_act3)
    idxs = gate_candidates(p, g, kmax, cfg.policy_gate_ratio, allowed)
    out = []
    for i in idxs:
        rk = raw_key_for(i, legal, raw2i)
        out.append((fields[i].get("cat") or screen, rk, round(p[i], 6)))
    return out


def map_options(pol, resp, nodes, cfg):
    """叶子地图界面：策略概率与价值。返回 (地图候选 [(动作键, 坐标, 房型, 概率或路线分)], 价值或 None)；策略不管这一步时 (None, None)。
    门控打开：候选 = gate_candidates（概率最高的格必入选）；否则第一名取策略最大，其余照 rank_map_options_first。"""
    from .scoring import rank_map_options_first
    pr = probe(pol, resp)
    if pr is None:
        return None, None
    keys, fields, raw2i, p, v = pr
    obs = resp["observation"]
    coord = lambda i: f"{fields[i].get('col')},{fields[i].get('row')}"
    if getattr(cfg, "policy_gate", None) is not None:
        rt = {n["coord"]: n.get("roomType") or n.get("screen") or "?" for n in nodes if n.get("coord")}
        act_no = int(((obs.get("run") or {}).get("act")) or 1)
        g = gate_for_act(act_no, cfg.policy_gate, cfg.policy_gate_act3)
        idxs = gate_candidates(p, g, cfg.policy_kmax, cfg.policy_gate_ratio)
        out = [(f"map:{coord(i)}", coord(i), rt.get(coord(i), fields[i].get("room")), round(p[i], 6)) for i in idxs
               if fields[i].get("col") is not None]
        return out, v
    top = ranked_order(p)[0]
    if fields[top].get("col") is None:
        return None, v
    return rank_map_options_first(obs, nodes, coord(top), 3), v
