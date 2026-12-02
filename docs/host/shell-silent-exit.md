# 整局外壳「静默退出」：内核死循环吃光内存，被系统按低交换空间杀掉（2026-12-02）

## 现象

2026-12-02 凌晨的验收批次（启发式整局，进阶 10，标准模式）里，`IRONCLAD:ACC-IRONCLAD-14:Balanced` 这一局两次都让外壳进程没了：

- 局外轨迹停在第 204 步（第三幕第 47 层地图，前一步是休息处），战斗日志最后一场是第 46 层的 `SOUL_NEXUS_ELITE`；下一步是走进第 48 层首领房（`QUEEN_BOSS`）开战求解。
- 外壳标准错误日志末尾只有普通的 `[WARN]` 行，没有异常栈；`DiagnosticReports` 里没有新的 dotnet 崩溃报告。
- Python 端：`run_one` 读到 EOF 抛 `RuntimeError("外壳进程退出了（rc=None）")`，`worker()` 把这一局记成 `crash` 后又去调 `stats`，写管道抛 `BrokenPipeError`，没人接，这个工作进程剩下的局全部丢掉，进程池在 `pool.map` 结束时把异常抛到顶层，`batch-summary.json` 也没写出来。

## 定位

1. **单独复现**（工作副本，同机有重负载）：`python3 -m laplace.host_client.runner --runs IRONCLAD:ACC-IRONCLAD-14:Balanced`，带 `LAPLACE_SHELL_TRACE` 记请求。外壳走到第 220 条请求 `solve_combat`（首领战）后不再返回，CPU 100%。
2. **它在干什么**：`sample` 两次（相隔几分钟）主线程停在同一帧：`run_pilot_from_base`（搜索的回合边界试走）→ `play_card_prechecked` → `ironclad::on_play`（Havoc）→ `autoplay::from_top_of_draw_pile` → 自动打出的牌的 `on_play`（Pillage）→ `card_pile::draw` → `after_card_drawn` → `HellraiserPower` → `autoplay::from_cards`。同一次出牌一直没有返回。
3. **它为什么会退出**：`ps` 的 RSS 只在 0.2–0.6 GB 来回跳，但 `footprint` 显示物理占用（含压缩内存）已到 **114 GB**（`Malloc Large` 113 GB），交换空间几乎用尽。系统日志里正是今晚两次「静默退出」的直接原因：

   ```
   02:18:28 kernel memorystatus: dotnet [31695] has greater than 50% of compressed memory (388132 MiB)
   02:18:28 kernel memorystatus: killing dotnet [31695] due to low-swap
   02:51:17 kernel memorystatus: dotnet [80423] has greater than 50% of compressed memory (385480 MiB)
   02:51:17 kernel memorystatus: killing dotnet [80423] due to low-swap
   ```

   即外壳被内核按 **低交换空间（low-swap）用 SIGKILL 杀掉**：不经过 .NET 也不经过 Rust，所以没有异常栈、没有崩溃报告（这类杀进程不生成 `.ips`）。两次都是开始求解后约 25 分钟被杀（第一次约 01:54 开始求解、02:18 被杀；补跑约 02:26 开始、02:51 被杀，被杀前两秒系统还先杀了前台的 `CoreServicesUIAgent`）。Python 端看到的退出码应是 −9；旧客户端在 EOF 时用 `poll()` 取，进程还没被回收，所以记成了 `rc=None`。复现时为了不拖垮同机任务，由看门狗在 6 GB（实际杀时 10 GB）处 SIGKILL，同样记为 `rc=-9`。
4. **根与内核**：给外壳加了调试开关 `LAPLACE_DUMP_PENDING_SOLVE=<目录>`（每次调内核求解前把根、策略写到 `<目录>/pending-solve/`），重跑抓到首领战的开战根；`sts2 solve root.json --policy policy.json --dop 1`（纯 Rust 命令行，不经外壳）27 秒内物理占用涨过 4 GB——问题完全在 Rust 内核 / 搜索里，与外壳、真游戏无关。在发布构建里给 Pillage 循环临时加 2 万次断言并打出现场：

   ```
   hand=[Havoc, Colossus, Stoke] draw=0 discard=[StrikeIronclad] enemies=[(76, alive, [Strength 4, Vulnerable 2])]
   player powers=[..., ChainsOfBindingPower 3, ..., HellraiserPower 1]
   ```

## 根因

一条在原版里也不会终止的连锁，内核原有的保险没拦住：

- **掠夺 Pillage**：`do { 抽 1 张 } while (抽到攻击牌 && 手牌没满)`，原版与内核都没有次数上限。
- **地狱召唤者之力 HellraiserPower**：抽到打击（`AfterCardDrawnEarly`）立刻自动打出。
- **束缚之链 ChainsOfBindingPower**（女王首领给的）：抽到的牌上「束缚」，每回合只能打出一张被束缚的牌；第二张起 `ShouldPlay` 拒绝。
- 于是：抽牌堆空、弃牌堆只剩一张打击 → 洗回、抽到 → Hellraiser 自动打出 → 被束缚拒绝、**不打出直接进弃牌堆** → 手牌没满、抽到的是攻击 → 继续抽 → 洗回……永不结束。
- 内核早有单动作自动出牌上限（`engine::action_chain`，1000 次，见 [`../fidelity/fork-fixes-round3.md`](../fidelity/fork-fixes-round3.md)），专为「Pillage + Hellraiser」这条连锁加的；但它只在**真正打出**时计数（`play_internal_with_prepaid`）。这里每次自动出牌都走「不能打出 / ShouldPlay 拒绝 / 没有目标 → 直接进结果牌堆」的分支，计数一次都没加，保险形同虚设。
- 每次抽牌都往 `semantic_history.card_drawn` 追加一条（真实战斗里记录抽牌），循环每秒上百万次，内存无限增长——所以表现不是「卡住」而是「几十分钟后吃光交换空间被系统杀掉」。

层次：**Rust 内核（规则执行层的保险缺口）**；外壳与 Python 侧只是让后果更糟（不丢局的问题见下）。

## 修法

### 内核（`sts2-kernel/src/commands/autoplay.rs`、`sts2-content/src/cards/ironclad.rs`）

- 自动出牌「没打出去」的四个出口（`play_cards_core` 与 `from_prepaid_card` 里的「不能打出 / ShouldPlay 拒绝」「没有合法目标」）在把牌移进结果牌堆之前也调 `action_chain::count_autoplay`。超过 1000 次照旧返回 InvalidAction（「一个动作内自动出牌超过 1000 次……」），搜索按普通非法动作丢掉这条分支，不中止整次求解。没有改 `engine.rs`（`fix/kernel-outer-unwind` 改的结束回合分段不受影响）。
- 兜底：Pillage 循环本身加 `PILLAGE_MAX_DRAWS = 10_000` 次上限，超过返回 InvalidState。经自动出牌移走牌的情形先碰到上面的 1000 次；这里兜的是「不经自动出牌就把抽到的牌移出手牌」的其它组合。
- 单元测试 `sts2-content/tests/cards_ironclad.rs::unplayed_autoplay_chain_in_one_action_is_cut_off_with_an_error`：Pillage + Hellraiser + 束缚之链，断言报「自动出牌超过」。不带 `autoplay.rs` 改动时这条测试只靠 Pillage 兜底在 1 万次处截断（报错信息不同，测试失败），带上改动后在 1000 次处截断。
- 修后同一个根 `sts2 solve --dop 1`：12 秒（同机有重负载）正常结束，胜利、掉血 62、展开 37 万节点。

是否忠于原版：原版这条连锁同样不会终止（真游戏里会卡死），内核在这里与原版「不同」是有意的——报错让搜索永远不选这条线，所以选出的路线回放到真游戏时也不会触发这个死循环。已记入 [`../known-issues.md`](../known-issues.md)。

### 外壳（`tools/laplace-host/ShellCombat.cs`）

- 新增调试开关 `LAPLACE_DUMP_PENDING_SOLVE=<目录>`：每次调内核求解前覆盖写 `<目录>/pending-solve/{root,policy,info}.json`。外壳在求解里死掉 / 卡住时，留下的就是那一次的根。不设置时不做任何事。

### 批跑（`python/laplace/host_client/`）

- `client.py`：新增 `ShellDied`（`RuntimeError` 的子类，旧写法照样接得住），读到 EOF、写请求时管道断开都抛它，带真实退出码 `rc`（先 `wait` 回收进程，被信号杀掉是负的信号号）和 `stderr_tail`（标准错误日志末尾 12 行，去掉刷屏的 `[write-guard]` 行，每行截到 300 字）；`alive()`；`close()` 对已死的进程不再发 `quit`，并关掉管道。新增仅测试用的 `cmd` 参数（用假外壳脚本代替 `dotnet`）。
- `runner.py` 的 `worker()`：外壳死掉 → 这一局记 `crash`，另加 `shell_exit_code`、`shell_stderr_tail` 两个字段 → 换新外壳接着跑剩下的局；外壳已死就不调 `stats`（`rss_mb` 为 null），`stats` 本身出错也不再抛；起不来新外壳时把剩下的局都记成 `crash: shell_start_failed: …` 而不是抛出。`peek` 里外壳死掉不再被当成 `policy_error`。其它输出字段与原来相同。原来「出现 crash 就 `break`」改为「换新外壳继续」（客户端异常导致的 crash 同样换新外壳）。
- 测试 `python/tests/test_runner.py`（假外壳 `python/tests/data/fake_shell.py`：按种子在 `reset` / `solve_combat` 时以退出码 3、5 退出或 SIGKILL 自己）：6 局里 3 局外壳中途死掉，6 条记录全在、退出码分别是 3 / −9 / 5、起了 4 个外壳；起外壳失败时剩下的局记 crash；进程退出后再写请求抛 `ShellDied` 而不是 `BrokenPipeError`。
- 真实复现：修后的 runner 跑 `ACC-IRONCLAD-14,ACC-IRONCLAD-15`（内核未修、看门狗在 10 GB 处杀外壳），第一局记 `crash`（`shell_exit_code: -9`），第二局在新外壳里正常跑完（通关），批次正常写出摘要、存档比对无差异、退出码 0。

### 束搜索（`python/laplace/search/`，只读结论，未改）

`ShellPool.run` 对任何异常（含 `BrokenPipeError`、旧的 `RuntimeError`）都 `restart` 换新外壳、把这个任务重做一次，第二次还失败就把该任务记成 `error` 结果，`run_seed` 把它当成中止的子节点继续；`cli.py` 的 `run_seed` 外层也有兜底记 `crash`。所以**不会连环丢局**。但有两点：(1) 确定性的崩溃会被原样重做一次——这次的问题若出现在束搜索里，就是再吃一次几十 GB 内存、再被系统杀一次，期间同机其它进程也可能被挤掉；(2) 错误信息里的 `rc` 来自 `poll()`，常是 None。内核修好后 (1) 不再由这条连锁触发；`ShellDied` 是 `RuntimeError` 的子类，那边不改也照常工作，并能拿到真实退出码。

## 验证（2026-12-02，同机有重负载，耗时仅供参考）

- `cargo test --release -j 3 -p sts2-kernel -p sts2-content -p sts2-search -p sts2-ffi`：33 组 393 条全过。
- 同一个开战根用修后的发布版 `sts2 solve --dop 1`：10 秒结束，胜利、掉血 62、展开 371660 节点（与无 LTO 调试构建逐字相同）。
- 修后整局 `IRONCLAD:ACC-IRONCLAD-14:Balanced`：通关（第三幕第 49 层，20 场战斗，对拍不一致 0），18.5 秒，存档比对无差异。
- 外壳改动后：`protocol_robustness` 26/26；`event_sweep` 全量 62 个事件、145 条路径、152 项全 ok（142 秒、69 个外壳进程），存档比对无差异。
- `python/tests` 全部单元测试通过（含新加的 3 条）。
- 没有跑对拍回归；内核改动对正常连锁的影响只靠「上限远高于正常连锁」与上面这些测试判断。

## 怎么复现

```sh
# 1) 抓根（外壳，经 runner 的存档比对保护；外壳一次只起 1 个）
cd python
LAPLACE_SHELL_TRACE=../target/silent-exit/r/trace LAPLACE_DUMP_PENDING_SOLVE=../target/silent-exit/r \
  python3 -m laplace.host_client.runner --out ../target/silent-exit/r/out --runs IRONCLAD:ACC-IRONCLAD-14:Balanced
#    首领战开始求解后 pending-solve/ 里就是 QUEEN_BOSS 的开战根；修前请自备内存看门狗（物理占用以 footprint 为准，RSS 不可信）
# 2) 纯内核复现（修前：内存每秒涨约 0.3 GB 以上，务必加上限）
target/release/sts2 solve <目录>/pending-solve/root.json --policy <目录>/pending-solve/policy.json --dop 1
# 3) 最小复现：单元测试
cargo test --release -j 3 -p sts2-content --test cards_ironclad unplayed_autoplay
```

## 已知的同类风险

- **内核里任何不终止的循环都会表现为「静默退出」**：真实战斗的历史记录（`semantic_history` 等）随步数增长，死循环会在几十分钟内吃光交换空间，被系统 SIGKILL；没有异常、没有崩溃报告，同机其它进程（今晚是 `CoreServicesUIAgent`）也会被挤掉。搜索的时限看门狗（`soft_time_budget_ms`）只在节点之间检查，打断不了单次出牌；生产策略 `timeBudgetMs` 是 0。现在的保险只覆盖「单动作自动出牌」和 Pillage 抽牌；其它理论上可能失控的连锁（例如不经自动出牌、反复触发的钩子）没有通用的步数上限。
- **外壳侧没有内存 / 时间看门狗**：一次求解挂住时，客户端会一直阻塞在 `readline`。可以考虑在客户端或外壳加「单次求解物理占用 / 墙钟上限」，超了主动杀掉并记 `crash`，既保住同机任务，也能比系统更早给出明确原因。本次没做。
- 判断这类问题时看 `footprint <pid>` 或 `vmmap --summary`，**不要看 `ps` 的 RSS**（压缩内存不算进 RSS）；事后用 `log show --predicate 'eventMessage CONTAINS "low-swap"'` 查被杀记录。
