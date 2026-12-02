"""局外动作策略头的纯 NumPy 推理（不 import torch）与导出。

导出（本机，需要 PyTorch）：
  python -m laplace.models.macro_policy_np export --ckpt <训练输出>/policy.pt --out <前缀>
写 `<前缀>.npz`（全部权重，状态编码器的键带 `enc.` 前缀）与 `<前缀>.json`（format、kind=policy、ocfg、pcfg、policy 词表、全知模式、
来源固定 beam）。

推理：
  pol = NpMacroPolicy(<前缀>, catalog_data)
  probs = pol.action_probs(obs, legal_actions, tel=None)   # 非六类决策界面或单选步返回 None；否则与 legal_actions 等长的概率列表
"""
from __future__ import annotations

import json
import os
from collections import defaultdict

import numpy as np

from ..data.catalog import Catalog
from ..data.vocab import Vocab
from .macro_features import F_TEL, CardTable, collate_states_np, encode_state, omni_slot_ids
from .macro_oracle_np import NpMacroOracle, _Cards, _rms, _silu, _softmax
from .policy_features import action_features, collate_actions_np, is_policy_step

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
        # 状态编码器：借 NpMacroOracle 的 trunk（同一份前向代码）
        enc = NpMacroOracle.__new__(NpMacroOracle)
        enc.W = {k[4:]: v for k, v in W.items() if k.startswith("enc.")}
        enc.cfg = self.meta["ocfg"]
        enc.meta = {"modes": ["full"]}
        self.enc = enc
        self.cards = _Cards(self.cat, self.vocab)
        self.omni_ids = omni_slot_ids(self.vocab, self.meta.get("omni", "boss"))
        self.source = self.meta.get("source", "beam")

    def _lin(self, name, x):
        y = x @ self.W[name + ".weight"].T
        if name + ".bias" in self.W:
            y = y + self.W[name + ".bias"]
        return y

    def encode(self, obs, legal, tel=None):
        from ..search.scoring import node_scores

        st = encode_state(obs, self.cat, self.vocab, self.cards.table, source=self.source, v0=node_scores(obs, self.scat))
        st["x_tel"] = np.asarray(tel if tel is not None else np.zeros(F_TEL), np.float32)
        acts = [action_features(a, obs, self.cat, self.vocab, self.cards.table, self.scat) for a in legal]
        return st, acts

    def batch(self, states, action_lists):
        ctab = self.cards.arrays()
        b = collate_states_np(states, ctab, omni_ids=self.omni_ids)
        b.update(collate_actions_np(action_lists, ctab))
        return b

    def forward(self, b) -> dict:
        W = self.W
        h, valid, z = self.enc.trunk(b)
        E = W["enc.entity_emb.weight"]
        isc = b["a_iscard"][..., None].astype(np.float32)
        card = W["enc.card_type.weight"][b["a_ctype"]] + W["enc.rarity.weight"][b["a_crar"]] + self._lin("enc.c_proj", b["a_ccont"])
        x = (W["a_kind.weight"][b["a_kind"]] + E[b["a_ent"]] + W["a_meta.weight"][b["a_meta"]] + W["a_event.weight"][b["a_event"]]
             + isc * card + self._lin("a_proj", b["a_cont"]))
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
        return {"logits": logits, "logp": logp}

    def canonical_probs(self, obs, legal, tel=None):
        """原始合法动作 → 抽取模块的规范化动作（同义动作合并）→ (规范化键列表, 概率列表)。非决策步返回 None。"""
        from ..data.policy_dataset import canon_legal

        if not is_policy_step(obs, legal):
            return None
        ck, _, raw2i = canon_legal(legal, obs.get("screen") or {})
        if len(ck) < 2:
            return None
        first = {}
        for a in legal:
            first.setdefault(raw2i[a.get("key")], a)
        st, acts = self.encode(obs, [first[i] for i in range(len(ck))], tel)
        lp = self.forward(self.batch([st], [acts]))["logp"][0, :len(ck)]
        return ck, [float(x) for x in np.exp(lp.astype(np.float64))]

    def action_probs(self, obs, legal, tel=None):
        """给观测与原始合法动作列表：非六类决策界面或（规范化后）单选步返回 None；否则返回与 legal 等长的概率列表
        （同义动作平分它们共同的规范化动作的概率）。"""
        from ..data.policy_dataset import canon_legal

        res = self.canonical_probs(obs, legal, tel)
        if res is None:
            return None
        ck, probs = res
        _, _, raw2i = canon_legal(legal, obs.get("screen") or {})
        cnt = defaultdict(int)
        for a in legal:
            cnt[raw2i[a.get("key")]] += 1
        return [probs[raw2i[a.get("key")]] / cnt[raw2i[a.get("key")]] for a in legal]


def export(ckpt: str, out: str, source: str = "beam") -> dict:
    import torch

    d = os.path.dirname(os.path.abspath(ckpt))
    ck = torch.load(ckpt, map_location="cpu", weights_only=False)
    with open(os.path.join(d, "policy_vocab.json")) as f:
        vocab = json.load(f)
    W = {k: v.detach().cpu().numpy() for k, v in ck["state"].items()}
    meta = {"format": 1, "kind": "policy", "ocfg": ck["ocfg"], "pcfg": ck["pcfg"], "vocab": vocab,
            "omni": (ck.get("extra") or {}).get("omni", "boss"), "source": source}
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
