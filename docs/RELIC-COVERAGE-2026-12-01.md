# 遗物效果触发覆盖：每件战斗内遗物的效果真正被触发并与真游戏比对（2026-12-01）

接 `docs/LOCKSTEP-COVERAGE-2026-11-30.md`。那一轮遗物只统计到「在场」，「闪过」只有 92/315。这一轮给每件遗物定一个可判定的「效果确实发生了」的口径，按原版源码分类，用定向场景把没触发过的触发出来，逐步做完整状态比较。

环境：游戏 v0.114.0、上游 CombatSolver b3398d8e、分支 `tool/relic-coverage`（从主线 1096d5c 切出，内核即第五轮修复后的主线），`--anchor fight --max-turns 30`。
标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 结论

- **分类（读码）**：315 件遗物里，**战斗内有效果的 193 件**，战斗外（商店、休息处、奖励、地图、拾取、战斗结束后结算）122 件。
  - 193 件里 **131 件**的效果能在锁步里发生（第 0 步之后），**62 件**只在开战期间生效（开战效果或只在第 1 回合开始生效），锁步从开战后的真游戏状态 S_0 出发，比不到它们。
- **触发并比对一致：188/193（实测）**。
  - 锁步内 131 件：125 件效果被触发、所在步全部比较一致；3 件（Byrdpip、Wuppy、LavaLamp）战斗内的效果就是计数/状态同步，计数变化的步比较一致；Byrdine 与 GhostSeed 的开战部分经开战差分对拍一致（GhostSeed 战斗中途的分支没有自然来源，见第 5 节）。
  - 开战期间 62 件：新做的**开战差分对拍**（第 3 节）58 件一致。
- **发散 1 件：南瓜蜡烛 PumpkinCandle**，归因为**抓取问题**：抓取器不写它的剩余场数，Rust 读不到，前 5 场每回合少 1 能量（12 次实质发散，全部在这一件的定向场景里）。已记入 `docs/KNOWN-ISSUES.md`「抓取器与内核的接口约定问题」，没有改抓取。
- **没覆盖 4 件**：GamblingChip、Toolbox、ChoicesParadox（开局停在选择上，`sts2 new` 不能导出这种状态）、FurCoat（只在地图上标记过的房间生效，宿主建局没有地图标记）。
- **修掉的遗物错 1 个**：GhostSeed 开战时加的虚无没记进「外加」关键词（5764289，测试 `relics_a_m::ghost_seed_room_entered_records_ethereal_as_added_keyword`）。
- **转交引擎 / 怪物 / 能力的问题：无**。这一轮所有发散都落在 PumpkinCandle 上。
- **怪物招式**：305/316（+5：Queen 三招、LivingShield 的 SMASH、TestSubject 的 BURNING_GROWL）。剩下 11 个读码确认真游戏到不了，或执行时招式名是 `STUNNED`（第 6 节）。
- **单人能力**：282/289（+2：Amnesia、Improvement；本轮的运行加上一轮千场覆盖到的合起来算）。剩下 7 个的来源只有多人专属牌，或游戏里没有任何来源。
- **探针本身的教训（实测）**：第一版探针给有 `out` 参数的钩子注入了 Harmony 的 `__args`，Harmony 把参数数组写回 `out` 参数，改掉了真游戏的结果（RuinedHelmet 翻倍后的力量变成 0、费用修正丢失），造成假发散。修好后同一批 100 场开 / 关探针的 `steps.jsonl` 逐字节相同。
- 回归：按协调者调整，没有跑 high-risk / sweep 的 200 场回归；修了 GhostSeed 之后只重跑了触发它的开战差分场景（`rc-sc3`，14/14 一致）与它的单元测试。`cargo test --workspace --release -j 4` 全过：405 个测试、0 失败（35 组测试结果）。

## 1. 遗物分类与「效果确实发生」的口径

分类表入库为 `docs/RELIC-CATALOG-2026-12-01.json`（`tools/relic_catalog.py` 读原版反编译源码生成，只含遗物 ID、覆写的钩子名、计数字段名、被别处引用的模块名、分类与判定信号，不含源码）。每件遗物：

- `hooks`：覆写的钩子；`tags`：各钩子所属类别；`primary`：主类；
- `combat`：战斗内是否有效果；`preS0Only`：是否只在开战期间生效；
- `counter` / `counterFields`：计数器类及其字段；`externalRefs`：别处按类型查询它的模块；`manual`：读码后手工改判的理由。

### 1.1 类别（按主类，件数实测）

| 主类 | 含义 | 战斗内 193 件 | 其中只在开战期间 |
|---|---|---|---|
| card | 出牌触发（BeforeCardPlayed / AfterCardPlayed / 能量、星消耗后） | 34 | 0 |
| turn_start | 回合开始（AfterSideTurnStart、能量重置、抽牌前等） | 62 | 37 |
| turn_end | 回合结束（BeforeSideTurnEnd、Flush 等） | 7 | 0 |
| start | 战斗开始（BeforeCombatStart、进入战斗房间） | 28 | 22 |
| passive | 被动数值修正（Modify* / TryModify* / Should*：伤害、格挡、费用、抽牌数、能量、最大能量、能力层数、X 值……） | 28 | 3 |
| damage | 受伤 / 掉血 / 格挡 / 击杀 | 17 | 0 |
| pile | 抽牌 / 弃牌 / 消耗 / 洗牌 / 生成牌 | 13 | 0 |
| event | 药水、能力变化、充能球、箭 | 2 | 0 |
| ext | 没有钩子，由能力按类型查询（PaperKrane、PaperPhrog） | 2 | 0 |

- 计数器类（有计数字段并显示计数）37 件，其中战斗内 27 件。
- 战斗外 122 件：拾取 / 商店 / 休息处 / 奖励 / 地图 109 件，战斗结束后结算 10 件（BurningBlood、BlackBlood 等回血，FishingRod、ToyBox 等计数），另 3 件没有钩子（Circlet、FakeMerchantsRug、WongoCustomerAppreciationBadge）。
  - 战斗内核的范围：战斗结束后的效果不在内核里，锁步的结局步只比胜负。
  - 战斗内残留：战斗外遗物在战斗内没有效果。它们留下的状态（牌组里加的牌、升级、最大生命、金币、药水栏）都是 S_0 的一部分，由抓取给出。
  - 有开战一次性效果的遗物都已归入「战斗内 / 只在开战期间」，见第 3 节。
- 手工改判 6 件（`MANUAL`）：
  - BingBong、DarkstonePeriapt、LuckyFysh、BookOfFiveRings 只认「进入牌组（Deck）」的牌；读码确认牌、能力、怪物、药水里没有在战斗中往牌组加牌的效果，改判战斗外。
  - VenerableTeaSet 与 FakeVenerableTeaSet 只在休息处之后下一场战斗的第一次能量重置时生效，改判只在开战期间。
- 「只在第 1 回合」的判定：方法体有正向的「TurnNumber ≤ 1 / == 1」条件，或「TurnNumber > 1 / != 1 → return」提前退出；「== 1 → return」（跳过第 1 回合，如 Bread、IceCream）不算。规则对照了本轮的实测：被判为只在开战期间的遗物，没有一件在第 0 步之后触发过效果。

### 1.2 判定信号（`tools/lockstep-host/RelicTriggerProbe.cs`、`LockstepCoverage.cs`）

只观察真游戏，不改返回值或状态。

| 信号 | 判定 | 覆盖哪类 |
|---|---|---|
| `relic_flash` | `RelicModel.Flashed` 事件（原口径） | 多数主动效果 |
| `relic_mod` | (a) 原版在数值真正结算后调用 `Hook.AfterModifying*`（伤害、格挡、抽牌数、能量获得、能力层数、掉血、出牌次数、充能球被动次数、金币）与 `Hook.AfterPreventing*`（阻止清格挡、阻止死亡、阻止抽牌），把实际改了数值的模型作为参数传入，参数里出现的遗物记一次；(b) 没有这种回调的修正钩子（费用、星费、X 值、最大能量、充能球数值、攻击段数、伤害上限、召唤量、出牌去向、受击目标、Should* / TryModify*，以及能力直接调用的 `PaperKrane.ModifyWeakMultiplier` 等），在遗物的覆写上比较返回值与「不修正」的恒等值：Additive 为 0、Multiplicative 为 1、其余取同类型的入参，Should* 取基类默认，TryModify* 为 false，改列表的 void 钩子比较前后列表 | 被动修正 |
| `relic_effect` | 遗物的异步事件钩子（After* / Before*，返回 Task）执行前后，战斗可观测状态的指纹变了：生物的生命 / 最大生命 / 格挡 / 能力与层数，能量 / 星，各牌堆的牌与费用，药水，充能球，怪物下一招。钩子里引起的连锁效果也算在这件遗物上 | 触发类 |
| `relic_counter` / `relic_status` / `relic_field` | `DisplayAmountChanged` / `StatusChanged` 事件，遗物类自己声明的标量私有字段逐步比对有变化 | 计数器类 |
| `relic_hook` | 钩子被调用（只作诊断，不算触发） | — |

- 只在宿主执行动作期间与开战期间记，避开抓取状态、HotKernel 推演等旁路调用。开战期间的键加 `_setup` 后缀，单列，不算锁步内触发。
- 「效果确实发生」= `relic_flash ∪ relic_mod ∪ relic_effect`（非 `_setup`）。计数变化单独记。
- 每步的触发键写 `triggers.jsonl`，`tools/lockstep_coverage.py triggers` 按（场、步）与 `steps.jsonl` 连接：触发步是否做了状态比较（compared / outcomeOnly），以及比较有没有实质差异。比较是逐字段的整份状态比较，不只比结局。
- 实测：125 件锁步内触发一致的遗物里，91 件闪过、46 件有修正信号、82 件有事件效果；**34 件从不闪过**，旧口径会把它们算成「没触发」。
- 探针透明性（实测）：`LOCKSTEP_NO_RELIC_PROBE=1` 关掉探针，同一批 100 场（种子 4026、sweep）开 / 关两次运行的 `steps.jsonl` 逐字节相同。

## 2. 定向场景

- **基线**：先用带探针的对拍器重跑千场覆盖的 10 批生成器场景（`rc-base-*`，1008 场、25538 步、0 次实质发散），得到哪些遗物在随机场景里已触发。
- **定向**：`tools/lockstep_coverage.py relic-targets` 给还没触发、且能在锁步内触发的遗物生成显式场景，`TargetedScenarios.cs` 构造。
  - 自动规则：每件遗物 2 场。角色按遗物池，共享遗物按机制关键词挑角色；保留初始牌组，按源码关键词加牌（能力牌、消耗牌、诅咒 / 状态、虚无、可升级牌）、药水；一场首领战 200/200 生命，一场群怪且涉及生命阈值时低血。
  - 手写覆盖：`tools/relic_scenarios.json` 里有 23 件遗物与 11 个招式 / 能力场景。按读码写前置条件，例如：
    - ChemicalX 配 X 费牌，HelicalDart 配小刀，SneckoSkull 配中毒；
    - TheBoot 让玩家带虚弱，让攻击掉血 ≤ 4；
    - PenNib 的 `_attacksPlayed` 预置为 8，Metronome 的 `_orbsChanneled` 预置为 5，PumpkinCandle 的 `_kindleCount` 预置为 3；
    - BrilliantScarf 给足能量，让一回合打到第 6 张；Bookmark 配 RunicPyramid 保留手牌；
    - Queen / LivingShield 场景给另一个敌人挂无实体，先打死同伴。
- 规模（实测）：定向 2 轮共 65 场（`rc-tgt1` 56 场、`rc-tgt2` 9 场），2730 步，比较 2667 步。按协调者要求，每件遗物 1–2 场，触发到并比过一次为止。
- 只在开战期间生效的 62 件不放进锁步定向（锁步比不到），走第 3 节。

## 3. 开战差分对拍（新做，`tools/start_combat_diff.py`）

锁步从真游戏开战后的 S_0 出发，Rust 的开战实现（`CombatEngine::start_combat` 里的进入房间、BeforeCombatStart、第 1 回合开始）从来没有和真游戏比过。

- **做法**：
  - 真游戏：同一建局种子串、同一牌组与遭遇，各开一局「带遗物 R」与「不带 R」，导出两局的 S_0；
  - Rust：用「不带 R」那局 S_0 里的牌组、遗物、药水、敌人生命构造 `sts2 new` 场景，由内核自己开战；再加上 R 开一次；
  - 比较：两边「带 − 不带」的差。特征是玩家生命 / 最大生命 / 格挡 / 能量 / 最大能量 / 星 / 金币 / 充能球栏位、玩家能力与层数、各牌堆牌数与牌 ID 多重集合、牌上外加的关键词与本地费用修正、宠物、每个敌人的生命 / 格挡 / 能力。
  - 差分抵消两边建局的共同差异。实测不带遗物的两局在这些特征上本来就只差额外能量一项，手牌顺序也相同。
- **条件**：读码写在 `COND` 里：
  - 只在首领 / 精英房生效的（BathRobes、Pantograph、SlingOfCourage、TormentousCollar、BoomingConch）用对应遭遇；
  - 要私有计数的（Girya、VenerableTeaSet）同时预置真游戏字段与 Rust 场景的私有字段；
  - JeweledMask 加能力牌，PowerCell 加 0 费牌；
  - 以该遗物为初始遗物的角色避开（真游戏的「带」局会去重，Rust 场景会放两件）。
- **规模（实测）**：3 轮 480 场（`rc-sc1/2/3`，每场只打 1 回合），每件 2 组。
- **结果（实测）**：62 件里 58 件一致，牌 ID 也一致；GhostSeed、Byrdine 两件锁步内类别的开战部分也比了，一致。
  - 发现 1 个遗物错：GhostSeed（修复前真游戏 8 张牌的外加集合有虚无，Rust 0 张）。
  - 2 处表示差异按等价处理：
    - `FreeThisCombat` 与 `SetThisCombat(0)`：原版 `SetToFreeThisCombat` 就是 `SetThisCombat(0)`；Rust 两种都是本场绝对 0 费；
    - `temporaryCostOverride*` 字段：费用修正的另一种表示，锁步的 `ignore.txt` 同样忽略。
- **没比成**：
  - GamblingChip、Toolbox、ChoicesParadox：开局停在选择上，`sts2 new` 按约定拒绝导出（`docs/KNOWN-ISSUES.md`「开局停在待选项上的状态不能导出」）；
  - FurCoat：需要地图上的标记房间，两边都没变化；
  - BigHat 第一轮两边都没变化，第二轮换角色后一致。它取的是已解锁的虚无牌，结果依赖解锁状态。

## 4. 发散的归因

| 归因 | 次数 | 涉及 | 复现包 |
|---|---|---|---|
| 抓取问题（抓取器不写 PumpkinCandle 的剩余场数，Rust 键名也对不上） | 12（同一场 `rc-tgt1 f32` 每次结束回合） | PumpkinCandle | `target/lockstep/rc-tgt1/repro/subst/player.energy/f32-s002`：S_k 的遗物私有字段为空，结束回合后真游戏能量 4、Rust 3 |
| Rust 内核错 | 0（锁步内）；开战差分 1 处 | GhostSeed（已修） | `rc-sc3` 的 GhostSeed 两组 |
| 场景构造不合法 | 开战差分 1 组 | RingOfTheSnake（第一版给本来就带它的静默又加了一件） | `rc-sc2` 第 0 组；已改场景 |
| 探针自身（已修） | 第一版探针的若干次 | 有 `out` 参数的钩子 | 见「结论」最后一条；修好后同批 0 次 |
| 未归因 | 0 | — | — |

- 基线 1008 场与定向 9 场（`rc-tgt2`）、开战差分 480 场：0 次实质发散。
- 抓取失败与以前相同：FatGremlin 怪物状态 8 次，NotYet / Slimed / Bodyguard 星费 9 次。

## 5. 锁步内仍未直接触发的

- **GhostSeed 的 AfterCardEnteredCombat 分支**：只对「本地关键词没有虚无的基础打击 / 防御」生效。复制牌会带上原牌在开战时已加的虚无，读码没找到在战斗中新生成基础打击 / 防御的效果（与 `KNOWN-ISSUES` 原条目的判断相同）。DualWield / Nightmare 复制打击的场景实测没有触发。
- **Byrdpip、Wuppy、LavaLamp** 只有计数变化，但这就是它们在战斗内的全部效果：
  - Byrdpip 数打出的俯冲牌；
  - Wuppy 同步宠物生命；
  - LavaLamp 记本场是否受伤，效果在战斗外的卡牌奖励上。
- **PumpkinCandle**：触发了，发散，归因见第 4 节。

## 6. 怪物招式与能力

- **招式（实测）**：305/316。本轮新增：
  - QUEEN 的 OFF_WITH_YOUR_HEAD / EXECUTION / ENRAGE（女王挂无实体，玩家 30 力量先打死火炬融合体）；
  - LIVING_SHIELD 的 SMASH（先打死炮塔操作员）；
  - TEST_SUBJECT 的 BURNING_GROWL（打死两次进入第 3 阶段，第 3 招）。

  剩下 11 个（读码）：

  | 招式 | 原因 |
  |---|---|
  | BYRDPIP、BYRDINE_MONSTER、OSTY、PAELS_LEGION、WUPPY 的 NOTHING_MOVE（5） | 都是玩家方宠物；`CombatManager` 敌方回合只让 `Enemies` 执行招式，宠物的招式状态机永远不执行 |
  | CEREMONIAL_BEAST / TERROR_EEL 的 STUN_MOVE、TUNNELER / BOWLBUG_ROCK 的 DIZZY_MOVE（4） | 晕眩都经 `CreatureCmd.Stun` → `StunInternal` 换成临时招式 `STUNNED`，执行时记作 `<怪物>/STUNNED`（四个都实测执行过）。命名招式状态只在状态机里出现；BowlbugRock 的分支要在晕眩之后仍失衡，而晕眩招式本身清掉失衡 |
  | ROCKET/PRECISE_SMASH_MOVE_2、BYGONE_EFFIGY/SLEEP_MOVE_2（2） | 加进了状态机，但没有任何状态的后续指向它们，也没有别处按名切换（全反编译源码只在定义处出现） |

- **单人能力（实测 + 上一轮）**：282/289。本轮新增：
  - AMNESIA：初始能力注入；原版来源是知识恶魔统治开局二选一里的「失忆」；
  - IMPROVEMENT：MadScience 设为能力型、附加效果为 Improvement；原版在战斗结束时结算。

  剩下 7 个（读码）：CONCOCT、COORDINATE、FLANKING、SOULBOUND 的唯一来源是多人专属牌；GRAVITY、MAGIC_BOMB、NO_ENERGY_GAIN 在游戏里没有任何来源。
  - 本轮基线只重跑了生成器场景，CACOPHONY 等 5 个能力上一轮靠定向补到，本轮没有重新定向，所以本轮单独的数字是 277。

## 7. 局限

- 「效果发生」的事件信号是状态指纹，钩子里等待期间若有别的任务插进来，会把它的效果算在这件遗物上（推断：离线宿主里命令同步完成，没有观察到）。
- 被动修正只在执行动作的窗口内记。修正在预览里生效而结算时不生效的情形，算不算触发取决于结算路径（伤害 / 格挡等走 `AfterModifying*` 的是按结算算的）。
- 定向场景的动作仍由 HotKernel 随机选。每件遗物 1–2 场，触发到为止，没有追求每件遗物的多种触发路径（例如同一件遗物在不同牌堆状态下的分支）。
- 开战差分只比一组特征，不是整份状态。RNG 计数、伤害记录、未分层私有字段不在里面；Rust 开战路径的 RNG 起点与真游戏不同时，随机效果的牌 ID 可能不同（本轮没有出现）。
- 开局停在选择上的 3 件没有比；FurCoat 需要地图标记，宿主建局做不到。
- 抓取器里 Rust 读而抓取不写的遗物私有键还有若干个（见 `KNOWN-ISSUES` 的 PumpkinCandle 条），读码判断都不影响锁步，但影响「抓取状态 → Rust 自己开下一场」的用法。

## 复现

```bash
set -o pipefail; cargo build -p sts2-cli --release -j 4 2>&1 | grep -E "^error|Finished"
dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
export STS2_DECOMPILED=<反编译源码根目录>   # 只读
python3 -I tools/relic_catalog.py --decompiled $STS2_DECOMPILED -o docs/RELIC-CATALOG-2026-12-01.json
# 基线（10 批，清单同千场覆盖，标签前缀 rc-base-）
BATCH_TIMEOUT=1800 tools/lockstep-host/cov_batches.sh target/coverage/batches-base.txt
python3 -I tools/lockstep_coverage.py triggers --catalog docs/RELIC-CATALOG-2026-12-01.json -o target/coverage/trig-base.json 'target/lockstep/rc-base-*/'
# 定向
python3 -I tools/lockstep_coverage.py relic-targets --catalog docs/RELIC-CATALOG-2026-12-01.json --triggers target/coverage/trig-base.json --overrides tools/relic_scenarios.json -o target/coverage/rt-1.json
tools/lockstep-host/run.sh rc-tgt1 --lockstep --targeted $PWD/target/coverage/rt-1.json --seed 4026 --max-turns 30 --anchor fight --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/lockstep/rc-tgt1
# 开战差分
python3 -I tools/start_combat_diff.py pairs --catalog docs/RELIC-CATALOG-2026-12-01.json -o target/coverage/sc-pairs.json
tools/lockstep-host/run.sh rc-sc --lockstep --targeted $PWD/target/coverage/sc-pairs.json --seed 4026 --max-turns 1 --anchor fight --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/lockstep/rc-sc --export-roots $PWD/target/lockstep/rc-sc/roots
python3 -I tools/start_combat_diff.py compare --roots target/lockstep/rc-sc/roots --sts2 target/release/sts2 -o target/coverage/sc-diff.json
```

所有运行都经 `tools/lockstep-host/run.sh`：存档目录（4921 项）、mods 目录（503 项）、CombatSolver / Sentry 目录（74 项）前后清单每次都无差异；每次运行前 `pgrep -x SlayTheSpire2` 都没有游戏进程。
