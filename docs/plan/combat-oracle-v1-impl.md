# 战斗代理模型 v1 的实现与流程冒烟（2026-12-01）

分支 `python/combat-oracle`（从 `main` 72974ce 拉出）。规格是 `plan/combat-oracle-v1-spec.md`；字段以现有战斗日志与外壳 `catalog` 产物的实际内容为准（`host/protocol.md` 第 7、9 节）。

标注：「实测」是本轮运行的输出；「读码」是读日志 / 目录 / 源码确认的；「推断」是没有验证的判断。**同机另有两个重型任务在跑，下面的耗时只当量级。** 本任务完全离线：没有启动外壳、没有跑新对局、没有动游戏存档目录，也没有装任何包。

## 0. 结论先行

- 数据管线、`CombatOracleNet` / `GlobalOnlyBaseline`、多任务损失、集成训练（早停 + 温度缩放）、分层评测报表、推理接口 `predict_batch`、23 项单元测试都已完成。
- 流程冒烟（规格第 5 节最小配置，MPS）用现成的 4829 场日志走通，**5 条通过标准全部通过**（第 5 节；单批过拟合一条要按「扣掉 HL-Gauss 软标签熵」来算，规格原判据本身达不到，见第 3 节第 6 条）。冒烟配置全程约 30 s（实测，同机有负载）。
- 比「只看全局」的基线不差：验证集 cluster_weighted 掉血 MAE 7.34 vs 7.57 点（+3.1%），胜负 AUROC 0.832 vs 0.779；测试集 +6.3%。正式配置（同一份数据）+5.0% / +8.1%。**这点数据（训练集 205 场败局、验证集 22 场）下不了性能结论**，离达标线（+15%）与止损线（+10%）的判定都要等正式数据。
- 规格第 8 节四项的核对结论见第 4 节；最要紧的两条：现有 `target/m0/catalog.json` 是 formatVersion 1（没有数值），本轮用的是另一处导出的 formatVersion 2 目录；首领格层号不是 `act × 17`。

## 1. 代码

| 位置 | 内容 |
|---|---|
| `python/laplace/data/catalog.py` | 读静态目录（v1 / v2 都能读，v1 时数值特征按缺失），升级查表，遭遇类别，**各幕首领格层号表**（实测） |
| `python/laplace/data/vocab.py` | 确定性词表（7 张小枚举表 + 共享实体表，`0=<PAD>`、`1=<UNK>`，词表外计数告警不报错）；关键词表与变量分组写进 `vocab.json` |
| `python/laplace/data/combat_dataset.py` | 读日志（同名日志去重）、**从局外轨迹补缺字段**、过滤、归一化（与推理端同形的「开战局面」字典 + 标签）、张量映射、补齐到 8 的倍数、按长度分桶的批 |
| `python/laplace/data/splits.py` | 按（模式, 种子）哈希切分（第 9 节；v1 合入时带角色）、留出种子、簇内精确去重 / 每簇最多 4 条 / `1/sqrt(m)` 权重 / `cluster_weighted` 权重、泄漏断言 |
| `python/laplace/models/combat_oracle.py` | `CombatOracleNet`（手写 Pre-LN 块 + SDPA、RMSNorm、SwiGLU、5 个头）、存取、`CombatOracleEnsemble`（`predict_batch` / `predict_states`）、`CombatPrediction` |
| `python/laplace/models/combat_baseline.py` | `GlobalOnlyBaseline` |
| `python/laplace/models/query.py` | `CombatQuery` 与「尚未发生的战斗」的字段补全（规格 7.2） |
| `python/laplace/train/losses.py` | HL-Gauss 软交叉熵、掩码多任务损失、不可约下限、温度网格搜索 |
| `python/laplace/train/train_combat_oracle.py` | 训练入口（`--smoke` 冒烟检查、成员训练、基线、重载核对、报表、推理试跑；`--dropout` / `--weight-decay` 见第 9 节） |
| `python/laplace/eval/calibration.py` | 加权 AUROC / ECE / Brier / 可靠性曲线 / 加权分位数（numpy float64） |
| `python/laplace/eval/eval_combat_oracle.py` | 分层报表（json + md）、达标 / 止损线判定、数据量判据（第 9 节），可单独对已训练目录重出报表 |
| `python/tests/test_combat_oracle.py`、`python/tests/data/` | 单元测试与截取的真实日志样本（第 6 节） |

## 2. 怎么跑

在 `python/` 下，用带 torch 的解释器（本机是 miniconda 的 Python 3.13、torch 2.13，系统自带 `python3` 没有 torch，测试会整组跳过）。`<主副本>` 指主工作副本（`accept-a10` 那批日志在那边）。

```bash
# 单元测试（不需要 MPS、不读大数据，约 1 s）
python -m unittest tests.test_combat_oracle

# 流程冒烟（规格第 5 节）
python -m laplace.train.train_combat_oracle --smoke \
  --logs <主副本>/target/laplace-host/accept-a10/logs \
         ../target/m0/full/heur ../target/m0/full/heur3 ../target/m0/full/simple \
         ../target/m0/full/zpatch-dense-veg ../target/m0/dread/dread ../target/m0/base/pilot \
  --catalog <formatVersion 2 的 catalog.json> --out ../target/oracle/smoke

# 正式配置（3 成员、最多 30 epoch、早停）：去掉 --smoke；可加 --holdout-seeds 文件、--max-minutes、
# --dropout（缺省 0.05）、--weight-decay（缺省 1e-2）
# 对已训练目录重出报表
python -m laplace.eval.eval_combat_oracle --run ../target/oracle/smoke --split test --catalog <catalog.json>
```

产物（都在 `--out` 下、不入库）：`vocab.json`、`member_*.pt`、`baseline.pt`、`samples.pkl`（切分后的样本缓存）、`eval_report_{val,test}.{json,md}`、`train_meta.json`（配置、数据统计、逐 epoch 曲线、温度）、`smoke_checks.json`。`--out` 里已有检查点时拒绝运行，不覆盖。

推理：

```python
from laplace.data.catalog import Catalog
from laplace.models.combat_oracle import CombatOracleEnsemble
from laplace.models.query import CombatQuery
ens = CombatOracleEnsemble.load("../target/oracle/<run>", Catalog.load(path), device="mps")
preds = ens.predict_batch([CombatQuery(obs=observation, encounter="NIBBITS_WEAK"), ...])
```

`predict_states` 直接收「开战局面」字典（与训练样本同形），束搜索若已自己拼好局面可跳过补全。

## 3. 与规格不一致的地方（逐条）

| # | 规格 | 真实数据 / 情况 | 处理 |
|---|---|---|---|
| 1 | 读 `catalog.json`（formatVersion 2） | 任务给的 `target/m0/catalog.json` 是 **formatVersion 1**：没有 `vars`、`upgrades`、`starCost`（读码） | 训练用另一个工作副本 `target/laplace-host/catalog/catalog.json` 的 v2 导出（游戏 0.114.0，与 `target/macro-beam/*/catalog.json` 共 11 份逐字相同），拷到 `target/oracle/catalog-v2.json` 用。代码两种都能读，v1 时数值特征全为 0 并告警 |
| 2 | 顶层 `dominion` 暂缺 → 填 `null` | 日志确实没有；但同一局的局外轨迹 `*.macro.jsonl` 里「待解战斗那一步」（`combat_log_id` 非空）的观测有 `run.dominion`（首领战里为空）、`player.relics[].stack`、`player.saved.relics[].props.ints` | 加了**从局外轨迹补字段**：只在日志缺字段时补；补之前核对那一步的 `combat_log_id` 与牌组 ID 序列和战斗日志一致，对不上不补并计数。实测 4829/4829 场都对上，恐惧模式 216 场里 197 场拿到领域、19 场（首领战）为空。日志一旦写了顶层 `dominion` / 遗物对象，就以日志为准（单元测试覆盖）。`--no-macro-join` 关掉 |
| 3 | 遗物计数暂缺 → 0 | 同上，计数取官方存档遗物 `props.ints` 的**第一个整数字段**（如 PEN_NIB 的 AttacksPlayed） | 「第一个整数字段」是不是该遗物的计数没有逐件核对（推断多数是）。层数在现有数据里全是 1 |
| 4 | 牌的 `growth` 暂缺 → 0 | 存档牌的 `props` 里有私有字段，但名字因牌而异（如 MAD_SCIENCE 的是配置不是成长） | 不从存档猜，保持 0；日志加 `growth` 后自动用上 |
| 5 | `start_potion_slots` 固定 5 槽 | 日志里是**实际槽数**（2~5），空槽 `null`；`potions_used` 空槽也是 `null` | 补齐到 5，超出实际槽的位置无效；药水标签掩码 = 该槽有药水 且 胜场 且 `potions_used[s]` 不为空 |
| 6 | 单批过拟合「总损失下降 ≥ 80%」 | 掉血项是对 HL-Gauss 软标签的交叉熵，完美拟合时也只能降到软标签的熵（这 64 条约 1.13 nat）。实测 100 步从 5.44 降到 1.133（原判据 79.2%，不通过），而下限是 1.126 | 判据改为「(总损失 − 下限) 下降 ≥ 80%」：实测 99.8%。两个数都写进 `smoke_checks.json`（`drop_raw` / `drop_excess`） |
| 7 | `next_room_types` 6 维 | 日志里还有 `Treasure`（385 次） | 加成第 7 维；连续特征 `F_global` = 13 + 7 = 20 |
| 8 | 关键词 10 维 | 全量目录**只有 7 个关键字**（Exhaust 131、Unplayable 28、Ethereal 19、Retain 16、Innate 10、Sly 8、Eternal 7）；规格列的 Autoplay、RetainOneTurn、MultiHit 不存在 | 按规格脚注从目录统计取前 10，只有 7 个，后 3 维恒 0（`vocab.json` 里记 `null`） |
| 9 | 动态变量 12 组 | 漏了高频的 HitCountVar（23 张）、CalculatedHitCountVar（14）、ExtraDamageVar（21）、CalculationExtraVar（29）、HpLossVar（11）、OstyDamageVar（10）、DynamicVar（69，通用）、CalculationBaseVar（50）等 | 加 6 组：`hit_count`、`extra_damage`、`hp_loss`、`osty_damage`、`generic`（DynamicVar + IntVar）、`calc_base`；`F_card` = 5 + 10 + 18 + 4 = 37。分组表写在 `vocab.json`，推理按存档重建。PowerVar 一组按数值求和（规格写法有歧义，可能是计数） |
| 10 | `dominion` 小枚举「从 catalog 建」 | 目录里没有领域 | 从训练集收；只在验证集出现的 CEREMONIAL_BEAST_DOMINION（8 场）落到 `<UNK>` |
| 11 | 首领战 `floor = target_act × 17`、`act_floor = 17` | 首领格实测：第一幕 17/17、第二幕 33/16、第三幕 48/15（第二只首领 49/16），标准与恐惧一致 | 用实测表（`catalog.BOSS_FLOOR`）。后面幕的非首领战规格没写：按该幕第 1 层（上一幕首领层 + 1、本幕层 1） |
| 12 | 序列 `[GLOBAL, POTION×5, 牌…, 遗物…]` 末尾补齐 | — | 牌补到批内最大张数、遗物部分再补到总长为 8 的倍数，所以牌与遗物之间可能夹着补齐位。模型没有位置编码、靠掩码，结果等价（单元测试核对了多补齐不改输出） |
| 13 | 单成员约 1.7M 参数 | 实测正式配置 0.96M（实体表 1203 × 128 + 3 层 128 维），冒烟配置 0.27M | 结构照规格，参数量估算不同，不改 |
| 14 | 同一局在不同批次目录里重跑 | `target/m0` 下 36 份同名日志（`base/pilot` 与 `full/heur`、`full/heur` 与 `full/heur3`、`full/zpatch-dense-veg` 与 `full/heur3`），确定性重跑，前缀相同、后者往往更长 | 同名只留行数最多的一份。没用的目录：`poisoned-heur2`（作废）、`det-*` 与 `smoke1`（调试用） |
| 15 | 簇内「其余按 y_hp 分位均匀选」 | 规格没说其余里的败局怎么排 | 分位只在胜场里选；胜场不够时再补败局 |

## 4. 规格第 8 节的核对结论

1. **PyTorch 与 MPS**：miniconda Python 3.13.12、**torch 2.13.0**、numpy 2.4.6，`torch.backends.mps.is_available() == True`（实测）。冒烟与正式配置在 MPS 上前向 / 反传 / 早停 / 存取全部正常，全程无 NaN / Inf；`torch.erf`、bool 掩码的 SDPA 在 MPS 上可用。没有装任何包。
2. **`dominion` 与 `start.relics` 形态**：实测全部 5308 行（含重复）都没有顶层 `dominion`，`start.relics` 全是字符串数组，牌没有 `growth`、`affliction` 全为空。本轮用局外轨迹补上了领域与遗物层数 / 计数（第 3 节第 2、3 条），所以现有恐惧模式数据已经能带领域训练；**正式采数据前仍建议在战斗日志顶层直接写 `dominion`**（局外轨迹很大、批量归集时不一定保留）。
3. **首领层号**：不是 `act × 17`，见第 3 节第 11 条，已换成实测表。
4. **关键词与变量类型全集**：见第 3 节第 8、9 条。变量类型 Top-20（实测，全量目录 718 张牌）：DamageVar 219、CardsVar 114、BlockVar 89、DynamicVar 69、EnergyVar 59、CalculationBaseVar 50、CalculationExtraVar 29、HitCountVar 23、CalculatedDamageVar 21、ExtraDamageVar 21、PowerVar:VulnerablePower 19、PowerVar:WeakPower 17、PowerVar:StrengthPower 15、RepeatVar 15、CalculatedHitCountVar 14、HpLossVar 11、StarsVar 11、ForgeVar 10、SummonVar 10、OstyDamageVar 10。毒是 `PowerVar:PoisonPower`（7 张）、灾厄是 `PowerVar:DoomPower`（6 张），都归在 PowerVar 一组；没有充能球 / 箭矢专用的变量类。补了分组后没有任何类型落空（建词表时打印核对）。

另外两条协调者要求的核对：验证集与训练集**组键零交集**（断言通过）；但按规格组键里带角色（**已改，见第 9 节**），同一个种子名在不同角色下是不同组——`accept-a10` 的 `ACCEPT-xx` 种子 6 个角色共用，**训练 / 验证之间有 9 个种子名重合**（角色不同）。同种子不同角色是否共享地图与遭遇顺序没有核对（推断共享），若要严格「同种子不跨集」，组键应去掉角色。

## 5. 流程冒烟（实测，MPS，同机有负载）

**数据**：日志文件 318 份（同名去重丢 36 份）、战斗 4829 场 → 过滤掉 33 场（终局摘要不一致 22、中止 10、发散 1）→ 4796 → 簇内精确去重 332、超过每簇 4 条丢 123 → 4341 场。

| 切分 | 场数 | 败局 | 簇 | 组 |
|---|---|---|---|---|
| 训练 | 3518 | 205 | 2417 | 142 |
| 验证 | 438 | 22 | 244 | 14 |
| 测试 | 385 | 24 | 299 | 18 |

验证集里**没有恐惧模式**（只有 18 个恐惧模式组，哈希没落到验证区间），测试集有。

**通过标准**（`target/oracle/smoke/smoke_checks.json`）：

| 标准 | 结果 |
|---|---|
| 1 零 NaN / Inf | 通过（5 项损失、梯度范数、验证输出全程有限；梯度范数最大约 3.7，裁剪到 1） |
| 2 切分零泄漏 | 通过（训练 ∩ 验证、训练 ∩ 测试、验证 ∩ 测试的组都为空） |
| 3 单批过拟合（64 条、100 步） | 通过：扣掉软标签熵后下降 99.8%（原口径 79.2%，见第 3 节第 6 条） |
| 4 保存 / 重载 | 通过：同批最大绝对误差 0.0 |
| 5 空桶 / 全胜容错 | 通过：全胜子集出报表 AUROC 记 `null`、Markdown 写 N/A；`predict_batch` 跑通（含目录外遭遇 → `<UNK>` 告警） |

冒烟配置：d_model 64、2 层、batch 64、5 epoch、2 个成员 + 5 epoch 基线；合计约 30 s（规格估计 < 60 s）。两次运行数字逐位相同（确定性）。

**验证集指标**（cluster_weighted；括号里是测试集）：

| 指标 | 冒烟（2 成员） | 正式配置（3 成员，早停于第 7~8 轮） | 基线（冒烟 / 正式） |
|---|---|---|---|
| auroc_win | 0.832（0.872） | 0.824（0.864） | 0.779 / 0.788（0.808 / 0.787） |
| brier_win | 0.048（0.046） | 0.049（0.047） | 0.050 / 0.051 |
| ece_win | 0.022（0.029） | 0.021（0.030） | — |
| hp_mae（点） | 7.34（6.97） | 7.28（6.80） | 7.57 / 7.66（7.44 / 7.40） |
| mae_gain% | +3.1%（+6.3%） | +5.0%（+8.1%） | — |
| pot_auroc / pot_ece | 0.777 / 0.045 | 0.787 / 0.028 | — |
| 最大生命 / 金币 MAE（点） | 0.27 / 1.48 | 0.28 / 2.47 | 0.28 / 1.68，0.33 / 1.54 |
| 温度 T | 1.13、1.18 | 1.33、1.32、0.94 | 1.16 / 1.05 |

按遭遇类别（冒烟，验证集 hp_mae 模型 / 基线）：弱 3.27 / 3.39、普通 5.83 / 5.48、精英 12.69 / 13.56、首领 14.76 / 16.32。正式配置总计 74 s。

**能下的结论**：链路正确（损失下降、能过拟合单批、存取一致、报表与推理接口跑通），校准不离谱（ECE 0.02~0.03），在胜负区分与掉血上都不比只看全局的基线差。

**不能下的结论**（数据太少）：验证集只有 22 场败局、14 个组，AUROC 与各分层的差别都在噪声里（普通战一层模型反而比基线差 6%）；正式配置 2~3 轮就到最好、之后过拟合，说明数据量才是瓶颈；mae_gain% 离达标线 +15% / 止损线 +10% 的判定不能用这批数据做；恐惧模式与药水头的水平都没法评。数据全是贪心 / 启发式策略、求解器单次搜索打出来的，与束搜索产出的分布不同。

## 6. 单元测试

`python/tests/test_combat_oracle.py`，23 项，全部通过（实测约 1 s，CPU）：过滤规则、标签（掉血比例、药水掩码、金币）、遗物字符串降级、编码形状与 dtype（无 float64）、目录外 ID → `<UNK>` 并计数、事件战标记、升级查表、补齐到 8 的倍数、超长牌组截断、**从局外轨迹补字段**（补上、日志已有时不碰、牌组对不上不补）、同名日志去重；切分的确定性、精确去重、每簇上限（保留败局）、权重、留出种子、泄漏断言；两种模型的输出形状、**补齐不变性**、HL-Gauss 软标签、败局标签被掩码、小批过拟合、温度拟合；存取逐位一致、`predict_batch`；查询补全（同幕普通战、恐惧模式跨幕首领层号 / 领域 / 进阶之灾）；加权 AUROC（同分、单类为 None、权重等价复制）、ECE 与细桶、全胜报表。

测试数据（`python/tests/data/`）：`combat_sample.combat.jsonl` 是现有日志里截的 7 条（去掉 `policy`、`segments`、`t`、`kernel_terminal` 等）；`dread_sample.combat.json` + `dread_sample.macro.step.json` 是一条恐惧模式战斗与它在局外轨迹里那一步的精简观测；`oracle_catalog_subset.json` 是 v2 目录里这些样本用到的 101 张牌、50 件遗物、10 瓶药水、10 个遭遇。已检查不含本机路径。

## 7. 已知不足与没验证的

- 遗物计数「第一个整数私有字段」的语义没逐件核对；牌的成长值没取。
- 推理端的补全只在测试样本观测上跑过，没有接到束搜索里实际用；`omniscient.dominions` 在本轮数据的观测里还没有（较早的日志），恐惧模式补领域的路径只用构造的观测测过。
- 冒烟的验证集没有恐惧模式。
- 训练批是在 CPU 上补齐再搬到 MPS，正式规模（10 万场以上）时每 epoch 的组批开销没测；`samples.pkl` 用 pickle 存，只作本地缓存。
- 正式配置的超参（30 epoch、patience 5、lr 1e-3）在这点数据上 2~3 轮就过拟合，正式数据上是否合适要重看。
- 耗时都在有其它负载的机器上测，只当量级。

## 8. 希望日志 / 外壳 / 静态目录补的

1. **战斗日志顶层 `dominion`**（规格第 2 节）：现在靠局外轨迹补，束搜索归集的 `combats.jsonl` 若不带轨迹就补不上。
2. **`start.relics` 写成 `[{id, stack, counter}]`**，计数最好按遗物给出明确语义的那个字段，而不是由下游猜「第一个整数」。
3. **`start.deck[i].growth`**（或直接带牌的私有整数字段）。
4. **`affliction` 带层数**（现在恒为空，无从核对形态）。
5. 静态目录：加**领域列表**（词表才能不依赖训练集）、各幕**首领格层号**；`target/m0/catalog.json` 换成 formatVersion 2 的导出。
6. ~~若要严格「同种子不跨集」，请定一下组键是否要带角色（第 4 节末）~~：已定为不带角色，见第 9 节。

## 9. 后续三处改动（2026-12-01，分支 `python/combat-oracle-tweaks`）

出处是 `route-followup-2.md`「协调者的记录」的待办 1。

### 9.1 切分组键去掉角色

- 组键由（模式, 角色, 种子）改为 **（模式, 种子）**：`sha256("{game_mode}:{seed}")` 前 4 字节 % 100，区间不变。同名种子不论角色都在同一侧、同一个组；簇仍是（模式, 角色, 种子, 幕, 遭遇），去重 / 每簇上限 / 权重不变。样本的 `group` 字段变成 `模式|种子`。
- 泄漏检查：组两两不相交之外，**种子名**在训练 / 验证、训练 / 测试、验证 / 测试之间的重合数都**断言为 0**（原来只记训练 / 验证一项）。组键带模式，所以同一个种子名若用在两种模式下仍可能跨集，此时断言会失败——采数据时种子名本就要求互不相同（待办 4）。
- 旧检查点的推理不受影响；旧目录的 `samples.pkl` 是旧切分，重出报表时仍按旧切分。

### 9.2 正则化可调

`train_combat_oracle.py` 加 `--dropout`（缺省 0.05，即 `OracleConfig.dropout`）与 `--weight-decay`（缺省 1e-2），不传时与 v1 行为一致。成员与对照基线用同一组值；单批过拟合检查仍固定 dropout 0、weight_decay 0。取值写进 `train_meta.json`（`config.dropout`、`weight_decay`）和报表备注。

**设计方建议：训练量在 3 万场以下时 dropout 取 0.10~0.15、weight_decay 取 3e-2。**

### 9.3 数据量判据（中途判据）

评测报表 json 加 `data_volume` 字段、md 加「数据量判据」一段：按训练样本量（去重、每簇上限之后的训练集场数）给一行结论。指标是**验证集 cluster_weighted 口径下胜场掉血 MAE 相对 GlobalOnly 基线的改善百分比**（`mae_gain%`）。门槛表只写在 `eval_combat_oracle.py` 的 `DATA_VOLUME_TIERS` 一处：

| 训练样本量（去重后） | 判据 |
|---|---|
| < 1 万 | 只验管线，不下结论 |
| 1 万 ≤ n < 3 万 | ≥ 7% 正常；< 7% 排查特征接线，不停采 |
| 3 万 ≤ n < 10 万 | ≥ 9% 正常；< 9% 暂停扩采，先诊断 |
| ≥ 10 万 | ≥ 15% 达标；10%~15% 未达标，继续排查；< 10% 触发止损 |

单元测试由 23 项增到 27 项（组键不带角色、种子名跨集断言、各档判据各一例、报表判据段落），全部通过（实测约 1 s）。

测试集报表也出这一段，但注明「判据以验证集为准，此处仅供参考」。缺基线或没有胜场时（1 万场以上各档）记「无法判定」。单独重出报表时训练量取 `samples.pkl` 里训练集的场数。

### 9.4 用现成数据重跑（实测，MPS，同机有负载）

数据、命令与第 2 节相同（正式配置），产物在 `target/oracle/full-cfg-groupkey2/`（缺省正则化）与 `target/oracle/full-cfg-groupkey2-reg/`（dropout 0.12、weight_decay 3e-2），各约 70~75 s。

切分变化（组总数 174 → 74：`accept-a10` 的 `ACCEPT-xx` 种子 6 个角色并成一个组）：

| 切分 | 旧组键 场数 / 败局 / 组 | 新组键 场数 / 败局 / 簇 / 组 |
|---|---|---|
| 训练 | 3518 / 205 / 142 | 4034 / 237 / 2836 / 69 |
| 验证 | 438 / 22 / 14 | 105 / 2 / 42 / 2 |
| 测试 | 385 / 24 / 18 | 202 / 12 / 82 / 3 |

新切分下验证集只有 2 个组（标准 `M0-FOOL-06` 93 场、恐惧 `M0D-SILENT-03` 12 场）、2 场败局；测试集 3 个组、全是标准模式。种子名跨集重合 0（断言通过）。

| 运行 | 验证 auroc（基线） | 验证 mae_gain% | 验证 ece | 测试 auroc（基线） | 测试 mae_gain% | 测试 ece |
|---|---|---|---|---|---|---|
| 缺省（dropout 0.05、wd 1e-2） | 0.923（0.887） | −12.3% | 0.051 | 0.904（0.834） | +7.6% | 0.036 |
| dropout 0.12、wd 3e-2 | 0.923（0.887） | −10.6% | 0.040 | 0.914（0.836） | +7.6% | 0.038 |

两次的数据量判据都输出「训练 4034 场（< 1 万）… → 只验管线，不下结论」，与预期一致。**这组数字不能拿来下性能结论**：验证集 2 个组、2 场败局，AUROC 与 mae_gain% 基本由这两个种子决定（验证 mae_gain% 为负、测试为正就是这个原因）；正则化两组之间的差别也在噪声里。新组键下每个组更大、组数更少，在 74 个组的数据上 85/10/5 的哈希切分波动很大，等每局种子名互不相同的新数据进来后才会稳定。

## 10. 束搜索数据（2026-12-02，分支 `python/beam-data-integration`）

整局束搜索（`python/laplace/search/`，`docs/plan/macro-beam-v0-results.md`）的产出接进数据管线。束搜索侧代码没有改。

### 10.1 束搜索一局落了什么（读码 + 对现成产物实测）

一局目录 `<out>/<模式>/<角色>/<种子>/`：

| 文件 | 内容 |
|---|---|
| `combats.jsonl` | 本局**所有分支**（含被淘汰、死亡的分支）**真解**的战斗，外壳标准战斗日志格式（与 `*.combat.jsonl` 同字段），另加 `branch_id`、`depth`（层号）、`host_combat_id`；`combat_id` 换成束搜索自己的编号 `<层>-<任务>-<叶>/c<n>`（只在一局内唯一），去掉了 `route`。同战缓存命中（外壳按开战根指纹裁决）的场次**不写**——缓存回放就是同一场战斗 |
| `best_trajectory.combat.jsonl` / `.macro.jsonl` | 结束后在新进程里照最终分支的动作键从 `reset` 重走（战斗全部走缓存路线）时外壳写的标准日志与局外轨迹；战斗与 `combats.jsonl` 里同根的场次重复 |
| `summary.json` / `layers.jsonl` | 摘要（`combats_true` = `combats.jsonl` 行数）/ 逐层记录（每条分支的 `combat_ids`、淘汰原因等）；没有 `summary.json` 的是半截局 |

`smoke-final` 5 局（实测）：`combats.jsonl` 共 585 场 = 各局 `total_combats_solved`，开战根两两不同（0 个重复根）；按 `layers.jsonl` 归属，这 585 场里最终分支自己真解的 82 场，其余在被截掉（`beam_cut` 299）、死亡（16）、当层幸存但后代被淘汰（181）或没被选为最终分支的另一条通关分支（7）上。最终轨迹 122 场，根**全部**能在 `combats.jsonl` 里找到（其中一部分是最终分支命中了别的分支先解出的缓存）。新字段齐全：顶层 `dominion` / `act_dominion`、`start.relics` 为 `{id, stack, counter, counters}` 对象、每张牌带 `growth`。最终轨迹的 `.macro.jsonl` 与 `.combat.jsonl` 按 `combat_log_id` 26/26 对得上（能用来补字段）；`combats.jsonl` 没有对应的局外轨迹（各分支的局外步在不同外壳进程的快照恢复里走，没有落盘）。`b4`、`b6` 的战斗日志同样带这些字段。

### 10.2 管线怎么吃（`combat_dataset.py`）

- `expand_log_paths`：目录下除了 `*.combat.jsonl`，再找束搜索一局目录（同目录有 `layers.jsonl` 或 `summary.json`）里的 `combats.jsonl`；`best_trajectory.combat.jsonl` 本来就匹配 `*.combat.jsonl`。路径含 `poisoned` 的照旧跳过。
- `dedup_log_files`：贪心日志照旧按文件名去重；束搜索的文件不按文件名去重（每局目录里文件名都一样，旧逻辑会把所有局的 `best_trajectory.combat.jsonl` 去成一份——这是接入前的实际缺陷）。
- `load_records` → `load_beam_seed`：同一个「模式/角色/种子」的所有目录合成一局处理——
  - 以 `combats.jsonl` 为准；**同一个开战根（第一段 `segments[0].rootSha`）只留第一条**（目录按路径排序，目录内按文件次序 = 层号、任务号次序）。同一颗种子的多个目录（重跑、换束宽）也按根合并，重跑得到的同一场自然去掉。开战状态不同（根不同）的同一遭遇是不同样本。
  - `best_trajectory.combat.jsonl` 只用来标来源：根落在最终轨迹里的记 `beam_final`，其余 `beam_other`；它自己的记录与 `combats.jsonl` 同根，丢掉（计 `beam:traj_dup_dropped`）。万一有 `combats.jsonl` 里没有的根，作为 `beam_final` 收进来，并从同名 `.macro.jsonl` 补缺字段（`beam:traj_only`）。
  - `combat_id` 改成 `<角色>-<种子>-<模式>-A<进阶>-beam<束宽>[#目录序号]/<束搜索编号>`，全局唯一；原值存 `beam_combat_id`。
  - 没有 `summary.json` 的目录整个跳过（`beam:incomplete_seed_dirs`）。
- 样本（`normalize_record`）多三个元数据字段：`source`（`greedy` / `beam_final` / `beam_other`）、`branch_id`、`beam_depth`。贪心日志的记录次序、内容与原来相同（单元测试核对）。

### 10.3 切分与降权（`splits.py`，规格 3.5）

- **切分**：组键仍是（模式, 种子）（第 9.1 节）。束搜索同一局的所有分支是同一颗种子，必然同一个组、同一侧；`assert_no_leak` 照旧断言。
- **相关样本**：没有另起规则——规格 3.5 的簇 `(模式, 角色, 种子, 幕, 遭遇)` 正好把「同一局里打同一个遭遇的兄弟分支」归进同一簇（同一幕的遭遇序列由种子定，各分支在同一幕遇到同一个遭遇），走同一套：簇内精确去重 → 每簇最多 4 条（优先 1 条败局、其余按掉血分位）→ 权重 `1/sqrt(m_kept)`、验证口径 `w_cw = 1/m_kept`。训练端本来就用 `w`，不需要改。
- **统计**：`stats["src:<来源>:<项>"]`（`records` / `kept_after_filter` / `dedup_exact` / `cap_dropped` / `kept` / `n_train|val|test`），`beam:clusters`（含束搜索样本的簇）、`beam:clusters_capped`（其中被上限截过的簇）、`beam:root_dup_dropped` 等。`python -m laplace.data.dataset_stats --logs …` 不训练、只建数据集打印这些（与训练入口同一套函数）。
- **评测**：`eval_combat_oracle.py` 的分层表多一张「按样本来源」（cluster_weighted）；旧的 `samples.pkl` 没有 `source` 字段，按 `greedy` 计。

### 10.4 `smoke-final` 上的统计（实测）

`python -m laplace.data.dataset_stats --logs <smoke-final>`：5 局、10 个文件，读入 585 场（最终轨迹的 122 条全部按根丢掉），过滤 0 场，精确去重 3，**每簇上限截掉 89**，留 493 场；簇 139 个，其中 33 个被截过。

| 来源 | 读入 | 过滤后 | 精确去重 | 上限截掉 | 留下 | 训练 | 验证 | 测试 |
|---|---|---|---|---|---|---|---|---|
| beam_final | 122 | 122 | 0 | 10 | 112 | 66 | 0 | 46 |
| beam_other | 463 | 463 | 3 | 79 | 381 | 229 | 0 | 152 |

每局留 91~105 场、权重和 47~54（贪心启发式一局约 20~25 场）。5 颗种子 3 颗落训练、2 颗落测试、验证 0——种子太少，切分比例没有意义。

`smoke-final` + `b4` + `b6` 一起给（17 局完整、1 局半截跳过；14 局在两三个目录里各有一份）：读入 4161 场，按根去掉 975 场重复（`smoke-final` 与 `b4` 那 5 局逐场相同），每簇上限截掉 2181，留 1908 场（beam_final 387、beam_other 1521），518 个簇里 364 个被截过——同一颗种子跑束宽 4 和束宽 6 时同一遭遇的样本更多，上限截得更狠。

**要留意（推断，没有验证）**：束搜索一局的样本数约是贪心一局的 4~5 倍，每簇上限与 `1/sqrt(m)` 只管簇内，不管「一颗种子占多少总权重」。按规格就是这样；正式训练时如果束搜索种子数远少于贪心种子，验证集按种子的波动会很大（一颗束搜索种子约等于 4~5 颗贪心种子的权重）。要不要再加种子级的权重上限，等正式数据的分层报表（按来源一栏）再定。
