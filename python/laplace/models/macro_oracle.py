"""局外估值模型 `MacroOracleNet` 的状态编码器 + 估值头（规格 3 第 4.4 节 1~3；候选动作打分头这次不做）。

状态序列 = GLOBAL(1) + POTION(5) + CARD(≤64) + RELIC(≤40) + OMNI_UPCOMING(≤6)，无位置编码；
Pre-LN 块与 RMSNorm / SwiGLU 复用战斗代理模型的实现（MPS 友好写法）。
输出：v_win_logit、v_prog（Sigmoid 前）、v_act_logit，外加一路辅助 v_r48_logit（是否打到第三幕首领，口径说明见
`data/macro_dataset.py`）。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F

from .combat_oracle import PreLNTransformerBlock, RMSNorm, mlp
from .macro_features import F_MACRO_GLOBAL, F_POT, F_RELIC, N_POT


@dataclass
class MacroConfig:
    d_model: int = 128
    n_layers: int = 3
    n_heads: int = 4
    d_ff: int = 384
    dropout: float = 0.12
    n_entity: int = 2
    n_character: int = 2
    n_game_mode: int = 2
    n_dominion: int = 2
    n_screen_kind: int = 2
    n_slot_type: int = 2
    n_card_type: int = 2
    n_rarity: int = 2
    n_card_feats: int = 37
    f_global: int = F_MACRO_GLOBAL

    @classmethod
    def from_vocab(cls, vocab, **kw) -> "MacroConfig":
        return cls(n_entity=vocab.size("entity"), n_character=vocab.size("character"), n_game_mode=vocab.size("game_mode"),
                   n_dominion=vocab.size("dominion"), n_screen_kind=vocab.size("screen_kind"),
                   n_slot_type=vocab.size("slot_type"), n_card_type=vocab.size("card_type"), n_rarity=vocab.size("rarity"),
                   n_card_feats=vocab.n_card_feats, **kw)


SMOKE_OVERRIDES = dict(d_model=64, n_layers=2, n_heads=4, d_ff=192)
HEADS = ("v_win_logit", "v_prog", "v_act_logit", "v_r48_logit")


class AttentionPool(nn.Module):
    def __init__(self, d: int):
        super().__init__()
        self.q = nn.Parameter(torch.zeros(d))
        self.k = nn.Linear(d, d, bias=False)

    def forward(self, h, valid):
        s = (self.k(h) @ self.q) / (h.shape[-1] ** 0.5)
        s = s.masked_fill(~valid, -1e4)
        a = torch.softmax(s, dim=-1)
        return (a.unsqueeze(-1) * h).sum(1)


class MacroOracleNet(nn.Module):
    def __init__(self, cfg: MacroConfig):
        super().__init__()
        self.cfg = cfg
        d = cfg.d_model
        self.entity_emb = nn.Embedding(cfg.n_entity, d, padding_idx=0)
        self.character = nn.Embedding(cfg.n_character, d, padding_idx=0)
        self.game_mode = nn.Embedding(cfg.n_game_mode, d, padding_idx=0)
        self.screen_kind = nn.Embedding(cfg.n_screen_kind, d, padding_idx=0)
        self.dominion = nn.Embedding(cfg.n_dominion, d, padding_idx=0)
        self.slot_type = nn.Embedding(cfg.n_slot_type, d, padding_idx=0)
        self.card_type = nn.Embedding(cfg.n_card_type, d, padding_idx=0)
        self.rarity = nn.Embedding(cfg.n_rarity, d, padding_idx=0)
        self.pot_slot = nn.Embedding(N_POT, d)
        self.token_type = nn.Embedding(5, d)
        self.g_proj = nn.Linear(cfg.f_global, d)
        self.p_proj = nn.Linear(F_POT, d)
        self.c_proj = nn.Linear(cfg.n_card_feats, d)
        self.r_proj = nn.Linear(F_RELIC, d)
        self.in_norm = RMSNorm(d)
        self.blocks = nn.ModuleList([PreLNTransformerBlock(d, cfg.n_heads, cfg.d_ff, cfg.dropout) for _ in range(cfg.n_layers)])
        self.final_norm = RMSNorm(d)
        self.pool = AttentionPool(d)
        self.z_proj = nn.Linear(2 * d, d)
        self.z_norm = RMSNorm(d)
        self.heads = nn.ModuleDict({k: mlp(d, 128, 1) for k in HEADS})

    def tokens(self, b):
        tt = self.token_type.weight
        gc = b["g_cat"]
        g = (self.character(gc[:, 0]) + self.game_mode(gc[:, 1]) + self.screen_kind(gc[:, 2]) + self.dominion(gc[:, 3])
             + self.entity_emb(gc[:, 4]) + self.entity_emb(gc[:, 5]) + self.g_proj(b["g_cont"]) + tt[0])
        slots = torch.arange(N_POT, device=gc.device)
        p = self.entity_emb(b["p_id"]) + self.rarity(b["p_rar"]) + self.pot_slot(slots)[None] + self.p_proj(b["p_cont"]) + tt[1]
        c = (self.entity_emb(b["c_id"]) + self.card_type(b["c_type"]) + self.rarity(b["c_rar"]) + self.entity_emb(b["c_ench"])
             + self.entity_emb(b["c_affl"]) + self.c_proj(b["c_cont"]) + tt[2])
        r = self.entity_emb(b["r_id"]) + self.rarity(b["r_rar"]) + self.r_proj(b["r_cont"]) + tt[3]
        o = self.entity_emb(b["o_id"]) + self.slot_type(b["o_slot"]) + self.dominion(b["o_dom"]) + tt[4]
        x = torch.cat([g[:, None], p, c, r, o], dim=1)
        B = x.shape[0]
        valid = torch.cat([torch.ones(B, 1, dtype=torch.bool, device=x.device), b["p_valid"], b["c_valid"], b["r_valid"],
                           b["o_valid"]], dim=1)
        return self.in_norm(x), valid

    def forward(self, b):
        h, valid = self.tokens(b)
        mask = valid[:, None, None, :]
        for blk in self.blocks:
            h = blk(h, mask)
        h = self.final_norm(h)
        z = F.silu(self.z_norm(self.z_proj(torch.cat([h[:, 0], self.pool(h, valid)], dim=-1))))
        return {k: self.heads[k](z).squeeze(-1) for k in HEADS}


def save_member(path: str, model: MacroOracleNet, t_win: float, extra: dict | None = None):
    torch.save({"cfg": asdict(model.cfg), "state": model.state_dict(), "t_win": t_win, "extra": extra or {}}, path)


def load_member(path: str, device="cpu"):
    ck = torch.load(path, map_location=device, weights_only=False)
    m = MacroOracleNet(MacroConfig(**ck["cfg"])).to(device)
    m.load_state_dict(ck["state"])
    m.eval()
    return m, float(ck["t_win"]), ck.get("extra") or {}


def write_json(path: str, obj):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
