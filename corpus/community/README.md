# 社区真实阵容语料

`scenarios/` 下的 64 个场景取自玩家真实对局的开战快照：角色、牌组（含升级）、遗物、药水、当前/最大生命、能量、金币、进阶、幕与层数、遭遇与敌人站位、生命都照录。用途是给搜索质量对比提供「有区分度」的局面；原有 `scenarios/` 里的 3 个合成场景分不出搜索好坏。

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

场景格式只能表达「牌 ID + 是否升级」「遗物 ID」「药水 ID」「敌人 ID + 生命 + 站位」，表达不了的东西不会悄悄丢掉，而是逐场记在 `manifest.json` 的 `entries[].distortions` 里（`distortionKinds` 是种类汇总）。主要种类：

| 种类 | 含义 |
|---|---|
| `gameVersion` | 录制版本不是 v0.114.0（全部场景都有） |
| `cardEnchantment` / `cardAffliction` | 牌上的附魔 / 苦痛，场景里丢掉 |
| `cardPrivateState` / `cardSavedProps` / `cardExternalModifiers` | 牌的私有状态（如 `MAD_SCIENCE` 的配置、`GENETIC_ALGORITHM` 累积的格挡）、存档里的附加属性、其它模组挂的修饰 |
| `cardKeywordsDiffer` / `cardCostDiffer` | 建局后内核牌组卡的关键词 / 费用与快照不一致 |
| `cardStarCostModified` | 快照里星耗经过修改 |
| `relicPrivateState` / `relicMelted` / `relicWax` / `relicStackCount` | 遗物的中途计数或状态（私有字段里非 false/0/null/空 的值；启发式判断）、熔化、蜡制、层数 |
| `playerPowersLost` / `playerPowersAmount` | 快照里玩家开战已有、内核根状态没有或层数不同的能力 |
| `playerPowersKernelOnly` | 内核根状态有、快照没有的玩家能力；根状态已过第 1 回合开始，多半是回合开始效果，仅提示 |
| `enemyPowersDiffer` | 敌人开战能力与内核根状态不一致（`recordedOnly` / `kernelOnly` / 层数） |
| `enemyNextMoveDiffers` | 敌人首招与原局不同 |
| `enemyHpNotFull` / `enemyBlockAtStart` | 敌人开战不满血 / 有格挡（场景里生命同时当最大生命） |
| `potionSlotOrder` / `potionSlotCount` | 空药水栏位排在药水前面（场景会把药水往前挪）/ 栏位数对不上 |
| `weakEncounterFlag` | `*_WEAK` 遭遇：场景建局把 `encounterIsWeak` 固定为 false，搜索评估会用到这个标志 |
| `playerOrbsAtStart` / `nonDrawPileAtStart` / `playerSidePet` 等 | 本批未出现，但脚本会检查 |

所有场景还共同丢了：卡牌入组层数（场景一律记第 1 层）、随机数流状态、遗物的入手层数。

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
