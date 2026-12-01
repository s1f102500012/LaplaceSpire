"""对照基线 `GlobalOnlyBaseline`（规格 4.4）：只看 GLOBAL token（离散嵌入之和 + 连续特征），不看牌组 / 遗物 / 药水。"""
from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F

from ..data.combat_dataset import N_POT
from .combat_oracle import GlobalEmbed, OracleConfig, RMSNorm, mlp


class GlobalOnlyBaseline(nn.Module):
    kind = "baseline"

    def __init__(self, cfg: OracleConfig):
        super().__init__()
        self.cfg = cfg
        d, hid = cfg.d_model, cfg.baseline_hidden
        self.entity_emb = nn.Embedding(cfg.n_entity, d, padding_idx=0)
        self.global_emb = GlobalEmbed(cfg, self.entity_emb)
        self.fc1 = nn.Linear(d + cfg.f_global, hid)
        self.n1 = RMSNorm(hid)
        self.fc2 = nn.Linear(hid, hid)
        self.n2 = RMSNorm(hid)
        self.drop = nn.Dropout(cfg.dropout)
        self.win_head = mlp(hid, 128, 1)
        self.hp_head = mlp(hid, 128, cfg.n_hp_bins)
        self.pot_head = nn.Linear(hid, N_POT)
        self.maxhp_head = mlp(hid, 64, 1)
        self.gold_head = mlp(hid, 64, 1)

    def forward(self, b):
        x = torch.cat([self.global_emb(b["g_cat"]), b["g_cont"]], dim=-1)
        z = self.n1(F.silu(self.fc1(x)))
        z = self.n2(F.silu(self.fc2(self.drop(z))))
        return {
            "win_logit": self.win_head(z).squeeze(-1),
            "hp_logits": self.hp_head(z),
            "pot_logits": self.pot_head(z),
            "maxhp": self.maxhp_head(z).squeeze(-1),
            "gold": self.gold_head(z).squeeze(-1),
        }
