"""局外动作策略头 v1（阶段 A 离线热启动）：复用估值头 v1.2 的状态编码器，一个状态配一个变长候选列表。

- 状态：`MacroOracleNet.encode` → 聚合向量 z_s（可从估值头检查点初始化、可冻结）；
- 候选动作：e_a = a_kind 嵌入 + 主干 entity_emb(实体) + a_meta 嵌入 + a_event 嵌入
  + [牌类动作] 主干的 card_type / rarity 嵌入与 c_proj(牌特征) + a_proj(12 维连续特征)，再 RMSNorm；
- 可选（缺省关）`cross_attn`：一层交叉注意力，Query = 候选动作，Key / Value = 状态 token 序列，残差加回 e_a；
- 打分：logit = MLP([e_a ‖ z_s])（两层，SiLU）；非法 / 补齐槽位填 −1e9 后 log_softmax（概率与梯度严格为 0）。

策略输入 v2（`add_inputs2` / `add_elite_side`，参数都注册在原有参数之后，优化器状态的下标不变）：
- e_a 另加 a_optkey 嵌入（选项键表，零初始化）+ ev_proj(entity_emb(a_xent) + [牌] 牌嵌入)（Linear d→d 无偏置，零初始化）
  + a_proj2(a_cont2)（地图下游走法 11 维，Linear 无偏置，零初始化；等价于 a_proj 扩新列）；
- 精英旁路：GLOBAL token 另加 elite_proj([entity_emb(精英 1) ‖ entity_emb(精英 2)])（Linear 2d→d 无偏置，零初始化）。
策略输入 v3（`add_ahead_side`，注册在 v2 参数之后）：
- 前方首领旁路：GLOBAL token 另加 ahead_proj([entity_emb(第二幕首领) ‖ entity_emb(第三幕第一只首领)])
  （Linear 2d→d 无偏置，零初始化；拼接 = 两个槽位各有一块投影），空槽位显式乘 0，与精英旁路相加。
零初始化的支路前向贡献恰为 0（升级前后输出逐位相同），但它们的输入非零，梯度从第一步起就流到这些新权重上。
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
from .policy_features import F_ACONT, F_ACONT2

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
    # 策略输入 v2（缺省全关 = 旧结构）
    n_a_optkey: int = 0           # 选项键表大小（0 = 没有这条支路）
    f_acont2: int = 0             # 地图下游走法维数（0 = 没有）
    ev_ent: bool = False          # 事件选项实体支路
    elite_side: bool = False      # 精英旁路
    # 策略输入 v3（缺省关）
    ahead_side: bool = False      # 前方首领旁路（第二幕首领、第三幕第一只首领）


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
        if pcfg.n_a_optkey or pcfg.f_acont2 or pcfg.ev_ent:
            self.add_inputs2(pcfg.n_a_optkey, zero=False)
        if pcfg.elite_side:
            self.add_elite_side(zero=False)
        if pcfg.ahead_side:
            self.add_ahead_side(zero=False)

    def add_value_head(self):
        d = self.ocfg.d_model
        self.pcfg.value_head = True
        self.v1 = nn.Linear(d, d)
        self.v2 = nn.Linear(d, 1)
        nn.init.zeros_(self.v2.weight)
        nn.init.zeros_(self.v2.bias)

    def add_inputs2(self, n_optkey: int, zero: bool = True):
        """策略输入 v2 的候选动作支路（事件选项键、事件选项实体、地图下游走法）。zero=True：新权重全 0（升级用）。"""
        d = self.ocfg.d_model
        self.pcfg.n_a_optkey, self.pcfg.f_acont2, self.pcfg.ev_ent = int(n_optkey), F_ACONT2, True
        self.a_optkey = nn.Embedding(n_optkey, d, padding_idx=0)
        self.ev_proj = nn.Linear(d, d, bias=False)
        self.a_proj2 = nn.Linear(F_ACONT2, d, bias=False)
        if zero:
            for m in (self.a_optkey, self.ev_proj, self.a_proj2):
                nn.init.zeros_(m.weight)

    def add_elite_side(self, zero: bool = True):
        """精英旁路：本幕接下来两只未打精英的实体嵌入拼起来 → Linear → 加到 GLOBAL token。zero=True：权重全 0（升级用）。"""
        d = self.ocfg.d_model
        self.pcfg.elite_side = True
        self.elite_proj = nn.Linear(2 * d, d, bias=False)
        if zero:
            nn.init.zeros_(self.elite_proj.weight)

    def add_ahead_side(self, zero: bool = True):
        """前方首领旁路（策略输入 v3）：两个槽位的实体嵌入（空槽位乘 0）拼起来 → Linear → 加到 GLOBAL token。
        zero=True：权重全 0（升级用）。"""
        d = self.ocfg.d_model
        self.pcfg.ahead_side = True
        self.ahead_proj = nn.Linear(2 * d, d, bias=False)
        if zero:
            nn.init.zeros_(self.ahead_proj.weight)

    def freeze_encoder(self, on: bool = True):
        for p in self.enc.parameters():
            p.requires_grad_(not on)

    def action_tokens(self, b):
        e = self.enc
        isc = b["a_iscard"].unsqueeze(-1).to(self.a_proj.weight.dtype)
        card = e.card_type(b["a_ctype"]) + e.rarity(b["a_crar"]) + e.c_proj(b["a_ccont"])
        x = (self.a_kind(b["a_kind"]) + e.entity_emb(b["a_ent"]) + self.a_meta(b["a_meta"]) + self.a_event(b["a_event"])
             + isc * card + self.a_proj(b["a_cont"]))
        if self.pcfg.ev_ent:
            isx = b["a_xiscard"].unsqueeze(-1).to(self.a_proj.weight.dtype)
            xc = e.card_type(b["a_xctype"]) + e.rarity(b["a_xcrar"]) + e.c_proj(b["a_xccont"])
            x = x + self.a_optkey(b["a_optkey"]) + self.ev_proj(e.entity_emb(b["a_xent"]) + isx * xc) + self.a_proj2(b["a_cont2"])
        return self.a_norm(x)

    def elite_extra(self, b):
        """旁路加到 GLOBAL token 上的向量：精英旁路 + 前方首领旁路（都没有时 None）。"""
        g = None
        if self.pcfg.elite_side:
            E = self.enc.entity_emb(b["x_elite"])                 # (B, 2, d)
            g = self.elite_proj(E.reshape(E.shape[0], -1))
        if self.pcfg.ahead_side:
            x = b["x_ahead"]                                          # (B, 2)
            # 空槽位（0）显式乘 0：不依赖 entity_emb 第 0 行恰为 0（padding_idx 行在正常训练里一直是 0，这里只是兜底）
            E = self.enc.entity_emb(x) * (x > 0).unsqueeze(-1).to(self.ahead_proj.weight.dtype)   # (B, 2, d)
            a3 = self.ahead_proj(E.reshape(E.shape[0], -1))
            g = a3 if g is None else g + a3
        return g

    def forward(self, b):
        """返回 {logits, logp}，形状 (B, M)；非法槽位 logits = −1e9、logp ≈ −1e9。"""
        h, valid, z = self.enc.encode(b, self.elite_extra(b))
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


V2_PCFG_KEYS = ("n_a_optkey", "f_acont2", "ev_ent", "elite_side")
V3_PCFG_KEYS = ("ahead_side",)
INPUT_PCFG_KEYS = V2_PCFG_KEYS + V3_PCFG_KEYS     # 扩输入新增的 pcfg 字段（关着时不写进检查点）


def save_policy(path: str, model: MacroPolicyNet, extra: dict | None = None):
    """关着的扩输入支路不写 pcfg 字段（v1 结构不写 v2 / v3 字段，v2 结构不写 ahead_side）：旧代码照样能读，导出的 json 与以前逐字相同。"""
    pcfg = asdict(model.pcfg)
    for k in INPUT_PCFG_KEYS:
        if not pcfg.get(k):
            pcfg.pop(k, None)
    torch.save({"ocfg": asdict(model.ocfg), "pcfg": pcfg, "state": model.state_dict(), "extra": extra or {}}, path)


def load_policy(path: str, device="cpu") -> tuple[MacroPolicyNet, dict]:
    ck = torch.load(path, map_location=device, weights_only=False)
    m = MacroPolicyNet(MacroConfig(**ck["ocfg"]), PolicyConfig(**ck["pcfg"])).to(device)
    m.load_state_dict(ck["state"])
    m.eval()
    return m, ck.get("extra") or {}
