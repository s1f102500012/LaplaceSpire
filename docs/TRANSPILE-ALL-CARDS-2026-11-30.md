# 转译审计扩到全部卡牌（2026-11-30）

问题：把[规则转译小样](TRANSPILE-PILOT-2026-11-30.md)当审计工具用——对每张能从《杀戮尖塔 2》v0.114.0 反编译源码机器翻译的牌，比较「机器生成的实现」与「内核里手写的实现」的行为，系统找出手写移植错误。只找、归因、记录，不改内核包。工具在 [`tools/transpile-pilot/`](../tools/transpile-pilot/README.md)。

本文只写实测；推断处标「推断」。对拍的参照物是手写内核，不是真游戏（见「局限」）。

## 做法（相对小样的改动）

- **生成器**（`py/gen.py`）：`--pool all` 一次生成全部牌池；新增 OnTurnEndInHand 钩子与药水 OnUse 的生成；生成器自身的异常、未知命名参数一律记为「未生成」而不是猜。
- **提升器**（`py/lift.py`）：额外提升 OnTurnEndInHand 和药水 OnUse；修了一个会静默生成空实现的提升错（见「生成错」）。
- **适配层**（`harness/src/rt.rs`）：从约 500 行扩到约 830 行。新函数逐个读反编译源码里该游戏接口的定义写成，依据登记在 `api_map.tsv` 第 5 列。两处小样留下的「照着手写实现抄」的适配（`SetToFreeThisTurn`、抽牌堆选牌）按游戏源码重写了。
- **随机局面**（`harness/src/scenario.rs`）：按被测牌所属角色建局（无色、衍生、事件、状态等牌按种子轮换六个角色），牌组从该角色牌池抽、六分之一混入无色牌；加了充能球（含玻璃球）、星、Osty、箭位、真实射出的箭（敌人带 ImpaledPower）、伸展、敌人的中毒与灾厄。
- **「效果真的发生了」**：每个用例多跑一份「被测牌的出牌什么也不做」的基线。手写实现的结果（任一比较时刻）与基线不同、且打出没报错，才算这个用例**有效**。没有有效用例的牌不算「一致」。
- **变异测试**：除了小样的「变量 +1」，加了「删一条效果语句」；检出只看导出状态（Feed 等牌的内部记账本来就不同，算进来会虚报）。
- **调试**：`--show 牌 种子 升级` 打印局面的牌堆、充能球、星、Osty。

## 结果：OnPlay 漏斗（实测）

口径：每张牌 × 升级与否 × 20 个随机局面 × 3 种选牌方案 = 120 个用例；每个用例比较打出后、结束回合后、（牌回到手里时）再打一次后的导出状态。共 63480 个用例、132914 次状态比较，其中 58845 个用例有效。「被有效测到」= 至少 6 个有效用例，且不是 AnyAlly 牌（见下）。

| 牌池 | 总数 | 有 OnPlay | 结构可提取 | 接口全部认识 | 成功生成 | 被有效测到 | 完全一致 | 生成里不一致 |
|---|---|---|---|---|---|---|---|---|
| 铁甲战士 Ironclad | 90 | 90 | 89 | 79 | 86 | 84 | 84 | 0 |
| 静默猎手 Silent | 91 | 91 | 86 | 75 | 71 | 69 | 68 | 1 |
| 故障机器人 Defect | 91 | 91 | 82 | 68 | 66 | 65 | 64 | 1 |
| 储君 Regent | 91 | 91 | 87 | 78 | 73 | 70 | 70 | 0 |
| 亡灵契约师 Necrobinder | 91 | 91 | 84 | 74 | 71 | 70 | 69 | 1 |
| 愚者 Fool | 91 | 91 | 83 | 76 | 68 | 67 | 67 | 0 |
| 无色 Colorless | 66 | 66 | 63 | 48 | 46 | 41 | 41 | 0 |
| 衍生 Token | 39 | 34 | 31 | 27 | 23 | 23 | 23 | 0 |
| 事件 Event | 32 | 32 | 29 | 24 | 23 | 23 | 22 | 1 |
| 状态 Status | 13 | 3 | 3 | 2 | 2 | 1 | 1 | 0 |
| 诅咒 / 任务 / 弃用 | 18 / 4 / 1 | 0 / 0 / 1 | 0 / 0 / 1 | 0 | 0 | 0 | 0 | 0 |
| **合计** | **718** | **681** | **638** | **551** | **529** | **513** | **509** | **4** |

（牌池中文名按通行译名写，未逐一核对官方本地化。「接口全部认识」按 `api_map.tsv` 的状态算，与小样同口径；「成功生成」可以比它大，因为有些标「无对应」的键这轮在适配层里补了。）

- 有 OnPlay 的 681 张里生成 529 张（77.7%），其中 513 张被有效测到（占生成的 97.0%），509 张完全一致。
- **生成了但没被有效测到的 16 张**：15 张 AnyAlly 牌（BelieveInYou、Blaze、Concoct、Constellation、Coordinate、DemonicShield、Enrapture、Fade、Ignition、Intercept、Largesse、Lift、Mimic、Soulbound、Tutor——都是多人专用牌）——游戏要求存活的玩家生物 ≥ 2 才能打出，单人战斗打不出；用例里它们之所以「打得出」，是内核引擎把 Osty 也算作队友（见「待并入已知问题」第 4 条），那些用例不是合法局面，不计。另 1 张：Debris（OnPlay 本来就是空的）。
- **部分用例两边同样报错**（2592 个，不计入有效）：AnyAlly 牌；星费牌在星不够时打不出（Regent 的 SevenStars、Tutor 等）；Clash 要求手里全是攻击牌；HiddenDaggers、Prepared 在「预填队列」模式下只给 1 个下标而要选 2 张（测试程序的限制）。

### 牌以外（实测）

| 对象 | 总数 | 结构可提取 | 成功生成 | 被有效测到 | 完全一致 |
|---|---|---|---|---|---|
| 牌的 OnTurnEndInHand | 11 | 10 | 9 | 9（每张 40/40 个用例有效） | 9 |
| 药水 OnUse | 67 | 64 | 44 | 44（2572/2640 个用例有效） | 44 |

- OnTurnEndInHand：被测牌留在手里直接结束回合，比较结束回合后的状态。未生成 2 张：Debt（提升时发现「表现值传给逻辑调用」，判失败）、Regret（读写本类字段 `CardsInHand`）。手动把 Burn 的伤害来源从「主人」改成 null 做灵敏度检查，40/40 个用例都被发现（差在 `damageHistory[].dealerCreatureHandle`），说明这组对拍能看到已知问题里「自伤来源」那一类错误；这 9 张现在都与原版一致。
- 药水：随机局面里放进第 0 格、按目标类型选目标后使用，比较使用后和结束回合后的状态；每种 60 个用例。未生成的 24 种主要是选牌界面（`FromChooseACardScreen`，5 种）、药水里选牌（3 种）、战斗状态与药水栏查询。药水没做变异测试。
- 牌的其它钩子（被抽到、被消耗、进入战斗等）、能力、遗物这次没做。

## 未生成的原因（OnPlay，实测）

有 OnPlay 的 681 张里 152 张未生成：

| 原因 | 张数 | 例子 |
|---|---|---|
| 提升（IR）不完整 | 43 | 多语句 lambda 10、本类辅助成员 9、表现调用嵌入逻辑 5、对象构造 3、LINQ 查询语法 3、下标访问 3、升级语句形式 2、攻击命令用作表达式 2、其余 6（局部函数、switch、try 等各 1） |
| 生成器未覆盖的表达式形态 | 36 | `??`（Mirage、Rend、SoulStorm）、`Take`/`MinBy`/`Contains`、`istype`、读写本类字段（Discovery、Splash）、`OrbQueue.Orbs` 遍历 |
| 生成器 / 适配层未覆盖的游戏接口 | 26 | `CardCmd.AutoPlay`、`DiscardAndDraw`、`Enchant`、`ApplyKeyword`、`DoomPower.DoomKill`、`Power.Set*`、`Claw/Maul.BuffFrom*Play`、`CreatureCmd.LoseMaxHp`/`Stun` |
| 战斗历史查询 | 14 | `CardPlaysFinished`（Finisher、GoldAxe、LunarBlast、Fetch）、`CardGeneratedEntry`、`CardDrawnEntry`、`DamageReceivedEntry` 的其它形态——内核只有专用计数，按模式适配要先核对每个计数的语义 |
| 多人逻辑 | 9 | 对队友列表再筛选（Outrage、HuddleUp、Rally 等 7 张）、`Combat.Players`（OneForAll）、`Combat.PlayerCreatures`（LegionOfBone） |
| 攻击附加 | 7 | `BeforeDamage`/`CreateContextAsync` 逐击构造（Omnislice、Timber、EchoingSlash）、`unpowered`、计算伤害打多个目标 |
| 随机 | 6 | `TakeRandom`、`StableShuffle`（要逐个核对用哪条随机流、怎样洗） |
| 射箭：局部函数回调 / 拔箭 | 5 | `ShootArrowAtTarget(.., ActionToPerform)`（HobblingShot、TrickShot）、`DislodgeArrow`（Recall、Uproot、Wrest）；BlossomShot 算在提升不完整里 |
| 其它 | 6 | 选卡界面 `FromChooseACardScreen`（Abundance、Quasar）、未处理的命名参数（KnifeTrap 的 `skipXCapture`、VoidForm 的 `canBackOut`，拒绝以免静默丢语义）、充能球实例参数（Chaos、TheMagician） |

推断：剩下的大多是长尾，每类 1–10 张；战斗历史查询与随机两类需要先逐条核对内核计数 / 随机流的语义，不宜按模式硬套。

## 不一致的逐条归因（实测）

扩大过程中出现过 22 张牌和 1 种药水的不一致，最后剩 4 张牌。逐张读了反编译源码、手写实现和适配层：

| 牌 | 现象 | 归因 | 处理 |
|---|---|---|---|
| BundleOfJoy、Largesse、ManifestAuthority、TheHierophant | 生成的牌不同 | **生成错**：`CardFactory` 的牌池参数只认角色牌池，`ModelDb.CardPool<ColorlessCardPool>()` 被当成角色牌池 | 修生成器 |
| MightyShield、MightyWeapon | 抽牌堆顺序不同 | **生成错**：`AddGeneratedCardToCombat` 的位置参数（`Random`）被忽略 | 修生成器 |
| LockedIn、SecretTechnique、SecretWeapon | 选中的牌不同 | **生成错**：`FromCombatPile` 的 `filter` 被忽略 | 修生成器 |
| MultiCast、Quadcast | 激发结果不同 | **生成错**：`EvokeNext` 的 `dequeue` 是按位置传的，只认了命名参数；固定次数循环没绑定循环变量 | 修生成器；顺带加了「出现未知命名参数就拒绝」 |
| CrystallineEuphoria（药水） | 生成牌的费用修正不同 | **生成错**：`AddGeneratedCardsToCombat` 的生成者只认 `player`，药水的 `base.Owner` 被当成 null | 修生成器 |
| KinglyPunch | 再打一次的伤害不同 | **内核建模差异**：游戏改的是牌自己的 `DynamicVars.Damage.BaseValue`，内核存在私有字段 `KinglyPunch._damage` | 生成器加「牌自身可变变量 → 内核私有字段键名」表（9 张，键名是内核约定） |
| Bolas、ThrummingHatchet、Bounce | `privateFields` 不同，下回合回手不同 | **内核建模差异**：游戏在 `BeforeHandDraw` 里查 `CardPlaysFinished` 历史，内核改成出牌时把回合号记进私有字段 | 适配层 `rt::kernel_after_play` 按内核约定补记账 |
| Feed、ForbiddenGrimoire、Royalties | 导出一致，内部 `semantic_history` 不同 | **内核建模差异**：手写实现调 `record_growth` 给搜索记账，游戏没有 | 无害，不处理 |
| Wish（8/120）、Cleanse（2/120） | 抽牌堆选牌选中的牌不同 | 起初是**适配层错**（候选没排序）；按游戏源码排序后剩下的差异是**手写内核错**（待并入第 1 条） | 已修适配层 |
| BulletTime（54/120） | X 费牌、不能打出的牌上的临时费用字段不同 | 起初适配层照抄了手写辅助（两边同错，对拍看不出）；按游戏源码重写后显出**手写内核错**（第 2 条） | 已修适配层 |
| BelieveInYou、Ignition | 打 Osty 时手写版报错 / 无效果 | **手写内核错（引擎）**：AnyAlly 牌在单人战斗里本不该打得出（第 4 条） | 测试程序改为不计这类用例 |
| AdaptiveStrike（24/120） | 打死最后一个敌人时「本场生成过的牌数」不同 | **手写内核错**（第 3 条） | 记录 |

其余未出现不一致的牌，生成实现与手写实现在全部有效用例上导出状态逐项相等。**无法判断**：0 条。

对照动机里的卫队 Guards（手写实现曾是空的）：它现在能生成，120 个用例全部有效且一致——「有效」的定义就是手写结果与空实现不同，所以当初那个空实现在这 120 个用例里都会被判不一致。这对每张被有效测到的牌都成立：手写实现若退化成空实现，对拍必然发现。

### 生成器与提升器的其它修正（实测）

- **提升错**：`Mathf.Min` 在提升器的「表现类」名单里（因为 Whirlwind 在特效里用它），Debt 的 `int num = Mathf.Min(..); await PlayerCmd.LoseGold(num, ..)` 整句被丢掉，提升结果是空方法、零问题——会静默生成一个空实现。改为「顶层是逻辑调用、只是参数里有表现值」时判失败。复查后 OnPlay 里没有别的牌受影响（结构可提取数不变）。
- 小样里「本类字段赋值一律视为只供 AfterDowngraded 用、直接跳过」的假设只对铁甲战士成立；改成逐张核对过的白名单（Rampage、TheBall、Thrash），其余拒绝。

## 待并入已知问题

以下 4 条按 `docs/KNOWN-ISSUES.md` 的格式写，**没有改那个文件**。每条都由对拍的具体用例发现，并逐条读了两边源码。

### 抽牌堆选牌的候选次序 select_from_draw_pile / card_draw_sort_key（卡牌）

- **Rust 位置**：`sts2-content/src/lib.rs` 约 134 行（`card_draw_sort_keys = (meta.rarity as u32) << 16 | model_entry_sort_rank`）；使用者 `sts2-content/src/cards/colorless_special.rs` 的 `select_from_draw_pile` / `sort_draw_candidates`，以及 `necrobinder.rs`、`regent.rs`、`potions/mod.rs` 里的同类调用
- **Rust 值**：候选按内核 `CardRarity` 的判别值排（None, Basic, Common, Uncommon, Rare, **Curse, Status, Event, Ancient, Token**, Quest），再按条目名、再按牌堆位置；不比较升级级数
- **原版值**：`CardSelectCmd.FromCombatPile` 在抽牌堆上 `orderby x.Rarity, x`：游戏 `CardRarity` 的声明顺序是 None, Basic, Common, Uncommon, Rare, **Ancient, Event, Token, Status, Curse**, Quest；`CardModel.CompareTo` 依次比 ModelId、升级级数、附魔、苦痛、费用、重放次数、变量值（OrderBy 稳定）
- **影响判断**：大概率无影响。候选集合相同，只是下标 → 牌的对应不同；上游接口（`sts2-ffi/src/host_wire.rs`）按「牌 ID + 升级级数 + 出现序号」回传选择，不按下标。会影响按下标回放 / 对拍的场合，以及「同名牌不同升级级数」时的出现序号（后者是读码推断，对拍里没单独复现）
- **复现**：Wish（无色），铁甲战士局面，种子 6、未升级（`--show Wish 6 0`）：抽牌堆 [黑暗之拥+1（Rare）、Break（Ancient）、Slimed（Status）]，选下标 1。原版候选次序 [黑暗之拥, Break, Slimed] → 拿到 Break；手写内核 [黑暗之拥, Slimed, Break] → 拿到 Slimed。Cleanse 同理（种子 1：Protector（Ancient）与 Wound（Status））
- **来源**：转译审计扩大，2026-11-30；见本文

### 子弹时间 BulletTime 与各文件的 set_to_free_this_turn 条件（卡牌）

- **Rust 位置**：`sts2-content/src/cards/silent.rs` 219–248 行（辅助）与约 425 行（`CardId::BulletTime` 臂）；同样条件的副本在 `ironclad.rs:394`、`defect.rs:218`、`fool.rs:257`、`colorless_special.rs:3598`、`relics/batch_a_m.rs:605`、`potions/mod.rs:385`
- **Rust 值**：BulletTime 对手里每张牌都调辅助；辅助只在「不是 X 费」时写能量覆盖字段并加 `SetThisTurnOrUntilPlayed(0)`，星费覆盖则除 X 星费外一律写 0
- **原版值**：`BulletTime.OnPlay` 跳过 `EnergyCost.CostsX` 的牌；`CardModel.SetToFreeThisTurn` = `EnergyCost.SetThisTurnOrUntilPlayed(0)` + `SetStarCostThisTurn(0)`，前者只在 `cost != 0 || Canonical >= 0` 时加修正（`Canonical = CostsX ? 0 : 规范费用`）——X 费牌照加，**规范费用为 −1 的不能打出的牌不加**；后者无条件
- **影响判断**：大概率无影响。BulletTime 下差异落在 ① X 费牌多了 0 星费覆盖（本版本没有带星费的 X 费牌，已核对）；② 不能打出的牌（如 Injury）多了 0 能量覆盖与修正（能否打出由 Unplayable 关键词决定，读码确认）。其它副本在「X 费牌」上与原版相反（原版加修正、内核不加），会不会影响 X 值结算没核对——不确定
- **复现**：BulletTime，静默猎手局面，种子 0、未升级：手里有 Injury。原版 Injury 不加修正；手写内核 `temporaryCostOverrideThisTurnOrUntilPlayed = 0`、`localEnergyModifiers` 多 1 条。种子 1：手里 Skewer（X 费），手写内核 `temporaryStarCostOverrideThisTurn = 0`，原版不动
- **来源**：转译审计扩大，2026-11-30；小样的适配层原先照抄了这个辅助，两边同错，按游戏源码重写适配层后才显出

### 适应打击 AdaptiveStrike 在战斗结束中跳过「生成」记账（卡牌）

- **Rust 位置**：`sts2-content/src/cards/defect.rs` 约 347–366 行（`CardId::AdaptiveStrike` 臂）
- **Rust 值**：复制牌之后先查 `is_over_or_ending_checked`，正在结束就整段跳过（不进牌堆、不记生成、不发 AfterCardGenerated 钩子）
- **原版值**：`CardPileCmd.AddGeneratedCardsToCombat` 只查 `IsInProgress`；战斗正在结束时仍 `History.CardGenerated` 记一笔并发 `AfterCardGeneratedForCombat`，只是 `CardPileCmd.Add` 因 `IsEnding` 不放进牌堆（内核命令层 `card_pile::enter_combat` 已按这个语义实现，生成代码走它）
- **影响判断**：大概率无影响：差在 `cardsGeneratedThisCombat` 计数与生成钩子，战斗已在结束
- **复现**：AdaptiveStrike 的攻击打死最后一个敌人（故障机器人局面，种子 6、未升级，第二次打出时）：手写 `cardsGeneratedThisCombat` 1，生成实现（与原版同语义）2
- **来源**：转译审计扩大，2026-11-30

### AnyAlly 牌的可打出判断把召唤物算作队友 engine.rs（机制）

- **Rust 位置**：`sts2-kernel/src/engine.rs` 约 657–665 行（`TargetType::AnyAlly` 的 `has_ally`）
- **Rust 值**：除玩家外只要有一个活着的友方生物（包括 Osty）就算可打出；之后手写实现对 Osty 目标的处理不一（Ignition 报错「target must be a player」，BelieveInYou 什么也不做）
- **原版值**：`CardModel.CanPlay` 要求 `PlayerCreatures`（`IsPlayer` 的生物）里活着的 ≥ 2，否则 `NoLivingAllies`；Osty 不是玩家生物
- **影响判断**：大概率无影响：16 张 AnyAlly 牌全是多人专用（`IS_MULTIPLAYER_ONLY`），单人战斗的牌组与战斗中生成都过滤掉了它们；只有导入不合法的单人快照或将来做多人时才会碰到
- **复现**：BelieveInYou，局面里有活着的 Osty，目标 Osty：内核判可打出，手写实现打出后不加能量；原版不可打出
- **来源**：转译审计扩大，2026-11-30

## 新增的适配函数（依据的游戏接口）

全部在 `harness/src/rt.rs`，`api_map.tsv` 第 5 列写了依据。按游戏接口的定义写，调用内核命令层，不调用 `sts2-content` 的卡牌代码；内核约定（私有字段键名、附加记账）单独标出。

| 适配函数 | 游戏接口 | 要点 |
|---|---|---|
| `channel` / `add_orb_slots` / `remove_orb_slots` / `evoke_next` / `evoke_last` | `OrbCmd.*` | 内核命令层与游戏同构，薄包装 |
| `osty_missing` / `osty` / `summon_osty` | `Osty.CheckMissingWithAnim`、`Player.Osty`、`OstyCmd.Summon` | `IsOstyMissing = !IsOstyAlive` |
| `gain_stars` / `forge` | `PlayerCmd.GainStars`、`ForgeCmd.Forge` | |
| `shiv_create_in_hand` / `create_cards` | `Shiv.CreateInHand`、`Soul.Create` | 先全部建好再逐张加入（与游戏一致） |
| `kill` / `discard` / `transform_to` | `CreatureCmd.Kill`、`CardCmd.Discard`、`CardCmd.TransformTo`/`Transform` | Transform 只认「建牌 + 可选升级 + 变形」模式 |
| `select_from_hand`（加过滤器） / `select_from_combat_pile` | `CardSelectCmd.FromHand`/`FromHandForDiscard`/`FromCombatPile` | 抽牌堆候选按游戏的稀有度顺序与 `CompareTo` 前三键排序 |
| `add_generated`（加位置） / `pile_add_many` | `AddGeneratedCardsToCombat`、`CardPileCmd.Add(IEnumerable)` | |
| `damage_ex` | `CreatureCmd.Damage` 各重载 | dealer / cardSource / cardPlay 按 IR 实参传 |
| `apply_power`（施加者、来源可为 null） / `power_set_skip_next_duration_tick` | `PowerCmd.Apply`、`PowerModel.SkipNextDurationTick` | |
| `set_to_free_this_turn`（重写） / `energy_set` / `energy_add_this_combat` | `SetToFreeThisTurn`、`EnergyCost.SetThisCombat`/`SetThisTurnOrUntilPlayed`/`AddThisCombat` | `cost != 0 \|\| Canonical >= 0`；`reduceOnly` 只进修正列表（内核约定） |
| `impaled_by`、`shoot_arrow_at_target` | `ArrowCmd.CreatureIsImpaledBy*`、`ShootArrowAtTarget(.., attackCommand, ..)` | |
| `card_has_keyword` / `card_id_is` / `draw` / `gain_block_ex` | `Keywords.Contains`、`OfType<牌类>`、`CardPileCmd.Draw`、`GainBlock(cardPlay: null)` | |
| `potion_target` / `player_of` | 药水 `target` 参数、`Creature.Player` | 单人里只有玩家生物有 Player |
| `kernel_after_play` | （内核约定，游戏没有） | Bolas、ThrummingHatchet、Bounce 的回合号记账 |

## 灵敏度检查（实测）

对全部 529 张生成牌做变异（不是抽样）：

- **变量 +1**：645 处，检出 636。漏检 9 处：旋律计数类的 `CalculationExtra`（HarmonicShield、MelodicShot、RhythmStrike、SteadyCadence——局面里本回合没打过旋律牌，乘数为 0）；抽牌数受「手牌上限 / 牌堆张数」封顶（Prophesize、Dredge、NeowsFury、Purity）；Judgement 的斩杀阈值 +1 只在生命恰好落在边界时显现。
- **删一条效果**：809 处，检出 802。漏检 7 处：TrueGrit #4、TheHermit #3 是续接函数里不可达或只在预填队列路径执行的副本（选牌之后的语句在 `on_play` 与续接里各生成一份、序号不同；HiddenDaggers #0/#1 同理，预填队列模式下选 2 张会报错）；Dredge #1（弃牌堆常为空）；Expose #1、SteadyCadence #1（前置条件少见）。
- 每张牌至少一处变异能被检出；漏检的原因都是「该效果在测试局面里没发生」或测试程序的选牌模式限制，不是对拍看不到状态差异。

## 局限

- **参照物是手写内核，不是真游戏。** 「一致」只说明生成实现与手写实现行为相同；两边共同的错看不出。适配层本身的正确性只靠「逐个读游戏接口定义来写」保证，没有与游戏对拍。这轮发现的 2 条手写错误里，有 1 条（BulletTime）在小样里正是被「照抄手写辅助的适配层」掩盖的——同类风险在别的适配函数里仍可能存在（推断）。
- **适配层调内核命令层**：命令层自己的错（例如已知问题里的伤害记录顺序）会被两边共同继承，转译审计管不到。例：`rt::add_generated` 调内核的 `after_card_generated` 与 `after_card_generated_for_combat` 两个钩子，游戏只有后者加 `History.CardGenerated`——这一对应是否等价没逐条核对（小样沿用）。
- **内核私有约定要人工维护**：牌自身可变变量的键名表（9 张）、出牌后记账表（3 张）、`reduceOnly` 只进修正列表等，都抄自内核的数据表示。
- **没测到的机制**：多人与 AnyAlly 牌；本回合已打过的牌（旋律、`CardPlaysFinished` 类条件，局面里都是回合初）；附魔、苦痛、恐惧 / Blitz 模式；敌人特殊能力只有易伤、虚弱、力量、人工制品、中毒、灾厄、被钉住；遗物仍是 26 种；手牌满 10 张时的溢出只靠随机碰到。
- **选牌方案**：每个用例只选一个下标（不足最少张数时补成前几个）；多选牌的组合没覆盖。
- **药水没做变异测试**；OnTurnEndInHand 只做了一处手动变异。
- **最不确定的判断**：第 2 条在「X 费牌」上的影响——原版给 X 费牌加 0 费修正、内核各副本不加，这个修正会不会改变 X 值结算，没有读完 `CardEnergyCost` 的 X 费结算路径。

## 复现

命令见 [`tools/transpile-pilot/README.md`](../tools/transpile-pilot/README.md) 第 6–7b 节。本文数字来自：`--seeds 20`（OnPlay、钩子、变异）、`--seeds 30`（药水）；漏斗表由 `py/funnel.py --min-eff 6 --md` 生成。全量 IR、生成代码、对拍结果都在 `target/transpile-pilot/`，不入库。
