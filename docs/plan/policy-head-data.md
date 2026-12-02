# 局外动作策略头：训练样本格式（v1 数据）

抽取模块 `python/laplace/data/policy_dataset.py`（纯标准库）。规格来源：设计方 q16 回复第二节（6 类决策界面、同种子分歧点、
组内去重、分层终局回报）。本文是接手训练的实现方的依据。

```
cd python
python3 -m laplace.data.policy_dataset --out ../target/policy/<名字> [--character DEFECT] [--workers 6] \
    [--with-obs] [--div-scope beam:] [--gold-bucket 25] [--hp-bucket 0.1] DIR [DIR ...]
```

DIR 可以是束搜索批（任意深度有 `Standard|Dread/<角色>/<种子>/summary.json` 与 `best_trajectory.macro.jsonl`）或贪心采集批
（目录下有 `index.jsonl`，日志路径相对它）；递归查找，可以混给。束搜索的来源名是 `Standard` 之上第一个不是 `gN` 分片的目录名
（`knobs/<组>/gN/Standard/...` → `beam:<组>`）；贪心是 `greedy:<策略名>`（含 `@扰动概率`）。

## 1. 原始日志格式（实测）

束搜索的 `best_trajectory.macro.jsonl` 与贪心批的 `<角色>-<种子>-<模式>-A10-<策略>.macro.jsonl` 格式相同（同一个宿主 runner 写的）：
第一行 `kind=start`（含 `seed`、`reset`），中间每步一行 `kind=step`，最后一行 `kind=end`。

step 行字段：`step`、`screen`（界面类别）、`act`、`floor`、`observation`（完整观测：`run` / `player` / `map` / `screen` …）、
`legal_actions`（合法动作列表）、`action`（所选动作的原始键，等于某个 `legal_actions[i].key`）、`extra`、`peek_used`、`peek`
（事件界面的试走结果，束搜索与贪心都有）、`combat_log_id`、`ms`。

end 行：`won`、`final_hp`、`final_max_hp`、`death_floor`、`end.floor`、`end.victory` 等。战斗日志（`*.combat.jsonl`）每场一行，
束搜索有 `end_enemy_hp_ratio`；**贪心批（greedy-full）的战斗日志没有这个字段**（采集早于加字段），回报里按 0 算并计数。

界面与合法动作（每类动作的字段；原始 `key` 里带位置下标，不能直接当跨轨迹的动作标识）：

| 界面 `screen` | `observation.screen` 字段 | 动作 `kind` 与字段 |
|---|---|---|
| card_reward | cards[]（牌对象）, alternatives | `card_reward_pick` {index, card, upgrades}；`card_reward_alt` {option: Skip, after} |
| map | travelable[] {col,row,type} | `map` {col, row, pointType} |
| rest_site | options[] {id, enabled} | `rest` {option, optionId: HEAL/SMITH/LIFT/DIG/…}；`rest_leave` |
| shop | shop[] {entry, cost, kind, card/relic/potion…} | `shop_buy` {entry, entryKind: card/relic/potion/card_removal, item, cost}；`shop_leave` |
| fake_merchant | shop[] | `fake_merchant_buy` {entry, item, cost}（没有 entryKind）；`fake_merchant_leave` |
| event | event, options[] {index, textKey, locked, proceed} | `event` {event, option, textKey, proceed} |
| card_select | options[]（牌对象）, context {kind: FromDeckForUpgrade/Removal/Transformation/Enchantment/SimpleGrid…}, min, max, chosen, inCombat | `card_select_pick` / `card_select_add` {index, card}；`card_select_none`；`card_select_confirm` {count} |
| rewards | rewards[] | `reward_take` {index, rewardKind}；`reward_proceed`；`potion_discard` {slot, potion} |
| combat | encounter, roomType | `combat` {cmd: solve_combat} |
| treasure | relics | `treasure_open` / `treasure_pick` {index, relic} / `treasure_skip` |
| crystal_sphere | hiddenGrid, tool | `crystal_tool` / `crystal_click` {x, y} |
| choose_bundle | bundles, canSkip | `bundle_pick` {index, cards} |

### 扰动步有没有记下

**没有直接记下。** 贪心日志的 `extra` 只有 `{"policy": 策略名}`，没有「这一步是随机选的」标记；`policy_tags` 也没有。
但能离线精确重算：扰动门是无状态的 `u01(种子, 观测步号, 用途) < eps`（`policies/heuristic.py`，用途 map / card_reward / rest /
event / potion_discard），扰动选哪一个是 `u01(种子, 步号, 用途:pick) × 候选数`。抽取时对 map / card_reward / rest_site 按策略代码的
前置条件重建候选池，event 用日志里记录的试走结果重建「安全 / 更安全」池，算出扰动门是否打开、打开时扰动会选哪个：
门没开 → `perturbed = false`；门开了且与实际动作一致 → `true`；门开了但对不上（前置分支提前返回、事件步数上限等）→ `null`。
商店、选牌界面没有扰动分支 → `false`；束搜索 → `false`（非分叉界面走 Balanced，扰动率 0）。rewards 界面的药水丢弃扰动不在 6 类里，不管。

## 2. 过滤

只保留 `card_reward`、`map`、`rest_site`、`shop` 与 `fake_merchant`（`screen_class` 合并为 `shop`）、`event`、`card_select`（仅
`inCombat == false`）。规范化后合法动作 ≤ 1 的步丢弃（同一界面里语义相同的动作合并后再数，例如牌组里两张一样的打击算一个）。
`stats.json` 的 `filter_counts` 记 `keep:<界面>`、`drop_single:<界面>`、`drop_screen:<界面>`、`drop_in_combat:card_select`。

## 3. 动作规范化

每个合法动作给一个规范化键（不含位置下标）和结构化字段 `legal_fields[i]`（`cat` = 原始动作 kind，其余见下）：

| 动作 | 规范化键 | 字段 |
|---|---|---|
| card_reward_pick | `card_reward:pick:<牌身份>` | card, upgrades, ench |
| card_reward_alt | `card_reward:alt:Skip` | option |
| map | `map:<col>,<row>:<房型>` | col, row, room |
| rest | `rest:<optionId>` | option |
| rest_leave / shop_leave / fake_merchant_leave | `rest:leave` / `shop:leave` | |
| shop_buy / fake_merchant_buy | `shop:buy:<entryKind>:<物品>:<价格>`（牌用牌身份；假商人 entryKind 记 relic） | entry_kind, item, cost |
| event | `event:<事件 id>:<textKey>` | event, text_key, proceed, option |
| card_select_pick / add | `card_select:pick|add:<context.kind>:<牌身份>` | card, upgrades, context |
| card_select_none / confirm | `card_select:none` / `card_select:confirm:<count>` | count |

牌身份 = `<id>+<升级次数>`，带附魔再加 `#<附魔 id>x<层数>`。规范化后列表去重、保持首次出现次序；`chosen` 是所选动作在规范化列表里的下标。

## 4. 产物

- `samples.jsonl.gz`：每个保留的决策步一条——`seed`、`source`、`traj`（来源|run_id|日志路径摘要）、`step`、`line`（在宏观日志里的行号，
  配合 `trajectories.jsonl` 的 `root` + `macro` 回查完整观测）、`act`、`floor`、`screen`、`screen_class`、`legal`（规范化键）、
  `legal_fields`、`chosen`、`chosen_raw`（原始键）、`won`、`final_floor`、`R`、`perturbed`（true / false / null）、
  `sig`（四档签名的 16 位摘要）、`state`（精简状态：hp、max_hp、gold、deck（牌身份排序）、relics、potions、map_current、
  card_select 的 context、event id）、`dedup_n` / `dedup_weight`。`--with-obs` 时另带完整 `observation`（体积大很多）。
- `trajectories.jsonl`：每条轨迹一条——traj、source、source_kind、seed、won、final_floor、final_hp、final_max_hp、enemy_hp_ratio、
  enemy_hp_ratio_missing、R、macro（相对 root 的路径）、root（下标，对应 `stats.json` 的 `roots`）、steps_kept。
- `divergences.jsonl.gz`：分歧点，`sig_level` 区分档位；`options` = {规范化动作: [{traj, R, won, step}]}，`has_win_and_loss`。
- `pairs.jsonl.gz`：分歧点上两两不同动作的轨迹对，`pos` 是回报高的一方（同分按轨迹标识定序），`win_vs_loss`、`tie`。
- `stats.json`：各来源局数 / 胜局 / 样本数、各界面步数与平均候选数、动作类别词表与次数、过滤计数、扰动标记分布、
  分歧点各档统计（点数、种子数、一胜一负点数、成对数、按界面 / 按幕分布、每颗种子最早分歧层的分布）。`roots` 是本机输入路径（产物不入库）。

## 5. 口径

- **回报** R：通关 1.0 + 0.05 × 终局生命 / 最大生命；战败 0.50 × 终局层 / 49 − 0.10 × clip(最后一场战斗的 `end_enemy_hp_ratio`, 0, 1)，
  取不到记 0 并计入 `enemy_hp_ratio_missing`。终局层取 end 行的 `end.floor`。
- **状态签名**：精确档 `exact` = 幕、层、界面类别、牌组多重集（牌身份）、遗物集合、药水槽、金币、当前与最大生命、地图当前格；
  `gold` = 金币按 25 一档；`gold_hp` = 再加生命按比例 0.1 一档；`gold_hp_nopot` = 再忽略药水（档宽可用参数改）。
- **分歧点**：同一颗种子、同档签名、同一规范化合法动作列表，不同轨迹选了不同动作。同一条轨迹在同一签名上出现多次只取第一次。
  种子不同的来源之间天然配不上（贪心是 LHA 种子，束搜索九组是 LKD 种子）。
- **去重权重**：同一颗种子内（精确签名, 合法动作列表, 所选动作）完全相同的样本合并成一份，每条 `dedup_weight = 1 / 条数`。
- **最早分歧层**：每颗种子所有分歧点里最小的层。

## 6. 已知缺口

- 束搜索批只有最终分支一条轨迹（`best_trajectory`）；被剪掉的兄弟分支的完整观测没有落盘，分歧点只来自不同开关组之间。
- 贪心批战斗日志没有 `end_enemy_hp_ratio`，战败局的残血项全按 0。
- 扰动标记是离线重算的；`null` 表示门开了但重算的选择对不上，训练时建议当作扰动步丢掉。
- 样本只带精简状态；要喂 MacroOracleNet 的编码器需要完整观测，用 `--with-obs` 或按 `root` + `macro` + `line` 回查。
- 事件规范化键用 `textKey`；同一事件同一页面的选项文本键唯一，但不同页面的「继续」类选项可能同键（属于不同状态，不影响分歧点）。

## 7. 现有数据的第一遍统计（2026-12-02，故障机器人）

输入：束搜索 `knobs-partial/knobs/<九组>`、`beam4-defect2`、`beam4-defect2-fix`，贪心 `greedy-full`（只取故障机器人）。
单机 6 进程约 20 秒。

- 局数 / 决策样本：九组 1317 局（各 140~166 局）/ 95358 步；beam4-defect2 394 局 / 28126 步；beam4-defect2-fix 362 局 / 25825 步；
  贪心 4 个策略 414 局 / 21848 步。合计 2487 局、171157 步，精确签名去重后 108076 组。
- 各界面保留步数与平均候选数：card_reward 54581 / 4.05，map 39388 / 2.28，event 24156 / 2.44，card_select 19953 / 12.6，
  rest_site 18443 / 2.14，shop（含假商人 2247）14636 / 9.3。
- 丢弃：map 只有一个去处 69473 步、rest_site 只剩离开 18453 步、event 单选 4610、card_select 战斗内 2683 / 单选 1813、
  商店单选 2207；非决策界面 rewards 197195、combat 55221、treasure 16128、crystal_sphere 1128、choose_bundle 173。
- 动作类别词表（原始 kind）：card_reward_pick、card_reward_alt、map、rest、rest_leave、shop_buy、shop_leave、fake_merchant_buy、
  fake_merchant_leave、event、card_select_pick、card_select_add、card_select_none、card_select_confirm。
- 扰动标记：只有 EpsilonExplore（eps 0.25）有扰动步，5529 步里 true 1098、false 4429、null 2（门开了 1100 次，重算的选择对上 1098 次）；
  Balanced / GreedyElite / ThinDeck 的 eps 为 0，全 false。
- 残血字段：beam4-defect2 / -fix 与贪心批的战败局都取不到 `end_enemy_hp_ratio`（共 852 局，按 0 算）；九组的战败局都取到了。
- 九组（167 颗种子，137 颗九组共有，其中 104 颗有胜有负）上的分歧点：

| 签名档 | 分歧点 | 覆盖种子 | 一胜一负的点 | 覆盖种子 | 成对样本 | 其中胜对负 |
|---|---|---|---|---|---|---|
| exact | 847 | 156 | 420 | 112 | 4664 | 1500 |
| gold（25 一档） | 847 | 156 | 420 | 112 | 4664 | 1500 |
| gold_hp（再加生命 0.1 一档） | 849 | 156 | 422 | 112 | 4673 | 1508 |
| gold_hp_nopot（再忽略药水） | 851 | 156 | 423 | 112 | 4678 | 1509 |

  放宽几乎不加点：各组一旦分开，牌组 / 遗物就不同了，金币、生命、药水的放宽救不回来。104 颗有胜有负的共有种子全部至少有一个一胜一负的分歧点。
  精确档按界面：card_reward 356、event 175、rest_site 149、map 145、shop 22；按幕：第 1 幕 612、第 2 幕 209、第 3 幕 26。
  一胜一负的点按界面：card_reward 160、event 120、map 70、rest_site 64、shop 6；按幕 342 / 75 / 3。
  每颗种子最早分歧层：第 1 层 78 颗（先古之民事件）、第 2 层 23、第 3 层 19、第 4 层 11、第 5~8 层 17、第 11~30 层 8。
- base 与 dedupT 两组的轨迹逐局相同（去重平局在这批种子上没起作用），它们之间不产生分歧点，但在去重权重里会互相合并。
