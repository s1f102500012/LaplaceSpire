# 关键分歧步审计（2026-11-30）

问题：束搜索没找到已知更好路线的战斗里，它是在哪一步走偏的、走偏的是哪类决策。被审对象是上游模组在游戏里给 Rust 用的**生产配置**；对照组是默认策略单束宽 60。内核未改动。

## 结论先行

- **生产配置在 64 根上只有 14 根没达到临时参照，遗憾合计 110**（另 1 根 `q009-o040` 内核报错，不参与）。其中**药水时机占 7 根、遗憾 74（67%）**，而且几乎都是「搜索多喝了药、参照没喝」（6 根，遗憾 66）。最大的一根 `q009-o037`（遗憾 36）是一场普通战第 1 回合，搜索在参照结束回合的位置连喝 5 瓶药（终局多 9 点生命、多用 5 瓶）。实测：分歧步处两条路线的局面完全一致，差别只在药。推断：搜索自己的药水代价模型（按药水种类的生命代价、药水栏满时的补给抵扣、炼制补回）与评测口径「每瓶折 9 点」不一致，这部分遗憾主要是**目标不一致**，不是剪枝丢解。
- **曲线强烈不单调**：生产配置 14 根里 10 根「明显不单调」（后面的点比前面某点低 5 以上），7 根是「追上又掉」。也就是：在参照路线上多走几步、把局面交给同一个搜索续解，结果可以比少走几步时**更差**。单束宽 60 的 44 根里 21 根明显不单调。实测上这是搜索本身对起点敏感的直接证据。
- **「固定前缀后重解」本身就是有效的精修**：沿参照路线审计时，生产配置组 14 根里 9 根的曲线最高点高于临时参照（合计高出 74）。再用生产配置沿**它自己的路线**在每个回合边界重解、取最好（第 6 节，实测）：63 根折算合计 2246 → **2436（+190）**，遗憾 110 → **48**（只剩 3 根），28 根超过临时参照；代价是总节点约 3.3 倍。临时参照（11 个配置的最好）离真最优还有明显距离。
- **分歧大多发生在前 3 回合**：生产配置 k* 落在第 1 回合 8 根、第 2–3 回合 3 根、中段 3 根、末段 0；单束宽 60 为 15 / 18 / 11 / 0。
- **「短期更亏、长期更赚」的分歧是少数**：生产配置 3/14 根（遗憾 27/110），单束宽 60 13/44 根（遗憾 282/834）。多数分歧回合里参照在敌人回合后的（折算）生命不低于搜索、或同样多的生命下敌人剩得更少。推断：主要病因不是评分「太短视、不肯先亏后赚」，而是药水目标不一致与束内排序/剪枝的不稳定。
- **单束宽 60 的病因更分散**：结束回合时机（搜索手里还有能量和牌就结束回合）6 根、遗憾 224；攻防取舍 11 根、171；药水 9 根、164；先铺能力 6 根、129。生产配置（自适应分级、束宽 96）基本消除了前两类。

## 1. 临时参照与各配置成绩

语料已扩充（附魔、遗物中途状态），入库的 `corpus/community/reference.json` 过时，这里另建**临时参照** `target/audit/reference-provisional.json`（不入库；入库参照待内核修复合入后统一重建）。做法：

1. `tools/policy-lab/policies/prod.json` 复现 `docs/VERSUS-2026-11-30.md` 第 3 节的生产配置：`useBeamWidthPortfolio` 开、束宽 96、节点上限 15 万、`maxCardBranchesPerNode` 64、`allowRandomCards` 开、`maxTurns` 28；首领房用 `prod-boss.json`（只差 `maxTurns` 40，按场景的 `roomType` 分）。时间预算 0（不限时），并行度 1（不影响结果）。
2. `python3 -I tools/divergence_audit.py bench` 批跑 11 个配置，全部不限时。
3. 空骨架（`refbase`）上用 `tools/reference.py merge` 依次并入（生产配置在前，同分保留先并入者），每根取折算终局生命最好的，并入时逐条进程内回放核验。

临时参照：64 根全胜，折算终局生命合计 **2364**。来源：生产配置 49 根（含与他人同分）、自适应 60 与 90 各 4、单束宽 30 与 60 各 2、单束宽 120 / 240 / 480 各 1。

| 配置 | 胜 | 负 | 出错 | 折算合计 | 遗憾合计 | 有遗憾根 | 节点合计 |
|---|---|---|---|---|---|---|---|
| 生产（自适应、W96、15 万、首领 40 回合） | 63 | 0 | 1 | 2246 | **110** | **14** | 4 406 972 |
| 默认单束宽 30（节点 200 万） | 52 | 12 | 0 | 1375 | 989 | 51 | 155 355 |
| 默认单束宽 60 | 53 | 11 | 0 | 1530 | 834 | 44 | 322 862 |
| 默认单束宽 120 | 59 | 5 | 0 | 1736 | 628 | 41 | 670 152 |
| 默认单束宽 240 | 60 | 4 | 0 | 1877 | 487 | 38 | 1 420 749 |
| 默认单束宽 480 | 58 | 6 | 0 | 1784 | 580 | 38 | 2 774 814 |
| 自适应 W60（200 万） | 62 | 2 | 0 | 2156 | 208 | 26 | 1 700 444 |
| 自适应 W90 | 62 | 1 | 1 | 2190 | 125 | 21 | 2 571 296 |
| 自适应 W120 | 63 | 1 | 0 | 2171 | 193 | 22 | 3 381 638 |
| 成员组合 [30,120,480] | 61 | 3 | 0 | 1946 | 418 | 32 | 3 262 684 |
| 成员组合 [10,30,120] | 61 | 3 | 0 | 1821 | 543 | 38 | 917 800 |

- 折算合计、遗憾合计、节点合计只算没出错的根；出错的根不计遗憾。
- 出错：生产配置 `q009-o040-silent-the-kin-boss` 报 `unsupported PotionAutoplayChoice: CARD.SURVIVOR`；自适应 W90 `q011-o046-regent-test-subject-boss` 报 `unsupported CardAutoplayChoice: CARD.GLIMMER`（生产配置在这根上能解，胜、折算 49）。两根都不参与审计。
- 单束宽 480 比 240 差（580 vs 487），「束宽越大越差」在新语料上仍在。
- 生产配置的遗憾分布：1, 2, 3, 3, 3, 4, 5, 6, 6, 6, 8, 13, 14, 36。单束宽 60：44 根，中位数 10，最大 103。

## 2. 审计方法与指标

新子命令 `sts2 audit-divergence`（`sts2-cli/src/audit.rs`），批量由 `tools/divergence_audit.py audit` 并发调用。

- 记参照路线为动作序列 A（长度 n，取自临时参照），被审策略为 C。对前缀长度 k，在进程内从根状态逐个执行 A 的前 k 个动作得到 S_k（每个动作内嵌的 `choices` 依次喂给待决选择，执行完停在玩家可操作的动作边界上；开局带待选项的根第一步是 `TurnSetup`，同样处理），从 S_k 用 C 求解，把「前缀 + 后缀」从根整条回放，取折算终局生命 f(k)（终局生命 − 9 × 用药瓶数，没打赢 −9 × 开战持有瓶数；前缀里的药计入）。f(0) 是 C 自己的结果，f(n) 是参照。
- 中途求解全在进程内：S_k 是根状态的克隆一步步执行出来的，不经过导出/导入（那条路会丢待选项、幕序号、柄号计数，见 `docs/SNAPSHOT-FIDELITY-2026-11-30.md`）。求解时 `maxTurns` 扣掉前缀已过的回合数，保持总回合上限不变（搜索的回合上限是相对起点的）。全部 845 次求解（生产 240、单束宽 60 605）回放都与搜索声称一致，没有一次走不通。
- **先回合边界、再细化**：先在每个回合边界（0、每个结束回合之后、n）算 f；再在「第一次达到」与「此后始终保持」所在的回合里逐动作补算。
- **达到参照**：f(k) ≥ f(n) − 容差（本次容差 0）。**关键分歧步 k\***：曲线上第一个达到、而 k\*−1 没达到的位置，即「参照的第 k\* 个动作是搜索自己做不出来、做了之后就能追上的那一步」。同时给出「此后始终保持」的位置。
- **形状**：`oneStep`（一步追上并保持）、`multiStep`（追上之前有过部分追回，即需要不止一处参照动作）、`reachThenDrop`（达到后又掉下去，第一次达到与此后保持不在同一处）。**明显不单调**：后面的点比前面某点低 5 以上。
- **分歧步的描述**：S_{k\*−1} 的局面摘要（生命/格挡/能量、手牌、药水、能力、敌人生命与意图）；参照的第 k\* 个动作；搜索从 S_{k\*−1} 出发选的第一个动作；两条路线在该回合打出的牌、用的药、结束回合前与敌人回合后的生命/格挡/敌人总生命。选择的内容用「这一步里换了牌堆或升级的牌」表示（如 `DefendSilent: Hand→Discard`）。牌名带升级 `+` 与附魔 `[附魔×层数]`。
- **等价首步**：搜索从 S_{k\*−1} 选的第一个动作与参照文字上完全相同（同名同升级同附魔、同目标、同选择）时，分歧不在这一步，而在搜索那条路线之后第一次与参照分开的位置（往往在后面的回合）；表里记作「等价首步→X」，类别 X 与「短期」比较都按分开处。实测这种情况下 f(k\*−1) 与 f(k\*) 的差别来自「先把这一步定死、再交给搜索」：束不再被别的首步分走，搜索在后面找到了更好的续法。
- **类别**（`classify`，启发式，按事实依次判断）：用药时机（第一个动作或本回合用药数不同）→ 目标选择 / 选牌类决策（同一张牌，目标或选择不同）→ 出牌顺序（本回合打出的牌集合相同）→ 结束回合时机（一边结束回合、一边还在出牌）→ 先铺能力（一边先出能力牌）→ 攻防取舍（一边先出攻击、一边先出技能）→ 同类牌取舍（其余）。资源牌（抽牌、回能、消耗、弃牌）没有单独的自动判别，落在前几类里，见第 4 节的人工注记。
- **短期更亏**：在分歧回合（等价首步时取分开的回合）敌人回合结束后，参照的折算生命（生命 − 9 × 累计用药）比搜索低；或折算生命相同而敌人总生命更高。

计算量：生产配置组 14 根求解 240 次（节点合计 1300 万），单束宽 60 组 44 根求解 605 次（203 万），都做了细化。

## 3. 分歧步总表

### 3.1 生产配置（14 根，遗憾 110）

「分歧」列为 回合-回合内第几个动作（k\*/n）；「参照短期」括号里为（敌人回合后折算生命差 参照−搜索 / 敌总血差 参照−搜索）。「↳ 分开处」是等价首步时整条路线第一次分开的位置。

| 根 | 遗憾 | 分歧（回合-动作，k/n） | f 前→后 | 形状 | 类别 | 参照 | 搜索 | 参照短期 |
|---|---|---|---|---|---|---|---|---|
| `q009-o037-silent-scrolls-of-biting-normal` | 36 | 1-12（12/37） | 10→46 | oneStep | 用药时机：搜索此时用药 | 结束回合 | 药水 FlexPotion（栏位 1） → 玩家#1 | 不亏（+36 / 敌 +20） |
| `q003-o010-ironclad-knowledge-demon-boss` | 14 | 4-4（20/26） | 40→45 | multiStep | 用药时机：搜索此时用药 | 出牌 Alchemize+ | 药水 BeetleJuice（栏位 1） → KnowledgeDemon#2 | 不亏（+5 / 敌 +0） |
| `q012-o053-silent-vantom-boss` | 13 | 1-1（1/50） | 9→22 | oneStep | 攻防取舍：参照先出攻击 | 出牌 StrikeSilent → Vantom#2 | 出牌 Survivor  选择 [[0]]（DefendSilent: Hand→Discard） | 更亏（-2 / 敌 -1） |
| `q001-q07-necrobinder-aeonglass-boss` | 8 | 1-9（9/61） | 18→32 | reachThenDrop | 用药时机：参照此时用药 | 出牌 BorrowedTime+ | 出牌 Fetch → Aeonglass#2 | 更亏（-12 / 敌 +3） |
| `q001-q04-silent-lagavulin-matriarch-boss` | 6 | 1-2（2/65） | 18→24 | reachThenDrop | 等价首步→先铺能力：参照先出能力 | 药水 GlowwaterPotion（栏位 0） → 玩家#1 | 药水 GlowwaterPotion（栏位 0） → 玩家#1 | 更亏（+0 / 敌 +14） |
|  ↳ 分开处 | | 1-3：参照 出牌 Footwork+ / 搜索 出牌 Neutralize+ → LagavulinMatriarch#2 | | | | | | |
| `q011-o047-ironclad-phrog-parasite-elite` | 6 | 2-2（6/49） | 34→40 | reachThenDrop | 用药时机：搜索此时用药 | 出牌 Colossus | 出牌 DefendIronclad | 不亏（+5 / 敌 +9） |
| `q013-o056-ironclad-aeonglass-boss` | 6 | 7-1（32/53） | 76→88 | multiStep | 等价首步→用药时机：搜索此时用药 | 出牌 ShrugItOff | 出牌 ShrugItOff | 不亏（+9 / 敌 +31） |
|  ↳ 分开处 | | 8-1：参照 出牌 FlashOfSteel → Aeonglass#2 / 搜索 药水 FlexPotion（栏位 1） → 玩家#1 | | | | | | |
| `q003-o008-defect-kaiser-crab-boss` | 5 | 6-3（37/68） | 38→45 | multiStep | 同类牌取舍 | 出牌 Coolheaded+ | 出牌 DefendDefect | 不亏（+0 / 敌 +0） |
| `q013-o060-regent-queen-boss` | 4 | 1-2（2/59） | 4→7 | reachThenDrop | 等价首步→出牌顺序 | 出牌 HiddenCache+ | 出牌 HiddenCache+ | 不亏（+0 / 敌 +0） |
|  ↳ 分开处 | | 2-1：参照 出牌 ChildOfTheStars+ / 搜索 出牌 ManifestAuthority+ | | | | | | |
| `q014-o061-regent-aeonglass-boss` | 3 | 1-1（1/69） | 22→30 | reachThenDrop | 出牌顺序 | 出牌 BigBang+ | 出牌 FallingStar+ → Aeonglass#2 | 不亏（+0 / 敌 +0） |
| `q015-o069-necrobinder-soul-nexus-elite` | 3 | 3-5（17/51） | 34→39 | multiStep | 等价首步→同类牌取舍 | 出牌 GraveWarden+ | 出牌 GraveWarden+ | 不亏（+5 / 敌 -23） |
|  ↳ 分开处 | | 3-6：参照 出牌 Spur / 搜索 出牌 Soul | | | | | | |
| `q015-o070-defect-aeonglass-boss` | 3 | 1-2（2/63） | 8→52 | reachThenDrop | 等价首步→用药时机：搜索此时用药 | 出牌 ShadowShield+ | 出牌 ShadowShield+ | 不亏（+9 / 敌 +0） |
|  ↳ 分开处 | | 1-3：参照 出牌 MachineLearning+ / 搜索 药水 DexterityPotion（栏位 1） → 玩家#1 | | | | | | |
| `q007-o028-defect-axebots-normal` | 2 | 3-1（8/92） | 48→58 | reachThenDrop | 出牌顺序 | 出牌 Apparition | 出牌 Overclock+ | 不亏（+0 / 敌 +0） |
| `q014-o062-ironclad-infested-prisms-elite` | 1 | 1-3（3/25） | 56→57 | oneStep | 等价首步→用药时机：搜索此时用药 | 出牌 StrikeIronclad → InfestedPrism#2 | 出牌 StrikeIronclad → InfestedPrism#2 | 不亏（+3 / 敌 +12） |
|  ↳ 分开处 | | 4-3：参照 出牌 DefendIronclad / 搜索 出牌 Taunt+ → InfestedPrism#2 | | | | | | |

### 3.2 默认单束宽 60（44 根，遗憾 834）

| 根 | 遗憾 | 分歧（回合-动作，k/n） | f 前→后 | 形状 | 类别 | 参照 | 搜索 | 参照短期 |
|---|---|---|---|---|---|---|---|---|
| `q001-q01-defect-the-insatiable-boss` | 103 | 2-1（6/51） | -18→85 | reachThenDrop | 先铺能力：参照先出能力 | 出牌 Subroutine | 出牌 ChargeBattery | 不亏（+0 / 敌 -4） |
| `q001-q05-ironclad-test-subject-boss` | 61 | 2-2（7/76） | 12→52 | reachThenDrop | 结束回合时机：搜索先收手 | 出牌 MadScience | 结束回合 | 不亏（+5 / 敌 +0） |
| `q011-o047-ironclad-phrog-parasite-elite` | 49 | 8-4（28/49） | 30→40 | multiStep | 等价首步→结束回合时机：搜索先收手 | 出牌 StrikeIronclad → Wriggler#6 | 出牌 StrikeIronclad → Wriggler#6 | 更亏（-39 / 敌 +0） |
|  ↳ 分开处 | | 9-1：参照 出牌 DefendIronclad / 搜索 结束回合 | | | | | | |
| `q015-o066-regent-phrog-parasite-elite` | 47 | 3-1（12/26） | 16→32 | multiStep | 同类牌取舍 | 出牌 SovereignBlade → PhrogParasite#2 | 出牌 StrikeRegent → PhrogParasite#2 | 更亏（+0 / 敌 +58） |
| `q015-o070-defect-aeonglass-boss` | 45 | 5-1（28/63） | 19→36 | reachThenDrop | 用药时机：搜索此时用药 | 出牌 Darkness+ | 出牌 Overclock+ | 更亏（-3 / 敌 -73） |
| `q001-q07-necrobinder-aeonglass-boss` | 44 | 3-4（25/61） | -7→28 | reachThenDrop | 等价首步→攻防取舍：参照先出攻击 | 出牌 Soul+ | 出牌 Soul+ | 更亏（+0 / 敌 +45） |
|  ↳ 分开处 | | 3-8：参照 出牌 Reap+ → Aeonglass#2 / 搜索 出牌 Soul+ | | | | | | |
| `q014-o061-regent-aeonglass-boss` | 43 | 9-7（55/69） | 23→30 | reachThenDrop | 等价首步→用药时机：参照此时用药 | 出牌 FlashOfSteel → Aeonglass#2 | 出牌 FlashOfSteel → Aeonglass#2 | 更亏（-9 / 敌 +0） |
|  ↳ 分开处 | | 9-8：参照 药水 StarPotion（栏位 0） → 玩家#1 / 搜索 结束回合 | | | | | | |
| `q012-o051-ironclad-phrog-parasite-elite` | 42 | 8-2（27/54） | 0→43 | reachThenDrop | 结束回合时机：搜索先收手 | 出牌 StrikeIronclad → PhrogParasite#2 | 结束回合 | 不亏（+20 / 敌 +52） |
| `q003-o008-defect-kaiser-crab-boss` | 39 | 6-4（38/68） | 26→41 | reachThenDrop | 结束回合时机：搜索先收手 | 出牌 Fuel | 结束回合 | 不亏（+0 / 敌 +0） |
| `q001-q03-silent-aeonglass-boss` | 30 | 4-4（28/54） | -9→21 | reachThenDrop | 等价首步→攻防取舍：参照先出技能 | 出牌 Shiv | 出牌 Shiv | 不亏（+5 / 敌 +19） |
|  ↳ 分开处 | | 4-6：参照 出牌 DodgeAndRoll / 搜索 出牌 Shiv | | | | | | |
| `q009-o040-silent-the-kin-boss` | 26 | 3-3（15/47） | 7→8 | multiStep | 攻防取舍：参照先出技能 | 出牌 DefendSilent | 出牌 Neutralize → KinPriest#4 | 不亏（+1 / 敌 +2） |
| `q014-o065-defect-waterfall-giant-boss` | 25 | 6-4（20/34） | 23→52 | multiStep | 结束回合时机：搜索先收手 | 出牌 Zap | 结束回合 | 不亏（+0 / 敌 -3） |
| `q014-o063-silent-phantasmal-gardeners-elite` | 22 | 3-5（16/49） | 7→16 | multiStep | 等价首步→用药时机：搜索此时用药 | 结束回合 | 结束回合 | 不亏（+9 / 敌 +6） |
|  ↳ 分开处 | | 4-1：参照 出牌 DeadlyPoison → PhantasmalGardener#3 / 搜索 出牌 CloakAndDagger | | | | | | |
| `q001-q04-silent-lagavulin-matriarch-boss` | 20 | 1-8（8/65） | 21→27 | multiStep | 等价首步→选牌类决策 | 结束回合 | 结束回合 | 不亏（+0 / 敌 -6） |
|  ↳ 分开处 | | 3-1：参照 出牌 Prepared+  选择 [[0, 2]]（Pounce: Draw→Hand；DefendSilent: Draw→Hand；StrikeSilent: Hand→Discard） / 搜索 出牌 Prepared+  选择 [[0, 5]]（Pounce: Draw→Hand；DefendSilent: Draw→Discard；FlickFlack: Hand→Discard） | | | | | | |
| `q001-q10-defect-knights-elite` | 20 | 4-1（19/35） | 17→21 | multiStep | 等价首步→选牌类决策 | 出牌 Darkness | 出牌 Darkness | 不亏（+0 / 敌 +0） |
|  ↳ 分开处 | | 4-3：参照 出牌 Hologram+  选择 [[0]]（Darkness: Discard→Hand） / 搜索 出牌 Hologram+  选择 [[1]]（Glacier: Discard→Hand） | | | | | | |
| `q011-o049-necrobinder-construct-menagerie-normal` | 20 | 2-4（6/34） | 46→53 | reachThenDrop | 等价首步→选牌类决策 | 出牌 Dirge+ | 出牌 Dirge+ | 不亏（+0 / 敌 +0） |
|  ↳ 分开处 | | 2-5：参照 出牌 Seance+  选择 [[6]]（Soul: 新生成→Draw） / 搜索 出牌 Seance+  选择 [[5]]（Soul: 新生成→Draw） | | | | | | |
| `q009-o037-silent-scrolls-of-biting-normal` | 19 | 1-11（11/37） | 43→46 | multiStep | 用药时机：参照此时用药 | 药水 BlockPotion（栏位 2） → 玩家#1 | 结束回合 | 不亏（+3 / 敌 +0） |
| `q001-q09-silent-knowledge-demon-boss` | 18 | 3-6（20/64） | 27→40 | reachThenDrop | 等价首步→攻防取舍：参照先出攻击 | 出牌 Shiv → KnowledgeDemon#2 | 出牌 Shiv → KnowledgeDemon#2 | 不亏（+0 / 敌 -15） |
|  ↳ 分开处 | | 3-7：参照 出牌 Shiv → KnowledgeDemon#2 / 搜索 出牌 DefendSilent | | | | | | |
| `q010-o045-ironclad-louse-progenitor-normal` | 13 | 1-1（1/17） | 47→60 | oneStep | 用药时机：参照此时用药 | 出牌 PommelStrike+ → LouseProgenitor#2 | 出牌 DefendIronclad | 更亏（-9 / 敌 -15） |
| `q011-o050-necrobinder-phrog-parasite-elite` | 13 | 4-2（12/37） | 0→15 | oneStep | 等价首步→攻防取舍：参照先出技能 | 结束回合 | 结束回合 | 不亏（+1 / 敌 +51） |
|  ↳ 分开处 | | 6-1：参照 出牌 Soul / 搜索 出牌 Unleash → PhrogParasite#2 | | | | | | |
| `q013-o056-ironclad-aeonglass-boss` | 12 | 8-1（36/53） | 79→88 | reachThenDrop | 用药时机：搜索此时用药 | 出牌 FlashOfSteel → Aeonglass#2 | 药水 FlexPotion（栏位 1） → 玩家#1 | 不亏（+9 / 敌 +308） |
| `q013-o058-ironclad-queen-boss` | 12 | 2-3（6/28） | 17→25 | multiStep | 等价首步→攻防取舍：参照先出技能 | 结束回合 | 结束回合 | 不亏（+0 / 敌 -88） |
|  ↳ 分开处 | | 4-2：参照 出牌 DrumOfBattle / 搜索 出牌 StrikeIronclad → TorchHeadAmalgam#2 | | | | | | |
| `q010-o044-regent-slumbering-beetle-normal` | 10 | 1-2（2/28） | 57→62 | multiStep | 先铺能力：搜索先出能力 | 出牌 DefendRegent | 出牌 PaleBlueDot+ | 不亏（+5 / 敌 +0） |
| `q006-o021-silent-tunneler-weak` | 9 | 1-3（3/14） | 32→35 | multiStep | 等价首步→攻防取舍：参照先出攻击 | 出牌 StrikeSilent → Tunneler#2 | 出牌 StrikeSilent → Tunneler#2 | 更亏（+0 / 敌 +4） |
|  ↳ 分开处 | | 2-1：参照 出牌 DaggerThrow → Tunneler#2  选择 [[0]]（DefendSilent: Hand→Discard；Neutralize+: Draw→Hand） / 搜索 出牌 Snakebite+ → Tunneler#2 | | | | | | |
| `q003-o007-regent-ceremonial-beast-boss` | 8 | 2-1（4/18） | 15→23 | oneStep | 攻防取舍：参照先出技能 | 出牌 Patter | 出牌 HeavenlyDrill+ → CeremonialBeast#2 | 不亏（+8 / 敌 +6） |
| `q011-o048-defect-lagavulin-matriarch-boss` | 8 | 3-1（7/57） | 2→11 | reachThenDrop | 结束回合时机：参照先收手 | 结束回合 | 出牌 GoForTheEyes+ → LagavulinMatriarch#2 | 更亏（+0 / 敌 +5） |
| `q014-o062-ironclad-infested-prisms-elite` | 8 | 1-3（3/25） | 55→57 | multiStep | 出牌顺序 | 出牌 StrikeIronclad → InfestedPrism#2 | 出牌 Colossus | 不亏（+0 / 敌 +0） |
| `q015-o067-silent-infested-prisms-elite` | 7 | 1-4（4/28） | 18→20 | multiStep | 等价首步→出牌顺序 | 出牌 NoxiousFumes+ | 出牌 NoxiousFumes+ | 不亏（+0 / 敌 +0） |
|  ↳ 分开处 | | 2-2：参照 出牌 Expose → InfestedPrism#2 / 搜索 出牌 Survivor  选择 [[1]]（AscendersBane: Hand→Discard） | | | | | | |
| `q006-o023-ironclad-entomancer-elite` | 6 | 2-1（5/20） | 48→49 | multiStep | 同类牌取舍 | 出牌 Impervious | 出牌 Armaments+ | 更亏（+0 / 敌 +7） |
| `q009-o039-silent-exoskeletons-normal` | 6 | 1-2（2/13） | 55→61 | reachThenDrop | 等价首步→先铺能力：参照先出能力 | 出牌 Adrenaline | 出牌 Adrenaline | 不亏（+6 / 敌 +45） |
|  ↳ 分开处 | | 1-3：参照 出牌 WraithForm+ / 搜索 出牌 DeadlyPoison → Exoskeleton#3 | | | | | | |
| `q013-o060-regent-queen-boss` | 6 | 6-1（31/59） | -9→7 | reachThenDrop | 等价首步→先铺能力：搜索先出能力 | 出牌 BrightestFlame+ | 出牌 BrightestFlame+ | 更亏（+0 / 敌 +212） |
|  ↳ 分开处 | | 6-2：参照 出牌 CloakOfStars+ / 搜索 出牌 Calamity+ | | | | | | |
| `q006-o022-ironclad-waterfall-giant-boss` | 5 | 3-2（11/47） | -7→6 | reachThenDrop | 攻防取舍：参照先出攻击 | 出牌 FiendFire → WaterfallGiant#2 | 出牌 FlameBarrier+ | 更亏（-3 / 敌 -14） |
| `q007-o026-regent-mytes-normal` | 5 | 1-1（1/11） | 8→13 | oneStep | 用药时机：搜索此时用药 | 出牌 GatherLight | 出牌 CrashLanding | 不亏（+9 / 敌 +44） |
| `q007-o027-regent-terror-eel-elite` | 5 | 3-4（15/29） | 4→9 | oneStep | 同类牌取舍 | 出牌 DefendRegent | 出牌 Venerate | 不亏（+5 / 敌 +0） |
| `q013-o059-ironclad-infested-prisms-elite` | 5 | 2-2（11/30） | 55→68 | oneStep | 等价首步→攻防取舍：参照先出攻击 | 出牌 DefendIronclad | 出牌 DefendIronclad | 更亏（-2 / 敌 -13） |
|  ↳ 分开处 | | 2-3：参照 出牌 StrikeIronclad → InfestedPrism#2 / 搜索 出牌 BurningPact  选择 [[1]]（Rampage: Draw→Hand；StrikeIronclad[Spiral×1]: Hand→Exhaust；BladeDance: Draw→Hand） | | | | | | |
| `q010-o043-ironclad-spiny-toad-normal` | 4 | 1-3（3/20） | 59→62 | multiStep | 等价首步→出牌顺序 | 出牌 Headbutt → SpinyToad#2 | 出牌 Headbutt → SpinyToad#2 | 不亏（+0 / 敌 +0） |
|  ↳ 分开处 | | 2-1：参照 出牌 ShrugItOff / 搜索 出牌 DefendIronclad | | | | | | |
| `q012-o055-regent-the-insatiable-boss` | 4 | 3-6（17/46） | -9→-1 | multiStep | 选牌类决策 | 结束回合  选择 [[1]]（Glow+: Hand→Discard；CollisionCourse: Draw→Hand；RoyalGamble+: Draw→Hand） | 结束回合  选择 [[0]]（Glow+: Hand→Discard；CollisionCourse: Draw→Hand；RoyalGamble+: Draw→Hand） | 不亏（+0 / 敌 +0） |
| `q003-o009-ironclad-decimillipede-elite` | 3 | 1-9（9/17） | 56→68 | oneStep | 等价首步→同类牌取舍 | 出牌 PommelStrike+ → DecimillipedeSegmentBack#4 | 出牌 PommelStrike+ → DecimillipedeSegmentBack#4 | 不亏（+0 / 敌 -1） |
|  ↳ 分开处 | | 1-10：参照 出牌 MoltenFist → DecimillipedeSegmentBack#4 / 搜索 出牌 PommelStrike → DecimillipedeSegmentBack#4 | | | | | | |
| `q009-o038-silent-slithering-strangler-normal` | 3 | 1-3（3/30） | 44→47 | reachThenDrop | 等价首步→先铺能力：搜索先出能力 | 出牌 StrikeSilent → TwigSlimeM#2 | 出牌 StrikeSilent → TwigSlimeM#2 | 不亏（+0 / 敌 -10） |
|  ↳ 分开处 | | 3-1：参照 出牌 Backflip / 搜索 出牌 Accuracy | | | | | | |
| `q012-o052-necrobinder-terror-eel-elite` | 3 | 1-1（1/17） | 11→14 | oneStep | 等价首步→用药时机：搜索此时用药 | 出牌 Reave → TerrorEel#2 | 出牌 Reave → TerrorEel#2 | 不亏（+4 / 敌 +14） |
|  ↳ 分开处 | | 1-3：参照 出牌 StrikeNecrobinder → TerrorEel#2 / 搜索 出牌 DefendNecrobinder | | | | | | |
| `q008-o031-ironclad-turret-operator-weak` | 2 | 1-1（1/9） | 56→58 | oneStep | 用药时机：参照此时用药 | 药水 SkillPotion（栏位 1） → 玩家#1  选择 [[1]]（Cascade: 新生成→Hand） | 出牌 Vicious+ | 更亏（-9 / 敌 +4） |
| `q008-o034-ironclad-gremlin-merc-normal` | 2 | 2-2（6/30） | 35→39 | oneStep | 等价首步→同类牌取舍 | 出牌 StrikeIronclad → GremlinMerc#2 | 出牌 StrikeIronclad → GremlinMerc#2 | 不亏（+1 / 敌 +4） |
|  ↳ 分开处 | | 3-1：参照 出牌 DefendIronclad / 搜索 出牌 ShrugItOff | | | | | | |
| `q008-o035-silent-fabricator-normal` | 1 | 1-4（4/23） | 39→44 | oneStep | 等价首步→先铺能力：搜索先出能力 | 出牌 Acrobatics  选择 [[4]]（Afterimage: Draw→Hand；InfiniteBlades: Hand→Discard；DefendSilent: Draw→Hand） | 出牌 Acrobatics  选择 [[4]]（Afterimage: Draw→Hand；InfiniteBlades: Hand→Discard；DefendSilent: Draw→Hand） | 不亏（+0 / 敌 -10） |
|  ↳ 分开处 | | 2-2：参照 出牌 PiercingWail / 搜索 出牌 Afterimage | | | | | | |
| `q013-o057-defect-decimillipede-elite` | 1 | 3-3（14/55） | 20→21 | oneStep | 攻防取舍：参照先出攻击 | 出牌 StrikeDefect → DecimillipedeSegmentMiddle#3 | 出牌 ChargeBattery | 不亏（+3 / 敌 +5） |

## 4. 归类统计与例子

### 4.1 生产配置

| 类别（按实际分开处归） | 根数 | 遗憾合计 | 其中等价首步 |
|---|---|---|---|
| 用药时机 | 7 | 74 | 3 |
| 　其中「搜索此时用药、参照不用」 | 6 | 66 | 3 |
| 　其中「参照此时用药」 | 1 | 8 | 0 |
| 攻防取舍 | 1 | 13 | 0 |
| 出牌顺序 | 3 | 9 | 1 |
| 同类牌取舍 | 2 | 8 | 1 |
| 先铺能力 | 1 | 6 | 1 |

例子（实测）：

- **多喝药** `q009-o037-silent-scrolls-of-biting-normal`（遗憾 36）：第 1 回合第 12 个动作。局面：生命 68/82、格挡 32、能量 0，手里 4 瓶药（Flex、EntropicBrew、GamblersBrew、Swift）。参照结束回合；搜索喝 FlexPotion，随后本回合又喝 EntropicBrew 及其生成的药，本回合一共 7 瓶（参照 2 瓶）。敌人回合后搜索生命 73、参照 64，但折算 10 vs 46。
- **多喝药** `q003-o010-ironclad-knowledge-demon-boss`（遗憾 14）：第 4 回合最后一个动作。参照打出 Alchemize+（炼一瓶药）收尾；搜索先喝 BeetleJuice。敌人回合后搜索多 4 点生命、多用 1 瓶。
- **多喝药（藏在后面）** `q015-o070-defect-aeonglass-boss`：第一步等价（ShadowShield+），整条路线在第 1 回合第 3 个动作分开：参照出 MachineLearning+，搜索喝 DexterityPotion。曲线 f(1)=8、f(2)=52，最高点 65（k=3），比参照高 29。
- **攻防取舍** `q012-o053-silent-vantom-boss`（遗憾 13）：第 1 回合第 1 个动作，参照先打 Strike，搜索先出 Survivor（弃 Defend）。这一回合参照少 2 点生命、敌人多掉 1 点（短期更亏），但最终折算 22 vs 9。这是 14 根里唯一明确的「先亏后赚」型。
- **参照用药** `q001-q07-necrobinder-aeonglass-boss`（遗憾 8）：第 1 回合第 9 个动作，参照直接出 BorrowedTime+，本回合喝了 GigantificationPotion；搜索先再出 Fetch、Defend，本回合不喝药。敌人回合后参照折算少 12（短期更亏），敌人多 3 血。曲线最大回落 37。

### 4.2 默认单束宽 60

| 类别（按实际分开处归） | 根数 | 遗憾合计 |
|---|---|---|
| 结束回合时机 | 6 | 224 |
| 　其中「搜索先收手」 | 5 | 216 |
| 攻防取舍 | 11 | 171 |
| 用药时机 | 9 | 164 |
| 先铺能力 | 6 | 129 |
| 选牌类决策 | 4 | 64 |
| 同类牌取舍 | 5 | 63 |
| 出牌顺序 | 3 | 19 |

其中 22 根是等价首步。例子（实测）：

- **先铺能力** `q001-q01-defect-the-insatiable-boss`（遗憾 103，负→满血胜）：第 2 回合第 1 个动作，参照先出能力 Subroutine，搜索先出 ChargeBattery。f 从 −18 跳到 85。该回合两边敌人回合后都是满血 85，参照多打 4 点。
- **搜索先收手** `q001-q05-ironclad-test-subject-boss`（遗憾 61）：第 2 回合第 2 个动作，能量 4、手里有 MadScience、Bully、FiendFire，搜索直接结束回合；参照出 MadScience。f 12 → 52。
- **搜索先收手** `q012-o051-ironclad-phrog-parasite-elite`（遗憾 42）：第 8 回合，能量 6、手里 Bash 和两张 Strike，搜索出完 Bloodletting 就结束回合；参照把寄生蛙打死。敌人回合后参照多 20 点生命。推断：寄生蛙死后会放出蠕虫（敌总血反而上升 52），搜索的回合评估把「打死它」看成坏事。
- **同类牌取舍** `q015-o066-regent-phrog-parasite-elite`（遗憾 47）：第 3 回合第 1 个动作，参照打 SovereignBlade、搜索打 StrikeRegent，都打寄生蛙；参照这一回合敌总血多 58（同样是放出蠕虫），短期看更亏。束宽 480 的审计分歧步完全相同（见第 7 节）。
- **用药** `q013-o056-ironclad-aeonglass-boss`（遗憾 12）：第 8 回合第 1 个动作，参照打 FlashOfSteel，搜索喝 FlexPotion。

资源牌的人工注记（对照总表）：`q001-q05` 的 MadScience、`q003-o008` 的 Fuel、`q014-o065` 的 Zap（都是「搜索先收手」）、`q011-o049` 的 Dirge+ 选择、`q001-q01` 的 ChargeBattery（回能）——单束宽 60 下与资源/引擎牌有关的分歧至少 5 根、遗憾约 250。生产配置下没有这一类。

## 5. 位置与曲线形状

| | 生产配置（14） | 单束宽 60（44） |
|---|---|---|
| k\* 在第 1 回合 | 8 | 15 |
| 第 2–3 回合 | 3 | 18 |
| 中段 | 3 | 11 |
| 末段（最后两回合） | 0 | 0 |
| 按实际分开处（等价首步取分开的回合）：第 1 / 2–3 / 中段 / 末段 | 6 / 4 / 4 / 0 | 9 / 22 / 13 / 0 |
| `oneStep` 一步追上并保持 | 3 | 12 |
| `multiStep` 需要多处参照动作 | 4 | 16 |
| `reachThenDrop` 追上又掉 | 7 | 16 |
| 明显不单调（回落 ≥ 5） | 10 | 21 |
| 曲线最高点高于参照（根数 / 合计高出） | 9 / 74 | 13 / 52 |

「短期更亏」（实测，按分歧回合）：

| | 生产配置 | 单束宽 60 |
|---|---|---|
| 参照短期更亏 | 3 根 / 遗憾 27 | 13 根 / 282 |
| 两边该回合结束后完全一样（生命与敌总血都相同） | 4 根 / 14 | 7 根 / 102 |
| 参照短期不亏（其中「参照多保了生命、少打了伤害」） | 7 根 / 69（4 根 / 49） | 24 根 / 450（12 根 / 170） |

- 生产配置下 75% 的遗憾来自「分歧回合里参照并不吃亏」的分歧；其中相当一部分是搜索在这一回合多用了药（折算 −9）。
- 单束宽 60 下「参照短期更亏」占遗憾的 34%，比生产配置高；它更像「评分短视」的样本。
- 「两边该回合结束后一样」的分歧（出牌顺序、等价首步）说明差别在牌堆顺序、能力层数等生命以外的状态，回合末的生命/敌血评估看不出来。
- 注意：敌总血会因敌人分裂/召唤上升（寄生蛙放蠕虫），这一列在 `q012-o051`、`q015-o066` 等根上方向与「打得多」相反。

## 6. 沿自己路线逐回合重解（精修上限）

做法：参照换成生产配置**自己**的批跑路线（`--reference target/audit/bench/prod.json --all --no-refine`），对 63 根逐个在每个回合边界 k 把自己路线的前 k 步固定、用同一生产配置重解，取曲线上的最高点。这条路线是确定的、可回放的（全部点进程内回放与搜索声称一致），所以最高点就是「主搜索 + 逐回合重解精修」能拿到的结果。

实测：

| | 生产配置单次求解 | 加逐回合重解取最好 | 临时参照（同 63 根） |
|---|---|---|---|
| 折算终局生命合计 | 2246 | **2436**（+190） | 2356 |
| 相对临时参照的遗憾 | 110（14 根） | **48（3 根）** | 0 |
| 高于临时参照的根 | 0 | 28 根，合计高出 128 | — |
| 求解次数 / 节点合计 | 63 / 441 万 | 63 + 375 / 441 万 + 1020 万（合计 1460 万） | |

- 31 根变好，没有一根变差（取最高点，f(0) 本身在内）；1 根是从亏转正（`q012-o055`，−5 → 1）。最高点多在第 2 回合开头（13 根）和第 3 回合开头（11 根），其后第 4 回合 5 根、第 5、6 回合各 1 根。
- 沿自己路线的曲线也不单调：24 根明显不单调，501 个点里 32 个低于 f(0)——「固定前缀再解」不保证更好，所以精修要取最好、不能直接采用最后一次重解。
- 剩下的 3 根：`q009-o037`（36，多喝药，见第 4.1 节）、`q012-o053`（7，第 1 回合首步）、`q003-o010`（5，多喝药）。其中 41/48 是药水口径问题。
- 代价：总节点约为单次求解的 3.3 倍（每根平均多 6 次求解；越往后的起点越便宜）。k=0 的 63 次求解与批跑逐根相同（折算与节点数都一致），可作确定性核验。游戏里本来每回合都会重解（有路线缓存），推断：生产配置在游戏里的实际表现更接近右列而不是左列，批跑单次求解的遗憾高估了生产的损失。

## 7. 「束宽越大越差」的典型根

新语料上这几根的表现（折算终局生命）：

| 根 | 参照 | 生产 | W30 | W60 | W120 | W240 | W480 |
|---|---|---|---|---|---|---|---|
| `q001-q05-ironclad-test-subject-boss` | 52 | 52 | −9 | −9 | 18 | 52 | 52 |
| `q015-o066-regent-phrog-parasite-elite` | 29 | 29 | −18 | −18 | 11 | 11 | −18 |
| `q014-o061-regent-aeonglass-boss` | 25 | 22 | 20 | −18 | 20 | 10 | 19 |
| `q013-o058-ironclad-queen-boss` | 25 | 25 | −4 | 13 | 1 | 22 | 25 |
| `q006-o022-ironclad-waterfall-giant-boss` | 5 | 5 | −1 | 0 | −9 | −9 | 0 |

`q001-q05` 在新语料上已经单调；其余四根仍有「束宽大了更差」。各取更差的那个大束宽审计（实测）：

| 根（被审束宽） | 遗憾 | 分歧 | 类别 | 参照 | 搜索 |
|---|---|---|---|---|---|
| `q015-o066`（W480） | 47 | 3-1 | 同类牌取舍 | SovereignBlade → 寄生蛙 | StrikeRegent → 寄生蛙 |
| `q014-o061`（W240） | 15 | 4-4 | 结束回合时机（参照先收手） | 结束回合（本回合比搜索多掉 10 点生命） | 再出 DefendRegent |
| `q013-o058`（W120） | 24 | 3-2 | 等价首步→同类牌取舍 | 分开处 4-4：Exterminate | SetupStrike |
| `q006-o022`（W240） | 14 | 1-3 | 等价首步→（分开处 2-1）参照打 Strike、搜索出 Defend | | |
| `q001-q05`（W120） | 34 | 4-3 | 结束回合时机（参照先收手） | 结束回合 | 再出 BurningPact+ |

- `q015-o066` 在 W60 与 W480 下分歧步相同（第 3 回合 SovereignBlade vs Strike），W240 下结果 11 也没达到：大束宽并没有让搜索在这一步做对，参照这一步本回合敌总血多 58（打出了蠕虫），短期评估明显更差。
- 五根都是 `reachThenDrop` 或 `multiStep`，全部明显不单调。

## 8. 对「搜索该怎么改」的建议

按预期收益排序；每条给出依据与可挽回遗憾的上限（上限 = 该类全部遗憾，实际只能挽回一部分）。

1. **加「沿自己路线逐回合重解、取最好」的精修阶段**（依据：第 6 节实测，生产配置遗憾 110 → 48、折算合计 +190、28 根超过临时参照；第 5 节等价首步 6 + 22 根说明「固定首步再解」能找回被挤掉的续法）。主搜索结束后，把最优路线的前缀逐回合固定（第 2、3 回合开头最有效），用剩余预算从该处重解，保留更好的。这是唯一一条有实测收益的建议；代价约 3.3 倍总节点，可以只做前 3 回合边界（31 根里 24 根的最高点在第 2–3 回合开头）。
2. **统一药水的目标口径**（依据：第 4.1 节用药时机 7 根 / 74，其中搜索多喝药 6 根 / 66；精修之后剩下的 48 里 41 是这一类；单束宽 60 用药 9 根 / 164）。搜索的路线排序用的是自己的药水代价（`sts2-search/src/eval.rs` 的 `PotionUsePolicy::compute_net_potion_opportunity_cost_centi`：按药水的生命代价，药水栏满时扣掉补给抵扣、炼制补回），评测却按每瓶 9 点。二者择一：若 9 点口径是我们要的，就让 Smart 策略的每瓶代价不低于 9、不对战斗中生成的药免费；若搜索的口径更贴近游戏，就改评测口径并重建参照。生产配置上限 74/110。不先统一，后面所有质量比较都被口径差污染。推断：精修与统一口径两条一起做，生产配置在本语料上的剩余遗憾只剩个位数。
3. **束内保留多样性：按「回合首个动作 / 已出牌集合」分桶限额**（依据：曲线不单调 生产 10/14、单束宽 60 21/44；等价首步说明「把首步定死」就能找到更好续法，即好路线是在束里被同回合别的分支挤掉的）。上限：生产配置中非药水类 7 根 / 36；单束宽 60 中非药水类 35 根 / 670。
4. **结束回合前做一次「还能不能再出牌」的检查**（依据：单束宽 60「搜索先收手」5 根 / 216，均是手里有能量和可出的牌时结束回合，牌多为资源/引擎牌 MadScience、Fuel、Zap；生产配置 0 根）。推断：在生产配置里自适应第 2 级（更大束宽、不同评估）已经覆盖了这类，所以对生产收益小，对低预算档收益大。
5. **回合评估把「敌人会分裂/召唤」算进去**（依据：`q012-o051`、`q015-o066` 两根合计遗憾 89，参照这一回合之后敌总血上升 52–58，推断是打死寄生蛙放出了蠕虫，搜索回避了这一步；`q015-o066` 在束宽 480 下同样回避）。上限 89（单束宽 60 / 480），生产配置下 0。
6. **先亏后赚的长视评估**是最后才值得做的（依据：「短期更亏」生产 3 根 / 27、单束宽 60 13 根 / 282）。生产配置上限 27。

## 9. 局限

- 参照只是 11 个配置里的最好，不是真最优：审计本身就在 22 根上拼出了更好的路线（第 5 节），所以遗憾被低估，「第一次达到」也是相对这个偏低的目标。
- 语料是「同阵容新局面」（种子派生的随机数流与原局不同，见 `corpus/community/README.md`），且录制版本 v0.111.0、内核 v0.114.0。
- 审计只找第一处（及此后保持处）分歧；`multiStep` 根要多处参照动作才能追上，后面的几处没有逐一归类。细化只在关键回合内做，之前的回合只有回合边界的点，非单调时更早的回合内可能还有更早的达到点。
- 类别是启发式规则 + 人工注记，不是对搜索内部评分的直接测量；「资源牌时机」「目标选择」等没有足够样本单独成类（生产配置下目标选择 0 根）。
- f(k) 的「从 S_k 求解」把回合上限扣掉了已过回合；生产配置首领 40、其余 28，默认 16 回合，参照路线都在上限内。
- 「短期」只看分歧那一回合敌人回合后的生命与敌总血，牌堆、能力层数、球位等不计；敌人分裂会让敌总血反向。
- 药水口径：每瓶折 9 点对能带来永久收益的药（如提高最大生命）和战斗中生成的药不区分，这正是建议 1 的问题本身。
- 只审了生产配置与单束宽 60 两组（加第 7 节五根），自适应 W90 等没有审。

## 复现

```bash
cargo build --release -p sts2-cli
```

```bash
python3 -I tools/divergence_audit.py bench
```

```bash
python3 -I tools/divergence_audit.py refbase -o target/audit/refbase.json
```

```bash
python3 -I tools/reference.py merge --sts2 target/release/sts2 --work-dir target/audit/refwork --reference target/audit/refbase.json -o target/audit/reference-provisional.json target/audit/bench/{prod,w30,w60,w120,w240,w480,ad60,ad90,ad120,pf30-120-480,pf10-30-120}.json
```

```bash
python3 -I tools/divergence_audit.py table --reference target/audit/reference-provisional.json
```

```bash
python3 -I tools/divergence_audit.py audit --bench target/audit/bench/prod.json --policy prod --reference target/audit/reference-provisional.json --group prod
```

```bash
python3 -I tools/divergence_audit.py audit --bench target/audit/bench/w60.json --policy w60 --reference target/audit/reference-provisional.json --group w60
```

```bash
python3 -I tools/divergence_audit.py audit --bench target/audit/bench/prod.json --policy prod --reference target/audit/bench/prod.json --group self-prod --all --no-refine
```

```bash
python3 -I tools/divergence_audit.py summary --group prod
```

全部计算不限时，结果只取决于程序版本（本次分支 `tool/divergence-audit`，内核同 `main` 的 `4b11617`）；耗时随机器负载变化，不作结论依据。
