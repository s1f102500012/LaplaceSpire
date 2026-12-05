"""PPO 学习端提速（ppo_pilot 的编码与更新阶段用）。

- `encode_games_mp`：训练局文件分块交给多个进程编码（spawn），按块顺序合并；牌键表按「块内首次出现顺序」依次并入全局表，
  行号与单进程逐局编码逐位相同（items / games / CardTable 全都一样）。
- `StepStore`：整轮的策略步一次性展平 / 补齐成定宽数组（状态按全轮最大长度补齐、候选动作展平成一维 + 偏移），
  `batch(ix)` 只做花式索引和裁剪，给出的张量与 `train_macro_policy.batch_of([items[i] for i in ix], ...)` 逐位相同
  （补齐长度仍按小批内最大值，所以前向数值也逐位相同）。省掉的是每个小批里逐条 Python 循环补齐。
- 数据并行（`--update-procs W`，缺省 1 = 关）：每个小批按 token 长度排序后切成 W 份，主进程算第 0 份、W−1 个子进程各算一份，
  梯度在共享内存里按进程号顺序相加后由主进程裁剪、走优化器；参数放共享内存，子进程直接看到更新后的值。
  小批组成、优势归一化（整批）、损失定义都不变，数学上是同一个梯度；但浮点求和顺序、每份的补齐长度、dropout 掩码
  （各进程各自的随机数流）都变了，所以数值不再与单进程逐位相同。评测前向（forward_all）在这一模式下也分给各进程，
  每块的边界与单进程相同。
"""
from __future__ import annotations

import gzip
import json
import os

import numpy as np

from ..models.macro_features import COMBAT_FEAT_OFFSET, F_LIN, F_POT, F_RELIC, F_TEL, G_CAT_FINAL_BOSS, N_ELITE_SIDE, N_POT, \
    SIDE_GROUPS
from ..models.peek_features import F_DECK, N_ANCOPT
from ..models.policy_features import F_ACONT, F_ACONT2, F_PS, X_KEYS, X_KEYS3, X_KEYS4_INT, X_KEYS4_VEC

A_INT = ("a_kind", "a_ent", "a_meta", "a_event", "a_ctok")


def auto_procs(n: int) -> int:
    """n ≤ 0 = 自动：min(16, CPU 数)。"""
    return n if n > 0 else max(1, min(16, os.cpu_count() or 1))


# ---------------------------------------------------------------- 多进程编码

_ENC = {}


def teacher_masks(items) -> np.ndarray:
    """每步老师选择的等价类位掩码（policy_dataset.potion_teacher_mask）；不是药水取舍的步为 0。
    只带 teacher 下标、不带 teacher_mask 的步按单元素类处理。"""
    out = np.zeros(len(items), np.int64)
    for k, it in enumerate(items):
        m = it.get("teacher_mask")
        if m is None:
            t = it.get("teacher", -1)
            m = 0 if t is None or t < 0 else 1 << int(t)
        out[k] = m
    return out


def mask_bool(masks, M: int) -> np.ndarray:
    """位掩码 (B,) → 布尔 (B, M)。"""
    return ((np.asarray(masks, np.int64)[:, None] >> np.arange(M, dtype=np.int64)) & 1) == 1


def _enc_init(vocab, raw_cat, card_value, feat_ver):
    from ..data.catalog import Catalog
    from ..search.scoring import Cat, apply_valuation_dict

    _ENC.update(vocab=vocab, cat=Catalog(raw_cat), scat=Cat(raw_cat), acat=apply_valuation_dict(Cat(raw_cat), card_value),
                feat_ver=feat_ver)


def encode_chunk(gi0, paths, vocab, cat, scat, acat, feat_ver, table):
    """paths[k] 的局号 = gi0 + k。返回 (items, games)；games 的 lo / hi 是本块内的下标。与 ppo_pilot.encode_games 的循环体相同。"""
    from ..data.policy_dataset import potion_teacher, potion_teacher_mask
    from ..models.policy_features import encode_policy_step
    from .ppo import step_rewards

    items, games = [], []
    for k, p in enumerate(paths):
        with gzip.open(p, "rt") as f:
            g = json.load(f)
        rec = g.pop("steps_rec")
        if not rec:
            continue
        r = step_rewards([tuple(s["prog"]) for s in rec], (g["max_floor"], g["max_act"], g["won"]))
        start = len(items)
        for s, rt in zip(rec, r):
            st, acts = encode_policy_step(s["obs"], s["fields"], s["tel"], cat, vocab, table, scat, acat, ver=feat_ver,
                                          peek=s.get("peek"))
            it = {"state": st, "actions": acts, "chosen": int(s["chosen"]), "logp_old": float(s["logp"]), "r": float(rt),
                  "game": gi0 + k, "screen": s.get("screen")}
            if s.get("screen") == "rewards":
                t = potion_teacher(s["fields"])       # 药水取舍步：稀有度规则的选择与它的等价类（老师 KL、同意率用）
                it["teacher"] = -1 if t is None else int(t)
                it["teacher_mask"] = potion_teacher_mask(s["fields"])
            items.append(it)
        games.append({"seed": g["seed"], "lo": start, "hi": len(items), "ret": float(r.sum())})
    return items, games


def _enc_job(job):
    import warnings

    from ..models.macro_features import CardTable

    gi0, paths = job
    table = CardTable()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        items, games = encode_chunk(gi0, paths, _ENC["vocab"], _ENC["cat"], _ENC["scat"], _ENC["acat"], _ENC["feat_ver"], table)
    return items, games, table.keys


def merge_chunks(results):
    """按块顺序合并 [(items, games, 块内牌键表 keys)]：块内行号 → 全局行号（全局表按块顺序、块内首次出现顺序依次登记，
    与单进程顺序编码时的登记顺序相同）。"""
    from ..models.macro_features import CardTable

    table = CardTable()
    items, games = [], []
    for its, gs, keys in results:
        remap = np.array([0] + [table.intern(k) for k in keys[1:]], dtype=np.int64)
        ident = bool(np.array_equal(remap, np.arange(len(remap))))
        for it in its:
            if not ident:
                st = it["state"]
                st["c_tok"] = remap[st["c_tok"]].astype(st["c_tok"].dtype) if len(st["c_tok"]) else st["c_tok"]
                for a in it["actions"]:
                    a["a_ctok"] = int(remap[a["a_ctok"]])
                    if "a_xctok" in a:
                        a["a_xctok"] = int(remap[a["a_xctok"]])
                    if "a_slctok" in a:                # v4 选牌预看的结果牌，也是牌键表行号
                        a["a_slctok"] = int(remap[a["a_slctok"]])
        off = len(items)
        items.extend(its)
        games.extend(dict(g, lo=g["lo"] + off, hi=g["hi"] + off) for g in gs)
    return items, games, table


def encode_games_mp(paths, vocab, raw_cat, card_value, feat_ver, procs):
    """多进程版 encode_games（结果逐位相同）。块数 = 4 × 进程数（局长短不一，块多一点负载更匀）。"""
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor

    n_chunks = min(len(paths), 4 * procs)
    bounds = np.linspace(0, len(paths), n_chunks + 1).astype(int)
    jobs = [(int(bounds[i]), list(paths[bounds[i]:bounds[i + 1]])) for i in range(n_chunks) if bounds[i + 1] > bounds[i]]
    with ProcessPoolExecutor(max_workers=procs, mp_context=mp.get_context("spawn"), initializer=_enc_init,
                             initargs=(vocab, raw_cat, card_value, feat_ver)) as ex:
        results = list(ex.map(_enc_job, jobs))
    return merge_chunks(results)


# ---------------------------------------------------------------- 整轮预补齐

class StepStore:
    """整轮策略步的定宽数组。只支持 PPO 用到的批处理口径：use_combat=False、omni_dropout=0（与 batch_of 相同）。"""

    def __init__(self, arrays: dict, ctab: dict, no_omni: bool):
        self.a = arrays
        self.ctab = ctab
        self.no_omni = no_omni
        self.n = len(arrays["c_len"])

    @classmethod
    def build(cls, items, ctab, omni_ids):
        N = len(items)
        no_omni = omni_ids is not None and len(omni_ids) == 0
        sts = [it["state"] for it in items]
        c_len = np.array([len(e["c_tok"]) for e in sts], np.int64)
        r_len = np.array([len(e["r_id"]) for e in sts], np.int64)
        o_len = np.array([len(e["o_id"]) for e in sts], np.int64)
        Dm, Rm = max(1, int(c_len.max(initial=0))), max(1, int(r_len.max(initial=0)))
        Om = max(1, int(o_len.max(initial=0))) + 7               # 小批里 O 还要补到 token 总数为 8 的倍数，最多再补 7
        g_cat = np.stack([e["g_cat"] for e in sts]).astype(np.int64)
        if no_omni:
            g_cat[:, G_CAT_FINAL_BOSS] = 0
        g_cont = np.stack([e["g_cont"] for e in sts]).copy()
        g_cont[:, COMBAT_FEAT_OFFSET:] = 0.0
        A = {"g_cat": g_cat, "g_cont": g_cont, "c_len": c_len, "r_len": r_len, "o_len": o_len,
             "c_tok": np.zeros((N, Dm), np.int64), "r_id": np.zeros((N, Rm), np.int64), "r_rar": np.zeros((N, Rm), np.int64),
             "r_cont": np.zeros((N, Rm, F_RELIC), np.float32), "o_id": np.zeros((N, Om), np.int64), "o_slot": np.zeros((N, Om), np.int64),
             "o_dom": np.zeros((N, Om), np.int64), "o_valid": np.zeros((N, Om), bool)}
        keep_set = None if omni_ids is None else list(omni_ids)
        for i, e in enumerate(sts):
            n = c_len[i]
            A["c_tok"][i, :n] = e["c_tok"]
            n = r_len[i]
            A["r_id"][i, :n], A["r_rar"][i, :n], A["r_cont"][i, :n] = e["r_id"], e["r_rar"], e["r_cont"]
            if not no_omni:
                n = o_len[i]
                A["o_id"][i, :n], A["o_slot"][i, :n], A["o_dom"][i, :n] = e["o_id"], e["o_slot"], e["o_dom"]
                A["o_valid"][i, :n] = np.ones(n, bool) if keep_set is None else np.isin(e["o_slot"], keep_set)
        A["x_lin"] = np.stack([e["x_lin"] if "x_lin" in e else np.zeros(F_LIN, np.float32) for e in sts]) if N else \
            np.zeros((0, F_LIN), np.float32)
        A["x_tel"] = np.stack([e["x_tel"] if "x_tel" in e else np.zeros(F_TEL, np.float32) for e in sts]) if N else \
            np.zeros((0, F_TEL), np.float32)
        A["x_elite"] = np.zeros((N, N_ELITE_SIDE), np.int64)
        sides = {key: np.zeros((N, n), np.int64) for key, n, _ in SIDE_GROUPS.values()}
        if not no_omni:
            for i, e in enumerate(sts):
                if "x_elite" in e:
                    A["x_elite"][i] = e["x_elite"]
                for key in sides:
                    if key in e:
                        sides[key][i] = e[key]
        A.update(sides)
        # v4 状态输入（与 collate_states_np 相同：两个键总在；x_ancopt 是全知，消融时 0；x_deck 不是全知，照填；旧状态没有 = 0）
        A["x_ancopt"] = np.zeros((N, 1 + 2 * N_ANCOPT), np.int64)
        A["x_deck"] = np.zeros((N, F_DECK), np.float32)
        for i, e in enumerate(sts):
            if "x_ancopt" in e and not no_omni:
                A["x_ancopt"][i] = e["x_ancopt"]
            if "x_deck" in e:
                A["x_deck"][i] = e["x_deck"]
        p_id = np.stack([e["p_id"] for e in sts]) if N else np.zeros((0, N_POT), np.int32)
        A["p_id"] = p_id.astype(np.int64)
        A["p_rar"] = (np.stack([e["p_rar"] for e in sts]) if N else np.zeros((0, N_POT), np.int32)).astype(np.int64)
        A["p_cont"] = np.stack([e["p_cont"] for e in sts]) if N else np.zeros((0, N_POT, F_POT), np.float32)
        A["p_valid"] = p_id != 0
        # 候选动作：展平
        cnt = np.array([len(it["actions"]) for it in items], np.int64)
        off = np.zeros(N + 1, np.int64)
        np.cumsum(cnt, out=off[1:])
        T = int(off[-1])
        acts = [a for it in items for a in it["actions"]]
        for k in A_INT:
            A[k] = np.array([a[k] for a in acts], np.int64).reshape(T)
        A["a_cont"] = np.zeros((T, F_ACONT), np.float32)
        for j, a in enumerate(acts):
            A["a_cont"][j] = a["a_cont"]
        has2 = np.array([any("a_cont2" in a for a in it["actions"]) for it in items], bool)
        A["has_v2"] = has2
        if has2.any():
            for k in X_KEYS:
                A[k] = np.array([a.get(k, 0) for a in acts], np.int64).reshape(T)
            A["a_cont2"] = np.zeros((T, F_ACONT2), np.float32)
            for j, a in enumerate(acts):
                if "a_cont2" in a:
                    A["a_cont2"][j] = a["a_cont2"]
        has3 = np.array([any("a_cmench" in a for a in it["actions"]) for it in items], bool)   # v3 候选牌附魔 / 苦难
        A["has_v3"] = has3
        if has3.any():
            for k in X_KEYS3:
                A[k] = np.array([a.get(k, 0) for a in acts], np.int64).reshape(T)
        has4 = np.array([any("a_pkent" in a for a in it["actions"]) for it in items], bool)   # v4 外壳预看
        A["has_v4"] = has4
        if has4.any():
            from ..models import peek_features as pf
            for k in X_KEYS4_INT:
                A[k] = np.zeros(T, np.int64)
            for k, (dim, dt) in X_KEYS4_VEC.items():
                A[k] = np.zeros((T, getattr(pf, dim)), dt)
            for j, a in enumerate(acts):
                if "a_pkent" not in a:                         # 与 collate_actions_np 相同：不带的候选全 0
                    continue
                for k in X_KEYS4_INT:
                    A[k][j] = a[k]
                for k in X_KEYS4_VEC:
                    A[k][j] = a[k]
        hasp = np.array([any("a_psent" in a for a in it["actions"]) for it in items], bool)   # 药水取舍
        A["has_ps"] = hasp
        if hasp.any():
            A["a_psent"] = np.zeros((T, 2), np.int64)
            A["a_pscont"] = np.zeros((T, F_PS), np.float32)
            for j, a in enumerate(acts):
                if "a_psent" in a:
                    A["a_psent"][j] = a["a_psent"]
                    A["a_pscont"][j] = a["a_pscont"]
        A["a_cnt"], A["a_off"] = cnt, off
        A["chosen"] = np.array([it["chosen"] for it in items], np.int64)
        A["teacher"] = np.array([it.get("teacher", -1) for it in items], np.int64)
        A["teacher_mask"] = teacher_masks(items)
        A["tok_len"] = 1 + N_POT + c_len + r_len + o_len               # 分片排序用
        return cls(A, ctab, no_omni)

    # ---- 共享内存（数据并行的子进程用）
    def to_shared(self):
        import torch

        return {"a": {k: torch.from_numpy(np.ascontiguousarray(v)).share_memory_() for k, v in self.a.items()},
                "ctab": {k: torch.from_numpy(np.ascontiguousarray(v)).share_memory_() for k, v in self.ctab.items()},
                "no_omni": self.no_omni}

    @classmethod
    def from_shared(cls, d):
        return cls({k: v.numpy() for k, v in d["a"].items()}, {k: v.numpy() for k, v in d["ctab"].items()}, d["no_omni"])

    def batch_np(self, ix) -> dict:
        A, ctab = self.a, self.ctab
        ix = np.asarray(ix, np.int64)
        B = len(ix)
        cl, rl, ol = A["c_len"][ix], A["r_len"][ix], A["o_len"][ix]
        D = max(1, int(cl.max(initial=0)))
        R = max(1, int(rl.max(initial=0)))
        O = 1 if self.no_omni else max(1, int(ol.max(initial=0)))
        O += (-(1 + N_POT + D + R + O)) % 8
        c_tok = A["c_tok"][ix, :D]
        out = {k: A[k][ix] for k in ("g_cat", "g_cont", "x_lin", "x_tel", "x_elite", "x_ancopt", "x_deck", "p_id", "p_rar", "p_cont",
                                     "p_valid")}
        for key, _, _ in SIDE_GROUPS.values():
            out[key] = A[key][ix]
        out.update({"c_id": ctab["id"][c_tok], "c_type": ctab["type"][c_tok], "c_rar": ctab["rar"][c_tok],
                    "c_ench": ctab["ench"][c_tok], "c_affl": ctab["affl"][c_tok], "c_cont": ctab["cont"][c_tok],
                    "c_valid": np.arange(D)[None, :] < cl[:, None],
                    "r_id": A["r_id"][ix, :R], "r_rar": A["r_rar"][ix, :R], "r_cont": A["r_cont"][ix, :R],
                    "r_valid": np.arange(R)[None, :] < rl[:, None],
                    "o_id": A["o_id"][ix, :O], "o_slot": A["o_slot"][ix, :O], "o_dom": A["o_dom"][ix, :O], "o_valid": A["o_valid"][ix, :O]})
        # 候选动作：散射回 (B, M)
        cnt = A["a_cnt"][ix]
        M = max(1, int(cnt.max(initial=0)))
        rows = np.repeat(np.arange(B), cnt)
        starts = np.repeat(A["a_off"][ix] - np.concatenate([[0], np.cumsum(cnt)[:-1]]), cnt) if B else np.zeros(0, np.int64)
        src = np.arange(int(cnt.sum())) + starts
        cols = src - np.repeat(A["a_off"][ix], cnt)
        for k in A_INT:
            x = np.zeros((B, M), np.int64)
            x[rows, cols] = A[k][src]
            out[k] = x
        x = np.zeros((B, M, F_ACONT), np.float32)
        x[rows, cols] = A["a_cont"][src]
        out["a_cont"] = x
        v = np.zeros((B, M), bool)
        v[rows, cols] = True
        out["a_valid"] = v
        t = out["a_ctok"]
        out["a_ctype"], out["a_crar"], out["a_ccont"], out["a_iscard"] = ctab["type"][t], ctab["rar"][t], ctab["cont"][t], t > 0
        if A["has_v2"][ix].any():
            for k in X_KEYS:
                x = np.zeros((B, M), np.int64)
                x[rows, cols] = A[k][src]
                out[k] = x
            x = np.zeros((B, M, F_ACONT2), np.float32)
            x[rows, cols] = A["a_cont2"][src]
            out["a_cont2"] = x
            t = out["a_xctok"]
            out["a_xctype"], out["a_xcrar"], out["a_xccont"], out["a_xiscard"] = ctab["type"][t], ctab["rar"][t], ctab["cont"][t], t > 0
        if A["has_v3"][ix].any():
            for k in X_KEYS3:
                x = np.zeros((B, M), np.int64)
                x[rows, cols] = A[k][src]
                out[k] = x
        if A["has_v4"][ix].any():
            for k in X_KEYS4_INT:
                x = np.zeros((B, M), np.int64)
                x[rows, cols] = A[k][src]
                out[k] = x
            for k in X_KEYS4_VEC:
                v = A[k]
                x = np.zeros((B, M) + v.shape[1:], v.dtype)
                x[rows, cols] = v[src]
                out[k] = x
            t = out["a_slctok"]
            out["a_slcid"], out["a_slctype"], out["a_slcrar"], out["a_slccont"] = ctab["id"][t], ctab["type"][t], ctab["rar"][t], ctab["cont"][t]
        if "has_ps" in A and A["has_ps"][ix].any():
            for k in ("a_psent", "a_pscont"):
                v = A[k]
                x = np.zeros((B, M) + v.shape[1:], v.dtype)
                x[rows, cols] = v[src]
                out[k] = x
        return out

    def batch(self, ix) -> dict:
        import torch

        return {k: torch.from_numpy(np.ascontiguousarray(v)) for k, v in self.batch_np(ix).items()}


# ---------------------------------------------------------------- 前向与小批损失

def eval_chunk(model, store, s0, bs):
    """forward_all 的一块：返回 (所选动作对数概率, 价值)，与 ppo_pilot.forward_all 的同一块逐位相同。"""
    import torch

    ix = np.arange(s0, min(s0 + bs, store.n))
    o = model(store.batch(ix))
    idx = torch.from_numpy(store.a["chosen"][ix])
    return o["logp"].gather(1, idx[:, None]).squeeze(1).numpy(), o["value"].numpy()


def shard_loss(model, store, ix, ad, lp_old, ret, B, clip, vf_coef, ent_coef):
    """一份数据的损失（各项按「和 / 整个小批大小 B」写，各份相加 = 整个小批的损失）。返回 (loss, 各统计量的和 dict)。"""
    import torch

    from .ppo import ppo_loss_sums

    b = store.batch(ix)
    o = model(b)
    S = ppo_loss_sums(o["logp"], b["a_valid"], torch.from_numpy(store.a["chosen"][ix]), torch.as_tensor(lp_old, dtype=torch.float32),
                      ad, torch.as_tensor(ret, dtype=torch.float32), o["value"], clip)
    loss = (S["policy"] + vf_coef * S["value"] - ent_coef * S["entropy"]) / B
    return loss, {k: float(v.detach()) for k, v in S.items()}


# ---------------------------------------------------------------- 数据并行

def _dp_worker(rank, conn, model, shared, gbuf, threads, seed):
    import torch

    torch.set_num_threads(threads)
    torch.manual_seed(seed)
    store = StepStore.from_shared(shared)
    params = [p for p in model.parameters() if p.requires_grad]
    conn.send("ready")
    while True:
        msg = conn.recv()
        if msg is None:
            break
        kind = msg[0]
        if kind == "eval":
            _, starts, bs = msg
            model.eval()
            with torch.no_grad():
                conn.send([(s0, *eval_chunk(model, store, s0, bs)) for s0 in starts])
        elif kind == "train":
            _, ix, ad, lp_old, ret, B, clip, vf, ent = msg
            model.train()
            for p in params:
                p.grad = None
            loss, S = shard_loss(model, store, ix, torch.as_tensor(ad, dtype=torch.float32), lp_old, ret, B, clip, vf, ent)
            loss.backward()
            o, none = 0, []
            for j, p in enumerate(params):
                n = p.numel()
                if p.grad is None:
                    gbuf[rank, o:o + n].zero_()
                    none.append(j)
                else:
                    gbuf[rank, o:o + n].copy_(p.grad.reshape(-1))
                o += n
            conn.send((S, none))


class DataParallel:
    """W 个进程（主进程 + W−1 个子进程）。子进程只在 ppo_update 期间存在。"""

    def __init__(self, model, store, W, threads_total, seed):
        import torch
        import torch.multiprocessing as tmp

        self.model, self.store, self.W = model, store, W
        self.th = max(1, threads_total // W)
        torch.set_num_threads(self.th)
        model.share_memory()
        self.params = [p for p in model.parameters() if p.requires_grad]
        P = sum(p.numel() for p in self.params)
        self.gbuf = torch.zeros(W, P).share_memory_()
        shared = store.to_shared()
        ctx = tmp.get_context("spawn")
        self.conns, self.procs = [], []
        for r in range(1, W):
            a, b = ctx.Pipe()
            pr = ctx.Process(target=_dp_worker, args=(r, b, model, shared, self.gbuf, self.th, seed * 1000 + r), daemon=True)
            pr.start()
            self.conns.append(a)
            self.procs.append(pr)
        for c in self.conns:
            assert c.recv() == "ready"

    def close(self, threads_total):
        import torch

        for c in self.conns:
            c.send(None)
        for p in self.procs:
            p.join(timeout=30)
            if p.is_alive():
                p.terminate()
        torch.set_num_threads(threads_total)

    def forward_all(self, bs=256):
        import torch

        starts = list(range(0, self.store.n, bs))
        mine = starts[0::self.W]
        for r, c in enumerate(self.conns, start=1):
            c.send(("eval", starts[r::self.W], bs))
        self.model.eval()
        res = {}
        with torch.no_grad():
            for s0 in mine:
                res[s0] = eval_chunk(self.model, self.store, s0, bs)
        for c in self.conns:
            for s0, lp, v in c.recv():
                res[s0] = (lp, v)
        if not starts:
            return np.zeros(0), np.zeros(0, np.float32)
        return np.concatenate([res[s][0] for s in starts]), np.concatenate([res[s][1] for s in starts])

    def step_grads(self, ix, ad, lp_old, ret, clip, vf, ent):
        """整个小批 ix 的梯度写进各参数 .grad（未参与计算的参数保持 None），返回各统计量的和。ad：整批归一化后的优势（torch）。"""
        import torch

        B = len(ix)
        order = np.argsort(self.store.a["tok_len"][ix], kind="stable")
        parts = np.array_split(order, self.W)                   # B < W 时后面几份为空，不发
        sent = []
        for r, c in enumerate(self.conns, start=1):
            q = parts[r]
            if len(q):
                c.send(("train", ix[q], ad[q].numpy(), lp_old[q], ret[q], B, clip, vf, ent))
                sent.append(r)
        self.model.train()
        q = parts[0]
        loss, S = shard_loss(self.model, self.store, ix[q], ad[q], lp_old[q], ret[q], B, clip, vf, ent)
        loss.backward()
        tot = dict(S)
        used = [p.grad is not None for p in self.params]       # 参数参与了哪一份的计算（单进程时 = 有没有梯度）
        for r in sent:
            S_r, none = self.conns[r - 1].recv()
            for k, v in S_r.items():
                tot[k] += v
            nset = set(none)
            used = [u or (j not in nset) for j, u in enumerate(used)]
        if sent:
            g = self.gbuf[sent].sum(0)                          # 按进程号顺序相加
            o = 0
            for p, u in zip(self.params, used):
                n = p.numel()
                if u:
                    gp = g[o:o + n].view_as(p)
                    if p.grad is None:
                        p.grad = gp.clone()
                    else:
                        p.grad.add_(gp)
                o += n
        return tot
