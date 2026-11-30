# 守门语料筛选、划分与扩容量尺的工具准备（2026-12-01）

分支 `tool/gatekeeper-yardstick`（从主线 `3b3b472` 切出）。这一步**只做筛选、划分和工具**，不建最终参照表（搜索代码另有任务在改，等它合入后按第 6 节的命令建表）。内核五个包没动；`sts2-cli` 只给 `sts2 bench` 的每根结果加了两个字段（第 3.1 节）。除标「推断」处外都是实测；全部批跑 `--dop 1`、不限时、每根墙钟上限 600 秒、`--jobs 3`、逐根落盘。

## 1. 结论

- **根的形式：走宿主请求**（`host-requests/` 经 `batch_bench.py prepare-host`）。5 根对照里两种形式只在 3 根「第 3 幕非终局首领」（`isNonFinalAct3Boss`）上不同，原因是只有宿主请求带这个标志（第 2 节）。
- **分类（387 根）**：平凡 **36**、两遍都输 **30**、其余非平凡 **321**（非平凡合计含输掉的 **351**）；出错 0。最大单根常驻内存 348 MB。
- **r0 对 r3（单次搜索还丢多少）**：重解 3 回合在 **75 根**上更好（其中 73 根 v2 严格更高，2 根同 v2、原始终局生命更高）、**没有一根更差**；v2 合计 **+392.70**（24412.05 → 24804.75），由负转胜 2 根（都在保留集）。按房间类型：普通 154.0（39 根）、精英 114.0（12 根）、首领 124.7（22 根；按生命折算比例还原成原始生命量纲约 380，辅助数字）。调试集 160.8（33 根）、保留集 231.9（40 根）、守门集 0。
- **划分**：非平凡 351 根 → 调试集 **176** / 保留集 **175**，79 个生成单元（同遭遇 / 同卡组模板的连通分量）不跨集；平凡根全部 36 根做守门集（不足 40）。两集的房间类型 33/35/108 对 32/33/110（首领 / 精英 / 普通），难度桶几乎逐桶相等（见第 5.2 节）。
- **恢复 / 社区语料的划分**：加了入库的强制名单 `corpus/split-overrides.json`（带原因），`q003-o008` 与 `q013-o058` 两份语料里都从保留集移进调试集；`q001-q01`、`q012-o051` 核对本来就在调试集。成绩部分逐字没动（第 5.3 节）。
- **工具链**：`batch_bench.py` / `reference.py` / `reference_report.py` 在守门语料上跑通了建表（试建，不入库）、遗憾、按调试集 / 保留集 / 守门集与房间类型分栏汇总、两条轨并排。建表预计 **40–60 分钟**（第 6 节）。

## 2. 两种根形式的比较与选择

`roots/` 与 `prepare-host` 平铺后的宿主请求根逐键比较：387 根只有 `runModelIds` 不同（宿主请求是 `["RUN.MULTIPLAYER_SCALING_MODEL"]`，入库根是空表；这个模型在内核里不挂任何钩子，`sts2-content/src/dread_blitz.rs`）。另外宿主请求顶层的 `isNonFinalAct3Boss` 为真的 3 根，`prepare-host` 写成旁置策略并入批跑；入库根没有这个信息。宿主请求的 `priorBattleHpLost` / `potionRewardReplacementHpCredit` / `initialBrightestFlameMaxHpSpent` 在 387 根里全是 0，`hasMurderousModifier` 全是假，两条路一样。

5 根对照（生产配置，`prod-r0` 与 `prod-r3`，v2 / 节点）：

| 根 | 类型 | `roots/` r0 | 宿主 r0 | `roots/` r3 | 宿主 r3 |
|---|---|---|---|---|---|
| `s4026-high-risk-f020` | 第 3 幕首领，非终局 | 胜 19 / 19314 | 胜 95 / 18762 | 胜 19 / 67902 | 胜 95 / 64297 |
| `s7001-sweep-f008` | 第 3 幕首领，非终局 | 负 −1.5 / 241653 | 负 −71 / 245106 | 负 −1.5 / 799326 | 负 −71 / 807753 |
| `s7001-sweep-f020` | 第 3 幕首领，非终局 | 胜 −0.1 / 131131 | 胜 −3 / 144775 | 胜 3.8 / 399847 | 胜 −3 / 513953 |
| `s7002-sweep-f003` | 精英 | 胜 76 / 97158 | 相同 | 胜 76 / 146792 | 相同 |
| `s7003-all-f010` | 普通 | 胜 96 / 28771 | 相同 | 胜 96 / 34318 | 相同 |

不同的正是这 3 根：没有 `isNonFinalAct3Boss` 时按终局首领结算（生命按 20% 计），有时按非终局（35%，且非终局首领的搜索目标不同），节点与路线都变。其余两根逐字相同。**选宿主请求**：它带真实模组发给求解器的全部字段（与恢复语料一致，参照表只适用于这条路）；入库 `roots/` 少了 `isNonFinalAct3Boss`，对这 3 根是错的口径。

## 3. 做法

### 3.1 批跑与工具改动

- `cargo build -p sts2-cli --release -j 4`（`Finished`、无 `error`）；`python3 -I tools/batch_bench.py prepare-host --host-requests corpus/gatekeeper/host-requests -o target/gk/hostroots`。
- 两遍：`prod-r0 = PROD --dop 1`、`prod-r3 = PROD --dop 1 --refine-turns 3`（`PROD` = `prod.json` + 首领房 `prod-boss.json`）。774 个求解墙钟约 10 分钟（同机另有求解任务）；单根墙钟 r0 中位 0.5 秒、P95 5.2 秒、最长 36 秒，r3 中位 0.8 秒、P95 13.2 秒、最长 99.5 秒（只作估算，不是性能测量）。回放问题 0。
- `sts2 bench` 每根结果新增 `closureHealingCertified` / `closureGrowthZeroCertified`（`sts2-cli/src/bench.rs`，取主求解 `SearchStatistics` 里搜索在根上算的 `ClosureCertificate`；旧结果读进来是空，`compare` 测试同步）。
- `batch_bench.py`：并发上限 2 → 3；每个求解经 `/usr/bin/time -l` 运行，峰值常驻内存记成 `maxRssMb`，超过 `--max-rss-gb`（默认 4）就不再开新求解并以退出码 3 结束；错误信息去掉 `time` 的统计行。

### 3.2 分类（`tools/gatekeeper_split.py`）

- **平凡**：两遍都胜、`hpLost == 0`、`metricV2.rootPotionsConsumed == 0`（开战药水一瓶没喝；战斗中生成的药不算付费）、`maxHpEnd == maxHpStart`，且两遍的闭包证明都为真。依据：闭包证明是搜索做「已证上界剪枝」用的保守判断（`sts2-search/src/pruning.rs` `ClosureCertificate::certify`）：遗物（战后回血的燃烧之血类除外）、药水、能力、牌堆里任何一张带「可能回血 / 可能加最大生命」标记的牌，或任何能生成牌 / 药的来源，都会让证明失败。证明成立时终局生命不可能高于开战生命，零掉血零耗药就已是最优（v2 的药水项也不会更高）。
- **两遍都输**：`metricWon` 两遍都假。
- **其余**：非平凡（含两遍都输）。

### 3.3 划分

- **生成单元**：上游 `FuzzScenarioGenerator` 的 sweep 类每场的卡牌 / 遗物 / 药水 / 遭遇按种子洗过的队列顺序抽取，场次之间近似独立；角色、模式、进阶、幕由场次编号决定（各种子相同，是分层而不是相关）。专项场景（synergy / high-risk-synergy）是固定卡组模板，**两个 phase 里同名模板是同一套卡组**（如 `synergy_v01140_my_shinies_hard_to_kill_osty_026` 与 `hr_synergy_…_127`）。所以按「同遭遇 ID」与「同卡组模板」做并查集，连通分量是一组：非平凡根 79 组，最大一组 20 根（`EXOSKELETONS_NORMAL` 把多个专项模板连在一起），其余 ≤ 11。
- **平衡**：组从大到小（同大小按随机种子 20261201 洗牌后的次序），每组放进使差距最小的一边，再做局部搜索（单组换边、两组互换，下降就接受）。差距 = Σ 维度权重 × Σ 取值（调试集计数 − 保留集计数）² + 根数差²；房间类型 2、角色 1、phase 1、难度桶 2。难度桶取 `prod-r3` 的结果：输 / 输·时限 / 掉血 0 / 1–5 / 6–15 / 16–30 / 31+。「输·时限」是战斗假人事件（`BATTLEWORN_DUMMY_EVENT_*`）时限内没打完（`termination = EventDefeat`），不是死亡，单列一桶。
- **强制进调试集**：`corpus/gatekeeper/force-debug.json` 里的根连同整组先放进调试集，再平衡其余各组。名单是划分前或划分过程中逐根看过的 21 根：第 2 节对照的 5 根，和第 4 节追踪过的 17 根（`s7001-sweep-f008` 两处都有）。
- **守门集**：平凡根按房间类型比例（最大余数法）抽 40 根；平凡根只有 36 根，全部进守门集。
- 划分文件 `corpus/gatekeeper/split.json` 记规则、种子、输入批跑的配置与汇总、分类计数、三集名单、两遍都输的名单、每根的生成单元、各集分布。`--check corpus/gatekeeper/split.json` 重算并比对，当前一致。**划分已冻结**：建参照表或改搜索后不要用新结果重跑划分（难度桶与分类用的是这次的生产配置结果）。

## 4. 两遍都输的根（30 根：调试集 18、保留集 12）

调试集的 18 根（12 根死亡、6 根战斗假人超时）。17 根用 `STS2_ADAPTIVE_TRACE=1` 跑了生产配置不重解（与批跑节点数逐根相同），`s7001-sweep-f048`（普通，OVICOPTER_NORMAL）没追踪：

| 根 | 类型 | 遭遇 | 分级 | 自适应节点 | 救援 | 救援节点 | 救援赢了 |
|---|---|---|---|---|---|---|---|
| `s4026-high-risk-f033` | 首领 | AEONGLASS_BOSS | 3 级 | 99 705 | 触发，3 级 6 段 | 272 710 | 否 |
| `s4026-sweep-f019` | 精英 | MECHA_KNIGHT_ELITE | 3 级 | 161 673 | 同上 | 471 342 | 否 |
| `s4026-sweep-f026` | 普通 | 战斗假人 V3（超时） | 3 级 | 31 245 | 同上 | 83 285 | 否 |
| `s4026-sweep-f053` | 首领 | AEONGLASS_BOSS | 3 级 | 79 107 | 同上 | 216 765 | 否 |
| `s4026-sweep-f058` | 普通 | 战斗假人 V2（超时） | 3 级 | 21 305 | 同上 | 53 607 | 否 |
| `s7001-sweep-f008` | 首领 | THE_INSATIABLE_BOSS | 3 级 | 68 861 | 同上 | 176 245 | 否 |
| `s7001-sweep-f016` | 首领 | AEONGLASS_BOSS | 3 级 | 103 625 | 同上 | 294 866 | 否 |
| `s7001-sweep-f021` | 普通 | 战斗假人 V3（超时） | 3 级 | 53 383 | 同上 | 151 391 | 否 |
| `s7001-sweep-f027` | 普通 | 战斗假人 V2（超时） | 3 级 | 21 107 | 同上 | 52 335 | 否 |
| `s7002-sweep-f029` | 首领 | THE_INSATIABLE_BOSS | 3 级 | 96 275 | 同上 | 266 159 | 否 |
| `s7002-sweep-f061` | 普通 | AXEBOTS_NORMAL | 3 级 | 215 268 | 同上 | **500 000（用满）** | 否 |
| `s7002-sweep-f065` | 普通 | 战斗假人 V3（超时） | 3 级 | 29 584 | 同上 | 78 134 | 否 |
| `s7003-all-f012` | 首领 | THE_INSATIABLE_BOSS | 3 级 | 67 470 | 同上 | 193 657 | 否 |
| `s7003-all-f024` | 普通 | 战斗假人 V2（超时） | 3 级 | 23 464 | 同上 | 56 964 | 否 |
| `s7003-all-f027` | 精英 | MECHA_KNIGHT_ELITE | 3 级 | 98 533 | 同上 | 256 288 | 否 |
| `s7003-all-f034` | 首领 | AEONGLASS_BOSS | 3 级 | 99 025 | 同上 | 272 626 | 否 |
| `s7003-all-f036` | 首领 | KAISER_CRAB_BOSS | 3 级 | 64 526 | 同上 | 163 077 | 否 |

- 17 根全部跑满自适应三级（没有追加级），全部进了败局救援、救援三级全跑、一根也没救活；只有 `s7002-sweep-f061` 的救援用满了节点额度（+50 万，主搜索也停在 `NodeLimit`），其余远低于额度——与 `docs/LOST-ROOTS-2026-11-30.md` 的「不是没升级、也不是预算用完」同一形态。
- **这些根能不能赢还不知道**（还没有参照表；随机阵容可能本来就打不过）。6 根战斗假人超时的根是时限事件，验证「败局救援」时应单独看或剔除。
- 保留集 12 根只给合计：首领 9、精英 2、普通 1，没有战斗假人；没有追踪、没有逐根看。r3 由负转胜的 2 根都在保留集（不算在「两遍都输」里）。
- 用法建议：救援倍数（外部评审第 2 条）只在调试集的输局上选，保留集的 12 根只做一次确认、只看合计。

## 5. 划分结果

### 5.1 各类分布

| | 根 | 首领 / 精英 / 普通 | phase（sweep / high-risk / all / synergy） | 角色（铁甲 / 静默 / 故障 / 储君 / 亡灵 / 愚者） |
|---|---|---|---|---|
| 全部 | 387 | 66 / 78 / 243 | 233 / 78 / 48 / 28 | 78 / 67 / 60 / 55 / 61 / 66 |
| 平凡 | 36 | 1 / 10 / 25 | 14 / 13 / 2 / 7 | 5 / 7 / 6 / 6 / 5 / 7 |
| 非平凡（含输） | 351 | 65 / 68 / 218 | 219 / 65 / 46 / 21 | 73 / 60 / 54 / 49 / 56 / 59 |
| 两遍都输 | 30 | 17 / 4 / 9 | 19 / 2 / 8 / 1 | 9 / 2 / 4 / 6 / 6 / 3 |

（角色译名按 `REGENT` 储君、`NECROBINDER` 亡灵契约师、`FOOL` 愚者暂记，官方中文名未核对。）

平凡根很少（9%）：闭包证明很保守，另有 72 根 `prod-r0` 零掉血零耗药但证明不成立（牌组 / 遗物 / 药水里有回血或生成来源），按规则留在评测集。

### 5.2 调试集 / 保留集对照

| 维度 | 调试集（176） | 保留集（175） |
|---|---|---|
| 房间类型 首领 / 精英 / 普通 | 33 / 35 / 108 | 32 / 33 / 110 |
| phase sweep / high-risk / all / synergy | 111 / 33 / 23 / 9 | 108 / 32 / 23 / 12 |
| 角色 铁甲 / 静默 / 故障 / 储君 / 亡灵 / 愚者 | 37 / 29 / 27 / 25 / 29 / 29 | 36 / 31 / 27 / 24 / 27 / 30 |
| 模式 标准 / Dread / Blitz | 67 / 85 / 24 | 68 / 76 / 31 |
| 难度桶 0 / 1–5 / 6–15 / 16–30 / 31+ | 58 / 36 / 30 / 12 / 22 | 58 / 38 / 31 / 12 / 24 |
| 输 / 输·时限 | 12 / 6 | 12 / 0 |
| `prod-r0` 遗憾（试建参照 = r0∪r3） | 160.8（33 根） | 231.9（40 根） |

「输·时限」6 / 0 不平衡：这 6 根在划分初稿时落在调试集、被追踪过，只能强制留在调试集（第 3.3 节）。模式不在平衡维度里，差得也不大。守门集 36 根：首领 1 / 精英 10 / 普通 25。

### 5.3 恢复 / 社区语料的划分改动

- 新文件 `corpus/split-overrides.json`：两份语料共用的「强制移入调试集」名单，每条是原局键（根名前两段、小写）+ 原因。`reference.py merge` / 新子命令 `reference.py resplit` 的 `--split-overrides` 读它：先按原规则（批次交替）分，再把命中的根移进调试集，`split.forcedDebug` 记每条的原因、命中的根、从保留集移出的根。因为键按原局对齐，社区语料与恢复语料里同一原局的根同进同出。
- 名单：`q003-o008`（败局救援倍数在它上面试出）、`q013-o058`（`docs/LOST-ROOTS-2026-11-30.md` 结论第 2 条用 `trace-ref` 追踪过丢路位置，按「已做的决定」第 3 条一并移出）、`q001-q01`、`q012-o051`（核对：按批次规则本来就在调试集，写进名单防止将来改规则后落进保留集）。
- 用 `resplit --in-place` 重写了两份 `reference.json` 的 `split`：社区 34 / 30 → **36 / 28**，恢复 32 / 29 → **34 / 27**；除 `split` 外逐字节相同（脚本比对 JSON 去掉 `split` 后全等）。
- `q013-o058` 不在任务原文里，是按决定第 3 条做的判断。`q015-o069`、`q011-o046` 等保留集根在内核对拍 / 宿主回放里逐步比较过状态（`docs/REPLAY-IN-GAME-2026-12-01.md`、`docs/FORK-FIXES-ROUND3-2026-11-30.md`），那是修内核正确性、不是看搜索行为，没有移；q003 批次的其余根也仍在保留集（与 `q003-o008` 是同一局的连续几场，有轻微相关）。

## 6. 建参照表的命令清单（搜索任务合入后）

```bash
cargo build -p sts2-cli --release -j 4
```

```bash
python3 -I tools/batch_bench.py prepare-host --host-requests corpus/gatekeeper/host-requests -o target/gk/hostroots
```

```bash
python3 -I tools/batch_bench.py prepare-host -o target/ref2/hostroots
```

候选批跑（守门语料；恢复语料把 `--host-roots` 换成 `target/ref2/hostroots`、社区语料换成 `--corpus corpus/community/scenarios`，输出目录各自分开；`AD=tools/policy-lab/policies/pf-adaptive.json`，`PF=tools/policy-lab/policies/pf-w30-120-480.json`）：

```bash
python3 -I tools/batch_bench.py run --host-roots target/gk/hostroots --out-dir target/gk/ref --jobs 3 --timeout 600 --quiet --config 'prod-r0=PROD --dop 1' --config 'prod-r3=PROD --dop 1 --refine-turns 3' --config 'prod-r5=PROD --dop 1 --refine-turns 5'
```

```bash
python3 -I tools/batch_bench.py run --host-roots target/gk/hostroots --out-dir target/gk/ref --jobs 3 --timeout 900 --quiet --config 'prod2m-r3=PROD --dop 1 --nodes 2000000 --refine-turns 3' --config "ad60-r3=--policy $AD --dop 1 --beam 60 --nodes 2000000 --refine-turns 3" --config "ad90-r3=--policy $AD --dop 1 --beam 90 --nodes 2000000 --refine-turns 3" --config "ad120-r3=--policy $AD --dop 1 --beam 120 --nodes 2000000 --refine-turns 3" --config "pf30-120-480-r3=--policy $PF --dop 1 --nodes 2000000 --refine-turns 3" --config 'w480-r0=--dop 1 --beam 480 --nodes 2000000'
```

合并（守门语料用冻结的划分文件；没有 C# 老师路线）：

```bash
python3 -I tools/reference.py merge --fresh --split-file corpus/gatekeeper/split.json --sts2 target/release/sts2 --scenarios target/gk/hostroots --work-dir target/gk/refwork -o corpus/gatekeeper/reference.json prod-r0=target/gk/ref/prod-r0.json prod-r3=target/gk/ref/prod-r3.json prod-r5=target/gk/ref/prod-r5.json prod2m-r3=target/gk/ref/prod2m-r3.json ad60-r3=target/gk/ref/ad60-r3.json ad90-r3=target/gk/ref/ad90-r3.json ad120-r3=target/gk/ref/ad120-r3.json pf30-120-480-r3=target/gk/ref/pf30-120-480-r3.json w480-r0=target/gk/ref/w480-r0.json
```

恢复 / 社区语料的合并同 `docs/REFERENCE-V2-2026-11-30.md` 的复现命令，把 `--split batch` 改成 `--split batch --split-overrides corpus/split-overrides.json`（恢复语料另加 `--teacher corpus/restored/teacher-csharp.json --teacher-actions hostActions`）。

报告（每份语料；按全部 / 调试集 / 保留集 / 守门集，各带房间类型分栏、首领还原量纲、字面版辅助列）：

```bash
python3 -I tools/reference_report.py corpus/gatekeeper/reference.json --sts2 target/release/sts2
```

改搜索后的双轨验收（「不重解」与「重解后」两条轨并排；保留集只看合计）：

```bash
python3 -I tools/reference.py regret --sts2 target/release/sts2 --scenarios target/gk/hostroots --reference corpus/gatekeeper/reference.json --set debug prod-r0=target/gk/new/prod-r0.json prod-r3=target/gk/new/prod-r3.json
```

```bash
python3 -I tools/reference.py regret --sts2 target/release/sts2 --scenarios target/gk/hostroots --reference corpus/gatekeeper/reference.json --set holdout --no-detail prod-r0=target/gk/new/prod-r0.json prod-r3=target/gk/new/prod-r3.json
```

**预计耗时**（推断，按本次实测）：守门语料 r0 + r3 两遍 774 个求解墙钟约 10 分钟（`--jobs 3`）。按 `docs/REFERENCE-V2-2026-11-30.md` 社区语料各候选的求解耗时比例（9 个候选合计约为 r0 + r3 的 4 倍），守门语料全部候选约 **40 分钟**，加回放合并与负载余量按 **40–60 分钟**计；恢复 + 社区语料（125 根）各候选约再 15–20 分钟。搜索改动若让节点数变多，按比例放大。

## 7. 报告工具的口径分栏

按协调者追加的要求（口径不变，主指标仍是 v2 默认版）：

- `reference_report.py` 每个汇总（全部 / 调试集 / 保留集 / 守门集）都多两样：主表加「字面(辅助)」列（`v2-literal` 合计，不参与排序）；下面按房间类型分栏（普通 / 精英 / 首领 / 非首领），每栏列根数、胜场、v2 合计、字面版合计、遗憾合计、有遗憾根数；首领栏另给「还原」= Σ 每根遗憾 × 100 ÷ 该根 `hpScalePercent`（辅助数字）。房间类型取场景 / 根文件的 `roomType`；折算比例取参照表根条目的 `hpScalePercent`（今后 `merge` 会写），现有参照表没有时非首领记 100、首领用 `--sts2` 回放参照路线取 `metricV2.hpScalePercent`（带旁置策略）。
- `reference.py regret` 的汇总同样按集、按房间类型分栏，多份结果并排；两份时另给「后者对前者更好 / 更差多少根、合计多少」。
- 注意：输掉的首领根整根遗憾也会被「还原」放大（遗憾里有药水项，不全是生命），还原数只作辅助。

## 8. 局限与最不确定的判断

- **平凡的判断偏保守**：闭包证明对任何生成牌 / 药的来源一律不成立，平凡根只有 36 根，72 根零掉血零耗药的根仍在评测集；它们大概率零遗憾，会稀释平均但不造成选择偏差。证明本身是搜索里已有的代码，没有独立核对每种回血来源是否都被标记（推断它是对的，因为搜索拿它做「已证」剪枝）。
- **生成单元的定义**：sweep 场次之间按卡池队列顺序抽牌，同一种子约每 75 场会重复用到同一批牌（队列绕回），这层弱相关没有纳入分组；种子批次本身没有当作分组单位（只有 7 个批次，按批次分组就没法 1:1 平衡）。
- **难度桶用的是这次 r3 的结果**：之后搜索变强，桶会变；划分已冻结，不随之更新。
- **逐根看过的根**：第 2 节的 5 根和第 4 节的 17 根全部强制进了调试集；代价是「输·时限」6 / 0 不平衡、`s7001-sweep-f048`（调试集输局）没追踪。
- **输掉的根能否赢未知**；30 根里有 6 根是战斗假人时限事件，不是死亡。
- 试建的守门参照表（只有 r0、r3 两个候选，`target/gk/ref-test.json`）只用来验证工具链，**没有入库**；正式参照表等搜索任务合入后按第 6 节建。
- 没有做按时间计的性能测量；耗时数字只用于估算建表时间。没有启动游戏、没有重新生成守门语料。

## 复现（本文的数字）

```bash
python3 -I tools/batch_bench.py run --host-roots target/gk/hostroots --out-dir target/gk/full --jobs 3 --timeout 600 --quiet --config 'prod-r0=PROD --dop 1' --config 'prod-r3=PROD --dop 1 --refine-turns 3'
```

```bash
python3 -I tools/gatekeeper_split.py --r0 target/gk/full/prod-r0.json --r3 target/gk/full/prod-r3.json --check corpus/gatekeeper/split.json
```

```bash
python3 -I tools/reference.py resplit --reference corpus/restored/reference.json --split batch --split-overrides corpus/split-overrides.json --in-place
```

第 2 节对照：同第一条命令加 `--only-roots s4026-high-risk-f020,s7001-sweep-f008,s7001-sweep-f020,s7002-sweep-f003,s7003-all-f010`，一遍 `--host-roots target/gk/hostroots`、一遍 `--corpus corpus/gatekeeper/roots`。

测试：`python3 -I tools/test_reference_tools.py`（新增强制名单、划分文件、房间分栏、分类、生成单元、平衡划分、分层抽样、`time -l` 解析）；`cargo test -p sts2-cli --release -j 4`（71 条）。
