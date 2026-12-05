# Step 2 · M0：四种启发式局外策略与进阶 10 基线（2026-12-01）

分支 `python/heuristic-policies`（从 `main` 拉出）。规格是 `plan/step2-followup.md` 第 2 节（设计方的规则清单）；动作键与观测字段以 `host/protocol.md` 与外壳的实际输出为准。

标注：「实测」是本轮运行的输出；「读码」是读外壳源码或反编译源码确认的；「推断」是没有验证的判断。**本轮机器用电池供电、同机另有两个任务在跑，耗时只当量级。**

## 0. 结论先行

- **进阶 10、标准模式、6 角色 × 6 种子（`M0-<角色>-01..06`）× 4 种策略 = 144 局**（试水估时超过 60 分钟，按约定从每角色 10 个种子减到 6 个，第 4 节）。四种策略合计通关 **19 / 144 = 13.2%**：`GreedyElite` 8 / 36（22.2%）、`Balanced` 6 / 36（16.7%）、`EpsilonExplore` 3 / 36（8.3%）、`ThinDeck` 2 / 36（5.6%）。同一批种子上的对照 `simple.py`（按稀有度选牌的简单策略）2 / 36（5.6%）。
- 第一个判定点「像样的启发式能把进阶 10 的通关率从 2/60 提到多少」：**最好的一套（`GreedyElite`）到 22%、`Balanced` 17%**；平均走到的层数比对照多 4~6 层（配对差 `Balanced` +5.6 层、标准差 16.7、33 对，约 1.9 个标准误，不算显著）。`ThinDeck` 与对照持平、`EpsilonExplore` 略好于对照。每格只有 36 局，95% 区间在 ±12 个百分点左右，**四种策略之间的排序不可靠**。
- 死亡仍集中在精英与首领：四种策略 116 局死亡里，精英 40、首领 56、普通 20（第 3 节表）。`ThinDeck` 有 8 局死在第一幕首领（牌组太薄、跳牌太多）。
- 被中止的局：四种策略 9 / 144（路线回放对不上 7、外壳卡在没有合法动作的地图 2），对照 2 / 36（都是路线回放对不上）；单个策略最高 3 / 36（8.3%），**没有超过一成**。
- 规格本身没有改任何规则；偏离只在规格没写到或与外壳对不上的地方（第 2 节）。唯一一处「规则导致坏行为」是我的实现里「正面选牌全员分 < 0 时取消」在锻造上造成死循环，已改（第 2.3 节第 9 条），所以没有另保留「完全照规格」的一份结果。
- **经验分（任务第 4 条）没有做评测**：条件是「四种策略通关率都低于两成」，`GreedyElite` 是 22.2%，不满足。生成脚本已入库并在本批对局上试生成过（第 5 节）。
- 恐惧模式 `Balanced` 6 角色 × 3 种子：0 / 18 通关，平均走到 24.9 层（第一幕 7 局、第二幕 7 局、第三幕 3 局死亡，1 局路线回放对不上中止）。
- 外壳侧发现三个问题（第 7 节）：`BATTLEWORN_DUMMY` 事件战之后不再打任何战斗、**状态跨 `reset` 泄漏到同一进程的后续各局**；`DENSE_VEGETATION` 的 `REST` 选项抛空引用、下一步中止；路线回放对不上 10 局（含恐惧 1 局，已知问题）。
- 每批运行前后的存档目录 / mods 目录 / 模组用户目录比对：**全部无差异**（第 6 节）。

## 1. 代码

| 位置 | 内容 |
|---|---|
| `python/laplace/policies/heuristic.py` | 四种策略（`HeuristicPolicy` + 参数表 `PARAMS`）、单卡粗评分 `card_score`、地图动态规划 `route_scores`、事件打分 `event_option_score` 与护栏、静态目录视图 `Catalog`、`make_policy`（按名字造策略，含对照 `simple`） |
| `python/laplace/host_client/runner.py` | 小改：`--policy` / `角色:种子:策略` 选策略；策略名写进每步 `extra.policy`；把 `peek` 交给策略；静态目录在每个子进程启动时取一次（`catalog` 命令，或 `--catalog` 给现成文件）；`--empirical` 叠加经验分；结果加 `policy`、`policy_stats`（兜底计数）、`deck` / `deck_size`、`death_room_type`、`abort_category`、`peek_ms`；抽出 `run_batch` |
| `python/laplace/eval/baseline.py` | 按（角色 × 种子 × 策略）组批跑，种子名 `<前缀>-<角色>-<两位序号>`；已跑完的跳过 |
| `python/laplace/eval/summarize.py` | 按策略、策略 × 角色出表：通关率（两种分母）、平均层数、死亡位置、战斗数、终局牌组、中止原因、兜底计数 |
| `python/laplace/eval/empirical_prior.py` | 经验推进分的生成脚本（第 5 节） |
| `python/tests/test_heuristic.py`、`python/tests/data/` | 单元测试（不起外壳）与真实观测样本（第 3 节） |

跑法（在 `python/` 下）：

```bash
python3 -m unittest discover -s tests
python3 -m laplace.eval.baseline --out ../target/m0/full --seeds 1-10 --policies Balanced,GreedyElite,ThinDeck,EpsilonExplore
python3 -m laplace.eval.baseline --out ../target/m0/full --seeds 1-10 --policies simple --batch simple
python3 -m laplace.eval.summarize ../target/m0/full
```

战斗一律 `solve_combat preset=auto`（普通战 fast-normal 极速档、精英 prod、首领 prod-boss，均为单次搜索），并行度 1，2 个进程并发。

## 2. 与规格的逐条对应、偏离与兜底

### 2.1 共用约定

| 规格 | 实现 |
|---|---|
| 共享同一套确定性代码，同分按合法动作下标最小打破 | 是。所有取最大都按合法动作列表顺序扫描、严格大于才替换 |
| `EpsilonExplore` 扰动由 `hash(seed, step)` 驱动 | `sha256(种子 | 观测 step | 用途)` 取 [0,1)；`step` 是外壳观测里的局外步号（`peek` 不改它）。不用全局随机数。同一（角色、种子、策略）两次运行逐步动作相同（单元测试只核对了同输入同输出；整局两次重跑见第 3 节） |
| 卡牌元数据 | 观测里每张牌自带 `type` / `rarity` / `upgrades`；**费用**取静态目录 `cost`（`EnergyCost.Canonical`，`-1` = 不能打出，只出现在诅咒 / 状态 / 任务牌上，不给费用分）；遗物稀有度取目录 `relics[].rarity`。目录里查不到的计数（`Catalog.missing`），本轮没有出现 |

### 2.2 参数表

照规格，见 `PARAMS`。两处需要落到具体选项上的：`ThinDeck` 的「休息处优先删牌」= 选项 `COOK`（读码：`CookRestSiteOption` 调 `FromDeckForRemoval`）；`GreedyElite` 的「优先挖宝」= `DIG`。

### 2.3 各界面

| 规格条目 | 实际键 / 字段 | 实现与偏离 |
|---|---|---|
| 1 粗评分 | — | 稀有度基分照规格；规格没列的稀有度：`Ancient` 按稀有 +3、`Event` 按罕见 +2、`Token` 按普通 +1、`Quest` 0；类型为 `Curse` / `Status` 一律 -5。其余（升级、费用、第一幕缺费、类型平衡、臃肿、重复）照规格 |
| 2 地图 `map:<col>,<row>` | 合法动作 `col/row/pointType`；观测 `map.nodes[].children`、`map.visited`（读码：`RunState` 换幕时清空，只含本幕）、`map.boss` / `secondBoss` | 从每个可达格做到首领的最大路线分。**解读**：精英的 +4 / -6 判据里「本幕已打精英 < 上限」用「本幕已走过的精英格 + 这条路线上已经过的精英数」（DP 状态带精英计数），否则一条路上连排的精英会全部得 +4，与「每幕目标精英上限」的意图相反。首领 / 先古格权重 0；未知房型计数兜底（本轮没有出现） |
| 3 卡牌奖励 `card_reward:pick:<i>:<牌>` / `card_reward:alt:Skip` | 观测 `screen.cards` | 照规格。跳过时在策略内记下这份卡牌奖励（层、奖励组深度、下标、三张牌 ID），回到 `rewards` 不再打开。`REROLL` 等其它备选项不用 |
| 4 商店 `shop:buy:<entry>:<物品>` / `shop:leave`；假商人 `fake_merchant:buy:…` | 合法动作 `entryKind`（假商人没有，从 `screen.shop[entry].kind` 取） | 每一步按优先级买一件，直到没有满意项再离开。删牌：牌组含诅咒或基础牌，`Balanced` 要求牌组 ≥ 12，`GreedyElite` 关闭，`ThinDeck` 无牌组大小条件。遗物按目录稀有度。药水：合法动作已保证有空槽，「当前药水 < 2 或 3 层内有精英 / 首领」照规格（3 层按地图子节点往后 3 层）。牌：分 ≥ 阈值 + 1.2 |
| 5 休息处 `rest:<i>:<id>` / `rest:leave` | 外壳只在选成功一次之后给 `rest:leave` | 有 `rest:leave` 就离开（外壳不暴露「免费额外选项」，无从判断）。回血阈值用「下一格是首领」时的首领阈值（当前格的子节点含首领格）。`HEAL` 不在时用 `MEND`（也是回血）。特殊选项只在血量 ≥ `rest_hp` 时、`ThinDeck` 选 `COOK`、`GreedyElite` 选 `DIG`。都不在时：`SMITH` → `HEAL` → 第一个（计数 `fallback:rest:other_option`） |
| 6 事件 `event:<i>:<textKey>` | `peek [{"kind":"event_options"}]` 返回每项试选后的 `before` / `after`（生命、最大生命、金币、牌组「ID+升级次数」、遗物、药水）与 `screen` | 打分公式照规格：遗物数差、升级次数差、诅咒数差（目录类型 `Curse`）、删牌数 = 牌组张数减少量、生命 / 最大生命 / 金币差；试走后 `screen == "combat"` 视为进事件战按 -15（血量 < 50% 时 -40）。**护栏**：试走后生命 ≤ 0、整局结束或外壳中止的项一律禁止；生命 < 15% 最大生命的项在有其它安全项时禁止；全部被禁时取试走后生命最高的项（计数）。扰动只在安全项里抽。只有一个选项时不 peek。**偏离 / 补充**：① 试走后停在选牌界面（如「选一张牌加入牌组」「删一张牌」）的项，变化要等选完才发生，按 0 计（`peek` 不给选牌上下文）；② 同一事件同一层走了 12 步以上（反复可选的赌博类选项）时只在安全项里选「继续」类或最后一项（`fallback:event:step_cap`）；③ `peek` 失败（本房间打过战斗等）时选「继续」类，否则最后一项（`fallback:event:no_peek`，**这条兜底没有护栏**） |
| 7 宝箱 | `treasure:open` → `treasure:pick:<i>:<遗物>` / `treasure:skip` / `treasure:leave` | 照规格 |
| 8 奖励组 `reward:take:<i>:<种类>` | `rewardKind`：gold / relic / potion / card / special_card / card_removal / card_upgrade / linked 子项 | 顺序 金币 → 遗物 → 药水 → 卡牌（没跳过的）→ 其它（计数 `other_reward:<种类>`，本轮只出现 `special_card`）。药水之间先领价值高的。药水栏满时外壳不给药水奖励、给 `potion:discard`：其它奖励领完后，没领的药水里价值最高的那瓶严格好过手上最差的那瓶（价值 = `search/scoring.py` 的 `W_P` 按稀有度，事件 / 衍生药水按 0；同分不换）就丢最差的（同分丢栏号小的），下一步栏里有空位、照常领；每个药水奖励在同一药水栏状态下只丢一次（计数 `potion_swap`，2026-12-05 补，对所有底座生效）。不换时 `EpsilonExplore` 扰动命中仍会随机丢（丢第一个命中的槽）。不许跳过的奖励组里只剩跳过过的卡牌奖励时，只能再打开并必选一张（兜底计数） |
| 9 选牌 `card_select:pick/add/confirm/none/cancel` | `screen.context.kind` 是 `CardSelectCmd.FromXxx` 的方法名，`prompt` 是本地化键 | 负面：`FromDeckForRemoval` / `FromDeckForTransformation` / `FromHandForDiscard`，或 `prompt` 含 REMOVE / TRANSFORM / EXHAUST / DISCARD 等；按「诅咒 / 状态 > 基础打击 / 防御 > 分最低」选。正面：其余；升级类优先未升级、非基础、高分。张数：正面取 `max`，负面取 `min`（删牌 / 变牌至少 1 张——花钱买的删牌 `min` 为 1，事件里的「至多 N 张」也删）。**偏离**：「全员分 < 0 时不选」只用于入手类（`FromChooseACardScreen` / `FromSimpleGridForRewards` / `FromSimpleGrid`）——试跑里牌组 41 张时臃肿扣分让锻造的候选全员 < 0，选了「取消」又回到休息处，形成死循环；升级 / 附魔类总是选。战斗开局选择（`inCombat: true`）：规格要「避开更伤运转的项」，观测里没有足以判断的信息，按同一套正负面规则；`EpsilonExplore` 在正面单选上按 25% 扰动（不是规格的 50/50） |
| 10 三选一卡包 `bundle:pick:<i>` / `bundle:skip` | `screen.bundles` | 照规格 |
| 11 Crystal Sphere `crystal:tool:big` / `crystal:click:<x>,<y>` | `screen.tool`、`hiddenGrid` | 照规格（距中心欧氏距离最近，同距按 x、y） |
| 其它界面 | — | 取第一个合法动作，计数 `fallback:screen:<界面>`（本轮没有出现） |

**通用防死循环**：同一层里同一个（界面, 合法动作集合）出现超过 30 次时轮换着选，计数 `fallback:loop_break:<界面>`。

**`EpsilonExplore` 扰动的作用点**（规格只给了 `eps = 0.25`）：地图、卡牌奖励（在各张牌与跳过之间）、事件（安全项之间）、休息处（各选项之间）、卡包、正面单选、药水栏满时丢药水。商店不扰动（随机买会把钱花在废牌上，与「探索构筑」无关）。

## 3. 单元测试（不起外壳）

`python/tests/test_heuristic.py`，32 项，全部通过（`python3 -m unittest discover -s tests`，在 `python/` 下）：粗评分的 6 种典型情形（稀有 1 费、缺攻击加分、诅咒与基础牌、第一幕高费与升级、第二幕能力牌 + 臃肿 + 重复、真实卡牌奖励样本）；地图动态规划（构造的 8 格小地图：健康时走精英路、低血量绕开、`GreedyElite` 的血线、已打精英计入上限、真实地图样本）；商店优先级（删牌条件、稀有遗物优先、买不起降级、`GreedyElite` 不删 / `ThinDeck` 总删、药水条件、高分牌阈值、离开）；事件打分公式（遗物 / 诅咒 / 生命 / 金币、升级、删牌、事件战两档）与护栏（会死的项、低于 15% 的项、`EpsilonExplore` 在 200 个步号上都不选会死的项、全被禁时取生命最高、真实 NEOW 的 peek 样本、peek 失败的兜底）；选牌（真实删牌样本选诅咒或基础打击、入手选最高分、牌组臃肿时锻造不取消）；奖励顺序与跳过记忆；休息处；宝箱；未知界面兜底计数；通用防死循环；确定性（四种策略对 9 份样本 × 30 个步号同输入同输出、不同种子扰动不同、扰动率约 25%）。

测试数据 `python/tests/data/`：一次试跑（`M0-PROBE-01/02`）里截取的 10 份真实观测 + 合法动作（含 2 份事件的 peek 结果），去掉了 `player.saved`（整份官方存档里的玩家）、`omniscient`、`rng`；`catalog_subset.json` 是外壳 `catalog` 命令产物里这些样本用到的 25 张牌、11 件遗物。已检查不含本机路径。

**整局确定性（实测）**：同一（角色、种子、策略）在另一个进程里重跑 5 局（四种策略各 1 局 + 对照 1 局，`M0-*-02`），逐步动作序列与正式批次 **5 / 5 完全相同**（`python -m laplace.eval.compare_actions`）。另外 `M0-REGENT-03` / `Balanced` 在三次独立运行里都停在同一步（局外步 196），`M0-FOOL-03` / `Balanced` 两次 187 步相同。

## 4. 基线评测（进阶 10、标准模式）

**设置**：战斗 `preset=auto`（普通战 fast-normal、精英 prod、首领 prod-boss，单次搜索），并行度 1，2 个进程并发。种子 `M0-<角色>-01..06`。

**试水与估时**：每种策略（含对照）各 6 局（种子 01），30 局墙钟 396 s（约 270 局 / 小时）；正式批次头 50 局里出现单局 500 s 的长局（首领战求解慢），实测折合约 100~200 局 / 小时，240 + 60 局要 1.5~3 小时，超过 60 分钟，**按约定减到每角色 6 个种子**（144 局启发式 + 36 局对照）。正式批次实测：启发式 92 局一批 1610 s（206 局 / 小时）；对照 36 局 481 s。电池供电，耗时只记录不下结论。

**运行经过（如实记录）**：第一批跑到第 53 局时，一个子进程因为外壳给了「没有合法动作的地图界面」而让策略抛异常、整个子进程停掉（第 7 节问题 1）；补跑时那个外壳进程在同一局之后被「污染」，后面每一局都不打战斗、第 17 层卡住（37 局作废，结果移出统计目录，没有删）。之后驱动改为：非战斗界面没有合法动作记为中止、非正常结束的局之后换新外壳进程，再补跑剩余 92 局。`M0-IRONCLAD-04` 四种策略都在第 4 层被 `DENSE_VEGETATION` 的 `REST` 选项弄中止（第 7 节问题 2），加了策略侧绕过之后单独重跑这 4 局并以重跑结果计入（绕过只排除这一个选项，其它局的决策不受影响）；对照 `simple.py` 没有加这个绕过（它在这个种子上没有选到这一项）。

### 4.1 按策略

| 策略 | 局数 | 通关 | 死亡 | 中止（其中路线回放对不上） | 通关率 | 通关率（去掉中止） | 平均层数 | 平均战斗数 | 终局牌组 |
|---|---|---|---|---|---|---|---|---|---|
| Balanced | 36 | 6 | 28 | 2（1） | 16.7% | 17.6% | 32.9 | 15.9 | 27.8 |
| GreedyElite | 36 | 8 | 24 | 4（3） | 22.2% | 25.0% | 32.9 | 16.7 | 31.8 |
| ThinDeck | 36 | 2 | 33 | 1（1） | 5.6% | 5.7% | 27.1 | 13.0 | 18.6 |
| EpsilonExplore | 36 | 3 | 31 | 2（2） | 8.3% | 8.8% | 29.5 | 15.1 | 25.9 |
| 对照 simple-v1 | 36 | 2 | 32 | 2（2） | 5.6% | 5.9% | 27.7 | 14.8 | 26.3 |

平均层数、战斗数、终局牌组只算走到死亡或通关的局（通关 = 49 层）。与对照的配对层数差（去掉任一方中止的种子）：`Balanced` +5.6（33 对，多 / 少 14 / 11）、`GreedyElite` +4.3（30 对，16 / 8）、`ThinDeck` -0.2（34 对）、`EpsilonExplore` +2.9（32 对）；每对差的标准差 17 层左右。

### 4.2 死亡位置（局数）

| 策略 | 第1幕 普通 | 第1幕 精英 | 第1幕 首领 | 第2幕 事件 | 第2幕 普通 | 第2幕 精英 | 第2幕 首领 | 第3幕 普通 | 第3幕 精英 | 第3幕 首领 |
|---|---|---|---|---|---|---|---|---|---|---|
| Balanced | 2 | 5 | 3 | 0 | 1 | 2 | 5 | 2 | 3 | 5 |
| GreedyElite | 1 | 7 | 1 | 0 | 2 | 4 | 1 | 1 | 2 | 5 |
| ThinDeck | 2 | 7 | 8 | 0 | 1 | 2 | 5 | 1 | 1 | 6 |
| EpsilonExplore | 4 | 4 | 7 | 0 | 1 | 1 | 4 | 2 | 2 | 6 |
| 对照 simple-v1 | 1 | 6 | 3 | 1 | 3 | 6 | 8 | 0 | 0 | 4 |

四种启发式策略都没有死在事件里（事件护栏过滤了 23 个会致死或致残的选项）；对照死在事件 1 局。

### 4.3 按策略 × 角色

| 策略 | 角色 | 局数 | 通关 | 死亡 | 中止（其中路线回放对不上） | 通关率 | 平均层数 | 平均战斗数 | 终局牌组 |
|---|---|---|---|---|---|---|---|---|---|
| Balanced | IRONCLAD | 6 | 0 | 6 | 0（0） | 0.0% | 22.33 | 11.17 | 26.5 |
| Balanced | SILENT | 6 | 1 | 5 | 0（0） | 16.7% | 29.5 | 14.5 | 26.5 |
| Balanced | DEFECT | 6 | 0 | 6 | 0（0） | 0.0% | 24.0 | 12.33 | 24.67 |
| Balanced | REGENT | 6 | 0 | 4 | 2（1） | 0.0% | 47.0 | 23.5 | 30.25 |
| Balanced | NECROBINDER | 6 | 3 | 3 | 0（0） | 50.0% | 34.83 | 16.67 | 25.67 |
| Balanced | FOOL | 6 | 2 | 4 | 0（0） | 33.3% | 44.33 | 20.0 | 34.17 |
| GreedyElite | IRONCLAD | 6 | 2 | 3 | 1（1） | 33.3% | 40.8 | 20.6 | 47.4 |
| GreedyElite | SILENT | 6 | 0 | 6 | 0（0） | 0.0% | 30.17 | 14.67 | 28.5 |
| GreedyElite | DEFECT | 6 | 1 | 4 | 1（1） | 16.7% | 28.4 | 15.6 | 26.4 |
| GreedyElite | REGENT | 6 | 1 | 3 | 2（1） | 16.7% | 22.25 | 11.5 | 22.5 |
| GreedyElite | NECROBINDER | 6 | 1 | 5 | 0（0） | 16.7% | 29.5 | 14.33 | 27.5 |
| GreedyElite | FOOL | 6 | 3 | 3 | 0（0） | 50.0% | 43.33 | 22.33 | 37.33 |
| ThinDeck | IRONCLAD | 6 | 0 | 6 | 0（0） | 0.0% | 22.67 | 10.67 | 19.33 |
| ThinDeck | SILENT | 6 | 0 | 6 | 0（0） | 0.0% | 18.0 | 9.5 | 18.5 |
| ThinDeck | DEFECT | 6 | 0 | 6 | 0（0） | 0.0% | 28.0 | 13.5 | 20.67 |
| ThinDeck | REGENT | 6 | 1 | 4 | 1（1） | 16.7% | 31.8 | 16.0 | 18.4 |
| ThinDeck | NECROBINDER | 6 | 0 | 6 | 0（0） | 0.0% | 23.0 | 11.17 | 16.0 |
| ThinDeck | FOOL | 6 | 1 | 5 | 0（0） | 16.7% | 40.17 | 17.67 | 18.67 |
| EpsilonExplore | IRONCLAD | 6 | 1 | 5 | 0（0） | 16.7% | 28.83 | 15.17 | 29.0 |
| EpsilonExplore | SILENT | 6 | 0 | 5 | 1（1） | 0.0% | 32.6 | 15.8 | 27.6 |
| EpsilonExplore | DEFECT | 6 | 0 | 6 | 0（0） | 0.0% | 17.0 | 9.33 | 22.0 |
| EpsilonExplore | REGENT | 6 | 1 | 5 | 0（0） | 16.7% | 29.0 | 16.0 | 25.33 |
| EpsilonExplore | NECROBINDER | 6 | 1 | 5 | 0（0） | 16.7% | 27.33 | 12.83 | 21.5 |
| EpsilonExplore | FOOL | 6 | 0 | 5 | 1（1） | 0.0% | 45.2 | 22.6 | 30.8 |
| 对照 simple-v1 | IRONCLAD | 6 | 1 | 4 | 1（1） | 16.7% | 30.0 | 16.6 | 27.6 |
| 对照 simple-v1 | SILENT | 6 | 0 | 6 | 0（0） | 0.0% | 27.67 | 15.0 | 28.17 |
| 对照 simple-v1 | DEFECT | 6 | 0 | 6 | 0（0） | 0.0% | 30.0 | 16.0 | 29.83 |
| 对照 simple-v1 | REGENT | 6 | 0 | 5 | 1（1） | 0.0% | 28.8 | 14.6 | 24.2 |
| 对照 simple-v1 | NECROBINDER | 6 | 1 | 5 | 0（0） | 16.7% | 21.83 | 12.67 | 22.83 |
| 对照 simple-v1 | FOOL | 6 | 0 | 6 | 0（0） | 0.0% | 28.33 | 14.33 | 25.0 |

### 4.4 被中止的局

| 种子 | 策略 | 层 | 原因 |
|---|---|---|---|
| M0-SILENT-01 | EpsilonExplore | 37 | 路线回放对不上（DEVOTED_SCULPTOR_WEAK，局外步 187） |
| M0-FOOL-01 | EpsilonExplore | 44 | 路线回放对不上（MECHA_KNIGHT_ELITE，局外步 207） |
| M0-REGENT-03 | Balanced | 49 | 地图界面没有合法动作（局外步 196；第 7 节问题 1） |
| M0-REGENT-03 | GreedyElite | 49 | 同上（局外步 194） |
| M0-IRONCLAD-04 | GreedyElite | 39 | 路线回放对不上（TURRET_OPERATOR_WEAK，局外步 172） |
| M0-DEFECT-05 | GreedyElite | 44 | 路线回放对不上（KNIGHTS_ELITE，局外步 191） |
| M0-REGENT-05 | Balanced | 43 | 路线回放对不上（SOUL_NEXUS_ELITE，局外步 192） |
| M0-REGENT-05 | ThinDeck | 43 | 路线回放对不上（CONSTRUCT_MENAGERIE_NORMAL，局外步 191） |
| M0-REGENT-06 | GreedyElite | 45 | 路线回放对不上（MECHA_KNIGHT_ELITE，局外步 236） |
| M0-IRONCLAD-03 | 对照 | 39 | 路线回放对不上（SCROLLS_OF_BITING_WEAK，局外步 179） |
| M0-REGENT-05 | 对照 | 40 | 路线回放对不上（SOUL_NEXUS_ELITE，局外步 190） |

路线回放对不上合计 9 / 180（5.0%），全部在第三幕（37~45 层），单个策略最高 3 / 36。

### 4.5 兜底与扰动计数（四种策略合计）

`other_reward:special_card`（奖励组里的特殊卡牌奖励，按「其它」最后领）107；`event_guard:filtered` 23；`select_in_combat`（开战选牌）16；`select_generic`（`FromDeckGeneric` 按负面 3 次、`FromSimpleGrid` 按正面 5 次，靠 `prompt` 判断）8；`shell_workaround:event_option` 4。**没有出现**：未知界面、未知地图房型、事件 peek 失败、事件步数上限、通用防死循环、目录缺字段、休息处其它选项、奖励组强制再开卡牌奖励。`EpsilonExplore` 扰动：卡牌奖励 154、地图 106、休息处 54、事件 48、丢药水 36、选牌 21（36 局）。

## 5. 经验分（没有做评测）

任务第 4 条的条件是四种策略都低于两成；`GreedyElite` 22.2%（8 / 36）不满足，所以没有用另一批种子（`M0B-*`）重跑。要说明的是这个判定落在噪声里（36 局的区间很宽），如果协调者认为应该做，脚本已经就绪：

```bash
python3 -m laplace.eval.empirical_prior ../target/m0/full --out ../target/m0/card_empirical_prior.json --catalog <目录文件>
python3 -m laplace.eval.baseline --out ../target/m0/emp --prefix M0B --seeds 1-10 --policies Balanced --empirical ../target/m0/card_empirical_prior.json
```

做法（`eval/empirical_prior.py`）：只用走到死亡或通关的局；每局取终局牌组里出现的牌（一局多张算一次）；`s_c = n_c / (n_c + k) · (持有 c 的局的平均层数 − 总体平均)`，`k = 8`；**补充**：终局牌组有「活得越久拿的牌越多」的偏差，所以再减去非基础 / 非诅咒牌按次数加权的平均 `s_c`；每层折 0.2 分、截断 ±2。在本批 135 局（去掉对照）上试生成过：407 种牌，均值 30.5 层。没有拿它跑任何评测。

## 6. 存档目录比对

每批经 `guard.Guard`：拉起前 `pgrep -x "Slay the Spire 2"` 无进程；前后比对存档目录 5308 项、mods 目录 503 项、模组 / Sentry 用户目录 75 项。

| 批次 | 结果 |
|---|---|
| 探针（取样本与目录）、冒烟 2 局、试水 30 局、正式补跑 92 局、`DENSE_VEGETATION` 重跑 4 局、对照 36 局、恐惧 18 局、确定性重跑 5 局 | 三项全部无差异 |
| 正式第一批（53 局）与被污染的补跑（44 局） | 这两批是我用任务停止中断的，`Guard` 的退出比对没有执行。补做：只读地查三处目录里修改时间晚于本轮开始（19:30）的条目，**0 项** |

外壳日志里的 `[write-guard] 拦截 SaveManager.SaveProgressFile` 是外壳自己的写盘兜底拦截（只写内存），符合预期。

## 7. 外壳侧发现的问题（没有改外壳）

1. **`BATTLEWORN_DUMMY` 事件战之后不再打战斗，且状态跨 `reset` 泄漏**（实测，可复现）。`M0-REGENT-03` 用 `Balanced`（局外步 168，第 37 层）或 `GreedyElite`（局外步 168，第 37 层）选 `BATTLEWORN_DUMMY.pages.INITIAL.options.SETTING_1` 之后，事件战没有出现，直接回到地图；此后普通 / 精英 / 首领房都不打战斗，直到第三幕第二首领格（局外步 196 / 194）出现「地图界面、没有合法动作」。两局之前都在第三幕开头的先古事件拿了 `CHOICES_PARADOX`（开战时弹选牌，`card_select inCombat:true`），疑与开战选牌挂起没有清掉有关（推断）。**更严重的是同一外壳进程里此后每一局都不打战斗**（`reset` 后约 0.3 s 走到第 17 层卡住，37 局都如此）；换新进程正常。策略侧绕不过去；驱动侧的应对是「非正常结束的局之后换新进程」。三次运行都在同一步出现，复现材料在 `target/m0/full/heur3/logs/REGENT-M0-REGENT-03-Standard-A10-*.macro.jsonl`（不入库）。
2. **`DENSE_VEGETATION` 的 `REST` 选项抛 `NullReferenceException`**（`DenseVegetation.Rest()`，经 `TaskHelper.LogTaskExceptions` 记录）。异常是延后记录的，所以选这一项的那一步不报错、**下一步**（`reward:proceed`）才因 `[ERROR]` 中止；`peek` 试走这一项也看不出来（`peek` 结果没有 `aborted`）。复现：`M0-IRONCLAD-04` 第 4 层（局外步 16），四种策略都中招。推断是事件逻辑里的界面调用没被 `EventUiStub` 置空。策略侧绕过：有别的选项时不选这一项（`SHELL_BROKEN_EVENT_OPTIONS`，计数 `shell_workaround:event_option`）。
3. **路线回放对不上**（`route_replay_mismatch`，已知，另一任务在修）：本轮 10 局（标准 9、恐惧 1），全部 `hpLost mismatch`、全部第三幕或深处，种子与步号见第 4.4 节。
4. `peek event_options` 的结果里，停在选牌界面的项只给 `pendingLegal`，没有选牌上下文（来源方法、最少 / 最多），策略无法区分「删一张」与「加一张」，只能按 0 分处理。建议外壳在 peek 结果里带上 `screen` 内容（小）。

## 8. 恐惧模式对照（`Balanced`，6 角色 × 3 种子 `M0D-<角色>-01..03`）

0 / 18 通关；平均走到 24.9 层、11.6 场战斗、终局牌组 26.5 张；1 局（`M0D-REGENT-03`，44 层）路线回放对不上中止。死亡：第一幕 7 局（普通 2、精英 1、首领 4）、第二幕 7 局（普通 3、精英 4）、第三幕 3 局（普通 2、精英 1）。走到第三幕的：IRONCLAD-01（42）、DEFECT-01（38）、FOOL-01（42）。同一套规则在进阶 10 上平均 32.9 层，恐惧下少约 8 层，死在普通战的比例明显高（7 / 17 对 5 / 28）。规格本身是按进阶 10 写的，没有为恐惧调参数。

## 9. 没有验证的东西与最不确定的判断

- 全部是离线宿主；没有任何实机或联机验证。
- **样本量**：每个策略 36 局、每格（策略 × 角色）6 局；策略之间与角色之间的差异基本都在噪声里，「`GreedyElite` 最好、`ThinDeck` 最差」只是这批种子上的结果。是否触发经验分那一步，取决于 22.2% 与 20% 的差，也在噪声里。
- 种子数从 10 减到 6（估时超过 60 分钟），没有跑 `M0-*-07..10`。
- 规格里「`ThinDeck` 始终第一优先删牌」我理解为「没有牌组大小条件」，仍要求牌组里有诅咒或基础牌；「首领前回血阈值」按「当前格的子节点含首领」判断；地图 DP 带路线上的精英计数；这三处是解读。
- 事件里停在选牌界面的项按 0 分（第 7 节第 4 条），可能低估「删牌」类选项、高估不了什么。
- 事件打分不惩罚「加入大量非诅咒牌」（规格公式如此）：试跑里见过 `REFLECTIONS.SHATTER` 让牌组从 28 张翻到 57 张。
- `EpsilonExplore` 的扰动作用点与开战选牌的处理是我定的（规格只给了扰动率）。
- 单局耗时：首领战偶尔要 500 s 量级；电池供电、同机有别的任务，吞吐数字只当量级。
- 静态目录 `vars` 为空不影响本轮（粗评分不用基础数值）。

