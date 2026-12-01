# 整局束搜索 v0 的实现与第一批结果（2026-12-01）

规格：`macro-beam-v0-spec.md`。分支 `python/macro-beam`（从 `main` 拉出，合并了 `python/heuristic-policies`）。实现在 `python/laplace/search/`。

标注：「实测」是本轮运行的输出；「读码」是读源码确认的；「推断」是没有验证的判断。同机另有两个任务在跑（其中一个也在批量跑整局），所有耗时只当量级。

## 1. 规格第 8 节 4 个不确定项的核对（实测）

实验脚本：`python/laplace/search/probes.py`（`python3 -m laplace.search.probes --out DIR --only 1,2,3`，经 guard 运行；1 号与 4 号同一个函数）。种子 `IRONCLAD:PROBE-1` / `PROBE-2`，进阶 10 标准模式，非分叉界面用 `Balanced`。

| 项 | 实验 | 结论 | 据此的实现 |
|---|---|---|---|
| 1. 没 `reset` 过的进程载入导出快照后 `solve_combat` | 进程 A：开局走到第一张地图 → `snapshot(export)`（约 58 KB）→ 进第一个普通战 → `solve_combat`。进程 B（新起、不 reset）：`restore(data)` → 同一格 → `solve_combat` | **照常返回完整战斗日志**：键集合与 A 完全相同；进战斗时观测的 `run/player/map/rng/screen` 与 A 逐项相同；`live_outcome`、`at_combat_end`、`afterPostCombat`、`terminal_summary_ok`、求解器自称、`start`、`potions_used` 全部相同；路线（见 4 号）逐字相同。日志不依赖 `reset` 的 `log_dir`（战斗日志在响应里；只有写盘的 `.combat.jsonl` 要 `log_dir`）。注意：`combat_id` 是「进程内第几场」，跨进程会撞号（两边都是 `c000`） | 工作进程从不 `reset`（第 0 层除外），一律 `restore(data, run_id=…)`；战斗日志从响应里收，不用外壳写盘；束搜索自己给每场编确定性的编号（外壳的 `combat_id` 另存为 `host_combat_id`、不参与确定性比较） |
| 2. 关掉观测带整份存档后的往返数据量 | 同一串动作走完第一幕（70 步局外步），`include_save` 关 / 开各一遍 | 关：每步响应中位 **25 KB**（最大 30 KB），开：57 KB；`player.saved` 中位 9.3 KB；单步往返中位 1.5 ms / 1.8 ms；第一幕末导出快照约 85 KB。**可接受** | `include_save=False`；同战缓存不用观测拼键做精确匹配，而是用外壳侧的根指纹做最终校验（4 号），Python 侧的键只用来找候选路线 |
| 3. 换幕时层号是否对齐 | 2 颗种子 × 3 种启发式（`Balanced` / `GreedyElite` / `ThinDeck`）各一整局，每次站到地图界面记 (层号, 幕, 本幕层, 总层) | **严格对齐**：6 局在每个层号上的 (幕, 本幕层) 完全相同（对不上 0 处）；第二幕第一次出现在层号 16、第三幕在 32；全程「总层 = 层号 + 1」。换幕先古之民是新一幕的第一个房间（单独一层）；第三幕双首领在同一层里打完（第一只的奖励之后直接进第二只，不回地图） | 按层号对齐，层末只比较同层未终局节点 |
| 4. 响应里有没有可回放的路线 | 读码 + 实测：原来的 `combat_log` 里没有任何动作序列字段 | **没有**（只有段落的步数 `routeSteps`）。已加 `return_route`（见第 3 节）：带回 `route = {policySha, segments:[{rootSha, claim, claimHpLost, actions}]}`，一场普通战约 1 KB | 束搜索每场都带 `return_route: true`，缓存路线；同一场战斗再走到时传 `cached_route` |

`cached_route` 的实测（同一实验）：同根命中时 `cached_route: "used"`，结局、`at_combat_end`、`afterPostCombat`、终局摘要、求解器自称、药水使用与正常求解**逐项相同**，耗时从 153 ms（含首次抓根预热）降到 18 ms；把这一场的路线传给另一场战斗：`rejected:root …`，照常求解，结果与不传完全相同；换档位（策略指纹不同）：`rejected:policy …`。
