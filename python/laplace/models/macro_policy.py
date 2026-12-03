"""局外动作策略头 v1（阶段 A 离线热启动）：复用估值头 v1.2 的状态编码器，一个状态配一个变长候选列表。

- 状态：`MacroOracleNet.encode` → 聚合向量 z_s（可从估值头检查点初始化、可冻结）；
- 候选动作：e_a = a_kind 嵌入 + 主干 entity_emb(实体) + a_meta 嵌入 + a_event 嵌入
  + [牌类动作] 主干的 card_type / rarity 嵌入与 c_proj(牌特征) + a_proj(12 维连续特征)，再 RMSNorm；
- 可选（缺省关）`cross_attn`：一层交叉注意力，Query = 候选动作，Key / Value = 状态 token 序列，残差加回 e_a；
- 打分：logit = MLP([e_a ‖ z_s])（两层，SiLU）；非法 / 补齐槽位填 −1e9 后 log_softmax（概率与梯度严格为 0）。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F

from .combat_oracle import RMSNorm
from .macro_oracle import MacroConfig, MacroOracleNet
from .policy_features import F_ACONT

NEG = -1e9


@dataclass
class PolicyConfig:
    n_a_kind: int = 2
    n_a_meta: int = 2
    n_a_event: int = 2
    f_acont: int = F_ACONT
    cross_attn: bool = False
    n_heads_x: int = 4
    value_head: bool = False      # PPO：聚合向量 → MLP → 标量价值（最后一层零初始化，不影响策略输出）


class MacroPolicyNet(nn.Module):
    def __init__(self, ocfg: MacroConfig, pcfg: PolicyConfig):
        super().__init__()
        self.ocfg, self.pcfg = ocfg, pcfg
        d = ocfg.d_model
        self.enc = MacroOracleNet(ocfg)
        self.a_kind = nn.Embedding(pcfg.n_a_kind, d, padding_idx=0)
        self.a_meta = nn.Embedding(pcfg.n_a_meta, d, padding_idx=0)
        self.a_event = nn.Embedding(pcfg.n_a_event, d, padding_idx=0)
        self.a_proj = nn.Linear(pcfg.f_acont, d)
        self.a_norm = RMSNorm(d)
        if pcfg.cross_attn:
            self.xq = nn.Linear(d, d, bias=False)
            self.xk = nn.Linear(d, d, bias=False)
            self.xv = nn.Linear(d, d, bias=False)
            self.xo = nn.Linear(d, d, bias=False)
        self.head1 = nn.Linear(2 * d, d)
        self.head2 = nn.Linear(d, 1)
        if pcfg.value_head:
            self.add_value_head()

    def add_value_head(self):
        d = self.ocfg.d_model
        self.pcfg.value_head = True
        self.v1 = nn.Linear(d, d)
        self.v2 = nn.Linear(d, 1)
        nn.init.zeros_(self.v2.weight)
        nn.init.zeros_(self.v2.bias)

    def freeze_encoder(self, on: bool = True):
        for p in self.enc.parameters():
            p.requires_grad_(not on)

    def action_tokens(self, b):
        e = self.enc
        isc = b["a_iscard"].unsqueeze(-1).to(self.a_proj.weight.dtype)
        card = e.card_type(b["a_ctype"]) + e.rarity(b["a_crar"]) + e.c_proj(b["a_ccont"])
        x = (self.a_kind(b["a_kind"]) + e.entity_emb(b["a_ent"]) + self.a_meta(b["a_meta"]) + self.a_event(b["a_event"])
             + isc * card + self.a_proj(b["a_cont"]))
        return self.a_norm(x)

    def forward(self, b):
        """返回 {logits, logp}，形状 (B, M)；非法槽位 logits = −1e9、logp ≈ −1e9。"""
        h, valid, z = self.enc.encode(b)
        ea = self.action_tokens(b)
        if self.pcfg.cross_attn:
            B, M, D = ea.shape
            H = self.pcfg.n_heads_x
            q = self.xq(ea).view(B, M, H, D // H).transpose(1, 2)
            k = self.xk(h).view(B, -1, H, D // H).transpose(1, 2)
            v = self.xv(h).view(B, -1, H, D // H).transpose(1, 2)
            a = F.scaled_dot_product_attention(q, k, v, attn_mask=valid[:, None, None, :])
            ea = ea + self.xo(a.transpose(1, 2).reshape(B, M, D))
        zz = z[:, None, :].expand(-1, ea.shape[1], -1)
        logits = self.head2(F.silu(self.head1(torch.cat([ea, zz], dim=-1)))).squeeze(-1)
        logits = logits.masked_fill(~b["a_valid"], NEG)
        out = {"logits": logits, "logp": torch.log_softmax(logits, dim=-1)}
        if self.pcfg.value_head:
            out["value"] = self.v2(F.silu(self.v1(z))).squeeze(-1)
        return out


def build_policy(ocfg: MacroConfig, vocab, cross_attn=False) -> MacroPolicyNet:
    pcfg = PolicyConfig(n_a_kind=vocab.size("a_kind"), n_a_meta=vocab.size("a_meta"), n_a_event=vocab.size("a_event"),
                        cross_attn=cross_attn)
    return MacroPolicyNet(ocfg, pcfg)


def init_encoder_from_oracle(model: MacroPolicyNet, ckpt_path: str) -> dict:
    """用估值头检查点初始化状态编码器（词表的原有各表必须相同；不同的形状跳过并报告）。"""
    ck = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    own = model.enc.state_dict()
    loaded, skipped = [], []
    for k, v in ck["state"].items():
        if k in own and own[k].shape == v.shape:
            own[k] = v
            loaded.append(k)
        else:
            skipped.append(k)
    model.enc.load_state_dict(own)
    return {"loaded": len(loaded), "skipped": skipped}


def extend_dominion(model: MacroPolicyNet, vocab, doms) -> list[str]:
    """把领域 ID 加进 dominion 表（追加在末尾，原有行号不变），编码器 dominion 嵌入相应加行、新行置零。
    标准模式观测里领域都是空（行 0），输出不变。返回实际新增的领域。"""
    tab = vocab.tables["dominion"]
    new = [x for x in sorted(set(doms)) if x and x not in tab]
    if not new:
        return []
    tab.extend(new)
    vocab.index["dominion"] = {tok: i for i, tok in enumerate(tab)}
    old = model.enc.dominion
    emb = nn.Embedding(len(tab), old.embedding_dim, padding_idx=0)
    with torch.no_grad():
        emb.weight.zero_()
        emb.weight[:old.num_embeddings] = old.weight
    model.enc.dominion = emb
    model.ocfg.n_dominion = len(tab)
    return new


def save_policy(path: str, model: MacroPolicyNet, extra: dict | None = None):
    torch.save({"ocfg": asdict(model.ocfg), "pcfg": asdict(model.pcfg), "state": model.state_dict(), "extra": extra or {}}, path)


def load_policy(path: str, device="cpu") -> tuple[MacroPolicyNet, dict]:
    ck = torch.load(path, map_location=device, weights_only=False)
    m = MacroPolicyNet(MacroConfig(**ck["ocfg"]), PolicyConfig(**ck["pcfg"])).to(device)
    m.load_state_dict(ck["state"])
    m.eval()
    return m, ck.get("extra") or {}
