"""战斗代理模型 `CombatOracleNet`（规格 4.1）与 3 成员推理封装 `CombatOracleEnsemble`（规格 7）。

只用 MPS 友好的写法（规格 1.2）：手写 Pre-LN 块 + `F.scaled_dot_product_attention`、普通补齐批、
不用 nested tensor / `nn.TransformerEncoderLayer` / `torch.compile` / float64，药水头直接切片 `h[:, 1:6]`。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from ..data.combat_dataset import F_GLOBAL, F_POT, F_RELIC, N_POT

N_HP_BINS = 41
HP_EDGES = np.linspace(-0.20, 1.00, N_HP_BINS + 1).astype(np.float32)
HP_CENTERS = ((HP_EDGES[:-1] + HP_EDGES[1:]) / 2).astype(np.float32)


@dataclass
class OracleConfig:
    d_model: int = 128
    n_layers: int = 3
    n_heads: int = 4
    d_ff: int = 384
    dropout: float = 0.05
    n_hp_bins: int = N_HP_BINS
    # 词表大小与特征维数（由 vocab 决定）
    n_entity: int = 2
    n_character: int = 2
    n_game_mode: int = 2
    n_dominion: int = 2
    n_room_type: int = 2
    n_encounter_class: int = 2
    n_card_type: int = 2
    n_rarity: int = 2
    n_card_feats: int = 37
    f_global: int = F_GLOBAL
    baseline_hidden: int = 128

    @classmethod
    def from_vocab(cls, vocab, **kw) -> "OracleConfig":
        return cls(
            n_entity=vocab.size("entity"), n_character=vocab.size("character"), n_game_mode=vocab.size("game_mode"),
            n_dominion=vocab.size("dominion"), n_room_type=vocab.size("room_type"),
            n_encounter_class=vocab.size("encounter_class"), n_card_type=vocab.size("card_type"),
            n_rarity=vocab.size("rarity"), n_card_feats=vocab.n_card_feats, **kw,
        )


SMOKE_OVERRIDES = dict(d_model=64, n_layers=2, n_heads=4, d_ff=192)


class RMSNorm(nn.Module):
    def __init__(self, d: int, eps: float = 1e-6):
        super().__init__()
        self.eps = eps
        self.weight = nn.Parameter(torch.ones(d))

    def forward(self, x):
        return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps) * self.weight


class PreLNTransformerBlock(nn.Module):
    def __init__(self, d: int, n_heads: int, d_ff: int, dropout: float):
        super().__init__()
        self.n_heads = n_heads
        self.norm1 = RMSNorm(d)
        self.qkv = nn.Linear(d, 3 * d, bias=False)
        self.o_proj = nn.Linear(d, d, bias=False)
        self.norm2 = RMSNorm(d)
        self.w_gate = nn.Linear(d, d_ff, bias=False)
        self.w_up = nn.Linear(d, d_ff, bias=False)
        self.w_down = nn.Linear(d_ff, d, bias=False)
        self.drop = nn.Dropout(dropout)

    def forward(self, h, attn_mask):
        B, L, D = h.shape
        q, k, v = self.qkv(self.norm1(h)).view(B, L, 3, self.n_heads, D // self.n_heads).permute(2, 0, 3, 1, 4)
        a = F.scaled_dot_product_attention(q, k, v, attn_mask=attn_mask)  # True = 可见
        h = h + self.drop(self.o_proj(a.transpose(1, 2).reshape(B, L, D)))
        x = self.norm2(h)
        h = h + self.drop(self.w_down(F.silu(self.w_gate(x)) * self.w_up(x)))
        return h


def mlp(i: int, hid: int, o: int) -> nn.Sequential:
    return nn.Sequential(nn.Linear(i, hid), nn.SiLU(), nn.Linear(hid, o))


def masked_mean(h, valid):
    m = valid.to(h.dtype).unsqueeze(-1)
    return (h * m).sum(1) / m.sum(1).clamp_min(1.0)


class GlobalEmbed(nn.Module):
    """GLOBAL token 的离散嵌入之和（主模型与对照共用结构）。"""

    def __init__(self, cfg: OracleConfig, entity_emb: nn.Embedding):
        super().__init__()
        d = cfg.d_model
        self.entity_emb = entity_emb
        self.character = nn.Embedding(cfg.n_character, d, padding_idx=0)
        self.game_mode = nn.Embedding(cfg.n_game_mode, d, padding_idx=0)
        self.dominion = nn.Embedding(cfg.n_dominion, d, padding_idx=0)
        self.room_type = nn.Embedding(cfg.n_room_type, d, padding_idx=0)
        self.encounter_class = nn.Embedding(cfg.n_encounter_class, d, padding_idx=0)

    def forward(self, g_cat):
        return (self.character(g_cat[:, 0]) + self.game_mode(g_cat[:, 1]) + self.dominion(g_cat[:, 2])
                + self.entity_emb(g_cat[:, 3]) + self.room_type(g_cat[:, 4]) + self.encounter_class(g_cat[:, 5]))


class CombatOracleNet(nn.Module):
    kind = "oracle"

    def __init__(self, cfg: OracleConfig):
        super().__init__()
        self.cfg = cfg
        d = cfg.d_model
        self.entity_emb = nn.Embedding(cfg.n_entity, d, padding_idx=0)
        self.global_emb = GlobalEmbed(cfg, self.entity_emb)
        self.card_type = nn.Embedding(cfg.n_card_type, d, padding_idx=0)
        self.rarity = nn.Embedding(cfg.n_rarity, d, padding_idx=0)
        self.slot = nn.Embedding(N_POT, d)
        self.token_type = nn.Embedding(4, d)
        self.g_proj = nn.Linear(cfg.f_global, d)
        self.p_proj = nn.Linear(F_POT, d)
        self.c_proj = nn.Linear(cfg.n_card_feats, d)
        self.r_proj = nn.Linear(F_RELIC, d)
        self.in_norm = RMSNorm(d)
        self.blocks = nn.ModuleList([PreLNTransformerBlock(d, cfg.n_heads, cfg.d_ff, cfg.dropout) for _ in range(cfg.n_layers)])
        self.final_norm = RMSNorm(d)
        z = 2 * d
        self.win_head = mlp(z, 128, 1)
        self.hp_head = mlp(z, 128, cfg.n_hp_bins)
        self.pot_head = mlp(z + d, 128, 1)
        self.maxhp_head = mlp(z, 64, 1)
        self.gold_head = mlp(z, 64, 1)

    def tokens(self, b):
        tt = self.token_type.weight
        g = self.global_emb(b["g_cat"]) + self.g_proj(b["g_cont"]) + tt[0]
        slots = torch.arange(N_POT, device=b["p_id"].device)
        p = self.entity_emb(b["p_id"]) + self.rarity(b["p_rar"]) + self.slot(slots)[None] + self.p_proj(b["p_cont"]) + tt[1]
        c = (self.entity_emb(b["c_id"]) + self.card_type(b["c_type"]) + self.rarity(b["c_rar"])
             + self.entity_emb(b["c_ench"]) + self.entity_emb(b["c_affl"]) + self.c_proj(b["c_cont"]) + tt[2])
        r = self.entity_emb(b["r_id"]) + self.rarity(b["r_rar"]) + self.r_proj(b["r_cont"]) + tt[3]
        x = torch.cat([g[:, None], p, c, r], dim=1)
        B = x.shape[0]
        valid = torch.cat([torch.ones(B, 1, dtype=torch.bool, device=x.device), b["p_valid"], b["c_valid"], b["r_valid"]], dim=1)
        return self.in_norm(x), valid

    def forward(self, b):
        h, valid = self.tokens(b)
        attn_mask = valid[:, None, None, :]
        for blk in self.blocks:
            h = blk(h, attn_mask)
        h = self.final_norm(h)
        z = torch.cat([h[:, 0], masked_mean(h, valid)], dim=-1)
        pot_in = torch.cat([h[:, 1:1 + N_POT], z[:, None, :].expand(-1, N_POT, -1)], dim=-1)
        return {
            "win_logit": self.win_head(z).squeeze(-1),
            "hp_logits": self.hp_head(z),
            "pot_logits": self.pot_head(pot_in).squeeze(-1),
            "maxhp": self.maxhp_head(z).squeeze(-1),
            "gold": self.gold_head(z).squeeze(-1),
        }


# ---------------------------------------------------------------- 存取


def build_model(kind: str, cfg: OracleConfig) -> nn.Module:
    if kind == "oracle":
        return CombatOracleNet(cfg)
    if kind == "baseline":
        from .combat_baseline import GlobalOnlyBaseline

        return GlobalOnlyBaseline(cfg)
    raise ValueError(kind)


def save_member(path: str, model: nn.Module, t_win: float, extra: dict | None = None):
    torch.save({
        "kind": model.kind,
        "config": asdict(model.cfg),
        "state_dict": {k: v.detach().cpu() for k, v in model.state_dict().items()},
        "t_win": float(t_win),
        "extra": extra or {},
    }, path)


def load_member(path: str, device="cpu") -> tuple[nn.Module, float, dict]:
    ck = torch.load(path, map_location="cpu", weights_only=True)
    cfg = OracleConfig(**ck["config"])
    model = build_model(ck["kind"], cfg)
    model.load_state_dict(ck["state_dict"])
    model.to(device).eval()
    return model, float(ck.get("t_win", 1.0)), ck.get("extra", {})


# ---------------------------------------------------------------- 推理封装


@dataclass
class CombatPrediction:
    p_win: float
    p_win_std: float
    p_win_min: float
    hp_loss_mean: float
    hp_loss_epistemic_std: float
    hp_loss_aleatoric_std: float
    hp_loss_probs: list
    potion_used_probs: list
    potion_used_std: list
    max_hp_delta: float
    gold_delta: float
    oov: dict = field(default_factory=dict)


class CombatOracleEnsemble:
    """若干成员（通常 3 个）+ 共享词表与静态目录。`predict_batch` 一次前向处理整批查询。"""

    def __init__(self, members: list[tuple[nn.Module, float]], vocab, catalog, device="cpu"):
        self.members = members
        self.vocab = vocab
        self.catalog = catalog
        self.device = torch.device(device)

    @classmethod
    def load(cls, ckpt_dir: str, catalog, device="cpu", pattern: str = "member_") -> "CombatOracleEnsemble":
        from ..data.vocab import Vocab

        vocab = Vocab.load(os.path.join(ckpt_dir, "vocab.json"))
        files = sorted(f for f in os.listdir(ckpt_dir) if f.startswith(pattern) and f.endswith(".pt"))
        if not files:
            raise FileNotFoundError(f"{ckpt_dir} 里没有 {pattern}*.pt")
        members = []
        for f in files:
            m, t, _ = load_member(os.path.join(ckpt_dir, f), device)
            members.append((m, t))
        return cls(members, vocab, catalog, device)

    @torch.no_grad()
    def forward_states(self, states: list[dict], batch_size: int = 512) -> dict:
        """「开战局面」字典列表 → 各成员的原始输出（numpy，形状 [M, N, ...]）。"""
        from ..data.combat_dataset import collate, encode

        enc = [encode(s, self.catalog, self.vocab, with_labels=False) for s in states]
        outs = {k: [] for k in ["p_win", "hp_probs", "p_pot", "maxhp", "gold"]}
        for m, t in self.members:
            m.eval()
            parts = {k: [] for k in outs}
            for i in range(0, len(enc), batch_size):
                b = collate(enc[i: i + batch_size], self.device)
                o = m(b)
                parts["p_win"].append(torch.sigmoid(o["win_logit"] / t).float().cpu().numpy())
                parts["hp_probs"].append(torch.softmax(o["hp_logits"], -1).float().cpu().numpy())
                parts["p_pot"].append(torch.sigmoid(o["pot_logits"]).float().cpu().numpy())
                parts["maxhp"].append((o["maxhp"] * 5.0).float().cpu().numpy())
                parts["gold"].append((o["gold"] * 50.0).float().cpu().numpy())
            for k in outs:
                outs[k].append(np.concatenate(parts[k], 0))
        return {k: np.stack(v, 0) for k, v in outs.items()}

    def predict_states(self, states: list[dict]) -> list[CombatPrediction]:
        self.vocab.oov.clear()
        o = self.forward_states(states)
        centers = HP_CENTERS.astype(np.float64)
        preds = []
        for i, s in enumerate(states):
            max_hp = float(s["maxHp"])
            pw = o["p_win"][:, i].astype(np.float64)
            hp = o["hp_probs"][:, i].astype(np.float64)  # [M, 41]
            mean_m = hp @ centers
            var_m = hp @ (centers ** 2) - mean_m ** 2
            avg = hp.mean(0)
            slots = list(s.get("potion_slots") or [])
            pp = o["p_pot"][:, i].astype(np.float64)
            pot_p, pot_s = [], []
            for k in range(len(slots)):
                if k < N_POT and slots[k] is not None:
                    pot_p.append(float(pp[:, k].mean()))
                    pot_s.append(float(pp[:, k].std()))
                else:
                    pot_p.append(None)
                    pot_s.append(None)
            preds.append(CombatPrediction(
                p_win=float(pw.mean()), p_win_std=float(pw.std()), p_win_min=float(pw.min()),
                hp_loss_mean=float(mean_m.mean() * max_hp),
                hp_loss_epistemic_std=float(mean_m.std() * max_hp),
                hp_loss_aleatoric_std=float(np.sqrt(np.clip(var_m, 0, None)).mean() * max_hp),
                hp_loss_probs=[float(x) for x in avg],
                potion_used_probs=pot_p, potion_used_std=pot_s,
                max_hp_delta=float(o["maxhp"][:, i].mean()), gold_delta=float(o["gold"][:, i].mean()),
            ))
        oov = self.vocab.oov_report()
        if oov and preds:
            preds[0].oov = oov
        return preds

    def predict_batch(self, queries: list) -> list[CombatPrediction]:
        from .query import complete_query

        return self.predict_states([complete_query(q, self.catalog) for q in queries])


def write_json(path: str, obj):
    with open(path, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
