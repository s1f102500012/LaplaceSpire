# lockstep-host：Rust 内核 vs 真游戏锁步对拍

一个 C# 控制台程序。它在普通 .NET 进程里跑真游戏 `sts2.dll` 的战斗逻辑，这部分完全照搬上游离线宿主 `OfflineSearchHarness`。Rust 内核作为旁路的被测对象接入，每一步都和真游戏比一次。

- **主线**照搬上游 `--fuzz-combat`。场景由 `FuzzScenarioGenerator` 生成，动作和选牌由 C# HotKernel 做覆盖引导的随机选择，`RealCombatDriver` 负责在真游戏上执行。上游的私有辅助方法从外部调不到，所以这里逐字复制了几段，代码里标着「复制自上游」。同种子下，动作序列与上游 `--fuzz-combat` 完全相同（20 场都是 480 步）。
- **旁路**的流程：
  1. 在步边界抓真游戏状态 S_k（`InCombatLiveStateCapturer.Capture`），并入 `CaptureHostMetadata`。
  2. 把本步动作换成 `OracleActionJson`，柄号从 S_k 里取。
  3. 用子进程调 `sts2 step-host`（默认；带本场的 `actIndex/mapCol/mapRow`），得到 R_{k+1}。
  4. 真游戏执行同一动作后，再抓一次 S_{k+1}。
  5. 用 `sts2 diff-state --canonical --json --ignore-file ignore.txt R_{k+1} S_{k+1}` 比较两者。

  Rust 的结果不会写回主线。默认（`--anchor step`）每一步都从真游戏状态重新出发，一处差异不会累积到后面的步；`--anchor turn|fight` 让 Rust 从自己的状态连走，见下文「连走模式」。
- **存档安全**：沿用上游宿主的纯内存存档（`GameBootstrap`）。不部署模组，不启动游戏本体。

## 构建

前提：已按 `docs/UPSTREAM-HOST-ON-MAC.md` 第 2 节构建过上游模组，`CopyModOnBuild=false`，产物是 `upstream/CombatSolver/.godot/mono/temp/bin/Release/CombatSolver.dll`。

```bash
cargo build -p sts2-cli --release
```

```bash
dotnet build tools/lockstep-host/LockstepHost.csproj -c Release
```

产物在 `target/lockstep/build/bin/Release/net9.0/OfflineSearchHarness.dll`。程序集必须叫这个名字，因为模组只对 `OfflineSearchHarness` 开放 internal 成员。

本机路径的查找顺序：
1. 本目录的 `local.props`。它被本目录的 `.gitignore` 忽略，示例见 `local.props.example`。
2. `upstream/CombatSolver/local.props`。
3. macOS 默认路径。

## 运行

建议用包装脚本 `run.sh` 运行。它在 `target/lockstep/<标签>/` 下跑宿主，运行前后各给以下目录记一次文件清单（mtime、大小、路径）并逐项比对：存档目录 `~/Library/Application Support/SlayTheSpire2/`、游戏的三个 `mods/` 目录、CombatSolver 和 Sentry 的用户目录。比对有差异时，退出码为 99。

`run.sh` 运行前会查游戏本体是否在跑，在跑就不启动宿主（退出码 98）。**游戏的真实进程名是带空格的 `Slay the Spire 2`**，不是 `SlayTheSpire2`：`pgrep -x SlayTheSpire2` 永远匹配不到（2026-12-01 之前的文档与脚本里写的都是这条无效的检查，那些「运行前无游戏进程」的记录只能靠「前后清单无差异」来佐证）。手工检查请用 `pgrep -x "Slay the Spire 2"`。

```bash
tools/lockstep-host/run.sh m3-20 --lockstep --fights 20 --seed 4026 --max-turns 30 --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/lockstep/m3-20
```

只抓取、检查 Rust 能不能导入（M1，每步另做一次不带动作的导入→导出往返）：

```bash
tools/lockstep-host/run.sh m1-20 --lockstep --mode capture --fights 20 --seed 4026 --max-turns 30 --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/lockstep/m1-20
```

导出每场开局的根状态，供 `sts2 solve` / `sts2 bench` 使用：

```bash
tools/lockstep-host/run.sh roots --lockstep --fights 50 --seed 4026 --max-turns 30 --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --export-roots $PWD/target/lockstep/roots --out $PWD/target/lockstep/roots-run
```

```bash
target/release/sts2 bench target/lockstep/roots --nodes 2000 -o target/lockstep/bench-roots.json
```

验证接线用，原样跑上游的真游戏 vs HotKernel 模糊测试，不涉及 Rust：

```bash
tools/lockstep-host/run.sh m0 --upstream-fuzz --fights 1 --seed 4026 --max-turns 30 --dump-dir $PWD/target/lockstep/m0/fuzz
```

### 参数（`--lockstep`）

| 参数 | 默认 | 含义 |
|---|---|---|
| `--fights N` | 5 | 场数，上限 5000 |
| `--seed S` | 4026 | 场景与选动作的种子，与上游 `--fuzz-combat` 同义 |
| `--phase P` | all | `all` `sweep` `synergy` `high-risk` |
| `--max-turns T` | 30 | 每场最多回合数 |
| `--sts2 PATH` | 必填 | `sts2` 可执行文件 |
| `--ignore-file PATH` | 无 | 传给 `diff-state` 的忽略名单 |
| `--mode capture\|diff` | diff | `capture` 只做抓取、导入与往返；`diff` 做锚定对拍 |
| `--export-roots DIR` | 无 | 每场第 0 步的 S_0（已并入元数据）存成 `DIR/fNN-<场景>.json` |
| `--max-repro-per-class N` | 1 | 每类差异最多保存几个复现包 |
| `--anchor step\|turn\|fight` | step | 用真游戏状态对齐的时机：每步 / 每个玩家回合开始 / 只在开战时 |
| `--chain replay\|reimport` | replay | 连走时 Rust 怎么继续：`replay` 每步以对齐状态 + 对齐后全部动作一次请求，Rust 在内存里连续推进；`reimport` 以 Rust 上一步导出的状态 + 本步动作请求 |
| `--step-cmd step-host\|step` | step-host | `step` 是旧入口（act/map 固定为 0、没有实际费用），只用于复核旧数字 |
| `--save-states DIR` | 无 | 每步的 S_k 另存为 `DIR/fNN-sNNN.json`（取证用） |
| `--out DIR` | `./lockstep-out` | 产物目录 |
| `--fight-start K` / `--fight-count M` | 0 / 全部 | 先按 `--fights N` 生成全部场景，只跑第 [K, K+M) 场（同种子同 N 时场景与单次跑完全相同，场号 `fNN` 用全局编号），用于分批、续跑 |
| `--targeted FILE` | 无 | 定向补漏：按目标清单在本宿主里构造场景（`TargetedScenarios.cs`，不改上游生成器），代替 `FuzzScenarioGenerator`；清单由 `tools/lockstep_coverage.py targets` 生成 |
| `--coverage-out FILE` | `OUT/coverage.json` | 实体覆盖统计（见下文「覆盖统计」） |
| `--guide-prior FILE` | 无 | 预载一份覆盖统计里已执行过的牌与药水：选动作时它们不再算「未见过」（上游的覆盖引导只在单次运行内有效，分批跑时用它接上） |
| `--targeted FILE`（显式场景） | — | 清单里的 `scenarios` 数组按场构造（角色、遭遇、遗物及私有计数、牌与枚举成员、初始能力/充能球、种子串……，见 `TargetedScenarios.BuildExplicit`），由 `tools/lockstep_coverage.py relic-targets` 或 `tools/start_combat_diff.py pairs` 生成 |
| `--guide-upgrade` | 关 | 选动作的「未见过」按牌 ID + 升级判断（默认只按牌 ID，与上游一致） |
| `--no-normalize` | 关 | 不套比较前的归一化规则（前后对照用） |
| `--probe-norm N` | 0 | 扰动探针：每条规则、每种方式整批最多 N 次 |
| `--repro-book` | 关 | 连走模式下记账层的差异类也存复现包 |
| `--no-diff-log` | 关 | 不写 `diffs.jsonl` |
| `--scenario-set paels-eye\|relic-fields` | 无 | 用本宿主的专项场景（PaelsEye / 遗物私有字段补抓）代替上游生成器 |
| `--no-terminal` | 关 | 不打终局比较的 Harmony 补丁（核对补丁只读用） |

后三项改变动作选择（与上游 `--fuzz-combat` 的动作序列不再相同），默认都关闭；不带它们时动作序列与原来逐步相同。

## 覆盖统计

每次运行结束写 `coverage.json`（`LockstepCoverage.cs`），只观察真游戏、不影响动作选择与 Rust 旁路：

- 「执行」来自真游戏的 `CombatHistory`（订阅 `Changed`，开战和结局那一步也收得到）：被打出的牌 `card`（`ENTRY+升级`，含自动出牌，自动出牌另记 `card_auto`）、被施加的能力 `power`、被使用的药水 `potion`、怪物执行过的招式 `move`（`怪物/招式`）、被生成的充能球 `orb`、战斗中生成的牌 `generated`；能力/遗物的 `Flashed` 事件记作 `power_flash`/`relic_flash`（原版触发效果时普遍调用 `Flash`，作为「触发过」的近似）；附魔/苦痛所在牌被打出记 `enchant_played`/`affliction_played`。
- 「在场」来自每个步边界：`relic`、`monster`、`enchant`、`affliction`、`dominion`、`character`、`power_present`、`orb_present`。
- 边界情形 `edge`：`lethal_action`、`player_defeated`、`multi_enemy_death_one_action`（一个动作后存活敌人少 2 个以上）、`reshuffle_signature`（动作前弃牌堆 ≥2、动作后为 0 且抽牌堆变多，近似重洗）、`hand_full`、`player_low_hp`（≤20%）、`x_cost_played`、`zero_cost_played`、`generated_card_played`、`player_hit_fully_blocked`、`enemy_overkill`。
- 遗物「效果确实发生」（`RelicTriggerProbe.cs`，Harmony 只读探针）：`relic_mod`（修正确实改了数值）、`relic_effect`（事件钩子前后战斗状态指纹变了）、`relic_counter`/`relic_status`/`relic_field`（计数器与私有字段变化）、`relic_hook`（诊断）；开战期间的键加 `_setup`。每步的触发键另写 `triggers.jsonl`，`tools/lockstep_coverage.py triggers` 与 `steps.jsonl` 连接。`LOCKSTEP_NO_RELIC_PROBE=1` 关掉探针（开/关两次的 `steps.jsonl` 逐字节相同）。口径与结果见 `docs/RELIC-COVERAGE-2026-12-01.md`。
- 每个键记 `[exec, compared]` 两个步数：真游戏里发生过的步数，和其中 Rust 旁路做了比较（`steps.jsonl` 状态为 `compared`/`outcomeOnly`）的步数。另有每场的键集合（算增长曲线用）。

合并、对内核 ID 全集算覆盖率、生成定向补漏清单、汇总多批的差异：

```bash
python3 -I tools/lockstep_coverage.py merge  -o target/coverage/merged.json 'target/lockstep/cov-*/coverage.json'
python3 -I tools/lockstep_coverage.py report target/coverage/merged.json -o target/coverage/report.json --md target/coverage/report.md --uncovered-dir target/coverage
python3 -I tools/lockstep_coverage.py targets target/coverage/merged.json -o target/coverage/targets.json
python3 -I tools/lockstep_coverage.py diverge -o target/coverage/divergences.json target/lockstep/cov-*/
```

全集取自 `sts2-types/src/generated_ids.rs`；怪物招式的全集取自反编译源码里各怪物类的 `new MoveState("<ID>"`。

分批串行跑（每批前查游戏进程与空闲内存、每批墙钟上限、采宿主 RSS 峰值、已完成的批跳过）：

```bash
tools/lockstep-host/cov_batches.sh target/coverage/batches-main.txt
```

清单每行 `<标签> <种子> <phase> <生成场数> <起始场> <本批场数>`；每批固定 `--anchor fight --max-turns 30`，开局根导出到 `target/lockstep/<标签>/roots/`，额外宿主参数接在清单文件后面。

## 守门语料导出（`--export-gatekeeper`）

与 `--lockstep` 同一套场景生成（`--fights/--seed/--phase/--fight-start/--fight-count/--max-turns`），每场只开战到第 1 回合可操作、不执行动作，导出 `roots/<名>.json`（同 `--export-roots`，另补 `actIndex/mapCol/mapRow`）与 `host-requests/<名>.json`（同 `--restore-bundle`：生产配置策略、`--budget-s`/`--dop` 下的模组默认设置），每场一行写进 `rows.jsonl`。语料与清单见 `corpus/gatekeeper/README.md`。

```bash
tools/lockstep-host/run.sh gk-sweep-4026 --export-gatekeeper --fights 200 --fight-count 80 --seed 4026 --phase sweep --out $PWD/target/gatekeeper/raw
```

## 产物（`--out` 目录）

| 文件 | 内容 |
|---|---|
| `host.log` | 宿主的标准输出（由 `run.sh` 重定向） |
| `summary.txt` / `summary.json` | 汇总：步数、抓取与导入成败、比较/跳过/差异步数、按类计数、忽略计数、每场元数据 |
| `steps.jsonl` | 每步一行：场、步、动作、状态（compared / outcomeOnly / skipped / capture）、跳过原因、差异处数、差异类 |
| `repro/<类>/<fNN-sNNN>/` | 最小复现包：`s_k.json`、`action.json`、`step-request.json`（可直接 `sts2 step`）、`r_k1.json`、`s_k1.json`、`diff.json`、`meta.json` |
| `work/` | 当前步的临时文件，每步覆盖 |

差异类就是 `diff-state` 输出里的 `plainPath`，其中数组下标换成 `[*]`，怪物键 `creatures.c<combatId>` 换成 `creatures.*`，玩家仍写作 `creatures.player`。「步数」指出现过这一类的步有几步，「处数」指一共出现了多少处。

复现某一步：

```bash
target/release/sts2 step target/lockstep/m3-20/repro/<类>/<步>/step-request.json > /tmp/r.json; target/release/sts2 diff-state /tmp/r.json target/lockstep/m3-20/repro/<类>/<步>/s_k1.json --canonical --ignore-file tools/lockstep-host/ignore.txt
```

## 连走模式（`--anchor turn|fight`）

- 对齐：`fight` 只在开战时、`turn` 在每个玩家回合的第一步，把当时的真游戏状态 S_k 作为对齐状态。之后 Rust 的「当前状态」R_k 是它自己上一步的输出，动作柄号从 R_k 里取。
- 动作映射按规范身份：牌 = 手牌下标 + 牌 ID + 升级（真游戏执行用的下标，在 S_k 和 R_k 的同一位置取，两边必须同 ID 同升级）；目标 = combatId；药水 = 槽位 + 药水 ID。映射不上记为「映射」发散，原因计入 `map_fail`，并就地用 S_k 重新对齐后照常走这一步。
- 每步的差异按路径分三层（`RustLockstepFuzzer.LayerOf`）：
  - **实质**：生物与玩家的生命、最大生命、格挡、是否脱离；能量、星；各牌堆的内容与顺序（牌 ID、升级）与**实际费用**（`derived.costs` 对真游戏 `EnergyCost.GetWithModifiers(All)` / `GetStarCostWithModifiers()`，只比两边同位置同 ID 的牌，类名 `player.<牌堆>[*].(实际费用)`）；能力 ID 与层数；怪物 `nextMoveId`/`currentStateId`/RNG；药水；充能球种类与容量；随机数各流；结局。
  - **记账**：`semanticHistory.*`、`damageHistory.*`、`player.counters.first*PlayOrdinalThisTurn`，牌上的费用表示字段（覆盖值、`localEnergyModifiers`、`temporaryFree*`、星费覆盖）、`floorAddedToDeck`、外加/移除关键词、`cloneOfHandle`/`deckCardHandle`。
  - **未分层**：其余（私有字段、`player.arrows`、充能球原始值等），照常报出。
- 实质层有差异即记为「实质」发散，下一步重新对齐（`对齐恢复`）；记账层、未分层的差异不触发对齐。跳过的步也会触发下一步重新对齐。
- **比较前的归一化与针对性忽略**（2026-12-01 起，`CompareNormalizer.cs`，`--no-normalize` 关掉）：在调 `diff-state` 之前，对 R_{k+1} 与 S_{k+1} 的**副本**套一组逐条核实过的规则，分三种：
  - 等价：把 Rust 的表示换算成抓取器（原版）的口径，只用 Rust 自己状态里的值（如 PaelsEye 资格按 `!used && wasPart` 重算、充能球原始值缺省补原版初值、PenNib 计数取模、ChainsOfBinding 的 BoundAfflicted 事件折成计数）；
  - 口径：真游戏一侧是派生 / 哨兵值，Rust 按同一口径换算（Fetch 不是本回合的记录换成哨兵）；
  - 忽略：只在写明的精确条件下删字段（如 X 费牌的本地费用修正、Rust 只写不读且抓取器不导出的怪物私有字段、Rust 为 null 时的牌 floorAddedToDeck）。
  规则只改比较副本，不影响连走。每条规则的条件与依据写在源码注释里，全表见 `docs/CAPTURE-GAPS-AND-PRIVATE-FIELDS-2026-12-01.md`；汇总的 `norm_rules` 列出每条改写了多少处 / 多少步。换算后仍不同的照常报出——那就不是等价。
- **扰动探针**（`--probe-norm N`）：对带扰动的规则，在真实请求上把 Rust 输入状态里那一项换成等价表示（或翻转声称不被读取的字段）再跑一次，两次输出都过归一化后必须完全相同。「对齐」方式扰动对齐状态、重放对齐后的全部动作；「R_k」方式扰动 Rust 本步之前的状态、只跑本步。每条规则每种方式每场最多 4 次、整批最多 N 次，只在结束回合的步或该规则本步改写过时探。汇总 `probe_norm`，失败存 `repro/probe/<规则>/`。
- **补充抓取**（`CaptureSupplement.cs`）：上游抓取器抛「不支持」时，对已核实的两类（逃走后没有状态机的怪物、叠了多层「本回合」星费的牌）临时改写 → 照常抓取 → 立即还原 → 改写成内核表示；补不了照旧记抓取失败。另外每次抓取成功后补上抓取器不写、Rust 会读的几个遗物私有字段（`PumpkinCandle._kindleCount` 等，`relic_field_augmented`）。汇总 `capture_supplemented` / `capture_supplement` / `upstream_unsupported`。
- **终局比较**：战斗在本步结束且真游戏胜利时，在 `Hook.AfterCombatEnd` 入口（Harmony 前缀）抓一次状态，与 Rust 的 CombatEnded 状态比较。终局抓取在致死动作的收尾途中，牌堆位置、伤害记录尾项、阶段等是中间态，所以只以玩家生命 / 最大生命 / 金币 / 药水为判据（`terminal: result_mismatch`），其余终局差异类只计数（`terminal_class`）。失败、败北时照旧只比结局（`terminal_not_compared`）。
- **差异明细**：有差异的步写进 `diffs.jsonl`（每处差异的路径与两边的值；终局比较的行带 `terminal: true`），`python3 -I tools/lockstep_diffs.py summary|steps|exits` 汇总、列步、列「没比到」的出口。
- 复现包：`--anchor step` 沿用原来的 `repro/<类>/`；连走模式只给实质层和未分层的类存包，放在 `repro/subst/<类>/`、`repro/other/<类>/`（`--repro-book` 时记账层另存 `repro/book/<类>/`），另带 `r_k.json`（Rust 在本步之前的状态）与归一化后的比较副本 `r_k1.norm.json` / `s_k1.norm.json`；`step-request.json` 是实际发出的请求（replay 时含对齐状态与对齐后的全部动作），可直接 `sts2 step-host`。
- 专项场景：`--scenario-set paels-eye`（`PaelsEyeScenarios.cs`）构造 PaelsEye 的触发 / 不触发 / 第 1 回合例外 / 自动打出 / 与其它回合结束效果叠加，代替上游生成器。
- 汇总多出：`layers:`（各层有差异的步数、实际费用比较步数）、`anchors:`（对齐次数按原因）、`divergences=… fights_diverged=…`、每场首次发散的步/回合/类、全部发散事件。

```bash
tools/lockstep-host/run.sh fr-fight-20 --lockstep --fights 20 --seed 4026 --max-turns 30 --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --anchor fight --out $PWD/target/lockstep/fr-fight-20
```

结果见 `docs/LOCKSTEP-FREERUN-2026-11-30.md`。

## 求解器对比（`--versus`）

同一批真游戏根（与 `--lockstep` 同一套场景，开战后第一个玩家回合取根），在模组默认设置下（只改「最长求解秒数」= T 与并行度）分别跑 C# `HotSearchCoordinator.Solve` 和 Rust 求解入口（子进程 `sts2 solve-host`，请求照 `SolverController` 用 `InCombatRustKernelPolicyMapper` + 抓取器构造），Rust 路线用 `InCombatRustKernelResultMaterializer` 在 C# HotKernel 上回放验证。设计、近似与结果见 `docs/VERSUS-2026-11-30.md`。

```bash
tools/lockstep-host/run.sh versus-t5 --versus --sts2 $PWD/target/release/sts2 --budget-s 5 --dop 4 --fights 50 --seed 4026 --out $PWD/target/lockstep/versus-t5
```

```bash
python3 tools/lockstep-host/versus_report.py target/lockstep/versus-t5/results.jsonl --json target/versus/summary.json
```

| 参数 | 默认 | 含义 |
|---|---|---|
| `--budget-s T` | 5 | 模组设置「最长求解秒数」（1..600），C# 与 Rust 的时间预算都由它决定 |
| `--dop N` | 4 | 模组设置的并行度 |
| `--configs` | `cs,rust-prod,rust-best` | 要跑的配置；`rust-best` = 生产请求上改 `beamWidth`/`maxExpandedNodes` |
| `--best-beam W` / `--best-nodes N` | 90 / 2000000 | `rust-best` 的两个值（POLICY-LAB 的最佳） |
| `--fights` `--seed` `--phase` `--max-turns` | 50 / 4026 / all / 30 | 同 `--lockstep` |
| `--only-fight I` | 无 | 只跑第 I 场（取证用，另存该场的生产策略） |
| `--bundles DIR` | 无 | 改用恢复出的原局：DIR 下每个子目录是一个已解开的社区对局包（见下一节），每场先恢复再对比；此时 `--fights/--seed/--phase` 不起作用 |
| `--only TAG,...` | 无 | 配合 `--bundles`，只跑这些子目录 |
| `--force-theft` | 关 | 偷窃遭遇（`theftPolicy` 非空，即 `PreserveResources`）也构造 Rust 请求。上游 `InCombatRustKernelEligibility.AssessSearchPolicy` 对任何非空 TheftPolicy 都判不支持，`TryBuildPolicy` 因而返回空；打开后用去掉 TheftPolicy 的策略快照调同一个 `TryBuildPolicy`，再把 `theftPolicy` 改回真实设置、`potionPolicy` 按上游同一规则改成 `Smart`（`VersusRunner.BuildTheftRequest`）。结果行多 `forcedTheft`、`rustPolicyUnsupportedUpstream`。只影响我们的工具链，上游模组仍把偷窃遭遇交给 C# |
| `--specs LIST` | 无 | 改用上游「生成场景规格」文件建局（与上游 `--bench-corpora` 同一套建局代码：`GeneratedScenarioSetup.Prepare` → 进房 → `InjectInitialStateAsync`，第一个玩家回合取根）。LIST 是逗号分隔的规格文件、目录（取其中 `*.json`）或 `.txt` 清单（每行一个路径，相对路径按清单所在目录解析）；`tag` = 规格文件名（不含扩展名），结果行另记 `specPath`、`fixedBudget`、`budgetOverrideMs`（核对建局没打开固定预算）。此时 `--fights/--seed/--phase` 不起作用，最多 200 场；不能与 `--bundles` 同时给 |

上游固定评测根（`coverage/corpora/novelty/dev-*.json`、`holdout-*.json`、`coverage/corpora/strategy/roots/GA-*-spec.json`）上的对比：

```bash
tools/lockstep-host/run.sh cv-fixed --versus --specs $PWD/target/lockstep/corpora-versus/fixed-specs.txt --budget-s 30 --dop 4 --configs cs,rust-prod --sts2 $PWD/target/release/sts2 --out $PWD/target/lockstep/corpora-versus/fixed
```

产物：`results.jsonl` 每场一行（开战生命/药水、各配置的状态、耗时、节点、裁判结局 `judge*`、与包里记录同口径的 `projectedBattleHpLost`、Rust 自称结局 `claim*`、自回放结局 `replay*`、拒绝原因；`--bundles` 时另有 `restoreStage1/2`、`turn1PilesMatch`），`policy-prod-f00.json` 是第 0 场的生产策略，`work/` 是最近一次的请求与响应，`logs/` 是模组日志。

另外每场多写三类文件（老师路线与逐步取证用，见 `docs/CSHARP-TEACHER-2026-11-30.md`）：

| 文件 | 内容 |
|---|---|
| `teacher/<场>.json` | C# 路线（`SolverResult.BestNode.Actions`）转成的宿主轨迹（与 Rust 响应的 `actions` 同形：牌按「手牌里第几张同 ID 牌」+ 升级 + 附魔，目标按 combatId，药水按栏位 + ID，选择按牌堆 + 同键次序；选择顺序 = 动作内的主/嵌套选择在前、`TurnStartChoices` 在后）、用 Materializer 的解析在 HotKernel 上逐动作回放的每步局面摘要 `hotSteps`、C# 裁判结局。结果行里的 `teacherStatus` = `ok` 表示轨迹回放的胜负/终局生命/用药与 C# 裁判一致 |
| `rustroute/<配置>/<场>.json` | Rust 路线的轨迹、Rust 自称终局、HotKernel 逐步摘要（被拒绝的路线摘要只到停下的那一步） |
| `requests/<配置>/<场>.json` | 本场实际发给 `sts2 solve-host` 的请求 |

`sts2 teacher-convert <宿主请求或根> <上面任一轨迹文件>` 在 Rust 内核上把轨迹解析成 `PlannedAction` 并逐步回放，输出同形的逐步摘要；`tools/csharp_teacher.py` 做批量转换、逐步找第一处分歧、以 C# 路线为参照的审计。

- 离线宿主里不能调 `InCombatRustKernelEligibility.AssessHostEligibility`（段错误），所以没做游戏内的准入检查。
- 设环境变量 `VERSUS_TRACE=1` 会在标准错误打印每场的进度点（定位崩溃用）。
- 原局上的汇总加 `--manifest corpus/restored/manifest.json`，多一段与包里旧求解器/更优路线预测的并排（仅供参考）。

## 同时间对比（`--timed-versus`）

同一个真实根、同样的墙钟预算与并行度，C#、Rust 单次搜索、Rust 含逐回合重解（重解算在同一个预算里）各跑若干次，路线都交给同一个裁判（Rust 内核进程内回放，v2 口径）。设计、现状差距、小样验证与正式测量的命令见 `docs/TIMED-VERSUS-2026-12-01.md`。

```bash
TAGS=$(python3 -I tools/lockstep-host/timed_versus.py restored-tags)
tools/lockstep-host/run.sh timed-restored-b500 --timed-versus --sts2 $PWD/target/release/sts2 --bundles $PWD/target/restore/bundles --only $TAGS --budgets-ms 500 --repeats 3 --dop 4 --configs cs,rust-single,rust-refine --policy-dir $PWD/tools/policy-lab/policies --out $PWD/target/lockstep/timed-restored
python3 -I tools/lockstep-host/timed_versus.py report target/lockstep/timed-restored/results.jsonl --json target/lockstep/timed-restored/summary.json
```

| 参数 | 默认 | 含义 |
|---|---|---|
| `--bundles DIR [--only TAG,...]` / `--gatekeeper 列表` | 二选一 | 恢复出的原局 / 守门语料（列表由 `timed_versus.py gatekeeper-sample` 写，入库一份 `gatekeeper-sample-60.txt`） |
| `--budgets-ms` | `500,3000,30000` | 各档墙钟预算。C# 用 `BudgetOverrideMilliseconds`，Rust 用 `sts2 solve --total-ms` |
| `--grace-ms` | max(50, B/10) | 硬停余量：到 B + 余量时 C# 取消（用阶段性结果）、Rust 置取消标志 |
| `--repeats` | 3 | 每根每档每个配置的次数（报告取中位） |
| `--dop` | 4 | 两边的并行度 |
| `--configs` | `cs,rust-single,rust-refine` | 另有 `rust-prefine`（`sts2 solve --refine-mode parallel`，并行重解）、`rust-host`（游戏内入口 `solve-host`，现默认主求解 + 并行重解 3 回合、有硬停）、`rust-host-single`（`solve-host --no-refine`，只有单次、无硬停，旧的 `rust-host`） |
| `--refine-turns` / `--main-share` | 3 / 0.7 | `rust-refine` / `rust-prefine` / `rust-host` 的重解回合数与主求解占预算的比例 |
| `--refine-lanes` / `--refine-openings` | 4 / 1 | `rust-prefine` 的同时重解路数与多开局候选个数；见 `docs/PARALLEL-REFINE-2026-12-01.md` |
| `--host-refine-lanes` | 3 | `rust-host` 传给 `solve-host` 的路数（宿主入口只沿主路线重解） |
| `--warmup` | 2 | 开测前在第一场上跑几次 C#（每次 3 秒，不记录） |
| `--policy-dir` | 工程的 `tools/policy-lab/policies` | Rust 用的 `prod.json` / `prod-boss.json` |

产物（`--out`）：`results.jsonl`（每次运行一行，逐条追加；重跑同一命令跳过已有的（场，档，次，配置））、`requests/<场>.json`（按当时真游戏状态写的宿主请求，Rust 从它导入）、`routes/<配置>/<场>-b<B>-r<次>.json`（路线；C# 另有 `.judge.json` 裁判结果）、`logs/`。

## 恢复社区对局包（`--restore-bundle`）

把社区公开的对局包恢复成原局第 1 回合可操作的真游戏战斗，逐场核对并导出根。设计与实测见 `docs/RESTORED-CORPUS-2026-11-30.md`，导出的语料见 `corpus/restored/README.md`。

```bash
# 1) 解包（去重到 65 场，每场一个新目录；目标目录必须不存在）
python3 -I tools/restore_bundles.py extract .local/community-tasks/dl . target/restore/bundles
# 2) 恢复 + 抓取 + 导出
tools/lockstep-host/run.sh restore-all --restore-bundle $PWD/target/restore/bundles --out $PWD/target/restore/all
# 3) 逐字段核对、Rust 导入检查、写语料
python3 -I tools/restore_bundles.py report target/restore/all target/restore/bundles > target/restore/all-report.json
python3 -I tools/restore_bundles.py import-check $PWD/target/release/sts2 target/restore/all target/restore/import-check.json
python3 -I tools/restore_bundles.py manifest target/restore/all-report.json target/restore/all target/restore/bundles/index.json corpus/restored target/restore/import-check.json
```

| 参数 | 默认 | 含义 |
|---|---|---|
| `<目录>...` | — | 对局包目录（含 `replay/checkpoint.json`），或含多个这种子目录的目录；不接受 zip |
| `--out DIR` | `restore-out` | 每场一个子目录 |
| `--only TAG,...` | 无 | 只跑这些子目录 |
| `--no-fix` | 关 | 只走上游恢复，不还原牌序/洗牌流（对照用） |
| `--no-stage2` | 关 | 不做第 1 回合的第二级纠正 |
| `--budget-s T` / `--dop N` | 30 / 4 | 导出的宿主请求里的预算与并行度（模组默认设置） |

每场产物：`result.json`（恢复报告：各级重排/纠正记录、上游对账、导出状态）、`restored-replay-state.json` 与 `restored-combat-start.json`（模组自己的 replay-state 抓取器在第 1 回合可操作时、开战时抓的状态，与包里同格式）、`restored-stamp.txt`（续用戳）、`root.json`（`sts2 solve`/`bench` 读的根）、`host-request.json`（`sts2 solve-host` 请求）。

恢复流程：反射调用上游宿主的 `LoadBundle` + `RestoreBundleToTurn1Playable`（不改上游）。存档层是 `GameBootstrap` 装的 `MemorySaveStore`，`ShouldSave=false`；本模式新写的部分只读包内文件、只往 `--out` 写，不碰存档目录，不往上游副本写日志（模组日志改到 `--out/logs`）。在其上补：

- `CombatSetUp`（开战洗牌之后、开战钩子之前）与 `CombatBegan`（开战钩子之后、第 1 回合抽牌之前）各按包里 `combat_start` 的有序抽牌堆重排一次，并覆盖洗牌随机数流；`CombatBegan` 时另按 `combat_start` 的 run-state 覆盖全部跑局随机数流，并按位置对齐开战钩子随机升级的牌（`STONE_CRACKER`）。
- 第 1 回合可操作时手牌/各牌堆仍与包里第 1 回合检查点不一致才做第二级：跨堆挪牌、替换战斗中生成的牌、按第 1 回合 run-state 覆盖随机数流、按录制恢复费用修正。每一项都记在 `result.json`，汇总进 `manifest.json` 的 `corrections`。
- v0.111.0 的自定义模式存档（`game_mode=custom`，无修饰）在 v0.114.0 反序列化不了：改成 `standard` 写一份副本到 `--out/<场>/` 再恢复（原包不动），记为存档迁移。

## 回放给定路线（`--replay-routes`）

把 Rust 求解器给出的整条路线放回真游戏里走一遍，确认路线在真游戏里成立。真游戏一侧用上一节的恢复流程把原局带到第 1 回合可操作；Rust 一侧从路线求解时的同一份根（`tools/batch_bench.py prepare-host` 平铺的宿主请求）出发，每步以「根 + 已走过的全部动作 + 本步」一次 `sts2 step-host` 连走，**从不按真游戏重新对齐**。每步用 `--lockstep` 的同一套比较（`diff-state --canonical`、实际费用、实质 / 记账 / 未分层三层）比较 R_{k+1} 与 S_{k+1}，最后比结局。设计与结果见 `docs/REPLAY-IN-GAME-2026-12-01.md`。

```bash
# 1) 根与路线：生产配置现解（并行度 1、不限时），再加参照表
python3 -I tools/batch_bench.py prepare-host -o target/replay/hostroots
python3 -I tools/batch_bench.py run --host-roots target/replay/hostroots --out-dir target/replay/solve --jobs 2 --timeout 600 --config 'prod-r0=PROD --dop 1' --config 'prod-r3=PROD --dop 1 --refine-turns 3'
python3 -I tools/lockstep-host/replay_routes.py build --source prod-r0=target/replay/solve/prod-r0.json --source prod-r3=target/replay/solve/prod-r3.json --source ref=corpus/restored/reference.json --hostroots target/replay/hostroots -o target/replay/routes.json
# 2) 回放（逐条写 results.jsonl，已有的（根，来源）跳过，可续跑）
tools/lockstep-host/run.sh replay-all --replay-routes --routes $PWD/target/replay/routes.json --bundles $PWD/target/restore/bundles --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/replay/all
# 3) 汇总
python3 -I tools/lockstep-host/replay_routes.py report target/replay/all/results.jsonl --json target/replay/summary.json --md target/replay/table.md
```

| 参数 | 默认 | 含义 |
|---|---|---|
| `--routes FILE` | 必填 | 路线文件（`replay_routes.py build` 生成）：每条 `name`、`source`、`bundle`（对局包目录名）、`root`（求解用的根）、`actions`（Rust 动作，牌柄对应 `root` 导入后的状态）、`claim`（Rust 自称的胜负 / 终局生命 / 最大生命 / 用药） |
| `--bundles DIR` | 必填 | 已解开的对局包目录（同 `--restore-bundle`） |
| `--sts2 PATH` / `--ignore-file PATH` | 必填 / 无 | 同 `--lockstep` |
| `--only NAME,...` / `--sources LABEL,...` | 全部 | 只跑这些根 / 这些来源 |
| `--max-steps N` | 600 | 每条路线最多步数 |
| `--out DIR` | `replay-out` | 产物目录 |

映射（柄号取 Rust 当前状态 R_k；任何一处映射不上都报出原因并停在那一步，不猜）：

- 出牌：R_k 手牌里该牌柄的位置，真游戏同位置的牌身份键（`PickMapping.cs` 的键，不含费用）必须相同；不同（手牌已分歧）时按「同键名次」找第几张同样的牌，记一条 `notes`；仍找不到 → `live_map_fail`。
- 目标：R_k 里该生物的 `combatId`；玩家目标传无目标（同上游 `BindToLiveAction`）；真游戏里找不到或已死 → `live_map_fail`。药水：槽位 + 药水 ID。
- 选牌：本步有 n 个选择时，先用前 0…n−1 个选择各请求 Rust 一次，拿到每个 `NeedsChoice` 窗口，把路线选中的候选记成（牌堆、身份键、同键名次 / 生成候选下标）；真游戏每次调选择器时按同一身份在候选里找（`RouteCardSelector`）。Rust 强制窗口（候选 ≤ 最少选数）真游戏没问时跳过；真游戏强制窗口 Rust 没有对应时按原版全选；其余对不上 → `pick_map_fail`。
- 结局：胜利时原版在回到宿主之前已做完 `Hook.AfterCombatEnd`（燃烧之血回血等）和 `AfterCombatVictory`，Rust 的 `CombatEnded` 状态与求解器口径都不含这些。宿主用 Harmony 前缀在 `Hook.AfterCombatEnd` 入口记下玩家生命、最大生命、金币、药水作为「战斗结束时」的结局，与 Rust 比；战后的值另记 `afterHp` 等。
- 终局摘要（`docs/TERMINAL-SUMMARY-2026-12-01.md`）：Rust 最后一步响应带 `terminalSummary` 时，同一个 `Hook.AfterCombatEnd` 前缀还记下 12 条跑局级与 4 条玩家级随机数流的计数、牌组（ID、升级、附魔与层数、牌在具体类型上声明的 int / bool 私有字段）、遗物的 `[SavedProperty]` 跨战计数、药水栏与「战斗中生成」标记（`Player.AddPotionInternal` 的只读后缀按实例记下这场战斗加进栏的药水），以及房间里「偷回的金币」额外奖励之和；结果行的 `summaryCmp` 逐项给 `{ok, diffs}`：`rngRun`（终局计数与消耗）、`rngPlayer`（只比消耗：恢复不还原玩家级流的绝对计数）、`deck`（Rust 终局牌组 + `returnedByThiefDeath` 对真游戏牌组）、`deckFields`（内核有、真游戏同名的牌组牌私有字段）、`relicCounters`（内核追踪了的跨战计数；没追踪的列在 `relicCountersUntracked`）、`potions`、`recoverableGold`（只在胜局比）。败局不经过 `Hook.AfterCombatEnd`，取当时的值。

每条路线的状态：`completed`（走完，战斗结束）、`rust_route_broken`（路线在当前内核上就走不通：动作非法、要的选择与路线不符，多见于旧内核建的参照表路线）、`live_map_fail`、`pick_map_fail`、`live_rejected`（真游戏拒绝执行，如 `TryManualPlay` 返回 false）、`route_unfinished`（路线走完战斗没结束）、`error`。

产物：`results.jsonl` 每条路线一行（恢复忠实度 `rootDiffSubst/rootDiffOther`、状态与停下的步、第一处实质分歧的步 / 回合 / 动作 / 差异类、有实质差异的步数、真游戏结局 `live`、Rust 现走结局 `rust`、自称 `claim`、`notes`）；`steps.jsonl` 每步一行；`routes/<根>--<来源>/` 下有开局根与 S_0 的差异 `root-diff.json` 和第一处实质分歧的包 `first-div-sNNN/`（`step-request.json` 可直接 `sts2 step-host`，另有 `s_k.json`、`r_k1.json`、`s_k1.json`、`diff.json`）。

## 在随机场景 / 规格场景上回放路线（`--replay-scenario-routes`）

与 `--replay-routes` 相同（映射、逐步比较、结局口径都一样），只是真游戏一侧不恢复社区对局包，而是重建 `--versus` 用过的场景：随机场景按 `--fights/--seed/--phase/--max-turns` + 场号重建，规格场景用 `--versus --specs` 的同一个建局函数。另在 `Hook.AfterCombatEnd` 入口记真游戏的手牌、各牌堆张数、打出区、星、能量、金币（`livePilesAtEnd`），与 Rust 最后一步的同形摘要（`rustPilesAtEnd`）并排，用来裁决终局牌堆 / 星 / 能量的分歧。单条路线的流程是 `RouteReplay.cs` 的 `ReplayOne` 的副本（`ScenarioRouteReplay.cs`，只换了开局一段）。

```bash
# 1) 从 --versus 的产物生成路线文件（随机场景给 --seed，规格场景给 --spec-dir）
python3 -I tools/lockstep-host/scenario_routes.py build --versus-dir target/lockstep/versus-x --seed 9101 --tags TAG1,TAG2 --work target/lockstep/routes-x -o target/lockstep/routes-x.json
# 2) 回放
tools/lockstep-host/run.sh replay-x --replay-scenario-routes --routes $PWD/target/lockstep/routes-x.json --sts2 $PWD/target/release/sts2 --ignore-file $PWD/tools/lockstep-host/ignore.txt --out $PWD/target/lockstep/replay-x
```

参数：`--routes`（必填）、`--sts2`（必填）、`--ignore-file`、`--only NAME,...`、`--sources LABEL,...`、`--max-steps N`、`--out DIR`。产物同 `--replay-routes`（`results.jsonl`、`steps.jsonl`、`routes/<场>--<来源>/`），结果行另有 `scenarioTag`、`livePilesAtEnd`、`livePilesAfter`、`rustPilesAtEnd`。

## 动作与选牌怎么映射

- 出牌：牌柄取 R_k（逐步模式下就是 S_k）的 `player.handHandles[手牌下标]`。抓取器按 `pcs.Hand.Cards` 的顺序列手牌，和真游戏执行时用的下标同源；映射后核对牌 ID、升级，以及附魔、苦痛、有效关键词等身份字段（`PickMapping.cs` 的身份键，不含费用）。同位置身份不同按连走已发散处理（`map_fail`，记一次「映射」发散并用 S_k 重新对齐），不改用别的位置。目标柄按 `combatId` 在 S_k 的 `creatures` 里查。
- 药水：`potionSlot` 就是槽位下标。自用药水在真游戏里是 `EnqueueManualUse(null)`，由游戏自己落到使用者身上；Rust 则要求显式给出玩家柄。所以只在 Rust 报「requires a player target」时，把目标补成 S_k 里的玩家柄重试一次，计数为 `potion_self_target_filled`。
- 选牌（2026-12-01 起，见 `docs/LOCKSTEP-PICK-MAPPING-2026-12-01.md`）：真游戏先执行本步，选法仍是 HotKernel 的选牌；外包的 `RecordingCardSelector` 记下每个窗口真游戏实际选中的牌在那一刻的牌堆、位置和身份键。之后 Rust 每返回一次 `NeedsChoice`，就按身份键 + 牌堆 + 同键名次在候选里找下标，并进 `choices` 后把整步重跑。
  - 身份键 = 牌 ID | 升级 | 当前实际费用（能量/星）| 附魔（ID、层数、状态）| 苦痛（ID、层数）| 有效关键词（本地 ∪ 外加 − 外减）| 下次打出消耗 | 重放次数 | 本回合保留 / 奇巧。
  - 键不唯一（同堆完全相同的副本）：取同键名次相同的那张，对不上取第一张。
  - 找不到：跳过，原因「选牌映射失败:…」，计数 `pick_map_fail`，明细 `pick_map_fail_detail`，存包 `repro/pick/`。
  - Rust 窗口候选数 ≤ 最少选数：按原版自动全选（真游戏此时不调选择器）。Rust 还在问而真游戏已没有窗口：跳过，原因「选牌未支持:真游戏没有对应的选择窗口」，计数 `pick_extra_rust_windows`。其余情形计入 `pick_note`。

## 忽略名单（`ignore.txt`）维护规则

1. 只收「天生不可比」的字段，并且要实测或读码确认过，比如 M1 往返里每步都出现，或者某个字段只有一边会导出。
2. 每条上方写一句理由，说明依据是哪段代码或哪次实测。
3. 拿不准的不加，留作差异，在报告里标「未归因」。确认是 Rust 内核错误的绝不加，这类记到 `docs/KNOWN-ISSUES.md`。
4. 柄号重编、关键词顺序、默认值私有字段这类比较口径问题，在 `sts2 diff-state --canonical` 里统一处理（见 `sts2-cli/src/canonical.rs` 和 `docs/LOCKSTEP-2026-11-30.md` 的字段表），不靠忽略名单。
5. 每次运行的汇总都会列出各条模式忽略了多少处，便于发现某条忽略的范围过大。

## 已知限制

- `act_index/map_col/map_row`：抓取的状态里没有这三个字段（`LiveStateJson` 现在有，但只有 Rust 导出才写），`sts2 step` 导入后为 0。现在默认改用 `sts2 step-host` 写进静态上下文，20 场逐步对拍里新生成怪物 RNG 的差异（D 类，6 步）消失。`--step-cmd step` 仍是旧行为。
- 子进程方式每步约 20–60 ms，50 场大约 80 s。
- 只覆盖上游模糊测试生成的单人场景，只走 HotKernel 选得出来的动作。
