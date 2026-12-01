# 跨战资源定价收拢成 `ResourcePricing`（2026-12-01）

分支 `search/resource-pricing`。起点是 [`plan/kernel-readiness-audit.md`](../plan/kernel-readiness-audit.md) 第 3 节，最终形状按 `plan/interface-decisions.md` 第 3 节（与整局系统设计方确认）。内核三个包（`sts2-kernel`、`sts2-content`、`sts2-types`）未改动。

标注：**读码确认**＝逐行读过；**实测**＝本次跑出来的数字；**推断**＝没有直接证据的判断。

## 1. 结论

- 求解器里所有「把跨战资源折成分数」的常量收拢进 `sts2_search::pricing::ResourcePricing`，挂在 `SearchPolicy::pricing`（策略键 `pricing`），可序列化、每个字段可省、省掉取缺省（= 收拢前的常量与规则）。根基线 `RootEvalBaseline::from_state_with_policy` 按这一场的首领折算规则把它解成 `ResolvedPricing`，冻结在 `RootEvalBaseline::pricing`；终选、节点分（胜利分支、未胜分支里共用的长期生命差、快评基础分）、现任解上界、推演药价（经 `compute_net_potion_opportunity_cost_centi`）、评测口径 `outcome.rs` 都从那里取。**每个量只有一个出处**；原来快评基础分里另写的最大生命字面量 `2.0 * weights::HP` 收掉了。
- **缺省值下行为逐位不变（实测）**：社区语料 64 根，生产配置（`prod.json` / 首领 `prod-boss.json`），`--dop 1`，不重解，改前改后节点数、转移数、动作序列、v2、V 逐根相同 **64 / 64**（第一批提交后与补齐整表等字段后各跑一次，都是 64 / 64）。
- **覆盖生效（实测，7 组 15 次求解）**：生命权重、单槽药价 0 / 300、最大生命单价、最终首领计最大生命、金币单价，路线都朝预期方向变；每一次求解器报告的 V（新增的 `stats.solverObjectiveCenti`）与评测口径回放重算的 `metricV2.solverObjectiveCenti` 相同（15 / 15）。
- **上界剪枝**：只要定价破坏单调性（任一档生命权重 < 0、最大生命减少的代价 < 0、终局首领药价或补给抵扣下限 < 0、金币单价 < 0）就整个关掉；整表（单调不减，导入时校验）与任意非负线性权重、最大生命单价下照常剪。金币单价 > 0 与生成药水计价下改为把各自的上界作为松弛加进上界，不再关（第 10 节，分支 `search/pricing-gaps`）。逐项理由见第 4 节。
- **金币**：新加线性单价，缺省 0。内核在偷窃时立即扣掉金币、但不模拟「杀掉小偷战后还回来」，所以金币计价下被偷又追回的金币也算损失——要做准需要内核加一个计数（第 6 节）。

## 2. 字段表

单位：centi = 百分之一点生命（1 点 = 100）。药水价沿用整点生命（与 `potionHpThresholdOverrides`、`growthBudgets`、节点里的药价字段同一粒度）。

| 键（`pricing.` 下） | 含义 | 单位 | 缺省 | 原来写在哪 |
|---|---|---|---|---|
| `hpCentiPerPoint.normal` / `.actClear` / `.runEnding` | 每点终局生命的权重，按本场首领折算规则取一档（普通 / 第 1、2 幕首领 / 最终首领） | centi / 点 | 100 / 35 / 20 | `ActEndingBossPolicy::persistent_hp_scale`（`eval.rs` 原 724-730，已删） |
| `hpCentiPerPointOverride` | 直接给这一场的每点生命权重，顶掉本场那一档 | centi / 点 | 不给 | 新增 |
| `hpValueTableCenti` | 终局生命的价值整表，下标 0..最大生命，越界按两端取；**单调不减，导入时校验，不单调报错**；给了就顶掉线性权重，生命项 = 表[终局生命 + 战后遗物回血 − 复活回血] − 表[开战生命] | centi | 不给（线性） | 新增 |
| `internalBossAdjustments` | 内部首领折算开关。关掉时三档生命权重都取 `normal`（或 `hpCentiPerPointOverride`）、最终首领战付费药按正常机会成本、最终首领战也计最大生命增减 | 布尔 | true（原行为） | 原为硬编码分支 |
| `maxHpGainCenti` | 每 +1 最大生命的价值（喂食那部分不在这里，见成长单价） | centi | 200 | `weights::MAX_HP_GAIN_WEIGHT_CENTI`；快评基础分另一份 `2.0 * weights::HP`（原 `eval.rs:2866-2874`）——两份都已删 |
| `maxHpLossCenti` | 每 −1 最大生命的代价 | centi | 100 | `weights::MAX_HP_LOSS_WEIGHT_CENTI`；快评基础分 `max_hp_loss * weights::HP` |
| `maxHpCountsOnRunEnding` | 最终首领战也计最大生命 | 布尔 | false | 原硬编码 `boss_hp_relief != RunEnding` |
| `goldCentiPerPoint` | 每 1 金币的价值；整场金币净变化（`player.gold` 终局 − 开战）× 单价。终选、现任解、上界按厘精确计；节点里并进整点字段时四舍五入（远离零）（第 10.2 节） | centi / 金币 | 0（不计） | 新增 |
| `potionSlotCost` | 按槽位给的开战药水价值，下标 = 栏位；`null` 或越界回退按种类；夹在 0..=32767 | 点 | 空 | 新增（原只能按种类） |
| `potionSlotCostCenti` | 同上，厘值；某栏给了就顶掉同栏 `potionSlotCost`。终选、现任解、上界按厘精确计，节点里的整点累计取四舍五入、正数至少 1 点；夹在 0..=3276700 | centi | 空 | 第 10.2 节 |
| `internalBossHeuristics` | 节点分 / 遗物目标里按房间类型的首领折算启发式；`null` = 跟随（`internalBossAdjustments` 开且没给整表时开）| 布尔或 null | null（= 原行为） | 第 10.3 节 |
| `potionTierCost.normal` / `.elevated` / `.high` | 按种类的三档缺省价值（血药 max(normal, 最大生命 20% + 1)，龙涎香 max(high, ⌈最大生命 40%⌉)，药水形石头 0） | 点 | 9 / 14 / 18 | `weights::POTION_MINIMUM_HP_SAVED` / `POTION_ELEVATED_VALUE_HP_SAVED` / `POTION_HIGH_VALUE_HP_SAVED` |
| `runEndingPotionCenti` | 最终首领战每瓶付费药的代价（`internalBossAdjustments` 开时） | centi / 瓶 | 50 | `weights::RUN_ENDING_POTION_TIE_BREAK_CENTI`；评测口径瓶装妖精另一份字面量 50（`outcome.rs`） |
| `replacedPotionFloorCenti` | 补给抵扣后药水机会成本的下限 | centi | 50 | `weights::REPLACED_POTION_FLOOR_CENTI` |
| `alchemizeRefillCenti` | 每次炼制补回的价值 | centi | 900 | `POTION_MINIMUM_HP_SAVED * HP_FIXED_SCALE`（`compute_net_potion_opportunity_cost_centi`） |
| `potionRewardCredit` | 栏满且预计有药水掉落时第一瓶的抵扣（白兽雕像 / 闪电战必掉，或按概率） | 点 | 9 | `predict_potion_replacement_hp_credit` 里三处 `POTION_MINIMUM_HP_SAVED` |
| `potionRewardChance` / `potionRewardEliteBonus` | `predictPotionReward` 打开时的掉落概率 / 精英加成 | 概率 | 0.40 / 0.125（f32） | 同上，字面量 |
| `deathSavePremiumPercent` | 复活惩罚：救回的生命按 (1 + 百分比/100) 倍扣 | % | 900 | `weights::DEATH_SAVE_PREMIUM_PERCENT` |
| `defeatValueCenti` | 未胜（战败或到回合上限）路线的固定 V，相对开战；胜负仍在 V 之前按字典序比 | centi | 不给（原结算） | 新增 |
| `generatedPotionCredit` | 战斗中生成、留到终局的药水计价：按种类，最多计开战时空栏数那么多瓶（取价值最高的） | 布尔 | false（计 0） | 新增（原规则：生成药水 0） |
| `growthCentiPerCardInstance` | 成长牌按牌实例的每次成长单价（键 = 根状态牌柄）。**只留字段，求解器不读**：内核只按类别累计成长次数（`GrowthCounters`），不追踪每张牌各成长几次 | centi | 空 | 新增（占位） |

仍在 `pricing` 之外、但同属「资源折分」、且已经能按请求下发的三项（保持原位，说明选择）：

| 键 | 为什么不并进 `pricing` |
|---|---|
| `growthBudgets`（按类别的成长单价，点） | 已是请求字段（宿主 DTO `HostGrowthBudgetsDto`、上游 C# 在发），挪进 `pricing` 会改宿主线格式；按类别是内核现在唯一能追踪的成长粒度。`pricing` 里放了按实例的占位字段 |
| `relicCounterRules`（遗物计数目标，每条 `hpAllowance`） | 同上，且是带优先级的规则表，不是单价 |
| `potionHpThresholdOverrides`（按种类的药价覆盖，夹 0..100） | 现有请求字段；在定价里作为「槽位价没给时」的第二层回退，次序：`potionSlotCost` → `potionHpThresholdOverrides` → `potionTierCost` 与三条特殊规则 |
| `potionRewardReplacementHpCredit`（顶层） | 宿主直接给出的「掉落预测结果」；给了就以它为准，`potionRewardCredit` / 概率只在它没给时用 |

另：`SearchStatistics` 新增 `solverObjectiveCenti` = 选中路线的 V（长期生命差 − 药水机会成本，按本场定价），评测口径的 `metricV2.solverObjectiveCenti` 应与它相同。

## 3. 每个量现在的唯一出处（读码确认）

| 量 | 读它的地方 | 出处 |
|---|---|---|
| 生命权重 / 整表 | `compute_net_persistent_hp_delta_centi`（终选 `evaluate_raw`、节点分胜利分支与未胜分支的长期生命差、`record_victory` 的现任解、上界 `FrozenIncumbentBound::is_pruned`、评测口径两处）；快评基础分；`can_any_paid_potion_improve_on`；评测口径「终局一侧」`hp_value_centi` | `ResolvedPricing::hp_scale` / `hp_delta_value_centi` / `hp_value_centi` |
| 最大生命单价 | 同上的 `compute_net_…`；快评基础分；`can_any_paid_potion_improve_on`（最大生命减少的上界、果汁 +5） | `max_hp_gain_centi` / `max_hp_loss_centi` / `counts_max_hp` |
| 复活惩罚 | `compute_net_…`、`death_save_beam_cost`、`strategic_hp_deficit` | `death_save_premium` |
| 金币 / 生成药水留存 | `evaluate_fast` 并入 `strategic_hp_credit`（于是自动进终选、节点分、剪枝键、评测口径 `solver_view`）与快评基础分；评测口径默认版 | `gold_credit_hp`、`eval::generated_potion_credit_hp` |
| 药水价 | `RootEvalBaseline::root_slot_costs`（按槽位冻结，终选与节点的 `optional_paid_potion_cost` 累加都读它）；根上没药的栏、强制药、`por.rs` 的回退、宿主轨迹报告 | `PotionValuationRegistry::root_slot_cost` / `strategic_hp_cost_for_root(…, &tiers)` |
| 终局首领药价、补给抵扣下限、炼制补回 | `compute_net_potion_opportunity_cost_centi`（终选、节点分、推演 `rollout.rs` 四处、上界、评测口径） | `root.pricing` |
| 掉落预测 | `predict_potion_replacement_hp_credit` | `policy.pricing` |
| 未胜固定值 | `FinalPlanTracker::evaluate_raw`；评测口径 `solver_view` 与默认版 | `defeat_value_centi` |

`rollout.rs` 没有改：推演里的药价修正走 `compute_net_potion_opportunity_cost_centi(…, root)`，定价经 `root` 自动生效；它乘的权重 `potion_cost_weight` 是节点分权重组（启发式），不是定价。

## 4. 上界剪枝在非缺省定价下（读码确认）

现任解剪枝的门槛与上界见 [`search/bound-pruning.md`](../search/bound-pruning.md) 第 1 节：门槛内（回血证明、成长证明成立，没有回血 / 未知生成、成长、遗物目标、强制药）上界 =「从现在起不再掉血、不再回血、不再喝付费药」的 V。逐项：

| 定价项 | 上界是否仍成立 | 处理 |
|---|---|---|
| 线性生命权重（任一档、override） | ≥ 0 时 V 对终局生命单调不减，成立；< 0 时不成立 | < 0 关掉 |
| 生命整表 | 单调不减时 表[当前] ≥ 表[任何更低的终局生命]，成立（战后遗物回血 `monotone_heal_for` 使「生命 + 回血」对生命单调不减，与原先一样） | 导入时拒绝不单调的表；`incumbent_bound_sound` 再查一次 |
| 最大生命减少的代价 | 门槛内最大生命只降不升；代价 ≥ 0 时成立 | < 0 关掉 |
| 最大生命增益的单价 | 门槛内最大生命不会增加，取任何值都不影响 | 照常剪 |
| 药价（槽位 / 按档 / 覆盖） | 夹在 ≥ 0，多喝一瓶机会成本不减；补给抵扣只抵一次 | 照常剪 |
| 终局首领药价、抵扣下限 | ≥ 0 时单调 | < 0 关掉 |
| 金币 | 战斗中可增可减（贪婪之手、偷窃、遗物）。单价 > 0 时上界的金币项取「当前金币 + 根上静态增量上限」（第 10.1 节）；单价 < 0 时减金币反而加分，偷窃数额没有静态界 | > 0 加松弛照常剪；**< 0 关掉** |
| 生成药水留存 | 加分被「开战空栏数 × 最高单瓶价值」封顶 | 加松弛照常剪（第 10.1 节） |
| 复活惩罚 | 复活次数在 V 之前按字典序比，惩罚值不影响剪枝结论 | 照常剪 |
| 未胜固定值 | 现任解只由胜利收紧，未胜路线按字典序必然更差 | 照常剪 |

实现：`ResolvedPricing::incumbent_bound_sound()`，`FrozenIncumbentBound::tighten` / `is_pruned` 和（无调用者的）`is_pruned_by_certified_incumbent` 开头都查它，不成立就不收紧、不剪。

同类的两处「提前收手」也按同样的理由加了门；第 10.1 节把它们改成照实推导的条件（金币不变 / 只增不减、生成药水封顶为 0 时仍成立）。缺省定价下两处门都不生效。

## 5. 仍然写死、不由外部调的量

| 量 | 位置 | 原因 |
|---|---|---|
| 节点分权重组（`victory_hp`、`hp`、来伤、铺垫……）、胜利分支额外的 `net_hp × 2`、成长次数 × 5000、偷窃每点 −1e6 / 放跑 −2e6 | `eval.rs` `EvalWeightSet`、`beam_rank_score_impl` | 节点分是启发式，任务边界不动；它的生命项乘的仍是按定价算出的长期生命差 |
| 首领中途折算（非致死来伤 /4、/5）、肉骨头阈值回血的 `persistent_value_of_recovered_hp`（幕末 ÷5、最终首领 0） | `eval.rs` | 启发式；**可关**：`internalBossHeuristics`（第 10.3 节），外部给了整表或关掉内部折算时缺省跟着关 |
| Offense 模式 55%、首领 28 回合截断、首领节奏搜索 | `eval.rs` / `coordinator.rs` | 首领战节奏，不是资源折算，保留（第 10.3 节） |
| `strategic_hp_deficit`、`effective_optional_potion_burden`、`smart_required_hp_saved` 里按房间类型的折算 | `eval.rs` | 搜索主路径不调用（前一个只在无调用者的 `is_pruned_by_certified_incumbent`，后两个无调用或固定传普通战），不动 |
| 战后遗物回血表（燃烧之血 6、黑血 12、带骨肉 12 / 半血） | `PostCombatRelicHealProfile::from_state` | 是游戏规则的预测，不是定价；该进内核 / 内容层 |
| 生成药水免费（喝掉不付费） | `por.rs` | 规则（防止拖回合刷药）；留存价值另由 `generatedPotionCredit` 开关 |
| 喂食的最大生命按 3 / 4 每杀排除 | `RootEvalBaseline::feed_max_hp_per_kill` | 规则；喂食走成长单价 |
| C# 移植的逐瓶资格判据里的 9（`is_eligible` 一系） | `weights::POTION_MINIMUM_HP_SAVED` | 搜索主路径不调用（读码确认），保留给 C# 对照测试 |
| `potionHpThresholdOverrides` 夹 0..100 | `strategic_hp_cost_with_overrides` | 原接口的约束不改；要更高的价用 `potionSlotCost` |
| 束截断里的「成长 / 遗物领头」配额只在成长预算或遗物目标非空时开 | `pruning.rs` 约 2240 行 | 配额是启发式，不动；金币计价时没有对应的领头名额 |

## 6. 金币与偷窃

- 计价对象是内核里的 `player.gold`（终局 − 开战）。贪婪之手、遗物给的金币、偷窃都会反映在这里。
- **偷窃的衔接（读码确认）**：`ThieveryPower` 偷的时候立即 `lose_gold`，金币记在小偷能力的 `_goldStolen`；小偷死亡时能力被移除（金币转给 `HeistPower` 只发生在地精佣兵一种遭遇），**内核不模拟战后把金币还回来**。所以在金币计价下，「被偷后杀掉小偷追回」与「被偷后小偷逃走」都按损失计，求解器只会倾向于「在偷之前杀掉」。原有的 `theftPolicy = PreserveResources`（未追回 / 放跑按字典序排在 V 之前）仍然独立有效，两者可以同时开。
- 要做准，需要内核加一个计数（另一分支的事，这里不改）：在 `ThieveryPower` 的 `AfterDeath`（`sts2-content/src/powers/batch_n_z.rs` 约 6245 行）与 `HeistPower` 持有者死亡时，把 `_goldStolen` / Heist 数额累加到 `BattleState` 的一个新字段（如 `gold_recoverable_on_victory`）；搜索侧金币净变化改为 `gold − 开战 gold + 这个字段`。
- **与成长单价的重叠**：贪婪之手同时计成长次数（`growthBudgets.handOfGreed`）和金币。给了金币单价时，上层应把 `handOfGreed` 的成长单价设 0，否则重复计。
- **精度**：节点里金币当量仍取整到整点生命并进 `strategic_hp_credit`（转置 / 束截断的支配比较、束内排序用它）；终选、现任解与上界另加厘余数，按厘精确（第 10.2 节）。

## 7. 请求入口与例子

- `sts2 solve` / `bench` 的策略文件：`pricing` 是对象，逐键递归合并（只写要改的字段），`potionSlotCost` / `hpValueTableCenti` 是数组、整体替换。例：[`docs/reference/examples/pricing-policy.json`](examples/pricing-policy.json)（生产配置 + 本场生命权重 0.8、第 0 栏 25 点、第 2 栏 0、最大生命 3 点、金币 0.12 点、复活惩罚 500%）：

  ```bash
  target/release/sts2 solve corpus/community/scenarios/q001-q08-ironclad-ovicopter-normal.json --policy docs/reference/examples/pricing-policy.json --dop 1 --json
  ```
- `solve-host` / 宿主入口：`HostPolicyDto` 新增可选 `pricing`（`deny_unknown_fields` 下必须显式加，已加；`ResourcePricing` 自身也拒绝未知键），映射时 `unwrap_or_default()`。`solve-host` 的重解打分（v2 口径）也带上请求的 `policy.pricing`。例：[`docs/reference/examples/pricing-host-policy.json`](examples/pricing-host-policy.json) 是请求里 `policy` 要并进的部分（关掉内部首领折算、给整表、两栏药价、战败 −200 点、生成药水计价）：

  ```bash
  python3 -c 'import json,sys; r=json.load(open(sys.argv[1])); r["policy"].update(json.load(open(sys.argv[2]))); json.dump(r, open(sys.argv[3], "w"))' \
    corpus/restored/host-requests/q001-q08-ironclad-ovicopter-normal.json docs/reference/examples/pricing-host-policy.json target/req-priced.json
  target/release/sts2 solve-host target/req-priced.json --no-refine -o target/resp-priced.json
  ```
- `sts2-ffi` 通用入口（`solve_in_combat_json`，请求是 `InCombatSolveRequest { policy: SearchPolicy, … }`）：`SearchPolicy` 的 `pricing` 带 `#[serde(default)]`，整体或部分给都行，省掉 = 缺省。

## 8. 验证

### 8.1 缺省不变（实测）

- 单元测试 `pricing::tests::defaults_equal_former_constants` 把每个缺省值钉成原常量（含 `14 == (9×3+1)/2`、`18 == 9×2`、两个 f32 概率逐位相等），`empty_object_deserializes_to_defaults…` 钉住 `{}` 等于缺省。
- 浮点：快评基础分里 `n × (200/100.0) × HP` 与原 `n × 2.0 × HP`、`n × (100/100.0) × HP` 与原 `n × HP` 逐位相同（200.0/100.0 = 2.0、×1.0 恒等）；金币 / 生成药水加分以整数并进原来的整数和，缺省为 0。
- 社区语料 64 根，`prod.json` / `prod-boss.json`、`--dop 1`、不重解、不限时，`--jobs 2`：改前二进制与改后二进制逐根比较节点数、转移数、动作序列、v2 默认版、V，**64 / 64 相同**（第一批提交 `3e73a78` 一次；补齐整表等字段后一次）。

### 8.2 覆盖生效（实测，`sts2 solve --json`，生产配置，`--dop 1`）

| 根 | 定价 | 胜 | 掉血 | 终局生命 | 用药栏位 | 最大生命 | 金币 | 节点 | 求解器 V | 回放 V |
|---|---|---|---|---|---|---|---|---|---|---|
| q009-o037 scrolls-of-biting | 缺省 | 胜 | 0 | 73 | 0,1,2,3,3,2,0,1 | 82→87 | | 74785 | −2600 | −2600 |
| 同上 | 每点生命 0.1（`hpCentiPerPointOverride: 10`） | 胜 | 28 | 40 | 无 | 82→76 | | 79340 | −880 | −880 |
| 同上 | 每点生命 4 | 胜 | 0 | 73 | 1,0,2,3,3,2,0 | 82→87 | | 71209 | −1100 | −1100 |
| q001-q08 ovicopter | 缺省 | 胜 | 16 | 60 | 0 | | | 44041 | −1900 | −1900 |
| 同上 | 第 0 栏 0 点 | 胜 | 14 | 62 | 0 | | | 20314 | −800 | −800 |
| 同上 | 第 0 栏 300 点 | 胜 | 39 | 37 | 无 | | | 44468 | −3300 | −3300 |
| q008-o034 gremlin-merc | 三栏都 0 点（缺省不用药、掉 8） | 胜 | 0 | 47 | 0,1 | | | 409 | 600 | 600 |
| q009-o037 | 最大生命增益 0 | 胜 | 0 | 68 | 0,2,3,3,0 | 82→82 | | 76068 | −3200 | −3200 |
| 同上 | 最大生命增益 30 点 | 胜 | 0 | 73 | 1,0,2,3,3,2,0 | 82→87 | | 76129 | 11400 | 11400 |
| q013-o060 regent-queen（最终首领） | 缺省 | 胜 | 27 | 19 | 0 | 46→38 | | 85672 | −590 | −590 |
| 同上 | 最终首领计最大生命、每点 −20 | 胜 | 41 | 5 | 0 | 46→44 | | 168136 | −4870 | −4870 |
| q012-o052 terror-eel（有贪婪之手） | 缺省（回放金币 +0） | 胜 | 19 | 14 | 无 | | 0 | 41754 | −1900 | −1900 |
| 同上 | 每金币 2 点 | 胜 | 13 | 20 | 0 | | +25 | 21497 | 2800 | 2800 |
| q008-o034 gremlin-merc（偷窃） | 缺省（回放金币 −52） | 胜 | 8 | 39 | 无 | | −52 | 2536 | −200 | −200 |
| 同上 | 每金币 1 点 | 胜 | 8 | 39 | 无 | | −52 | 92964 | −5400 | −5400 |

- 方向全部符合预期：生命便宜 → 不喝药、多掉血（连带丢 6 点最大生命）；生命贵 → 喝药保血；单栏药价 0 → 喝、300 → 不喝；最大生命不值钱 → 放弃 +5、少喝药；最终首领计最大生命 → 用 14 点生命换回 6 点最大生命；金币有价 → 用贪婪之手多拿 25 金币（还多喝 1 瓶药、少掉 6 血）。
- 偷窃根：这一根 52 金币在任何路线下都会被偷光（缺省路线回放也是 −52），所以路线不变、V 平移 −5200；节点从 2536 涨到 92964，是因为金币计价关掉了上界剪枝与「零掉血即停」（第 4 节）。又因为内核不还金币，这一根测不出「追回」（第 6 节）。
- 15 / 15 次求解器报告的 V 与评测口径回放重算的 V 相同。
- 非缺省字段的单元测试：`eval::pricing_tests::hp_table_drives_final_selection`（同一对候选，线性选 45 血 + 1 瓶药、整表在 35 血封顶时选 35 血不喝药）、`non_monotone_hp_table_is_rejected`（单独的定价与整份策略都拒绝）、`internal_boss_adjustments_switch`（最终首领：生命 20%→100%、两瓶药 0.5×2→18 点、最大生命改为计入）、`defeat_value_replaces_non_victory_settlement`、`generated_potion_credit_is_capped_by_empty_root_slots`；评测口径 `outcome::tests::v2_follows_resource_pricing`（槽位、按档、本场权重、最大生命、金币各一条）。

### 8.3 全量单元测试

`cargo test --workspace --release -j 4`：433 通过、0 失败、0 忽略（实测）。宿主请求例子另实测一次：并进 `pricing-host-policy.json` 的请求 `solve-host --no-refine` 成功；把整表改成 `[5,4]` 时宿主入口返回 `Failed`、错误信息指出不单调的位置。

## 9. 局限

- 金币偷窃不能追回（第 6 节）。
- 药价与金币当量的厘精度只到终选、现任解与上界；束内排序、转置支配比较、推演里的药价修正仍用整点（第 10.2 节）。
- 节点分里按房间类型的首领折算现在可关（第 10.3 节）；节点分权重组等启发式仍不跟定价走。
- 成长牌按实例的单价只是占位字段。
- 现有阈值（第 2 阶段是否开付费药、自适应分级「战损 ≥ 18」等）是按 9 点药价调的；定价大幅偏离时这些阈值不再合适（推断，未测）。
- 金币 / 生成药水计价下现任解剪枝不再关（第 10.1 节）；但有减金币来源（偷窃、金印、债务）时「零掉血即停」与「付费药能否改进」两道门仍关，偷窃根 q008-o034 每金币 1 点时节点 33681（缺省定价 2536，剪枝全关 92964）。

## 10. 补缺：金币 / 生成药水下的上界、厘精度、首领启发式开关（分支 `search/pricing-gaps`，2026-12-01）

### 10.1 金币与生成药水计价下保住现任解上界剪枝

**金币怎么变（读码确认）**：内核改金币的只有 `gold::gain_gold` / `gold::lose_gold`（`sts2-kernel/src/commands/gold.rs`）。战斗中的调用者：

| 方向 | 来源 | 数额 |
|---|---|---|
| 加 | 贪婪之手致命击杀非随从、非次要敌人（`colorless_special.rs`） | 20 / 升级 25 |
| 加 | 幸运鱼：每有一张牌进牌组（`batch_a_m.rs`） | 15 |
| 加 | 巨口储蓄罐：进房间（没买过东西时） | 12 |
| 修正 | `ModifyGoldGained`：圆顶礼帽 ×1.25（每件一次）、外质 → 0 | |
| 减 | 窃贼能力（地精佣兵开战时给自己上，`thievery_steal`） | 有多少偷多少，每次至多能力层数 |
| 减 | 金印：回合开始付 3 金币换 1 能量 | 3 / 回合 |
| 减 | 诅咒「债务」：回合末在手 | 10 |

贪婪之手没有 `CanBeGeneratedInCombat` 标记（`generated_ids.rs` 的元数据），战斗中的随机生成不会产生它；复制类效果只能复制场上已有的。

**根上静态增量上限 `GoldBound::gain_cap`**（`pricing.rs`）：没有加金币的来源 → 0；有来源时逐类相加再乘圆顶礼帽（向上取整）、外质清零：贪婪之手在场（任一堆，含消耗堆）记 25 × 30 次击杀（敌人可能被召唤 / 分裂，击杀次数没有能静态算出的界，取明显够大的 30）；幸运鱼记 15 × 20 次；巨口储蓄罐记 12。三者都带成长标记，在场时成长证明（`growth_certified_zero`）本来就不成立、剪枝已关，所以大常数实际上只影响「付费药能否改进」的松弛。`may_decrease` = 有窃贼能力、活着的地精佣兵、金印或债务。

**上界**：门槛内（成长 / 遗物目标为 0）上界的「成长 / 目标加分」一项改为
`松弛 = (当前金币 − 开战金币 + gain_cap) × 金币单价  +  开战空栏数 × 最高单瓶价值 × 100`（centi），
函数 `RootEvalBaseline::pricing_credit_upper_bound_centi`。合法性：终局金币 ≤ 当前金币 + 之后的增量 ≤ 当前金币 + gain_cap，单价 ≥ 0 时金币项单调；生成药水留存加分最多计开战空栏数瓶，每瓶不超过最高单瓶价值（按种类覆盖夹 0..=100、三档、龙涎香 ⌈最大生命 40%⌉、血药 最大生命 20% + 1 取最大）。没有加金币来源时金币松弛 = 已经发生的金币项本身（不会再涨），所以无来源时与缺省定价剪同样多。现任解一侧用的是实际金币项（按厘精确，10.2）。单价 < 0 仍整个关掉（`incumbent_bound_sound`）。无调用者的 `is_pruned_by_certified_incumbent` 比的是整点亏空，没有松弛项，仍按旧判据（`incumbent_bound_sound_without_credit_slack`）。

**两道提前收手的门（照实推导）**：

- 零掉血即停（`can_stop_at_hp_target`）：成立条件是各路线的金币项与留存项相同——金币单价 0，或整场金币不会变（`gain_cap == 0` 且没有减金币来源）；并且生成药水封顶为 0（开战没有空栏）。否则保持关。
- 付费药能否改进（`can_any_paid_potion_improve_on`）：生命上界之外加两项松弛：金币不变 → 0；只增不减且单价 > 0 → 折算(gain_cap) + 1 点（每条路线终局金币 ∈ [开战, 开战 + gain_cap]，两条路线的整点取整差最多多 1）；有减金币来源或单价 < 0 → 不设界、恒为真（付费药可能换来「在偷之前杀掉小偷」）。生成药水 → 加封顶松弛。
- 另：「干净零代价胜利只再看 1 回合」（`best_victory_clean_zero_cost`）在金币会变且计价、或生成药水封顶 > 0 时不成立（零掉血零用药不再是 V 的上限）。

**实测**（`--dop 1`，生产配置并进 `pricing.goldCentiPerPoint`；「全关」= 改动前二进制，金币单价非零时剪枝全关，是参照；「新」= 本节改动后）：

| 根 | 缺省定价节点 | 每金币 0.07 点：全关 节点 / V | 新 节点 / V | 每金币 1 点：全关 节点 / V | 新 节点 / V |
|---|---|---|---|---|---|
| q008-o034 gremlin-merc（偷窃） | 2536 | 48573 / −600 | 16999 / −600 | 92964 / −5400 | 33681 / **−5200** |
| q012-o052 terror-eel（贪婪之手） | 41754 | 41754 / −1900 | 41754 / −1900 | 21497 / 300 | 21497 / 300 |
| q001-q10 defect-knights | 275987 | 275987 / −2900 | 275987 / −2900 | 同左 | 同左 |
| q006-o024 regent-inklets | 21164 | 87190 / −1700 | 21164 / −1700 | 87190 / −1700 | 21164 / −1700 |
| q008-o032 mysterious-knight | 13699 | 47841 / −900 | 13699 / −900 | 47841 / −900 | 13699 / −900 |
| q009-o036 silent-fogmog | 22796 | 81612 / −900 | 22796 / −900 | 81612 / −900 | 22796 / −900 |
| q010-o045 louse-progenitor | 83231 | 83231 / −1000 | 83231 / −1000 | 同左 | 同左 |
| q011-o050 phrog-parasite | 37602 | 41408 / −3800 | 37602 / −3800 | 41408 / −3800 | 37602 / −3800 |

- 6 个普通根（后 6 行）在两种单价下 V 都与全关相同，节点数回到缺省定价的数（没有金币来源，松弛为 0，剪枝与缺省定价逐个相同）；部分根路线不同但 V 相同（打平时的次序）。q001-q10 与 q010-o045 的回血证明本来不成立，全关与否无差。
- q012-o052：贪婪之手在场，成长证明不成立，剪枝在任何定价下都关，节点数不受本节影响（同缺省量级）。
- q008-o034：窃贼在场，零掉血即停与付费药判据按推导保持关，节点数 3 倍降（48573 → 16999、92964 → 33681），但没回到缺省的 2536；每金币 1 点时 V 比全关好 200（全关的那次在节点上限内没搜到）。V 在 0.07 点下为 −600，按厘精确是 −564（10.2，最终二进制）。

### 10.2 药价与金币当量的厘精度

选的是「只在终选、现任解与上界处用厘，束内排序仍用整点」：

- **药价**：新增 `pricing.potionSlotCostCenti`（按槽位的厘值）。根基线另冻结 `root_slot_costs_centi[16]`（给了厘值的栏用它，其余 = 整点 × 100）与开关 `potion_cost_centi_exact`（给了任何厘值时开）。终选（`evaluate_raw`）、现任解（`record_victory_and_tighten`）、上界（展开时的 `net_potion_cost_centi`）按节点已有的 `used_potion_slot_mask ∩ paid_optional_slot_mask` 对厘值求和（`RootEvalBaseline::paid_raw_cost_centi`）；「付费药能否改进」用最便宜一栏的厘值。节点里的整点累计 `optional_paid_potion_cost`（束内排序、置换标签、推演的药价修正）取四舍五入、正数至少 1 点（保证「付费 / 免费」判定与厘值一致）。
- **金币**：金币当量的厘余数（精确值 − 整点 × 100，取值 −50..=50）存进 `StoredFastEval::pricing_residual_centi: i8`，用的是结构原来的 1 字节填充，**结构仍 40 字节，`SearchNode` 不变**。终选与现任解按 `strategic_hp_credit × 100 + 余数` 结算；上界的金币松弛按 `(当前 + 增量上限) × 单价` 不取整。束内排序与支配比较只看整点。
- 评测口径（`sts2-cli/src/outcome.rs` 的 v2 与求解器视角）同步按厘：q008-o034 每金币 0.07 点，求解器 `stats.solverObjectiveCenti` 与回放 `metricV2.solverObjectiveCenti` 都是 −564（= −200 − 52 × 7）。
- **内存与吞吐**：节点结构大小不变（`StoredFastEval` 40 字节、`SearchNode` 160 字节），根基线多一个 `[i32; 16]` 与几个标量（每场一份）。缺省路径只多一次「余数为 0」的加法与一个布尔判断；64 根总耗时见 10.5。
- 单元测试：`eval::pricing_tests::centi_slot_cost_separates_final_selection`（11.99 / 12.01 点两种药价，整点都是 12，终选分别选喝药与不喝药）、`centi_gold_price_separates_final_selection`（每金币 0.07 / 0.06 点，整点都是 1 点）。

### 10.3 首领折算启发式开关 `internalBossHeuristics`

`pricing.internalBossHeuristics`：`true` / `false` 显式开关，`null`（缺省）= 跟随：`internalBossAdjustments` 开且没给 `hpValueTableCenti` 时开（缺省定价 = 原行为）。关掉时下列各处按普通战（`BossHpRelief::None`）算（`RootEvalBaseline::heuristic_boss_relief`）：

| 处 | 在做什么 | 定性 | 关掉后 |
|---|---|---|---|
| 节点分未挡来伤：最终首领 /4、幕末首领 /5（致死仍全额） | 把本回合要吃的伤按首领档折成长期生命 | 资源折算 | 全额 |
| 节点分中途生命项取的那一档（`ongoing_net_hp_delta_centi` 的 `mid_relief`） | 中途局面按首领档的生命权重 | 资源折算 | 取普通档（关掉内部折算时三档本来相同） |
| 肉骨头阈值回血的长期价值（`persistent_value_of_recovered_hp`：幕末 ÷5、最终首领 0） | 遗物目标加分里回血的长期价值 | 资源折算 | 1 : 1 |
| Offense 模式 55%（`bossMidCombatFullHp` 打开时）、首领 28 回合无进展截断、首领节奏搜索 | 首领战节奏 | 不属于定价口径 | 保留 |

实测（6 个首领根，生产配置 + `internalBossAdjustments: false`、`hpCentiPerPointOverride: 60`、`goldCentiPerPoint: 7`，`--dop 1`；只量方向）：

| 根 | 开：节点 / V / 掉血 | 关：节点 / V / 掉血 |
|---|---|---|
| q001-q05 test-subject | 40088 / 600 / 40 | 53255 / 600 / 40 |
| q003-o008 kaiser-crab | 110707 / −780 / 13 | 110726 / −720 / 12 |
| q006-o022 waterfall-giant | 128379 / −2460 / 47 | 128737 / −2340 / 45 |
| q012-o053 vantom | 65085 / −1440 / 9 | 66206 / −1440 / 9 |
| q013-o060 queen（最终首领） | 188822 / −2380 / 33 | 219164 / −2520 / 32 |
| q014-o061 aeonglass | 88758 / −840 / 14 | 95576 / −540 / 9 |

关掉后 3 根 V 更好、2 根相同、1 根（最终首领 q013-o060）更差 140；节点数多 0–16%。样本小，只说明方向：外部定价下去掉重复折算大体有利，最终首领那一根变差的原因没查。

### 10.4 没做到 / 仍缺

- 有减金币来源（偷窃、金印、债务）时零掉血即停与付费药判据仍关；要再收紧，需要「之后最多还会被偷多少」的界（窃贼层数 × 剩余回合）或内核追回金币的计数（第 6 节）。
- 贪婪之手 / 幸运鱼的增量上限是大常数（30 次击杀、20 张牌），不是逐场推出的界。
- 厘精度没进束内排序、转置支配比较与推演。
- 战斗中途获得的遗物（若有）不进 `GoldBound`（根上静态）。

### 10.5 缺省逐位不变

社区语料 64 根，生产配置（`tools/batch_bench.py run --config 'x=PROD --dop 1' --jobs 2`），不重解：改动前（`main` 2a2fcd5）与全部改动后（含第 4、5 条的接口改动）各跑一次，节点数、转移数、动作序列、v2、score 逐根比较，**64 / 64 相同（实测）**。总节点 4881934 两边相同；批跑墙钟 177 s / 146 s（同机另有任务，噪声大，只说明没有明显变慢）。
