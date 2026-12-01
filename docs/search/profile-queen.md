# 发布版构建与 CPU 剖析（2026-11-30）

只测量、未做任何优化。标记：**实测** = 本次运行得到的数字；**推断** = 读代码或由实测数字推出、未单独验证。

## 1. 机器与构建

| 项 | 值 |
|---|---|
| 芯片 / 核心 | Apple M6，`hw.ncpu` = 12，macOS 27.2.1 |
| 工具链 | rustc 1.96.0 (ac68faa20 2026-05-25)，cargo 1.96.0 |
| release 配置 | `opt-level=3, lto="fat", codegen-units=1`；另用环境变量 `CARGO_PROFILE_RELEASE_DEBUG=line-tables-only` |
| 构建命令 | `cargo test --release -p sts2-search --test bench_throughput --no-run --target-dir target/prof` |
| 构建耗时（实测） | real 44.6 s（user 66.2 s，sys 5.4 s），从空目标目录编 44 个 crate |
| 剖析驱动构建（实测） | `target/prof-driver/`，同样的 release 配置 + `debug="line-tables-only"`，real 50.6 s |
| 负载 | 剖析时 load average ≈ 5.5–5.9（另一代理在做调试版构建），绝对吞吐有噪声 |

## 2. 上游三个吞吐基准（实测，各跑一次，`--nocapture --test-threads=1`）

三项全部 `ok`，即各自断言的「DOP=1/4/16 的动作序列与展开节点数一致」均通过。

| 基准 | DOP | 展开节点 | 转移数 | wall ms | 转移/秒 | 节点/秒 | 结果 |
|---|---|---|---|---|---|---|---|
| BENCH（Silent vs Nibbit+ShrinkerBeetle） | 1 | 3188 | 13083 | 17.54 | 746,104 | 181,807 | won, hp_lost=2 |
| | 4 | 3188 | 13083 | 8.34 | 1,569,356 | 382,413 | |
| | 16 | 3188 | 13083 | 10.03 | 1,304,235 | 317,809 | |
| MAWLER（Ironclad vs Mawler） | 1 | 1228 | 3781 | 4.99 | 757,216 | 245,930 | won, hp_lost=9 |
| | 4 | 1228 | 3781 | 2.08 | 1,815,970 | 589,794 | |
| | 16 | 1228 | 3781 | 2.30 | 1,644,122 | 533,981 | |
| QUEEN（Silent vs TorchHeadAmalgam+Queen） | 1 | 4254 | 23848 | 71.90 | 331,678 | 59,165 | lost, hp_lost=70 |
| | 4 | 4254 | 23848 | 15.93 | 1,496,912 | 267,019 | |
| | 16 | 4254 | 23848 | 15.85 | 1,504,926 | 268,448 | |

其它：BENCH 的 tt_pruned=1415、por_pruned=503、inc_pruned=1153；avg_packed_bytes：BENCH 874、MAWLER 734、QUEEN 1283。整个测试进程 real 0.43 s。每项都只跑一次且 DOP=1 是首跑（冷缓存），单次毫秒级耗时噪声很大；QUEEN DOP=1 的 71.9 ms 明显慢于下面循环里稳态的 45.8 ms/次。

## 3. 剖析负载

| 项 | 值 |
|---|---|
| 驱动 | `target/prof-driver/`（独立 `[workspace]`，path 依赖上游四个包；建局函数从 `bench_throughput.rs` 原样拷贝） |
| 场景 | QUEEN（同上游基准） |
| 策略 | beam_width=60，max_nodes=25,000（实际每次 4254 节点就结束），time_budget_ms=0，allow_potions=true，allow_random_cards=false |
| 循环 | 14 s 内反复调用 `SearchEngine.solve_state`，每次检查节点数与动作序列与第一次一致（全部一致） |
| 采样 | `/usr/bin/sample <pid> 10`，启动后 1 s 开始采；无需 sudo |
| DOP=1（实测） | 306 次求解，92,888 节点/秒，520,730 转移/秒；主线程 **7990 个样本** |
| DOP=4（实测） | 837 次求解，254,240 节点/秒，1,425,277 转移/秒（DOP=1 的 2.74 倍）；4 个工作线程共 28,052 个样本 |

原始文件：`target/prof/sample-dop1.txt`、`sample-dop4.txt`；分析脚本：`target/prof/analyze.py`、`callers.py`、`byfile.py`；内联展开结果：`target/prof/atos_out.txt`。

## 4. DOP=1 分类占比（实测，自身时间，分母 7990）

按 sample 给出的符号（fat LTO 后存活的外层函数）归类。规则：先判十进制，再判 FieldMap/字符串，再判哈希，再判打包器，再判分配拷贝，再判钩子，再判搜索。

| 类别 | 自身样本 | 占比 | 主要构成 |
|---|---|---|---|
| 搜索协调与评估（含排序） | 1696 | 21.2% | `evaluate_full_details_cached` 4.9%，`pick_top_k_niche_fast` 3.2%，`prepare_staged_candidate` 2.0%，`execute_action_from_parent` 1.9%，各类 sort ≈ 2.4% |
| 打包器（pack/unpack） | 1662 | 20.8% | `pack_state` 15.8%，`unpack_state_inner` 4.1% |
| 哈希与转置表 | 1290 | 16.1% | `packer::hash_canonical_key` 15.2%；转置表 `TtShard::try_insert` 仅 0.3% |
| 分配与拷贝 | 1099 | 13.8% | `_platform_memmove` 7.1%，`clone_battle_state_into` 4.8%，malloc/free 合计 < 1% |
| 内核结算（其它） | 862 | 10.8% | 伤害、抽牌、出牌流程等，单个函数都 ≤ 0.6% |
| 钩子分发 | 757 | 9.5% | `compute_hook_cache_with_tables` 1.4%，`damage_targets_with_hook_mode_into` 1.1%，`dispatch_void_combat_slot` 1.0% |
| FieldMap / 字符串比较 | 385 | 4.8% | 其中 3.3% 是打包器里对 FieldMap 的哈希/序列化（`hash_field_map_nonempty` 2.6%，`cow_field_map_nonempty` 0.7%）；内核侧 `FieldMap::get/insert` 0.3%，`memcmp` 0.1% |
| 其它 | 217 | 2.7% | SmallVec 收集、`mach_absolute_time`（计时）0.4% 等 |
| 十进制运算 | 22 | 0.3% | `Decimal::cmp`、`cmp_internal` |

包含子调用的时间（inclusive，实测，去递归重复）：

| 函数 | inclusive | 调用者 |
|---|---|---|
| `execute_action_from_parent` | 81.6% | 束搜索主循环 |
| `prepare_staged_candidate` | 45.9% | `execute_action_from_parent` |
| `hash_canonical_key` | 18.1% | 全部来自 `prepare_staged_candidate`（coordinator.rs:1891） |
| `pack_state` | 16.9% | 几乎全部来自 `prepare_staged_candidate`（coordinator.rs:1948） |
| 内核 + 内容（`sts2_kernel`/`sts2_content` 最外层帧合计） | 26.2% | 真正的战斗结算只占约四分之一 |
| `clone_battle_state_into` | 9.1% | `execute_action_from_parent` 8.2%，`resolve_choices_recursive` 0.8% |
| `unpack_state_inner` | 6.0% | 主循环取父节点 |
| `evaluate_full_details_cached` | 5.4% | `prepare_staged_candidate` |
| `select_from_potion_bucket_scratch` | 5.7% | 束选择 |

`_platform_memmove` 的调用者（实测）：`clone_battle_state_into` 3.3%，`LocalStateSlab::alloc_slice`（把打包结果拷进 slab）1.4%，`MainStateArena::commit_slice` 0.3%，其余零散在内核里。

### 内联交叉核对（实测，`/usr/bin/atos -i`）

sample 只报外层函数，内联代码的归属看不到。对全部 7327 个落在本程序内的自身样本，取 sample 列出的叶子地址（3333 个，同一节点多地址时按个数均分权重；sample 对过多地址会省略，所以是近似）用 `atos -i` 展开内联链，按「链上任一帧命中」统计：

| 判据（链上任一帧） | 占比 |
|---|---|
| `dec.rs` / `rust_decimal` 的帧 | 0.8% |
| 任何 FieldMap 相关帧 | 4.7% |
| 其中内核侧 `FieldMap::get/insert/...` 查找 | 0.3% |
| 字符串比较（str cmp/eq） | 0.4% |
| `hash.rs`（WordHasher128） | 10.6% |
| 其中 `mix_bytes`（对字节串，即字符串内容做哈希） | 6.1% |
| `cow_str*` 序列化 | 2.5% |
| 字符串形态状态的并集（`mix_bytes`、`cow_str`、FieldMap、`Cow<str>` 拷贝、`from_utf8` 等） | 14.1% |
| clone / copy 帧 | 6.8% |
| alloc / dealloc / drop 帧 | 0.8% |

`hash_canonical_key` 的自身样本 1215 个中，413 个（5.2% 总量）的内联链里有 `mix_bytes`。最热的源码行（实测）是 packer.rs:6839，对怪物 `state_log_ids: Vec<Cow<str>>` 的每个字符串做字节哈希；其次是 6833（`current_state_id`）和 7043（语义历史的字符串键）。

## 5. 前 25 自身时间热点（DOP=1，实测，分母 7990）

| # | 函数 | 自身 | 类别 |
|---|---|---|---|
| 1 | `sts2_search::packer::pack_state` | 15.8% | 打包器 |
| 2 | `sts2_search::packer::hash_canonical_key` | 15.2% | 哈希 |
| 3 | `_platform_memmove`（libsystem） | 7.1% | 分配与拷贝 |
| 4 | `sts2_search::eval::evaluate_full_details_cached` | 4.9% | 搜索/评估 |
| 5 | `sts2_search::coordinator::clone_battle_state_into` | 4.8% | 分配与拷贝 |
| 6 | `sts2_search::packer::unpack_state_inner` | 4.1% | 打包器 |
| 7 | `pruning::select_from_potion_bucket_scratch::pick_top_k_niche_fast` | 3.2% | 搜索/评估 |
| 8 | `sts2_search::packer::hash_field_map_nonempty` | 2.6% | FieldMap |
| 9 | `coordinator::prepare_staged_candidate` | 2.0% | 搜索/评估 |
| 10 | `coordinator::execute_action_from_parent` | 1.9% | 搜索/评估 |
| 11 | `BattleState::compute_hook_cache_with_tables` | 1.4% | 钩子 |
| 12 | `eval::evaluate_fast` | 1.3% | 搜索/评估 |
| 13 | `slice::sort_unstable_by` 闭包（两个实例合计） | 1.1% | 搜索/评估 |
| 14 | `commands::damage::damage_targets_with_hook_mode_into` | 1.1% | 钩子 |
| 15 | `pruning::select_from_potion_bucket_scratch` | 1.1% | 搜索/评估 |
| 16 | `hooks::dispatch_void_combat_slot` | 1.0% | 钩子 |
| 17 | `slice::sort::shared::smallsort::small_sort_general` | 0.8% | 搜索/评估 |
| 18 | `coordinator::enumerate_parent_tasks` | 0.8% | 搜索/评估 |
| 19 | `packer::ByteWriter::cow_field_map_nonempty` | 0.7% | FieldMap |
| 20 | `eval::compute_beam_rank_score_with_centi` | 0.7% | 搜索/评估 |
| 21 | `SmallVec::from_iter` | 0.6% | 其它 |
| 22 | `packer::hash_canonical_card_slow` | 0.6% | 哈希 |
| 23 | `Sts2Content::dispatch_void_flat_bits_cached` | 0.6% | 钩子 |
| 24 | `commands::damage::AttackBuilder::execute` | 0.6% | 内核 |
| 25 | `state::FieldMap::clone_into_map_nonempty` | 0.5% | FieldMap |

## 6. DOP=4 并行开销（实测，分母为 4 个工作线程共 28,052 样本；主线程全程阻塞在 rayon `LockLatch`，不计入）

| 项 | 占工作线程时间 |
|---|---|
| `swtch_pri`（`cthread_yield`，rayon 空转让出） | 10.0% |
| `__psynch_cvwait`（工作线程休眠等待） | 8.3% |
| `__psynch_mutexwait`（几乎全部来自 `rayon_core::sleep::Sleep::wake_specific_thread`） | 1.8% |
| `WorkerThread::wait_until_cold` 自身 | 0.4% |
| malloc/free（`_xzm*`） | ≈ 0.5% |
| 合计空闲/同步 | ≈ 20% |

扣掉空闲后的忙碌部分，分类比例与 DOP=1 接近（打包器 19.8%、搜索/评估 19.7%、拷贝 14.9%、哈希 14.8%、内核 10.9%、钩子 9.6%、FieldMap 5.0%、十进制 0.3%）。分配器争用看不出来（< 1%）。

## 7. 三个假设

| 假设 | 结论 | 占比（DOP=1） | 证据 |
|---|---|---|---|
| 1. 十进制运算是热点 | **不成立** | 自身 0.3%；内联链核对 0.8% | 只见 `Decimal::cmp`、`cmp_internal`、`to_i32_trunc`、`checked_mul` 零星出现；整个内核+内容 inclusive 才 26.2%，十进制只是其中很小一部分 |
| 2. FieldMap 按字符串键查找是热点 | **查找本身不成立；「状态里存字符串」部分成立** | 内核侧 `FieldMap::get/insert` 等查找 0.3%，str 比较 0.4%，`memcmp` 0.1%。但打包器对 FieldMap 做哈希/序列化 3.3%；连同对其它字符串字段做字节哈希、`cow_str` 序列化、`Cow<str>` 拷贝，并集约 14.1%（内联核对） | 成本不在二分查找，而在每个候选都要把字符串内容哈希一遍、打包一遍、拷贝一遍 |
| 3. 状态拷贝/堆分配是热点 | **拷贝成立，堆分配不成立** | 拷贝：`clone_battle_state_into` inclusive 9.1% + 其余 `memmove` ≈ 3.7% ≈ 13%；malloc/free < 1% | `clone_battle_state_into` 内部又以 `memmove`、语义历史拷贝、`Cow<str>` 拷贝为主；分配走 slab/arena，系统分配器几乎不出现 |
| 3'. 打包器 | **成立，且是最大的一块** | `pack_state` 16.9% + `unpack_state_inner` 6.0% + `hash_canonical_key`（同在 packer.rs）18.1% ≈ 41% | packer.rs 的源码行占叶子样本 39.6% |

没想到的更大热点：

1. **`hash_canonical_key` 18.1%**：每个候选算一次规范化哈希（coordinator.rs:1891），其中约 5.2% 是对字符串字节做哈希，最热行是怪物 `state_log_ids` 字符串列表。
2. **`pack_state` 16.9%**：通过转置表检查后每个候选都打包一次并拷进 slab（coordinator.rs:1948），发生在束选择之前。
3. **束选择/评估**：`evaluate_full_details_cached` 5.4%、`select_from_potion_bucket_scratch` 5.7%、排序约 2.4%。
4. **DOP=4 时工作线程约 20% 时间在空转/休眠**，4 线程只到 2.74 倍。

## 8. 最值得先优化的 3 处（推断；省时上限 = 该项实测 inclusive 占比）

| # | 位置 | 依据 | 省时上限（DOP=1） |
|---|---|---|---|
| 1 | `packer::hash_canonical_key`（coordinator.rs:1891 调用） | 单一调用点，18.1%；其中 5.2% 是字符串字节哈希，可考虑字符串改用整数 ID 或增量哈希 | ≤ 18.1%（只动字符串部分 ≤ 5.2%） |
| 2 | `packer::pack_state`（coordinator.rs:1948）及 `alloc_slice` 拷贝 | 每个过了转置表的候选都打包，大部分会在束选择时被丢弃；推迟到选中后再打包（代码里已有 `defer_pack` 分支）可能省掉多数 | ≤ 16.9% + 1.4%（slab 拷贝） |
| 3 | `clone_battle_state_into` | 9.1%，内部以 memmove、语义历史、`Cow<str>` 拷贝为主 | ≤ 9.1% |

## 9. 局限

- 只剖析了 QUEEN 一个场景、单一束宽 60；BENCH、MAWLER 只有基准数字没有剖析。QUEEN 节点上限 25,000 但每次 4254 节点就结束，循环里每次求解的初始化开销也计入了（`PassResources` 等在样本里可见但很少）。
- 机器同时有别的构建在跑（load ≈ 5.5–5.9），绝对吞吐（节点/秒、转移/秒）不可靠；上游基准每项只跑一次且毫秒级，误差更大。比例受影响较小。
- fat LTO 下大量内联：第 4、5 节的「自身」是外层存活函数的自身时间（如 `pack_state` 的 15.8% 包含内联进去的 `write_packed_card` 等）；inclusive 数字包含子调用。内联核对依赖 sample 列出的部分地址并均分权重，是近似值。
- `sample` 有 11.7% 的样本经过一个无法解析的帧（`???`，位于 `prepare_staged_candidate` 和 `hash_canonical_key` 之间），子帧归属正常，inclusive 统计跳过了它。
- 分类是按函数名规则做的，`hash_field_map_nonempty` 这类同时属于「FieldMap」和「哈希/打包器」的函数只计入一类（FieldMap）。
- DOP=4 只采了一次；DOP=16 没有剖析。
