# 锁步对拍扩大到千场：实体覆盖率与新发现的规则差异（2026-11-30）

接 `docs/LOCKSTEP-FREERUN-2026-11-30.md` 与三轮修复（`docs/FORK-FIXES-*-2026-11-30.md`）。三轮修复后种子 4026 的 50 场 `--anchor fight` 全部全程实质一致，但 50 场只碰到全部实体的一小部分。这一轮把对拍扩大到 1131 场，按实体覆盖率引导，系统地找规则差异。**只找、归因、记录，没有改内核。**

环境：游戏 v0.114.0、上游 CombatSolver b3398d8e、`sts2` release（分支 `tool/lockstep-coverage`，内核与三轮修复后的 main 相同）、`--anchor fight --max-turns 30`。
标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 结论

- **规模（实测）**：13 批共 1131 场、28941 步（状态比较 27794 步，只比结局 1103 步，跳过 33 步，另 11 步是真游戏拒绝动作、没有完成）。
- **覆盖率（实测）**：单人可打出的牌按牌 ID 634/634、含升级态 1267/1268；药水 67/67；怪物 112/112；怪物招式 300/316；单人能力 280/289；遗物在场 315/315（其中 92 个观测到「闪过」）。全集口径见第 2 节。
  - **2026-12-01 更新**：遗物改按「效果确实发生」判定，战斗内有效果的 193 件里 188 件触发并比对一致；怪物招式 305/316；单人能力 282/289。见 `docs/RELIC-COVERAGE-2026-12-01.md`。
- **实质发散 154 次，96 场有发散（实测）**。归因：
  - 130 次是 **Rust 内核错**，分 8 类，全部新记入 `docs/KNOWN-ISSUES.md`；
  - 18 次是**对拍器自身**的选牌映射问题（同 ID 同升级的多张牌选中了不同副本）；
  - 6 次**未归因**。
- 胜负不一致 1 场（流沙坑，见下表）。
- 抓取失败 20 次（3 种实体），Rust 侧没有一次导入失败或报不支持；Rust 执行报错 1 次。见第 4 节。
- 定向补漏 3 批 123 场：单人可打出牌从 632/634（按 ID）、1228/1268（含升级）补到 634/634、1267/1268；遗物在场从 194 补到 315。
- C# 老师路线用当前内核重新生成：63/64 场回放与 C# 结局一致；原有动作序列的 56 场，动作序列与旧文件逐项相同。见第 7 节。
- 另按协调者要求导出守门语料 387 场到 `corpus/gatekeeper/`，见第 8 节。

## 1. 规模

| 批次 | 种子 | phase | 场（生成数中的区间） | 步 | 比较/只比结局/跳过 | 发散次数 | 发散的场 | 提前结束 | 耗时 s |
|---|---|---|---|---|---|---|---|---|---|
| cov-sweep-4026-a/b | 4026 | sweep | 0–199（200） | 5110 | 4906 / 200 / 4 | 18 | 15 | 0 | 282 |
| cov-sweep-7001-a/b | 7001 | sweep | 0–199（200） | 5219 | 5013 / 198 / 8 | 31 | 17 | 1 | 270 |
| cov-sweep-7002-a/b | 7002 | sweep | 0–199（200） | 5160 | 4960 / 198 / 2 | 39 | 22 | 1 | 277 |
| cov-hr-4026-a/b | 4026 | high-risk | 0–199（200） | 5274 | 5066 / 199 / 9 | 35 | 22 | 1 | 279 |
| cov-syn-4026 | 4026 | synergy | 0–57（58） | 1154 | 1095 / 57 / 2 | 16 | 7 | 0 | 44 |
| cov-all-7003 | 7003 | all | 0–149（150） | 3621 | 3468 / 148 / 5 | 12 | 10 | 0 | 167 |
| cov-tgt1-4026 | 4026 | 定向（第 1 轮） | 41 | 748 | 715 / 22 / 0（另 11 步真游戏拒绝动作） | 1 | 1 | 19 | 36 |
| cov-tgt2-4026 / -5001 | 4026、5001 | 定向（第 2 轮） | 41 + 41 | 2655 | 2571 / 81 / 3 | 2 | 2 | 0 | 117 |
| **合计** | | | **1131** | **28941** | 27794 / 1103 / 33（+11） | **154** | **96** | 22 | ≈1470 |

- 分批：每批 100–150 场，`tools/lockstep-host/cov_batches.sh` 串行跑。每批前查游戏进程与空闲内存，墙钟上限 1200 秒，已完成的批跳过；每批都经 `run.sh` 做存档目录前后清单比对。
- 生成器的场景由（种子、phase、生成场数）决定。分批用 `--fights N --fight-start K --fight-count M`，与一次跑完 N 场的场景完全相同。
- 「提前结束」的原因：
  - 11 场：上游宿主自检「HotKernel 与真游戏状态戳不一致」。这是 C# 内核与真游戏的问题，与 Rust 无关；
  - 11 场：定向第 1 轮里，C# 内核选了真游戏拒绝的多人专属牌（`TryManualPlay` 返回 false，原因 `NoLivingAllies`）。这属于「C# 内核选了真游戏拒绝的动作」一类；
  - 2 场：开局即结束。
- 内存（实测）：每批宿主进程 RSS 峰值 197–253 MB（每 10 秒采样），没有随场数增长。整机空闲加非活跃内存始终在 6 GB 以上。

## 2. 覆盖率

「执行」与「在场」的口径见 `tools/lockstep-host/README.md`「覆盖统计」。简要地说：

- 牌要被真游戏实际打出（`CardPlayStarted`，含自动出牌）；
- 能力要被施加（`PowerReceived`）或在步边界在场；
- 遗物在步边界在场。「闪过」= `Flashed` 事件，是「触发过」的近似：原版很多遗物生效时不调 `Flash`，所以这一栏偏低；
- 招式要被执行（`MonsterPerformedMove`）。

另记「其中在比较步」：发生在 Rust 旁路做了比较的步里。

| 类别 | 全集 | 已覆盖 | 其中在比较步 | 覆盖率 |
|---|---|---|---|---|
| 牌（按牌 ID，任一升级态被打出） | 717 | 665 | 665 | 92.8% |
| 牌（含升级态，ID + 升级各算一项） | 1394 | 1306 | 1305 | 93.7% |
| **牌（单人可打出，按 ID）**：去掉 43 张多人专属、不可打出、诅咒、状态、任务牌 | 634 | 634 | 634 | **100%** |
| **牌（单人可打出，含升级态）** | 1268 | 1267 | 1266 | **99.9%** |
| 药水（被使用） | 67 | 67 | 67 | 100% |
| 怪物（出场） | 112 | 112 | 112 | 100% |
| 怪物招式（被执行） | 316 | 300 | 300 | 94.9% |
| 能力（被施加或在场） | 303 | 286 | 286 | 94.4% |
| 能力（单人：去掉上游列出的 14 个多人专属） | 289 | 280 | 280 | 96.9% |
| 能力（闪过） | 303 | 118 | 118 | 38.9% |
| 遗物（在场） | 315 | 315 | 315 | 100% |
| 遗物（闪过） | 315 | 92 | 92 | 29.2% |
| 附魔（在场 / 所在牌被打出） | 22 | 22 / 22 | 22 / 22 | 100% |
| 苦痛（在场 / 所在牌被打出） | 7 | 7 / 7 | 7 / 7 | 100% |
| 充能球（被生成） | 5 | 5 | 5 | 100% |
| 统治（Dread） | 12 | 12 | 12 | 100% |

全集的来源：

- 内核 ID 枚举 `sts2-types/src/generated_ids.rs`；
- 多人专属牌：反编译源码里的 `CardMultiplayerConstraint.MultiplayerOnly`；
- 多人专属能力：上游 `HotCoverageAuditor.MultiplayerOnlyPowers`；
- 怪物招式：反编译源码各怪物类里的 `new MoveState("<ID>"`。这个全集偏小：子类怪物（如 `DECIMILLIPEDE_SEGMENT_BACK`）和 `STUNNED` 这类伪招式不在里面，实测执行到的另有若干个不在全集里。

未覆盖清单见 `docs/LOCKSTEP-COVERAGE-UNCOVERED-2026-11-30.json`，主要是：

- 牌：仅剩 `DYING_STAR+1`（定向两轮都放进了牌组，但没被打出）。其余未覆盖的 51 个牌 ID 都是多人专属（43）、诅咒、状态或任务牌，单人局正常不能打出。
- 招式（16）：
  - 无动作或待机类：`NOTHING_MOVE`×5、`DIZZY_MOVE`×2、`STUN_MOVE`×2；
  - 依赖阶段或条件：`QUEEN` 的 `ENRAGE` / `EXECUTION` / `OFF_WITH_YOUR_HEAD`、`TEST_SUBJECT/BURNING_GROWL_MOVE`、`ROCKET/PRECISE_SMASH_MOVE_2`、`BYGONE_EFFIGY/SLEEP_MOVE_2`、`LIVING_SHIELD/SMASH_MOVE`。
  - 推断：这些招式要战斗打到后期或满足特定条件，随机动作的战斗多数在 30 回合内提前结束或被打死。
- 能力（单人 9）：`AMNESIA`、`CONCOCT`、`COORDINATE`、`FLANKING`、`GRAVITY`、`IMPROVEMENT`、`MAGIC_BOMB`、`NO_ENERGY_GAIN`、`SOULBOUND`。
  - 其中 `IMPROVEMENT_POWER` 上游标为战后结算；
  - `COORDINATE`、`CONCOCT`、`SOULBOUND`、`FLANKING` 的来源牌是多人专属牌（读码，按牌名对应，推断）。
- 闪过：遗物 223 个、能力 185 个没观测到，原因见上面的口径说明，不能当作「没触发」。

### 覆盖率随场数的增长（实测，按批次顺序累计）

| 场数 | 牌（含升级态） | 药水 | 招式* | 能力 | 遗物在场 | 怪物 |
|---|---|---|---|---|---|---|
| 100 | 641 | 67 | 277 | 251 | 189 | 109 |
| 200 | 865 | 67 | 304 | 264 | 189 | 111 |
| 300 | 992 | 67 | 319 | 269 | 189 | 112 |
| 400 | 1067 | 67 | 323 | 272 | 189 | 112 |
| 600 | 1155 | 67 | 327 | 274 | 189 | 112 |
| 800 | 1229 | 67 | 331 | 276 | 191 | 112 |
| 1008（现有生成器跑完） | 1240 | 67 | 332 | 276 | 194 | 112 |
| 1131（加定向补漏） | 1306 | 67 | 332 | 286 | 315 | 112 |

*招式一列含不在全集里的伪招式，只看增量。

- 牌：每 100 场的新增从 224 一路降到 7（第 900–1000 场）。
- 遗物：sweep 只从上游的 `CombatRelics`（HotKernel 有钩子的遗物）里抽，现有生成器在 189–194 封顶，剩下 121 个靠定向补上。
- 药水与怪物：前 300 场就全覆盖。

### 边界情形（实测，步数）

| 情形 | 出现步数 | 其中在比较步 |
|---|---|---|
| 0 费牌被打出（非自动出牌，实付 0 能量） | 4867 | 4860 |
| 战斗中生成的牌被打出 | 2851 | 2850 |
| 玩家生命 ≤ 20% | 2026 | 2026 |
| 重洗特征（弃牌堆 ≥2 → 0 且抽牌堆变多，近似） | 1753 | 1752 |
| 玩家受击被格挡完全吸收 | 1614 | 1614 |
| 敌人被溢出伤害打死 | 1439 | 1436 |
| 手牌满（≥10） | 1154 | 1154 |
| 斩杀（本动作后胜利） | 680 | 676 |
| 玩家战败 | 400 | 400 |
| X 费牌被打出 | 263 | 263 |
| 一个动作内 ≥2 个敌人死亡 | 100 | 100 |

这些情形在现有生成器下已经大量出现，没有为它们另造场景。

## 3. 实质发散的分类与归因

先排除对拍器自身的问题：

- 全部运行里 `map_fail` 都是 0；
- 每类至少看了一个复现包（`target/lockstep/<批>/repro/subst/...`），核对过动作的牌 ID、目标、选牌，以及 R_k 与 S_k 在本步之前实质一致；
- 发散后对拍器自动用真游戏状态重新对齐；
- 每批每类只存 1 个复现包（`--max-repro-per-class 1`），同类其余次数按类别签名、实体与场景归并。分类脚本见 `tools/lockstep_classify.py`（H1 规则会把 GamblersBrew 两次与 IronClub 一次也算进去，文档里手工改判为未归因，所以表中 H1 是 18、未归因是 6）。

| # | 类别（第一处不同的字段 + 实体） | 次数 | 涉及实体（实测） | 归因 | 把握 | 已知问题 |
|---|---|---|---|---|---|---|
| K2 | `player.{hand,draw,discard,exhaust}[*].(实际费用)`：不可打出牌 Rust 0、原版 -1 | 61 | AscendersBane、Dazed、Sadness、Decay、Wound、Greed、Void、Infection、Shame；多与 BorrowedTimePower 在场同时出现 | Rust 内核错：能量费用全局修正缺「原费用 < 0 不修正」守卫（与已修复的星费钩子同类） | 高（读码：`CardEnergyCost.GetWithModifiers`、`Hook.ModifyEnergyCostInCombat` 都有守卫，Rust `ordering.rs:58` 没有） | 新增 |
| K1 | `creatures.*.powers`：死者身上多一个 ImpaledPower | 50 | FoolishShot、TwinShot、TheShot、DivineShot、HeavyShot、RepeatShot、QuickShot、SkyShot、HobblingShot、DistilledChaos（自动打出射击牌） | Rust 内核错：`power::apply_new_with_extension` 跳过 `apply` 的守卫，射击击杀后仍给死者挂能力 | 高（7 个复现包里目标生命都是 0；读码原版 `PowerCmd.Apply` 在 `!CanReceivePowers` 时返回） | 新增 |
| H1 | `player.{hand,draw,discard,exhaust}` 顺序或同位置的费用：同 ID 同升级的多张牌，Rust 与真游戏选中了不同副本 | 18 | Survivor、Ashwater、DaggerThrow、LockedIn、SeekerStrike、SecretWeapon、SecretTechnique、Seance、Charge、Brand、Prepared、Acrobatics、Armaments | **对拍器问题**：选牌映射只按（牌 ID、升级、同键次序）在 Rust 候选里找，HotKernel 的次序按完整状态键（含费用修正等）计 | 中高（已看的 9 个包，牌堆的多重集合都相同，只是副本或位置不同；费用不同的副本被互换） | 否（不是内核问题） |
| K3 | `runRngs.Niche.*`：Rust 多掷 1 次 | 12 | Axebot（StockPower 重生） | Rust 内核错：重生时招式初始化里又空掷一次 Niche | 高（实测真游戏 Niche 计数 +1、Rust +2；读码原版只在 `SetUniqueMonsterHpValue` 掷一次） | 新增 |
| K6 | `creatures.*.currentHp`：Thrash 伤害偏低 | 3 | Thrash（消耗非铁甲战士的攻击牌） | Rust 内核错：`thrash_damage_variable` 只有铁甲战士分区列了牌，其余分区一律 0 | 高（读码 + 实测私有字段 4 对 12） | 新增 |
| K4 | `creatures.*.currentHp` + `creatures.player.powers`：伤害 7 对 21，GigantificationPower 未消耗 | 1 | Rattle（Osty 攻击牌）+ GigantificationPower | Rust 内核错：巨大化检查攻击者，原版检查牌的主人 | 高（读码） | 新增 |
| K5 | `(结局) live=Defeat rust=Ok`：SandpitPower 1 → 0 后玩家没死 | 1 | TheInsatiable + SandpitPower | Rust 内核错（行为），失效环节未定位 | 中（原版 `AfterRemoved` 强制击杀玩家，读码；Rust 有对应代码，但单独重放同一状态也不击杀，原因没查到） | 新增 |
| K7 | `player.energy`：回合开始能量 13 对 11 | 1 | LoopPower + GoldPlatedCables + PlasmaOrb | Rust 内核错：Loop 额外触发的被动走了触发次数钩子 | 高（读码 + 能量逐项核对） | 新增 |
| K8 | `player.hand`：少 2 张 Shiv | 1 | BladeSymphony（多人专属，定向塞入） | Rust 内核错：空实现 | 高（读码）；单人局正常拿不到 | 新增 |
| U | 未归因 | 6 | 见下 | — | — | 否 |

未归因的 6 次（都只记录现象，不下结论）：

1. `cov-sweep-7002-b f152 s10`：打出 StrikeDefect。真游戏 IronClub 计数 7 → 8 并抽牌（手牌 +2，抽牌计数 +1），Rust 计数同样到 8 但没抽牌。
   - 同一状态把计数改成 3、去掉 Normality、去掉已死的史莱姆，Rust 都不抽（实测）；
   - 读码 Rust IronClub 的写法与原版一致，没找到是哪道门拦住了抽牌；
   - 另外这一步 HotKernel 记了选牌（ChoiceSpecs > 0），Rust 没有问选择，可能牵涉 StratagemPower。
2. `cov-sweep-7002-b f107 s23`：MonologuePower 的 `_strengthApplied` 从第 20 步起真游戏 3、Rust 2，回合结束时力量回退量不同（真游戏 -1、Rust 移除）。没有前序状态，没定位。
3. `cov-sweep-7002-a f58 s6`：ChoChorus 自动打出 WahKi 后，真游戏移除了 StretchPower 6，Rust 保留，`_active` 等字段未清。推断与 Rust 用出牌序号而不是 CardPlay 引用匹配、外层牌的 AfterCardPlayed 匹配不上有关，未验证。
4. `cov-hr-4026-b f100 s0`、`f190 s2`：GamblersBrew 弃掉多张 Sly 牌再抽。真游戏 Reflex 进了弃牌堆，Rust 留在手里；第二场两张牌的去向不同。
   - 推断与弃牌顺序（选择顺序 vs 下标顺序）或 Sly 自动出牌的时机有关；
   - 不能排除是对拍器的选择映射。
5. `cov-sweep-7001-a f36 s30`（结束回合，`creatures.*.powers`）：前面第 25 步刚因 K1 重新对齐过；这批的复现包名额已用完，没有包。

记账层（不触发重新对齐）按类计数，全部属于已有的 A/B/C/E/F 等类别：

| 类 | 有差异的步数（各批合计） |
|---|---|
| `floorAddedToDeck`（各牌堆合计，E 类） | 2625 |
| `damageHistory[*]` 各字段（B 类，最多的一项 `cardSourceHandle` 711 步） | — |
| `keywordsAddedFromOutside`（各牌堆，F 类） | 1701 |
| `semanticHistory.actorEvents` | 257 |
| `localEnergyModifiers`（C 类） | 约 110 |
| `cloneOfHandle` / `deckCardHandle` | 约 160 |

- `semanticHistory.actorEvents` 是这一轮唯一出现次数多、此前文档没单独讨论的记账类，没有归因（未分层的字段之外，它不进实质层）。
- 未分层（私有字段等）共 88 类、3507 步。最多的是：
  - `PaelsEye._eligibleForExtraTurn` 457 步；
  - `ArtOfWar._previousTurnHadNoAttack` 413 步；
  - 玩家能力的 `applierCreatureHandle` 391 步；
  - `ChainsOfBindingPower._cardsAfflictedThisTurn` 235 步；
  - `CeremonialBeast._isInSecondPhase` 196 步；
  - 充能球原始值约 170 步。

  没有逐个归因。其中 `Thrash._damage` 的差异就是 K6 的前兆（第 2 步起就不同，第 18 步才显出实质差异）。所以未分层的私有字段差异可能藏着尚未显现的实质问题，这是下一步值得做的事。

## 4. 抓取失败、导入失败、Rust 报错

| 类别 | 次数 | 涉及实体 | 性质 |
|---|---|---|---|
| 抓取：`live_monster_state_unmapped@creatures[FAT_GREMLIN]` | 11 | FatGremlin（怪物状态抓取器不认识） | 抓取器功能缺口（上游 `InCombatLiveStateCapturer`），不是内核问题 |
| 抓取：`live_card_cost_unsupported@cards[...].starCost` | 9 | Slimed（5）、Bodyguard（2）、NotYet（2） | 同上：这些牌的星费表示抓取器不支持 |
| Rust 导入失败 / Unsupported | 0 | — | 这批场景里 Rust 没有一次导入失败或报不支持 |
| Rust 执行报错 `card … is not playable` | 1 | Unleash（`cov-hr-4026-a f46 s20`，CeremonialBeast 首领战） | Rust 判为不可打出，真游戏打出成功。跳过的步不存复现包，覆盖引导的动作依赖整批的历史，单场重跑不能复现，**未归因** |
| 选牌映射跳过「HotKernel 选牌已用完」 | 12 | Ashwater、GamblersBrew（各 4）、NeowsFury（2）、Guards、Purity | 对拍器：Rust 要的选择窗口比 HotKernel 记录的多 |

另外，Q001-Q02 的根状态带 `RELIC.DEPRECATED_RELIC`，Rust 导入报不支持（第 7 节）。这是社区原局里的已弃用遗物，不在对拍场景里。

## 5. 定向补漏

- **做法**：在宿主里新增 `TargetedScenarios.cs`，不改上游生成器。输入 `tools/lockstep_coverage.py targets` 从合并覆盖统计里算出的清单：未覆盖的单人可打出牌（区分升级态）、遗物、药水、怪物、附魔、苦痛。
  - 牌按所属角色分组，每场 6 张、每张 2 份，清空初始牌组，额外能量 4，玩家 200/200 生命；
  - 每场 3 个目标遗物；
  - 动作选择加 `--guide-prior`（预载已覆盖的牌）和 `--guide-upgrade`（「未见过」按牌 ID + 升级判断）。
- **第 1 轮**（41 场，清单 126 个牌键 + 121 个遗物）：
  - 19 场提前结束：11 场是多人专属牌被真游戏拒绝，8 场是 C# 状态戳不一致；
  - 之后清单改为排除多人专属牌（反编译源码判定）。
- **第 2 轮**（同一份 40 个牌键 + 121 个遗物，两个种子各 41 场）：没有提前结束。
- **效果**（实测）：
  - 单人可打出牌：按 ID 632 → 634（/634），含升级 1228 → 1267（/1268）；按含多人专属的全集算，按 ID 89.8% → 92.8%，含升级 88.9% → 93.7%；
  - 遗物在场：61.6% → 100%；
  - 单人能力：275 → 280（/289）；
  - 新增 3 次实质发散：K1 1 次、K3 1 次、K8 1 次；
  - 遗物只保证在场，「闪过」只从 90 增到 92：只是带在身上、没构造触发条件。
- **没做的**：
  - 招式与能力的定向：要构造特定阶段与条件，没做；
  - 「必须触发」的遗物场景。

## 6. 局限

- 动作仍由 C# HotKernel 选，Rust 跟着走。只能覆盖 HotKernel 选得出的动作；C# 与真游戏分叉的场会提前结束（11 场）。
- 每批每类只存 1 个复现包。同类其余次数的归因是按签名归并的推断，没有逐个看包。
- 「闪过」只是「触发过」的近似；「重洗特征」也是近似。
- 招式全集取自反编译源码的字面量，偏小。
- 选牌副本映射（H1）的问题会把真实的选择相关差异淹没在噪声里：同类牌有多份副本时，对拍器可能把内核错误判成映射问题，也可能反过来。修好映射需要按完整状态键匹配，这一轮没做。（2026-12-01 已改为按身份映射，H1 归零，见 `docs/LOCKSTEP-PICK-MAPPING-2026-12-01.md`。）
- 未分层字段（3507 步）没有逐个归因。
- 结局步只比胜负。

## 7. C# 老师路线重新生成

照 `docs/CSHARP-TEACHER-2026-11-30.md`「复现」的 `convert` 步：

- C# 轨迹直接用那次 `--versus --bundles` 30 秒档的产物（只读使用另一个工作副本的 `target/lockstep/teacher-t30/`）。C# 路线与 Rust 内核无关，所以没有重跑 versus；
- 用当前内核的 `sts2 teacher-convert` 重新转换回放，写回 `corpus/restored/teacher-csharp.json`。

| | 旧文件（第一轮修复后的内核） | 新文件（三轮修复后） |
|---|---|---|
| 有 Rust 动作序列（根状态） | 56 | 63 |
| 回放与 C# 结局一致（根状态，`verified`） | 55 | **63** |
| 从宿主请求转换一致（`hostVerified`） | 53 | 61 |

- 唯一不一致的 Q001-Q02：根状态和宿主请求都带 `RELIC.DEPRECATED_RELIC`，Rust 导入即报不支持，与上一位同事报告的 63/64 一致。
- 宿主请求一栏 61：Q008-O034、Q010-O042 没有宿主请求文件（manifest 里就没有），根状态一栏是一致的。
- **原有动作序列的 56 场：`actions` 与 `hostActions` 都与旧文件逐项相同**（实测逐场比较）。
  - 其中 Q006-O022（瀑布巨人）的动作序列不变，但从不一致变为一致；
  - 新增 7 场有了动作序列：Q003-O007、Q008-O033、Q012-O054、Q012-O055、Q013-O058、Q013-O060、Q014-O061，全部一致。
- `corpus/restored/README.md` 已更新数字。

## 8. 守门语料（协调者追加）

- `--export-gatekeeper`（`GatekeeperExporter.cs`）用同一套场景生成，只开战到第 1 回合，导出根状态（另补 `actIndex/mapCol/mapRow`）与宿主请求两种形式。
  - 第 0 场的根与对拍批次 `--export-roots` 导出的同一场 `sts2 diff-state --canonical` 0 处差异（实测）。
- 抽样规则写在 `corpus/gatekeeper/README.md` 与 `manifest.json`：每个种子、每个 phase 取前若干场，共取 399 场。
- 收录 387 场：
  - 按 phase：sweep 233、high-risk 78、synergy 28、all 48；
  - 按角色：Ironclad 78、Silent 67、Defect 60、Regent 55、Necrobinder 61、Fool 66；
  - 按房间：Monster 243、Elite 78、Boss 66；
  - 按模式：Standard 155、Dread 173、Blitz 59。
- 跳过 12 场：
  - 10 场：宿主请求构造报 `policy_unsupported: TheftPolicy 'PreserveResources'`，根状态能导出，但两种形式不全，没收；
  - 2 场：开局即结束。
- 抓取发生在真游戏出牌阶段，没有开局停在待选项的场。
- 验证（实测）：按清单等距抽 20 根，`sts2 bench`（`prod.json` / `prod-boss.json`，不限时，外加 900 秒墙钟上限）全部能读能解：胜 19、负 1、错误 0，总耗时 17 秒。全量批跑留给另一个代理。

## 9. 存档目录与运行约束

- 所有对拍与导出都经 `tools/lockstep-host/run.sh`：
  - 对拍 13 批，加上冒烟 1 次、守门导出 8 次（含 1 次 3 场的试跑），每次都做存档目录、mods 目录、CombatSolver/Sentry 用户目录的前后清单比对；
  - **全部无差异**（实测，存档目录 4921 项）。
- 每批前 `pgrep -x SlayTheSpire2` 都没有游戏进程。
- 同一时间只跑一个重型进程。没有部署模组、没有启动游戏本体、没有改内核五个包和上游副本。

## 复现

```bash
cargo build -p sts2-cli --release && dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
tools/lockstep-host/cov_batches.sh target/coverage/batches-main.txt      # 清单见第 1 节
python3 -I tools/lockstep_coverage.py merge -o target/coverage/merged-main.json 'target/lockstep/cov-sweep-*/coverage.json' 'target/lockstep/cov-hr-*/coverage.json' target/lockstep/cov-syn-4026/coverage.json target/lockstep/cov-all-7003/coverage.json
python3 -I tools/lockstep_coverage.py targets target/coverage/merged-main.json -o target/coverage/targets-2.json
tools/lockstep-host/run.sh cov-tgt2-4026 --lockstep --targeted $PWD/target/coverage/targets-2.json --seed 4026 --max-turns 30 --anchor fight --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --guide-prior $PWD/target/coverage/merged-main.json --guide-upgrade --out $PWD/target/lockstep/cov-tgt2-4026
python3 -I tools/lockstep_coverage.py merge -o target/coverage/merged-all.json 'target/lockstep/cov-sweep-*/coverage.json' 'target/lockstep/cov-hr-*/coverage.json' target/lockstep/cov-syn-4026/coverage.json target/lockstep/cov-all-7003/coverage.json 'target/lockstep/cov-tgt*/coverage.json'
python3 -I tools/lockstep_coverage.py report target/coverage/merged-all.json -o target/coverage/report.json --md target/coverage/report.md --uncovered-dir target/coverage
python3 -I tools/lockstep_coverage.py diverge -o target/coverage/divergences.json target/lockstep/cov-sweep-*/ target/lockstep/cov-hr-*/ target/lockstep/cov-syn-4026/ target/lockstep/cov-all-7003/ target/lockstep/cov-tgt*/
```

（第 1 轮定向用的清单是排除多人专属牌之前的版本 `targets-1.json`，引导预载 `merged-main.json`；第 2 轮预载的是加上第 1 轮的合并结果。）
