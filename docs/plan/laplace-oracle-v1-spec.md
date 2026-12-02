# 规格 3：局外规划模型 laplace-oracle v1 与神经引导的 macro-beam v1

设计方（Gemini）2026-12-02 早晨给出的全文，原样收录；写作背景与协调者的保留见 `route-followup-5.md`。文中的达标线是设计目标，尚无数据支撑。还没有开始实现。

### 4. 规格 3：局外规划模型 `laplace-oracle v1` 与神经引导 `macro-beam v1`

> 约定：所有观测、界面、动作键、静态目录字段以 `docs/host/protocol.md` 与 `catalog.json` v2 为准；训练环境为本机 Apple Silicon MPS（PyTorch 2.13、`float32`），推理仅依赖标准库 + numpy + torch。

#### 4.1 代码布局与模块边界
| 路径 | 职责 |
|---|---|
| `python/laplace/models/macro_features.py` | **训练与推理共用**的纯函数特征器：`observation` + `legal_actions` + `peek` + `Catalog`（+ 可选 `CombatOracleEnsemble`）→ 状态张量与候选动作张量 |
| `python/laplace/data/macro_dataset.py` | 从整局 `*.macro.jsonl`（束搜索 + 贪心）与双策略续跑产物导出两类样本（价值轨迹样本、决策排序样本）；按 `(mode, seed)` 哈希切分（复用 `splits.py` 规则与零种子泄漏断言） |
| `python/laplace/models/macro_oracle.py` | `MacroOracleNet`（Set-State Encoder + Action Cross-Attention Scorer + 双头输出）与 `MacroOracleEnsemble`（`score_state` / `rank_actions` / `predict_batch`） |
| `python/laplace/train/train_macro_oracle.py` | 联合训练（价值头 + 策略/排序头）、早停、温度缩放、`--smoke` 冒烟检查 |
| `python/laplace/eval/eval_macro_oracle.py` | 离线分层报表（按幕 / 界面类别 / 模式：价值 AUROC·ECE·对比 `V_0`；策略成对准确率·Top-1·对比手工启发式） |
| `python/laplace/search/beam_v1.py` | 神经引导 `macro-beam v1`（替换 `V_0` 与房内/地图启发式排序；复用 `expand.py` / `cache.py` / `host_client`） |

**MPS 算子约束**同规格 2：全 `float32`，手写 RMSNorm / SwiGLU / Pre-LN + `F.scaled_dot_product_attention`（显式 bool mask，序列按 8 的倍数补齐），不用 `nn.TransformerEncoderLayer` 嵌套张量、`float64`、`scatter_reduce`。

---

#### 4.2 决策点范围与琐碎步直通
以下界面/动作**不进策略头训练，也不在推理时调用策略头**（直接走确定性规则），避免模型浪费容量：
- 合法动作数 `≤ 1` 的步（包括 `treasure:open`、`combat:solve`、`rest:leave` 唯一可选时）；
- `rewards` 界面里的纯领奖动作（金币、遗物、非满槽药水、卡牌按钮打开）；仅在出现「丢药水 vs 跳过」或「跳过未领项直接 `reward:proceed`」且存在多选分歧时进模型；
- `crystal_sphere` 小游戏（沿用现有确定性规则）；
- `card_select` 的逐张多选（`add` / `confirm`）：每一步对剩余未选牌打分选出下一张，选满自动 `confirm`。

核心决策界面（策略头重点）：`map`、`card_reward`、`card_select`、`shop`、`fake_merchant`、`rest_site`、`event`、`treasure`（多遗物/跳过）、`choose_bundle`。

---

#### 4.3 输入特征规格（状态 + 候选动作）

词表复用 `CombatOracleNet` 的 `vocab.py` 共享实体表（`0=<PAD>`, `1=<UNK>`），新增 `screen_kind`（12 类）、`action_type`（26 类）、`card_select_ctx`（8 类）、`room_type`（9 类）、`slot_type`（8 类）五张小枚举表，与 `catalog.json` v2 一起固化进 `macro_vocab.json`。

##### (1) 状态序列 `H_state`（无位置编码 Set Transformer，与规格 2 同源）
1. **`GLOBAL` token（1 个）**：
   - 嵌入相加：`character` + `game_mode` + `screen_kind` + `act_dominion` + `curr_act_boss` + `final_boss`（`acts[2].secondBoss or acts[2].boss`）。
   - 连续特征 `F_macro_global`（36 维，全部裁剪到合理区间）：
     - 玩家基础（16 维）：`hp / max_hp`、`hp / 100`、`max_hp / 100`、`gold / 300`、`act / 3`、`floor / 50`、`act_floor / 17`、`floors_to_act_boss / 17`（查 `catalog.BOSS_FLOOR`）、`deck_size / 40`、`upgraded_frac`、`attack_frac`、`skill_frac`、`power_frac`、`curse_or_status_cnt / 5`、`avg_cost / 3`、`ascension / 10`。
     - 资源与模式（6 维）：`potion_cnt / 5`、`empty_potion_slots / 5`、`relic_cnt / 25`、`is_dread`、`has_second_boss`、`in_combat_card_select`。
     - 当前幕地图可达子图摘要（5 维，纯图论 BFS，从当前坐标到本幕首领）：`reachable_elites / 5`、`reachable_rests / 5`、`reachable_shops / 4`、`reachable_events / 8`、`min_combats_to_boss / 12`。
     - **可选 `CombatOracleNet` 威胁压力特征（9 维，`--use-combat-features` 控制，关时全 0）**：`has_combat_oracle`（0/1），加当前牌组面对「本幕下一只未打精英（`omniscient.acts[act-1].elites` 指针处）」与「本幕首领」的 `(p_win, E[hp_loss]/max_hp, p_win_std, is_valid)` 各 4 维。
     - **泄漏硬约束**：训练时若开启 `--use-combat-features`，所用 `CombatOracleEnsemble` 必须基于**完全相同的 `(mode, seed)` 切分**训练，严禁 `laplace-oracle` 的验证/测试种子出现在 `CombatOracleNet` 的训练集里。
2. **`POTION` tokens（固定 5 个）**：同规格 2（槽位有效标记 + 药水实体嵌入 + 稀有度 + 变量摘要）。
3. **`CARD` tokens（最多 64 张，超长按顺序截断并告警）**：完全复用规格 2 的 `F_card`（37 维：费用/类型/稀有度/升级次数/关键字/18 组动态变量/附魔与永久成长 `growth`）+ 共享实体嵌入。
4. **`RELIC` tokens（最多 40 件）**：共享实体嵌入 + 稀有度 + `log1p(stack)` + `counter / 10` + `has_counter`。
5. **`OMNI_UPCOMING` tokens（最多 6 个）**：全知未来关键实体——本幕接下来 2 个未打精英 ID、本幕首领 ID、第三幕首领与第二首领 ID、以及恐惧模式下一幕/最终幕领域 ID（各自加 `slot_type` 嵌入）。

##### (2) 候选动作序列 `U_actions`（长度 `K = len(legal_actions)`，每步动态长度）
每个候选动作 $a_i$ 由「**动作类型嵌入 + 主/副实体嵌入 + 固定 48 维动作连续特征 `F_action`**」线性投影到 `d_model`：

| 动作类 | 实体嵌入（主 / 副） | `F_action` 关键连续特征 |
|---|---|---|
| 选牌 / 商店买牌 / 删牌 / 升级 (`card_reward` / `shop` / `card_select`) | 目标牌 ID / 0 | 目标牌 `F_card`（37 维；若是升级动作则填 `F_card(upgraded) - F_card(cur)` 的增量）+ `price / 300` + `price / max(1, gold)` + `copies_in_deck / 4` + `card_select_ctx` |
| 买遗物 / 宝箱遗物 / 假商人 | 目标遗物 ID / 0 | 遗物稀有度 + `price / 300` + `price / max(1, gold)` + `relic_vars` 摘要 |
| 买药水 / 丢药水 | 目标药水 ID / 0 | 药水稀有度 + `price / 300` + `empty_potion_slots / 5` |
| 地图格 (`map:x,y`) | 遭遇或事件 ID / 宝箱遗物 ID（由 `peek nodes` 得，无则 0） | 房型 one-hot（9 维）+ `has_peek` + 遭遇类别 + **从该格到首领的可达图前瞻 6 维**（最大精英数、休息数、商店数、问号数、最小战斗数、出度）+ 若 `peek` 含商店/奖励则附「可买起件数 / 奖励稀有牌标记」+（若开 `CombatOracleNet` 且为战斗房）该战 `(p_win, E[hp_loss]/max_hp)` |
| 事件选项 (`event:idx:...`) | 事件 ID / `peek` 得到的获牌或获遗物 ID | `has_peek` + `peek event_options` 差量：`Δhp / max_hp`、`Δmax_hp / 100`、`Δgold / 300`、`Δdeck_size / 5`、`Δrelic_cnt`、`Δpotion_cnt`、`triggers_combat`、`leaves_event`、`option_index / 6` |
| 休息处 (`rest:...`) | 0 / 0 | `is_heal`、`heal_amt / max_hp`、`post_heal_hp_frac`、`is_smith`、`upgradable_cnt / 20`、`is_other` |
| 三选一卡包 (`bundle:pick:idx`) | 0 / 0 | 包内全部牌的 `F_card` 均值池化（37 维）+ `bundle_size / 5` + 稀有牌占比 |
| 跳过 / 离开 (`skip` / `leave` / `none` / `reroll`) | 0 / 0 | 对应 `action_type` 嵌入，其余 0 |

> **训练与推理一致性要求**：在 `macro.jsonl` 里，若某步记录了 `peek` 结果，训练直接消费落盘的 `peek`；若旧日志某步没有 `peek`（例如部分贪心日志没调 `peek`），`has_peek = 0` 且相关字段填 0，推理时有 `peek` 则 `has_peek = 1`。因此**训练数据采集时，建议束搜索和续跑的关键地图/事件步都保持 `peek` 落盘**（`macro-beam` 本来就调了 `peek nodes` 和 `peek event_options`）。

---

#### 4.4 网络结构（`MacroOracleNet`）

| 档位 | 适用数据量（去重状态数） | `d_model` | State 层数 | 注意力头数 | 参数量（约） |
|---|---|---:|---:|---:|---:|
| 小档（起步 / 冒烟后首版） | `< 5 万` 步 | 128 | 3 | 4 | ~1.4M |
| 标准档（正式） | `≥ 5 万` 步 | 192 | 4 | 6 | ~3.0M |

1. **State Encoder**：`L` 层 Pre-LN Transformer 块（RMSNorm + SDPA + SwiGLU，dropout 按数据量设：`< 5 万` 步用 `0.12`、`weight_decay = 3e-2`；`≥ 5 万` 步用 `0.05`、`weight_decay = 1e-2`）。
2. **State Pooling**：`GLOBAL` 输出 $h_g$ 与 AttentionPool$(H_{\text{state}})$ 拼接经 Linear + RMSNorm + SiLU 得到状态向量 $z_s \in \mathbb{R}^d$。
3. **价值头 `V_macro`（从 $z_s$ 分出三路 MLP）**：
   - `v_win_logit`：整局最终通关概率（经温度缩放 $T_v$ 得 $\hat{V}_{\text{win}} \in (0,1)$）；
   - `v_prog`：归一化终局进度回归（Sigmoid 输出 $\hat{V}_{\text{prog}} \in (0,1)$，目标定义见 4.5）；
   - `v_act_logit`：当前幕过首领概率（辅助头，强化第 1、2 幕梯度密度）。
4. **策略/排序头 `π_macro`（候选交互打分）**：
   - **Action-to-State Cross-Attention（1 层）**：`Q = U_actions`，`K = V = H_state`（带状态 padding mask），让每张候选牌、每件遗物、每个地图格直接与当前整副牌组、遗物和未来首领交互；
   - **Action-to-Action Self-Attention（1 层）**：`Q = K = V = U'_actions`（带候选数 mask），让同一决策点的候选动作横向比较；
   - **Scorer MLP**：逐候选输出标量 logit $\ell(s, a_i)$（共享权重，不依赖候选顺序，天然置换等变！）。
5. **集成**：3 成员独立初始化种子组成 `MacroOracleEnsemble`，推理取 logit 均值（或概率均值）与 `v_win` 成员标准差 `std_win`。MPS 上批大小为 32 时单步耗时约 `1~3 ms`。

---

#### 4.5 样本来源、标签定义、损失函数与权重

##### (1) 价值头 `V_macro` 样本与损失
- **样本筛选（严格禁止 `beam_cut` 当负样本）**：
  - **束搜索真实终局轨迹（基础权 `w_src = 1.0`）**：只收 `macro-beam` 中真正走到 `won` 或 `dead` 的完整分支轨迹（从开局到终局的每个地图边界与决策步）；在束中被剪枝淘汰但没打死的分支不进价值训练集。
  - **贪心策略完整轨迹（基础权 `w_src = 0.25`）**：4 种贪心策略的完整轨迹（补残血与第一、二幕早死样本）。
  - **续跑分支轨迹（仅训 `v_act_logit`，`mask_win = 0, mask_prog = 0, mask_act = 1`，基础权 `w_src = 0.30`）**：避免弱启发式续跑的整局胜率拉偏 `v_win` 的强策略校准，但充分利用其大量「能否过本幕首领」真标签。
- **同种子防主导权重**：设某 `(mode, character, seed)` 在本数据源里共贡献 $M$ 个状态步，每步乘以 `1 / sqrt(max(1, M / 30))`（或每颗种子最多采 120 步，优先保留通关线与不同分叉层），保证长局和多分支种子不淹没训练集。
- **目标标签**：
  - $y_{\text{win}} \in \{0, 1\}$（是否通关）；
  - $y_{\text{act}} \in \{0, 1\}$（是否通过当前所在幕的首领）；
  - $y_{\text{prog}} \in [0, 1]$：
    - 死亡：$0.75 \cdot \min(1, \text{death\_floor} / 49) + 0.05 \cdot (1 - \text{boss\_rem\_hp\_frac}) \cdot \mathbb{I}[\text{死在最终首领}]$（缺余血时第二项取 `0.025`）；
    - 通关：$0.85 + 0.15 \cdot (\text{end\_hp} / \text{end\_max\_hp})^{0.7}$。
- **损失**：
  $$\mathcal{L}_V = w_{\text{sample}} \cdot \Bigl(\mathbb{I}_{\text{win}} \cdot \text{BCE}(v_{\text{win}}, y_{\text{win}}) + 0.5 \cdot \mathbb{I}_{\text{prog}} \cdot \text{Huber}(\hat{V}_{\text{prog}}, y_{\text{prog}}, \delta=0.1) + 0.5 \cdot \text{BCE}(v_{\text{act}}, y_{\text{act}})\Bigr)$$

##### (2) 策略/排序头 `π_macro` 样本与损失
三类来源联合训练，同一 batch 内按来源权重加权求和：
1. **双策略（`Balanced` + `GreedyElite`）反事实续跑（主监督，系数 `1.0`）**：
   - 使用第 1 节与第 3 节修正后的 v1.1 分数与权重（`w_ab` 与 `W_s`，其中 ListNet 门控地板为 `0.50 + 0.50·max(0, ρ)`）：
   $$\mathcal{L}_{\pi,\text{rollout}} = \frac{1}{|P|}\sum_{(a,b)\in P} w_{ab}\cdot \log\!\Bigl(1 + \exp\bigl(-(\ell(s,a)-\ell(s,b))\bigr)\Bigr) + 0.5 \cdot W_s \cdot \text{KL}\!\bigl(q(\cdot)\,\|\,\text{softmax}(\ell(s,\cdot))\bigr)$$
2. **束搜索通关主线行为克隆（协同监督，系数 `0.5`）**：
   - 仅取 `macro-beam` **通关局最终获胜分支**上的非平凡决策点（合法动作 `≥ 2`），带 `label_smoothing = 0.05` 的交叉熵（防盲目背诵单步偶然解）。
3. **束树内真实终局兄弟对比（协同监督，系数 `0.5`）**：
   - 同一父快照分叉出的两个动作 $a^+, a^-$，若 $a^+$ 所在子树最终**真通关**、$a^-$ 所在子树全部**真战死**（排除 `beam_cut`），加入一对高置信成对样本（权重 `1.0`）。

##### (3) 联合损失与优化器
$$\mathcal{L}_{\text{total}} = \mathcal{L}_V + 1.0 \cdot \mathcal{L}_\pi$$
AdamW，cosine 退火（warmup 5%），峰值学习率 `1e-3`，梯度裁剪 `1.0`，最多 30 epoch，早停看验证集组合指标 `val_score = 0.5 * V_win_AUROC + 0.5 * pi_pair_acc_highconf`（patience 6），并在验证集上分别拟合 `v_win` 与 `π_macro` 的温度系数。

---

#### 4.6 离线与在线验证判据

1. **流程冒烟（`--smoke`，约 30~60 s，与规格 2 同级严格）**：
   - 零 NaN/Inf；`(mode, seed)` 切分与种子名零泄漏断言通过；单批（64 步）过拟合超额损失下降 `≥ 80%`；保存/重载误差 `0.0`；候选动作置换不变性单元测试通过（打乱 `legal_actions` 顺序，对应动作的 logit 误差 `< 1e-5`）。
2. **离线通过线（准许进入 `macro-beam v1` 实测）**：
   - **价值头（束搜索验证集，按种子等权）**：
     - 全程 `V_win AUROC ≥ 0.72`，且比同批 `V_0` 排序 AUROC 高 **`≥ +0.05`**；
     - **第一、二幕末（Floor 12~33）`V_win AUROC ≥ 0.68`**（核心门槛——证明它真能提前看出哪些第一、二幕牌组能活到第三幕！）；
     - 温度缩放后 `ECE ≤ 0.08`。
   - **策略头（留出种子双策略续跑验证集）**：
     - 双边同向高置信对（`c_ab = 1.0`）成对准确率 **`≥ 70%`**；
     - Top-1 命中率高于 `Balanced` / `GreedyElite` 启发式基线 **`≥ +8%`**。
3. **在线端到端验收（留出 60~100 颗全新 A10 种子，与 `v0` 和最佳贪心同种子配对）**：
   - **纯贪心 `laplace-oracle v1`（`B=1`，零搜索）**：通关率超过 `GreedyElite`（16.8%），达标线 **`≥ 25%`**（一旦跨过 25%，Iteration 2 续跑立刻切换到 `laplace-oracle v1` 贪心）；
   - **神经引导 `macro-beam v1`（`B=4`，同预算 140 场）**：通关率超过 `macro-beam v0`（44.8%），达标线 **`≥ 52%`**（提升 `≥ +7 pp`），且第一、二幕死亡率与第三幕早死率较 `v0` 明显下降。

---

#### 4.7 神经引导 `macro-beam v1` 集成设计

原则：**把神经网络的算力全部砸在决定生死的「第一、二幕选牌/路线/事件/商店质量」和「地图边界优胜劣汰」上，所有存活分支的战斗照常走 Rust 真解。**

1. **地图边界打分（替换 `V_0`）**：
   - `S_neural(s) = 100 · (0.65 · V_win(s) + 0.35 · V_prog(s))`；
   - 与归一化 `V_0` 做线性混合防首版外推漂移：
     $$S_{\text{total}}(s) = (1 - \alpha) \cdot \tilde{V}_0(s) + \alpha \cdot S_{\text{neural}}(s)$$
     默认 $\alpha = 0.75$（先在 30 颗种子上做 $\alpha \in \{0.0, 0.5, 0.75, 1.0\}$ 消融定最终值）。
2. **小生境配额（`B=4`，全三幕一致，不引入脆弱的第三幕特判）**：
   - `2` 席：`S_total` 最高（神经主线）；
   - `1` 席：`0.6 · V_act_pass(s) + 0.4 · surv_norm(s)` 最高（稳健过本幕保底，防过激贪后期暴毙）；
   - `1` 席：**乐观多样性席**——从剩余候选中选 `S_total + 15 · std_win(s) + 10 · min_deck_jaccard_dist` 最高者（保留牌组结构真正不同的原型流派，防止 4 条分支全坍缩成同一套牌）。
3. **房内与地图候选展开（替换手工 `rank_*`）**：
   - 地图界面：调 `peek nodes` → 用 `π_macro` 对全部可达格打分 → 选 Top-`map_cap`（`B=4` 为 2）；
   - 房内关键界面（`card_reward`、`event`、`rest_site`、`choose_bundle`、`card_select`）：用 `π_macro` 对全部合法动作打分 → 选 Top-K（阶段 0/1 为 Top-2，阶段 2+ 为 Top-1）；
   - `shop` / `fake_merchant`：每步由 `π_macro` 贪心走完一条完整逛店分支，加上「不买直接离开」和「跳过首选项后的第二分支」（最多 2~3 个叶子），避免商店组合爆炸。
4. **预算与降级**：
   - 沿用 `v0` 的整局预算（`B=4` 默认 `140` 场），只保留一条来自昨晚教训的安全改动：**第一、二幕阶段 3 时 `B_cur` 封底为 `2`（绝不降到 `1`），只收紧 `map_cap = 1, mrc = 1`**，保住首领遗物前的多样性。
5. **与 `CombatOracleNet` 和首领探针的分工（按 (A)(B) 实测拍板）**：
   - **`CombatOracleNet`**：
     - 必做：仅当**消融实验**证明开启 `--use-combat-features` 让 `laplace-oracle v1` 验证集 AUROC 提升 `≥ +0.01` 时开启；
     - 在线风险软惩罚：仅对**精英战**格生效（因为精英 MAE `+7.8%~+9.6%` 且 `p_win AUROC 0.95`），若 `p_win < 0.35` 则地图动作 logit 减 `2.0 · (0.35 - p_win)`；**绝不用于跳过战斗真解，也暂不用于普通战或首领战硬截断**（待新种子 5 万场重训后若普通战 `≥ +5%` / 首领 `≥ +8%` 再放开）。
   - **首领探针**：默认**关闭**（`(B)` 已证明现阶段收益近似 0）。仅作为可选开关 `--enable-act3-probe` 保留；待外壳补完 `end_enemies` 且 `macro-beam v1` 上线后，若死因仍高度集中在最终首领且进第三幕 4 条分支分化显著，再开小样 A/B 决定是否启用。

---

#### 4.8 数据需求与采集次序（云机重启后直接执行）

| 阶段 | 前置条件 | 采集/执行内容 | 产出与判定数 |
|---|---|---|---|
| **0. 10 分钟体检 + 外壳小补** | 立刻（合入后重编一次外壳） | ① 跑第 1 节的 2×2 交叉评测与特征体检；② `ShellCombat.cs` 补 `end_enemies`（或 `enemy_hp_rem_frac`）与 `turns_played`；③ 并发驱动加「每 3~5 局或 RSS `> 1.2 GB` 回收外壳进程」 | 明确 (A) 掉点原因；后续所有采集自动带真首领余血且不再 OOM |
| **1. 新种子底料大批量** | 云机重启 + 外壳小补完成 | **400~500 颗全新种子**（6 角色均匀，与旧 102 种子零重合）：跑 `macro-beam v0`（400~500 局）+ 其中 150~200 颗跑 `Balanced` & `GreedyElite` | 新增 **~5 万~7 万场**新种子战斗日志 → 重训 `CombatOracleNet v1` 看普通/首领 MAE 是否过线；同时攒齐 **~4 万~6 万步** `V_macro` 轨迹与 ~200 局通关主线 |
| **2. 高价值反事实续跑** | 阶段 1 产出新种子快照 + 外壳带 `end_enemies` | 从阶段 1 的 150~200 局 `v0` 中每局抽 8~10 个决策点（**70% 集中在第 1、2 幕的选牌 / 先古之民 / 事件 / 商店 / 地图**），共 ~1,500~2,000 点，跑 `Balanced` + `GreedyElite` 双策略续跑（v1.1 修正权重） | ~9,000~12,000 次续跑（云机 25~30 并发约 1~1.5 小时），产出 **~1,000~1,300 个高质量正权排序点** |
| **3. 训 `laplace-oracle v1` & 验收 `macro-beam v1`** | 阶段 1 + 2 完成 | 本机 MPS 训练小档/标准档 `MacroOracleEnsemble`（3 成员 + 消融 `--use-combat-features`），过离线通过线后，在 **60~100 颗留出新种子**上配对验收纯贪心 `laplace-oracle v1` 与 `macro-beam v1` vs `v0` | 纯贪心 `≥ 25%` → Iteration 2 续跑换神经贪心；`macro-beam v1 ≥ 52%` → 进入恐惧模式扩采与 Iteration 2 |

#### 待实测拍板的 4 个参数（写死在实验矩阵里，不靠拍脑袋）
1. `--use-combat-features` 开/关：由 `laplace-oracle v1` 验证集 `V_win AUROC` 增量（`≥ +0.01` 开，否则关）决定。
2. `CombatOracleNet` 是否放开普通战/首领战预筛：由阶段 1 的 5 万场新种子重训报表（普通 `≥ +5%`、首领 `≥ +8%`）决定。
3. `macro-beam v1` 神经价值权重 $\alpha$：在 30 颗验证种子上跑 $\alpha \in \{0.0, 0.5, 0.75, 1.0\}$ 选最高通关率。
4. `MacroOracleNet` 模型档位（`d=128, L=3` vs `d=192, L=4`）：阶段 1~2 结束后看有效去重步数（`< 5 万` 用小档，`≥ 5 万` 两档对照取验证 `val_score` 更高者）。

---

## 实现记录

### 第一块：估值头（2026-12-02，分支 `python/laplace-oracle-v1`）

范围：只做 4.3 的状态序列、4.4 的状态编码器与估值头、4.5 (1) 的估值样本与损失、4.6 的价值离线判据。候选动作序列、排序头、束搜索集成、续跑数据都没做。纯 Python，不跑宿主。

**文件**
- `python/laplace/models/macro_features.py`：观测 → GLOBAL（6 个离散键 + 36 维连续）/ POTION 5 / CARD ≤64 / RELIC ≤40 / OMNI_UPCOMING ≤6。牌用「牌键」（id、升级、附魔、苦难、成长、类型、稀有度）存行号，特征在 `CardTable` 里统一查（复用 `combat_dataset.card_features`，37 维）。9 维威胁特征留 0（第一维是开关位），`collate_states(use_combat=False)` 强制清零。地图摘要是从当前格（未入图时从第 0 行）出发的可达子图计数与最少战斗数。`in_combat_card_select` 观测里没有对应字段，实际恒为 0。
- `python/laplace/data/macro_dataset.py`：整局轨迹 → 估值样本缓存（pickle，全量 80,560 条约 92 MB）。抽步规则：地图步 + 合法动作 ≥2 的决策步（不含 combat / crystal_sphere），同局同状态签名去重，每局最多 120 步（束搜索）/ 40 步（贪心，压内存与训练时间）。同种子防主导 `1/sqrt(max(1, M/30))`，M 按（来源族, 模式, 角色, 种子）计，束搜索 v0 / v0.1 / v0.2 同种子算一颗、四种贪心同种子算一颗；来源权重束搜索 1.0、贪心 0.25。切分：`splits.group_bucket(模式, 种子) % 5` 的按种子 5 折，同一颗种子不论来源都在同一折（有断言与单元测试）。
- `python/laplace/models/macro_oracle.py`：小档 d=128、3 层、4 头（约 1.3M 参数），GLOBAL 输出与注意力池化拼接 → Linear + RMSNorm + SiLU → 四路 MLP：`v_win_logit`、`v_prog`、`v_act_logit`，另加一路辅助 `v_r48_logit`（是否打到第三幕首领，见下）。
- `python/laplace/train/train_macro_oracle.py`：第 k 折测试、第 k+1 折验证（早停看验证 V_win 加权 AUROC，patience 2；温度在验证折拟合），写折外预测 `oof_fold{k}_{variant}.npz`。`--variants full,no_omni`、`--smoke`（零 NaN、折无泄漏、64 条单批过拟合下降 ≥80%、保存重载误差 0）。
- `python/laplace/eval/eval_macro_oracle.py`：只读折外预测；束搜索 / 贪心分开，切片为全程、第 1~11 / 12~33 / 34~47 层、第一 / 二 / 三幕；每个切片内按种子等权；报 AUROC、5 折各自 AUROC 的均值 ± 标准差、同层内 AUROC（逐层算再平均，去掉层数混杂）、ECE。
- `python/tests/test_macro_oracle.py`：9 个测试（地图摘要、编码形状与全知槽位、补齐与消融屏蔽、标签、抽取 + 折切分 + 权重、模型前向与牌序不变、保存重载、评测工具）。

**与规格的出入**
- 只训单成员（不是 3 成员集成），时间所限。
- 加了第四路 `v_r48` 辅助头（损失系数 0.5）。原因：这批束搜索把第三幕第一只首领当成整局最后一战定价，死在第 49 层的局有一部分是这个问题造成的；「到达第 48 层」不受影响，所以评测里另报这个标签。
- 全知消融 `no_omni`：去掉 OMNI_UPCOMING 序列，同时把 GLOBAL 里的「最终首领」嵌入置 0；本幕首领嵌入保留（游戏内地图上可见）。
- y_prog 的首领余血项：外壳没给，按规格取 0.025。

**运行**（数据路径都走参数）
```
python -m laplace.data.macro_dataset --beam v0=<beam4-0> --beam v0=<beam4-1> --beam v01=<acc102-0> --beam v02=<macro-beam-v02> \
    --greedy <heur> --greedy <heur-fill> --greedy <heur-fill2> --greedy <greedy-partial> --catalog <catalog-v2.json> --out target/macro-oracle/cache.pkl
python -m laplace.train.train_macro_oracle --cache target/macro-oracle/cache.pkl --catalog <catalog-v2.json> --out target/macro-oracle/cv5-full --variants full
python -m laplace.eval.eval_macro_oracle --cache target/macro-oracle/cache.pkl --run full=target/macro-oracle/cv5-full --run no_omni=... --out target/macro-oracle/eval
```

**数据清点**（只收走到终局的局；束搜索 v0.2 目录里有 20 份同 run_id 重复，留最新一份）

| 来源 | 局数 | 种子 | 通关 | 到达 48 层 | 状态步（全部 step 记录） | 抽出样本 |
|---|---:|---:|---:|---:|---:|---:|
| 束搜索 v0 | 101（另 1 局 aborted） | 101 | 46 | 87 | 23,211 | 12,039 |
| 束搜索 v0.1 | 16 | 16 | 7 | 16 | 3,763 | 1,920 |
| 束搜索 v0.2 | 54 | 54 | 23 | 44 | 11,943 | 6,385 |
| 贪心（ACC 种子，四策略） | 406 | 102 | 50 | — | 63,182 | 15,765 |
| 贪心（LHA 全新种子，云上批，有局外轨迹） | 1,142（另 31 无 end、8 aborted） | 1,142 | 144 | — | 180,257 | 44,451 |

束搜索合计 102 颗种子（53 颗至少一个版本通关），贪心 1,244 颗种子；共 80,560 条样本，按种子 5 折。

**结果**（折外预测，`target/macro-oracle/eval-*/eval_macro.md` 有全表；AUROC 为按种子等权，括号为 5 折各自 AUROC 的均值 ± 标准差）

V_win 对 y_win，第 12~33 层：

| 方法 | 束搜索（102 种子，53 正） | 同层内 | 贪心（1,149 种子，179 正） | 同层内 |
|---|---:|---:|---:|---:|
| 学习估值 小档 d=128 全知 | 0.564（0.563±0.074） | 0.562 | 0.658（0.658±0.034） | 0.651 |
| 学习估值 小档 去全知 | 0.612（0.631±0.047） | 0.611 | 0.677（0.675±0.041） | 0.678 |
| 学习估值 d=64 强正则 全知 | 0.575（0.576±0.119） | 0.576 | 0.716（0.712±0.027） | 0.709 |
| 学习估值 d=64 强正则 去全知 | 0.628（0.669±0.098） | 0.628 | 0.633（0.671±0.064） | 0.627 |
| 手写 V_0 | 0.579（0.572±0.053） | 0.619 | 0.715（0.716±0.022） | 0.706 |
| 只用生命比例 | 0.540 | 0.549 | 0.637 | 0.655 |
| 只用层数 | 0.512 | 0.500 | 0.629 | 0.500 |
| 逻辑回归（生命+层数+角色） | 0.625（0.649±0.084） | 0.630 | 0.687（0.690±0.056） | 0.663 |

读法：
- 学到的估值**没有明显好过手写 V_0**。束搜索第 12~33 层点估计高 0.03~0.05，但与「生命+层数+角色」三变量逻辑回归持平，且在折间波动（±0.05~0.10）之内；贪心第 12~33 层与 V_0 打平或更差。规格 4.6 的离线通过线（全程 ≥0.72 且比 V_0 高 0.05、第 12~33 层 ≥0.68、ECE ≤0.08）一条都没过。
- 唯一较一致的增益在贪心第 1~11 层：学习估值 0.61~0.66，V_0 0.55，逻辑回归 0.60。
- 过拟合严重：训练损失两三轮就从 0.96 掉到 0.1~0.2，最佳轮多为第 0~2 轮；独立标签只有约 1,350 局，样本是同局高度相关的状态。
- 校准：模型 ECE 0.09~0.26，束搜索切片更差。模型没有「策略 / 来源」输入，而束搜索（通关率约 45%）与贪心（约 12%）混训，束搜索上的概率被系统性拉低。
- 「到达第 48 层」标签在束搜索里只有 13 颗负种子（89/102 都到了），区分度数字基本是噪声（折间标准差 0.12~0.29），不能用来下结论。
- 全知消融：结果随模型大小与来源翻转。d=128 时去掉全知在第一、二幕更好（全知槽位让模型更容易记住种子），第三幕全知更好（束搜索第 34~47 层 0.639 对 0.550）；d=64 时贪心上全知更好（第 12~33 层 0.716 对 0.633），束搜索上反过来。没有稳定可见的增量。

**没做 / 没验证**：3 成员集成；排序头与候选动作；束搜索集成；续跑数据；`--use-combat-features`；按策略条件化的估值（建议下一步先加来源 / 策略嵌入再看校准）。

### 第一块 v1.1：按设计方诊断改估值头（2026-12-02，同一分支）

设计方对 v1 结果的只读诊断（协调者转交，未入库）第 1、2 节：同局状态高度重复导致两轮背完、束搜索与贪心混训没有来源条件、全知精英序列成了种子指纹、每局只有 1 bit 标签。v1.1 仍只用现有数据、不跑宿主，目标是把代码改对、看方向；明早用新采的故障机器人贪心整局与束搜索直接重训。

**改动（全部带开关，默认开）**
1. 来源 / 策略条件：词表加 `source` 表（beam 与四种贪心策略名，新名字按 `<UNK>`，新数据里出现的策略名会自动加进词表），GLOBAL 加来源嵌入，线性项也带来源独热。推理时 `encode_state(..., source="beam")` 给想要的条件。`--no-source` 关。
2. 每 epoch 每局随机抽 4~6 步（`--steps-per-run 4,6`），该局样本权 = 来源权 / sqrt(同族同种子局数)；`--all-steps` 回到 v1。
3. 残差基线：每路输出 = 线性项 + 网络残差。线性项输入 `LIN_NAMES`（生命比例、层数、第二 / 三幕、牌组张数、升级比例、攻击 / 技能 / 能力占比、诅咒数、平均费用、遗物数、最大生命、金币、V_0 牌组分、V_0 总分）+ 角色 + 来源；训练前在训练折上拟合（二分类头带权逻辑回归、v_prog logit 空间岭回归、辅助头掩码岭回归），残差头最后一层置 0，第 0 轮前的验证分就是线性基线（日志里的「线性起点」），早停时它也参与比较。`--no-residual` 关。
4. 加密监督（三路连续辅助头，Huber δ=0.1，系数 `--aux-weight 0.3`，缺失按掩码）：从同一局战斗日志（束搜索 `best_trajectory.combat.jsonl`、贪心同名 `.combat.jsonl`）里 `macro_step ≥ 当前步`、同一幕的战斗算：本幕首领掉血比例（死在该首领或之前记 1.2）、本幕剩余战斗平均每场掉血（战败那场记 1.2）、本幕剩余精英平均掉血。掉血 = (开战血 − 战后血) / 开战最大生命，裁到 [−0.5, 1.0]。现有 1,719 局全部找到战斗日志，条数与局末 `combats` 全部一致（对不上 0 局）。
5. 全知槽位 `--omni boss`（默认）：OMNI_UPCOMING 只留本幕首领与最终首领（新增 `final_boss` 槽位），去掉精英与第三幕两只首领分列；训练时 token dropout 0.5（`--omni-dropout`）。`--omni full` 切回 v1 全量，`none` 全去掉。
6. 同层兄弟成对（`--pair-weight 0.5`，logistic(v_win 胜方 − v_win 负方)，每步 16 对）：`layers.jsonl` 里同一层的幸存分支，子树里有真通关的 vs 子树叶子全是真战死（`died`）的才成对；子树里只要有 `beam_cut` / `dedup` 叶子就不算负例。现有数据 219 对（另有 24,897 个幸存分支子树结局不确定）。**拿得到的**只有分支摘要 `state_after`：血、最大生命、金币、牌 ID 与升级次数、遗物 ID、药水、当前格；**拿不到**附魔 / 苦难 / 成长、遗物计数、药水以外的观测。地图结构与首领取同一局同一幕的真实观测（同种子同幕地图相同），精英已打数按该幕第一条观测，所以成对样本的状态是近似重建。「本幕首领掉血差 ≥15%」这一条没做：兄弟子树里可能有多次首领战，要逐个对齐分支的战斗记录，这次没写。
7. `--character DEFECT` 只用一个角色训练与评测（其它角色的样本整体排除）；`--holdout-seeds 文件` 整体留出一批种子，每折模型都预测（`hold_fold*.npz`），评测 `--split holdout` 取各折平均。

**评测另加**：(a) 同一颗种子、不同束搜索版本一胜一负的局对，同幕同层两局都有状态时比较分数，报逐层正确率与按局对的多数票正确率；(b) 按层段 AUROC 曲线；V_0 牌组分（`_deck_score`）对照；「线性项全集」逻辑回归对照（与残差基线同样的输入，单独拟合，用来看网络残差加了多少）；辅助头折外 Pearson / R² / MAE。

**v1.1 在现有数据上的结果**（按种子 5 折折外预测，`target/macro-oracle/eval-v11-final/`、`eval-v11-defect/`；AUROC 按种子等权，括号是 5 折均值 ± 标准差）

第 12~33 层，V_win 对 y_win：

| 方法 | 束搜索（102 种子，53 正） | ECE | 贪心（1,149 种子，179 正） | ECE |
|---|---:|---:|---:|---:|
| v1（d=128，去全知） | 0.612（0.631±0.047） | 0.130 | 0.677（0.675±0.041） | 0.113 |
| v1.1 默认（全部改动） | 0.655（0.697±0.069） | 0.085 | 0.700（0.717±0.052） | 0.031 |
| v1.1 去来源条件 | 0.649（0.672±0.020） | 0.084 | 0.710（0.706±0.037） | 0.081 |
| v1.1 整局全进（不按局抽步） | 0.685（0.721±0.045） | 0.058 | 0.712（0.722±0.069） | 0.016 |
| v1.1 去残差基线 | 0.510（0.571±0.078） | 0.261 | 0.672（0.719±0.077） | 0.179 |
| v1.1 去辅助头 | 0.649（0.695±0.071） | 0.092 | 0.700（0.707±0.038） | 0.029 |
| v1.1 去兄弟成对 | 0.677（0.717±0.053） | 0.054 | 0.708（0.735±0.072） | 0.033 |
| v1.1 全知全量（v1 槽位） | 0.665（0.713±0.054） | 0.090 | 0.716（0.723±0.062） | 0.022 |
| v1.1 全知全去 | 0.675（0.704±0.060） | 0.131 | 0.690（0.719±0.057） | 0.057 |
| V_0 | 0.579（0.572±0.053） | 0.161 | 0.715（0.716±0.022） | 0.087 |
| V_0 牌组分 | 0.652（0.652±0.040） | 0.128 | 0.627（0.628±0.020） | 0.125 |
| 逻辑回归（生命+层数+角色） | 0.625（0.649±0.084） | 0.171 | 0.687（0.690±0.056） | 0.085 |
| 逻辑回归（线性项全集） | **0.706**（0.730±0.058） | 0.043 | **0.719**（0.728±0.072） | 0.016 |

读法：
- 有用的是**残差基线**（去掉它束搜索掉到 0.51）和**来源条件**（主要修校准：贪心 ECE 0.08 → 0.03，束搜索排序差别在噪声内）。
- 每局抽 4~6 步、辅助头、兄弟成对、全知改成只留首领：在这批数据上**都看不出增益**，有的点估计反而略差，差距都在折间波动之内。兄弟成对只有 219 对、还是近似重建的状态，几轮就背完。
- 最关键的一行：同样输入的**纯线性逻辑回归**（「线性项全集」）在束搜索与贪心上都不低于、通常高于任何带网络残差的版本。5 折里有 2 折早停选回了线性起点。也就是说，在每角色约 200 局的数据量下，Transformer 残差没有学到线性项以外的东西。比 V_0 好的那部分（束搜索第 12~33 层 0.706 对 0.579）来自把 V_0 牌组分、V_0 总分、生命、层数、牌组汇总、角色、来源线性地合在一起，并按来源校准。V_0 牌组分单独就有 0.652，比 V_0 总分好。
- 只看故障机器人：束搜索只有 17 颗种子（12 正）、同种子跨版本一胜一负的局对为 0，数字不可解读；贪心 188 颗种子（21 正），第 12~33 层全角色训练的 v1.1 为 0.744（0.795±0.082），只用故障机器人训练的为 0.628（学习率 3e-4 时 0.691），线性项全集 0.691，V_0 0.667。单角色训练在现有数据量下比全角色差。
- (a) 同种子跨版本一胜一负（14 / 14 / 13 个局对，第一 / 二 / 三幕，多数票正确率）：v1 0.64 / 0.32 / 0.00；v1.1 0.43 / 0.86 / 0.62；V_0 0.25 / 0.79 / 0.46；V_0 牌组分 0.61 / 0.54 / 0.38；线性项全集 0.39 / 0.79 / 0.31。局对太少，单个局对就是 7 个百分点。
- (b) 按层曲线：v1.1 在束搜索第 34 层以后从 v1 的 0.53~0.56 回到 0.70~0.73（v1 的第三幕倒挂消失）；线性项全集在束搜索各层都是最高或并列最高。
- 辅助头（v1.1，折外）：剩余战斗平均掉血 Pearson 0.56（束搜索）/ 0.48（贪心），R² 0.31 / 0.22；本幕首领掉血 Pearson 0.31 / 0.32，R² 0.07 / 0.09；本幕精英掉血 Pearson 0.31 / 0.29，R² 0.02 / 0.07。Huber δ=0.1 对 1.2 的战死标记近似 L1，头偏向中位数。

**明早重训建议**：先把「线性项全集」那一行当及格线；同时跑默认配置和 `--all-steps --pair-weight 0`。单角色上万局时网络残差才有可能超过线性项，看「线性起点」与最佳轮的差。

### 第一块 v1.2：线性项分组、成对降采样、全角色预训 + 单角色微调、战斗遥测（2026-12-02，同一分支）

**改动**
1. 线性项（`lin*` 参数）单独一组优化：权重衰减 0，学习率 = 主干 × `--lin-lr-mult`（缺省 0.05，0 = 冻结）。v1.1 是同组、同学习率、同权重衰减。
2. 兄弟成对：每轮把训练折的成对样本打乱、按小批数均摊，每对每轮至多过一遍；权重缺省 0.1（`--pair-weight 0` 关）。v1.1 是每个小批都随机抽 16 对、权 0.5。
3. `--finetune-character DEFECT`：先用全角色训练折训到早停（预测存为 `oof_fold{k}_{omni}.npz`，即全角色模型），再只用该角色的训练折、学习率 × `--ft-lr-mult 0.2` 续训至多 `--ft-epochs` 轮，早停看该角色验证折（起点就是预训模型，没变好就保留预训），预测存为 `oof_fold{k}_{omni}_ft.npz`。评测 `--run 名字=目录:boss_ft --character DEFECT`。
4. 战斗遥测（`x_tel`，7 维，`--no-telemetry` 置 0）：只用 `macro_step < 当前步` 的战斗——本幕到目前场均掉血、本幕已有战斗的掩码位、最近一场首领战掉血（没有则 0）与掩码位、累计精英场数 / 10、累计用药数 / 10、零掉血战斗比例。进线性项（`lin_tel`）和 GLOBAL token（`tel_proj`）；兄弟成对样本拿不到分支自己的战斗史，全 0（掩码位 0）。
5. 评测加「按折标准化后合并」：每折折外预测在本次评测范围内（含 `--character` 筛选）先转 logit 再减均值除标准差，然后拼起来算合并区分度，与原合并值、折均值并列。
- `--v11-compat` 复现 v1.1 的训练口径（线性项同组、每批 16 对权 0.5、不用遥测），用来在同一份缓存上对照。

**数据**：贪心改用全量批（`greedy-full`，是 `greedy-partial` 的超集；同 run_id 只留一份，失败重跑的多份留最新），共 2,877 局贪心 + 171 局束搜索，132,218 条样本。各来源各角色（局数 / 通关 / 种子）：

| 角色 | 束搜索 | 贪心 ACC 种子 | 贪心 LHA 全新种子 |
|---|---|---|---|
| DEFECT | 25 / 17 / 17 | 68 / 13 / 17 | 414 / 27 / 414 |
| FOOL | 32 / 10 / 17 | 68 / 2 / 17 | 414 / 18 / 414 |
| IRONCLAD | 26 / 16 / 17 | 67 / 18 / 17 | 412 / 109 / 412 |
| NECROBINDER | 26 / 8 / 17 | 67 / 6 / 17 | 415 / 47 / 415 |
| REGENT | 29 / 17 / 17 | 68 / 8 / 17 | 404 / 84 / 404 |
| SILENT | 33 / 8 / 17 | 68 / 3 / 17 | 412 / 48 / 412 |

另跳过：束搜索 1 局 aborted、20 份重复；贪心 2 局无 end、19 局 aborted。
