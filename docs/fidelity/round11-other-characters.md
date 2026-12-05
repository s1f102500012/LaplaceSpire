# 第十一轮：其余角色的「打出途中重新升级」修复（2026-12-05）

分支 `fix/kernel-round11`，基于 main `8a93a8b`（第十轮合入点）。

**状态**：已编译、已测试。只有内核单元测试；没有跑宿主、没有真游戏对拍，也没有其他角色的整局外壳复现材料（见第 6 节）。

**标注口径**：
- **读码**：读过原版反编译源码（类名 / 方法名见文中，不摘录代码）或内核源码得出；
- **实测**：本轮在本机跑出的结果（单元测试、cargo 输出）；
- **推断**：没有直接证据、由读码结论推出。

## 1. 机制回顾（读码）

第十轮在故障机器人的牌上定位到同一个机制：

1. DampenPower 的施加者（MagiKnight）在玩家一次打出途中死去；
2. `DampenPower.AfterDeath` 移除 Dampen，`AfterRemoved` 用 `CardCmd.Upgrade` 把被降级的牌当场升级回去，**包括正在打出的这张**；
3. 原版 `DynamicVars.*` 与 `IsUpgraded` 在用到时才读，所以这张牌后半段的效果按升级后的数值结算。

内核各角色 `on_play` 开头取一次 `upg` 快照，之后一直用它，于是后半段少算。

另外两点：
- 原版 `CardCmd.Upgrade` 在 `CombatManager.IsEnding` 时直接返回，与内核 `dampen_after_removed_by_ext` 在战斗结束中跳过还原一致（读码）。所以只有「还有别的敌人活着」时才会重新升级；第十轮文档 1.3 节候选 3 的疑问以此为准。
- 本轮测试里都加了第二只活着的敌人，就是这个原因。

### 1.1 判定规则

只在下面两个条件同时成立时改：
- 原版的读取发生在某个**能打死敌人**的命令之后；
- 内核原来在那个命令之前用快照。

「能打死敌人」包括直接伤害，也包括经由钩子的间接伤害。本轮读码找到的间接致死钩子：

| 前置命令 | 经由的钩子（读码） |
|---|---|
| 获得格挡 | `JuggernautPower`（主宰） |
| 失去生命 | `InfernoPower`（地狱火） |
| 抽牌 | `SpeedsterPower`（加速者，非手动抽牌）、`CacophonyPower` |
| 生成状态牌 | `SmokestackPower`（烟囱） |
| 玩家给敌人施加减益 | `SleightOfFleshPower`（巧手）。临时力量类能力的 `BeforeApplied` 会施加负的 `StrengthPower`，同样触发；`ITemporaryPower` 本身除外 |
| 消耗 | 卡戎之灰 `CharonsAshes`、`ForgottenSoul` |
| 丢弃 | 铜钹 `Tingsha` |
| 生成充能球 | 节拍器 `Metronome` |
| 获得星辰 | `BlackHolePower`（黑洞） |
| Osty 失去生命 | `NecroMasteryPower` |
| 拔箭 | 麻绳 `Twine` 给格挡 → 主宰 |

读码确认**没有**伤害钩子的前置命令：
- 召唤（`AfterSummon`）、锻造（`AfterForge`）；
- 获得能量、变形；
- 只给自己加的能力、生成非状态牌、加减充能球槽、洗牌、选牌。

这些命令之后的读取一律归「无需改」。

### 1.2 读一次还是每轮读（读码）

- 原版 `for (i < DynamicVars.X)` 的循环条件每轮都重读。
- 循环体里读 DynamicVar 的 foreach，每轮也重读。
- 把 `BlockVar` / `DamageVar` 对象本身交给 `CreatureCmd.GainBlock` / `CreatureCmd.Damage` 的，在每次调用内部现读。

内核按同样的粒度改成现读：循环里每轮读，多次施加各读一次。

## 2. 扫描范围（读码）

脚本只读扫描原版反编译源码，找出 `OnPlay` 里「状态命令之后才读 `DynamicVars` / `IsUpgraded`」的位置，逐一对照内核。

| 牌池 | 原版读取点 |
|---|---|
| 铁甲战士 Ironclad | 30 |
| 静默猎手 Silent | 22 |
| 储君 Regent | 36 |
| 亡灵契约师 Necrobinder | 27 |
| 愚者 Fool | 42 |
| 故障机器人 Defect（复查） | 33 |
| 无色 Colorless | 14 |
| 事件 Event | 9 |
| 衍生 Token | 10 |
| 状态 Status | 1 |
| 合计 | **224** |

- 扫描另外补了一遍循环读取：for / while / foreach 体内现读的，如弹跳药瓶、刀刃之舞、飞刀陷阱、灾变、魔术师、愚者、邪眼、死门、终末之日、负脉冲、垂死之星、爆发、刺耳哀嚎等。
- 诅咒牌没有出现在扫描结果里，即没有命令之后的升级读取（读码）。

### 结论计数（按牌）

| 类别 | 张数 |
|---|---|
| **已修** | **109** |
| 无需改 | 107 |
| 待办 | 3 项（见第 4 节） |

**已修（109）的分布**：

| 牌池 | 张数 | 备注 |
|---|---|---|
| 铁甲战士 | 26 | 含痛击 |
| 静默猎手 | 18 | |
| 储君 | 13 | |
| 亡灵契约师 | 14 | |
| 愚者 | 19 | |
| 无色 / 事件 / 衍生 | 15 | |
| 故障机器人（新增） | 4 | |

另外两项改动：
- 锤击（Maul）、痛击（Thrash）的降级字段还原；
- 新增共用的 `cards::is_upgraded_now`。

**无需改（107）**：第十轮已修的 14 张单独列在第 3 节末尾，不计入这 107。

## 3. 结论表

所有代码改动在同一个提交 `d737179`。

「原版读法」一列说明原版在哪个命令之后读哪个变量，都是读码结论。「内核原来」一列：如无特别说明，都是 `on_play` 开头的 `upg` 快照。改法都是把读取挪到命令之后，用 `is_upgraded_now` 现读；有不同之处在该列注明。

### 3.1 铁甲战士（26）

| 牌 | 原版读法（读码） | 改法 |
|---|---|---|
| Armaments 武装 | 格挡之后读 `IsUpgraded`（主宰） | 格挡后现读 |
| Bash 痛击 | 攻击之后读 Vulnerable | 攻击后现读 |
| BloodWall 血墙 | 失去生命之后读 Block（地狱火） | 失去生命后现读 |
| Bloodletting 放血 | 失去生命之后读 Energy | 同上 |
| Brand 烙印 | 失去生命、消耗之后读 Strength（含续行） | 消耗后现读 |
| Break 破坏 | 攻击之后读 Vulnerable | 攻击后现读 |
| Breakthrough 突破 | 失去生命之后读 Damage | 失去生命后现读 |
| BurningPact 燃烧契约 | 消耗之后读 Cards（卡戎之灰；含续行） | 消耗后现读 |
| EvilEye 邪眼 | 每次把 BlockVar 交给 GainBlock | 第二次格挡再现读 |
| Feed 狂宴 | 攻击之后读 MaxHp | 打死分支里现读 |
| FiendFire 恶魔之焰 | 消耗完读 Damage | 消耗后现读 |
| FightMe 来打我啊 | 攻击之后读 Strength | 攻击后现读 |
| FlameBarrier 火焰屏障 | 格挡之后读反伤值 | 格挡后现读 |
| Hemokinesis 御血术 | 失去生命之后读 Damage | 失去生命后现读 |
| IronWave 铁斩波 | 格挡之后读 Damage | 拆成格挡后单独读伤害 |
| Mangle 撕裂 | 攻击之后读 StrengthLoss | 攻击后现读 |
| Offering 祭品 | 失去生命、得能量之后读 Cards | 失去生命后现读 |
| PommelStrike 剑柄打击 | 攻击之后读 Cards | 攻击后现读 |
| Rampage 暴走 | 攻击之后读 Increase | 攻击后现读 |
| SecondWind 重振精神 | 每次消耗之后现读 Block | 逐张消耗后现读 |
| SetupStrike 预备打击 | 攻击之后读 Strength | 攻击后现读 |
| Stoke 添柴 | 消耗之后读 `IsUpgraded` | 消耗后现读 |
| Taunt 嘲讽 | 格挡之后读 Vulnerable | 格挡后现读 |
| TrueGrit 坚毅 | 格挡之后读 `IsUpgraded` | 格挡后现读 |
| Uppercut 上勾拳 | 攻击之后读一次 Power，弱化、易伤共用 | 攻击后读一次 |
| Thrash 痛殴 | 攻击之后读 `Damage.BaseValue` 再加吞掉的伤害 | 攻击后按当时的升级级数取基础值 |

### 3.2 静默猎手（18）

| 牌 | 原版读法（读码） | 改法 |
|---|---|---|
| Assassinate 暗杀 | 攻击之后读 Vulnerable | 攻击后现读 |
| BouncingFlask 弹跳药瓶 | 每轮现读 Repeat 与 Poison（巧手） | 改成 while 循环，每轮重读 |
| CloakAndDagger 斗篷与匕首 | 格挡之后读小刀数 | 格挡后现读 |
| Dash 冲刺 | 格挡之后读 Damage | 拆开，格挡后单独读伤害 |
| EchoingSlash 回响斩 | 每轮把 DamageVar 交给 Damage | 每轮现读 |
| EscapePlan 逃跑计划 | 抽牌之后读 Block（加速者） | 抽牌后现读 |
| Haze 迷雾 | 施加中毒之后读 Weak | 中毒后现读 |
| HiddenDaggers 暗藏匕首 | 丢弃之后读 `IsUpgraded`（铜钹；含续行） | 丢弃后现读 |
| KnifeTrap 飞刀陷阱 | 逐把：先现读 `IsUpgraded` 决定升不升这把，再自动打出 | 改成逐把循环（见 3.8） |
| LegSweep 扫腿 | 格挡之后读 Weak | 格挡后现读 |
| Neutralize 中和 | 攻击之后读 Weak | 攻击后现读 |
| Outbreak 爆发 | 逐个敌人现读 Poison | 逐个敌人现读 |
| PiercingWail 刺耳哀嚎 | 逐个敌人现读 StrengthLoss（临时力量的负力量触发巧手） | 逐个敌人现读 |
| PoisonedStab 淬毒刺击 | 攻击之后读 Poison | 攻击后现读 |
| StormOfSteel 钢铁风暴 | 丢弃之后读 `IsUpgraded` | 丢弃后现读 |
| Strangle 勒脖 | 攻击之后读能力层数 | 攻击后现读 |
| SuckerPunch 偷袭 | 攻击之后读 Weak | 攻击后现读 |
| Suppress 压制 | 攻击之后读 Weak | 攻击后现读 |

### 3.3 储君（13）

| 牌 | 原版读法（读码） | 改法 |
|---|---|---|
| BeatIntoShape | 攻击之后读 CalculationBase / CalculationExtra | 攻击后现读 |
| Bulwark | 格挡之后读 Forge（主宰） | 格挡后现读 |
| Constellation | 抽牌之后读 Block（加速者） | 抽牌后现读 |
| CrushUnder | 攻击之后读 StrengthLoss，一次 Apply 给全体 | 攻击后读一次 |
| DyingStar | 逐个敌人现读 StrengthLoss | 逐个敌人现读 |
| GuidingStar | 攻击之后读 Cards | 攻击后现读 |
| Hegemony | 攻击之后读 Energy | 攻击后现读 |
| HiddenCache | 得星之后读 StarNextTurnPower（黑洞） | 得星后现读 |
| ManifestAuthority | 格挡之后读 `IsUpgraded` | 格挡后现读 |
| Patter | 格挡之后读 Vigor | 格挡后现读 |
| PhotonCut | 攻击之后读 Cards | 攻击后现读 |
| SolarStrike | 攻击之后读 Stars | 攻击后现读 |
| WroughtInWar | 攻击之后读 Forge | 攻击后现读 |

### 3.4 亡灵契约师（14）

| 牌 | 原版读法（读码） | 改法 |
|---|---|---|
| BoneShards | Osty 攻击之后读 Block | 攻击后现读 |
| CaptureSpirit | 伤害之后读 Cards（灵魂数） | 伤害后现读 |
| DeathsDoor | 每次把 BlockVar 交给 GainBlock | 后续格挡逐次现读 |
| Debilitate | 攻击之后读能力层数 | 攻击后现读 |
| Delay | 格挡之后读 Energy | 格挡后现读 |
| DrainPower | 攻击之后读 Cards | 攻击后现读 |
| EndOfDays | 逐个敌人现读 Doom | 逐个敌人现读 |
| Fear | 攻击之后读 Vulnerable | 攻击后现读 |
| HighFive | 攻击之后读 Vulnerable | 攻击后现读 |
| NegativePulse | 格挡之后、逐个敌人现读 Doom | 逐个敌人现读 |
| Reave 收割 | 攻击之后读 `IsUpgraded`（生成的灵魂是否升级） | 攻击后现读 |
| Scourge | 施加灾厄之后读 Cards（巧手） | 施加后现读 |
| SicEm | 攻击之后读能力层数 | 攻击后现读 |
| TheScythe | 攻击之后读 Increase | 攻击后现读 |

### 3.5 愚者（19）

| 牌 | 原版读法（读码） | 改法 |
|---|---|---|
| ArrowStab | 攻击之后读 AimPower | 攻击后现读 |
| BrightenUp | 生成悲伤（状态牌，烟囱）之后读 Joy | 生成后现读 |
| ChoBarbs | 格挡之后读 ChoBarbsPower | 格挡后现读 |
| ChoFirm | 每次把 BlockVar 交给 GainBlock | 第二次起逐次现读 |
| ChoLimbs | 同上 | 同上 |
| ChoReady | 格挡之后读 Aim | 格挡后现读 |
| DislikeYou | 攻击之后读能力层数 | 攻击后现读 |
| HobblingShot | 射箭之后读 Power，弱化、易伤各读一次（巧手） | 各读一次 |
| KiHop | 攻击之后读张数 | 攻击后现读 |
| KiWhip | 攻击之后读 Energy | 攻击后现读 |
| Nail | 攻击之后读 Power，弱化、易伤各读一次 | 各读一次 |
| PunchOfJoy | 攻击之后读 Cards | 攻击后现读 |
| Timber | 打死目标之后读 OnKillDamage | 打死后现读 |
| TrickShot | 射箭之后读张数 | 射箭后现读 |
| Uproot | 拔箭之后读 Vulnerable（麻绳 → 主宰） | 拔箭后现读 |
| WahCho | 格挡之后读 Damage | 格挡后现读 |
| WahChoKi | 攻击之后读 Block，格挡之后读 Cards | 两处分别现读 |
| WahTouch | 攻击之后读 Vulnerable | 攻击后现读 |
| Wrest | 拔箭之后读 Cards | 拔箭后现读 |

### 3.6 无色 / 事件 / 衍生（15）

| 牌 | 原版读法（读码） | 改法 |
|---|---|---|
| HandOfGreed 贪婪之手 | 打死目标之后读 Gold | 打死后现读 |
| Jackpot | 攻击之后逐张现读 `IsUpgraded` | 逐张现读 |
| Knockdown | 攻击之后读能力层数 | 攻击后现读 |
| Maul 锤击 | 攻击之后读 Increase | 攻击后现读（降级还原见 3.7） |
| NeowsFury | 攻击之后读 Cards | 攻击后现读 |
| Relax | 格挡之后读 Cards / Energy | 格挡后读一次（中间只隔给自己的能力） |
| Restlessness | `for` 每轮现读 Cards，抽完再读 Energy（加速者） | 抽牌循环每轮重读，能量在抽完后读 |
| Squash | 攻击之后读 Vulnerable | 攻击后现读 |
| TheBall | 攻击之后读 Increase | 攻击后现读 |
| TheDevil | 消耗之后在预载回调里读 `IsUpgraded` | 消耗后读一次（预载期间只有洗牌） |
| TheMagician | `for` 每轮现读 Repeat（节拍器）；加槽数用快照 | 改成 while，每轮重读 |
| TheSun | 抽牌之后读 Energy | 抽牌后现读 |
| TheHermit | 丢弃 / 消耗之后读 Cards（铜钹 / 卡戎之灰） | `apply_the_hermit` 接收牌句柄，丢弃后现读 |
| Catastrophe 灾变 | `for` 每轮现读 Cards | 剩余次数随本牌升级状态的变化调整（`adjust_remaining_for_upgrade`） |
| TheFool 愚者 | 同上 | 同上 |

### 3.7 锤击 / 痛殴的降级还原（读码）

上面两张改成攻击后现读之后，降级也必须还原字段。否则会出现：
1. 降级时字段没动；
2. 重新升级时 `on_upgrade` 又 +1 / +2；
3. 攻击后现读到的值偏高。

两张牌的处理：
- **锤击**：原版 `AfterDowngraded` 把 Damage 还原为规范 5，再加回 `ExtraDamageFromMaulPlays`，Increase 回到规范 2。内核 `Maul._damage` 减掉升级部分，删掉 `Maul._increase`。
- **痛殴**：原版 `AfterDowngraded` 把 Damage 还原为规范 4 再加回 ExtraDamage。内核 `Thrash._damage` 减掉「每级 2」。

改在 `cards/mod.rs::card_on_downgrade`，与第十轮爪击同一处。

### 3.8 故障机器人复查（新增 4）

| 牌 | 原版读法（读码） | 改法 |
|---|---|---|
| Compact | 格挡之后读 `IsUpgraded`（生成的燃料是否升级；主宰） | 格挡后现读 |
| FlakCannon 高射炮 | 消耗完状态牌才读 Damage（卡戎之灰） | 消耗后现读 |
| GeneticAlgorithm 遗传算法 | 格挡之后读 Increase | `read_ga_increase` 挪到格挡之后 |
| Scavenge | 消耗之后读 Energy（含续行） | 消耗后现读 |

辅助函数 `is_upgraded_now` 从 `defect.rs` 提到 `cards/mod.rs`，各角色共用。

飞刀陷阱的逐把循环：
- 每把先现读升级状态，再自动打出；
- 某把停在选择上时，插入 `ContinuationFrame::AutoPlayResume` 记下剩余的，遇到非 Completed 结果就停。
- 小刀本身不会发起选择，所以推断这条续行路径走不到。

## 4. 待办

1. **降级字段还原（第十轮「第二步」遗留）**：国王之拳 KinglyPunch、君王之刃 SovereignBlade、Whistle、Disintegration 以私有字段镜像动态变量，降级时没有还原。
   - 读码看，它们的读取不在致死命令之后，所以本轮的现读问题不涉及它们；但降级期间打出时数值可能偏高。
   - 需要逐张核对原版 `AfterDowngraded` 后再改。
   - 暴走 Rampage、TheBall 不需要：升级不改它们的 Damage（读码）。
2. **Conqueror 顺序**：原版先锻造、再施加 ConquerorPower，内核反过来。只是顺序不同，数值一样（读码）。锻造没有伤害钩子，所以推断不影响结果；没改。
3. **自动打出续行时的升级差**：飞刀陷阱、灾变、愚者在某张被自动打出的牌停在选择上、续行期间本牌升级状态又变了时，续行路径不再按升级差调整剩余次数。推断实战极少见；没有复现材料。

钩子侧（遗物 / 能力 / 药水）的核对结论：
- **迷你加农炮 MiniatureCannon**：原版在 `ModifyDamage` 里逐下读本牌升级状态；内核 `AttackBuilder` 也逐下调用修正，一致（读码）。
- **DampenPower 战斗结束中不还原**：与原版 `CardCmd.Upgrade` 的 `IsEnding` 判断一致（读码）。
- 卡牌钩子扫描只扫出战鼓 DrumOfBattle，它的前置是获得能量，打不死人，无需改（读码）。
- 药水、充能球、附魔里没有读卡牌升级状态的地方（读码）。
- 钩子侧本轮**没有改动**。

## 5. 已核对、无需改（107，读码）

**原版先把值存进局部变量，再执行命令（9）**：
Expose、Malaise、Prepared、Putrefy、Shockwave、TheEmpress、KiChant、Sacrifice、ImitationLearning。

**命令之后读的变量不随升级变化（55）**：
Adrenaline、Backflip、Blur、LeadingStrike、WraithForm、ShrugItOff、Colossus、Thunderclap、ExpectAFight、DemonicShield、AstralPulse、BigBang、Comet、FallingStar、GammaBlast、GatherLight、Glimmer、Glow、KnockoutBlow、MeteorShower、Monologue、SpoilsOfBattle、RefineBlade、HeirloomHammer、DecisionsDecisions、Fetch、GraveWarden、Deathbringer、Defy、BorrowedTime、Neurosurge、Friendship、BowSmack、Jest、SorrowfulStrike、Vitriol、SteadyCadence、Finesse、FlashOfSteel、Equilibrium、MightyShield、MightyWeapon、PanicButton、SeekerStrike、MinionStrike、Joy、ChargeBattery、CompileDriver、Hyperbeam、IceLance、Quadcast、Refract、Sunder、SweepingBeam、LightningRod。

**前置命令打不死敌人（40，规则见 1.1）**：
Abrasive、FanOfKnives、UpMySleeve、BladeDance、Begone、Charge、Guards、Convergence、SeekingEdge、SummonForth、Plot、Invoke、Dirge、PullAggro、Spur、SharedFate、GlimpseBeyond、LegionOfBone、Florescence、DeepStretch、Encore、Enrapture、ShowOff、Brace、KiRest、BulkUp、BiasedCognition、Modded、Reboot、EnergySurge、Prowess、TheStar、TheMoon、BrightestFlame、DualWield、HuddleUp、Rally、PrimalForce、BladeSymphony、Largesse。

其中 Largesse 只在读 `IsUpgraded` 之前播动画，没有战场命令。

**其他（3）**：
- SelfDeprecate：循环只在多人下多于一轮；Plot、HuddleUp 同理，已计入上一类。
- MadScience：附加效果的读取与升级无关。
- ConsumingShadowPower：读的变量不随升级变化。

**第十轮已修（14，不计入上面的 107）**：
BeamCell、Chaos、Claw、ConsumingShadow、Coolheaded、Darkness、FocusedStrike、Ftl、GoForTheEyes、Hibernate、Null、RocketPunch、Scrape、TeslaCoil。

## 6. 测试（实测）

新增 8 条场景单测，每个角色至少一条。做法仿照第十轮的 `rocket_punch_draws_upgraded_count_after_killing_dampen_caster`：
1. 给玩家挂 DampenPower（已升级的牌当场降级）；
2. 另放一只活着的敌人；
3. 用这张牌打死施加者，断言后续效果按升级后的数值结算。

| 测试 | 文件 | 修前（实测） | 修后 |
|---|---|---|---|
| `pommel_strike_draws_upgraded_count_after_killing_dampen_caster` | `cards_ironclad.rs` | 失败：抽 1，应 2 | 通过 |
| `echoing_slash_second_pass_uses_upgraded_damage_after_killing_dampen_caster` | `cards_silent.rs` | 失败：另一只剩 30，应 27 | 通过 |
| `guiding_star_grants_upgraded_draw_after_killing_dampen_caster` | `cards_regent_necro.rs` | 失败：下回合抽 2，应 3 | 通过 |
| `reave_generates_upgraded_soul_after_killing_dampen_caster` | `cards_regent_necro.rs` | 失败：灵魂升级级数 [0]，应 [1] | 通过 |
| `arrow_stab_grants_upgraded_aim_after_killing_dampen_caster` | `cards_fool.rs` | 失败：瞄准 +6，应 +8 | 通过 |
| `hand_of_greed_gains_upgraded_gold_after_killing_dampen_caster` | `cards_colorless.rs` | 失败：+20 金，应 +25 | 通过 |
| `maul_increase_and_downgrade_follow_dampen_restore` | `cards_colorless.rs` | 失败：降级后 Damage 9，应 8 | 通过 |
| `flak_cannon_uses_upgraded_damage_after_charons_ashes_kills_dampen_caster` | `cards_defect.rs` | 失败：另一只剩 39，应 36 | 通过 |

「修前」的做法：暂存全部 `sts2-content/src` 改动，只保留新测试，然后恢复。

几点说明：
- 锤击测试同时覆盖 Increase 现读与降级还原。修前在降级那一步就断言失败。
- 高射炮测试经卡戎之灰间接致死，验证 1.1 的间接路径。
- 痛殴的降级还原没有单独测试：痛殴的随机选牌让断言依赖 RNG。

回归（实测，`-j 4`）：
- `cargo test --release -p sts2-content`：245 passed / 0 failed / 0 ignored。
- `cargo test --workspace --release`：508 passed / 0 failed / 1 ignored（第十轮基线 500 / 0 / 1，增加的 8 条即本轮新测试）。

## 7. 未验证的部分

- **没有真游戏对拍**：本轮只有读码与内核单元测试。其他角色没有 KNIGHTS_ELITE 之类的整局外壳复现材料，也没有跑离线外壳 / 宿主。
- 109 处修改里只有 8 张有单元测试，其余是同一模式的机械改动，靠编译与全量回归兜底（推断：同一写法，风险相同）。
- 1.1 的间接致死钩子清单靠读码整理。如果漏了某个钩子，对应的牌会被误归「前置命令打不死」（推断风险）。
- 第 4 节待办 3 的续行路径没有测试。
