# 集成预演 night-1202：四个分支合到一起的完整验证（2026-12-02）

目的：把今晚交回、还没合入 main 的四个分支合到临时分支 `integration/night-1202` 上，跑一遍合入前的完整验证，回答「能不能原样合入 main」。没有动 main、没有推送、没有改四个源分支。

结论先说：**四个分支可以按下面的次序原样合入 main**——合并没有任何冲突（git 自动合并，文档也没有冲突块），全部验证通过，统一回归与上机自检的数字与 main d655560 的参考**逐项相同**。合入后要跟着做的事见第 5 节。

所有耗时数字都是「同机有重负载」下测的（主工作副本同时在跑整夜验收批次，负载均值 7~8.5），只当量级，不拿来下结论。

## 1. 合并次序与冲突处理

起点 main d655560，`git switch -c integration/night-1202 main`，逐个 `git merge --no-ff`：

| 次序 | 源分支（末尾提交） | 合并提交 | 冲突 |
|---|---|---|---|
| 1 | `fix/kernel-outer-unwind`（d53aa91） | 6acde1b | 无 |
| 2 | `fix/shell-round2`（3aac81c，4 个提交） | 60177d6 | 无 |
| 3 | `python/counterfactual-rollouts`（bcdc8e5） | 34d298f | 无 |
| 4 | `python/beam-data-integration`（71f84d3） | 1fbfe70 | 无 |

预计会冲突的三份文档都由 git 自动合并、两边内容都在，逐段核对过：

- `docs/README.md`：rollouts 加的 `plan/counterfactual-rollouts-v0.md` 一行、beam-data 改的 `combat-oracle-v1-impl.md` / `host/cloud-collect.md` 两行说明、内核加的 `fidelity/outer-unwind-frame.md` 一行，落在不同的行上，全部保留。
- `docs/host/cloud-collect.md`：beam-data 改 7.1 的任务类型说明、加 7.4（束搜索任务）和 8.3（macOS 小试）；shell-round2 在 8.2 末尾加「两局失败 / 中止的原因」。位置不重叠，全部保留。
- `docs/known-issues.md`：只有内核分支在末尾加了一条，shell-round2 没改这份文件。

代码文件四个分支互不重叠（内核只改 `sts2-kernel/src/engine.rs`；外壳只改 `tools/laplace-host/*` 与 `python/laplace/checks/`；rollouts 只新增 `python/laplace/search/rollout.py`；beam-data 改 `python/laplace/data/`、`collect/`、`eval/`）。没有文本冲突，语义上的相互影响靠第 3 节的整条链路验证（新外壳的 `select_mode=pause`、`peek` 多出的 `pending` 字段对续跑对比与数据管线没有造成问题）。

合并后发现两处**文档内容已过时**（不是冲突，按「两边内容都保留」原样留着，合入后另行更新，见第 5 节）：

- `docs/known-issues.md`「外壳压选牌器后回合开始的选择不暂停……」一条写着「修复：未修」，而 shell-round2 的 `select_mode: pause`（`docs/host/protocol.md` 第 7.2 节、第 15 节表里已写「已修」）就是它的修复。
- `docs/host/cloud-collect.md` 8.2 节 PLT1000005 一段写「按约定不改 Rust；这一类仍按求解失败中止……留给内核修」，而内核分支修的正是这一类（`docs/fidelity/outer-unwind-frame.md`）。

## 2. 构建

在集成分支上现编（本工作副本 `target/`）：

- `cargo build --release -j 3 -p sts2-ffi -p sts2-cli`：通过（只有已有的 unused 变量警告）。
- `dotnet build tools/lockstep-host/LockstepHost.csproj -c Release`：0 警告 0 错误。
- `dotnet build tools/laplace-host/LaplaceHost.csproj -c Release`：2 警告 0 错误。

## 3. 验证（按顺序、同一时间只跑一个重型进程组，外壳进程至多 2 个）

保护：每一项前后另外自己列了真实存档目录（修改时间、大小、相对路径，5308 项），全部**无差异**；各项自带的保护层（`guard` / `run.sh`）也都报存档 / mods / 模组用户目录无差异。全程没有游戏本体进程。

### 3.1 单元测试

| 项 | 结果 |
|---|---|
| Rust `cargo test --release -j 3 -p sts2-kernel -p sts2-content -p sts2-search -p sts2-ffi` | 33 组，394 通过、0 失败、1 忽略 |
| Python `python3 -m unittest discover -s tests` | 122 个，OK（跳过 34，需要 numpy / torch 的那部分） |
| Python（带 torch 的解释器）同上 | 122 个，OK（0 跳过） |

### 3.2 外壳自检

| 项 | 结果 |
|---|---|
| `event_sweep` 全量 | 62 个事件、145 条路径、**152 条全部 ok**，69 个进程，139 s |
| `stale_decision` | ok：4 个战斗格 peek 都是 `card_select`，走进后 `combat`，`abandonedDecisions` 4 |
| `combat_not_started` | 5/5 通过 |
| `protocol_robustness` | 26/26，进程存活 |
| `snapshot_consistency` | 20 个边界全部一致（重放 20、跨进程 20） |
| `peek_consistency` | 40 次 peek：节点 30/30、战斗奖励 15/15（1 次死亡跳过）、事件选项 10/10、恢复后 40/40 逐字相同 |

### 3.3 统一回归（照 main 第九轮之后的统一回归脚本，改成指向本工作副本、输出 `target/unified-int`、标签 `int-`）

| 项 | 本次 | main d655560 参考 | 相同 |
|---|---|---|---|
| 对拍五批 | 458 场（100+100+100+100+58）、11 588 步（3011+2263+2551+2609+1154）、0 发散、0 结局不符、0 跳过、0 选牌映射失败 | 458 场、11 588 步、0 发散 | 是 |
| 社区语料（生产配置） | 64 胜 0 负 0 错、v2 1887.15、节点 4 859 161 | 64 胜、1887.15、4 859 161 | 是 |
| 恢复语料 | 61 胜 0 负 1 错（`q001-q02-regent-queen-boss` 导入失败 `DEPRECATED_RELIC`，预期内）、v2 1920.55、节点 4 942 752 | 61 胜、1920.55、4 942 752 | 是 |
| 老师路线回放 | 守门 387/387、恢复 61/61（跳过 3） | 387/387、61/61 | 是 |
| 路线放回真游戏 | 61/61 一致；高估 / 低估 / 实质分歧 / 现走≠自称 均 0；终局摘要八项（rngRun、rngPlayer、deck、deckFields、relicCounters、potions、recoverableGold、thiefReturnedCards）各 61/61 | 61/61、八项各 61/61 | 是 |

社区语料另有逐根比对（上机自检第 1 步，见 3.4）：64 根的胜负、掉血、节点数、转移数、v2 修正终局生命、动作序列散列与参考**0 处不同**。所以「内核修复不改变这些数字」在这些语料上逐根成立，**没有需要逐根解释的差异**。合理的解释：`unsupported_outer_unwind_frame` 只在回合结束 / 敌方回合途中的钩子留下待选项时出现，这些语料与对拍场次里原来没有走到这条路径（原来走到会直接报错，而这里原来就是 0 错误）。

统一回归耗时约 15 分钟（02:53–03:08，同机有重负载）。

### 3.4 上机自检参考

`python3 tools/cloud/selfcheck.py --out target/cloud/selfcheck-int`（没带 `--write-reference`，没改参考文件）：**通过**。

- 战斗语料 64 根：64 胜、0 错、节点 4 859 161、v2 合计 188 715（百分之一点）、重放问题 0，与 `tools/cloud/reference/community-prod.json` 不同 0 处。
- 整局 2 局（Balanced，进阶 10，经保护层）：CLOUDCHK1 IRONCLAD 第 2 幕 28 层死于 EXOSKELETONS_WEAK（12 场、134 步），CLOUDCHK2 SILENT 第 3 幕 48 层死于 QUEEN_BOSS（18 场、209 步），终局比较对不上 0 场；与 `selfcheck-runs.json` 的胜负、幕、层、战斗数、局外步数、牌组等逐值相同。

即：外壳缺省换成 `select_mode=pause` 没有改变这 2 局（它们没有遇到「回合开始选牌 + 同回合 `AfterSideTurnStart` 看得见选择结果」的战斗），**参考仍然成立**。构建指纹变了（本次 865feee7b0203aa9），所以各机器上的 `SELFCHECK_OK.json` 标记都会失效、要重跑自检——这是预期行为，不需要重新生成参考数字。

### 3.5 整局小冒烟（经保护层，2 个外壳进程）

贪心启发式 Balanced、进阶 10、种子 `INT-01`：

| 角色 | 结果 | 幕 / 层 | 战斗 | 步数 | 终局比较对不上 | 中止 |
|---|---|---|---|---|---|---|
| IRONCLAD | **通关** | 3 / 49 | 21 | 233 | 0 | 无 |
| SILENT | 死于 AEONGLASS_BOSS | 3 / 48 | 18 | 218 | 0 | 无 |
| DEFECT | 死于 DECIMILLIPEDE_ELITE | 2 / 31 | 13 | 140 | 0 | 无 |
| REGENT | **通关** | 3 / 49 | 21 | 243 | 0 | 无 |
| NECROBINDER | 死于 INFESTED_PRISMS_ELITE | 2 / 24 | 9 | 99 | 0 | 无 |
| FOOL | 死于 OVICOPTER_NORMAL | 2 / 25 | 10 | 108 | 0 | 无 |
| IRONCLAD（恐惧） | 死于 PHANTASMAL_GARDENERS_ELITE | 1 / 9 | 4 | 33 | 0 | 无 |
| SILENT（恐惧） | 死于 AEONGLASS_BOSS | 3 / 48 | 20 | 225 | 0 | 无 |

8 局：0 崩溃、0 出错、0 中止、0 场终局比较对不上、0 场求解出错。

通关局的生命是真实值（shell-round2 的修复）：局外轨迹尾记 IRONCLAD `final_hp` 8 / 101、REGENT 31 / 100，`end.hpSource = before_win_run_kill`，`hpAfterWinRun = 0`。核对 IRONCLAD：末场 TEST_SUBJECT_BOSS 开战 47、战斗结束 1、战后（`afterPostCombat`）8 / 101，与尾记一致。

### 3.6 束搜索 + 续跑对比（四个分支的整条链路）

- 束搜索 `laplace.search.cli run --runs IRONCLAD:INT-01 --beam 4 --workers 2`：**通关**（3 / 49），真解 130 场、缓存命中 196、降级到第 2 级、无崩溃，137 s。`laplace.search.audit`：322 个战斗房全部开战、`map_move_no_room` 0、开战选牌分支 0、最终轨迹重走一致，`clean`。战斗日志各段 `choiceWindows` 合计 79（新外壳的暂停分支在用）。
- 续跑对比 `laplace.search.rollout run --beam <上面目录> --points 3 --workers 2`：3 个决策点（ancient、map、card_reward）全部 ok，0 失败，导出 decisions 3 条、pairs 5 条；3 点都分化但都只是分差（`margin_only_rate` 1.0），36 s。
- 数据管线（beam-data 分支）：`laplace.collect.verify` 认出直接调用目录，1 局完整、130 场、0 错误 0 提醒；`laplace.data.dataset_stats`（带 numpy 的解释器）读入 130 场、每簇上限截掉 19、留 111（beam_final 24、beam_other 87），种子落训练集。

## 4. 与参考数字的差异

**没有**。统一回归五项、上机自检两步全部与 main d655560 的参考逐项相同，社区语料逐根 0 处不同。

## 5. 合入 main 之后必须跟着做的事

1. **上机自检**：参考数字不用重新生成（逐值仍成立）；但构建指纹变了，每台机器（含云端）都要用新构建重跑 `tools/cloud/selfcheck.py` 拿新的通过标记。若想让 `selfcheck-runs.json` / `community-prod.json` 里记的提交号跟上，可以在 macOS 参考机上 `--write-reference` 重写一次（数字应不变，重写后 diff 只应出现提交号与耗时）。
2. **重打运行包**：内核（`sts2-kernel`）与外壳（`tools/laplace-host`）都变了，云端用的运行包要用 `tools/cloud/make_bundle.sh` 重打，否则云端跑的仍是旧外壳（`select_mode` 旧做法、进战斗房不开战不会中止）和旧内核（`unsupported_outer_unwind_frame` 仍会中止这一局）。
3. **与旧数据不能直接比的**：
   - 外壳缺省 `select_mode=pause`：带回合开始选择、且同回合 `AfterSideTurnStart` 看得见选择结果的战斗，真游戏一侧结果会变；有选择的战斗之后快照里的同步编号（`choiceIds`、`nextHookId`）不同，**新旧构建的整份存档指纹、`best_snapshots`、续跑对比的 `compare` 都不能跨构建逐字比**。今晚云端用旧构建采的束搜索 / 启发式数据，要对照时用 `LAPLACE_SHELL_SELECT_MODE=push`。
   - 内核修复：原来因 `unsupported_outer_unwind_frame` 中止的局（如 PLT1000005）新构建会继续打下去，整局层面的中止率、通关率统计与旧批次不可直接比。
   - 旧战斗日志没有 `select_mode` / `choiceWindows`，`peek` 结果没有 `pending`；按 `docs/host/protocol.md` 第 15 节，新字段只增、原有字段不变；旧日志能否被新数据管线完整读入，本次没有拿今晚的旧数据实测。
4. **文档跟进**：`docs/known-issues.md` 回合开始选牌那条改成「已修（`select_mode: pause`）」；`docs/host/cloud-collect.md` 8.2 节 PLT1000005 一段补一句「内核已修，见 `fidelity/outer-unwind-frame.md`」；cloud-collect 8.3 节的构建说明（d655560 的外壳）合入后已不是当前构建。
5. 用新构建在真实复现材料上复验一次 PLT1000005（第 16 场的 `root.json` 交给 `sts2 solve`，`prod` 档），本次集成预演没有做这一项。

## 6. 没有验证 / 不确定的部分

- 没有实机或联机验证；全部是离线外壳 + 内核。
- PLT1000001 / PLT1000005 两颗失败种子没有在集成构建上整局重跑；内核修复是否在整局里确实消除了那一类中止，只靠内核分支自己的测试（集成后 Rust 测试全过）。
- 冒烟规模小（8 局 + 1 局束搜索），`select_mode=pause` 在大批量里对通关率的影响没有量化；本次所有对照项恰好都没有碰到改变结果的场次。
- 云端（Linux）没有跑；上机自检只在本机跑。
