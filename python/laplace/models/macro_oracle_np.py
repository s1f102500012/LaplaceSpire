"""局外估值头的纯 NumPy 推理（云机 ARM 纯 CPU、没装 PyTorch 也能跑）。本文件不 import torch。

导出格式（`export_macro_oracle.py` 写出）：
- `<名字>.npz`：权重。线性项总有（`lin.weight` / `lin.bias` / `lin_tel.weight` / `lin_char.weight` / `lin_src.weight`，
  形状同 PyTorch 的 `MacroOracleNet`）；B 档另有 Transformer 全部权重。
- `<名字>.json`：`format`、`modes`（["lin"] 或 ["lin","full"]）、`cfg`（MacroConfig）、`vocab`（Vocab.to_json）、
  `omni`（boss / full / none）、`use_source`、`use_tel`、`source`（推理时固定的来源，缺省 beam）、`t_win`（B 档温度）、
  `t_lin`（A 档温度，缺省 1）、`lin_names` / `tel_names`（线性项输入的名字，便于核对）、`notes`。

两档：A 档 `lin` 只算 v_win 线性项（含遥测）；B 档 `full` = 线性项 + Transformer 残差（与 PyTorch 前向逐项相同）。
"""
from __future__ import annotations

import json
import os

import numpy as np

from ..data.catalog import Catalog
from ..data.vocab import Vocab
from .macro_features import F_TEL, G_CAT_SOURCE, N_POT, CardTable, collate_states_np, encode_state, omni_slot_ids
from ..data.combat_dataset import card_features

HEADS = ("v_win_logit", "v_prog", "v_act_logit", "v_r48_logit", "a_boss", "a_next", "a_elite")


def _sig(x):
    return 1.0 / (1.0 + np.exp(-np.clip(x, -40, 40)))


def _silu(x):
    return x * _sig(x)


def _rms(x, w, eps=1e-6):
    return x / np.sqrt((x * x).mean(-1, keepdims=True) + eps) * w


def _softmax(x, axis=-1):
    x = x - x.max(axis=axis, keepdims=True)
    e = np.exp(x)
    return e / e.sum(axis=axis, keepdims=True)


class _Cards:
    """推理用的增量牌键表：新牌键第一次出现时算一次特征，之后查表。"""

    def __init__(self, cat: Catalog, vocab: Vocab):
        self.cat, self.vocab = cat, vocab
        self.table = CardTable()
        self.rows = {"id": [0], "type": [0], "rar": [0], "ench": [0], "affl": [0], "cont": [np.zeros(vocab.n_card_feats, np.float32)]}

    def arrays(self):
        from .macro_features import key_to_card

        v = self.vocab
        for i in range(len(self.rows["id"]), len(self.table.keys)):
            c = key_to_card(self.table.keys[i])
            self.rows["id"].append(v.entity("CARD", c["id"]))
            self.rows["type"].append(v.lookup("card_type", c["type"]))
            self.rows["rar"].append(v.lookup("rarity", c["rarity"]))
            self.rows["ench"].append(v.entity("ENCH", (c["enchantment"] or {}).get("id")))
            self.rows["affl"].append(v.entity("AFFL", (c["affliction"] or {}).get("id")))
            self.rows["cont"].append(np.asarray(card_features(c, self.cat, v), np.float32))
        out = {k: np.asarray(self.rows[k], np.int64) for k in ("id", "type", "rar", "ench", "affl")}
        out["cont"] = np.stack(self.rows["cont"]).astype(np.float32)
        return out


class NpMacroOracle:
    def __init__(self, path: str, catalog_data: dict | Catalog, mode: str = "lin"):
        """path：导出文件（`.npz` 或 `.json`，两个同名文件放一起）。mode：lin（A 档）/ full（B 档）。"""
        stem = path[:-4] if path.endswith((".npz", ".json")) else path
        with open(stem + ".json") as f:
            self.meta = json.load(f)
        if mode not in self.meta["modes"]:
            raise ValueError(f"导出文件只支持 {self.meta['modes']}，不支持 {mode}")
        self.mode = mode
        z = np.load(stem + ".npz")
        self.W = {k: z[k].astype(np.float32) for k in z.files}
        self.cfg = self.meta["cfg"]
        self.vocab = Vocab.from_json(self.meta["vocab"])
        self.vocab.warn_oov = False
        self.cat = catalog_data if isinstance(catalog_data, Catalog) else Catalog(catalog_data)
        self.cards = _Cards(self.cat, self.vocab)
        self.omni_ids = omni_slot_ids(self.vocab, self.meta.get("omni", "boss"))
        self.use_source = self.meta.get("use_source", True)
        self.use_tel = self.meta.get("use_tel", True)
        self.source = self.meta.get("source", "beam")

    # ---- 编码 ----
    def encode(self, obs: dict, v0: dict, tel: list[float] | None) -> dict:
        e = encode_state(obs, self.cat, self.vocab, self.cards.table, source=self.source, v0=v0)
        e["x_tel"] = np.asarray(tel if tel is not None else np.zeros(F_TEL), np.float32)
        return e

    def batch(self, items: list[dict]) -> dict:
        b = collate_states_np(items, self.cards.arrays(), omni_ids=self.omni_ids)
        if not self.use_source:
            b["g_cat"][:, G_CAT_SOURCE] = 0
        if not self.use_tel:
            b["x_tel"] = np.zeros_like(b["x_tel"])
        return b

    # ---- 前向 ----
    def _lin(self, name, x):
        y = x @ self.W[name + ".weight"].T
        if name + ".bias" in self.W:
            y = y + self.W[name + ".bias"]
        return y

    def linear_base(self, b) -> np.ndarray:
        W = self.W
        gc = b["g_cat"]
        base = self._lin("lin", b["x_lin"]) + b["x_tel"] @ W["lin_tel.weight"].T + W["lin_char.weight"][gc[:, 0]] \
            + W["lin_src.weight"][gc[:, G_CAT_SOURCE]]
        return base

    def trunk(self, b, g_extra=None):
        """状态编码（与 PyTorch MacroOracleNet.encode 逐项相同）：返回 (h, valid, z)。g_extra：加到 GLOBAL token 的 (B, d)。"""
        W, cfg = self.W, self.cfg
        E = W["entity_emb.weight"]
        tt = W["token_type.weight"]
        gc = b["g_cat"]
        g = (W["character.weight"][gc[:, 0]] + W["game_mode.weight"][gc[:, 1]] + W["screen_kind.weight"][gc[:, 2]]
             + W["dominion.weight"][gc[:, 3]] + E[gc[:, 4]] + E[gc[:, 5]] + W["source.weight"][gc[:, G_CAT_SOURCE]]
             + self._lin("g_proj", b["g_cont"]) + self._lin("tel_proj", b["x_tel"]) + tt[0])
        if g_extra is not None:
            g = g + g_extra
        p = E[b["p_id"]] + W["rarity.weight"][b["p_rar"]] + W["pot_slot.weight"][None, :N_POT] + self._lin("p_proj", b["p_cont"]) + tt[1]
        c = (E[b["c_id"]] + W["card_type.weight"][b["c_type"]] + W["rarity.weight"][b["c_rar"]] + E[b["c_ench"]] + E[b["c_affl"]]
             + self._lin("c_proj", b["c_cont"]) + tt[2])
        r = E[b["r_id"]] + W["rarity.weight"][b["r_rar"]] + self._lin("r_proj", b["r_cont"]) + tt[3]
        o = E[b["o_id"]] + W["slot_type.weight"][b["o_slot"]] + W["dominion.weight"][b["o_dom"]] + tt[4]
        x = np.concatenate([g[:, None], p, c, r, o], axis=1).astype(np.float32)
        B, L, D = x.shape
        valid = np.concatenate([np.ones((B, 1), bool), b["p_valid"], b["c_valid"], b["r_valid"], b["o_valid"]], axis=1)
        h = _rms(x, W["in_norm.weight"])
        H = cfg["n_heads"]
        neg = np.where(valid, 0.0, -np.inf)[:, None, None, :].astype(np.float32)
        for i in range(cfg["n_layers"]):
            pre = f"blocks.{i}."
            qkv = _rms(h, W[pre + "norm1.weight"]) @ W[pre + "qkv.weight"].T
            qkv = qkv.reshape(B, L, 3, H, D // H).transpose(2, 0, 3, 1, 4)
            q, k, v = qkv[0], qkv[1], qkv[2]
            att = _softmax(q @ k.transpose(0, 1, 3, 2) / np.sqrt(D // H) + neg)
            a = (att @ v).transpose(0, 2, 1, 3).reshape(B, L, D)
            h = h + a @ W[pre + "o_proj.weight"].T
            xx = _rms(h, W[pre + "norm2.weight"])
            h = h + (_silu(xx @ W[pre + "w_gate.weight"].T) * (xx @ W[pre + "w_up.weight"].T)) @ W[pre + "w_down.weight"].T
        h = _rms(h, W["final_norm.weight"])
        s = (h @ W["pool.k.weight"].T) @ W["pool.q"] / np.sqrt(D)
        s = np.where(valid, s, -1e4)
        pooled = (_softmax(s)[..., None] * h).sum(1)
        z = _silu(_rms(self._lin("z_proj", np.concatenate([h[:, 0], pooled], axis=-1)), W["z_norm.weight"]))
        return h, valid, z

    def forward(self, b) -> dict:
        """返回各路输出（B 档 = 线性项 + 残差；A 档 = 只有线性项）。"""
        base = self.linear_base(b)
        if self.mode == "lin":
            return {k: base[:, i] for i, k in enumerate(HEADS)}
        W, cfg = self.W, self.cfg
        if not cfg.get("residual", True):  # 与 PyTorch 一致：关残差基线的模型前向里线性项乘 0
            base = base * 0.0
        h, valid, z = self.trunk(b)
        gc = b["g_cat"]
        out = {}
        for i, k in enumerate(HEADS):
            y = _silu(self._lin(f"heads.{k}.0", z))
            out[k] = self._lin(f"heads.{k}.2", y)[:, 0] + base[:, i]
        if "lin_boss.weight" in W:
            out["a_boss"] = out["a_boss"] + W["lin_boss.weight"][gc[:, 4], 0]
        return out

    def p_win(self, items: list[dict]) -> np.ndarray:
        if not items:
            return np.zeros(0)
        o = self.forward(self.batch(items))
        t = self.meta.get("t_win", 1.0) if self.mode == "full" else self.meta.get("t_lin", 1.0)
        return _sig(o["v_win_logit"].astype(np.float64) / t)


def load(path: str, catalog_data, mode: str = "lin") -> NpMacroOracle:
    return NpMacroOracle(path, catalog_data, mode)


def exists(path: str) -> bool:
    stem = path[:-4] if path.endswith((".npz", ".json")) else path
    return os.path.exists(stem + ".npz") and os.path.exists(stem + ".json")
