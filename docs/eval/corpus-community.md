# 社区真实阵容语料：转换与三档批跑（2026-11-30）

把 CombatSolver 发布页公开的路线优化批次包（MIT 仓库 <https://github.com/Torch1230/CombatSolver>，标签 `community-tasks-2026-10-02`）转成场景语料，用发布版二进制 `target/queen-rel/release/sts2` 批跑三档搜索力度，找出对搜索力度敏感的局面。语料说明见 [`corpus/community/README.md`](../../corpus/community/README.md)，逐场明细见 `corpus/community/manifest.json`。

下文除标「推断」的地方外都是本次实测。

## 1. 转换漏斗

| 阶段 | 数量 | 丢弃 | 原因 |
|---|---|---|---|
| 批次包 `Q*.zip` | 23 | | |
| 内层对局包 | 80 | 0 | 80 个都能读，没有不安全的成员名或布局 |
| 去重后（按 `sessionId`） | 65 | 15 | 同一份报告出现在多个批次包里：5 场出现 2 次、5 场出现 3 次（如 `Q001/Q02`、`Q002/O002`、`Q02.zip` 是同一份）。65 个 `sessionId` 对应 65 个不同的 `reportId` |
| 有 `000000-combat_start` 开战快照 | 65 | 0 | |
| ID 全部可映射到 v0.114.0 | 64 | 1 | `Q001/Q02`（储君 / `QUEEN_BOSS`）：遗物 `ANCIENT_AFFECTION_RELIC_DEVOTED_BOOMING_CONCH` 在映射表里没有 |
| `sts2 new` 能建局 | 64 | 0 | |
| 三档批跑都能求解 | 64 | 0 | 三档都没有 `error` 根 |

- 录制游戏版本：65 场全部 v0.111.0（1 场的 `release_info.json` 缺失，取自 `report.json` 的 `gameVersion`）。求解器版本 0.44.0–0.50.0。
- 唯一缺失的 ID 是遗物；卡牌、药水、怪物、角色全部能映射。**推断**：这个 ID 像是 `BOOMING_CONCH` 的某种派生，内核有 `BoomingConch` 但没有这个变体，按要求不替换，整场跳过。
- 建局失败分类（不认识的 ID / 内核不支持 / 其它）：本次都是 0。

## 2. 失真统计

按 64 个可建局场景计数（「场」= 有这一类失真的场景数）。前半是快照本身能看出来的，后半是 `sts2 new` 根状态与快照对比出来的。

| 种类 | 场 | 说明 |
|---|---|---|
| 录制版本不是 v0.114.0 | 64 | 全部 |
| 遗物私有字段有非默认值 | 42 | 启发式：私有字段（排除框架字段和 `_isActivating` 这类界面字段）的值不是 false/0/null/空。出现最多的是 `SilkenTress._isUsed`（8 场）、`Pendulum._turnsSeen`（7）、`LastingCandy._combatRewardsSeen`（6）、`VenerableTeaSet._gainEnergyInNextCombat`（5）、`BookOfFiveRings._cardsAdded`（5）。其中有的会影响本场战斗（如茶具的下场加能量），有的只影响战斗外，有的只是瞬时标记；没有逐个甄别 |
| 牌上有附魔 | 35 | 共 68 张：NIMBLE 18、SWIFT 11、GLAM 9、ADROIT 6、SLITHER 6、SOWN 4、SPIRAL 3、CORRUPTED 2、SOULS_POWER 2、SHARP 2、CLONE 2、PERFECT_FIT 1、IMBUED 1、VIGOROUS 1 |
| 牌有私有状态 / 存档附加属性 | 10 | `MAD_SCIENCE` 4、`SPOILS_MAP` 4、`DOWSING` 1、`GENETIC_ALGORITHM` 1（两类检查命中同一批牌） |
| 星耗经过修改 | 3 | 都是 `STARDUST` |
| 苦痛 | 0 | |
| 遗物熔化 / 蜡制 | 0 | 只在被跳过的 `Q001/Q02` 里各有 1 个 |
| 空药水栏位排在药水前面 | 4 | 场景把药水挪到前面的栏位 |
| `*_WEAK` 遭遇 | 4 | 场景建局把 `encounterIsWeak` 固定为 false |
| 开战时玩家有充能球、非抽牌堆里有牌、多人 | 0 | |
| 敌人开战不满血 / 有格挡 | 0 | |
| **根状态对比** | | |
| 玩家开战能力：快照有、内核没有，或层数不同 | 0 | 快照里玩家开战已有的荆棘、敏捷、镀层、力量、集中等（来自遗物开战效果）内核全部自行复现，层数一致 |
| 玩家能力：内核有、快照没有 | 5 | `VIGOR_POWER` 8（3 场）、`BLUR_POWER`、`RETAIN_HAND_POWER`。根状态已过第 1 回合开始、快照在回合开始前，**推断**是回合开始效果造成的时点差，不算失真 |
| 星数不同 | 0 | 16 场储君开战 3 星，内核一致 |
| 敌人开战能力不同 | 17 | 其中 13 场只有「内核有、快照没有」的虚弱/易伤 1 层，**推断**同样是回合开始效果的时点差。另 4 场是真不一致：`AEONGLASS` 的 `ARTIFACT_POWER` 快照 3 层、内核 2 层（3 场）；`PUNCH_CONSTRUCT` 和 2 个 `CUBEX_CONSTRUCT` 快照有 1 层人工制品、内核没有（1 场）。是版本差异还是内核问题没有查 |
| 敌人首招与原局不同 | 9 | 13 个敌人（全部 96 个敌人里），首招由内核按场景种子重新决定 |
| 牌的关键词不同 | 5 | 2 场是起始打击/防御在原局带了虚无（内核没有，场景表达不了）；`DIRGE`、`ABUNDANCE` 内核多了消耗，`MEMENTO_MORI` 内核多了奇巧（**推断**：版本差异或附魔造成） |
| 牌的费用不同 | 1 | `MEMENTO_MORI` 快照 1、内核 3 |

只有「录制版本」一种失真的场景有 6 个。

### 若要支持，场景格式需要加的字段（建议）

> 后续：第 1、2、3、6 条与敌人 `maxHp` 已在场景格式里实现，语料已重新生成（失真统计的新口径见 [`corpus/community/README.md`](../../corpus/community/README.md)）；第 4 条、第 5 条其余部分与第 7 条仍未做，原因见那份 README 的失真清单。本节以下保留当时的原文。

1. 牌改成可选对象写法：`{"id", "upgrades", "enchantment": {"id", "amount"}, "affliction", "keywordsAdded", "keywordsRemoved", "energyCost", "starCost", "props", "floorAddedToDeck"}`，字符串写法保留。
2. 遗物对象写法：`{"id", "isMelted", "isWax", "stackCount", "privateFields"}`。
3. 药水按栏位写，允许 `null` 占位。
4. 玩家：`stars`、`orbs`、`powers`（开战已有的能力；要和遗物开战效果去重，需要定一个「跳过遗物开战触发」的开关）。
5. 敌人：`maxHp`（与 `hp` 分开）、`block`、`powers`、`nextMoveId` / `moveStateLog`、`privateFields`。
6. 顶层：`encounterIsWeak`。
7. 随机数流状态：快照里没有，要做逐位复现得从存档取，不是场景格式能解决的。

## 3. 覆盖

- 角色（64 场）：铁甲战士 19、静默猎手 15、储君 13、故障机器人 11、亡灵契约师 6。
- 房间类型：首领 23、普通 22、精英 19。
- 进阶：A10 52 场，A6 3、A1 3、A7 2、A9 2、A3 1、A0 1。幕：第 1 幕 23、第 2 幕 21、第 3 幕 20。
- 遭遇 42 种。出现多次的：`AEONGLASS_BOSS` 6、`PHROG_PARASITE_ELITE` 4、`INFESTED_PRISMS_ELITE` 3、`TERROR_EEL_ELITE` 3、`TEST_SUBJECT_BOSS` 3，`DECIMILLIPEDE_ELITE`、`KNIGHTS_ELITE`、`KNOWLEDGE_DEMON_BOSS`、`LAGAVULIN_MATRIARCH_BOSS`、`QUEEN_BOSS`、`SOUL_NEXUS_ELITE`、`THE_INSATIABLE_BOSS`、`WATERFALL_GIANT_BOSS` 各 2，其余 29 种各 1。
- 牌组 9–39 张，平均 22.5 张。

这批材料是 CombatSolver 作者挑出来的「原求解器路线明显不够好」的对局，不是随机抽样，首领战和 A10 偏多。

## 4. 三档批跑

发布版二进制，`--dop 4`，不限时。结果在 `target/community/bench-{weak,mid,strong}.json`。

| 档 | 参数 | 胜 | 负 | 错误 | 原始掉血合计 | 可比掉血合计 | 节点合计 | 单根最多节点 | 总耗时 |
|---|---|---|---|---|---|---|---|---|---|
| 弱 | `--beam 20 --nodes 5000` | 51 | 13 | 0 | 2187 | 2171 | 96 258 | 5 000 | 1.2 s |
| 中 | `--beam 60 --nodes 20000` | 52 | 12 | 0 | 2052 | 2052 | 325 164 | 19 823 | 3.7 s |
| 强 | `--beam 240 --nodes 300000` | 55 | 9 | 0 | 1901 | 1921 | 1 356 766 | 96 339 | 11.9 s |

- 「可比掉血」按 `sts2 compare` 的口径：没打赢的根按开战时的全部当前生命计。
- 强档总耗时 12 秒，远低于 10 分钟，没有降节点上限重跑。
- 节点上限基本不起作用：弱档只有 1 根（`q012-o054-defect-test-subject-boss`）以 `NodeLimit` 结束，中、强两档没有根碰到上限，其余都是搜索自然结束（`termination` 为 `None`；`q007-o029-defect-sewer-clam-normal` 三档都是 `HpTarget`）。所以三档的差别实际上来自束宽。
- 可复现性：中档重跑一次、再用 `--dop 1` 跑一次，`compare --exact` 都是 64 根动作序列与展开节点数完全相同。

### 两两对比（`sts2 compare`）

| 对比 | 负→胜 | 胜→负 | 改善 | 退化 | 不变 | 掉血净值 |
|---|---|---|---|---|---|---|
| 弱 → 中 | 3 | 2 | 25 | 13 | 26 | −119 |
| 中 → 强 | 5 | 2 | 23 | 14 | 27 | −131 |

`compare` 的改善/退化只按可比掉血算。下表的「变差」先比胜负、再比可比掉血，所以弱 → 中是 12 根而不是 13 根（差的那根是 `q001-q05-ironclad-test-subject-boss`，负 40 → 胜 85，`compare` 记为退化）。

三档合起来看（「好坏」按先比胜负、再比可比掉血）：

| 类别 | 根数 |
|---|---|
| 三档胜负与可比掉血完全相同 | 17（其中动作序列也完全相同的只有 2 根） |
| 随力度加大单调改善（弱≤中≤强 都不变差，且强比弱好） | 23 |
| 弱 → 中 变差 | 12 |
| 中 → 强 变差 | 14 |
| 弱 → 强 变差 | 7 |
| 三档都输 | 7 |
| 三档都零掉血 | 2：`q007-o029-defect-sewer-clam-normal`、`q012-o054-defect-test-subject-boss` |
| 中、强结果不同（下表） | 37 |
| 弱、中结果不同 | 38 |

**三档都输**：`q001-q01-defect-the-insatiable-boss`、`q001-q07-necrobinder-aeonglass-boss`、`q009-o040-silent-the-kin-boss`、`q011-o047-ironclad-phrog-parasite-elite`、`q012-o051-ironclad-phrog-parasite-elite`、`q012-o055-regent-the-insatiable-boss`、`q015-o070-defect-aeonglass-boss`。

**变差的根**（力度加大反而更差，单独列出）：

- 中 → 强（14）：`q001-q05-ironclad-test-subject-boss`、`q001-q08-ironclad-ovicopter-normal`、`q001-q10-defect-knights-elite`、`q006-o022-ironclad-waterfall-giant-boss`（胜→负）、`q007-o026-regent-mytes-normal`、`q007-o028-defect-axebots-normal`、`q009-o038-silent-slithering-strangler-normal`、`q010-o044-regent-slumbering-beetle-normal`、`q011-o049-necrobinder-construct-menagerie-normal`、`q012-o052-necrobinder-terror-eel-elite`、`q013-o058-ironclad-queen-boss`（胜→负）、`q014-o064-silent-terror-eel-elite`、`q015-o067-silent-infested-prisms-elite`、`q015-o069-necrobinder-soul-nexus-elite`。
- 弱 → 中（12）：`q001-q09-silent-knowledge-demon-boss`、`q003-o008-defect-kaiser-crab-boss`（胜→负）、`q003-o009-ironclad-decimillipede-elite`、`q003-o010-ironclad-knowledge-demon-boss`、`q008-o034-ironclad-gremlin-merc-normal`、`q009-o037-silent-scrolls-of-biting-normal`、`q011-o050-necrobinder-phrog-parasite-elite`、`q013-o056-ironclad-aeonglass-boss`、`q013-o058-ironclad-queen-boss`、`q014-o061-regent-aeonglass-boss`（胜→负）、`q014-o063-silent-phantasmal-gardeners-elite`、`q015-o067-silent-infested-prisms-elite`。
- 弱 → 强也变差（7）：`q001-q10`、`q003-o008`、`q010-o044`、`q011-o049`、`q013-o058`、`q014-o061`、`q015-o067`。

### 有区分度的根：中、强结果不同（37 根）

「差」= 强 − 中 的可比掉血（负数为强档更好）。先列胜负翻转的，再按差排序。

| 根 | 弱 | 中 | 强 | 差 | 中档节点 | 强档节点 |
|---|---|---|---|---|---|---|
| q015-o066-regent-phrog-parasite-elite | 负 41 | 负 41 | 胜 30 | −11 | 5 570 | 23 239 |
| q001-q03-silent-aeonglass-boss | 负 55 | 负 55 | 胜 46 | −9 | 7 117 | 25 663 |
| q003-o008-defect-kaiser-crab-boss | 胜 52 | 负 63 | 胜 54 | −9 | 7 983 | 32 640 |
| q013-o060-regent-queen-boss | 负 46 | 负 46 | 胜 41 | −5 | 3 304 | 24 176 |
| q014-o061-regent-aeonglass-boss | 胜 43 | 负 52 | 胜 50 | −2 | 6 549 | 22 504 |
| q013-o058-ironclad-queen-boss | 胜 54 | 胜 60 | 负 63 | +3 | 3 050 | 7 936 |
| q006-o022-ironclad-waterfall-giant-boss | 负 54 | 胜 45 | 负 54 | +9 | 6 929 | 27 150 |
| q003-o009-ironclad-decimillipede-elite | 胜 54 | 胜 79 | 胜 40 | −39 | 2 786 | 9 266 |
| q013-o056-ironclad-aeonglass-boss | 胜 34 | 胜 41 | 胜 9 | −32 | 5 394 | 27 277 |
| q008-o032-defect-mysterious-knight-event-encounter | 胜 22 | 胜 22 | 胜 0 | −22 | 2 253 | 6 731 |
| q010-o045-ironclad-louse-progenitor-normal | 胜 22 | 胜 22 | 胜 0 | −22 | 9 889 | 30 540 |
| q001-q09-silent-knowledge-demon-boss | 胜 55 | 胜 67 | 胜 53 | −14 | 7 722 | 44 603 |
| q001-q04-silent-lagavulin-matriarch-boss | 胜 50 | 胜 40 | 胜 27 | −13 | 10 698 | 42 030 |
| q014-o063-silent-phantasmal-gardeners-elite | 胜 46 | 胜 47 | 胜 36 | −11 | 3 739 | 13 927 |
| q003-o007-regent-ceremonial-beast-boss | 胜 45 | 胜 35 | 胜 27 | −8 | 2 821 | 10 566 |
| q009-o037-silent-scrolls-of-biting-normal | 胜 32 | 胜 40 | 胜 32 | −8 | 8 219 | 32 157 |
| q010-o043-ironclad-spiny-toad-normal | 胜 20 | 胜 20 | 胜 13 | −7 | 4 972 | 27 028 |
| q003-o010-ironclad-knowledge-demon-boss | 胜 14 | 胜 15 | 胜 9 | −6 | 4 234 | 18 138 |
| q006-o023-ironclad-entomancer-elite | 胜 25 | 胜 17 | 胜 11 | −6 | 3 543 | 18 542 |
| q011-o050-necrobinder-phrog-parasite-elite | 胜 44 | 胜 50 | 胜 44 | −6 | 3 341 | 13 226 |
| q013-o057-defect-decimillipede-elite | 胜 44 | 胜 41 | 胜 35 | −6 | 4 568 | 17 800 |
| q011-o048-defect-lagavulin-matriarch-boss | 胜 28 | 胜 27 | 胜 23 | −4 | 5 895 | 23 848 |
| q008-o034-ironclad-gremlin-merc-normal | 胜 8 | 胜 10 | 胜 8 | −2 | 3 067 | 10 432 |
| q014-o062-ironclad-infested-prisms-elite | 胜 52 | 胜 24 | 胜 22 | −2 | 1 763 | 6 571 |
| q008-o035-silent-fabricator-normal | 胜 8 | 胜 8 | 胜 7 | −1 | 5 896 | 23 336 |
| q014-o064-silent-terror-eel-elite | 胜 7 | 胜 4 | 胜 7 | +3 | 2 648 | 10 352 |
| q015-o069-necrobinder-soul-nexus-elite | 负 73 | 胜 69 | 胜 72 | +3 | 5 606 | 29 860 |
| q007-o026-regent-mytes-normal | 胜 5 | 胜 0 | 胜 4 | +4 | 2 471 | 11 048 |
| q010-o044-regent-slumbering-beetle-normal | 胜 15 | 胜 15 | 胜 19 | +4 | 10 231 | 43 819 |
| q009-o038-silent-slithering-strangler-normal | 胜 6 | 胜 0 | 胜 5 | +5 | 3 223 | 17 669 |
| q012-o052-necrobinder-terror-eel-elite | 胜 26 | 胜 14 | 胜 19 | +5 | 1 661 | 7 233 |
| q015-o067-silent-infested-prisms-elite | 胜 41 | 胜 43 | 胜 49 | +6 | 4 929 | 19 065 |
| q001-q05-ironclad-test-subject-boss | 负 40 | 胜 85 | 胜 93 | +8 | 19 823 | 45 677 |
| q001-q10-defect-knights-elite | 胜 39 | 胜 38 | 胜 46 | +8 | 5 281 | 48 835 |
| q001-q08-ironclad-ovicopter-normal | 胜 44 | 胜 16 | 胜 28 | +12 | 4 436 | 16 558 |
| q011-o049-necrobinder-construct-menagerie-normal | 胜 20 | 胜 20 | 胜 36 | +16 | 4 913 | 20 676 |
| q007-o028-defect-axebots-normal | 胜 65 | 胜 22 | 胜 50 | +28 | 10 753 | 43 119 |

`q001-q05-ironclad-test-subject-boss` 开战生命 40/89，赢了却掉血 85–93：战斗中有回血。按「输了记开战生命」的口径，弱档的「负 40」在数字上比中档的「胜 85」小，这一根比掉血没有意义，要看胜负。

## 5. 局限

- **不是原局复现**：洗牌和敌人首招由内核按种子重新决定，包里的原预测战损（清单 `originalProjection`）不能和这里的掉血比。
- **版本差异**：v0.111.0 录制、v0.114.0 内核。ID 能对上不等于数值一致；第 2 节根状态对比里的几处不一致（`AEONGLASS` 人工制品层数、构造体人工制品、`MEMENTO_MORI` 费用与关键词、`DIRGE`/`ABUNDANCE` 消耗）没有查是版本变化还是内核问题。
- **失真没有逐场评估影响**：附魔（35 场）和遗物中途状态（42 场）占比高，单场局面和原局可能差得不少。遗物「非默认」是启发式，包含了一些不影响战斗的标记。
- **时点差**：根状态在第 1 回合开始之后，快照在开始之前，「内核有、快照没有」的差异只作提示。
- **样本有偏**：材料是求解器作者挑出的「原路线不够好」的对局，首领和 A10 偏多，只有 64 场。
- **区分度只在本内核与本搜索下成立**：每根只有一个种子，结果确定但没有种子间方差；「变差的根」说明束宽加大不保证更好，具体原因（保留策略、排序、评估）没有分析。
- 只验证了能建局、能求解，没有与真游戏对拍。
