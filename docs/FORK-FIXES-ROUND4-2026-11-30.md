# 分叉后第四轮修复：千场对拍确认的内核问题、未归因项定位、转译审计 4 条（2026-11-30）

分支 `fix/kernel-round4`，起点 `8456f17`，中途合并主线 `a0a138e`（带进 `docs/TRANSPILE-ALL-CARDS-2026-11-30.md`）。范围：`docs/KNOWN-ISSUES.md`「未修复」里千场对拍确认的 8 条（A）、对拍文档第 3、4 节的 5 个未归因现象（B）、读码推断的旧条目（C），以及协调者追加的转译审计 4 条（T）。

标注约定：「实测」是本轮运行的输出；「读码」是读两边源码确认的；「推断」是没有验证的判断。

## 结论

- **A 类 8 条全部修完**，每条一个提交、带修复前失败的测试。SandpitPower 的失效环节用复现包重放加临时打印定位到：**妖精瓶在 ShouldDie 里救活了玩家**，原版是强制击杀（实测）。
- **B 类 5 项**：4 项是内核错，已修（IronClub/Stratagem 的待选项丢失、Monologue 写错能力下标、Stretch 按出牌序号匹配失败、GamblersBrew 先打奇巧牌再抽）；**Unleash「不可打出」是对拍器选牌映射问题**，不是内核错（实测）。修好的 4 项各自的复现包重放后与真游戏 S_k+1 规范化比较都是 0 处差异。
- **T 类 4 条全部修完**（抽牌堆候选次序、SetToFreeThisTurn 条件、战斗结束时的生成牌、AnyAlly 可打出判断）。
- **C 类**：act2 / act3 招式收尾的旧条目读码核实**不存在**（act2 / act3 的通用收尾本来就不置可离开），未改代码；BeatDown 目标次序没做。
- **对拍（实测）**：5 批 500 场实质发散 **85 → 14**，有发散的场 51 → 9；剩下的 14 次全部属于既有的 H1 类（对拍器同 ID 多副本选牌映射），没有新类别；胜负不一致 0。
- **`cargo test --workspace --release`**：367 条全过（本轮新增 15 条，另改 2 条旧测试）。
- **C# 老师路线回放**：63/64 不变（宿主请求 61 不变）；2 场的选择下标因候选次序修复而改变，选中的牌相同，已重新写入 `corpus/restored/teacher-csharp.json`。

## 汇总

| # | 条目 | 提交 | 测试 | 对拍里的次数（修复前 → 后） |
|---|---|---|---|---|
| A1 | 能量费用全局修正对原费用 < 0 不修正 | `3a0fa99` | `relics_a_m::energy_cost_hook_skips_unplayable_cards` | K2 类 61 次；重跑 5 批后 0 |
| A2 | `apply_new_with_extension` 补守卫，射击打死目标不挂穿刺 | `d229981` | `cards_fool::shot_that_kills_target_leaves_no_impaled_power_on_corpse` | K1 类 50 次；重跑 5 批后 0 |
| A3 | Axebot 重生多掷 Niche | `7b5e009` | `monsters_act3::axebot_stock_respawn_…`（加断言） | K3 类 12 次；重跑 5 批后 0 |
| A4 | Thrash 读各角色攻击牌伤害 | `941d8fc` | `cards_ironclad::thrash_damage_variable_covers_all_characters` 与改过的旧用例 | K6 类 3 次；重跑 5 批后 0 |
| A5 | GigantificationPower 看牌的主人 | `50a4d64` | `cards_regent_necro::gigantification_applies_to_osty_card_attacks` | K4 1（在 4026-a，不在重跑批次） |
| A6 | SandpitPower 强制击杀 | `cdf354f` | `monsters_act2::sandpit_removal_force_kills_player_through_fairy_in_a_bottle` | K5 1（在 4026-b，复现包重放改为战败） |
| A7 | LoopPower 被动不走触发次数钩子 | `addf76d` | `relics_a_m::loop_power_passive_ignores_gold_plated_cables` | K7 1（在 syn-4026，不在重跑批次） |
| A8 | BladeSymphony 空实现 | `9fc5132` | `cards_silent::blade_symphony_gives_each_living_player_two_shivs` | K8 1（定向补漏，不在重跑批次） |
| B1 | AfterCardPlayed 钩子留下的待选项丢失（IronClub + Stratagem） | `ef2d548` | `relics_a_m::iron_club_draw_shuffle_pauses_for_stratagem_choice` | 1 → 0 |
| B2 | MonologuePower 用旧下标写计数 | `ba212f6` | `powers_a_m::monologue_counts_strength_even_when_strength_power_is_removed` | 1 → 0 |
| B3 | StretchPower 嵌套自动出牌后匹配失败 | `d9bb1bd` | `cards_fool::stretch_power_matches_outer_card_after_nested_autoplay_choice` | 1 → 0 |
| B4 | GamblersBrew / GamblingChip 先弃再抽、最后打奇巧牌 | `53ebbcd` | `cards_silent::gamblers_brew_draws_before_sly_autoplay` | 2 → 0 |
| B5 | Unleash 不可打出 | —（对拍器问题） | — | 跳过 1 次，仍在 |
| T1 | 抽牌堆候选次序 | `b5cd55a` | `cards_colorless::draw_pile_selection_orders_by_game_rarity_then_upgrade` | — |
| T2 | SetToFreeThisTurn 条件 / BulletTime 跳过 X 费 | `5c53d58` | `cards_silent::bullet_time_skips_x_cost_and_unplayable_energy_modifiers` | — |
| T3 | 战斗结束时的生成牌（AdaptiveStrike、Stoke） | `5b80488` | `cards_defect::adaptive_strike_records_generation_when_combat_is_ending` | — |
| T4 | AnyAlly 可打出判断不算 Osty | `57f219a` | `cards_regent_necro::any_ally_card_not_playable_with_only_osty` | — |

「重跑 5 批后 0」指重跑批次里这一类不再出现（修复后剩下的发散全是 H1）。另有清单提交 `38278ed`（`docs/KNOWN-ISSUES.md`）、老师路线重转 `9c455b5`。

## A 类逐条

### A1 能量费用全局修正（`3a0fa99`）
- **原版（读码）**：全局修正钩子在原费用为负时不调监听者，牌的费用计算在基础费用为负时也直接返回；不能打出的牌实际费用是 -1。
- **Rust 原来**：`modify_energy_cost_in_combat` 的两条路径都没有这道守卫，有监听者报告「已修改」时 -1 被截成 0。
- **改法**：两条路径开头加守卫。与已修的星费钩子同类。

### A2 带扩展数据施加能力（`d229981`）
- **原版（读码）**：给一个能力实例施加时，战斗正在结束、数量为 0、目标不能接受能力（已脱离战斗或不可被击中）就直接返回；已有可叠加的实例就改为加层。穿刺这一步没挂上时，箭仍记在那个没挂上的实例里，照常触发「箭射入」，目标已死就立即「拔箭」：触发拔箭钩子并取回箭。死者身上没有能力。
- **Rust 原来**：直接新建能力，死者身上留一层穿刺。
- **改法**：补上守卫与叠加分支；按原版只看「已脱离」，不看「已加入战斗」（SurprisePower 给刚创建、尚未加入的胖地精挂 HeistPower）。7 处调用者逐个对照原版：3 处穿刺（`arrow.rs` 两处、`fool.rs` 一处）在没挂上时新增 `arrow::dislodge_orphan_arrow`；Misery、HeistPower、ImitationLearning 也都走同一个原版入口，调用前已有等价判断，行为不变。EpicRetrieval 的拔箭回能要求「来源是它自己」，这条路径的来源是射击牌，不受「孤立实例的施加者为空」影响（读码）。

### A3 Axebot（`7b5e009`）
- **原版（读码）**：重生走「创建生物」，只在定唯一生命值时用 Niche 掷一次。
- **Rust 原来**：创建时掷过一次，招式初始化里又空掷一次。
- **改法**：删去空掷。

### A4 Thrash（`941d8fc`）
- **原版（读码）**：被消耗的攻击牌有计算伤害就取「目标为空」时的计算值，否则取伤害变量，再否则取 Osty 伤害变量的当前值，不分角色。
- **Rust 原来**：只有铁甲战士分区列了牌，其余一律 0。
- **改法**：新增生成表 `cards/thrash_vars.rs`（219 张，生成器 `tools/gen_thrash_vars.py` 从反编译源码读基础值与每级增量；与铁甲战士手写表逐项核对一致）；非铁甲战士分区手写 17 张计算伤害牌（依赖目标的倍数按原版取 0）；战斗中改写伤害的 6 张（Claw、KinglyPunch、TheScythe、Maul、SovereignBlade、TheBall）取比较值里的当前值。

### A5 GigantificationPower（`50a4d64`）
- **原版（读码）**：认领攻击、乘 3 都看来源牌的主人，不看攻击者；尚未认领时来源牌的强化攻击也乘 3。
- **Rust 原来**：看攻击者 / 伤害来源，且必须已认领；Osty 的牌不吃加成。
- **改法**：照原版。单人局所有牌的主人都是玩家。

### A6 SandpitPower（`cdf354f`）——失效环节（实测）
- 用复现包 `cov-sweep-4026-b f170-s032` 的 step-request 在 `sts2 step-host` 上重放（可复现：Rust 战斗继续、玩家 33 血）。临时打印（未提交）：减层 4→…→1→0 正常，AfterRemoved 被调用、Target 字段是玩家、`kill` 也被调用了；击杀前生命 57，击杀后 33 = 最大生命 110 × 30%。药水栏有妖精瓶，它在「是否死亡」里阻止并回血。钩子掩码、监听者资格、目标字段都没问题。
- **原版（读码）**：这里用的是**强制击杀**，不问「是否死亡」，死亡阻止一概不生效；玩家死亡时以同样方式击杀 Osty。原版里强制击杀只有这里和放弃跑局两处。
- **改法**：内核新增 `creature::kill_forced`，Sandpit 改用它。复现包重放后 outcome = 战斗结束、玩家 0 血，与真游戏战败一致（实测）。

### A7 LoopPower（`addf76d`）
- **原版（读码）**：额外触发首个充能球被动，不经触发次数钩子。
- **改法**：参数改 false。

### A8 BladeSymphony（`9fc5132`）
- **原版（读码）**：给每个活着的玩家（含自己）各 2 张 Shiv。内核只有单个玩家，照 BladeDance 的写法补上。

## B 类：定位结论

| 现象 | 结论 | 把握 |
|---|---|---|
| IronClub 计数到了但没抽牌（`cov-sweep-7002-b f152 s10`） | **内核错**：IronClub 抽牌 → 抽牌堆空洗牌 → StratagemPower 要选牌；出牌流程只在牌效果之后检查待选项，AfterCardPlayed 钩子留下的待选项被丢掉，选择与剩余抽牌都没了 | 实测（重放 + 修复后与真游戏 0 差异） |
| MonologuePower `_strengthApplied` 差 1（`f107`） | **内核错**：施加力量让力量从 -1 归零被移除，能力列表下标前移，随后用旧下标把计数写到别的能力上 | 实测 |
| ChoChorus 打出 WahKi 后 Stretch 没移除（`7002-a f58 s6`） | **内核错**：哇奇停在选牌上，选完回到合唱收尾时，engine 重建的出牌序号是最后开始那张牌（哇奇）的，Stretch 按序号匹配失败 | 实测（临时打印序号 6 / 7） |
| GamblersBrew 弃多张奇巧牌（`hr-4026-b f100 s0`、`f190 s2`） | **内核错，不是映射问题**：Rust 先弃牌并立即自动打出奇巧牌（Reflex 先抽走牌），再抽；原版先弃、再抽、最后才打奇巧牌。GamblingChip 同样的写法一并改 | 实测（两个包重放 0 差异） |
| Unleash 被 Rust 判为不可打出（`hr-4026-a f46 s20`） | **对拍器选牌映射问题（H1）**：第 18 步结束回合时 ForegoneConclusionPower 要从抽牌堆选 2 张进手；手里与抽牌堆有两张 Unleash，一张带 Hexed + Sown，一张带 Ringing。HotKernel 选的是 Hexed 那张，映射按（ID、升级、同键次序）选到了 Ringing 那张。随后手里两张 Unleash 的位置互换（同一包的 diff：`hand[0]` 苦痛 Ringing↔Hexed），第 20 步按位置映射到被 Ringing 锁住的那张，Rust 判不可打出 | 实测（`f46-s018` 包的 S_k / S_k+1 / R_k+1 与动作里的选择）；第 20 步本身没有包，是由第 18 步的状态推出的 |

修法与测试见汇总表。B1 的修法：出牌每次迭代的 AfterCardPlayed 跑完后若有待选项，在它下面垫一帧出牌续行，续行步用哨兵 `RESUME_AFTER_PLAYED_HOOKS`（254），选完跳过已做过的 AfterCardPlayed，直接接着变形 / 下一次出牌 / 收尾；四处调用 `finish_single_card_play_iteration` 的路径都补了检查。没有加新的续行帧变体，因为搜索的打包器逐变体编码（不在本轮范围）。已知近似：原版钩子里的选择当场等待，这里同一时机的其余 AfterCardPlayed 监听者先跑完。B3 只在 Stretch 里改按牌句柄匹配；根因（续行帧里没有出牌序号）要改帧的字段，同样牵涉打包器，记为未修复。

## T 类（转译审计 4 条）

- **T1 候选次序（`b5cd55a`）**：原版抽牌堆选牌按「稀有度（游戏枚举顺序）→ 牌的比较（ModelId、升级级数、附魔……）」稳定排序；内核用的是自己的稀有度判别值、不比升级级数。改为「稀有度游戏序 → ModelId → 升级级数 → 原位置」，五个文件的抽牌堆候选排序都改用新的 `card_draw_order_key`。附魔、苦痛、费用等后续键没实现。**转译对拍适配层（`harness/src/rt.rs` 的 `select_from_combat_pile`）本来就按游戏顺序排**，读码核对后无需同步。
- **T2 SetToFreeThisTurn（`5c53d58`）**：原版本回合免费 = 本地修正设 0（只在「费用非 0 或规范费用 ≥ 0」时加：X 费牌照加，规范费用 -1 的不能打出的牌不加）+ 星费本回合设 0（无条件）；BulletTime 跳过 X 费牌。8 份副本合并为 `cards::set_to_free_this_turn`。与 A1 不冲突：A1 是全局钩子，这里是牌的本地修正。
- **T3 生成牌（`5b80488`）**：原版先查战斗是否进行中，不在就什么也不做；在进行中但正在结束时仍记生成、发钩子，只是不放进牌堆。内核新增 `card_pile::add_existing_generated_card_to_combat`，AdaptiveStrike、Stoke 改用。内核在出牌中途就可能把 `is_in_progress` 置假，这对应原版「已结束」还是「正在结束」没核对，记为未修复。
- **T4 AnyAlly（`57f219a`）**：原版要求活着的玩家生物 ≥ 2，Osty 不算；照改。

## C 类

- **act2 / act3 招式收尾（读码，未改代码）**：act2 两处、act3 一处的通用招式收尾只置「已执行过首招」「不在执行中」，**不置可离开**；无条件置可离开的只有 act2 的 STUNNED 分支（眩晕招式本身不会在执行中被强制换状态）和几个招式自己的臂（Decimillipede 的 DEAD / REATTACH、EyeWithTeeth / Parafright 的 REVIVE、TestSubject 的 RESPAWN）。逐个看了这些招式的动作，没有强制换状态的调用。所以清单里「与 act1 同样的问题」不成立，已移到「已修复」并写明「核实不需要改」。没有构造实例。
- **BeatDown 目标次序**：没做（时间与优先级）。仍在未修复里。

## 对拍前后（实测，`--anchor fight --max-turns 30`，均经 `run.sh`）

修复前取主目录 `target/lockstep/cov-*/summary.txt`；修复后是本工作副本 `target/lockstep/r4-*`（清单 `target/coverage/batches-r4.txt`，`tools/lockstep-host/cov_batches.sh` 串行、墙钟上限 1200 秒）。

| 批次 | 场 | 实质发散 前 → 后 | 有发散的场 前 → 后 | 修复后剩下的 |
|---|---|---|---|---|
| hr-4026-a | 0–99 | 9 → **2** | 8 → 2 | DaggerThrow、LockedIn（H1） |
| hr-4026-b | 100–199 | 26 → **9** | 14 → 4 | Prepared ×6、SecretWeapon、Armaments、Acrobatics（H1：同 ID 不同费用的副本在手牌 / 弃牌堆间互换） |
| sweep-7002-a | 0–99 | 16 → **1** | 11 → 1 | Charge（H1） |
| sweep-7002-b | 100–199 | 23 → **0** | 11 → 0 | — |
| sweep-7001-a | 0–99 | 11 → **2** | 7 → 2 | Ashwater、SeekerStrike（H1） |
| **合计** | 500 | **85 → 14** | 51 → 9 | 全部 H1 |

- 修复后 14 次的实体全在对拍文档第 3 节 H1 的实体名单里；hr-4026-b 的 Prepared 类逐条看了实际费用明细，都是两张同名牌的费用在手牌与弃牌堆之间对调。**没有出现新的发散类别**，胜负不一致 0。
- 跳过的步：hr-4026-a 的 Unleash「不可打出」仍在（B5，映射问题）；其余跳过都是抓取器不支持的星费表示与「HotKernel 选牌已用完」，与修复前相同。
- 每批的存档目录（4921 项）、mods 目录（503 项）、CombatSolver/Sentry 目录（74 项）前后清单都无差异；每批前 `pgrep -x SlayTheSpire2` 没有游戏进程；宿主 RSS 峰值 212–243 MB。

## C# 老师路线回放（实测）

`python3 -I tools/csharp_teacher.py --work-dir target/r4/teacher convert -o target/r4/teacher-replay.json`：根状态 63/64、宿主请求 61（与之前相同；Q001-Q02 是 `DEPRECATED_RELIC` 导入不了，Q008-O034、Q010-O042 没有宿主请求）。与入库文件逐场比较，只有 Q001-Q07、Q013-O060 的动作序列变了，变的只是抽牌堆选牌的候选下标（T1 改了候选次序），选中的牌与结局不变；已把新文件写回 `corpus/restored/teacher-csharp.json`（`9c455b5`），否则旧下标在新内核上会选到别的牌。

## 测试与构建

- `cargo test --workspace --release -j 4`：**367 条全过**。本轮新增 15 条、改了 2 条旧用例（Thrash 消耗静默打击、Axebot 重生）。任务说明的 340 是合并主线前的数，367 − 15 = 352 与 340 的差来自合并进来的主线（推断，没有逐条核对）。
- `cargo build` 警告与之前相同（`ordering.rs` 两条、`colorless_special.rs` 一条）。
- 转译小样 harness：内核与 content 部分编译通过，但它的主程序依赖生成产物 `target/transpile-pilot/gen/all_gen.rs`，本工作副本没有跑生成流水线，**没有编完、也没有跑转译对拍**。T4 让 AnyAlly 牌在单人局判为不可打出，原先那批「打得出」的用例会变成两边都报错（推断）。

## 新记入「未修复」的条目

1. 出牌续行重建的出牌序号是最后开始的那张牌的（B3 的根因，要改续行帧字段，牵涉搜索打包器）。
2. 钩子在改动能力列表的命令之后继续用旧下标（B2 同类风险，其余能力未核对）。
3. AfterCardPlayed 钩子里的选择在其余监听者之后才问（B1 的近似）；别的不支持暂停的钩子时机是否同样丢待选项未核对。
4. 内核在出牌中途就把 `is_in_progress` 置假，与原版「正在结束」的对应未核对（T3 相关）。

## 最不确定的地方

- **B1 的引擎改动**：涉及四条续行路径，测试只覆盖了「出牌 → AfterCardPlayed → 洗牌选择 → 续抽」这一种；嵌套在别的续行里（例如自动出牌的牌触发 IronClub）走的是同样的哨兵，但没有单独构造实例。
- **A4 生成表**依赖正则从反编译源码取数，铁甲战士 40 多项与手写表一致，其余角色的 170 多项只抽查了 FallingStar、DaggerThrow、Rattle；计算伤害的 17 张是照 Rust 已有的出牌公式改写成「目标为空」版本的，逐张对过原版倍数函数，但只给 PreciseCut、Rend 写了测试。
- **T3 的「不在进行中」口径**：见新条目 4。
- **C 类 act2 / act3** 只读码，没构造实例。

## 结果目录

- 对拍：`target/lockstep/r4-{hr-4026-a,hr-4026-b,sweep-7002-a,sweep-7002-b,sweep-7001-a}/`，批次日志 `target/coverage/batches-r4.log`。
- 老师路线回放：`target/r4/teacher-replay.json`、`target/r4/teacher/`。
