# 现任解剪枝（「不可能更好就剪掉」）：机制、实测与余地

2026-11-30。分支 `tool/bound-analysis`（基于当日 `main`）。内核未改。脚本 `tools/bound_analysis.py`，原始结果在 `target/bound/`（不入库）。

标注：**读码确认**＝逐行读过；**实测**＝本次跑出来的数字；**推断**＝没有直接证据的判断。

---

## 1. 机制（读码）

### 1.1 两套「现任解」，只有一套在剪枝

| 结构 | 位置 | 内容 | 用途 |
|---|---|---|---|
| `FrozenIncumbentBound` | `sts2-search/src/pruning.rs:638-796` | 两个界：「零药最好的长期生命差」（`best_zero_potion_hp_delta_centi` + 结束回合）、「总体最好的 V」（`best_overall_value_centi` + 生命差 + 结束回合），单位 centi | **唯一实际生效的现任解剪枝** |
| `PrimaryIncumbentTable` | `pruning.rs:583-632` | 按（用药数, 是否放弃金币）分桶的 `strategic_hp_deficit`，带原子快路径 | 只写不读：唯一读它来剪枝的 `is_pruned_by_certified_incumbent`（`pruning.rs:802-869`）在全仓库**没有调用者**；另一个读者 `select_early_turn_continuation_incumbent` 的返回值在 `coordinator.rs:9600` 被 `let _ =` 丢掉 |

所以统计里的 `incumbentBranchesPruned = total_incumbent_pruned + incumbent_table.branches_pruned`（`coordinator.rs:9816-9817`）后半项恒为 0，前半项全部来自 `FrozenIncumbentBound::is_pruned`。`max_possible_healing_credit`（`pruning.rs:557-565`）只被那个死函数调用，**目前也不参与任何剪枝**。（读码确认）

### 1.2 现任解在哪里产生、怎么共享

- **产生**：每个终局胜利候选在提交时调 `record_victory_and_tighten_precomputed`（`coordinator.rs:4705-4787`，调用点如 5385）。先无条件写 `PrimaryIncumbentTable`（4727），再检查强制药水 / 最少用药 / 禁药模式（4739-4749），通过后调 `FrozenIncumbentBound::tighten`（4752）。
- `tighten` 只接受「干净」的胜利（`pruning.rs:665-675`）：没复活、根上没有回血或未知生成（`has_any_heal_or_unknown_generation`）、没有成长目标与成长预算、没有遗物计数目标、没有强制药水、（保资源模式下）没有被偷资源。比较键 `(V, 生命差, 结束回合)`，与最终选路的 `cmp_eval_cand`（`eval.rs:4352-4392`）在这些根上同序。
- **工作线程之间**：每一波开始前拷贝一份 `let frozen_incumbent = *incumbent;`（如 `coordinator.rs:6261`、5880、6461），本波所有工作线程只读这份副本；本波的胜利在串行提交阶段收紧 `incumbent`，下一波才生效。注释写明目的是让 DOP=1 与 DOP=N 剪枝决定一致（`pruning.rs:634-636`）。代价是一波的滞后。
- **阶段之间（A/B 两段、自适应三级）**：生产配置走 `solve_beam_or_portfolio` 的自适应分支，`shared_incumbent` 在 8807 建一次，以 `&mut` 依次传给第 1/2/3 级（8839、8925、8997），每级内部的 A 段（不许付费药）和 B 段（许付费药）也传同一份（8462、8593）。**前一级的现任解会带入下一级，从第一波起就剪。**
- 不共享的地方：非自适应的束宽组合每个成员新建 `FrozenIncumbentBound::default()`（9145、9173），早期回合侦察（9559）、首领节奏侦察（9674）也各自新建。不影响生产配置。

### 1.3 剪的时候比什么

调用点只有一个：生成子节点时，对**非终局**子节点调用（`coordinator.rs:1908-1929`），被剪就不进转置表、不进束。

`is_pruned`（`pruning.rs:709-795`）：

1. 门槛（任一不满足就不剪）：`cert.healing_certified && cert.growth_certified_zero`，且根上没有回血或未知生成、没有成长目标与预算、没有遗物目标、没有强制药水、不是保资源模式、节点没死。
2. 上界：`compute_net_persistent_hp_delta_centi(当前生命, 战后遗物固定回血, …, 成长加分=0, …)`——即「从现在起一滴血都不再掉、也不再回」的长期生命差；战后回血用 `monotone_heal_for`（BurningBlood 6 / BlackBlood 12，按缺口封顶），与终局 V 的算法（`eval.rs:4071-4088`）一致。
3. 零药界：节点没用过付费药且上界 < 最好零药生命差 → 剪；相等且未赢且当前回合已晚于现任解结束回合 → 剪。
4. 总体界：上界 − **节点当前已付的**药水机会成本 < 最好 V → 剪；V 相等时按生命差、回合打破平局。
5. 节点用过复活（`death_save_use_count > 0`）且已有任一界 → 无条件剪。

### 1.4 「闭包证明」证明什么

`ClosureCertificate::certify`（`pruning.rs:433-554`），在根上算一次（`coordinator.rs:9328`）：

- `healing_certified`：除BurningBlood、BlackBlood、MeatOnTheBone（只在战后回血）外，没有带 `MAY_HEAL` 的遗物；药水栏里没有 `may_heal` 的药和果汁，也没有EntropicBrew / AttackPotion / ColorlessPotion / DistilledChaos（会生成牌）；生物身上没有 `MAY_HEAL` 能力；手牌 / 抽牌堆 / 弃牌堆 / 打出中的牌（**跳过消耗堆**）里没有 `MAY_HEAL` 牌，也没有Alchemize、CreativeAi、HelloWorld、Discovery、WhiteNoise、Distraction、InfernalBlade 这几张生成牌。
- `growth_certified_zero`：同样的扫描，看 `HAS_GROWTH` 标志。
- 证明失败时 `max_in_combat_heal = i32::MAX`；成立时为 0（即「战斗中不可能回血」）。`max_growth_credit` 恒为 0。

实际的标志覆盖面（读码）：卡牌 `MAY_HEAL` 只有喂食（Feed）、NotYet、Spur 三张（`sts2-content/src/cards/ironclad.rs:37-43`、`necrobinder.rs:129-131`），生成表 `generated_ids.rs` 里没有；能力表没有任何能力带 `MAY_HEAL`。因此RegenPower 这类能力**单靠证明是挡不住的**，靠的是第二道门槛 `detect_any_heal_or_unknown_generation`（`eval.rs:1996-2140`）——它手工列出RegenPower / ReattachPower / IllusionPower、二十多张生成牌、四十个左右遗物、十几种药水（含 SkillPotion、PowerPotion、CosmicConcoction、SneckoOil 等，比证明里的四种多）。两道门槛同时要求，所以**统计里 `closureHealingCertified` / `closureGrowthZeroCertified` 为真并不代表剪枝在生效**（见 2.2：4 场两证都成立但被第二道门槛挡掉）。

证明成立与不成立时的做法：两证都成立且第二道门槛也过 → 用 1.3 的上界剪；任一不成立 → 完全不剪（不是放宽上界，而是关掉）。

### 1.5 是否无损（逐项）

结论：**在它生效的根上，按 V 是无损的（读码确认）**——被剪节点的终局 (V, 生命差, 回合) 不可能优于现任解。逐项：

| V 的组成 | 上界怎么处理 | 判断 |
|---|---|---|
| 终局生命 | 取当前生命，假设之后不掉血；门槛保证战斗中不能回血 | 正确的上界（生命只降不升） |
| 战后遗物回血 | `monotone_heal_for(当前生命, 当前最大生命)`，对生命单调不减 | 与终局 V 同一函数，正确；MeatOnTheBone 的「半血加 12」在终局 V 里本来也不计 |
| 最大生命增加 | 用当前最大生命；成长被门槛排除，喂食（Feed）计数按当前值排除 | 门槛内最大生命只降不升，正确 |
| 最大生命减少 | 用当前值，之后只会更低 | 正确 |
| 成长 / 遗物目标加分（`strategic_hp_credit`） | 按 0 计 | 门槛保证终局也是 0（`eval.rs:2738-2769`），正确 |
| 药水机会成本 | 只计节点已付的；之后不喝是最好情况 | 机会成本对用药次数单调不减（`eval.rs:955-992`：补位抵扣只抵一次；炼金术被门槛排除；终局首领按瓶数×0.5），所以「之后可以不喝」已经被正确地算成最好情况 |
| 首领折算 | 同一函数里的 35% / 20% 系数 | 正确 |
| 复活 | 有界就无条件剪 | 门槛内复活来源（LizardTail、FairyInABottle）都会让证明失败，实际走不到；理论上「现任解掉过最大生命而复活路线没掉」时可能误剪（推断，门槛内不可达） |

**上界可能低估（有损）的地方**：在门槛内没有找到。唯一的薄弱点是两道门槛都是手工清单（生成牌、生成药水、回血遗物）；抽查了所有调用 `creature::heal` / `gain_max_hp` 的内容代码（NotYet、Spur、Feed、ChosenCheese / DarkstonePeriapt / DragonFruit、FruitJuice、13 处遗物），都在清单或标志里，但没有对全目录做系统核对（推断：漏项风险低）。

**上界过于宽松（剪得少）的地方**：

1. 门槛是开关不是松弛量：任何回血 / 成长 / 遗物目标都让整场关闭剪枝，而不是在上界里加上「最多还能回多少」。实测 64 场里只有 6 场生效。
2. 第二道门槛偏粗：例如RegalPillow（只在休息处回血）、HeftyTablet、VexingPuzzlebox、能力药水（PowerPotion）都会关掉整场剪枝（2.2 的 4 场就是被这些挡掉的）。
3. 只在子节点生成时检查，用的是上一波冻结的界，同一波里收紧的界要等下一波。
4. `PrimaryIncumbentTable` 与 `max_possible_healing_credit` 写了但没接上。

需要说明：「无损」指不会剪掉比现任解更好的分支，**不等于开关前后结果逐字相同**。剪枝改变了每波的候选集合，束截断后保留的节点、转置表内容、节点预算的消耗都跟着变，后续可能走到不同的路线（2.2 实测 4 场动作序列不同）。由于最终选路有保底（1.7），结果不会低于现任解，但相对「不剪」可以更好也可以更差——束搜索本身不单调。

### 1.6 「达到可接受掉血就停」（HpTarget）

- 判定 `has_reached_acceptable_battle_hp_loss_raw`（`coordinator.rs:8131-8166`）：完整胜利、没死、没复活、强制药水已用、成长 / 遗物目标已满足、**`optional_paid_potion_count == 0`**、本场掉血 ≤ `acceptable_battle_hp_loss`（生产为 0，`lib.rs:317-318`）。波内一旦有候选满足就置 `hp_target_reached`（5407-5435），该波提交完即结束本段搜索（6327-6330 等）。允许付费药时还要求 `can_any_paid_potion_improve_on` 为假。自适应各级的提前退出（8885-8906、8954-8968）用同一判定。
- **喝了药的零掉血路线不会被当成终点**：判定要求付费药为 0（读码确认）。不付费的药（强制、战斗中生成的）机会成本本来就是 0，不影响 V。所以「掉 0 血但喝了药被当终点、而存在掉 0 血不喝药」的情形不会发生。
- 本波内若有多条零掉血胜利，终局跟踪器按 V 取最好（`FinalPlanTracker::would_improve`，`eval.rs:4654`），所以平局只差在更晚回合才能达成的同 V 路线，不影响 V。
- **漏洞（读码确认条件，未实测出实例）**：判定**不检查战斗中能否回血**。`cumulative_hp_lost` 是累计受伤（`eval.rs:2734-2736` 由此推出回血量），而终局 V 用终局生命。根上生命未满且有可用的战斗中回血（NotYet、RegenPower、回血遗物……）时，一条「零受伤但没回血」的胜利会让搜索立刻停下，错过「零受伤且回了血」的更高 V 路线。组合求解那一支（`can_finish_target_portfolio`，8210-8221）额外要求 `cert.healing_certified && recovered_hp == 0`，说明作者意识到这个问题，但自适应分支与波内停止没有这层检查。最大生命减少也不在判定里（零受伤但被扣了最大生命的路线同样会触发）。我给 3 个语料根加了两三张 NotYet分别对比开 / 关 `stopAtAcceptableBattleHpLoss`（6 次求解），加牌改变了抽牌次序，三场都不再零掉血，没能构造出实例。

### 1.7 分级之间有没有保底

**有（读码确认）**。

- `run_adaptive_stage` 只在新结果 `is_better_run_output_with_policy` 时才替换 `selected_best`（`coordinator.rs:8488-8496`、8617-8628、8650-8706）；比较器（8249-8337）在胜负、存活、复活、偷窃之后按 V、生命差……排序，与终局跟踪器一致。
- 现任解 `shared_incumbent` 跨级带入（1.2）。
- 之后的早期回合侦察、首领节奏搜索也都只在 `is_better_run_output` 时替换（9583、9636、9699、9726、9760）。

所以**同一次求解内，后面的级只会持平或更好**。POLICY-LAB 报告里的「束宽越大越差」来自**不同配置各自独立跑**：不同的初始束宽从第 1 级起整条轨迹都不同，提前退出判定也基于不同的第 1 级结果；另外 `is_default_adaptive_profile` 只认 96 / 150000（8772-8773），命令行改了束宽后第 2、3 级的节点上限都变成同一个 `max_nodes`，第 3 级直接关闭，实际是另一套调度（读码确认）。这不是缺保底，而是缺「跨配置的保底」。

另有两处**启发式截断**，与上界无关，可能在 V 上有损（读码确认机制，影响未测）：

- **胜利后的回合上限**：找到 V 最好的胜利（结束于第 T 回合）后，只再搜到 T+4 回合（「干净零代价」时 T+1）就停（`coordinator.rs:6168-6176`、6727-6735、6945 起）。一条更慢、掉血更少的路线（例如防守 8 回合不掉血 vs 3 回合打完掉 10 血）会被截掉。没有策略开关，无法不改内核做对照。
- **第 1 级提前退出**：普通战斗掉血 ≤ 3 且没付费药且第 1 级自然结束就不加宽（8902-8906）。这是预算取舍，不是证明。

---

## 2. 实测

### 2.1 做法

- 二进制：工作副本里已有的 `target/release/sts2`（与当前 `main` 同源）。
- 配置：`tools/policy-lab/policies/prod.json`，首领场（文件名含 `-boss`）用 `prod-boss.json`；`--dop 1`；不做逐回合重解（`--refine-turns 0`），只看一次求解的统计。
- 对照：同一策略再覆盖 `{"accelerations": {"enableClosurePruning": false}}`。
- 范围：社区语料**全部 64 场**两种配置各一次（128 次，单场最多 3 秒，按机器负载规定串行、每次前查 `vm_stat`），另加 6 次 HpTarget 构造试验。下表列其中 20 场，挑法：剪枝实际生效的全部 6 场；其余两证都成立的 5 场；HpTarget 终止的 3 场（与前面有重叠）；再按「普通 / 精英 / 首领 / 弱敌、节点多 / 少、掉血多 / 少」补 7 场证明失败的。汇总数字两种口径都给。
- 复现：

```bash
python3 -I tools/bound_analysis.py run --variant prod corpus/community/scenarios
python3 -I tools/bound_analysis.py run --variant noclosure corpus/community/scenarios
python3 -I tools/bound_analysis.py table
```

### 2.2 逐场表（20 场，实测）

列：节点＝展开节点；现任 / 转置 / 等价＝`incumbentBranchesPruned` / `ttBranchesPruned` / `porBranchesPruned`；证＝回血证明 / 成长证明；V＝`solverObjectiveCenti`。场景名省略 `qNNN-oNNN-` 前缀。

| 场景 | 类 | 节点 | 转移 | 现任剪 | 转置剪 | 等价剪 | 证 | 终止 | 掉血 | 药 | V | 关后节点 | 节点变化 | 关后 V | 动作 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| regent-inklets-normal | 普通 | 20936 | 83610 | 31549 | 11104 | 0 | Y/Y | None | 17 | 0 | -1700 | 87524 | +318% | -1700 | 同 |
| defect-mysterious-knight-event | 事件 | 15125 | 70839 | 14311 | 8102 | 784 | Y/Y | None | 0 | 1 | -1800 | 42791 | +183% | -1800 | 异 |
| ironclad-gremlin-merc-normal | 普通 | 2417 | 6920 | 1883 | 518 | 0 | Y/Y | None | 8 | 0 | -200 | 14578 | +503% | **-300** | 异 |
| silent-fogmog-normal | 普通 | 21763 | 74331 | 8209 | 6519 | 727 | Y/Y | None | 9 | 0 | -900 | 26701 | +23% | -900 | 异 |
| necrobinder-phrog-parasite-elite | 精英 | 35767 | 103079 | 8654 | 17079 | 0 | Y/Y | None | 37 | 0 | -3700 | 39582 | +11% | -3700 | 同 |
| silent-phantasmal-gardeners-elite | 精英 | 60856 | 363624 | 33558 | 30167 | 0 | Y/Y | None | 34 | 0 | -3400 | 105625 | +74% | -3400 | 异 |
| silent-lagavulin-matriarch-boss | 首领 | 152890 | 1163270 | 0 | 130334 | 0 | Y/Y | None | 26 | 1 | -1810 | 152890 | 0 | -1810 | 同 |
| defect-knights-elite | 精英 | 167135 | 774968 | 0 | 70225 | 701 | Y/Y | None | 21 | 1 | -3500 | 167135 | 0 | -3500 | 同 |
| ironclad-louse-progenitor-normal | 普通 | 73470 | 344190 | 0 | 30342 | 0 | Y/Y | None | 0 | 1 | -1200 | 73470 | 0 | -1200 | 同 |
| regent-test-subject-boss | 首领 | 38465 | 1223763 | 0 | 37770 | 0 | Y/Y | None | 0 | 0 | 0 | 38465 | 0 | 0 | 同 |
| defect-sewer-clam-normal | 普通 | 50 | 123 | 0 | 24 | 0 | Y/Y | HpTarget | 0 | 0 | 0 | 50 | 0 | 0 | 同 |
| defect-test-subject-boss | 首领 | 61277 | 467339 | 0 | 41852 | 0 | Y/N | HpTarget | 0 | 0 | 0 | 61277 | 0 | 0 | 同 |
| defect-the-insatiable-boss | 首领 | 23854 | 129540 | 0 | 8520 | 0 | N/N | HpTarget | 0 | 0 | 0 | 23854 | 0 | 0 | 同 |
| defect-axebots-normal | 普通 | 256458 | 1051148 | 0 | 143997 | 0 | N/N | None | 24 | 0 | -2400 | 256458 | 0 | -2400 | 同 |
| silent-knowledge-demon-boss | 首领 | 190501 | 1529836 | 0 | 121081 | 0 | N/N | None | 37 | 0 | -1295 | 190501 | 0 | -1295 | 同 |
| regent-aeonglass-boss | 首领 | 173019 | 2682468 | 0 | 112682 | 0 | N/Y | None | 15 | 2 | -400 | 173019 | 0 | -400 | 同 |
| defect-decimillipede-elite | 精英 | 154856 | 702042 | 0 | 65738 | 0 | Y/N | None | 39 | 0 | -3900 | 154856 | 0 | -3900 | 同 |
| ironclad-waterfall-giant-boss | 首领 | 126600 | 448402 | 0 | 54757 | 0 | N/N | None | 49 | 0 | -1505 | 126600 | 0 | -1505 | 同 |
| ironclad-thieving-hopper-weak | 弱敌 | 2426 | 8849 | 0 | 520 | 0 | N/N | None | 9 | 1 | -300 | 2426 | 0 | -300 | 同 |
| regent-seapunk-weak | 弱敌 | 2623 | 7089 | 0 | 956 | 343 | Y/N | None | 3 | 0 | -300 | 2623 | 0 | -300 | 同 |

这 20 场合计：节点 1,580,488（关后 1,740,425，+10%）；现任剪 98,164、转置剪 892,287、等价剪 2,555。

### 2.3 汇总（64 场全量，实测）

| 项目 | 数 |
|---|---|
| 展开节点合计（开 / 关闭包剪枝） | 4,702,570 / 4,862,507（关后 +3.4%） |
| 转移合计 | 35,146,962 |
| 现任剪 / 转置剪 / 等价剪 | 98,164 / 2,755,496 / 17,019 |
| 回血证明成立 / 成长证明成立 / 两者都成立 | 24 / 15 / 11 |
| 现任剪 > 0（剪枝实际生效） | **6** |
| 两证都成立但现任剪 = 0 | 5（4 场被第二道门槛挡掉：q001-q04 带能力药水；q001-q10、q011-o046 带 RegalPillow（后者另有 ManifestAuthority）；q010-o045 带 HeftyTablet 与 VexingPuzzlebox；q007-o029 只展开 50 个节点、第一条胜利就 HpTarget） |
| 终止原因 | None 61、HpTarget 3；没有 NodeLimit |
| 关闭后动作序列不同 / V 不同 | 4 / 1（V 不同的那场是**开着更好**） |
| 节点 > 150k（确定进入了第 2 级） | 8 场 |

**生效的 6 场**：节点合计 156,864，关掉后 316,801（开着省一半）；单场 1.1 倍到 6.0 倍。这 6 场里现任剪占三类剪枝合计的 57%（单场 34%–78%）。64 场全量里现任剪只占三类剪枝的 3.4%。

**关闭后结果是否相同**：58 场节点数与动作逐字相同（这些场剪枝本来没生效，同时说明 `--dop 1` 下可复现）。4 场不同，逐场：

| 场景 | 首个不同的动作 | 开 | 关 | 解释 |
|---|---|---|---|---|
| q008-o032 mysterious-knight（事件） | 第 2 步 | 掉 0 血、1 瓶药，V -1800 | 同 V，路线不同 | 同 V 的等价路线；剪枝改变了波内候选，束保留与平局次序不同 |
| q008-o034 gremlin-merc | 第 1 步 | 终局 39 血，V -200 | 终局 38 血，V -300 | 关掉后反而差 1 血：被剪的分支空出的束位与节点预算让开着的那次走到了更好的路线 |
| q009-o036 fogmog | 第 18 步 | V -900 | V -900 | 同 V，后段走法不同 |
| q014-o063 phantasmal-gardeners（精英） | 第 29 步 | V -3400 | V -3400 | 同 V，后段走法不同 |

没有一场是「关掉剪枝后找到了更好的 V」，与 1.5 的无损结论一致；但结果不逐字相同，原因是束搜索的保留随候选集合变化（1.5 末段）。这与 POLICY-LAB 束宽 60 时「关闭包剪枝 7 根不同、遗憾 485→489」同向。

### 2.4 拿不到的数

- **分到了第几级**：`solve --json` 不输出。只能确定节点 > 150k 的 8 场至少进了第 2 级；≤150k 的不能判断（第 1 级可能提前耗尽）。建议在 `SearchStats` 加 `adaptiveStagesRun: u8`（在 `solve_beam_or_portfolio` 每次调 `run_adaptive_stage` 后加一）。
- **第一条能赢的路线出现前后的剪枝率**：统计不分阶段。现任剪按定义只在第一条「干净」胜利之后发生；转置 / 等价剪枝前后各多少拿不到。建议加 `nodesAtFirstCertifiedIncumbent`（`FrozenIncumbentBound::tighten` 第一次返回真时记下 `expanded_nodes`）以及 `ttPrunedAfterIncumbent` / `porPrunedAfterIncumbent`。
- **被舍弃分支的总数**：束截断丢弃的节点不计数，所以「现任剪占全部被舍弃分支的比例」只能给「占三类显式剪枝」的比例（上面的 3.4% / 57%）。建议加 `beamTruncated`（`prune_wave` 输入数减输出数之和）。

---

## 3. 还有多少余地

### 3.1 把上界做紧能多剪多少

- **在已生效的根上，余地很小（推断，有依据）**：现在的上界就是「从现在起一滴血都不掉」，正是评审说的「即使之后不掉血也追不上」。束里留着的这类节点只剩「与现任解同一波生成、还没被冻结界看到」的那一波，下次展开时它们的子节点会被剪。再紧就需要「未来必然掉的血」的下界（敌人下回合意图减去最多能叠的格挡），那是另一类分析，量级估不出。
- **余地主要在让剪枝生效的根更多**：64 场只有 6 场生效，53 场是证明失败、4 场是被粗门槛挡掉。把开关改成松弛量：上界 += 剩余回血来源的上限（按牌堆里实际剩的 NotYet 张数 × 13、RegenPower 层数之和、回血遗物每场上限……，并以「最大生命 − 当前生命」封顶）+ 剩余成长预算上限 + 遗物目标加分上限。生效根上实测是省一半节点；扩到更多根后能省多少**估不出来**：
  - 上界里一旦有「可回到满血」量级的松弛，几乎剪不掉任何东西（现任解通常也掉了血），所以收益取决于回血上限能算多紧；
  - 被第二道门槛挡掉的 4 场里至少 RegalPillow、HeftyTablet 这类与战斗中回血无关的遗物可以直接放行，这 4 场能否像生效的 6 场一样省节点，要放行后实测。
- **最小插桩**（估量级用，不改行为）：在 `coordinator.rs:1908` 的检查旁边加一个影子计数——维护一份忽略第二道门槛、忽略证明、只在 `tighten` 里同样忽略门槛的影子界，统计 `wouldPruneIfUngated`；再按「上界 + 剩余回血上限」统计 `wouldPruneWithHealSlack`。这两个数之比就是放宽门槛与加松弛的潜在收益。

### 3.2 束内保留改用上界？

推断，不建议作为主排序：在生效的根上，上界 = 当前生命差 − 已付药价，和启发式评分里的生命项高度相关，不提供新信息；真正能区分好坏的是「之后会掉多少血」，上界恰恰不知道。可做的是反方向的小改动：**束截断前先用冻结界把必败的候选剔掉**（现在只在生成时检查，截断时不查），这样它们不占束位。这同样会改变保留结果（2.3 q008-o034 那种扰动），需要语料回归。「上界高但启发式低就强制保留」在当前上界下等于「掉血少就保留」，与生命项重复，收益存疑。

### 3.3 让「找到可行解之后只会越来越好」成立，最少要改哪几处

评审的说法在束搜索里只能做到「不低于现任解」，做不到「每多搜一点都变好」（束截断本身不单调，2.3 已实测扰动）。按「不低于已找到的最好」理解，现状和最小改动：

1. **同一次求解内的保底：已经有**（1.7），不用改。
2. **HpTarget 补检查**（有损修复）：`coordinator.rs:8131-8166` 与 8188-8208 的判定加上「战斗中不可能回血」（`cert.healing_certified && !root.has_any_heal_or_unknown_generation`）或「已回血到上限」，以及最大生命未减少；自适应提前退出 8885-8906 / 8954-8968 跟着生效。风险：有回血的根会多搜（不再提前停），节点和耗时上升；要跑语料看停机率变化。
3. **胜利后回合上限改成界判定**：`coordinator.rs:6168-6176`、6727-6735、6945 起的 `T+4` 改为「当前前沿所有节点的上界都 ≤ 现任 V 才停」，或在门槛不成立的根上保留现状。风险：门槛外的根没有可靠上界，只能维持启发式；门槛内会多搜几回合。
4. **跨配置保底**：如果要「换更宽的配置不比窄的差」，把窄配置作为同一次求解的第一级（已是自适应 / 内置组合的做法），并把非自适应组合成员的 `FrozenIncumbentBound::default()`（9145、9173）改成共享一份、结果按 `is_better_run_output` 取最好。风险：共享现任解会改变成员的搜索轨迹（同 2.3 的扰动）。
5. **（可选，扩大剪枝覆盖）** 把门槛换成松弛量（3.1），并接上或删掉 `PrimaryIncumbentTable` / `is_pruned_by_certified_incumbent` / `max_possible_healing_credit` 这套死代码，修正 `incumbentBranchesPruned` 的含义。风险：松弛量算错就从无损变有损，需要逐项单元测试（每种回血来源的上限）。

---

## 4. 待并入已知问题

按 `docs/KNOWN-ISSUES.md` 条目格式（这些是搜索侧问题，「原版值」写期望行为）。**未直接改 `KNOWN-ISSUES.md`。**

### 「达到可接受掉血就停」不检查战斗中回血 has_reached_acceptable_battle_hp_loss（搜索）

- **Rust 位置**：`sts2-search/src/coordinator.rs:8131-8166`（波内判定）、8188-8208（自适应各级提前退出）；对比 8210-8221 `can_finish_target_portfolio` 多了 `cert.healing_certified && out.recovered_hp == 0`
- **Rust 值**：只看本场累计受伤 ≤ `acceptable_battle_hp_loss`（生产 0）、未付费用药等，不看能否在战斗中回血、最大生命是否减少；满足即停止本段并跳过后续加宽
- **原版值**：不是原版行为问题；按求解目标 V（用终局生命），根上生命未满且有战斗中回血时，零受伤不等于 V 最优
- **影响判断**：不确定。条件读码确认；社区 64 场里 3 场 HpTarget 终止，用往牌组加 NotYet 的方式构造实例 3 次都因抽牌次序改变而没有触发（实测），未证明语料里发生过
- **来源**：现任解剪枝分析，2026-11-30；见 `docs/BOUND-PRUNING-2026-11-30.md` 1.6

### 胜利后只再搜 4 回合的截断（搜索）

- **Rust 位置**：`sts2-search/src/coordinator.rs:6168-6176`、6727-6735、6945 起（`turn_cap = win_turn + 4`，干净零代价时 +1）
- **Rust 值**：找到 V 最好的胜利后，超过其结束回合 4 回合的分支全部停止展开，与上界无关
- **原版值**：不是原版行为问题；V 不惩罚回合数（只作平局键），更慢但掉血更少的路线可能更好
- **影响判断**：不确定。没有策略开关，不改内核无法对照
- **来源**：现任解剪枝分析，2026-11-30；见 `docs/BOUND-PRUNING-2026-11-30.md` 1.7

### 现任解分桶表与认证剪枝函数是死代码，统计口径含恒零项（搜索）

- **Rust 位置**：`sts2-search/src/pruning.rs:583-632`（`PrimaryIncumbentTable`）、802-869（`is_pruned_by_certified_incumbent`，无调用者）、557-565（`max_possible_healing_credit`，只被前者调用）；`coordinator.rs:9600`（`let _ = select_early_turn_continuation_incumbent(...)`）、9816-9817（统计相加）
- **Rust 值**：表只写不读，`branches_pruned` 恒为 0；`closureHealingCertified` 为真不代表剪枝生效（还要过 `has_any_heal_or_unknown_generation` 等门槛）
- **原版值**：不是原版行为问题
- **影响判断**：大概率无影响（不改结果），但会误导分析：社区 64 场里 11 场两证都成立，实际只有 6 场在剪（实测）
- **来源**：现任解剪枝分析，2026-11-30

---

## 5. 不确定的地方

- 门槛清单的完整性只抽查了直接调用回血 / 加最大生命的代码，没有对全部卡牌、遗物、药水逐一核对「能否间接生成回血来源」。
- HpTarget 漏洞没有构造出实例，影响大小未知。
- 「胜利后 4 回合截断」的实际损失未测（需要改内核加开关）。
- 只测了社区语料、`--dop 1`、不做逐回合重解；生产批跑常用 `--refine-turns 3` 与 `--dop 4`，没测。
