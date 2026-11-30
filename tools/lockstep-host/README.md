# lockstep-host：Rust 内核 vs 真游戏锁步对拍

一个 C# 控制台程序。它在普通 .NET 进程里跑真游戏 `sts2.dll` 的战斗逻辑，这部分完全照搬上游离线宿主 `OfflineSearchHarness`。Rust 内核作为旁路的被测对象接入，每一步都和真游戏比一次。

- **主线**照搬上游 `--fuzz-combat`。场景由 `FuzzScenarioGenerator` 生成，动作和选牌由 C# HotKernel 做覆盖引导的随机选择，`RealCombatDriver` 负责在真游戏上执行。上游的私有辅助方法从外部调不到，所以这里逐字复制了几段，代码里标着「复制自上游」。同种子下，动作序列与上游 `--fuzz-combat` 完全相同（20 场都是 480 步）。
- **旁路**的流程：
  1. 在步边界抓真游戏状态 S_k（`InCombatLiveStateCapturer.Capture`），并入 `CaptureHostMetadata`。
  2. 把本步动作换成 `OracleActionJson`，柄号从 S_k 里取。
  3. 用子进程调 `sts2 step`，得到 R_{k+1}。
  4. 真游戏执行同一动作后，再抓一次 S_{k+1}。
  5. 用 `sts2 diff-state --canonical --json --ignore-file ignore.txt R_{k+1} S_{k+1}` 比较两者。

  Rust 的结果不会写回主线。每一步都从真游戏状态重新出发，所以一处差异不会累积到后面的步。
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
| `--fights N` | 5 | 场数，上限 50 |
| `--seed S` | 4026 | 场景与选动作的种子，与上游 `--fuzz-combat` 同义 |
| `--phase P` | all | `all` `sweep` `synergy` `high-risk` |
| `--max-turns T` | 30 | 每场最多回合数 |
| `--sts2 PATH` | 必填 | `sts2` 可执行文件 |
| `--ignore-file PATH` | 无 | 传给 `diff-state` 的忽略名单 |
| `--mode capture\|diff` | diff | `capture` 只做抓取、导入与往返；`diff` 做锚定对拍 |
| `--export-roots DIR` | 无 | 每场第 0 步的 S_0（已并入元数据）存成 `DIR/fNN-<场景>.json` |
| `--max-repro-per-class N` | 1 | 每类差异最多保存几个复现包 |
| `--out DIR` | `./lockstep-out` | 产物目录 |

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

## 动作与选牌怎么映射

- 出牌：牌柄取 S_k 的 `player.handHandles[手牌下标]`。抓取器按 `pcs.Hand.Cards` 的顺序列手牌，和真游戏执行时用的下标同源；映射后还会核对牌 ID。目标柄按 `combatId` 在 S_k 的 `creatures` 里查。
- 药水：`potionSlot` 就是槽位下标。自用药水在真游戏里是 `EnqueueManualUse(null)`，由游戏自己落到使用者身上；Rust 则要求显式给出玩家柄。所以只在 Rust 报「requires a player target」时，把目标补成 S_k 里的玩家柄重试一次，计数为 `potion_self_target_filled`。
- 选牌：Rust 每返回一次 `NeedsChoice`，就拿 HotKernel 选中的牌（牌 ID、升级、同键出现次序）去 Rust 的候选里找下标，并进 `choices` 后把整步重跑。映射不上时跳过，原因记为「选牌未支持」。

## 忽略名单（`ignore.txt`）维护规则

1. 只收「天生不可比」的字段，并且要实测或读码确认过，比如 M1 往返里每步都出现，或者某个字段只有一边会导出。
2. 每条上方写一句理由，说明依据是哪段代码或哪次实测。
3. 拿不准的不加，留作差异，在报告里标「未归因」。确认是 Rust 内核错误的绝不加，这类记到 `docs/KNOWN-ISSUES.md`。
4. 柄号重编、关键词顺序、默认值私有字段这类比较口径问题，在 `sts2 diff-state --canonical` 里统一处理（见 `sts2-cli/src/canonical.rs` 和 `docs/LOCKSTEP-2026-11-30.md` 的字段表），不靠忽略名单。
5. 每次运行的汇总都会列出各条模式忽略了多少处，便于发现某条忽略的范围过大。

## 已知限制

- `act_index/map_col/map_row` 进不了 `sts2 step`，因为 `LiveStateJson` 没有这三个字段，导入时固定为 0。凡是依赖它们的效果都不可比，例如新生成怪物的 RNG 种子。
- 子进程方式每步约 20–60 ms，50 场大约 80 s。
- 只覆盖上游模糊测试生成的单人场景，只走 HotKernel 选得出来的动作。
