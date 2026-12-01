# 整局束搜索 v0 的规格（`macro-beam v0`）（2026-12-01）

路线见 `route-search-first.md`：先做一个不带神经网络的轻量整局束搜索，用它取代原方案里的一步前瞻老师。本文是设计方（Gemini）按外壳的真实协议（`host/protocol.md`）写的规格原文，前面是协调者的说明。实现放在 `python/laplace/search/`。

## 协调者的说明

- **状态**：规格已定，实现待做。规格里的通关率、每局真解场数、耗时都是设计方的估计，没有数据支撑；判定线（100 颗进阶 10 留出种子上，束宽 6 相对最强的单个贪心启发式配对净胜 15 个百分点以上、绝对通关率 30% 以上）先当目标，实际结果出来后按 `route-search-first.md` 的止损线处理。
- **实现时以外壳的实际行为为准**。规格说动作键、界面名、观测字段都对照过协议文档，但下面几处是它自己标出、需要实现者先核对的：
  1. 一个没有 `reset` 过的外壳进程直接载入别的进程导出的快照后，`solve_combat` 是否照常返回完整的战斗日志条目。
  2. 关掉「观测里带整份存档」后，每步往返的数据量是否可接受；同战缓存的键能否直接用外壳侧的根状态指纹。
  3. 不同分支经过换幕时，层号（离开房间的次数）是否仍然对齐；规格建议按层号对齐。
  4. `solve_combat` 的响应里是否带回可执行的路线；没有就要加。
- **需要外壳新增的两项能力**（规格第 7 节）由实现束搜索的任务一并做：`solve_combat` 接受一条已解出的路线直接回放（同一场战斗在不同后续分支里不必重解）；战斗日志顶层补上领域字段。
- **粗估值与小生境配额里的权重都是人定的初值**，不针对验收种子调；要改就换一批种子验证。
- **确定性是硬要求**：同种子、同参数两次运行，逐层的幸存与淘汰、估值、最终轨迹完全相同。

## 规格原文

> 目标：不依赖神经网络，仅用 Python 标准库驱动多进程 `laplace-host` 与 `laplace-kernel`，通过按层束搜索产出首批高通关率 A10 / Dread 成绩、覆盖第 3 幕与双首领的战斗语料，以及同种子「幸存 vs 淘汰」配对局外轨迹。

---

### 1. 模块位置与运行约束

- 位置：`python/laplace/search/`（`beam.py`、`scoring.py`、`expand.py`、`cache.py`、`cli.py`），**仅用 Python 标准库**。
- 宿主连接：启动 `W` 个长驻 `Shell` 进程（`W` 缺省 6；每进程 1 个常驻 Rust 句柄，`dop = 1`；`reset` 传 `include_save=False` 减少传输体积，需要跨进程分支时由 `snapshot(export=True)` 导出 `data`）。
- 必须处于 `laplace.host_client.guard.Guard` 保护下运行（游戏本体运行时拒绝启动、前后比对存档目录）。

---

### 2. 束节点定义、层推进与调度

#### 2.1 束节点（`BeamNode`）与层对齐
- **合法锚点**：每个束节点**严格停在 `screen == "map"`**（离开房间后的地图边界），因为 `snapshot` 仅在 `map` 界面合法。
- **层号 `depth`**：从 `0` 开始，每完成一次「选地图格 `map:<c>,<r>` → 走完该房间（含战后奖励或换幕先古之民事件）→ 回到 `screen == "map"`（或抵达 `game_over`）」记 `depth += 1`。
- **Layer 0（开局先古之民 / Neow 展开）**：`reset` 落在开局 `event` 界面，不能直接拍快照。对 `event` 白名单筛出的前 `k ≤ 3` 个安全选项，分别执行 `reset(同一 seed/character/game_mode) → 选第 i 项 → 走完至首次 screen == "map" → snapshot(export=True)`，形成 `depth = 0` 初始束（`depth = 0` 同样过一次去重与截断）。

#### 2.2 按层同步并发调度（100% 确定性）

```python
# 伪代码：主进程按层同步波次（ThreadPoolExecutor(max_workers=W)，每线程独占 1 个长驻 Shell）
beam = init_layer0_neow(pool, seed, character, game_mode, B)
combat_cache = {}   # 仅在层末主线程写入，保证不依赖并发完成次序

for depth in range(MAX_DEPTH):   # 保护上限 70
    if not beam:
        break
    # 1. 为本层每个束节点在 map 界面确定性生成待展开的地图动作
    #    每个节点只调 1 次 peek([{"kind": "nodes", "combat_rewards": False}]) 获取全部可达格真实房型
    tasks = []
    for parent_rank, node in enumerate(beam):
        map_actions = select_map_branches(node, peek_nodes[node.id], budget_state)
        for act_rank, map_key in enumerate(map_actions):
            tasks.append((parent_rank, act_rank, node, map_key))

    # 2. 并发派发给 W 个长驻 Shell 进程展开单房（每个任务内部可能产出 1~3 个子 BeamNode）
    #    Worker 只读 combat_cache 快照（只读不写），返回 (task_idx, children, combat_logs, new_cache_entries)
    results = pool.map_deterministic(expand_one_room, tasks, readonly_cache=combat_cache)

    # 3. 严格按 task_idx（即 (parent_rank, act_rank, in_room_order)）归并结果
    raw_children, terminal_wins, died_or_aborted = [], [], []
    for task_idx in range(len(tasks)):
        res = results[task_idx]
        merge_cache_deterministic(combat_cache, res.new_cache_entries)
        update_budget(res.new_combats_solved)
        for ch in res.children:
            if ch.won:
                terminal_wins.append(ch)
            elif ch.dead or ch.aborted:
                died_or_aborted.append(ch)
            else:
                raw_children.append(ch)

    # 4. 去重 → 粗估值 → 小生境截断至 B_cur，写本层 layers.jsonl
    deduped, dedup_pruned = deduplicate(raw_children)
    survivors, beam_pruned = select_by_niches(deduped, B_cur, game_mode)
    log_layer(depth, survivors, beam_pruned + dedup_pruned + died_or_aborted)

    if terminal_wins:
        # 已有通关分支：可立即结束（若还有同层幸存者，只在本层收完后取最高分通关者）
        return pick_best_winner(terminal_wins)
    beam = survivors
```

#### 2.3 房内多步展开（`expand_one_room`）
在单个 Worker 进程内完成，避免跨进程传递房内中间状态：
1. `restore(data=parent.snapshot_data)`；顺手 `snapshot(slot=0)` 存进本进程槽位 0（之后房内重试前缀直接 `restore(slot=0)`，耗时 ~5 ms）。
2. 维护一个小型待探索前缀队列 `queue = [[map_key]]`（BFS/DFS，上限产出 `max_room_children = 3` 个叶节点）：
   - 弹出一个动作前缀 `prefix`：从槽位 0 `restore(slot=0)` 并依次重放 `prefix`（战斗动作走 `solve_combat`）；
   - 继续向前推进：
     - 遇到**白名单分叉界面**且本房总分支未超上限：将白名单给出的候选动作 `[a_1, ..., a_m]` 里第 1 项继续走下去，其余 `[a_2, ..., a_m]` 拼成 `cur_prefix + [a_j]` 压回 `queue`；
     - 遇到**非分叉界面**或已达分叉上限：按确定性启发式走单一最优动作；
     - 遇到 `screen == "combat"`：按第 4 节档位调 `solve_combat`（若命中 `cached_route` 则走缓存回放，见第 7 节）；
     - 抵达 `screen == "map"`：调 `snapshot(export=True)` 打包子 `BeamNode`（保存 `data` 与摘要），结束该分支；
     - 抵达 `game_over` / `aborted`：记录终局状态，结束该分支。
3. 释放本进程槽位 `drop(slot=0)`。

---

### 3. 界面分支白名单、粗估值与小生境配额

#### 3.1 各界面分支展开白名单（对应 `docs/host/protocol.md` §4.2）

| `screen` | 是否分叉 | 白名单展开规则（确定性排序，同分取 `legal_actions` 下标小者） | 单界面上限 |
|---|---|---|---:|
| `map` | **是** | 先 `peek([{"kind":"nodes","combat_rewards":False}])`；① 路线 DP 最高分格；② 房型不同的次高分格（优先 `Elite` / `Shop` / `RestSite`）；`B=6` 且可达 ≥3 格时再加 ③ 剩余不同房型最高分格 | `B=4`: 2<br>`B=6`: 3 |
| `card_reward` | **是** | 按 `card_val` 取前 2 张 `card_reward:pick:*` + `card_reward:alt:Skip`（若合法）¹ | 3（无缓存降级见注¹） |
| `rest_site` | **是** | 同时扩 `rest:*:HEAL`（仅当 `hp/maxHp < 0.85`）与 `rest:*:SMITH`（有可升级牌）；若含特殊遗物项（挖宝/删牌）且 `hp/maxHp ≥ 0.85` 则与 `SMITH` 组成 2 支；选完自动 `rest:leave` | 2 |
| `shop` / `fake_merchant` | **是** | 拆为 2 条宏策略串行买完再 `leave`：① 遗物/高分卡/急需药水优先；② 优先 `card_removal`（买得起且含诅咒/基础牌）否则留钱直接 `leave` | 2 |
| `event` | **是** | 先 `peek([{"kind":"event_options"}])`，过滤导致 `hp ≤ 0` 的自杀项；按即期事件分取前 2 支（Neow 开局取前 3 支）；同一事件后续页不再分叉、贪心走完 | 2（Neow: 3） |
| `choose_bundle` | **是** | 按包内 `sum(card_val)` 取前 2 包（或第 1 包 + `bundle:skip` 若合法） | 2 |
| `card_select` | 仅开战 | `screen.inCombat == True`（如知识恶魔领域二选一）：扩全部 2 支；局外选牌（升级/删牌/变牌）不分叉，正面按 `card_val` 最高、负面按最低确定性选完并 `confirm` | 开战 2 / 局外 1 |
| `treasure` | 否 | `treasure:open` → `treasure:pick`（有遗物全拿）→ `treasure:leave` | 1 |
| `rewards` | 否 | 固定顺序 `reward:take`：`gold → relic → potion（有空槽）→ card（未跳过的）→ 其他` → `reward:proceed`（不在 `rewards` 层分叉，进入 `card_reward` 才分叉） | 1 |
| `crystal_sphere` | 否 | `crystal:tool:big` → 按距 `(5,5)` 曼哈顿距离最近点击 `crystal:click:<x>,<y>` | 1 |

> ¹ **战斗房后 `card_reward` 降级注**：在实现第 7 节「`cached_route` 复用回放」之前，战斗房后若拆 3 支会导致同场战斗重解 3 次。未加 `cached_route` 时临时规则：普通战 `fast-normal` 最多拆 2 支（`best_card` vs `Skip`）；精英/首领战暂不拆（只选 `card_val` 最高且 `≥ skip_thresh` 否则 `Skip`）。加上 `cached_route` 后一律放开全 3 支。

#### 3.2 单卡粗分与束节点粗估值公式（全部字段对应 `observation` 与 `catalog` v2）

##### 单卡静态粗分 `card_val(c, catalog)`
输入：`c` 来自 `obs["player"]["deck"][i]`（或 `obs["screen"]["cards"][i]`）；`meta = catalog["cards"][c["id"]]`；若 `c["upgrades"] > 0` 则取 `meta["upgrades"][min(c["upgrades"], len)-1]` 的 `cost / keywords / vars`，否则取 `meta` 基础字段。

| 项 | 计算方式 |
|---|---|
| 稀有度基分 | `Rare: +3.0`, `Uncommon: +2.0`, `Common: +1.0`, `Basic: -1.5`, `Curse/Status/Quest: -4.0`（其余 `0.0`） |
| 升级 / 附魔 / 苦难 | `+0.8 * min(c["upgrades"], 3)` + (`0.6` 若 `costChanged == True`) + (`1.0` 若 `c["enchantment"] != None`) − (`1.5` 若 `c["affliction"] != None`) |
| 费用 | `cost=="0": +0.6`, `"1": +0.4`, `"2": +0.1`, `"X": +0.3`, 数值 `≥3`: `-0.4` |
| 关键词 | `keywords` 含 `Innate` `+0.2`；含 `Retain` `+0.3`；含 `Unplayable` 且 `type not in ("Curse","Status")` `-0.5` |
| 动态变量粗密度 | `eff = max(1, int_cost)`：`DamageVar.v / eff ≥ 9` `+0.6`；`BlockVar.v / eff ≥ 8` `+0.6`；`CardsVar.v` `+0.5*min(v,3)`；`EnergyVar.v > 0` `+0.8`；含任意 `PowerVar:*` `+0.5` |

##### 节点基础量与四项评分（仅依赖 `obs` 与 `catalog`）

| 符号 | 字段来源与定义 |
|---|---|
| `act` | `obs["run"]["act"]`（1, 2, 3） |
| `dread` | `obs["run"]["gameMode"] == "Dread"` |
| `hp_frac` | `obs["player"]["hp"] / max(1, obs["player"]["maxHp"])` |
| `n_deck`, `n_curse`, `n_basic` | `obs["player"]["deck"]` 长度；`type in ("Curse","Status")` 张数；`rarity == "Basic"` 张数 |
| `relic_score` | `sum(W_R[catalog["relics"][r["id"]]["rarity"]] for r in obs["player"]["relics"])`，`W_R = {Boss:18, Rare:14, Uncommon:10, Event:10, Ancient:10, Shop:9, Common:7, Starter:0}` |
| `potion_score` | `sum(W_P[catalog["potions"][p]["rarity"]] for p in obs["player"]["potionSlots"] if p)`，`W_P = {Rare:10, Uncommon:7, Common:5}`（`dread` 时整项 `× 1.3`） |
| `deck_score` | `4.0 * mean(vals) + 6.0 * mean(top10(vals)) - 1.8 * max(0, n_deck - [18,23,27][act-1]) - 4.5 * n_curse - 1.2 * n_basic` |
| **生存分 `S_surv`** | `(130.0 if dread else 100.0) * (hp_frac ** 0.7) + 0.6 * obs["player"]["maxHp"] + 1.5 * potion_score` |
| **成长分 `S_scale`** | `1.6 * relic_score + 1.5 * deck_score + 0.08 * obs["player"]["gold"]` |
| **精简分 `S_tempo`** | `2.0 * deck_score - 1.5 * n_deck + 0.12 * obs["player"]["gold"] + 0.8 * potion_score` |
| **综合主分 `S_total`** | Act 1: `0.45*S_surv + 0.40*S_scale + 0.15*S_tempo`<br>Act 2: `0.40*S_surv + 0.45*S_scale + 0.15*S_tempo`<br>Act 3: `0.35*S_surv + 0.50*S_scale + 0.15*S_tempo` |

- **恐惧模式（`dread == True`）附加调整**：
  - 按 `obs["run"]["dominion"]` 微调：若为 `InsatiableDominion`（每回合掉血）或 `QueenDominion`（第 2 回合三重减益），`S_surv` 额外 `+15.0 * (hp_frac ** 0.7)`；若为 `AeonglassDominion` / `SoulFyshDominion`（塞牌），`card_val` 中 `CardsVar`（过牌）权重 `× 1.5`。
  - 其余 10 个领域已通过更高的 `S_surv`（130）与药水权重（`× 1.3`）体现，不再手写单领域特判。

#### 3.3 去重键、同战缓存键与小生境配额

- **束内去重键 `dedup_key`**（碰撞时按 `(hp, gold, S_total, -task_idx)` 保留最优 1 条，其余记 `prune_reason="dedup"`）：
  ```python
  (
      obs["run"]["act"],
      obs["map"]["current"],
      tuple(sorted((c["id"], c["upgrades"], (c["enchantment"]["id"], c["enchantment"]["amount"]) if c["enchantment"] else None, c["affliction"]) for c in obs["player"]["deck"])),
      tuple(sorted((r["id"], r["stack"]) for r in obs["player"]["relics"])),
      tuple(sorted(p for p in obs["player"]["potionSlots"] if p)),
      obs["player"]["gold"] // 25,
  )
  ```
- **同战缓存键 `combat_cache_key`**（用于缓存已解路线，命中仅当第 7 节 `cached_route` 就绪时跳过重解）：
  - 精确键 = `(obs["run"]["gameMode"], obs["run"]["character"], obs["run"]["act"], obs["map"]["current"], obs["screen"]["encounter"], obs["screen"]["roomType"], obs["run"]["dominion"], obs["player"]["hp"], obs["player"]["maxHp"], deck_with_private_fields, relics_with_counters, tuple(obs["player"]["potionSlots"]), tuple(sorted(obs["rng"]["run"].items())), preset, pricing_hash)`。
  - *(注：待核对项 #4——若外壳在 `combat` 界面直接暴露或内部按 `root_fingerprint` 匹配，可简化为 `(root_fingerprint, preset, pricing_hash)`，零漏字段风险。)*
- **小生境截断配额**（去重后按表顺序依次选不重复节点填满 `B`；某项不足由 `S_total` 补齐；每节点记录首次入选的 `niche`）：

| 档位 | 模式 | `S_total` | `S_surv`（生存） | `S_scale`（遗物/成长） | `S_tempo`（薄牌/高金） |
|---|---|---:|---:|---:|---:|
| `B = 4` | Standard / Dread | 2 | 1 | 1 | 0 |
| `B = 6` | Standard (A10) | 2 | 1 | 2 | 1 |
| `B = 6` | Dread | 2 | 2 | 1 | 1 |

---

### 4. 预算、战斗档位与降级阶梯

#### 4.1 战斗档位（传给 `solve_combat`）
- `preset = "auto"`（即普通战 `fast-normal` [束宽 24 / 5k 节点]、精英 `prod` 单次搜索、首领 `prod-boss` 单次搜索），`dop = 1`，**不开逐回合重解、不限时**。
- `pricing`：使用冷启动启发式定价（若暂未接入自定义定价则缺省，待定价表就绪后统一开启）。
- `victory_pool = False`（`macro-beam v0` 主路径默认关，仅在专门攒多定价样本批时开）。

#### 4.2 单局真解预算与平滑降级

| 档位 | 预期真解场数（通关局） | 硬预算 `max_combats` | 预计单局耗时（6 核） |
|---|---:|---:|---:|
| `B = 4` | ~80–110 场 | **140** | ~15–25 s |
| `B = 6` | ~120–160 场 | **220** | ~25–45 s |

超预算平滑降级（按 `used / max_combats` 在层边界触发，不中止对局）：
1. `≥ 70%`：关闭战斗后 `card_reward` 分叉，`map` 分叉上限压至 2；
2. `≥ 85%`：束宽收缩至 `B_cur = max(2, B // 2)`（仅留 `S_total` + `S_surv` 各 1）；
3. `≥ 100%`：收缩至 `B_cur = 1`（保留 `S_total` 第 1 名贪心收尾至终局），并在 `summary.json` 标记 `degrade_stage = 3`。

---

### 5. 输出格式（直接服务 Step 2 训练）

每颗种子落盘于 `<out_dir>/<game_mode>/<character>/<seed>/`：

| 文件 | 结构与用途 |
|---|---|
| `summary.json` | `{seed, character, game_mode, ascension, beam_width, won, best_act, best_floor, best_hp, total_combats_solved, cache_hits, degrade_stage, wall_ms, winner_branch_id}` |
| `layers.jsonl` | 每层一行：`{depth, act, floor, raw_count, dedup_count, survivors:[BranchRec], pruned:[BranchRec]}`。<br>其中 `BranchRec = {branch_id, parent_id, map_action, room_actions: [key...], combat_ids: [...], dedup_key, niche, prune_reason (null|"beam_cut"|"dedup"|"died"|"aborted"), scores: {total, surv, scale, tempo}, state_before, state_after, death_info?}`。<br>**配对训练用法**：同一 `parent_id` 下最终通向胜利（或幸存至更深层）的分支 vs 同层 `beam_cut/died` 兄弟分支直接构成配对正负样本。 |
| `best_trajectory.macro.jsonl` | 沿 `winner_branch_id`（全败则选最深且 `S_total` 最高分支）回溯拼出的完整整局局外轨迹，格式与 `protocol.md` §7 `<run_id>.macro.jsonl` 一致。 |
| `combats.jsonl` | 本局所有实际执行过的唯一战斗日志集合（与 `protocol.md` §7 `<run_id>.combat.jsonl` 同结构，附加 `branch_id`、`depth`），供 `CombatOracleNet` 直接消费。 |

---

### 6. 验收标准与确定性要求

#### 6.1 配对验收（100 颗 A10 留出种子 + 30 颗 Dread 冒烟种子）
- **种子集**：100 颗固定 A10 留出种子（6 角色尽量均衡，如每角色 16–17 颗，永不进训练集），同批跑四种贪心启发式（取单策略最好成绩作对照）与 `macro-beam v0`（`B = 4` 与 `B = 6`）。
- **判定线**：
  1. **通关率**：`B = 6` 相对最强单贪心启发式 **配对净胜 ≥ +15 pp**，且绝对通关率 **≥ 30%**；
  2. **第 3 幕覆盖**：进入第 3 幕（`act == 3`）的种子比例 **≥ 60%**；
  3. **稳定性与速度**：0 崩溃 / 0 卡死；终局摘要一致率 **≥ 99%**；`B = 6` 在 6 核并发下均摊 **≤ 60 秒/局**；
  4. **Dread 冒烟（30 颗，6 角色 × 5）**：0 崩溃，平均推进层数显著高于贪心启发式，且产出进入第 3 幕或通关的样本。

#### 6.2 确定性验收
- 抽 6 颗种子（每角色 1 颗），`W = 6`、`B = 6` 独立跑两遍，要求 **100% 逐字一致**（每层 `survivors`/`pruned` 顺序、`scores`、`best_trajectory` 动作键、`total_combats_solved` 完全相等）。
- 实现铁律：禁止依赖线程/进程完成顺序、禁止用 Python 内置 `hash()` 排序；任务按 `(parent_rank, act_rank)` 静态编号归并；缓存仅在层末按编号写回；战斗恒用 `dop = 1` 且不限时。

---

### 7. 需要外壳新增的能力（均不阻塞 v0 起步，但收益很高）

| 能力 | 用途与改动量 | 未实现时的 v0 降级 |
|---|---|---|
| **1. `solve_combat` 支持可选 `cached_route`** | 战斗房胜利后分叉选不同 `card_reward` 时，重放至战斗界面直接跳过 Rust 搜索、用缓存动作序列走 `route_trace + 真游戏回放`（~12.6 ms，省 97% 耗时），仍做终局摘要校验 | 普通战最多拆 2 支（重解 `fast-normal` ~0.1 s）；精英/首领暂不拆 `card_reward` |
| **2. `combat_log` 顶层补 `dominion` 字段** | 使 `<run_id>.combat.jsonl` 在 Dread 模式下完全自包含（目前只在 `observation.run.dominion` 里有） | Python 归集 `combats.jsonl` 时从父节点 `obs["run"]["dominion"]` 手动补写 |

---

### 8. 标明留给你核对的不确定项

1. **跨进程 `restore(data=...)` 后的 `combat_log`**：新 Worker 进程若没调过 `reset`、直接 `restore(data=...)` 后调 `solve_combat`，请核对响应里是否照常返回完整 `combat_log` 对象（不依赖 `reset` 设的 `log_dir`）。
2. **`include_save=False` 与 `player.saved`**：按 `ShellObservation.cs` 代码，`include_save=False` 只省略顶层 `obs["save"]`，`obs["player"]["saved"]` 仍在；请确认 `player.saved` 体积可接受，不会拖慢每步 JSON 往返（若太大，同战缓存键建议直接改用外壳侧的 `root_fingerprint`）。
3. **换幕与层号对齐**：请核对同种子不同分支打完第 1/2 幕首领、经过换幕先古之民事件落地新幕地图时，`depth`（离房次数）是否严格同步；若个别事件允许连进两次房，层末截断需明确按 `depth` 还是按 `(act, actFloor)` 对齐（推荐按 `depth` 对齐，同层仅比较未终局节点）。
4. **`solve_combat` 缓存复用方式**：若决定实现第 7 节的 `cached_route`，请核对 `solve_combat` 响应里的 `combat_log` 当前是否带回可执行动作列表 `actions`（`protocol.md` §7 提到 `victory_pool` 去掉了动作序列，未写主路线是否带回）；若未带回，可加 `return_route: true` 开关仅在 `macro-beam` 需要时返回。
