# CLI 与场景格式参考（`sts2-cli`）

本文是 LaplaceSpire 底层战斗内核命令行工具 `sts2` 的完整参数、评估口径与场景 JSON 参考手册。项目总览请先看根目录 [`README.md`](../README.md)，内核来源见 [`NOTICE.md`](../NOTICE.md)。

## 目录结构

| 路径 | 内容 |
|---|---|
| `sts2-types` | ID 枚举、标志位、随机数、十进制小数（`rust_decimal`） |
| `sts2-kernel` | 战斗状态、结算引擎、快照导入导出（`LiveStateJson`） |
| `sts2-content` | 卡牌、能力、遗物、药水、怪物的具体实现 |
| `sts2-search` | 战斗搜索（`SearchEngine` / `SearchPolicy`） |
| `sts2-ffi` | C ABI 与 JSON 接口（库名 `sts2_combat_rs`，含常驻句柄） |
| `tools/gen_metadata` | 上游的元数据生成工具 |
| `sts2-cli` | 本工程新增：`sts2` 命令行（`src/main.rs` 参数分发）、场景建局（`src/scenario.rs`）、批跑（`src/bench.rs`）、终局回放与指标（`src/outcome.rs`）、策略文件（`src/policy.rs`）、单步入口（`src/step_host.rs`，`step-host`）、结果对比（`src/compare.rs`）、状态比较（`src/diff_state.rs`）、状态规范化（`src/canonical.rs`，供 `diff-state --canonical`） |
| `scenarios/` | 示例场景与上游基准战斗转写的合成场景，说明见 `scenarios/README.md` |
| `corpus/community/` | 社区真实阵容语料（64 场景）与参照表 `reference.json`（2026-12-01 V3 重建，口径 v2），说明见其 `README.md` |
| `corpus/restored/` | 恢复出的真实原局第 1 回合根（64 场，62 场有宿主请求）与参照表 `reference.json`（2026-12-01 V3 重建，含 C# 老师路线候选），说明见其 `README.md` |
| `tools/lockstep-host` | 本工程新增：Rust 内核 vs 真游戏锁步对拍宿主（C#，链接上游离线宿主源码），忽略名单 `ignore.txt`，运行脚本 `run.sh`，说明见其 `README.md` |
| `docs/` | 设计文档、审计报告、性能剖析、锁步对拍与已知问题，索引见 [`docs/README.md`](README.md) |

> 以上前六项最初源自 CombatSolver 上游提交 `b3398d8e`，自标签 `upstream-pristine` 起已在本仓库正式分叉维护。

## 构建

```bash
cargo build -p sts2-cli
```

产物为 `target/debug/sts2`。

## 用法

### info：版本与 ID 数量

```bash
target/debug/sts2 info
```

### new：按场景建局，导出开战后的根状态

```bash
target/debug/sts2 new scenarios/silent-two-enemies.json -o target/demo-root.json
```

不加 `-o` 时输出到标准输出。导出的根状态顶层另有 `actIndex`、`mapCol`、`mapRow`（来自场景）与 `nextCardHandle`、`nextPowerHandle`、`nextAttackId`（内核的分配计数），导入时还原；没有这些键的旧根状态文件照旧读取（幕与坐标为 0，计数按现存对象重算）。`diff-state --canonical` 不比较这 6 个键（抓取的状态没有它们）。

### solve：求解

```bash
target/debug/sts2 solve scenarios/silent-two-enemies.json --nodes 20000
```

输入可以是场景文件，也可以是 `new` 导出的根状态：顶层同时有 `deck` 和 `enemies` 键视为场景，否则视为根状态。参数：

| 参数 | 默认 | 含义 |
|---|---|---|
| `--beam N` | 60 | 束宽 |
| `--nodes N` | 120000 | 最多展开节点数 |
| `--dop N` | 1 | 并行度（不限时下任意并行度结果逐字相同，见「可复现与验收」） |
| `--time-ms N` | 120000 | 时间预算（毫秒） |
| `--policy F` | 无 | 策略文件，见下 |
| `--refine-turns N` | 0 | 逐回合重解精修，见下面 bench |
| `--refine-mode M` | serial | `parallel` 为分轮并行重解（默认 4 路：主路线第 1~3 回合末 + 1 个备选开局），见下面 bench |
| `--total-ms N` | 无 | 主求解与重解共用的总墙钟预算（`--main-share` 默认 0.7、`--grace-ms` 硬停余量），见 `docs/TIMED-VERSUS-2026-12-01.md` 与 `docs/PARALLEL-REFINE-2026-12-01.md` |
| `--json` | 关 | 输出 `InCombatSolveResponse` JSON（另加顶层 `finalOutcome`，见下面 bench 的终局字段；精修时 `actions` 为最终路线，另加 `refine` 与 `nodesExpandedTotal`），代替文字摘要 |

**策略文件**（`--policy`，`solve` 与 `bench` 都支持）：JSON 对象，对基准策略的部分覆盖，键名是 `SearchPolicy` 的 serde 名字（camelCase），对象逐键递归合并、其它值整体替换，不认识的键（包括嵌在整体替换的值里的）报错；做法与 `tools/policy-lab` 相同，`tools/policy-lab/policies/` 里的文件可以直接用。基准在 `solve` 里是 `SearchPolicy::default()`，在 `bench` 里另把 `timeBudgetMs` 设为 0。命令行上显式给的 `--beam/--nodes/--dop/--time-ms` 覆盖文件里的值。例：

```bash
target/release/sts2 bench corpus/community/scenarios --policy tools/policy-lab/policies/pf-adaptive.json --beam 90 --nodes 2000000 --dop 4 -o target/bench-adaptive90.json
```

**资源定价**（策略键 `pricing`，对象，可只写要改的字段）：求解器把跨战资源折成分数的全部参数——每点终局生命的权重（`hpCentiPerPoint` 三档 / `hpCentiPerPointOverride` / 单调不减的整表 `hpValueTableCenti`）、内部首领折算开关 `internalBossAdjustments`、最大生命单价 `maxHpGainCenti` / `maxHpLossCenti`、金币单价 `goldCentiPerPoint`（缺省 0）、按槽位的药水价 `potionSlotCost`（回退 `potionHpThresholdOverrides` 再回退三档 `potionTierCost`）、终局首领药价、补给抵扣与炼制补回、复活惩罚、未胜固定值 `defeatValueCenti`、生成药水留存开关 `generatedPotionCredit`。缺省值等于收拢前的常量（行为逐位不变）；单位 centi = 百分之一点生命，药水价为整点。宿主请求在 `policy.pricing` 里给同样的对象。字段表、上界剪枝在非缺省定价下的处理与例子（`docs/examples/pricing-*.json`）见 [`docs/RESOURCE-PRICING-2026-12-01.md`](RESOURCE-PRICING-2026-12-01.md)。`solve --json` 的 `stats.solverObjectiveCenti` 是选中路线的 V，与 `finalOutcome.metricV2.solverObjectiveCenti` 相同。

求解后在进程内从同一个根状态把动作序列走一遍，摘要里给出终局生命、用药瓶数、v1 与 v2 折算终局生命、药水栏价值和求解器视角（长期生命差、药水机会成本、V）。文字摘要中，出牌按根状态里的牌柄查牌名；战斗中才生成的牌查不到，显示为 `牌#柄号`。

### solve-host：游戏内求解入口

```bash
target/release/sts2 solve-host corpus/restored/host-requests/q001-q01-defect-the-insatiable-boss.json -o target/resp.json
```

原样调模组在游戏里用的宿主入口（`sts2-ffi/src/host_wire.rs` 的 `solve_in_combat_host_v1_json`），请求 / 响应与游戏内相同。请求带时间预算时**默认另做「主求解 + 并行重解 3 回合」**（只沿主路线 3 路，共用请求的预算，主求解占 0.7，到预算 + 余量硬停）：每一路重解把中途局面导出成请求交给同一个宿主入口，候选从原根回放按 v2 打分，采纳时按回合切点拼接宿主轨迹。`--no-refine` 与旧行为完全相同。说明见 `docs/PARALLEL-REFINE-2026-12-01.md` 第 6 节。

### step：按动作推进状态

```bash
python3 -c 'import json; s=json.load(open("target/demo-root.json")); json.dump({"state": s, "actions": [{"kind": "EndTurn"}]}, open("target/step-request.json", "w"))' && target/debug/sts2 step target/step-request.json
```

请求为 `{"state": <LiveStateJson>, "actions": [...]}`，动作见 `sts2-ffi/src/lib.rs` 的 `OracleActionJson`（`StartCombat`、`PlayCard`、`UsePotion`、`EndTurn`、`ResumeChoice`）。`solve --json` 输出里的 `actions` 可以直接放进请求。响应 `outcome` 为 `Error` / `Unsupported` 时退出码为 1。

### step-host：带宿主静态上下文的单步

```bash
target/debug/sts2 step-host target/step-request.json
```

请求是 `step` 的超集，另可带 `actIndex`、`mapCol`、`mapRow`（整数，均可省略）。`LiveStateJson` 里这三个字段只有 Rust 自己导出时才写（上游抓取器不写），缺省时导入后为 0；`step-host` 照求解入口（`sts2-ffi/src/host_wire.rs` 约 1622-1628 行）在导入后写进 `static_ctx`，再执行动作、导出。三个字段都省略时输出与 `step` 相同（单元测试比对）。响应在 `step` 的基础上多两个顶层键：`hostContext`（实际写入的三个值）和 `derived.costs`（hand/draw/discard/exhaust/play 每张牌的实际费用，`"E<能量>/S<星>"`，X 费写 `EX`；能量用 `ordering::resolve_energy_cost`，星用 `ordering::resolve_star_cost`）。锁步对拍器默认用它。

### bench：语料批跑

```bash
target/debug/sts2 bench scenarios --nodes 20000 -o target/bench-a.json
```

路径可以是目录（取其中所有 `*.json`，按文件名排序，不递归）或单个文件，可给多个；每个文件按 `solve` 的规则识别。根的名字是文件名去扩展名，同名会报错。参数同 `solve`（`--beam` `--nodes` `--dop` `--policy` `--refine-turns`），另有：

| 参数 | 默认 | 含义 |
|---|---|---|
| `--boss-policy F` | 无 | 首领房（根状态房间类型为 Boss）改用这份策略文件；上游生产配置首领房只差 `maxTurns` 40 |
| `--jobs N` | 1 | 同时求解的根数（每根仍按 `--dop`；结果与 `--jobs 1` 逐字相同）。每个求解可占数 GB 内存，并发 8 曾与其它负载叠加把整机内存跑满，建议不超过 2 |
| `-o F` | 无 | 写结果 JSON |

生产配置（社区语料，精修 3 回合）：

```bash
target/release/sts2 bench corpus/community/scenarios --policy tools/policy-lab/policies/prod.json --boss-policy tools/policy-lab/policies/prod-boss.json --refine-turns 3 --jobs 2 -o target/bench-prod-r3.json
```

**逐回合重解精修**（`--refine-turns N`，默认 0 不做，实现在 `sts2-cli/src/refine.rs`）：求解得到路线后，沿当前最好的路线依次在第 2、3、…、N+1 回合开头把前缀定住，从进程内回放得到的中途状态（不经导出/导入）用同一策略重解（回合上限扣掉已过回合），「前缀 + 新后缀」从根整条回放验证，按 v2 口径（胜负优先、再口径值、再终局生命）**严格更好**才换路线，之后沿新路线继续往后。第 t 步只依赖前 t−1 步，所以 N = 5 的结果里 `refine.steps[i].bestAfter` 就是 N = i+1 的结果。额外展开的节点、转移数、耗时都计入 `nodesExpanded` 等合计（`refine.nodesMain` / `nodesExtra` 分开记）。不限时、并行度 1 时结果确定。

**并行重解**（`--refine-mode parallel`，实现同在 `refine.rs`，说明与实测见 `docs/PARALLEL-REFINE-2026-12-01.md`）：分轮——第 1 轮从主求解路线的第 1…N 回合末、外加 `--refine-openings K` 个（默认 1）与主路线第 1 回合末不同局面的备选开局（主求解第 1 回合边界保留下来的束，`sts2-search` 只读导出、按与出牌次序无关的局面去重）同时重解，取严格更好里最好的（并列取最早）；采纳了从第 t* 回合末出发的候选，就从新路线第 t*+1…N 回合末再来一轮。`--refine-lanes`（默认 4，上限 4）同时跑的路数，`--refine-lane-dop`（默认 1）每路并行度；每路并行度 1 时结果与线程调度无关、逐字可复现。结果里每步另有 `round` / `turn` / `kind`，`refine` 另有 `rounds`、`criticalPathNodes`（主求解 + 每轮最长一路，延迟代理）、`lanes`、`laneDop`、`openings`。批跑时 `--jobs` × 路数不要超过 6。调试集（246 根 + 濒死局 44 根）上：串行重解 3 回合遗憾 183.75、濒死 40 胜；并行默认形态 153.00、42 胜，关键路径节点约为串行全部节点的 76%。

`--time-ms` 在 `bench` 里默认 **0 = 不限时**，只靠 `--nodes` 截断。0 的含义取自 `sts2-search`：主束搜索各处都是 `soft_time_budget_ms > 0 && 已用时 >= 预算` 才截断（如 `sts2-search/src/coordinator.rs` 6145 行）。按墙钟截断会让结果随机器负载变化，批跑不要设非 0；若有根以 `TimeLimit` 结束会在 stderr 警告。

结果 JSON 含搜索参数、每根的记录（`won` `hpLost` `startHp` `startMaxHp` `nodesExpanded` `transitionCount` `elapsedMs` `termination` `score` 和完整 `actions`）与汇总。某一根读取或求解失败不会中断整批，该根记为 `error`，最后退出码为 1。表里的掉血是原始 `hpLost`。

**终局字段**：每根求解后在进程内从同一个根状态（不经过导出/导入，开局带待选项的根也能走通）把动作序列走一遍，记录（与上面的字段平铺在同一层）：

| 字段 | 含义 |
|---|---|
| `finalHp` | 打赢时为战斗结束瞬间玩家当前生命；没打赢为 0 |
| `potionsUsed` | max(`UsePotion` 条数, 开战与终局药水栏净减少数) |
| `potionsHeldAtStart` | 开战时持有的药水瓶数 |
| `adjustedFinalHp` | 折算终局生命：打赢 = `finalHp` − 9 × `potionsUsed`；没打赢 = −9 × `potionsHeldAtStart` |
| `metricWon` | 指标用的胜负（回放结果） |
| `finalHpSource` | `replay`；回放走不通时为 `lowerBoundFromHpLost`（与 `tools/reference.py` 的退路相同） |
| `replay` | `ok`、`matchesSearch`（胜负与打赢时的 `hpLost` 与搜索声称一致）、`outcome`、`usePotionActions`、`potionSlotsConsumed`、`hpLost`、`issues` |
| `metricV2` | v2 口径（见下）：`adjustedCenti`（默认口径，百分之一点生命）、`literalCenti`（字面口径）、`potionValueStart` / `potionValueEnd`（开战 / 终局药水栏价值）、`rootPotionsConsumed` / `rootValueConsumed`、`hpScalePercent`、`maxHpStart` / `maxHpEnd`、求解器视角 `solverPersistentCenti` / `solverPotionCostCenti` / `solverObjectiveCenti` |

`adjustedFinalHp` 是 **v1** 口径（每瓶 9 点），与 `tools/reference.py` 的 `metric()` 一致，Rust 侧在 `sts2-cli/src/outcome.rs`（`POTION_HP_COST = 9`）。汇总另有 `adjustedFinalHpTotal`、`adjustedFinalHpV2TotalCenti` 与 `replayIssues`。顶层另有 `policy`（完整生效策略）、`policyFile`、`bossPolicy` / `bossPolicyFile`、`refineTurns` 与 `metricVersion`（2）。旧版结果没有这些字段，`compare` 与 `reference.py` 仍能读。

**v2 口径**（`metricV2`，现行默认）：v2 = 终局生命 + 终局药水栏价值 − 开战药水栏价值；没打赢 = −开战药水栏价值（生命归零、药水全丢、不给补给抵扣）。每瓶药的价值取内核自己的计价（`PotionValuationRegistry::strategic_hp_cost_for_root`，即搜索在根上冻结的每栏代价：9 / 14 / 18 三档，龙涎香 max(18, ⌈40% 最大生命⌉)，血药 max(9, ⌊20% 最大生命⌋ + 1)，药水形石头 0，玩家阈值覆盖优先），不在命令行另抄表。默认口径（`V2Options::ALIGNED`）再按求解器自己的整场结算修正五处：首领战生命缩放（幕末首领 35%、终局首领 20%，终局首领的药水每瓶只计 0.5）、开战药水栏满时的补给抵扣与炼制补回、最大生命增减（+2 / −1 每点）、战后遗物回血（燃烧之血等）、战斗中生成又留到终局的药不计；字面口径（`V2Options::LITERAL`）五处都不修正。瓶装妖精自动触发时按价值扣。取舍与实测见 [`docs/METRIC-REFINE-POTION-2026-11-30.md`](METRIC-REFINE-POTION-2026-11-30.md)。

### evaluate：回放一条动作序列

```bash
target/release/sts2 evaluate corpus/community/scenarios/q009-o037-silent-scrolls-of-biting-normal.json --actions target/bench-prod-r3.json
```

在进程内从根状态回放一条动作序列，输出上面那套终局字段（含 v1、v2、求解器视角）的 JSON。`--actions` 可以是 `PlannedAction` 数组，也可以是 bench 结果或参照表（按 `--name` 找根，默认根文件名）。`tools/reference.py` 用它给旧格式结果和旧参照表补算 v2。

### compare：两次结果对比

```bash
target/debug/sts2 compare target/bench-a.json target/bench-b.json --exact
```

```bash
target/release/sts2 compare target/bench-a.json target/bench-b.json --metric v1
```

按名字配对。默认模式看搜索质量：胜负翻转、净差、改善/退化/不变根数、节点合计变化，并逐根列出有变化的根。`--exact` 用于纯提速改动的验收：每一对的动作序列和展开节点数必须完全相同，否则列出分叉的步数或节点差并以退出码 1 结束；只在一边出现的根也算不通过。

**质量口径**：默认 v2（`--metric v2|v2-literal|v1` 切换），按所选口径的折算终局生命比（胜负按回放结果），净差 = Σ(base 折算 − cand 折算)，**负数为变好**（与旧口径的掉血净值同向），另列两边合计；v2 带小数时显示两位。有一边缺 v2 字段（v2 之前的结果）时退回 v1 并提示；任一边连终局字段都没有时退回旧的掉血口径并以 `!!!` 提示：没打赢的根，上游的 `hpLost` 不统一（有的记全血，有的记 1–2），一律按「损失了开战时的全部当前生命」（`startHp`）计入，净值 = Σ(cand − base)；这个口径对战斗中回过血的根有漏洞（掉血可大于开战生命，「负→胜」会被记成退化）。

**参数一致性**看完整生效策略（结果里的 `policy`；旧格式结果没有，按当前程序的默认策略 + 束宽/节点上限推定并提示）：束宽、节点上限与其它策略键不同都醒目提示，`--exact` 下算不通过；并行度和时间预算不计入，时间预算非 0 时另行警告；`--exact` 下任一边并行度大于 1 会提示（结果来自修复前的二进制才可能不可复现；开了 `useBeamWidthPortfolio` 的醒目提示），见下面「可复现与验收」。

### 可复现与验收

**规则**：不限时（`bench` 默认不限时）时，同一二进制、同一输入的求解结果逐字相同，**与并行度无关**——并行度 1、2、4…… 的节点数、转移数、动作序列、分数完全一样，重复运行也一样（2026-12-01 修复，见 [`docs/DOP-DETERMINISM-2026-12-01.md`](DOP-DETERMINISM-2026-12-01.md)）。所以 `sts2 compare --exact` 的提速验收、建参照表、对拍回归、调试集 / 保留集的前后对比可以用任意 `--dop`；`--jobs` 同时跑多根也与逐根相同。

- 做法：并行波次里的两处记忆缓存（选择探针、回合边界推演）在波次 / 推演批内只读，新结果先放各任务的暂存区，批末按任务序号确定地写入；并行度 1 也走同一套。缓存的淘汰游标在资源池复用时归零，同一根单独解与在批跑里解相同。
- 修复前的二进制（这个修复之前的提交）并行度大于 1 时不保证可复现：生产配置实测个别根节点数随运行变、并与并行度 1 差几个节点（`docs/REFERENCE-V2-2026-11-30.md` 第 1 节）；拿旧结果做 `--exact` 对比时 `compare` 仍会提示。
- 时间预算非 0 时按墙钟截断，任何并行度都不可复现。

### 参照表：重建、遗憾与调试 / 保留划分

三份语料各有一张「已知最好结果」参照表：`corpus/community/reference.json`、`corpus/restored/reference.json`、`corpus/gatekeeper/reference.json`（2026-12-01 V3 重建：候选为生产配置 15 万 / 30 万 / 200 万 × 不重解 / 重解 3 回合 + 15 万重解 5 回合，恢复与守门语料另加 C# 老师路线，社区与恢复语料另增量并入 V2 表里仍更好的旧路线 `v2-legacy`（`reference.py legacy-bench`）；数字、节点上限曲线、主指标基线与增量并入新候选的命令见 [`docs/REFERENCE-V3-2026-12-01.md`](REFERENCE-V3-2026-12-01.md)）。每根记最好结果的来源配置（`best.sourceLabel`）、v2 默认版与字面版、v1、胜负、终局生命、用药、节点数、动作序列，`candidates` 里是各候选配置的摘要；顶层有内核提交 `kernelCommit`、口径 `metric`、生成日期与命令、各候选配置的参数与汇总 `candidateConfigs`、各来源占的根数 `bestSourceCounts`，以及调试集 / 保留集划分 `split`（社区 / 恢复按对局批次交替加 `corpus/split-overrides.json` 强制名单，两份语料同一原局落在同一边；守门语料用冻结的 `corpus/gatekeeper/split.json`，另有守门集）。**以后改搜索只在调试集上调，在保留集上验证。**

批跑用 `tools/batch_bench.py`（每个（配置，根）一个 `sts2 bench` 进程、墙钟上限、逐根落盘可续跑、开跑前看内存，并发不超过 3）。恢复语料走宿主请求：`prepare-host` 把 `corpus/restored/host-requests/` 转成带 `actIndex/mapCol/mapRow` 的根文件（根状态导入会还原这三个键；入库的 `roots/` 没有它们，幕序号会当作 0），`isNonFinalAct3Boss` 为 true 的另写 `<名字>.policy.json`，批跑与回放打分时并进策略：

```bash
python3 -I tools/batch_bench.py prepare-host -o target/ref2/hostroots
```

```bash
python3 -I tools/batch_bench.py run --corpus corpus/community/scenarios --out-dir target/v3/community --jobs 3 --timeout 600 --quiet --config 'prod-r0=PROD --dop 1' --config 'prod-r3=PROD --dop 1 --refine-turns 3'
```

（`PROD` 展开为 `--policy tools/policy-lab/policies/prod.json --boss-policy tools/policy-lab/policies/prod-boss.json`；建表一律加 `--dop 1`；恢复语料把 `--corpus …` 换成 `--host-roots target/ref2/hostroots`，守门语料换成 `--host-roots target/gk/hostroots`。全部候选配置与三份语料的完整命令见 `docs/REFERENCE-V3-2026-12-01.md` 的「复现」。）合并成参照表（`--fresh` 从空表开始并写顶层元数据；`名字=路径` 给来源命名；`--teacher` 把 C# 老师路线回放打分作为候选 `csharp-teacher`，宿主请求的根用 `--teacher-actions hostActions`；`--split batch` 写划分）：

```bash
python3 -I tools/reference.py merge --fresh --split batch --split-overrides corpus/split-overrides.json --sts2 target/release/sts2 --scenarios corpus/community/scenarios --work-dir target/v3/refwork-c -o corpus/community/reference.json prod-r0=target/v3/community/prod-r0.json prod-r3=target/v3/community/prod-r3.json
```

```bash
python3 -I tools/reference.py merge --fresh --split batch --split-overrides corpus/split-overrides.json --sts2 target/release/sts2 --scenarios target/ref2/hostroots --teacher corpus/restored/teacher-csharp.json --teacher-actions hostActions --work-dir target/v3/refwork-r -o corpus/restored/reference.json prod-r0=target/v3/restored/prod-r0.json
```

遗憾（`regret` 另列「生命差」= 参照终局生命 − 本次、「用药差」= 本次 − 参照用药瓶数，分清是血的差距还是药的差距）：

```bash
python3 -I tools/reference.py regret --sts2 target/release/sts2 --reference corpus/community/reference.json target/v3/community/prod-r3.json
```

之后有新搜索的结果，不带 `--fresh`、用 `--reference 旧表 --in-place` 增量并入（逐根取更好、保留划分；新候选要起新名字），见 V3 文档第 6 节。

药水定价扫描（把搜索质量与定价分开看，报告不折算的原始结果）：`tools/potion_price_sweep.py gen` 为每根写「开战药水价格 × F」或「药水全禁用」的策略覆盖，交给 `batch_bench.py run --root-policy-dir`；`summary` 出取舍表。策略文件里的 `potionHpThresholdOverrides`（药水 ID → 价格，覆盖内核计价）整体替换，不再按对象逐键合并。

### diff-state：两份状态按字段比较

```bash
target/debug/sts2 diff-state target/demo-root.json target/demo-root.json --ignore 'rngStreams.*' --by-section
```

两边各自可以是裸 `LiveStateJson` 或 `step` 响应（顶层同时有 `state` 和 `outcome`），后者取 `state` 比较；两边都是 `step` 响应时另比 `rngStreams`、`outcome`、`won`、`pendingChoice`。比较在通用 JSON 上递归进行，不绑定具体字段。

**路径**：对象用 `.键`、数组用 `[下标]`，数组元素带标识字段时附注，如 `creatures[1]{handle=2,monsterId=MONSTER.NIBBIT}.powers[0]{powerId=POWER.WEAK_POWER}.amount`；`*Handles` 类字段的整数值后注牌名或怪物名。数组按位置比较，长度不同先报长度差。数值按十进制精确比较（`1` 与 `1.0` 相同，无容差），`null` 与字段缺失视为相同。

**忽略模式**：对不含附注的路径匹配，`*` / `[*]` 匹配一段，`**` 匹配任意多段，匹配到祖先也算，如 `creatures[*].monster.rng`、`**.floorAddedToDeck`。`--ignore` 可重复，`--ignore-file` 每行一个（`#` 注释）。被忽略的处数在摘要里单列。`--max N`（默认 50）限制文字输出条数，`--json` 输出全部差异（带附注路径、纯路径、两边的值）。

**规范化**（`--canonical`）：比较前把两边状态里的柄号换成内容引用——牌按「牌堆[位置]:牌ID+升级」、生物按 `player` / `c<combatId>`，牌堆数组换成牌的完整内容，`creatures` 换成以生物键为键的对象，并统一几处比较口径（关键词集合排序、默认值私有字段与缺失等价等）。用于比较两次独立抓取或抓取与 `step` 结果，忽略模式按规范化后的路径写。字段表见 `docs/LOCKSTEP-2026-11-30.md`。

**退出码**：无差异 0，有差异 1，用法或读文件错误 2。

### audit-divergence：关键分歧步审计

```bash
target/release/sts2 audit-divergence corpus/community/scenarios/q014-o061-regent-aeonglass-boss.json --policy tools/policy-lab/policies/prod-boss.json --reference target/audit/reference-provisional.json --json-out target/audit/q014-o061.json
```

`--metric`（默认 v2）选 f(k) 的口径；JSON 里的 f 值为点生命（可带小数），「短期更亏」仍按每瓶 9 点估计。给一条参照路线 A（`--reference` 可以是 `tools/reference.py` 的参照表，取 `roots[].best.actions`；也可以是 `sts2 bench` 的结果，取 `roots[].actions`；按 `--name`，默认场景文件名，找根）和被审策略 C（策略规则同 `bench`）。对前缀长度 k，在进程内从根走完 A 的前 k 步得到 S_k，从 S_k 用 C 求解，「前缀 + 后缀」整条从根回放取折算终局生命 f(k)；f(0) 是 C 自己的结果，f(n) 是参照。先算每个回合边界，再在「第一次达到参照」与「此后始终保持」所在的回合里逐动作细化（`--no-refine` 关掉）。达到参照 = f(k) ≥ 参照 − `--tolerance`（默认 0）。

输出曲线、形状（`oneStep` 一步追上 / `multiStep` 之前有部分追回 / `reachThenDrop` 达到后又掉）、关键分歧步 k*（第一个达到、而 k*−1 没达到的位置）处的局面摘要、参照的第 k* 个动作与搜索从 S_{k*−1} 选的第一个动作、两条路线在该回合的出牌与敌人回合后的生命/敌人生命，以及启发式类别。中途求解不经过导出/导入；`maxTurns` 扣掉前缀已过的回合，保持总回合上限不变。

批量跑（建参照、对有遗憾的根逐个审计、汇总）用 `tools/divergence_audit.py`（`table` / `audit` 默认 v2，`--metric v1` 切回；`tools/reference.py` 的 `build` / `merge` / `regret` 同样默认 v2）：

```bash
python3 -I tools/divergence_audit.py --work-dir target/metric/audit --jobs 2 bench
```

```bash
python3 -I tools/divergence_audit.py --work-dir target/metric/audit refbase -o target/metric/audit/refbase.json
```

```bash
python3 -I tools/reference.py merge --sts2 target/release/sts2 --work-dir target/metric/audit/refwork --reference target/metric/audit/refbase.json --metric v2 -o target/metric/audit/reference-v2.json target/metric/audit/bench/{prod,w30,w60,w120,w240,w480,ad60,ad90,ad120,pf30-120-480,pf10-30-120}.json
```

```bash
python3 -I tools/divergence_audit.py --work-dir target/metric/audit table --reference target/metric/audit/reference-v2.json
```

```bash
python3 -I tools/divergence_audit.py --work-dir target/metric/audit audit --bench target/metric/audit/bench/prod.json --policy prod --reference target/metric/audit/reference-v2.json --group prod-v2
```

```bash
python3 -I tools/divergence_audit.py --work-dir target/metric/audit summary --group prod-v2
```

`bench` 的每个（配置，根）单独一个 `sts2` 进程、带墙钟上限（`--timeout`，默认 180 秒，`prod-r5` 即生产配置 + `--refine-turns 5` 按 6 倍），逐根追加到 `<配置>.jsonl`，重跑同一命令续跑。恢复语料用 `bench --corpus corpus/restored/roots --exclude q010-o041-ironclad-hunter-killer-normal`（另给一个 `--work-dir`；这一根在某些配置下会在单个动作里长时间连锁、不受节点上限约束）。

生产配置（上游模组给 Rust 的策略，见 `docs/VERSUS-2026-11-30.md` 第 3 节）是 `tools/policy-lab/policies/prod.json`，首领房用 `prod-boss.json`（只差 `maxTurns` 40）。结果与方法见 [`docs/DIVERGENCE-AUDIT-2026-11-30.md`](DIVERGENCE-AUDIT-2026-11-30.md)（v1 口径）与 [`docs/METRIC-REFINE-POTION-2026-11-30.md`](METRIC-REFINE-POTION-2026-11-30.md)（v2 口径重算）。

### trace-ref：丢路诊断（参照路线在搜索里的去留）

```bash
target/release/sts2 trace-ref target/ref2/hostroots/q012-o051-ironclad-phrog-parasite-elite.json --policy tools/policy-lab/policies/prod.json --reference corpus/restored/reference.json --json-out target/lost/trace-q012-o051.json
```

给一条参照路线（PlannedAction 数组，或 bench 结果 / 参照表里按 `--name` 找的根），从根逐步执行、记下每个前缀状态的规范化哈希（与搜索节点同一函数，与牌柄号和回合内出牌次序无关），装进 `sts2_search::ref_trace` 后照常求解（策略规则同 `bench`，并行度强制 1、不限时，可带 `--refine-turns`）。搜索每碰到这些状态就记一条事件：生成、现任解剪枝、选择树内重复、置换表支配 / 不收、束截断（回合内 / 回合边界短名单 / 回合边界最终，记保留与否、按截断主分数的名次、入围线）、作为父节点展开、参照父节点的每个子动作去向。文字报告逐趟（自适应各级、A / B 两段、败局救援、精修各步）给出参照回合边界保住到第几回合、第一处丢失在哪道关口；被截断时把参照局面与入围线 / 第一名的束排名分逐项比较（`ongoingHp`、`threat`、`setup`……，正数表示参照这一项更高）。「入围线」是保留下来的节点里最低的主分数——束截断按生存 / 速攻 / 铺场等小生境配额挑节点，不是纯按分数，所以分数高过入围线也可能被丢。诊断关着时每个钩子只读一个原子数，开着时不改变搜索结果（有测试）。三根生死题的审计见 [`docs/LOST-ROOTS-2026-11-30.md`](LOST-ROOTS-2026-11-30.md)。

策略键 `defeatRescue`（默认开）：自适应分级全部跑完仍一条胜路都没有时，按同样的级序重搜一遍，每级在找到第一条胜路之前把回合内束放宽到 3 倍；打赢了的根不受影响。

### potion-marginal：药水边际价值

```bash
python3 -I tools/potion_marginal.py run --sts2 target/release/sts2 --corpus corpus/community/scenarios -o target/metric/marginal/community.jsonl --beams 96,64 --force-beams 96 --refine-turns 3 --jobs 2 --timeout 180
```

```bash
python3 -I tools/potion_marginal.py summary target/metric/marginal/community.jsonl --json target/metric/marginal/summary-community.json
```

`run` 调 `sts2 potion-marginal`（生产配置 + 首领策略），每个求解单独一个进程（`--only`），带墙钟上限（`--timeout`，默认 180 秒，超时杀掉并记为超时），每条结果立即追加到 JSONL，重跑同一命令从已有结果续跑；并发默认 2（每个求解内存占用大，并发过多曾把整机内存跑满），开跑前空闲 + 非活跃内存低于 3 GB 会先等。对每个根、开战时持有的每瓶药（瓶装妖精是自动触发的、禁不掉，除外），按每个束宽各求解「正常」「只禁用这一栏（`potionDirectives` 设 `Disabled`）」、在 `--force-beams` 的束宽上另求解「强制用这一栏」，药水不止一瓶时另加「开战药水全部禁用」（战斗中生成的药不受指令影响）；可带精修。`summary` 按（胜负，终局生命）在各束宽里取每种情形的最好，边际价值 = 允许时（正常或强制）的最好终局生命 − 禁用时的最好终局生命（原始终局生命；禁用后由胜转负记「救命」，不进平均），按药水种类、内核计价档位、房间类型汇总，并按求解器的兑换率（生命缩放）数「喝了但不值」「没喝但值得」两类决策错误。

## 与真游戏对拍

`tools/lockstep-host/` 在普通 .NET 进程里跑真游戏 `sts2.dll` 的战斗（沿用上游离线宿主，纯内存存档，不部署模组、不启动游戏），每个步边界抓真游戏状态、交给 `sts2 step` 推进一步，再与真游戏执行同一动作后的状态逐字段比较。构建、运行、参数与忽略名单维护规则见 [`tools/lockstep-host/README.md`](../tools/lockstep-host/README.md)；第一批实测结果（20 场 480 步、50 场 1085 步的差异分类与归因）见 [`docs/LOCKSTEP-2026-11-30.md`](LOCKSTEP-2026-11-30.md)；不每步重新对齐、让 Rust 从自己的状态连走的结果（`--anchor turn|fight`）见 [`docs/LOCKSTEP-FREERUN-2026-11-30.md`](LOCKSTEP-FREERUN-2026-11-30.md)。

## 游戏更新后找出原版改动过的实体

`tools/source-fingerprint/` 给每个实体记下它在原版源码里对应逻辑的指纹（分元数据、数值、升级、各钩子等子块，另有基类与引擎层指纹），基线快照在 `tools/source-fingerprint/baselines/`。游戏更新后重新反编译、`snapshot`、与基线 `diff`，得到按影响排序的需要人工同步的清单。用法见 [`tools/source-fingerprint/README.md`](../tools/source-fingerprint/README.md)，指纹定义、验证结果与局限见 [`docs/SOURCE-FINGERPRINT-2026-11-30.md`](SOURCE-FINGERPRINT-2026-11-30.md)。

## 场景 JSON

字段名为 camelCase，不认识的字段会报错。ID 用内核枚举名（如 `Neutralize`、`RingOfTheSnake`、`Nibbit`），牌名后加一个 `+` 表示升级。牌和遗物除了字符串写法，还可以写成对象（见下）；旧写法照样能读，结果不变。

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `seed` | 字符串 | 是 | | 随机种子 |
| `character` | 角色 ID | 是 | | `Ironclad` `Silent` `Defect` `Regent` `Necrobinder` `Fool` |
| `ascension` | 整数 | | 0 | 进阶等级 |
| `roomType` | 房间类型 | | `Monster` | 如 `Monster` `Elite` `Boss` |
| `encounterId` | 字符串 | | `SCENARIO_<seed>` | 遭遇 ID |
| `encounterIsWeak` | 布尔 | | false | 弱遭遇标志；遭遇 ID 以 `_WEAK` 结尾时总是 true（与内核导入规则一致） |
| `actIndex` | 整数 | | 0 | 幕序号 |
| `totalFloor` | 整数 | | 1 | 总层数 |
| `currentHp` | 整数 | | 同 `maxHp` | 当前生命，须在 1..=maxHp |
| `maxHp` | 整数 | | 角色初始生命 | 最大生命 |
| `maxEnergy` | 整数 | | 角色默认能量 | 每回合能量 |
| `gold` | 整数 | | 0 | 金币 |
| `deck` | 数组 | 是 | | 牌组：字符串如 `"Neutralize+"`，或牌对象（见下） |
| `relics` | 数组 | | 空 | 遗物 ID 字符串，或遗物对象（见下） |
| `potions` | 数组 | | 空 | 按栏位写药水 ID，`null` 为空栏位（可以排在药水前面）；长度不能超过栏位数 |
| `potionSlots` | 整数 | | 3 | 药水栏位数 |
| `enemies` | 数组 | 是 | | 每项见下表，不能为空 |

`enemies` 每项：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `id` | 怪物 ID | 是 | |
| `hp` | 整数 | 是 | 当前生命，须大于 0 |
| `maxHp` | 整数 | | 最大生命，默认同 `hp`；`hp` 不能超过它 |
| `slot` | 字符串 | | 站位名，默认 `slot_<序号>` |

牌对象（除 `id` 外都可省略）。这些都是「进入本场战斗前」的牌组牌状态，写在牌组牌上，开战时由内核复制进战斗牌，表示方式与 `import_live_state` 设置同样字段一致：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | 字符串 | 卡牌 ID，可带一个 `+`（等于 `upgrades: 1`） |
| `upgrades` | 整数 | 升级次数（走内核升级命令；牌升不到这么多级报错）；与 `+` 不能同时写 |
| `enchantment` | 对象 | 附魔：`id`（如 `Sharp` `Nimble` `PerfectFit`）、`amount`（必填）、`status`（`Normal`/`Disabled`，默认 `Normal`）、`privateFields` |
| `affliction` | 对象 | 苦痛：`id`（如 `Hexed`）、`amount` |
| `keywordsAdded` / `keywordsRemoved` | 字符串数组 | 额外加上 / 去掉的关键词（`Exhaust` `Ethereal` `Innate` `Retain` `Sly` `Unplayable` `Eternal`），同一个不能既加又去 |
| `energyCost` | 整数 | 升级之后的基础能量费用；X 费牌和不能打出的牌不能写 |
| `floorAddedToDeck` | 整数 | 入组层数，默认 1（内核的结算不读它） |
| `privateFields` | 对象 | 牌的私有字段，键名用内核写法 `<卡牌ID>.<字段>`（如 `GeneticAlgorithm._currentBlock`） |

遗物对象：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `id` | 遗物 ID | | |
| `isMelted` / `isWax` | 布尔 | false | 熔化 / 蜡制 |
| `stackCount` | 整数 | 1 | 层数，须 ≥ 1 |
| `floorAddedToDeck` | 整数 | 无 | 入手层数 |
| `privateFields` | 对象 | 空 | 进入本场战斗前的私有计数/状态，键名用内核写法 `<遗物ID>.<字段>`（如 `Nunchaku._attacksPlayed`、`VenerableTeaSet._isArmed`）。开战时遗物的开战效果照常触发：写的是战斗前的值，不要写本场开战效果产生的值 |

私有字段的值：整数 → `Int`，布尔 → `Bool`，字符串 → `String`，`null` → 空的可空整数，整数数组 → `IntArray`，`{"nullableInt": n}`、`{"decimal": "1.5"}` 分别为可空整数与十进制数；牌柄、生物柄类字段不支持。键名前缀必须是这张牌 / 这件遗物 / 这个附魔自己的 ID；内核里没有一张已知字段表，键名拼错不会报错，只是不起作用。

场景格式**没有**的：玩家开战已有的能力、星数、充能球；敌人开战已有的能力、格挡、指定首招；单牌星耗改动。前几项都和内核开战时自己会做的事（遗物开战效果、怪物登场时自带的能力、首招选择）重叠，没有一个不重复也不冲突的定义；内核也没有持久的单牌星耗字段（只有本回合覆盖）。

## 已知限制

- 数值硬编码对应游戏 v0.114.0，游戏更新后不会自动跟上。
- 怪物血量不会按游戏规则随机或按进阶调整，必须在场景里手填。
- 场景建局时，随机生成牌、药水、变化用的卡池（`card_generation_pools` 等）都是空的；`solve` 默认也不使用 11 种带随机的药水（策略键 `allowRandomCards` 为 false；名副其实的新名 `allowRngPotions` 输入时等价；它从来不排除任何牌）。依赖这些卡池的效果在场景建局下不能如实模拟。
- 场景只能表达「进入本场战斗前」的牌组与遗物状态；要从战斗中途开始，需要自备 `LiveStateJson`。
- 与真游戏的逐步对拍只做过一批（种子 4026，50 场），已确认的内核错误见 `docs/KNOWN-ISSUES.md`，其余差异的归类见 `docs/LOCKSTEP-2026-11-30.md` 与 `docs/LOCKSTEP-FREERUN-2026-11-30.md`；对拍覆盖之外的机制仍只代表内核自身的模拟。
