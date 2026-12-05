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
策略输入 v3（`add_side`，五组各自开关，按 SIDE_GROUPS 的固定顺序注册在 v2 参数之后）：每组都加到 GLOBAL token，与精英旁路相加；
- ahead / normal / relic：<组>_proj([entity_emb(槽 1) ‖ … ‖ entity_emb(槽 k)])（Linear k·d→d 无偏置，零初始化；拼接 = 每个槽位
  各有一块投影，所以槽位位置本身带「哪个袋 / 哪个稀有度 / 第几场」）；
- evq：Σ_槽 evq_emb[槽 · n_a_event + 事件行号]（独立的 Embedding(3 · n_a_event, d)，零初始化直接相加；只借 a_event 表的行号，
  不借候选动作的 a_event 嵌入，所以训练这组不会改动候选动作的输入；零初始化的嵌入直接相加，梯度 = GLOBAL 处的梯度，不会卡在 0）；
- ancient：ancient_emb(先古之民)（新开的 omni_ancient 表，Embedding 零初始化直接相加，没有投影）。
空槽位一律显式乘 0（不依赖 padding 行恰为 0）。
- 候选牌附魔 / 苦难（`add_cand_mods`，注册在旁路组之前）：e_a 另加 a_ench_emb(附魔) + a_affl_emb(苦难)（单开小表，零初始化）。
策略输入 v4（`add_v4`，五组各自开关，按 V4_GROUPS 的固定顺序注册在 v3 参数之后；全部零初始化）：
- pk_map（选路候选）：pk_room_emb(真实房型) + pk_evt_emb(问号房真实事件) + pk_map_proj([Σ_段 entity_emb]，MAP_SEGS 5 段 → Linear 5d→d)
  + pk_map_cont(F_PKMAP 维)，加到候选动作 token；
- pk_rew（战斗格的战后奖励）：pk_rew_proj(REW_SEGS 3 段) + pk_rew_cont(F_PKREW 维)，加到候选动作 token；
- pk_ev（事件 / 休息处选项选完之后，含引出选牌的展开汇总）：pk_ev_proj(EV_SEGS 6 段) + pk_ev_cont(F_PKEV 维)，加到候选动作 token；
- pk_sel（选牌候选「只选它」之后）：pk_sel_card(结果牌：entity_emb + 牌类型 / 稀有度嵌入 + c_proj，与候选牌同一表示) + pk_sel_ench(结果牌附魔)
  + pk_sel_proj(SEL_SEGS 2 段) + pk_sel_cont(F_PKSEL 维)，加到候选动作 token；
- anc_opt（接下来那位先古之民 + 3 个选项）：anc_who_emb(是谁) + Σ anc_opt_emb(选项键) + anc_rel_proj(Σ entity_emb(选项遗物))，加到 GLOBAL；
- deck（牌组结构统计）：deck_proj(F_DECK 维)，加到 GLOBAL。
段内求和（槽位次序不带信息），段与段拼接后投影（段位置带「货架 / 宝箱 / 奖励 / 得 / 失」）。空槽位显式乘 0。
零初始化的支路前向贡献恰为 0（升级前后输出逐位相同），但它们的输入非零，梯度从第一步起就流到这些新权重上。
奖励界面的药水取舍（`add_potion_swap`，注册在所有参数之后；全部零初始化）：
- a_kind_ext：药水取舍两类动作的种类嵌入（Embedding(1 + 2, d)）。词表 a_kind 表在末尾加了这两行，行号 ≥ n_a_kind 的走这张扩展表，
  原 a_kind 嵌入的形状不变（优化器里原有参数的 Adam 状态照旧接得上）；
- ps_proj([entity_emb(新药水) ‖ entity_emb(旧药水)])（Linear 2d→d 无偏置）+ ps_cont(F_PS 维)，加到候选动作 token。
其它候选的这些输入全 0，贡献恰为 0。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F

from .combat_oracle import RMSNorm
from .macro_features import SIDE_GROUPS
from .macro_oracle import MacroConfig, MacroOracleNet
from .peek_features import EV_SEGS, F_DECK, F_PKEV, F_PKMAP, F_PKREW, F_PKSEL, MAP_SEGS, REW_SEGS, SEL_SEGS
from .policy_features import F_ACONT, F_ACONT2, F_PS

V4_GROUPS = ("pk_map", "pk_rew", "pk_ev", "pk_sel", "anc_opt", "deck")   # 注册顺序（不能改）


def seg_sum(E, segs):
    """(…, S, d) → (…, len(segs)·d)：每段槽位求和后拼接。"""
    out, o = [], 0
    for _, n in segs:
        out.append(E[..., o:o + n, :].sum(-2))
        o += n
    return torch.cat(out, dim=-1)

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
    # 策略输入 v3（缺省全关；每组单独开关，见 macro_features.SIDE_GROUPS）
    ahead_side: bool = False      # 前方首领（第二幕首领、第三幕第一只首领）
    normal_side: bool = False     # 本幕接下来 3 场小怪
    relic_side: bool = False      # 13 个遗物袋槽位（队首 / 进店前的 player 袋队尾，见 RELIC_BAG_SLOTS）
    evq_side: bool = False        # 本幕接下来 3 个问号房事件
    n_ancient: int = 0            # 下一幕先古之民（omni_ancient 表大小；0 = 没有这组）
    n_cand_ench: int = 0          # 候选牌附魔表大小（0 = 没有这条支路）
    n_cand_affl: int = 0          # 候选牌苦难表大小
    # 策略输入 v4（缺省全关；每组单独开关，见 V4_GROUPS）
    pk_map: bool = False          # 选路候选的预看（真实房型 / 问号房事件 / 货架 / 宝箱 / 遭遇）
    n_peek_room: int = 0          # peek_room 表大小（pk_map 组要）
    pk_rew: bool = False          # 战斗格的战后奖励
    pk_ev: bool = False           # 事件 / 休息处选项选完之后的变化
    pk_sel: bool = False          # 选牌候选选完之后的结果
    anc_opt: bool = False         # 接下来那位先古之民与 3 个选项
    deck_side: bool = False       # 牌组结构统计
    # 奖励界面的药水取舍（缺省关）
    potion_swap: bool = False
    n_a_kind_ext: int = 0         # 扩展种类表大小（1 + 药水取舍的动作种类数）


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
        if pcfg.n_cand_ench:                       # 注册在 v3 旁路组之前（升级时也先加它），参数顺序与升级一致
            self.add_cand_mods(pcfg.n_cand_ench, pcfg.n_cand_affl, zero=False)
        for g in SIDE_GROUPS:
            if self.side_on(g):
                self.add_side(g, zero=False, n_ancient=pcfg.n_ancient)
        for g in V4_GROUPS:
            if self.v4_on(g):
                self.add_v4(g, zero=False, n_peek_room=pcfg.n_peek_room)
        if pcfg.potion_swap:                       # 永远最后注册（优化器里单独一组，见 ppo_pilot.param_groups）
            self.add_potion_swap(pcfg.n_a_kind_ext, zero=False)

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

    def add_cand_mods(self, n_ench: int, n_affl: int, zero: bool = True):
        """候选牌的附魔 / 苦难嵌入（策略输入 v3）：两张小表各一个 Embedding，零初始化直接加到候选动作 token（RMSNorm 之前）。
        零初始化 → 升级后所有候选（带不带附魔）输出都逐位不变；直接相加，梯度 = token 处的梯度，不会卡在 0。"""
        d = self.ocfg.d_model
        self.pcfg.n_cand_ench, self.pcfg.n_cand_affl = int(n_ench), int(n_affl)
        self.a_ench_emb = nn.Embedding(n_ench, d, padding_idx=0)
        self.a_affl_emb = nn.Embedding(n_affl, d, padding_idx=0)
        if zero:
            nn.init.zeros_(self.a_ench_emb.weight)
            nn.init.zeros_(self.a_affl_emb.weight)

    def side_on(self, g: str) -> bool:
        return bool(self.pcfg.n_ancient) if g == "ancient" else bool(getattr(self.pcfg, g + "_side"))

    def add_side(self, g: str, zero: bool = True, n_ancient: int = 0):
        """策略输入 v3 的一组旁路（g ∈ SIDE_GROUPS）。zero=True：新权重全 0（升级用）。ancient 组要 n_ancient（omni_ancient 表大小）。"""
        d = self.ocfg.d_model
        if g == "ancient":
            if n_ancient < 2:
                raise ValueError("ancient 组要 omni_ancient 表大小 n_ancient")
            self.pcfg.n_ancient = int(n_ancient)
            self.ancient_emb = nn.Embedding(n_ancient, d, padding_idx=0)
            if zero:
                nn.init.zeros_(self.ancient_emb.weight)
            return
        setattr(self.pcfg, g + "_side", True)
        n = SIDE_GROUPS[g][1]
        if g == "evq":
            # 独立嵌入（每个槽位一段，共 n · n_a_event 行），不借 a_event 嵌入（见文件头）
            self.evq_emb = nn.Embedding(n * self.pcfg.n_a_event, d)
            if zero:
                nn.init.zeros_(self.evq_emb.weight)
            return
        m = nn.Linear(n * d, d, bias=False)
        if zero:
            nn.init.zeros_(m.weight)
        setattr(self, g + "_proj", m)

    def v4_on(self, g: str) -> bool:
        return bool(getattr(self.pcfg, "deck_side" if g == "deck" else g))

    def add_v4(self, g: str, zero: bool = True, n_peek_room: int = 0):
        """策略输入 v4 的一组支路（g ∈ V4_GROUPS）。zero=True：新权重全 0（升级用）。"""
        d = self.ocfg.d_model
        mods = []
        if g == "pk_map":
            if n_peek_room < 2:
                raise ValueError("pk_map 组要 peek_room 表大小 n_peek_room")
            self.pcfg.n_peek_room = int(n_peek_room)
            self.pk_room_emb = nn.Embedding(n_peek_room, d, padding_idx=0)
            self.pk_evt_emb = nn.Embedding(self.pcfg.n_a_event, d, padding_idx=0)
            self.pk_map_proj = nn.Linear(len(MAP_SEGS) * d, d, bias=False)
            self.pk_map_cont = nn.Linear(F_PKMAP, d, bias=False)
            mods = [self.pk_room_emb, self.pk_evt_emb, self.pk_map_proj, self.pk_map_cont]
        elif g == "pk_rew":
            self.pk_rew_proj = nn.Linear(len(REW_SEGS) * d, d, bias=False)
            self.pk_rew_cont = nn.Linear(F_PKREW, d, bias=False)
            mods = [self.pk_rew_proj, self.pk_rew_cont]
        elif g == "pk_ev":
            self.pk_ev_proj = nn.Linear(len(EV_SEGS) * d, d, bias=False)
            self.pk_ev_cont = nn.Linear(F_PKEV, d, bias=False)
            mods = [self.pk_ev_proj, self.pk_ev_cont]
        elif g == "pk_sel":
            if not self.pcfg.n_cand_ench:
                raise ValueError("pk_sel 组要 v3 的候选牌附魔表（n_cand_ench）")
            self.pk_sel_card = nn.Linear(d, d, bias=False)
            self.pk_sel_ench = nn.Embedding(self.pcfg.n_cand_ench, d, padding_idx=0)
            self.pk_sel_proj = nn.Linear(len(SEL_SEGS) * d, d, bias=False)
            self.pk_sel_cont = nn.Linear(F_PKSEL, d, bias=False)
            mods = [self.pk_sel_card, self.pk_sel_ench, self.pk_sel_proj, self.pk_sel_cont]
        elif g == "anc_opt":
            if not self.pcfg.n_ancient or not self.pcfg.n_a_optkey:
                raise ValueError("anc_opt 组要 omni_ancient 表（v3 ancient 组）与选项键表（v2）")
            self.anc_who_emb = nn.Embedding(self.pcfg.n_ancient, d, padding_idx=0)
            self.anc_opt_emb = nn.Embedding(self.pcfg.n_a_optkey, d, padding_idx=0)
            self.anc_rel_proj = nn.Linear(d, d, bias=False)
            mods = [self.anc_who_emb, self.anc_opt_emb, self.anc_rel_proj]
        elif g == "deck":
            self.deck_proj = nn.Linear(F_DECK, d, bias=False)
            mods = [self.deck_proj]
        else:
            raise ValueError(f"不认识的 v4 组 {g}")
        setattr(self.pcfg, "deck_side" if g == "deck" else g, True)
        if zero:
            for m in mods:
                nn.init.zeros_(m.weight)

    def add_potion_swap(self, n_ext: int, zero: bool = True):
        """奖励界面药水取舍的输入支路（见文件头）。zero=True：新权重全 0（升级用）。"""
        d = self.ocfg.d_model
        if n_ext < 2:
            raise ValueError("药水取舍要扩展种类表大小 n_ext（1 + 动作种类数）")
        self.pcfg.potion_swap, self.pcfg.n_a_kind_ext = True, int(n_ext)
        self.a_kind_ext = nn.Embedding(n_ext, d, padding_idx=0)
        self.ps_proj = nn.Linear(2 * d, d, bias=False)
        self.ps_cont = nn.Linear(F_PS, d, bias=False)
        if zero:
            for m in (self.a_kind_ext, self.ps_proj, self.ps_cont):
                nn.init.zeros_(m.weight)

    def _ent_segs(self, x, segs):
        """实体槽位 (…, S) → 段内求和拼接 (…, n_seg·d)；空槽位显式乘 0。"""
        E = self.enc.entity_emb(x) * (x > 0).unsqueeze(-1).to(self.enc.entity_emb.weight.dtype)
        return seg_sum(E, segs)

    def v4_action(self, b):
        """v4 加到候选动作 token 上的 (B, M, d)；没有开任何候选组时 None。"""
        x = None
        if self.pcfg.pk_map:
            r, ev = b["a_pkroom"], b["a_pkevt"]
            dt = self.pk_room_emb.weight.dtype
            x = (self.pk_room_emb(r) * (r > 0).unsqueeze(-1).to(dt) + self.pk_evt_emb(ev) * (ev > 0).unsqueeze(-1).to(dt)
                 + self.pk_map_proj(self._ent_segs(b["a_pkent"], MAP_SEGS)) + self.pk_map_cont(b["a_pkcont"]))
        if self.pcfg.pk_rew:
            v = self.pk_rew_proj(self._ent_segs(b["a_rwent"], REW_SEGS)) + self.pk_rew_cont(b["a_rwcont"])
            x = v if x is None else x + v
        if self.pcfg.pk_ev:
            v = self.pk_ev_proj(self._ent_segs(b["a_eoent"], EV_SEGS)) + self.pk_ev_cont(b["a_eocont"])
            x = v if x is None else x + v
        if self.pcfg.pk_sel:
            e = self.enc
            dt = self.pk_sel_card.weight.dtype
            t, en = b["a_slctok"], b["a_slench"]
            rc = (e.entity_emb(b["a_slcid"]) + e.card_type(b["a_slctype"]) + e.rarity(b["a_slcrar"]) + e.c_proj(b["a_slccont"]))
            v = (self.pk_sel_card(rc * (t > 0).unsqueeze(-1).to(dt)) + self.pk_sel_ench(en) * (en > 0).unsqueeze(-1).to(dt)
                 + self.pk_sel_proj(self._ent_segs(b["a_slent"], SEL_SEGS)) + self.pk_sel_cont(b["a_slcont"]))
            x = v if x is None else x + v
        return x

    def v4_state(self, b):
        """v4 加到 GLOBAL token 上的 (B, d)；没有开任何状态组时 None。"""
        g = None
        if self.pcfg.anc_opt:
            xa = b["x_ancopt"]
            dt = self.anc_who_emb.weight.dtype
            who, ok, rel = xa[:, 0], xa[:, 1:4], xa[:, 4:7]
            g = (self.anc_who_emb(who) * (who > 0).unsqueeze(-1).to(dt)
                 + (self.anc_opt_emb(ok) * (ok > 0).unsqueeze(-1).to(dt)).sum(1)
                 + self.anc_rel_proj((self.enc.entity_emb(rel) * (rel > 0).unsqueeze(-1).to(dt)).sum(1)))
        if self.pcfg.deck_side:
            v = self.deck_proj(b["x_deck"])
            g = v if g is None else g + v
        return g

    def side_vec(self, g: str, b):
        """一组旁路加到 GLOBAL token 上的 (B, d) 向量。"""
        x = b[SIDE_GROUPS[g][0]]                                     # (B, k)
        if g == "ancient":
            return self.ancient_emb(x[:, 0]) * (x[:, 0] > 0).unsqueeze(-1).to(self.ancient_emb.weight.dtype)
        if g == "evq":
            off = torch.arange(x.shape[1], device=x.device) * self.pcfg.n_a_event
            E = self.evq_emb(x + off) * (x > 0).unsqueeze(-1).to(self.evq_emb.weight.dtype)   # (B, 3, d)
            return E.sum(1)
        emb = self.enc.entity_emb
        proj = getattr(self, g + "_proj")
        # 空槽位（0）显式乘 0：不依赖嵌入第 0 行恰为 0（padding_idx 行在正常训练里一直是 0，这里只是兜底）
        E = emb(x) * (x > 0).unsqueeze(-1).to(proj.weight.dtype)  # (B, k, d)
        return proj(E.reshape(E.shape[0], -1))

    def freeze_encoder(self, on: bool = True):
        for p in self.enc.parameters():
            p.requires_grad_(not on)

    def action_tokens(self, b):
        e = self.enc
        isc = b["a_iscard"].unsqueeze(-1).to(self.a_proj.weight.dtype)
        card = e.card_type(b["a_ctype"]) + e.rarity(b["a_crar"]) + e.c_proj(b["a_ccont"])
        k = b["a_kind"]
        ext = None
        if self.pcfg.potion_swap:
            ext = k >= self.pcfg.n_a_kind                      # 药水取舍的种类：行号在原表之外，走扩展表
            k = torch.where(ext, torch.zeros_like(k), k)
        x = (self.a_kind(k) + e.entity_emb(b["a_ent"]) + self.a_meta(b["a_meta"]) + self.a_event(b["a_event"])
             + isc * card + self.a_proj(b["a_cont"]))
        if self.pcfg.ev_ent:
            isx = b["a_xiscard"].unsqueeze(-1).to(self.a_proj.weight.dtype)
            xc = e.card_type(b["a_xctype"]) + e.rarity(b["a_xcrar"]) + e.c_proj(b["a_xccont"])
            x = x + self.a_optkey(b["a_optkey"]) + self.ev_proj(e.entity_emb(b["a_xent"]) + isx * xc) + self.a_proj2(b["a_cont2"])
        if self.pcfg.n_cand_ench:
            dt = self.a_ench_emb.weight.dtype
            me, ma = b["a_cmench"], b["a_cmaffl"]
            x = x + (self.a_ench_emb(me) * (me > 0).unsqueeze(-1).to(dt) + self.a_affl_emb(ma) * (ma > 0).unsqueeze(-1).to(dt))
        v4 = self.v4_action(b)
        if v4 is not None:
            x = x + v4
        if ext is not None:
            x = x + self.potion_action(b, ext)
        return self.a_norm(x)

    def potion_action(self, b, ext):
        """药水取舍支路加到候选动作 token 上的 (B, M, d)；其它候选恰为 0。"""
        dt = self.a_kind_ext.weight.dtype
        ke = torch.where(ext, b["a_kind"] - self.pcfg.n_a_kind + 1, torch.zeros_like(b["a_kind"]))
        x = self.a_kind_ext(ke) * ext.unsqueeze(-1).to(dt)
        if "a_psent" in b:
            pe = b["a_psent"]
            E = self.enc.entity_emb(pe) * (pe > 0).unsqueeze(-1).to(dt)          # (B, M, 2, d)
            x = x + self.ps_proj(E.flatten(-2)) + self.ps_cont(b["a_pscont"])
        return x

    def elite_extra(self, b):
        """旁路加到 GLOBAL token 上的向量：精英旁路 + v3 各组旁路（按 SIDE_GROUPS 顺序相加；都没有时 None）。"""
        g = None
        if self.pcfg.elite_side:
            E = self.enc.entity_emb(b["x_elite"])                 # (B, 2, d)
            g = self.elite_proj(E.reshape(E.shape[0], -1))
        for k in SIDE_GROUPS:
            if self.side_on(k):
                v = self.side_vec(k, b)
                g = v if g is None else g + v
        v = self.v4_state(b)
        if v is not None:
            g = v if g is None else g + v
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
V3_PCFG_KEYS = ("ahead_side", "normal_side", "relic_side", "evq_side", "n_ancient", "n_cand_ench", "n_cand_affl")
V4_PCFG_KEYS = ("pk_map", "n_peek_room", "pk_rew", "pk_ev", "pk_sel", "anc_opt", "deck_side")
POTION_PCFG_KEYS = ("potion_swap", "n_a_kind_ext")
INPUT_PCFG_KEYS = V2_PCFG_KEYS + V3_PCFG_KEYS + V4_PCFG_KEYS + POTION_PCFG_KEYS   # 扩输入新增的 pcfg 字段（关着时不写进检查点）
POTION_MODULES = ("a_kind_ext", "ps_proj", "ps_cont")         # 药水取舍支路的模块名（优化器单独一组、热启动只训它们）


def save_policy(path: str, model: MacroPolicyNet, extra: dict | None = None):
    """关着的扩输入支路不写 pcfg 字段（v1 结构不写 v2 / v3 字段，v2 结构不写 v3 各组字段）：旧代码照样能读，导出的 json 与以前逐字相同。"""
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
