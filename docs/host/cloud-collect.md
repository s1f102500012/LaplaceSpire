# 搬到租用的 Linux 机器上批量采数据

目标：把整局外壳（`tools/laplace-host/`）与 Rust 战斗内核搬到多核 x86_64 Linux 租用机上，批量采几十万场战斗的数据。本文写可行性结论、要带哪些文件、怎么打包、怎么在远端起、自检怎么看、结果怎么收回与校验、资源估算，以及没验证的部分。

实测日期 2026-12-01，基线提交 089fa23（main），游戏 v0.114.0，本机 macOS（Apple Silicon，12 核 24 GB）。

## 1. 结论

| 问题 | 结论 | 依据 |
|---|---|---|
| 外壳能不能在 Linux 的 .NET 9 上跑 | **能**（arm64 Linux 容器实测；x86_64 Linux 没有实测） | 第 2、3 节：游戏托管程序集全是纯托管代码，没有用到游戏 PCK、本地化文件、存档；`0Harmony.dll` 里自带 Linux arm64 / x86_64 的原生小助手；Steamworks、Sentry 的原生库从不加载 |
| Rust 内核能不能在 Linux 上构建 | **能**：`cdylib` 产出 `libsts2_combat_rs.so`，无 build.rs、无链接参数、无自定义分配器 | 读码；arm64 Linux 容器实测构建（离线） |
| arm64 macOS 与 Linux 的求解结果是否逐值相同 | arm64 Linux：**实测逐值相同**（见第 8.1 节）；x86_64：读码判断风险低，**上机自检会逐根比对** | 第 4 节 |
| 要带哪些游戏 / 模组文件 | 9 个游戏托管程序集 + RitsuLib 5 个（只有构建时要）+ `CombatSolver.dll`，合计约 25 MB | 第 2 节，lsof 实测 + 引用闭包 |

## 2. 最小文件清单

外壳运行时实际打开的文件用 `lsof` 实测（本机经保护层跑一次 `catalog` + 一局 60 步、6 场战斗的启发式），再用 `System.Reflection.Metadata` 列出这些程序集的引用闭包补上「懒加载、这次没走到」的依赖。

| 文件 | 来源 | 运行时加载 | 构建时引用 | 说明 |
|---|---|---|---|---|
| `sts2.dll` | 游戏 `data_sts2_macos_arm64/` | 是 | 是 | 游戏逻辑 |
| `GodotSharp.dll` | 同上 | 是 | 是 | 只用到托管部分；Godot 原生层由 Harmony 绕过（上游 `GameBootstrap.cs`） |
| `0Harmony.dll` | 同上 | 是 | 是 | 内嵌 `exhelper_{linux,macos}_{arm64,x86_64}`，运行时解到 `/tmp/mm-exhelper.*` |
| `Sentry.dll`、`Sentry.Godot.dll` | 同上 | 是（只加载托管代码） | — | 原生 Sentry 不加载；离线宿主不初始化上报 |
| `Steamworks.NET.dll` | 同上 | 是（只加载托管代码） | — | `libsteam_api` 从不加载（存档层换成内存实现 `MemorySaveStore`） |
| `SmartFormat.dll` | 同上 | 是 | — | |
| `SmartFormat.ZString.dll`、`System.IO.Hashing.dll` | 同上 | 这次没加载 | — | 引用闭包里有、不在 .NET 共享框架里，保险起见带上 |
| `STS2-RitsuLib*.dll`（5 个）+ `RitsuLib.References.props` | 创意工坊 RitsuLib | 没加载 | 是 | `CombatSolver.dll` 引用 `STS2-RitsuLib.Runtime`，带上 |
| `CombatSolver.dll` | `upstream/CombatSolver` 构建产物 | 是 | 是 | 上游模组 |

**不需要**：游戏 PCK、`localization/`、任何 `.json` 数据文件、游戏自带的 `System.*.dll`（用机器上的 .NET 9 共享框架）、原生库（`libgodot`、`libsteam_api`、`libsentry`）、存档目录。

源码方面：仓库本身（公开）+ `upstream/CombatSolver` 固定提交 `b3398d8e`（外壳编译时链接上游 `tools/search/OfflineSearchHarness/*.cs`；上游是 MIT 公开仓库，不在本仓库里）。构建还要 NuGet 包 `Krafs.Publicizer 2.3.0` 和 Rust 依赖（`make_bundle.sh` 都打进运行包，远端构建不连网）。

## 3. 写死 macOS 的地方

| 文件 | 行 | 是什么 | Linux 上怎么办 | 本次改了没有 |
|---|---|---|---|---|
| `python/laplace/host_client/client.py` | 12–13 | `.dylib` 路径 | 新文件 `platform_paths.py` 按平台选 `.so`，`LAPLACE_RUST_LIB` / `LAPLACE_HOST_DLL` 可覆盖 | 改（两行换成一行导入） |
| `python/laplace/host_client/guard.py` | 9–14、17–21 | 存档、游戏、mods 目录是 macOS 路径；`pgrep -x "Slay the Spire 2"`（Linux 的 pgrep 只比 15 字节进程名，永远匹配不上还报警告） | 按平台选（Linux：`~/.local/share/SlayTheSpire2`、`~/.local/share/Steam/…`），Linux 上可用 `LAPLACE_GUARD_SAVE_DIR` / `LAPLACE_GUARD_GAME_DIR` 覆盖；Linux 上扫 `/proc/*/comm` 查游戏进程 | 改；macOS 上路径逐字不变、不受环境变量影响 |
| `tools/laplace-host/run.sh` | 1、7、15–21 | `#!/bin/zsh`、zsh 专用 `${0:A:h}`、BSD `stat -f`、macOS 路径 | 换 bash；`stat -c`；Linux 路径 | 改；macOS 上快照输出逐字节相同（实测比对 5308 + 503 行） |
| `tools/batch_bench.py` | 43、70、202 | `/usr/bin/time -l`（GNU time 不认 `-l`，每根都会失败）、`vm_stat` | 只在 macOS 用 `time -l`；Linux 读 `/proc/meminfo` 的 `MemAvailable` | 改 |
| `tools/laplace-host/LaplaceHost.csproj` | 37–44 | 游戏 / RitsuLib / CombatSolver 的缺省路径是 macOS Steam | 不改：`remote_setup.sh` 生成被忽略的 `local.props` 覆盖 | 不改 |
| 外壳 `runtimeconfig.json` | — | 构建时写死程序集目录 | 远端按 `local.props` 构建，路径就是远端的；运行时还可用 `OFFLINE_HARNESS_*` 环境变量覆盖（上游 `AssemblyBootstrap.cs` 本来就支持） | 不改 |
| `tools/lockstep-host/run.sh`、`tools/laplace-host-spike/run.sh` | — | 同 run.sh | 采数据用不到，未改 | 不改 |
| `sts2-ffi/tests/resident_memory.rs` | 9、36 | `mach` 调用 | 只是测试，Linux 分支已写好 | 不改 |
| `tools/batch_bench.py` 的 maxRssMb | — | 按 macOS 字节解析 | Linux 上不记 | — |

外壳 C# 侧没有平台相关的 P/Invoke：唯一的原生调用是 `RustKernelBridge.cs` 按构造时给的绝对路径 `NativeLibrary.Load`，C ABI 长度用 `nuint` 对 Rust 的 `usize`，两边都是 64 位。

## 4. 跨架构结果一致性（读码判断）

内核与搜索的结果要在 arm64 macOS 与 x86_64 Linux 上逐值相同（节点数、路线）。逐项看过的来源：

| 来源 | 判断 | 说明 |
|---|---|---|
| 浮点 | 低风险 | 搜索 / 内核里没有 `mul_add`、`powf`、`exp`、`ln`、三角函数；只有四则运算、取整与 `total_cmp`，IEEE 下逐位相同。战斗数值用 `rust_decimal` 定点 |
| 哈希值 | 低风险 | 规范键 / 置换表用 xxh64（显式小端读）；ahash 一律固定种子，两边都走软件实现。**不要加 `RUSTFLAGS=-C target-cpu=native`**（ahash 会换成 AES 实现，哈希值就变了）——`remote_setup.sh` 检测到就拒绝构建 |
| 哈希表遍历次序 | 中低风险 | hashbrown 分组宽度 x86_64 是 16（SSE2）、aarch64 是 8（NEON），长探测链 / 墓碑下槽位次序可能不同。依赖遍历次序的 `early_turn.rs` 只在限时非 0 时启用，生产配置不限时被跳过 |
| `usize` / 字节序 | 低风险 | 两边都是 64 位小端 |
| 并行 | 低风险 | 不限时下任意 `--dop` 结果逐字相同（`docs/search/dop-determinism.md`）；线程数不取机器核数决定结果。**限时一旦非 0 就会按墙钟截断，跨机器必然对不上**——采数据保持不限时 |
| 排序打平 | 中风险（与架构无关） | `sort_unstable` 打平次序可能随 rustc / std 版本变。仓库没有 `rust-toolchain`；镜像钉 `rust:1.96.0`，与本机相同；`remote_setup.sh` 版本不同就警告 |
| 随机数 | 低风险 | 种子来自状态，不读时间与地址 |
| 外壳 / 游戏代码 | 低风险 | 游戏逻辑在 .NET 上运行，随机数是游戏自己的确定性 RNG。.NET 运行时小版本不同（本机 9.0.8、镜像 9.0.23）理论上不改语义 |

结论：风险低，前提是钉同一个 rustc、不加 CPU 特性开关、不限时。剩下的不确定由上机自检兜住：自检逐根比对 64 根语料的节点数、转移数、动作序列，再比 2 局整局的结果。

## 5. 打包与部署

### 5.1 本机打包

```bash
tools/cloud/make_bundle.sh            # → target/cloud/bundle-<提交>/（已存在就拒绝）
```

- `src/`：`git archive HEAD`（只含已提交内容）+ `upstream/CombatSolver` 的 `git archive` + `.cargo-offline/`（从本机 cargo 缓存筛出的 `Cargo.lock` 依赖，约 10 MB；不用 `cargo vendor`，它要下载所有平台的包）+ `.nuget-local/`（Krafs.Publicizer）+ `BUNDLE_INFO.json`（提交哈希、工具链版本、私有文件的 sha256，不含本机路径）。
- `private/`：第 2 节的游戏 / 模组程序集与 `SHA256SUMS`，目录权限 700。

**`private/` 是游戏与模组文件：绝不入库、不进公开镜像、不上传任何公开位置，只拷到自己租的机器上，用完删除。** 仓库的 `.gitignore` 已忽略 `target/` 与 `upstream/`，运行包与上游源码都不会被提交。脚本最后会查运行包里有没有本机用户目录路径，有就报错退出。

### 5.2 远端（裸机）

```bash
rsync -a target/cloud/bundle-<提交>/ <机器>:laplace-bundle/
# 远端：
cp -a laplace-bundle/src ~/laplace
~/laplace/tools/cloud/remote_setup.sh ~/laplace ~/laplace-bundle/private [--install-toolchains]
cd ~/laplace && . target/cloud/env.sh
python3 tools/cloud/selfcheck.py --out target/cloud/selfcheck-$(date +%Y%m%d-%H%M%S) --jobs 3
```

`remote_setup.sh`：校验私有文件 sha256 → 生成 `tools/laplace-host/local.props`（被忽略）→ `cargo build --release --locked -j 3` → `dotnet build` 外壳 → 写 `target/cloud/env.sh`（`LAPLACE_RUST_LIB`、`OFFLINE_HARNESS_*`）。`--install-toolchains` 会用 rustup（钉 1.96.0）与 `dotnet-install.sh` 装到用户目录，这一项本机没有执行过。

### 5.3 远端（Docker）

```bash
docker build --network none -t laplace-collect -f laplace-bundle/src/tools/cloud/Dockerfile laplace-bundle/src
docker run --rm -v ~/laplace-bundle/private:/private:ro -v ~/out:/out laplace-collect                     # 只自检
docker run --rm -v ~/laplace-bundle/private:/private:ro -v ~/out:/out laplace-collect /out/plan --machine 0 --machines 4 --procs 30
```

镜像 = `rust:1.96.0-bookworm`（带 gcc、python3、ICU）+ 从 `mcr.microsoft.com/dotnet/sdk:9.0` 拷入的 .NET SDK；构建上下文只有 `src/`，镜像里没有任何游戏文件；Rust 库在镜像构建时编好，外壳在容器启动时编（要挂载的私有程序集）。容器入口 `container_entry.sh` 依次：构建外壳 → 自检 → 自检通过才跑分片。本机一条命令验证：`tools/cloud/docker_selfcheck.sh target/cloud/bundle-<提交>`。镜像不要推送到任何仓库。

## 6. 上机自检

`tools/cloud/selfcheck.py`（自检不过，`run_shard.sh` 拒绝开始；构建指纹变了也要重跑）：

1. **战斗语料**：`batch_bench.py` 生产配置（`PROD --dop 1`，不限时）跑 `corpus/community/scenarios` 64 根，与 `tools/cloud/reference/community-prod.json` 逐根比对胜负、节点数、转移数、v2、掉血、动作序列散列。参考合计：**64 根 64 胜、v2 1887.15、总节点 4 859 161**（macOS arm64 本机在本基线上重跑确认）。
2. **整局**：经保护层用 Balanced 跑 2 局（IRONCLAD:CLOUDCHK1、SILENT:CLOUDCHK2，进阶 10），要求 0 崩溃 / 出错 / 中止、0 场终局比较对不上，并与 `tools/cloud/reference/selfcheck-runs.json` 的胜负、幕、层、战斗数、局外步数、牌组逐值相同。

报告在 `<out>/selfcheck.json`；通过时写 `target/cloud/SELFCHECK_OK.json`。内核或外壳改动后，参考数字要在 macOS 本机用 `--write-reference` 重新生成并提交。

保护层在 Linux 上：没有游戏存档目录时打印「本机没有游戏存档目录（~/.local/share/SlayTheSpire2），跳过比对」；该目录仍记入清单，运行中若被创建仍报差异；`~/.local/share/CombatSolver`、`~/.local/share/Sentry`、`~/.cache/sentry` 照常比对（防外壳在 Linux 上往用户目录写东西）。

## 7. 批量采数据

### 7.1 计划与分片

```bash
cd python
python3 -m laplace.collect.plan ../tools/cloud/plans/link-heuristic-a10.json --out ../target/cloud/plans/link-heuristic-a10
```

计划写角色 × 模式 × 策略 × 局数、种子前缀、分片大小（例子在 `tools/cloud/plans/`）。种子名 = 前缀 + 6 位全局序号（如 `LHA000123`），整个计划里互不相同；不同计划用不同前缀，`verify` 合并时查重。分片按（任务, 模式, 进阶）分组，组内按固定次序打乱后切块（角色 / 策略混在一起，耗时均匀）。计划目录里 `plan.json` 带 `plan_hash`，结果目录记同一个哈希，改了计划不会误续跑旧结果。

任务类型：`heuristic`（调 `run_batch`）、`beam`（整局束搜索，见 7.4）是内置的；其它名字在计划的 `tasks.<名字>.command` 写命令模板（每局一个子进程，模板变量 `{python} {repo} {out} {log_dir} {seed} {character} {policy} {mode} {ascension}`，退出码 0 算成功，命令在 `{out}/results/<种子>.json` 写的结果会并进记录）。

### 7.2 跑分片

```bash
tools/cloud/run_shard.sh <计划目录> <结果根目录> --machine 0 --machines 4 --procs 30 [--retry-failed]
```

结果目录：

```
<结果根>/<计划名>/shards/<分片>/
  manifest.json        提交哈希、静态目录版本（sha256 / formatVersion / gameVersion）、外壳构建指纹（各程序集 sha256）、
                       机器信息（平台、核数、内存、主机名散列）、每次调用与每个 attempt 的起止时间、各局状态与日志相对路径
  attempt-01/          run_batch 的输出：logs/<run_id>.{combat,macro}.jsonl、runs-*.jsonl、catalog.json、shell-*.stderr.log
  attempt-02/          续跑 / 重试各开新目录，旧的不覆盖
  poisoned/attempt-NN/ 失败局与半截局的日志（data 管线按路径里的 poisoned 自动跳过）
  failed.jsonl         当前仍失败 / 缺的局
```

- 断点续跑：已有结果（ok / aborted）的局跳过；没记录的局（进程被杀、子进程崩溃后没轮到的）下次自动补；一次调用里还有没轮到的局会自动再开 attempt（最多 3 次）。
- 失败：`crash` / `error` 记为 failed，日志挪进 `poisoned/`，只在 `--retry-failed` 时重跑（每局最多 2 次）。外壳判中止（aborted）照样算数据，单独计数。
- 保护层任何一次报差异：立即停止全部分片，退出码 99。

### 7.3 收回与校验

```bash
rsync -a <机器>:out/results/ target/cloud/results/          # 各机器的分片目录互不重叠，直接合并
cd python
python3 -m laplace.collect.verify ../target/cloud/results --plan-dir ../target/cloud/plans/link-heuristic-a10 --write-index ../target/cloud/results/index.jsonl
python3 -m laplace.collect.throughput ../target/cloud/results --target-runs 2500 --cores 64
```

`verify` 查：种子重复（跨分片 / 跨计划）、同名日志多份（data 管线按文件名去重，必须先查清）、清单记了但不存在 / 存在但没记的日志、局外轨迹缺尾记、战斗日志条数与记录不符、计划里缺局或多出计划外的局；提醒失败局、中止局、终局对不上的场次，以及各分片提交 / 构建 / 静态目录是否一致。

data 管线直接吃结果根目录：`python/laplace/data/combat_dataset.py` 的 `expand_log_paths` 递归找 `*.combat.jsonl` 并跳过路径含 `poisoned` 的文件，同目录的 `.macro.jsonl` 用于补字段；束搜索的一局目录另找 `combats.jsonl`（见 7.4）。

### 7.4 束搜索任务（`task: "beam"`）

计划写法（`tools/cloud/plans/link-beam-a10.json`，恐惧模式 `link-beam-dread.json`）：

```json
{"name": "link-beam-a10", "seed_prefix": "LBA", "shard_size": 12,
 "items": [{"task": "beam", "characters": "ALL", "policies": ["beam4"], "mode": "Standard", "ascension": 10, "runs": 35}]}
```

- 策略名写 `beam<束宽>`（`beam4`、`beam6`），别的写法计划阶段就报错；同一分片里混束宽时按束宽分开调用。
- 可选 `"extra": {"max_combats": N}`：真解预算，缺省按束宽取 `laplace.search.beam.MAX_COMBATS`（束宽 4 为 140）。它改变结果，所以写在计划里（进 `plan_hash`）；每局几个外壳进程是资源配置，写在命令行。
- 计划里如果仍给了 `tasks.beam.command`，按旧的命令模板任务跑（兼容），不走下面的内置实现。

跑法与启发式一样（`tools/cloud/run_shard.sh … --procs P --beam-workers W`）：每局一个 `python -m laplace.search.cli run --out <attempt>/beam/<种子> --runs <角色>:<种子> --beam B --workers W` 子进程，同时跑 `P // W` 局，任何时刻外壳进程数不超过 `P`（另有每个 attempt 开头导出静态目录的 1 个，在开局之前、单独占用）。`W` 缺省 2；束宽 4 每层至多 8 个展开任务，`W` 取 2~4 比较划算（`W` 大了层内等最慢的任务，多数进程空转）。

```
<结果根>/<计划名>/shards/<分片>/
  attempt-01/
    catalog.json                 本 attempt 导出一次，拷进每局的 --out（束搜索就不再为每局起外壳导出）
    runs-beam.jsonl              一局一行：状态、胜负、幕 / 层、真解场数（combats）、缓存命中、降级、重走是否一致、beam_dir
    cmd-<种子>.log               子进程的标准输出（含束搜索与保护层的打印）
    beam/<种子>/                 一局的 --out：runs.jsonl、batch-summary.json、shell-*.stderr.log、gamelogs/、
      <模式>/<角色>/<种子>/      summary.json、layers.jsonl、combats.jsonl、best_trajectory.{macro,combat}.jsonl、best_snapshots.jsonl.gz、repro/
  poisoned/attempt-01/beam/<种子>/   失败局（崩溃 / 退出码非 0 / 没有 summary.json）与没有记录的半截局整目录挪到这里
```

- 断点续跑、失败重试与启发式相同（按 `runs-beam.jsonl` 的记录判断；已完成的种子跳过）。被杀的那一局没有记录，下次在新的 attempt 里从头重跑（束搜索不支持一局之内续跑）。
- 束搜索子进程自己的保护层报差异（退出码 99）时不再起新的局，整个驱动器退出码 99。

**校验**：`verify` 对束搜索逐局查（`collect/beam.py` 的 `check_seed_dir`）：摘要与五个文件齐全、`combats.jsonl` 条数 = `summary.combats_true`、最终轨迹的局外轨迹有尾记、最终轨迹战斗日志条数 = 重走时打的场数、`laplace.search.audit` 的核对通过（战斗房数与实际战斗数：进了战斗房却没开战为 0；走进地图格直接回到地图为 0；最终轨迹重走与搜索一致），（模式, 角色, 种子）在所有给的目录里只出现一次。提醒：分支任务出错、终局对不上的场次、降级到第 3 级。

**直接调用的目录**：今晚云端是绕过驱动器、每路一个 `laplace.search.cli run --out <目录>`（里面多局）跑的。`verify` 与 data 管线都直接认这种目录（`<out>/<模式>/<角色>/<种子>/`，没有 `manifest.json`）：

```bash
cd python
python3 -m laplace.collect.verify ../target/cloud/beam-out          # 下面是 beam4-0/、beam4-1/ … 各路的 --out
python3 -m laplace.data.dataset_stats --logs ../target/cloud/beam-out --json ../target/cloud/beam-out/dataset-stats.json
```

没有 `summary.json` 的半截局：`--out` 的 `runs.jsonl` 记了 crash 的只提醒（崩溃局），否则报错（没跑完 / 被杀；正在跑的批次最后一局也会报这条）。data 管线一律跳过半截局。

**data 管线怎么吃**（细节见 `docs/plan/combat-oracle-v1-impl.md` 第 10 节）：每局以 `combats.jsonl` 为准（所有分支、含被淘汰分支的真解战斗，同战缓存命中不重复写），同一开战根只算一次；`best_trajectory.combat.jsonl` 只用来把最终分支上的战斗标成 `beam_final`；同一颗种子的多个目录（重跑、换束宽）按开战根合并。样本来源分三类：`greedy`（贪心启发式）/ `beam_final` / `beam_other`，数据集统计与评测报表各多出一栏。

### 7.5 带扰动的贪心整局（策略名「底层策略@扰动概率」）

`heuristic` 任务的策略名除了 `Balanced / GreedyElite / ThinDeck / EpsilonExplore`（行为不变），还可以写 `底层策略@扰动概率`，如 `GreedyElite@0.15`、`Balanced@0.20`：参数取底层策略的，只把扰动率 `eps` 换成 `@` 后的数（0~1）。扰动点与 `EpsilonExplore` 相同（地图选路、卡牌奖励含跳过、奖励组弃药水、休息处、事件安全项、正面选牌单选、三选一卡包；商店、宝箱、战斗不扰动），随机数 = sha256(种子 | 观测步号 | 用途)。外壳在 `reset` 时把步号清零、`restore` 时还原，所以同一种子同一策略名的整局可复现。策略名原样写进每局记录与日志名的 `policy`；扰动实际触发次数在记录的 `policy_stats` 里（`eps:<用途>`）。

例子：`tools/cloud/plans/defect-eps-a10.json`（故障机器人、进阶 10、标准模式、`GreedyElite@0.15` 与 `Balanced@0.20` 各 `runs` 局，缺省 9000 + 9000 = 18000 局，种子前缀 `DEPS`，每片 48 局）。改局数只改 `runs`（每个策略的局数）。`characters` 写一个角色名的字符串（`"DEFECT"`）或列表都行。

```bash
cd python
python3 -m laplace.collect.plan ../tools/cloud/plans/defect-eps-a10.json --out ../target/cloud/plans/defect-eps-a10
# 9 路，每路 K = 0..8（同一台机器上开 9 个，或分到几台机器），每路 4~6 个外壳进程
tools/cloud/run_shard.sh target/cloud/plans/defect-eps-a10 out/results --machine K --machines 9 --procs 5 --recycle-shells-every 20
```

## 8. 实测记录

### 8.1 arm64 Linux 容器（Docker Desktop，linux/aarch64，12 核，内存上限 7 GB）

`tools/cloud/docker_selfcheck.sh target/cloud/bundle-943378b31c`（镜像构建与容器运行都是 `--network none`，私有目录只读挂载）：

| 步骤 | 结果 |
|---|---|
| 镜像构建：Rust（`rust:1.96.0-bookworm`，`--offline`，运行包带的 70 个缓存包够用） | 成功，出 `libsts2_combat_rs.so` 与 `sts2` |
| `dotnet restore`（只用运行包里的 Krafs.Publicizer） | 成功 |
| 容器里构建外壳（.NET SDK 9.0.321 / 运行时 9.0.23，只引用 `/private` 的程序集） | 成功 |
| 自检 1：语料 64 根 | **64 根逐根与 macOS 相同**（胜负、节点数、转移数、v2、掉血、动作序列散列 0 处不同）；合计 64 胜、v2 1887.15、总节点 4 859 161；`--jobs 3` 墙钟 69 s |
| 自检 2：整局 2 局 | 0 崩溃 / 0 中止 / 0 场对不上；IRONCLAD:CLOUDCHK1（第 2 幕 28 层死、12 场、134 步）与 SILENT:CLOUDCHK2（第 3 幕 48 层死于首领、18 场、209 步）的胜负、层、战斗数、步数、牌组与 macOS **逐值相同** |
| 保护层 | 打印「本机没有游戏存档目录（~/.local/share/SlayTheSpire2），跳过比对」；mods / 用户目录 0 项、无差异 |

即：**arm64 Linux 与 arm64 macOS 的求解结果与整局结果逐值相同**。x86_64 没有实测。

### 8.2 macOS 小试点（12 局，贪心启发式 Balanced / GreedyElite × 6 角色，进阶 10，2 进程）

计划 `tools/cloud/plans/pilot-12.json`（2 个分片各 6 局），经 `run_shard.sh`、保护层，**游戏 / 模组程序集只从运行包的 `private/` 加载**（`OFFLINE_HARNESS_*` 指过去；运行中 `lsof` 确认外壳打开的就是 `private/game/` 下 8 个文件与 `private/combatsolver/CombatSolver.dll`，RitsuLib 一个都没加载）。

| 检查 | 结果 |
|---|---|
| 分片级续跑 | 先跑 s0000，再 `--all`：s0000 直接跳过 |
| 分片内中断续跑 | s0001 跑到一半向进程组发 SIGINT：保护层照样做了运行后比对（无差异），2 局有记录；再跑 `--all`：3 个半截局的 6 份日志挪进 `poisoned/attempt-01/`，`attempt-02` 只补跑没记录的 4 局 |
| 失败重试 | PLT1000001（IRONCLAD / GreedyElite）`no_legal_actions: 界面 map、局外步 218`；`--retry-failed` 重试 2 次都在同一步卡住（确定性的外壳问题，同 `docs/plan/step2-m0-heuristics.md` 第 7 节那类），日志都在 `poisoned/` |
| 终局比较 | 10 局正常 + 1 局中止（PLT1000005，`ContinuationFrame: unsupported_outer_unwind_frame`，内核尚未支持的情形），207 场 **0 场对不上** |
| 清单 | 每个分片 `manifest.json` 记了提交、构建指纹 `e77bd989d115c138`、静态目录 `6a09b30f109ab5ce`（4 个 attempt 导出的目录散列相同）、机器信息、每个 attempt 的起止 |
| 合并校验 | `verify`：0 错误；提醒 1 局失败、1 局中止 |
| data 管线 | `expand_log_paths` 在结果根目录找到 11 份战斗日志（失败局在 `poisoned/` 里被跳过），无同名重复 |

**两局失败 / 中止的原因（2026-12-02 查清，分支 `fix/shell-round2`；外壳 `docs/host/protocol.md` 第 6.1 节、第 15 节）**：

- **PLT1000001（IRONCLAD / GreedyElite，`no_legal_actions`，第 218 步）**：试点用的提交 943378b 早于 d4272f7（恢复快照前收尾挂起的决策点）。第 205 步在 BATTLEWORN_DUMMY 事件界面先 `peek event_options`：试走 SETTING_1 进了事件战，开战弹出选牌（遗物 TOOLBOX 开战三选一，第 187、194 步也出现过），恢复快照后挂起的选牌让旧回合循环一直挂着（`event-sweep.md` 第 3.3 节同一机理）。之后选 SETTING_1 不再打事件战，第 3 幕后面的 2 个精英房、1 个普通战房、两只首领房全部「走进去就回到地图」、没有任何报错；走到第二只首领格（地图最后一行）后没有可走点，于是地图界面没有合法动作。不是「到了该换幕 / 结束的位置没处理」。实测（d655560 的外壳，同机有重负载）：照记录重走到第 204 步、`peek event_options` 后选 SETTING_1 → 开战选牌 → 事件战照常打完，之后的精英战照常开打；同种子整局重跑 GreedyElite **通关**（245 步、24 场战斗），Balanced 死在第 48 层 QUEEN_BOSS（226 步、23 场）。另：失败局的策略是 GreedyElite，不是 Balanced。现在的外壳在这种局面会中止为 `stale_turn_loop` / `combat_not_started`，不会再悄悄跳过战斗。
- **PLT1000005（DEFECT / GreedyElite，第 3 幕第 35 层 TURRET_OPERATOR_WEAK，`unsupported_outer_unwind_frame`）**：内核在搜索里展开到某个局面时，出牌 / 用药水之后的收尾（`sts2-kernel/src/engine.rs` 里逐层展开外层续延帧）遇到不支持的外层帧（只支持 `BeforeHandDrawResume`、`AfterPlayerTurnStartResume`、`EndTurnResume`、`CardPlayResume`、`AfterCardPlayedResume`、收尾阶段的 `PotionUseResume` 等，其余一律报这个错），整次求解直接失败。复现（实测）：复现材料的 `root.json` 交给 `sts2 solve`，`fast-normal` 与 `prod` 两档都失败；`--beam 4` 时节点上限 78 能解完、79 就报错。根的局面：第 1 回合、WHISPERING_EARRING 已经自动打完 6 张牌（手牌空、能量 2），玩家带 STRATAGEM_POWER（洗牌时选牌）与 GREMLIN_HORN、MUMMIFIED_HAND 等，敌人 LIVING_SHIELD（RAMPART）+ TURRET_OPERATOR。沿搜索给出的路线逐个前缀穷举下一步（出牌、全部目标、药水、选择的各种组合）与随机续走，共约 1.7 万次 `step-host` 单步都没有触发——所以触发点在只有搜索走的路径上（搜索的选择重放 / 置换等，`stats.choiceReplayAttempts` 64），没能定位到具体是哪一步、哪一种外层帧。外壳侧不能安全绕过：根是真游戏开战后的状态，抓根时点改不了；换档位或换求解参数会改变结果、也不保证避开。按约定不改 Rust；这一类仍按「求解失败」中止这一局（战斗日志 `abort`，复现材料 `repro/<场>-seg0-solve-error/`），留给内核修。

注意：被中断的那次调用来不及写 `manifest.json`，下一次调用会补上；在这之前 `verify` 会把那些日志报成「清单没记的日志」（这是对的：结果还不完整）。

### 8.3 macOS 束搜索任务小试（2 局，束宽 4，2 个外壳进程；同机有重负载，负载均值约 5~6）

计划 `beam-smoke-2`（IRONCLAD / SILENT 各 1 局，种子 `BSM000000`、`BSM000001`，进阶 10 标准模式），`--procs 2 --beam-workers 2`（一次一局、每局 2 个外壳），构建是本分支起点 d655560 现编的外壳与 Rust 库：

- 2 局都完成（`ok`），都死在第三幕最后一层（49 层）首领；真解 110 / 133 场、缓存命中 188 / 187、降级到第 1 / 2 级，单局 41 s / 48 s（整次调用约 1.5 分钟，含导出静态目录）。
- 落盘：`attempt-01/beam/<种子>/Standard/<角色>/<种子>/` 下五个文件齐全；`combats.jsonl` 条数 = `combats_true`；`audit` 两局 298 / 306 个战斗房全部开战、0 个 `map_move_no_room`、最终轨迹重走一致。
- 续跑：再调一次没有起任何外壳（两局都有记录，直接跳过、只重写清单）。
- `verify --plan-dir`：0 错误 0 提醒；与直接调用的 `smoke-final` 目录一起给也是 0 错误（7 局）。
- data 管线：243 场读入（最终轨迹 51 条按根丢掉），每簇上限截掉 41，留 202 场（beam_final 45、beam_other 157），2 颗种子都落训练集。
- 保护层（驱动器外层与两个束搜索子进程各一层）三次比对存档 / mods / 模组用户目录均无差异；另外自己前后列了存档目录（5308 项、修改时间与大小）也无差异。

（小试之后把 attempt 里写记录的方式从「按提交次序」改成「一局跑完就写」，只在同时跑多局时有区别，小试是一次一局，没有重跑。）

## 9. 资源估算

小试点（本机同时还有另一个子代理的束搜索在跑 3 个外壳进程，数字只当量级）：

| 量 | 值 |
|---|---|
| 每局战斗数 | 18.8 |
| 每局墙钟 | 中位 13 s，p90 83 s（通关的长局 66~84 s，早死的局 3~13 s） |
| 进程口径吞吐（含启动、静态目录导出、负载不均） | **每进程每小时 69 局 / 1300 场** |
| 单局口径 | 每小时 103 局 |
| 外壳常驻内存（每局结束时） | 中位 639 MB，**最大 2.2 GB**（比之前记的 1.4 GB 高） |

- 外壳求解是单线程（`solve_combat` 的 `dop` 缺省 1），一个外壳进程约占一个核。建议**进程数 = 物理核数**（有超线程的机器先按 vCPU 数的 0.5~1 倍各试一个小分片，看 `throughput` 的每进程吞吐有没有掉），**内存按每进程 2.5 GB 留**（64 进程约 160 GB）。
- 链路打通批的贪心启发式 2500 局：约 36 进程·小时；64 核机器约 0.6 小时墙钟。正式批每局场数相近，几十万场 ≈ 几百进程·小时，按上面的吞吐线性估。
- 束搜索的吞吐另量（按 `route-followup-2.md` 是中位约 75 秒一局、长尾重，比启发式慢一个量级以上）。
- `batch_bench` 自检语料在 3 并发下约 70 s，整局 2 局约 30 s；每台机器开采前跑一次。

### 9.1 外壳定期换新（`--recycle-shells-every N`）

长驻外壳的**实际**内存占用会随运行时间涨：束搜索批里跑了几小时的外壳每个 1.5~8 GB（单场慢战斗时临时更高），刚起的外壳约 1 GB。
`ps` 的 RSS 看不出来（被压缩 / 换出的部分不算），要看 macOS 的 `top -l 1 -pid <pid> -stats mem`（MEM 列）或 `footprint <pid>`，Linux 看 `/proc/<pid>/status` 的 `VmRSS` + `VmSwap`。
几十个外壳并发时这会把整机内存吃满、卡死。

- 束搜索：`python3 -m laplace.search.cli run ... --recycle-shells-every N`，每跑完 N 局把这一批的全部外壳关掉，下一局各自起新进程。
- 贪心启发式：`python3 -m laplace.host_client.runner ... --recycle-shells-every N`；经分片驱动时 `tools/cloud/run_shard.sh <计划目录> <结果根> ... --recycle-shells-every N`（参数原样传给 `laplace.collect.shard`，只作用于 `heuristic` 任务；命令模板任务每局本来就是新进程）。换新的那一局在记录里带 `"shell_recycled": true`。
- 缺省 0 = 不换，行为与之前相同。换新不改结果（每局开头本来就 reset），代价只是外壳启动（几秒）与静态目录重载。
- 建议值：束搜索 `1`（一局几十秒到几分钟，外壳启动成本可以忽略）；贪心启发式 `20` 左右（一局中位十几秒）。
- **并发数要按实测的单外壳峰值占用来算**，不要按刚起的外壳算：开采前先用小分片带换新跑一轮，期间定时采各外壳的 MEM，取峰值 × 1.3 作为每进程预留，进程数 = min(物理核数, 可用内存 / 每进程预留)。上面「按每进程 2.5 GB 留」只适用于带换新的贪心启发式批。

## 10. 已知风险与没验证的部分

- **x86_64 Linux 没有实测**（本机只能跑 arm64 容器）。读码判断风险低；上机自检逐根比对语料与 2 局整局，不过就不开采。特别要看的：`0Harmony.dll` 是 Mega Crit 自己构建的 MonoMod 版本（字符串里有 `release_net9.0\arm64\macos.dylib`），Linux x86_64 的绕过补丁能不能装上，只有上机才知道——装不上会在外壳启动时报错，自检第 2 步就会失败。
- 用的是 **macOS 版游戏的托管程序集**。托管代码与平台无关，但游戏如果按平台条件编译过不同逻辑（`#if`），macOS 版与 Linux 版 `sts2.dll` 可能有细微差别；我们在 Linux 上跑的仍是 macOS 版的逻辑，与本机结果一致才是目标，所以这反而是想要的。
- `Krafs.Publicizer` 与 Rust 依赖走运行包里的离线副本。本机 cargo 缓存缺 `wasi`、`zerocopy-derive` 两个包：arm64 Linux 离线构建不需要它们（实测）；x86_64 若需要 `zerocopy-derive`，离线构建会报缺包，远端设 `CARGO_ONLINE=1` 连 crates.io 构建即可（Docker 构建去掉 `--network none`）。
- `--install-toolchains`（rustup / dotnet-install.sh）没有执行过。
- .NET 运行时小版本不同（本机 Homebrew 9.0.8，镜像 9.0.23）：arm64 Linux 上结果逐值相同，说明至少这次没有影响。
- 求解器限时必须保持 0（生产配置就是 0）；任何按墙钟截断的设置都会让跨机器结果对不上。
- 束搜索任务只留了命令模板接口，等 `python/macro-beam` 合入后补命令与参考数字；束搜索的吞吐、内存没有量。
- 吞吐数字是本机在有别的重型任务同时运行时量的，只当量级；租用机上请先跑一个小分片再按 `throughput` 的输出定总机时。
