"""训练局外动作策略头（阶段 A 离线热启动，只用束搜索数据）。

三项损失（权重 `--w-bc / --w-pref / --w-awr`）：
- 行为克隆 BC：胜局的决策步，交叉熵；样本权 = 抽取给的去重权 w ×（分歧步及其后 3 步 2.5）；
- 成对偏好：同种子「同状态分歧点」（精确签名）上胜方动作 a+ 与负方动作 a−：−log σ(β·(log π(a+) − log π(a−)))；
- 组内优势加权模仿 AWR：同种子各局按终局回报 R 算 A = clip((R − mean) / (std + 1e-4), −3, 3)；组内回报全相同
  （std < 1e-4）整组跳过；A > 0 的局的决策步做加权交叉熵，权 = w × A ×（分歧加权 2.5）。
贪心数据缺省不进模仿损失（`--include-greedy-bc` 打开，权 0.25）。

切分：按种子（`splits.group_bucket(模式, 种子) % 5 == --val-fold` 做验证），早停看验证分 = 胜局所选动作平均对数概率 +
分歧点成对正确率。种子里有留出前缀（`data/holdout.py`）的一律报错。
验证指标逐界面：所选动作 top-1 命中率、平均对数概率、分歧点「胜方动作概率 > 负方」的比例。

输入（数据抽取 `policy_dataset.py` 的输出，jsonl；字段假设见 docs/plan/policy-head-v1.md 第 4 节）：
- 决策步：{type: "step", seed, run_id, source, screen, observation, legal_actions, chosen | chosen_key, won, R, w?, div?, x_tel?}
- 分歧对：{type: "pair", seed, observation, legal_actions, pos | pos_key, neg | neg_key, w?, x_tel?}
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import time
import warnings
from collections import defaultdict

import numpy as np
import torch
import torch.nn.functional as F

from ..data import holdout
from ..data.catalog import Catalog
from ..data.splits import group_bucket
from ..models.macro_features import CardTable, build_macro_vocab, collate_states_np, encode_state, omni_slot_ids
from ..models.macro_oracle import MacroConfig
from ..models.macro_policy import build_policy, init_encoder_from_oracle, save_policy
from ..models.policy_features import action_features, build_policy_vocab, collate_actions_np, is_policy_step

DIV_WEIGHT = 2.5
GREEDY_BC_WEIGHT = 0.25


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- 优势与去重


def group_advantage(R: dict, eps: float = 1e-4, clip: float = 3.0) -> dict:
    """R：{run_id: 终局回报}（同一颗种子）。返回 {run_id: A}；组内回报全相同（std < eps）返回空字典（整组跳过）。"""
    if len(R) < 2:
        return {}
    v = np.array(list(R.values()), dtype=np.float64)
    sd = float(v.std())
    if sd < eps:
        return {}
    mu = float(v.mean())
    return {k: float(np.clip((r - mu) / (sd + eps), -clip, clip)) for k, r in R.items()}


def _sig(obs) -> str:
    from ..data.macro_dataset import _sig as sig

    return sig(obs)


def assign_weights(steps: list[dict], include_greedy=False, bad_leave="mask", bad_leave_weight=0.25) -> dict:
    """给每条决策步算 bc_w / awr_w（就地写入），返回统计。
    - BC：束搜索胜局；贪心胜局只在 include_greedy 时进、权 0.25；
    - AWR：同种子组内优势 A > 0 的局；
    - 两者都乘抽取给的 w（缺省 1）与分歧加权；同一（种子, 精确签名, 动作键）在 BC / AWR 里各只算一份（权按出现次数均分）。"""
    by_seed = defaultdict(dict)
    for s in steps:
        if s["source"] == "beam" or include_greedy:
            by_seed[s["seed_key"]][s["run_id"]] = s["R"]
    adv = {}
    st = defaultdict(int)
    for sk, R in by_seed.items():
        a = group_advantage(R)
        if not a:
            st["awr_groups_skipped"] += 1
        adv.update({(sk, k): v for k, v in a.items()})
    for s in steps:
        base = s.get("w", 1.0) * (DIV_WEIGHT if s.get("div") else 1.0) * s["use"]
        is_beam = s["source"] == "beam"
        s["bc_w"] = base * (1.0 if is_beam else (GREEDY_BC_WEIGHT if include_greedy else 0.0)) if s["won"] else 0.0
        A = adv.get((s["seed_key"], s["run_id"]), 0.0) if (is_beam or include_greedy) else 0.0
        s["awr_w"] = base * A if A > 0 else 0.0
        if s.get("bad_leave") and bad_leave != "keep":
            # 老师有钱不花的离店步：缺省掩掉（不算模仿损失），或降权
            f = 0.0 if bad_leave == "mask" else bad_leave_weight
            s["bc_w"] *= f
            s["awr_w"] *= f
            st["bad_leave_" + bad_leave] += 1
    for kw in ("bc_w", "awr_w"):
        groups = defaultdict(list)
        for s in steps:
            if s[kw] > 0:
                groups[(s["seed_key"], s["sig"], s["chosen_key"])].append(s)
        for g in groups.values():
            if len(g) > 1:
                for s in g:
                    s[kw] /= len(g)
                st[f"{kw}_dedup_groups"] += 1
    st["bc_steps"] = sum(s["bc_w"] > 0 for s in steps)
    st["awr_steps"] = sum(s["awr_w"] > 0 for s in steps)
    return dict(st)


# ---------------------------------------------------------------- 编码


def _idx(acts, rec, key_i, key_k):
    if rec.get(key_i) is not None:
        return int(rec[key_i])
    k = rec.get(key_k)
    for i, a in enumerate(acts):
        if a.get("key") == k:
            return i
    raise KeyError(f"{key_k}={k} 不在合法动作里")


def encode_record(rec: dict, cat, vocab, table, scat, acat=None) -> dict | None:
    """一条抽取记录 → 训练样本（状态编码 + 候选动作特征）。不是六类决策界面或单选步返回 None。"""
    from ..search.scoring import node_scores

    from ..data.policy_dataset import decision_view
    from ..models.policy_features import fields_to_action

    obs, raw = rec["observation"], rec["legal_actions"]
    dv, _ = decision_view(obs.get("screenKind"), obs.get("screen") or {}, raw)
    if dv is None:
        return None
    keys, fields, raw2i = dv
    acts = [{"key": k} for k in keys]
    for key in ("chosen", "pos", "neg"):  # 记录里给的是原始动作下标时换成规范化下标
        if rec.get(key) is not None and rec.get(key + "_canon") is None:
            rec = dict(rec, **{key: raw2i[raw[int(rec[key])].get("key")]})
    for key in ("chosen_key", "pos_key", "neg_key"):
        if rec.get(key) in raw2i:
            rec = dict(rec, **{key: keys[raw2i[rec[key]]]})
    st = encode_state(obs, cat, vocab, table, source="beam", v0=node_scores(obs, scat))
    st["x_tel"] = np.asarray(rec.get("x_tel") or np.zeros(8), np.float32)
    out = {"state": st, "actions": [action_features(fields_to_action(f), obs, cat, vocab, table, acat or scat) for f in fields],
           "keys": keys, "screen": obs.get("screenKind"), "seed": rec["seed"],
           "seed_key": f"{(obs.get('run') or {}).get('gameMode', 'Standard')}:{rec['seed']}", "w": float(rec.get("w", 1.0)),
           "source": rec.get("source", "beam"), "use": 1.0}
    if rec.get("type", "step") == "pair":
        out.update(type="pair", pos=_idx(acts, rec, "pos", "pos_key"), neg=_idx(acts, rec, "neg", "neg_key"))
    else:
        c = _idx(acts, rec, "chosen", "chosen_key")
        out.update(type="step", chosen=c, chosen_key=acts[c].get("key"), run_id=rec["run_id"], won=bool(rec.get("won")),
                   R=float(rec.get("R", 1.0 if rec.get("won") else 0.0)), div=bool(rec.get("div")), sig=_sig(obs))
    return out


def batch_of(items, ctab, omni_ids, dev):
    b = collate_states_np([it["state"] for it in items], ctab, omni_ids=omni_ids)
    b.update(collate_actions_np([it["actions"] for it in items], ctab))
    t = {k: torch.from_numpy(np.ascontiguousarray(v)).to(dev) for k, v in b.items()}
    return t


# ---------------------------------------------------------------- 损失


def step_losses(out, items, dev):
    """返回 (BC 加权和, AWR 加权和, 权重和)；被过滤（use=0）或权为 0 的步贡献严格为 0。"""
    logp = out["logp"]
    idx = torch.tensor([it["chosen"] for it in items], device=dev)
    lp = logp.gather(1, idx[:, None]).squeeze(1)
    wb = torch.tensor([it["bc_w"] * it["use"] for it in items], dtype=torch.float32, device=dev)
    wa = torch.tensor([it["awr_w"] * it["use"] for it in items], dtype=torch.float32, device=dev)
    return -(wb * lp).sum(), -(wa * lp).sum(), wb.sum() + wa.sum()


def pair_loss(out, items, dev, beta=1.0):
    logp = out["logp"]
    ip = torch.tensor([it["pos"] for it in items], device=dev)
    ineg = torch.tensor([it["neg"] for it in items], device=dev)
    d = logp.gather(1, ip[:, None]).squeeze(1) - logp.gather(1, ineg[:, None]).squeeze(1)
    w = torch.tensor([it["w"] for it in items], dtype=torch.float32, device=dev)
    return (w * F.softplus(-beta * d)).sum() / w.sum().clamp_min(1e-8)


# ---------------------------------------------------------------- 评测


@torch.no_grad()
def evaluate(model, steps, pairs, ctab, omni_ids, dev, bs=256) -> dict:
    model.eval()
    per = defaultdict(lambda: {"n": 0, "top1": 0.0, "logp": 0.0, "pairs": 0, "pair_ok": 0.0})
    shop = defaultdict(lambda: [0, 0.0, 0.0])  # 状态类别 → [步数, 策略给离店的概率和, 老师实际离店次数]
    for i in range(0, len(steps), bs):
        items = steps[i:i + bs]
        lp = model(batch_of(items, ctab, omni_ids, dev))["logp"].cpu().numpy()
        for it, row in zip(items, lp):
            li = it.get("leave_idx")
            if li is not None:
                for cls, on in (("afford_relic", it.get("afford_relic")), ("afford_none", it.get("afford_none")), ("all_shop", True)):
                    if on:
                        shop[cls][0] += 1
                        shop[cls][1] += float(np.exp(row[li]))
                        shop[cls][2] += float(it["chosen"] == li)
            if not it["won"]:
                continue
            d = per[it["screen"]]
            d["n"] += 1
            d["top1"] += float(int(np.argmax(row)) == it["chosen"])
            d["logp"] += float(row[it["chosen"]])
    for i in range(0, len(pairs), bs):
        items = pairs[i:i + bs]
        lp = model(batch_of(items, ctab, omni_ids, dev))["logp"].cpu().numpy()
        for it, row in zip(items, lp):
            ok = float(row[it["pos"]] > row[it["neg"]])
            for key in (it["screen"], f"act{it.get('act')}", f"{it['screen']}@act{it.get('act')}"):
                d = per[key]
                d["pairs"] += 1
                d["pair_ok"] += ok
    res = {}
    for sk, d in per.items():
        res[sk] = {"n": d["n"], "top1": d["top1"] / d["n"] if d["n"] else None, "mean_logp": d["logp"] / d["n"] if d["n"] else None,
                   "pairs": d["pairs"], "pair_acc": d["pair_ok"] / d["pairs"] if d["pairs"] else None}
    scr = [d for k, d in per.items() if not k.startswith("act") and "@" not in k]  # 只按界面汇总，免得按幕的桶重复计
    n = sum(d["n"] for d in scr)
    npr = sum(d["pairs"] for d in scr)
    res["_shop_leave"] = {k: {"n": v[0], "p_leave": v[1] / v[0] if v[0] else None, "teacher_leave": v[2] / v[0] if v[0] else None}
                          for k, v in shop.items()}
    res["_all"] = {"n": n, "top1": sum(d["top1"] for d in scr) / n if n else None,
                   "mean_logp": sum(d["logp"] for d in scr) / n if n else None, "pairs": npr,
                   "pair_acc": sum(d["pair_ok"] for d in scr) / npr if npr else None}
    return res


MAIN_SCREENS = ("card_reward", "map", "event", "rest_site")


ES_PAIR_WEIGHT = [1.0]


def val_score(ev) -> float:
    """早停分 = w × 验证集成对正确率（胜对负）+ 四类主界面（card_reward / map / event / rest_site）各自平均对数概率的平均（不含 shop）。
    w = --es-pair-weight（缺省 1.0）。"""
    lps = [ev[k]["mean_logp"] for k in MAIN_SCREENS if k in ev and ev[k].get("mean_logp") is not None]
    return ES_PAIR_WEIGHT[0] * (ev["_all"].get("pair_acc") or 0.0) + (sum(lps) / len(lps) if lps else 0.0)


# ---------------------------------------------------------------- 训练


def train(model, steps, pairs, val_steps, val_pairs, ctab, omni_ids, dev, epochs=20, bs=64, lr=1e-3, wd=1e-2, patience=4,
          w_bc=1.0, w_pref=1.0, w_awr=1.0, beta=1.0, seed=7, log_fn=log):
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    params = [p for p in model.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(params, lr=lr, weight_decay=wd)
    train_steps = [s for s in steps if s["bc_w"] > 0 or s["awr_w"] > 0]
    best = (-1e18, copy.deepcopy(model.state_dict()), -1)
    hist = []
    states = {}  # 每轮的权重（留最佳轮与其前两轮）
    bad = 0
    for ep in range(epochs):
        model.train()
        order = rng.permutation(len(train_steps))
        porder = rng.permutation(len(pairs)) if pairs else []
        nb = max(1, math.ceil(len(order) / bs))
        pbs = math.ceil(len(porder) / nb) if len(pairs) else 0
        tot = 0.0
        for bi in range(nb):
            items = [train_steps[j] for j in order[bi * bs:(bi + 1) * bs]]
            loss = torch.zeros((), device=dev)
            if items:
                out = model(batch_of(items, ctab, omni_ids, dev))
                lb, la, wsum = step_losses(out, items, dev)
                loss = loss + (w_bc * lb + w_awr * la) / wsum.clamp_min(1e-8)
            pit = [pairs[j] for j in porder[bi * pbs:(bi + 1) * pbs]] if pbs else []
            if pit and w_pref > 0:
                loss = loss + w_pref * pair_loss(model(batch_of(pit, ctab, omni_ids, dev)), pit, dev, beta)
            if not torch.isfinite(loss):
                raise FloatingPointError(f"ep{ep} 损失非有限")
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            opt.step()
            tot += float(loss)
        ev = evaluate(model, val_steps, val_pairs, ctab, omni_ids, dev) if (val_steps or val_pairs) else {"_all": {}}
        sc = val_score(ev) if (val_steps or val_pairs) else -tot
        hist.append({"epoch": ep, "train_loss": tot / nb, "val": ev})
        log_fn(f"ep{ep} train {tot / nb:.4f} val {sc:.4f} {json.dumps(ev.get('_all'), ensure_ascii=False)}")
        states[ep] = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        if sc > best[0] + 1e-6:
            best = (sc, copy.deepcopy(model.state_dict()), ep)
            bad = 0
        else:
            bad += 1
            if bad >= patience:
                break
    model.load_state_dict(best[1])
    model.eval()
    keep = {e: states[e] for e in (best[2], best[2] - 1, best[2] - 2) if e in states}
    return {"history": hist, "best_epoch": best[2], "best_val": best[0], "_states": keep}


def load_records(paths):
    for p in paths:
        with open(p) as f:
            for line in f:
                if line.strip():
                    yield json.loads(line)


def main(argv=None):
    ap = argparse.ArgumentParser(description="训练局外动作策略头（阶段 A）")
    ap.add_argument("--records", action="append", default=[], help="（测试 / 手造样例用）记录 jsonl，字段见文件头")
    ap.add_argument("--policy-dir", action="append", default=[], help="data/policy_dataset.py 的产物目录（可多次；主入口）")
    ap.add_argument("--pairs", default="win_vs_loss", choices=["win_vs_loss", "all", "none"], help="成对样本取哪些（缺省只用胜对负）")
    ap.add_argument("--max-runs", type=int, default=None, help="每个产物目录最多读多少条轨迹（冒烟用）")
    ap.add_argument("--catalog", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--oracle-ckpt", default=None, help="估值头检查点：初始化状态编码器（词表原有各表须一致）")
    ap.add_argument("--freeze-encoder", action="store_true")
    ap.add_argument("--cross-attn", action="store_true", help="候选动作对状态序列的一层交叉注意力（缺省关）")
    ap.add_argument("--include-greedy-bc", action="store_true", help="贪心胜局也进 BC（权 0.25，缺省关）")
    ap.add_argument("--bad-leave", default="mask", choices=["mask", "down", "keep"],
                    help="老师「≥200 金币且买得起遗物却离店」的步：mask = 不算模仿损失（缺省）、down = 乘 --bad-leave-weight、keep = 照学")
    ap.add_argument("--bad-leave-weight", type=float, default=0.25)
    ap.add_argument("--w-bc", type=float, default=1.0)
    ap.add_argument("--w-pref", type=float, default=0.25, help="成对偏好权重（缺省保守：分歧后整条轨迹都不同，胜负不能全归因于这一步）")
    ap.add_argument("--w-awr", type=float, default=1.0)
    ap.add_argument("--beta", type=float, default=1.0)
    ap.add_argument("--val-fold", type=int, default=0)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--epochs", type=int, default=20)
    ap.add_argument("--patience", type=int, default=4)
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--d-model", type=int, default=128)
    ap.add_argument("--n-layers", type=int, default=3)
    ap.add_argument("--device", default=None)
    ap.add_argument("--es-pair-weight", type=float, default=1.0,
                    help="早停分里成对正确率的权重（缺省 1.0 = v1.1 口径；第一轮建议 0.25）")
    ap.add_argument("--card-prior", default=None, help="动作特征里 card_val 的口径：经验先验文件（同束搜索 --card-prior）")
    ap.add_argument("--card-prior-weight", type=float, default=1.0)
    ap.add_argument("--rarity-fix", action="store_true")
    ap.add_argument("--card-bonus", default=None, help="同束搜索 --card-bonus")
    ap.add_argument("--card-bonus-weight", type=float, default=1.0)
    a = ap.parse_args(argv)
    ES_PAIR_WEIGHT[0] = a.es_pair_weight
    dev = torch.device(a.device or ("mps" if torch.backends.mps.is_available() else "cpu"))
    warnings.simplefilter("ignore")
    cat = Catalog.load(a.catalog)
    from ..search.scoring import Cat

    with open(a.catalog) as f:
        raw_cat = json.load(f)
    scat = Cat(raw_cat)                       # 状态的 V_0（node_scores）与估值头同口径：不带开关
    from ..search.scoring import apply_valuation_dict, valuation_dict
    card_value = valuation_dict(a.rarity_fix, a.card_prior, a.card_prior_weight, a.card_bonus, a.card_bonus_weight)
    acat = apply_valuation_dict(Cat(raw_cat), card_value)   # 候选动作的 card_val：老师实际用的口径（训练端与采样端同一条路径）
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "card_value.json"), "w") as f:
        json.dump(card_value, f, ensure_ascii=False)
    if a.oracle_ckpt:
        from ..data.vocab import Vocab

        base = Vocab.load(os.path.join(os.path.dirname(os.path.abspath(a.oracle_ckpt)), "macro_vocab.json"))
    else:
        base = build_macro_vocab(cat, sources=["beam"])
    vocab = build_policy_vocab(base, cat)
    table = CardTable()
    steps, pairs, skipped = [], [], 0
    seeds = set()
    for rec in load_records(a.records):
        seeds.add(rec.get("seed"))
        holdout.check_one(rec.get("seed"), "训练 train_macro_policy")
        s = encode_record(rec, cat, vocab, table, scat, acat)
        if s is None:
            skipped += 1
            continue
        (pairs if s["type"] == "pair" else steps).append(s)
    if a.policy_dir:
        from ..search.scoring import node_scores
        from .policy_data import load_policy_dir

        from ..models.policy_features import fields_to_action

        def enc(obs, fields, tel):
            st = encode_state(obs, cat, vocab, table, source="beam", v0=node_scores(obs, scat))
            st["x_tel"] = np.asarray(tel if tel is not None else np.zeros(8), np.float32)
            return st, [action_features(fields_to_action(f), obs, cat, vocab, table, acat) for f in fields]

        for d in a.policy_dir:
            s_, p_, st_ = load_policy_dir(d, enc, include_greedy=a.include_greedy_bc, pairs_mode=a.pairs, max_runs=a.max_runs, log=log,
                                          scat=acat)
            log(f"{d}: {st_}")
            steps += s_
            pairs += [] if a.pairs == "none" else p_
            seeds |= {s["seed"] for s in s_}
        holdout.check(seeds, "训练 train_macro_policy")
        holdout.check_dev(seeds, "训练 train_macro_policy")
    log(f"决策步 {len(steps)}，分歧对 {len(pairs)}，过滤 {skipped}，种子 {len(seeds)}")
    wst = assign_weights(steps, a.include_greedy_bc, a.bad_leave, a.bad_leave_weight)
    n_leave = sum(1 for s in steps if s.get("leave_idx") is not None and s["chosen"] == s["leave_idx"])
    n_bad = sum(1 for s in steps if s.get("bad_leave"))
    wst.update(shop_leave_steps=n_leave, bad_leave_steps=n_bad, bad_leave_frac=n_bad / n_leave if n_leave else None)
    log("权重", wst)
    ctab = table.arrays(cat, vocab)
    fold = lambda s: group_bucket(s["seed_key"].split(":")[0], s["seed"]) % a.folds
    tr_s = [s for s in steps if fold(s) != a.val_fold]
    va_s = [s for s in steps if fold(s) == a.val_fold]
    tr_p = [p for p in pairs if fold(p) != a.val_fold]
    va_p = [p for p in pairs if fold(p) == a.val_fold]
    assert not ({s["seed_key"] for s in tr_s + tr_p} & {s["seed_key"] for s in va_s + va_p}), "种子跨训练 / 验证"
    ocfg = MacroConfig.from_vocab(base, d_model=a.d_model, n_layers=a.n_layers, n_heads=4, d_ff=3 * a.d_model)
    if a.oracle_ckpt:
        ck = torch.load(a.oracle_ckpt, map_location="cpu", weights_only=False)
        ocfg = MacroConfig(**ck["cfg"])
    model = build_policy(ocfg, vocab, a.cross_attn)
    info = {}
    if a.oracle_ckpt:
        info["init"] = init_encoder_from_oracle(model, a.oracle_ckpt)
    if a.freeze_encoder:
        model.freeze_encoder(True)
    model = model.to(dev)
    omni_ids = omni_slot_ids(vocab, "boss")
    res = train(model, tr_s, tr_p, va_s, va_p, ctab, omni_ids, dev, a.epochs, a.batch_size, a.lr, patience=a.patience,
                w_bc=a.w_bc, w_pref=a.w_pref, w_awr=a.w_awr, beta=a.beta)
    os.makedirs(a.out, exist_ok=True)
    vocab.save(os.path.join(a.out, "policy_vocab.json"))
    extra = {"omni": "boss", "args": {k: v for k, v in vars(a).items() if k not in ("records", "catalog", "out", "policy_dir")}}
    save_policy(os.path.join(a.out, "policy.pt"), model.cpu(), dict(extra, epoch=res["best_epoch"]))
    # 最佳轮与其前两轮各留一个检查点并导出 NumPy（之后在开发集上实打选型）
    from ..models.policy_np import export

    states = res.pop("_states")
    res["checkpoints"] = []
    for e, sd in sorted(states.items()):
        model.load_state_dict(sd)
        ck = os.path.join(a.out, f"policy_ep{e}.pt")
        save_policy(ck, model.cpu(), dict(extra, epoch=e))
        export(ck, os.path.join(a.out, f"np_ep{e}"))
        res["checkpoints"].append({"epoch": e, "ckpt": f"policy_ep{e}.pt", "np": f"np_ep{e}", "best": e == res["best_epoch"]})
    rep = {"n_steps": len(steps), "n_pairs": len(pairs), "filtered": skipped, "weights": wst, "init": info, **res}
    with open(os.path.join(a.out, "train_report.json"), "w") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
