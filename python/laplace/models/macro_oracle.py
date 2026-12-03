"""局外估值模型 `MacroOracleNet` 的状态编码器 + 估值头（规格 3 第 4.4 节 1~3；候选动作打分头这次不做）。

状态序列 = GLOBAL(1) + POTION(5) + CARD(≤64) + RELIC(≤40) + OMNI_UPCOMING(≤6)，无位置编码；
Pre-LN 块与 RMSNorm / SwiGLU 复用战斗代理模型的实现（MPS 友好写法）。
输出：v_win_logit、v_prog（Sigmoid 前）、v_act_logit，外加一路辅助 v_r48_logit（是否打到第三幕首领，口径说明见
`data/macro_dataset.py`）。

v1.1（设计方诊断后的改动）：
- GLOBAL 加「来源 / 策略」嵌入（束搜索 / 各贪心策略），推理时按想要的来源给条件；
- 残差基线：每路输出 = 线性项（生命比例、层数、幕、牌组汇总、V_0 牌组分与总分、角色、来源）+ 网络残差；
  训练前线性项用逻辑回归 / 岭回归在训练折上拟合好、残差头最后一层置 0，起点就是线性基线；
- 三路连续辅助头（来自本局后续战斗日志）：本幕首领掉血比例、本幕剩余战斗平均掉血、本幕剩余精英平均掉血。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F

from .combat_oracle import PreLNTransformerBlock, RMSNorm, mlp
from .macro_features import F_LIN, F_MACRO_GLOBAL, F_TEL, F_POT, F_RELIC, G_CAT_SOURCE, N_POT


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
    n_source: int = 2
    residual: bool = True
    lin_boss: bool = False  # v1.2 开关（缺省关）：首领掉血辅助头的线性项加「本幕首领」独热
    n_card_type: int = 2
    n_rarity: int = 2
    n_card_feats: int = 37
    f_global: int = F_MACRO_GLOBAL

    @classmethod
    def from_vocab(cls, vocab, **kw) -> "MacroConfig":
        return cls(n_entity=vocab.size("entity"), n_character=vocab.size("character"), n_game_mode=vocab.size("game_mode"),
                   n_dominion=vocab.size("dominion"), n_screen_kind=vocab.size("screen_kind"),
                   n_slot_type=vocab.size("slot_type"), n_source=vocab.size("source"), n_card_type=vocab.size("card_type"), n_rarity=vocab.size("rarity"),
                   n_card_feats=vocab.n_card_feats, **kw)


SMOKE_OVERRIDES = dict(d_model=64, n_layers=2, n_heads=4, d_ff=192)
HEADS = ("v_win_logit", "v_prog", "v_act_logit", "v_r48_logit", "a_boss", "a_next", "a_elite")
BINARY_HEADS = {"v_win_logit": "y_win", "v_act_logit": "y_act", "v_r48_logit": "y_r48"}
AUX_HEADS = {"a_boss": "y_boss_loss", "a_next": "y_next_loss", "a_elite": "y_elite_loss"}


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
        self.source = nn.Embedding(cfg.n_source, d, padding_idx=0)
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
        nh = len(HEADS)
        self.lin = nn.Linear(F_LIN, nh)
        self.lin_tel = nn.Linear(F_TEL, nh, bias=False)  # v1.2 战斗遥测的线性项
        self.tel_proj = nn.Linear(F_TEL, d)  # v1.2 战斗遥测进 GLOBAL token
        if cfg.lin_boss:
            self.lin_boss = nn.Embedding(cfg.n_entity, 1)
            nn.init.zeros_(self.lin_boss.weight)
        self.lin_char = nn.Embedding(cfg.n_character, nh)
        self.lin_src = nn.Embedding(cfg.n_source, nh)
        for m in (self.lin, self.lin_char, self.lin_src, self.lin_tel):
            nn.init.zeros_(m.weight)
        nn.init.zeros_(self.lin.bias)
        if cfg.residual:
            for k in HEADS:  # 残差头最后一层置 0：起点 = 线性基线
                nn.init.zeros_(self.heads[k][2].weight)
                nn.init.zeros_(self.heads[k][2].bias)

    def tokens(self, b, g_extra=None):
        """g_extra：可选，加到 GLOBAL token 上的 (B, d) 向量（策略头的精英旁路用；None = 原样）。"""
        tt = self.token_type.weight
        gc = b["g_cat"]
        g = (self.character(gc[:, 0]) + self.game_mode(gc[:, 1]) + self.screen_kind(gc[:, 2]) + self.dominion(gc[:, 3])
             + self.entity_emb(gc[:, 4]) + self.entity_emb(gc[:, 5]) + self.source(gc[:, G_CAT_SOURCE]) + self.g_proj(b["g_cont"])
             + self.tel_proj(b["x_tel"]) + tt[0])
        if g_extra is not None:
            g = g + g_extra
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

    def encode(self, b, g_extra=None):
        """状态编码：返回 (token 序列 h, 有效位 valid, 聚合向量 z)。策略头复用（g_extra 见 tokens）。"""
        h, valid = self.tokens(b, g_extra)
        mask = valid[:, None, None, :]
        for blk in self.blocks:
            h = blk(h, mask)
        h = self.final_norm(h)
        z = F.silu(self.z_norm(self.z_proj(torch.cat([h[:, 0], self.pool(h, valid)], dim=-1))))
        return h, valid, z

    def forward(self, b):
        h, valid, z = self.encode(b)
        gc = b["g_cat"]
        base = self.lin(b["x_lin"]) + self.lin_tel(b["x_tel"]) + self.lin_char(gc[:, 0]) + self.lin_src(gc[:, G_CAT_SOURCE])
        if not self.cfg.residual:
            base = base * 0.0
        out = {k: self.heads[k](z).squeeze(-1) + base[:, i] for i, k in enumerate(HEADS)}
        if self.cfg.lin_boss:
            out["a_boss"] = out["a_boss"] + self.lin_boss(gc[:, 4]).squeeze(-1)
        return out

    def linear_only(self, b):
        """只有线性基线（对照 / 诊断用）。"""
        gc = b["g_cat"]
        base = self.lin(b["x_lin"]) + self.lin_tel(b["x_tel"]) + self.lin_char(gc[:, 0]) + self.lin_src(gc[:, G_CAT_SOURCE])
        return {k: base[:, i] for i, k in enumerate(HEADS)}

    @torch.no_grad()
    def set_linear(self, head: str, w_lin, w_char, w_src, bias: float, w_tel=None):
        i = HEADS.index(head)
        self.lin.weight[i] = torch.as_tensor(w_lin, dtype=torch.float32)
        if w_tel is not None:
            self.lin_tel.weight[i] = torch.as_tensor(w_tel, dtype=torch.float32)
        self.lin.bias[i] = float(bias)
        self.lin_char.weight[:, i] = torch.as_tensor(w_char, dtype=torch.float32)
        self.lin_src.weight[:, i] = torch.as_tensor(w_src, dtype=torch.float32)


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
