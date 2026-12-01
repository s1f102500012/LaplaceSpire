# 战斗代理模型 v1 的规格（数据管线与模型）（2026-12-01）

路线见 `route-search-first.md`。战斗代理模型用真求解器打出来的战斗日志训练，输入「开战时的牌组、遗物、药水、生命与遭遇」，预测胜负、掉血分布、逐槽用药、最大生命与金币的变化；它之后给整局束搜索与局外模型提供便宜的战力信号。本文是设计方（Gemini）对照战斗日志格式（`host/protocol.md` 第 7 节）与静态目录样例写的规格原文，前面是协调者的说明。代码放在 `python/laplace/data`、`models`、`train`、`eval`。

## 协调者的说明

- **状态**：规格已定，实现待做。训练用 PyTorch（Apple 芯片的 MPS）；本机是否已装、装哪个版本，要先确认——安装属于下载，需用户同意。
- **第一版不以定价为输入**（见 `step2-followup.md` 第 4 条）。
- **日志要补的字段**（规格第 2 节）：战斗日志顶层的领域（挡恐惧模式的训练，束搜索的实现任务正在补）；开战遗物带上层数与计数；开战牌组的每张牌带上永久成长值。后两项不挡流程冒烟，但应在正式采数据之前补上，否则那批数据缺特征。
- **规格自己标出、需要实现者核对的**：静态目录里关键词与动态变量类型的全集（建词表时打印分布，核对规格列的 10 个关键词、12 类变量有没有漏掉高频的）；各幕首领所在的层数。
- **数据的相关性**：束搜索的数据里同一颗种子有大量高度相似的战斗（同一场遭遇、牌组只差一张）。规格第 3.5 节给了按（模式、角色、种子）切分与降权的做法；验收时要另外确认验证集与训练集之间没有同种子的样本。
- **达标线与止损线**沿用 `route-search-first.md`：必须比「不看牌组与遗物」的对照模型把掉血误差压低 15%~20%；改善不到 10% 就按止损线处理。
- **流程冒烟**（规格第 5 节）只验证管线正确，不验证模型好坏：现有的几千场贪心策略日志里败局很少，测不出模型的真实水平。

## 规格原文

> 目标：在单机 Apple Silicon（MPS）上训练 3 成员轻量集成 Set Transformer，从单场战斗的进战局外状态预测 `laplace-kernel`（冷启动启发式定价下）的胜率、战后净掉血分布、逐槽用药概率及最大生命/金币变化，同时服务于束搜索初筛与后续局外模型。第一版**不以定价为输入**。

---

### 1. 代码位置、依赖与 MPS 避坑约束

#### 1.1 目录结构
| 路径 | 职责 |
|---|---|
| `python/laplace/data/catalog.py` | 读取 `catalog.json`（formatVersion=2），查卡/遗物/药水/遭遇静态特征 |
| `python/laplace/data/vocab.py` | 确定性词表构建、保存、加载与 `<UNK>` 回退 |
| `python/laplace/data/splits.py` | 按 `(game_mode, character, seed)` 切分与束搜索簇去重/降权 |
| `python/laplace/data/combat_dataset.py` | `*.combat.jsonl` 解析、过滤、张量打包（定长分桶 pad） |
| `python/laplace/models/combat_oracle.py` | `CombatOracleNet`（主模型）与 `CombatOracleEnsemble`（3 成员推理封装） |
| `python/laplace/models/combat_baseline.py` | `GlobalOnlyBaseline`（无牌组/遗物对照模型） |
| `python/laplace/train/losses.py` | HL-Gauss 软交叉熵、多任务掩码加权损失、温度缩放 |
| `python/laplace/train/train_combat_oracle.py` | 单成员 / 3 集成训练入口（含 `--smoke` 流程冒烟与过拟合单批检查） |
| `python/laplace/eval/calibration.py` | 10 桶 + 高置信细桶可靠性曲线、ECE、AUROC（纯 numpy `float64`） |
| `python/laplace/eval/eval_combat_oracle.py` | 分层评测报表（JSON + Markdown）与达标/止损线判定 |

#### 1.2 依赖与 Apple MPS 约束
- 依赖：Python 3.11+ 标准库、`numpy`、**`torch >= 2.4`（推荐 `2.5+`）**；训练设备 `mps`（支持 `--device cpu` 兜底）。
- **MPS 上必须避开的算子与写法**：
  1. **严禁 `torch.nested`（jagged tensor）与 `nn.TransformerEncoderLayer` 默认嵌套快路径**：一律手写 30 行 `PreLNTransformerBlock`，使用普通 padded batch（长度补齐到 8 的倍数）+ `F.scaled_dot_product_attention`；
  2. **严禁 `torch.compile`**：1.8M 参数小网在 MPS eager 模式下 20 万样本 1 epoch 仅数秒，不冒 Inductor MPS 反向 NaN 风险；
  3. **严禁 `torch.float64`**：MPS 不支持双精度，张量一律 `float32 / int64 / bool`；AUROC/ECE 在 CPU `numpy.float64` 中算；
  4. **避免变长 `scatter_add_` / `index_add_`**：全局汇聚用 `masked_mean`；药水槽固定占序列前段位置 `1..5`，药水头直接切片 `h[:, 1:6]`，零 scatter。

---

### 2. 需要日志补充的字段（与暂缺时的降级）

核对 `tools/laplace-host/ShellCombat.cs` 现状，以下字段当前 `*.combat.jsonl` 尚未包含：

| 字段 | 优先级 | 现状与建议改法 | 暂缺时的 v1 降级 |
|---|---|---|---|
| 顶层 **`dominion`** | **必补（阻塞 Dread 训练）** | `ShellFight` 未写（仅在 `observation.run.dominion` 里有）；建议顶层加 `["dominion"] = rs.Dominion?.Id.Entry`（首领战/标准模式为 `null`） | 仅训练 A10 时填 `null`；Dread 数据必须补齐后再训 |
| `start.relics` 的 **`stack` / 计数** | 建议补（不阻塞冒烟） | 当前 `DeckSummary` 只写遗物 ID 字符串数组；建议改为 `[{id, stack, counter?}]`（解析器同时兼容旧字符串数组） | 字符串形式按 `stack=1, counter=0` 处理 |
| `start.deck[i]` 的 **`growth`（持久成长值）** | 建议补（不阻塞冒烟） | 当前为 `CardJson`（无私有成长字段如遗传算法格挡、仪式匕首伤害）；建议补可选数值 `growth`（无则 `null`） | 缺省填 `0.0` |

---

### 3. 数据管线：过滤、特征映射、词表与切分

#### 3.1 样本过滤规则
逐行读取 `*.combat.jsonl`（兼容贪心跑局日志与束搜索归集的 `combats.jsonl`），丢弃满足任一条件的记录：
1. `abort != None` 或 `divergence == True` 或 `terminal_summary_ok == False`；
2. `live_won` 不是布尔值，或 `live_won == True` 时缺少 `afterPostCombat.hp` / `afterPostCombat.maxHp`；
3. `start.maxHp <= 0` 或 `len(start.deck) == 0`。

#### 3.2 词表与 OOV 策略
- **确定性建表**：从 `catalog.json` 按字母序建表并保存为 `vocab.json`（随 checkpoint 一起存档）：
  - 小枚举各自建表（均留 `0 = <PAD>`, `1 = <UNK>`）：`character`、`game_mode`、`dominion`（`None` 映射为 0）、`room_type`、`encounter_class`、`card_type`、`rarity`；
  - 共享实体表 `entity_vocab`（`0 = <PAD>`, `1 = <UNK>`）：依次收入 `catalog` 中排序后的全部 `cards`、`relics`、`potions`、`encounters`，再加上训练集中出现的 `enchantment.id`、`affliction.id`（按字母序，前缀防重名如 `CARD:BASH`, `RELIC:VAJRA`, `POT:FIRE_POTION`, `ENC:NIBBIT`, `ENCH:...`, `AFFL:...`）。
- **OOV 处理**：推理或验证遇到未见 ID → 映射到 `<UNK> = 1` 并计数告警，**不报错**；训练时对 `DECK_CARD / RELIC / POTION` 的 `entity_id` 施加 **1% 随机 `<UNK>` 掩码**，迫使 `<UNK>` 学会依赖静态连续特征。

#### 3.3 精确张量映射表（来源：`combat.jsonl` + `catalog.json` v2）

每个样本拼成一条定长 padded 序列：`[GLOBAL (pos 0), POTION_0..4 (pos 1..5), DECK_CARD (pos 6..6+Nd-1), RELIC (pos 6+Nd..6+Nd+Nr-1)]`（最大长度 `L_max = 128`，超长截断多余普通牌并告警）。

##### (A) `GLOBAL`（pos 0，离散嵌入相加 + 连续投影 `F_global = 19`）
| 类别 | 特征 | 来源字段 | 归一化 / 缺失处理 |
|---|---|---|---|
| 离散 | `character`, `game_mode`, `dominion`, `encounter`, `room_type`, `encounter_class` | 顶层同名字段（`encounter` 查 `entity_vocab`） | `dominion == None → 0`；未见 → `<UNK>` |
| 连续 (13) | `act`, `floor`, `act_floor`, `ascension`, `hp_frac`, `hp`, `maxHp`, `gold`, `n_deck`, `n_relics`, `n_potions`, `n_empty_pots`, `is_event_combat` | `act/3`, `floor/55`, `act_floor/18`, `ascension/10`, `start.hp/max(1,start.maxHp)`, `start.hp/100`, `start.maxHp/100`, `min(start.gold,1000)/300`, `len(start.deck)/30`, `len(start.relics)/15`, `non_null(start_potion_slots)/5`, `null_cnt(start_potion_slots)/5`, `float(parent_room != None)` | 缺失置 `0.0`；`hp_frac` 夹 `[0, 1.5]` |
| 多热 (6) | `next_room_types` | 顶层 `next_room_types` 数组，6 维依次为 `[Monster, Elite, Boss, Shop, RestSite, Unknown]` | **训练时以 30% 概率整段置 0**（对齐“未来尚未发生战斗”无此字段的推理输入） |

##### (B) `POTION`（pos 1..5，固定 5 个槽位，空槽 `valid_mask = False`）
| 类别 | 特征 | 来源字段 | 归一化 / 缺失处理 |
|---|---|---|---|
| 离散 | `entity_id`, `rarity`, `slot_idx` | `start_potion_slots[s]`（优先取顶层，缺失回退 `start.potionSlots[s]`），联表 `catalog.potions[id].rarity`，`s ∈ 0..4` | 空槽 `id=0, valid=False` |
| 连续 (2) | `main_var`, `has_vars` | `catalog.potions[id].vars` 中首个数值 `v / 20.0`；是否有 vars（0/1） | `potionsWithoutVars` 置 `0.0` |

##### (C) `DECK_CARD`（`start.deck` 每张 1 token，联表 `catalog.cards[id]`，连续 `F_card = 31`）
查表规则：若 `c["upgrades"] > 0` 且 `meta["upgrades"]` 非空，取 `u = meta["upgrades"][min(c["upgrades"], len(meta["upgrades"])) - 1]` 的 `cost / starCost / keywords / vars`；否则取 `meta` 基础字段。

| 类别 | 特征 | 来源字段 | 归一化 / 缺失处理 |
|---|---|---|---|
| 离散 | `entity_id`, `card_type`, `rarity`, `enchant_id`, `afflict_id` | `c.id`, `c.type`, `c.rarity`, `c.enchantment.id`, `c.affliction` | `enchant/afflict` 为 `None → 0` |
| 费用 (5) | `is_x_cost`, `is_unplayable`, `energy_cost`, `has_star_cost`, `star_cost` | `cost == "X"`, `cost == "-1"` 或 keywords 含 `Unplayable`, `int(cost)/4`（非数字置 0）, `starCost != None`, `int(starCost)/4` | 缺失置 `0.0` |
| 关键词 (10) | 10 维 multi-hot | 拆 `keywords` 逗号串，顺序：`[Exhaust, Ethereal, Innate, Retain, Sly, Eternal, Unplayable, Autoplay, RetainOneTurn, MultiHit]`¹ | 未命中为 `0.0` |
| 动态变量 (12) | 按 `vars[k].t` 聚合求和 | 顺序：`[DamageVar/20, BlockVar/20, CardsVar/5, EnergyVar/3, RepeatVar/5, HealVar/20, MaxHpVar/10, GoldVar/50, SummonVar/10, StarsVar/5, ForgeVar/10, sum(t.startswith("PowerVar:"))/10]` | `CalculatedDamageVar` 归入第 1 维；缺失置 `0.0`；夹 `[-5, 10]` |
| 实例态 (4) | `upgrades`, `enchant_amt`, `afflict_amt`, `growth` | `min(c.upgrades,5)/5`, `(c.enchantment.amount or 0)/5`, `0.0`（若日志无苦难层数）, `(c.growth or 0)/20` | 缺失置 `0.0` |

> ¹ 10 个关键词表在首次建词表时从全量 `catalog.json` 统计出现频率最高的 10 个实际关键字名写入 `vocab.json`，避免手写错名。

##### (D) `RELIC`（`start.relics` 每件 1 token，联表 `catalog.relics[id]`，连续 `F_relic = 4`）
| 类别 | 特征 | 来源字段 | 归一化 / 缺失处理 |
|---|---|---|---|
| 离散 | `entity_id`, `rarity` | `r`（兼容字符串或 `{id, stack, counter}`），联表 `catalog.relics[id].rarity` | 未见 → `<UNK>` |
| 连续 (4) | `stack`, `counter`, `main_var`, `has_vars` | `min(stack,5)/5`, `min(counter,20)/10`, `vars` 首个数值 `/10.0`, `float(bool(vars))` | 缺失置 `0.0` |

#### 3.4 监督标签定义
| 标签 | 计算方式 | 生效条件 |
|---|---|---|
| `y_win` | `1.0 if live_won else 0.0` | 全部合法样本 |
| `y_hp_delta` | `clip((start.hp - afterPostCombat.hp) / max(1, start.maxHp), -0.20, 1.00)` | 仅 `live_won == True` |
| `y_pot_used[0..4]` | `[1.0 if v is True else 0.0 for v in potions_used]`；掩码 `m_pot[s] = (start_potion_slots[s] != None)` | 仅 `live_won == True` |
| `y_max_hp_delta` | `(afterPostCombat.maxHp - start.maxHp) / 5.0` | 仅 `live_won == True` |
| `y_gold_delta` | `(afterPostCombat.gold - start.gold) / 50.0` | 仅 `live_won == True` |

#### 3.5 数据切分与束搜索高度相关样本的防主导/防泄漏
1. **零泄漏切分**：
   - 先硬剔除全部固定留出评测种子（如 200 颗 A10 + 留出 Dread 种子），永远不进入数据集；
   - 对其余样本按 `group_key = sha256(f"{game_mode}:{character}:{seed}")` 取前 4 字节 `% 100`：**`0..84` 训练、`85..94` 验证、`95..99` 测试**。同一颗种子在束搜索产生的所有分支必在同一侧，绝不跨集污染。
2. **束搜索同源相关性抑制（训练/验证双保险）**：
   - **精确去重**：同一 `cluster = (game_mode, character, seed, act, encounter)` 内，若两条记录的 `(start.hp, start.maxHp, deck_multiset, relic_set, start_potion_slots)` 完全相同，只留 `combat_id` 最小 1 条；
   - **每桶上限抽样（`K_max = 4`）**：若去重后同一 `cluster` 仍有 `m > 4` 条（如束搜索牌组只差 1 张牌的多分支），确定性保留最多 4 条：**优先保留 1 条败局（若有），其余按 `y_hp_delta` 分位均匀选满 4 条**；
   - **簇反比样本权重**：每条保留样本赋权 `w_i = 1.0 / math.sqrt(m_kept)`（比 `1/m` 柔和，既防单颗种子刷屏，又保留同种子“差 1 张牌”的珍贵局部反事实梯度）；
   - **验证集双口径**：验证报表同时输出 `raw`（样本均权）与 `cluster_weighted`（每 `cluster` 总权 = 1），**早停与达标判定一律以 `cluster_weighted` 为准**。

---

### 4. 模型结构、损失函数、集成与对照基线

#### 4.1 主模型 `CombatOracleNet`（单成员 ~1.7M 参数）
```python
# 核心超参（单成员；全部标准 float32 / MPS 友好算子）
d_model = 128; n_layers = 3; n_heads = 4; d_ff = 384; dropout = 0.05
n_hp_bins = 41  # 边界 linspace(-0.20, 1.00, 42)，桶宽 0.03，中心 centers[41]

# 1. 输入嵌入（4 组各自投影到 d_model=128 + token_type_emb(4) + RMSNorm）
#    x: [B, L, 128], valid_mask: [B, L] (True = 有效 token)
#    attn_mask = valid_mask[:, None, None, :]  # [B, 1, 1, L] bool (PyTorch SDPA: True = 可见)
# 2. 3 层 PreLNTransformerBlock:
#    h = h + o_proj(SDPA(q, k, v, attn_mask=attn_mask))   # q,k,v = linear(RMSNorm(h))
#    h = h + w_down(F.silu(w_gate(RMSNorm(h))) * w_up(RMSNorm(h)))   # SwiGLU
# 3. 汇聚与 5 个输出头:
#    h = final_rms_norm(h)
#    z = cat([h[:, 0], masked_mean(h, valid_mask)], dim=-1)          # [B, 256]
#    win_logit   = MLP(256 -> 128 -> 1)(z).squeeze(-1)               # [B]
#    hp_logits   = MLP(256 -> 128 -> 41)(z)                          # [B, 41]
#    pot_in      = cat([h[:, 1:6], z[:, None, :].expand(-1, 5, -1)], dim=-1)  # [B, 5, 384]
#    pot_logits  = MLP(384 -> 128 -> 1)(pot_in).squeeze(-1)          # [B, 5]
#    maxhp_pred  = MLP(256 -> 64 -> 1)(z).squeeze(-1)                # [B]
#    gold_pred   = MLP(256 -> 64 -> 1)(z).squeeze(-1)                # [B]
```

#### 4.2 多任务损失与权重
- `L_hp` 采用 **HL-Gauss 软标签交叉熵**（`sigma = 0.75 * 0.03 = 0.0225`，用 `torch.erf` 在边界 `edges[42]` 上求各桶概率并归一）。
- 样本总损失（按样本权重 `w_i` 加权求平均，`m_win = y_win`）：
  - `L_i = 2.0 * BCE(win_logit, y_win) + m_win * (1.0 * HLGaussCE(hp_logits, y_hp_delta) + 1.0 * MaskedBCE(pot_logits, y_pot_used, m_pot) + 0.3 * Huber(maxhp_pred, y_max_hp_delta) + 0.2 * Huber(gold_pred, y_gold_delta))`
  - **注意**：`BCE(win_logit, y_win)` 不设 `pos_weight`（保原始概率校准）；不平衡通过束搜索败局样本与多风格采样自然缓解。

#### 4.3 3 成员集成、训练超参与早停
- **3 成员集成**：同一切分下分别用种子 `101 / 202 / 303` 独立初始化并打乱训练（成员各自对训练集按不同种子做 90% 无放回子采样增加多样性），保存为 `member_0.pt / member_1.pt / member_2.pt` + 共享 `vocab.json`。
- **训练超参**：`AdamW(lr=1e-3, weight_decay=1e-2)`，线性 warmup 前 5% steps → 余弦退火至 `1e-5`；`grad_clip = 1.0`；`batch_size = 256`（样本 `< 10,000` 时自动降为 `64`）；`max_epochs = 30`。
- **早停与校准**：每 epoch 在验证集算 `cluster_weighted` 的 `val_loss_total`；`patience = 5`，保留最低 `val_loss_total` 权重；训练结束后在验证集上用 L-BFGS / 网格搜索拟合 1 个标量温度 `T_win ∈ [0.5, 3.0]` 最小化 NLL，存进 checkpoint（推理时 `sigmoid(win_logit / T_win)`）。

#### 4.4 对照基线模型 `GlobalOnlyBaseline`
- **目的**：证明 `CombatOracleNet` 真的学到了牌组与遗物协同，而非只背了遭遇难度与当前血量。
- **结构**：输入**仅取 `GLOBAL` 的离散嵌入之和 + 19 维连续特征**（完全不看 `DECK_CARD / RELIC / POTION` token，但仍保留 `GLOBAL` 里的 `n_deck / n_relics / n_potions` 标量）→ 2 层 `MLP(in_dim → 128 → 128, SiLU, RMSNorm)` → 接与主模型完全相同的 5 个输出头（`pot_logits` 直接 `Linear(128, 5)`）。
- 使用完全相同的切分、损失、超参、早停与评测报表脚本，单成员训练即可。

---

### 5. 极小数据量下的“流程冒烟”配置与通过标准

适用于手头只有几百～几千场贪心战斗日志（败局极少）的冷启动管线验证：

- **最小配置（`--smoke`）**：`d_model = 64`, `n_layers = 2`, `n_heads = 4`, `d_ff = 192`, `batch_size = 64`, `epochs = 5`, `members = 2`（验证集成路径）, `device = mps`；同步跑 5 epoch `GlobalOnlyBaseline`（M6 MPS 总计 `< 60 秒`）。
- **通过标准（只验管线正确，不看精度）**：
  1. **零 NaN / Inf**：所有 5 项 loss、梯度范数与验证输出全程有限；
  2. **切分零泄漏**：断言 `train_groups ∩ val_groups == ∅` 且 `train_groups ∩ test_groups == ∅`；
  3. **单批过拟合测试**：固定 64 条样本训 100 步，总损失下降 **≥ 80%**（证实特征→模型→反传链路正确）；
  4. **保存/重载逐位一致**：重载后同批推理最大绝对误差 `< 1e-5`；
  5. **空桶/全胜容错**：验证分桶出现全胜（0 败局）时 AUROC 优雅记为 `null` / `N/A` 不崩溃，JSON + Markdown 报表与 `predict_batch` 推理接口全程跑通。

---

### 6. 评测报表格式、校准曲线与判定线

#### 6.1 分层报表（`eval_report.json` + `eval_report.md`）
输出 1 张总表（`raw` 与 `cluster_weighted` 两行）+ 4 张分层表（均按 `cluster_weighted`）：① 按 `encounter_class`（`weak / normal / elite / boss`）；② 按 `game_mode`（`Standard / Dread`）；③ 按 `character`（6 角色）；④ 按 `act`（`1 / 2 / 3`）。

每行固定列：
`| 分组 | n_samples | n_clusters | win_rate | auroc_win | brier_win | ece_win | hp_mae(点数) | hp_p90_err | pot_auroc | pot_ece | baseline_hp_mae | mae_gain% |`
*(注：`hp_mae` 统一还原回实际血量点数 `|pred_frac - true_frac| * start.maxHp`，便于直观读数。)*

#### 6.2 校准曲线与 ECE 计算
- 主校准：将 `p_win` 等宽分 **10 桶** `[0.0, 0.1), ..., [0.9, 1.0]`，另附高置信细分 2 桶 `[0.95, 0.99)` 与 `[0.99, 1.0]`；
- 按簇权重计算每桶加权平均预测 $\bar{p}_b$、加权实际胜率 $\bar{y}_b$、有效权重 $W_b$，总 $\text{ECE} = \sum_b \frac{W_b}{\sum W} |\bar{p}_b - \bar{y}_b|$，各桶明细写入 JSON 供画可靠性曲线。

#### 6.3 达标线与止损线（在 ~10 万+ 场正式训练的留出验证集上）
| 维度 | 达标线（通过 M1） | 止损线（触发排查或换路） |
|---|---|---|
| 胜负区分与校准 | 全量 `auroc_win ≥ 0.93`、`ece_win ≤ 0.03` | 精英/首领 `auroc_win < 0.85` |
| 胜场 ΔHP MAE | 普通战 `≤ 3.5 HP`（Dread `≤ 4.0`）；精英/首领 `≤ 6.5 HP`（Dread `≤ 7.0`） | 精英/首领 `hp_mae > 10.0 HP` |
| 药水预测 | `pot_auroc ≥ 0.88`、`pot_ece ≤ 0.04` | — |
| 相对全局基线增益 | 总体 `mae_gain% ≥ +15%` | `mae_gain% < +10%`（先查特征接线，无误则放弃独立战斗代理、转端到端局外价值网） |

---

### 7. 推理接口与“尚未发生的战斗”缺失字段补全

#### 7.1 调用形式（给 `macro-beam v1` 与 `laplace-oracle` 使用）
```python
@dataclass
class CombatQuery:
    obs: dict                         # 局外 observation（来自 protocol.md §4.1）
    encounter: str                    # 目标遭遇 ID（如来自 obs["omniscient"]["acts"][act-1]）
    target_act: int | None = None     # 缺省 obs["run"]["act"]
    target_floor: int | None = None   # 缺省按规则推算
    room_type: str | None = None      # 缺省查 catalog["encounters"][encounter]["roomType"]
    override_hp: int | None = None    # 可选：评估远期首领时传参考血量（如 int(0.8*maxHp)）
    override_deck: list[dict] | None = None
    override_relics: list[dict] | None = None
    override_potions: list[str | None] | None = None

@dataclass
class CombatPrediction:
    p_win: float                      # 3 成员均值（经温度缩放）
    p_win_std: float                  # 3 成员间标准差（认知不确定度，OOD 检测）
    p_win_min: float                  # 3 成员最小值（保守门控用）
    hp_loss_mean: float               # 期望净掉血（实际血量点数，负值 = 战后净回血）
    hp_loss_epistemic_std: float      # 3 成员预测均值间的标准差（点数）
    hp_loss_aleatoric_std: float      # 平均 41 桶分布内部标准差（点数）
    hp_loss_probs: list[float]        # 41 桶概率分布（3 成员平均）
    potion_used_probs: list[float | None]   # 与 potionSlots 等长，空槽 None
    potion_used_std: list[float | None]
    max_hp_delta: float               # 期望 MaxHP 净变化（点数）
    gold_delta: float                 # 期望金币净变化（点数）

# 批量推理（单次 MPS 前向处理整个束/前瞻候选批）
preds: list[CombatPrediction] = ensemble.predict_batch(queries: list[CombatQuery])
```

#### 7.2 预测“尚未发生的战斗”时缺失字段的补全规则
| 缺失/未定字段 | 补全规则 |
|---|---|
| `room_type` / `encounter_class` | 查 `catalog["encounters"][encounter]`：`roomType == "Boss" → "boss"`、`"Elite" → "elite"`，否则按 `isWeak` 取 `"weak"` 或 `"normal"` |
| `dominion` | 若 `obs["run"]["gameMode"] != "Dread"` 或 `room_type == "Boss"` → `None`；否则取 `obs["omniscient"]["dominions"][target_act - 1]` |
| `floor` / `act_floor` | 未显式传时：同幕非首领战用 `obs["run"]["floor"] + 1`、`act_floor + 1`；首领战统一用 `target_act * 17`、`act_floor = 17` |
| `parent_room` | 恒填 `None`（非事件战） |
| `next_room_types` | 未知时填**全 0**（训练期 30% 随机全零掩码已消除分布偏移；若在地图上查询紧邻某格，可填入该格 `children` 的房型） |
| 跨幕额外进阶之灾（Dread） | 若 `gameMode == "Dread"` 且 `target_act > obs["run"]["act"]`，自动在输入牌组临时追加 `target_act - obs["run"]["act"]` 张 `ASCENDERS_BANE` |

---

### 8. 标明留给你核对的不确定项

1. **当前环境 PyTorch 版本**：请确认本机 Python 环境是否已装 `torch >= 2.4` 且 `torch.backends.mps.is_available() == True`；若暂未装，请记录实际安装的 `torch` 版本与 MPS 基础前向/反传自检结果。
2. **`combat.jsonl` 里的 `dominion` 与 `start.relics` 形态**：第 2 节指出 `dominion` 当前未写入 `combat.jsonl` 顶层、且 `start.relics` 是字符串数组（无 `stack`/`counter`），请核对是否在开跑 120 局/Dread 正式采集前把 `dominion` 补上（其余两项可先用降级，也可顺手补）。
3. **跨幕总层数 `target_act * 17` 的估算**：不同幕实际房间数可能是 16–18 层，对 `floor / 55` 影响极小；若各幕准确首领层号已知，直接替换成对应幕准确值即可。
4. **`catalog.json` 中 `keywords` 与 `vars.*.t` 的实际全集**：建词表脚本首次读取全量 `catalog.json` 时，请顺手打印 Top-15 `keywords` 与 Top-20 `vars.*.t` 分布，核对第 3.3 节 (C) 列出的 10 个关键词和 12 类动态变量是否漏掉了某个核心高频类型（例如毒/灾厄/充能球/箭矢专用 Var 类名）。
