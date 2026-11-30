# 社区真实阵容语料

> **参照表**：`reference.json` 已于 2026-12-01 用五轮内核修复、分级修复与败局救援之后的内核、口径 v2（默认版与字面版都记）重建（V3），候选为生产配置节点上限 15 万 / 30 万 / 200 万 × 不重解 / 重解 3 回合，加 15 万重解 5 回合，全部并行度 1、不限时，另增量并入 V2 表里仍更好的旧路线（候选 `v2-legacy`）与回合内去重后的新默认候选 `clone1-*`（参照 v2 合计 2018.05，全胜）。每根记最好结果的来源（`best.sourceLabel`）与各候选摘要（`candidates`），顶层记内核提交、口径、命令与调试集 / 保留集划分（`split`，按对局批次交替；以后改搜索只在调试集上调、在保留集上验证）。重新生成的命令见仓库根 `README.md` 的「参照表：重建、遗憾与调试 / 保留划分」，结果、节点上限曲线与增量并入新候选的命令见 `docs/REFERENCE-V3-2026-12-01.md`（V2 的旧数字见 `docs/REFERENCE-V2-2026-11-30.md`，已被取代）。逐字可复现要求并行度 1（见 `docs/KNOWN-ISSUES.md`）。

`scenarios/` 下的 64 个场景取自玩家真实对局的开战快照：角色、牌组（含升级、附魔、苦痛、快照多出的关键词、内核会读的牌私有字段）、遗物（含熔化/蜡制/层数、内核会读的中途计数）、药水（按栏位，保留空位）、当前/最大生命、能量、金币、进阶、幕与层数、遭遇（含弱遭遇标志）与敌人站位、生命/最大生命都照录。用途是给搜索质量对比提供「有区分度」的局面；原有 `scenarios/` 里的 3 个合成场景分不出搜索好坏。

本次转换与批跑的实测结果见 [`docs/CORPUS-COMMUNITY-2026-11-30.md`](../../docs/CORPUS-COMMUNITY-2026-11-30.md)。

## 来源与许可

- 上游：CombatSolver（《杀戮尖塔 2》战斗求解模组），MIT 许可，仓库 <https://github.com/Torch1230/CombatSolver>。
- 材料：该仓库发布页标签 `community-tasks-2026-10-02` 下公开的「社区任务资料」：23 个路线优化批次包 `Q*.zip`、`community-task-index.json`、`optimization-ranking.csv`。本地副本在 `.local/community-tasks/dl/`，不入库。
- 入库的只有转换产物：场景 JSON 与 `manifest.json`。原始对局包、日志、设置、存档都不拷进来。清单里保留了 `reportId`、`sessionId` 这类公开议题里已经出现的随机编号，方便追溯；不含 `netId`、时间戳、设置、日志片段、本机路径。

## 「同阵容新局面」，不是原局复现

开战快照里随机数流那一栏是空的，精确的随机状态只存在于游戏存档里。所以：

- 场景种子用的是原局的 `runRng.seed` 字符串，但内核按自己的规则从这个种子派生随机数流，洗牌顺序、敌人首招都和原局不同（9 个场景实测首招不同，见清单 `enemyNextMoveDiffers`）。
- 清单里的 `originalProjection`（CombatSolver 在原游戏原局上预测的战损，「更优路线」前后）**仅供参考，不可与本内核跑出的掉血直接比较**。

## 版本差异

对局录制于游戏 **v0.111.0**（CombatSolver 0.44.0–0.50.0），内核数值对应 **v0.114.0**。ID 在 v0.114.0 映射表里找不到的对局整场跳过（本次 1 场）；能找到的照用，但同一张牌、同一个怪在两个版本间的数值或关键词可能已经变了，转换不做修正。建局后与快照对比出的差异（卡牌费用/关键词、敌人开战能力）记在清单里，其中一部分可能就是版本差异。

## 失真清单

场景格式（字段表见根 `README.md` 的「场景 JSON」）表达不了的东西不会悄悄丢掉，而是逐场记在 `manifest.json` 的 `entries[].distortions` 里（`distortionKinds` 是种类汇总，清单 `schemaVersion` 2）。

**转进场景的**（建局后与快照逐项核对，64 场附魔 id/数值/状态、遗物熔化/蜡制/层数、药水栏位全部一致，不一致会记成 `rootMismatch`，本次 0 场）：

- 附魔 68 张（35 场）、苦痛（本批 0）、多次升级（本批 0）。
- 快照多出的关键词（`keywordsAdded`）：2 场的起始打击/防御带虚无。
- 私有字段：只转**内核会读**的键（脚本扫描内核源码里的字段名字面量）。快照字段名与内核不同的按表换名：`Pendulum._turnsSeen`→`_turnCounter`、`HappyFlower._turnsSeen`→`_turnCounter`、`VenerableTeaSet._gainEnergyInNextCombat`→`_isArmed`、`MadScience._tinkerTimeType`/`_tinkerTimeRider`→`_type`/`<Rider>k__BackingField`。遗物 24 场、牌 5 场（`MAD_SCIENCE` 4、`GENETIC_ALGORITHM` 1）。
- 药水按栏位保留空位（4 场有空位排在药水前面）；敌人 `maxHp`；`*_WEAK` 遭遇的 `encounterIsWeak`（建局按后缀自动置真）。

**仍然列在清单里的**：

| 种类 | 含义 |
|---|---|
| `gameVersion` | 录制版本不是 v0.114.0（全部场景都有） |
| `relicPrivateStateNotRead` / `cardPrivateStateNotRead` / `enchantmentPrivateStateNotRead` | 快照里非默认、但内核不读的私有字段（如 `SilkenTress._isUsed`、`LastingCandy._combatRewardsSeen`、`SpoilsMap`、`Slither._testEnergyCostOverride`），多为战斗外计数；没有转。其中若有内核本该实现而没实现的机制，属于内核问题 |
| `relicPrivateStateTransient` | 内核会读、但快照值是本场开战效果或回合内的瞬时值（`RedSkull._strengthApplied`、`PaelsEye._wasOwnerPartOfLastPlayerTurn`、`*._attacksPlayedThisTurn`），转过去会和内核开战时自己做的事重复，有意不转 |
| `cardKeywordsFromSnapshot` | 提示：哪些关键词是按快照补进 `keywordsAdded` 的（来源可能是事件，也可能是版本差异） |
| `cardKeywordsDiffer` / `cardCostDiffer` | 内核牌比快照**多**的关键词、费用不同（`DIRGE`/`ABUNDANCE` 的消耗、`MEMENTO_MORI` 的奇巧与费用）；疑似版本差异，不转 |
| `cardStarCostModified` | 单牌星耗改动：内核没有持久的单牌星耗字段，表达不了（本批 0；`STARDUST` 的 X 星耗等于当前星数，不算改动） |
| `cardExternalModifiers` | 其它模组挂在牌上的修饰（本批 0） |
| `playerPowersLost` / `playerPowersAmount` | 快照里玩家开战已有、内核根状态没有或层数不同的能力（本批 0）。场景格式没有玩家开战能力：它们大多来自遗物开战效果，内核会自己复现，再写一份就重复 |
| `playerPowersKernelOnly` | 内核根状态有、快照没有的玩家能力；根状态已过第 1 回合开始，多是回合开始效果（如 `IMBUED` 附魔在开局自动打出 `RESONANCE`），仅提示 |
| `enemyPowersDiffer` | 敌人开战能力与内核根状态不一致；场景格式没有敌人开战能力（与怪物登场自带的能力重叠，语义不清） |
| `enemyNextMoveDiffers` | 敌人首招与原局不同；场景格式没有指定首招（首招由内核按种子和招式状态机决定，单改 `nextMoveId` 不改状态机会自相矛盾） |
| `enemyBlockAtStart` / `potionSlotCount` / `playerOrbsAtStart` / `nonDrawPileAtStart` / `playerSidePet` 等 | 本批未出现，但脚本会检查 |

牌与遗物的入组层数内核的结算不读，不转；随机数流状态快照里没有。

## 新旧语料的批跑对比（2026-11-30）

同一发布版、`--dop 4`、不限时；旧语料 = 上一版场景文件，新语料 = 本版。质量按 `sts2 compare` 的折算终局生命口径（净差 = Σ 旧 − 新，负数为新语料上结果更好）。

| 配置 | 结果变化的根（动作或节点数） | 胜负/折算变化的根 | 负→胜 | 胜→负 | 折算终局生命合计 旧 → 新 |
|---|---|---|---|---|---|
| 默认束宽 60、节点 2 万 | 48 | 25 | 2 | 1 | 1344 → 1530（净差 −186） |
| `pf-adaptive.json` 束宽 90、节点 200 万 | 47（另 1 根求解失败） | 29 | 3 | 0 | 1810 → 2190（63 根，净差 −380） |

补上附魔和遗物状态后整体变容易了（附魔多是增益，茶具等遗物开局多给能量）。`q011-o046-regent-test-subject-boss` 在自适应策略下报 `unsupported CardAutoplayChoice: CARD.GLIMMER`（内核不支持自动打出的 `GLIMMER` 要选择，见 `sts2-content/src/cards/regent.rs`），默认策略能解。

## 重新生成

在工程根目录运行。脚本只用 Python 标准库，zip 在内存里按固定成员名读取，不解压到磁盘。给出 `--sts2` 时会对每个场景跑 `sts2 new`：建不出来的移到 `unbuildable/`，能建的把内核根状态（写到 `target/community/roots/`）和快照对比，差异写进清单。

```bash
python3 -I tools/convert_community_bundles.py .local/community-tasks/dl . corpus/community --sts2 target/queen-rel/release/sts2
```

不给 `--sts2` 只做转换，不检查建局，也不做根状态对比：

```bash
python3 -I tools/convert_community_bundles.py .local/community-tasks/dl . corpus/community
```

## 批跑

三档搜索力度（`bench` 默认不限时、只靠节点上限截断，结果确定）：

```bash
target/queen-rel/release/sts2 bench corpus/community/scenarios --beam 20 --nodes 5000 --dop 4 -o target/community/bench-weak.json
```

```bash
target/queen-rel/release/sts2 bench corpus/community/scenarios --beam 60 --nodes 20000 --dop 4 -o target/community/bench-mid.json
```

```bash
target/queen-rel/release/sts2 bench corpus/community/scenarios --beam 240 --nodes 300000 --dop 4 -o target/community/bench-strong.json
```

两两对比：

```bash
target/queen-rel/release/sts2 compare target/community/bench-weak.json target/community/bench-mid.json
```

```bash
target/queen-rel/release/sts2 compare target/community/bench-mid.json target/community/bench-strong.json
```

注意 `bench` 只读目录里的 `*.json` 且不递归，要指向 `corpus/community/scenarios`，不要指向 `corpus/community`（那里的 `manifest.json` 不是场景）。
