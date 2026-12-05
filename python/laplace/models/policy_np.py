"""局外动作策略头的纯 NumPy 推理（不 import torch）与导出。

导出（本机，需要 PyTorch）：
  python -m laplace.models.policy_np export --ckpt <训练输出>/policy.pt --out <前缀>
写 `<前缀>.npz`（全部权重，状态编码器的键带 `enc.` 前缀）与 `<前缀>.json`（format、kind=policy、ocfg、pcfg、policy 词表、全知模式、
来源固定 beam、策略输入版本 feat_ver（检查点 extra 里的；旧检查点没有 = 1，json 里也不写，导出与以前逐字相同））。

推理（全仓唯一入口，运行器 policies/neural.py 的 load_scorer 调它）：
  scorer = load_policy(<前缀>, catalog=静态目录 dict)
  probs = scorer(obs, screen, keys, fields, tel=None)   # keys / fields = policy_dataset.decision_view 的规范化动作；非决策步 None
"""
from __future__ import annotations

import json
import os
from collections import defaultdict

import numpy as np

from ..data.catalog import Catalog
from ..data.vocab import Vocab
from .macro_features import F_TEL, SIDE_GROUPS, CardTable, collate_states_np, encode_state, omni_slot_ids
from .macro_oracle_np import NpMacroOracle, _Cards, _rms, _silu, _softmax
from .peek_features import EV_SEGS, MAP_SEGS, REW_SEGS, SEL_SEGS
from .policy_features import collate_actions_np, encode_policy_step


def _seg_sum(E, segs):
    out, o = [], 0
    for _, n in segs:
        out.append(E[..., o:o + n, :].sum(-2))
        o += n
    return np.concatenate(out, axis=-1)

NEG = -1e9


class NpMacroPolicy:
    def __init__(self, path: str, catalog_data):
        stem = path[:-4] if path.endswith((".npz", ".json")) else path
        with open(stem + ".json") as f:
            self.meta = json.load(f)
        z = np.load(stem + ".npz")
        W = {k: z[k].astype(np.float32) for k in z.files}
        self.W = W
        self.pcfg = self.meta["pcfg"]
        self.vocab = Vocab.from_json(self.meta["vocab"])
        self.vocab.warn_oov = False
        self.cat = catalog_data if isinstance(catalog_data, Catalog) else Catalog(catalog_data)
        raw = catalog_data.data if isinstance(catalog_data, Catalog) else catalog_data
        from ..search.scoring import Cat

        self.scat = Cat(raw)
        # 候选动作的 card_val 口径：训练时记下的估值开关（先验、补丁内容嵌在 meta 里）；旧导出没有这一项 = 不带开关
        from ..search.scoring import apply_valuation_dict
        self.acat = apply_valuation_dict(Cat(raw), self.meta.get("card_value"))
        # 状态编码器：借 NpMacroOracle 的 trunk（同一份前向代码）
        enc = NpMacroOracle.__new__(NpMacroOracle)
        enc.W = {k[4:]: v for k, v in W.items() if k.startswith("enc.")}
        enc.cfg = self.meta["ocfg"]
        enc.meta = {"modes": ["full"]}
        self.enc = enc
        self.cards = _Cards(self.cat, self.vocab)
        self.omni_ids = omni_slot_ids(self.vocab, self.meta.get("omni", "boss"))
        self.source = self.meta.get("source", "beam")
        self.feat_ver = int(self.meta.get("feat_ver", 1))
        from .policy_features import FEAT_VER
        if self.feat_ver > FEAT_VER:
            raise ValueError(f"{stem}：策略输入 v{self.feat_ver} 比这份代码认识的 v{FEAT_VER} 新，换新代码再加载")

    def _lin(self, name, x):
        y = x @ self.W[name + ".weight"].T
        if name + ".bias" in self.W:
            y = y + self.W[name + ".bias"]
        return y

    def encode(self, obs, fields, tel=None, peek=None):
        """fields：decision_view 给的规范化动作字段；peek：外壳预看的紧凑记录（策略输入 v4；None = 没有）。
        与训练端同一个函数（policy_features.encode_policy_step）。"""
        return encode_policy_step(obs, fields, tel, self.cat, self.vocab, self.cards.table, self.scat, self.acat, ver=self.feat_ver,
                                  source=self.source, peek=peek)

    def batch(self, states, action_lists):
        ctab = self.cards.arrays()
        b = collate_states_np(states, ctab, omni_ids=self.omni_ids)
        b.update(collate_actions_np(action_lists, ctab))
        return b

    def forward(self, b) -> dict:
        W = self.W
        E = W["enc.entity_emb.weight"]
        g_extra = None
        if self.pcfg.get("elite_side"):
            xe = E[b["x_elite"]]
            g_extra = xe.reshape(xe.shape[0], -1) @ W["elite_proj.weight"].T
        for g, (key, _, tab) in SIDE_GROUPS.items():   # 策略输入 v3 各组旁路（与 MacroPolicyNet.elite_extra 同序相加）
            if not (self.pcfg.get("n_ancient") if g == "ancient" else self.pcfg.get(g + "_side")):
                continue
            x = b[key]
            if g == "ancient":
                v = W["ancient_emb.weight"][x[:, 0]] * (x[:, 0] > 0)[:, None].astype(np.float32)
            elif g == "evq":
                off = np.arange(x.shape[1]) * int(self.pcfg["n_a_event"])
                v = (W["evq_emb.weight"][x + off] * (x > 0)[..., None].astype(np.float32)).sum(1)
            else:
                xa = E[x] * (x > 0)[..., None].astype(np.float32)
                v = xa.reshape(xa.shape[0], -1) @ W[g + "_proj.weight"].T
            g_extra = v if g_extra is None else g_extra + v
        # 策略输入 v4 的状态组（与 MacroPolicyNet.v4_state 同序）
        f32 = np.float32
        if self.pcfg.get("anc_opt"):
            xa = b["x_ancopt"]
            who, ok, rel = xa[:, 0], xa[:, 1:4], xa[:, 4:7]
            v = (W["anc_who_emb.weight"][who] * (who > 0)[:, None].astype(f32)
                 + (W["anc_opt_emb.weight"][ok] * (ok > 0)[..., None].astype(f32)).sum(1)
                 + (E[rel] * (rel > 0)[..., None].astype(f32)).sum(1) @ W["anc_rel_proj.weight"].T)
            g_extra = v if g_extra is None else g_extra + v
        if self.pcfg.get("deck_side"):
            v = b["x_deck"] @ W["deck_proj.weight"].T
            g_extra = v if g_extra is None else g_extra + v
        h, valid, z = self.enc.trunk(b, g_extra)
        isc = b["a_iscard"][..., None].astype(np.float32)
        card = W["enc.card_type.weight"][b["a_ctype"]] + W["enc.rarity.weight"][b["a_crar"]] + self._lin("enc.c_proj", b["a_ccont"])
        kind = b["a_kind"]
        ext = None
        if self.pcfg.get("potion_swap"):        # 药水取舍的种类走扩展表（与 MacroPolicyNet.action_tokens 相同）
            ext = kind >= int(self.pcfg["n_a_kind"])
            kind = np.where(ext, 0, kind)
        x = (W["a_kind.weight"][kind] + E[b["a_ent"]] + W["a_meta.weight"][b["a_meta"]] + W["a_event.weight"][b["a_event"]]
             + isc * card + self._lin("a_proj", b["a_cont"]))
        if self.pcfg.get("ev_ent"):
            isx = b["a_xiscard"][..., None].astype(np.float32)
            xc = W["enc.card_type.weight"][b["a_xctype"]] + W["enc.rarity.weight"][b["a_xcrar"]] + self._lin("enc.c_proj", b["a_xccont"])
            x = x + (W["a_optkey.weight"][b["a_optkey"]] + (E[b["a_xent"]] + isx * xc) @ W["ev_proj.weight"].T
                     + b["a_cont2"] @ W["a_proj2.weight"].T)
        if self.pcfg.get("n_cand_ench"):     # 策略输入 v3：候选牌附魔 / 苦难嵌入
            me, ma = b["a_cmench"], b["a_cmaffl"]
            x = x + (W["a_ench_emb.weight"][me] * (me > 0)[..., None].astype(np.float32)
                     + W["a_affl_emb.weight"][ma] * (ma > 0)[..., None].astype(np.float32))
        v4 = None                            # 策略输入 v4 的候选组（与 MacroPolicyNet.v4_action 同序）

        def ents(xx, segs):
            return _seg_sum(E[xx] * (xx > 0)[..., None].astype(f32), segs)
        if self.pcfg.get("pk_map"):
            r, ev = b["a_pkroom"], b["a_pkevt"]
            v4 = (W["pk_room_emb.weight"][r] * (r > 0)[..., None].astype(f32) + W["pk_evt_emb.weight"][ev] * (ev > 0)[..., None].astype(f32)
                  + ents(b["a_pkent"], MAP_SEGS) @ W["pk_map_proj.weight"].T + b["a_pkcont"] @ W["pk_map_cont.weight"].T)
        if self.pcfg.get("pk_rew"):
            v = ents(b["a_rwent"], REW_SEGS) @ W["pk_rew_proj.weight"].T + b["a_rwcont"] @ W["pk_rew_cont.weight"].T
            v4 = v if v4 is None else v4 + v
        if self.pcfg.get("pk_ev"):
            v = ents(b["a_eoent"], EV_SEGS) @ W["pk_ev_proj.weight"].T + b["a_eocont"] @ W["pk_ev_cont.weight"].T
            v4 = v if v4 is None else v4 + v
        if self.pcfg.get("pk_sel"):
            t, en = b["a_slctok"], b["a_slench"]
            rc = (E[b["a_slcid"]] + W["enc.card_type.weight"][b["a_slctype"]] + W["enc.rarity.weight"][b["a_slcrar"]]
                  + self._lin("enc.c_proj", b["a_slccont"]))
            v = ((rc * (t > 0)[..., None].astype(f32)) @ W["pk_sel_card.weight"].T + W["pk_sel_ench.weight"][en] * (en > 0)[..., None].astype(f32)
                 + ents(b["a_slent"], SEL_SEGS) @ W["pk_sel_proj.weight"].T + b["a_slcont"] @ W["pk_sel_cont.weight"].T)
            v4 = v if v4 is None else v4 + v
        if v4 is not None:
            x = x + v4
        if ext is not None:                   # 药水取舍支路（与 MacroPolicyNet.potion_action 相同）
            ke = np.where(ext, b["a_kind"] - int(self.pcfg["n_a_kind"]) + 1, 0)
            v = W["a_kind_ext.weight"][ke] * ext[..., None].astype(f32)
            if "a_psent" in b:
                pe = b["a_psent"]
                xe = E[pe] * (pe > 0)[..., None].astype(f32)
                v = v + xe.reshape(xe.shape[:-2] + (-1,)) @ W["ps_proj.weight"].T + b["a_pscont"] @ W["ps_cont.weight"].T
            x = x + v
        ea = _rms(x, W["a_norm.weight"])
        if self.pcfg.get("cross_attn"):
            B, M, D = ea.shape
            H = self.pcfg["n_heads_x"]
            q = (ea @ W["xq.weight"].T).reshape(B, M, H, D // H).transpose(0, 2, 1, 3)
            k = (h @ W["xk.weight"].T).reshape(B, -1, H, D // H).transpose(0, 2, 1, 3)
            v = (h @ W["xv.weight"].T).reshape(B, -1, H, D // H).transpose(0, 2, 1, 3)
            neg = np.where(valid, 0.0, -np.inf)[:, None, None, :].astype(np.float32)
            att = _softmax(q @ k.transpose(0, 1, 3, 2) / np.sqrt(D // H) + neg)
            ea = ea + (att @ v).transpose(0, 2, 1, 3).reshape(B, M, D) @ W["xo.weight"].T
        zz = np.broadcast_to(z[:, None, :], ea.shape)
        logits = self._lin("head2", _silu(self._lin("head1", np.concatenate([ea, zz], axis=-1))))[..., 0]
        logits = np.where(b["a_valid"], logits, NEG)
        m = logits.max(-1, keepdims=True)
        logp = logits - m - np.log(np.exp(logits - m).sum(-1, keepdims=True))
        out = {"logits": logits, "logp": logp}
        if "v1.weight" in W and "v2.weight" in W:
            # PPO 价值头（macro_policy.MacroPolicy：value = v2(silu(v1(z)))）；旧导出没有这两组权重 = 不输出
            out["value"] = self._lin("v2", _silu(self._lin("v1", z)))[..., 0]
        return out

    def probs(self, obs, fields, tel=None, peek=None):
        """规范化动作的结构化字段（decision_view 给的）→ 概率列表（float64，和为 1）。"""
        st, acts = self.encode(obs, fields, tel, peek)
        lp = self.forward(self.batch([st], [acts]))["logp"][0, :len(fields)].astype(np.float64)
        p = np.exp(lp - lp.max())
        return p / p.sum()

    def probs_value(self, obs, fields, tel=None):
        """同 probs，另返回价值头输出（float；导出里没有价值头时为 None）。一次前向。"""
        st, acts = self.encode(obs, fields, tel)
        out = self.forward(self.batch([st], [acts]))
        lp = out["logp"][0, :len(fields)].astype(np.float64)
        p = np.exp(lp - lp.max())
        v = float(out["value"][0]) if "value" in out else None
        return p / p.sum(), v


class PolicyScorer:
    """采样端的打分函数（约定见 docs/plan/policy-head-data.md 第 8 节）：scorer(obs, screen, keys, fields, tel=None) → 概率或 None。
    tel：本局到当前步为止的 8 维战斗遥测（NeuralPolicy 在线累计后传入；口径 search/oracle_tel.py）。"""

    wants_tel = True

    def __init__(self, model: NpMacroPolicy):
        self.model = model
        self.wants_peek = model.feat_ver >= 4      # 策略输入 v4 才要外壳预看
        # 奖励界面的药水取舍：有这条支路且热启动过（potion_bc）才做；否则 NeuralPolicy 交给底座的稀有度规则
        self.potion_decisions = bool(model.meta.get("potion_swap") and model.meta.get("potion_bc"))
        self.calls = 0
        self.ms = 0.0

    def __call__(self, obs, screen, keys, fields, tel=None, peek=None):
        import time

        if screen == "rewards":
            from ..data.policy_dataset import is_potion_step
            if not (self.potion_decisions and is_potion_step(fields)) or len(keys) < 2:
                return None
        elif screen not in ("card_reward", "map", "rest_site", "shop", "fake_merchant", "event", "card_select") or len(keys) < 2:
            return None
        if screen == "card_select" and (obs.get("screen") or {}).get("inCombat"):
            return None
        t0 = time.time()
        p = self.model.probs(obs, fields, tel, peek)
        self.ms += (time.time() - t0) * 1000
        self.calls += 1
        return [float(x) for x in p]

    def probs_value(self, obs, screen, keys, fields, tel=None):
        """只读的附加入口（束搜索 --policy-actor / --policy-rank 用）：(概率列表或 None, 价值或 None)。
        界面过滤与 __call__ 相同；价值头缺失（旧导出）时价值为 None。"""
        if screen not in ("card_reward", "map", "rest_site", "shop", "fake_merchant", "event", "card_select") or len(keys) < 2:
            return None, None
        if screen == "card_select" and (obs.get("screen") or {}).get("inCombat"):
            return None, None
        import time

        t0 = time.time()
        p, v = self.model.probs_value(obs, fields, tel)
        self.ms += (time.time() - t0) * 1000
        self.calls += 1
        return [float(x) for x in p], v


    def value_single(self, obs, fields, tel=None):
        """只读的附加入口（漏杀诊断用）：规范化后只有 1 个动作的决策界面上的价值头输出（策略不接手这一步，probs_value 返回
        None；这里照样前向一次、只取价值）。价值头缺失时 None。不计入 calls。"""
        if not fields:
            return None
        import time

        t0 = time.time()
        _, v = self.model.probs_value(obs, fields, tel)
        self.ms += (time.time() - t0) * 1000
        return v


def load_policy(prefix: str, catalog=None) -> PolicyScorer:
    """全仓唯一的策略推理入口：导出前缀（.npz / .json 同名）+ 静态目录 dict → PolicyScorer。"""
    return PolicyScorer(NpMacroPolicy(prefix, catalog))


def export(ckpt: str, out: str, source: str = "beam") -> dict:
    import torch

    d = os.path.dirname(os.path.abspath(ckpt))
    ck = torch.load(ckpt, map_location="cpu", weights_only=False)
    with open(os.path.join(d, "policy_vocab.json")) as f:
        vocab = json.load(f)
    W = {k: v.detach().cpu().numpy() for k, v in ck["state"].items()}
    extra = ck.get("extra") or {}
    meta = {"format": 1, "kind": "policy", "ocfg": ck["ocfg"], "pcfg": ck["pcfg"], "vocab": vocab,
            "omni": extra.get("omni", "boss"), "source": source}
    if int(extra.get("feat_ver", 1)) >= 2:
        meta["feat_ver"] = int(extra["feat_ver"])
    for k in ("potion_swap", "potion_bc"):        # 药水取舍（没有这条支路的检查点不写，导出与以前逐字相同）
        if extra.get("potion_swap"):
            meta[k] = int(extra.get(k) or 0)
    cv = os.path.join(d, "card_value.json")
    if os.path.exists(cv):
        with open(cv) as f:
            meta["card_value"] = json.load(f)
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    np.savez(out + ".npz", **{k: np.asarray(v, np.float32) for k, v in W.items()})
    with open(out + ".json", "w") as f:
        json.dump(meta, f, ensure_ascii=False)
    return meta


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="策略头导出")
    sp = ap.add_subparsers(dest="cmd", required=True)
    e = sp.add_parser("export")
    e.add_argument("--ckpt", required=True)
    e.add_argument("--out", required=True)
    a = ap.parse_args()
    m = export(a.ckpt, a.out)
    print(json.dumps({k: v for k, v in m.items() if k not in ("vocab", "ocfg")}, ensure_ascii=False))
