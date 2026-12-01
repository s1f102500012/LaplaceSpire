# 普通战极速档扫描（2026-12-01）

分支 `ffi/resident-handle`（主线 `ae034a0` 之上；内核、搜索的行为与主线相同——本分支对 `sts2-search` 的改动只是资源池可由调用方持有，`sts2-cli` 的确定性测试照常通过）。目标与准入线见 `docs/LAPLACE-INTERFACE-DECISIONS-2026-12-01.md` 第 5 节：训练采样时普通战每场几毫秒到二十几毫秒。

## 1. 结论

- **按准入线，8 个配置没有一个三条全部达标。最紧的是耗时**：胜负翻转与遗憾两条达标的最轻档是束宽 24 / 节点 5 千（自适应分级开），翻转 2 / 283（0.71%）、平均遗憾增量 1.07 点生命，但每场耗时中位数 105 毫秒（有负载），是准入线 20–30 毫秒的 3.5–5 倍；耗时达标的只有关掉自适应分级的单趟搜索（束宽 16 / 2 千：14 毫秒，束宽 24 / 5 千：21 毫秒），而它们翻转 5 根（1.77%）、遗憾 5.5–6.1 点，两条都不达标。准入线没有调。
- 耗时是在机器有负载时量的（同机另有重型任务，平均负载 4.6–8），只能当粗略值。即使空闲时快一倍，束宽 24 / 5 千也还在 50 毫秒上下，**推断**空闲复测也过不了 30 毫秒；复测命令在第 7 节。
- `tools/policy-lab/policies/fast-normal.json` **暂时写成质量两条达标的最轻档（束宽 24 / 节点 5 千，自适应分级开、败局救援开）**，内容与 `fast-w24-n5k.json` 相同。它**不是**三条全达标的档：空闲复测耗时若仍超过 30 毫秒，这一档按准入线不成立，需要协调者决定是放宽耗时线、接受更大的遗憾，还是改搜索本身（第 5 节）。
- 极速档给出的路线全部真实可执行：扫描里 8 个配置 × 283 根的路线都经 `sts2 bench` 进程内回放核对，0 根不一致；另外经常驻句柄的 C ABI（`returnFinalState`，单步执行）抽查 `fast-normal.json` 的 20 根，20 根回放一致、终局生命与求解器报的掉血一致，且与 `sts2 bench` 的结果逐根相同（第 6 节）。
- 没有发现某一类卡组被系统性地打坏：束宽 24 / 5 千按角色分的平均遗憾增量在 0.79（亡灵契约师）到 1.49（静默猎手）之间；两根翻转分属亡灵契约师与静默猎手（第 4 节）。

## 2. 配置

全部是 `prod.json` 的写法（`useBeamWidthPortfolio`、`maxCardBranchesPerNode: 64`、`allowRandomCards`、`maxTurns: 28`、`timeBudgetMs: 0`），并行度 1、不做逐回合重解，只改束宽与节点：

| 名字 | 文件（`tools/policy-lab/policies/`） | 束宽 / 节点上限 | 自适应分级 | 败局救援 |
|---|---|---|---|---|
| `prod`（基准） | `prod.json` + `--dop 1` | 96 / 15 万 | 开 | 开（缺省） |
| `w16` | `fast-w16-n2k.json` | 16 / 2 000 | 开 | 开 |
| `w24` | `fast-w24-n5k.json`（= `fast-normal.json`） | 24 / 5 000 | 开 | 开 |
| `w48` | `fast-w48-n20k.json` | 48 / 20 000 | 开 | 开 |
| `w96` | `fast-w96-n50k.json` | 96 / 50 000 | 开 | 开 |
| `w16s` … `w96s` | `fast-w*-n*-single.json` | 同上四档 | **关** | **关**（救援只在分级开时触发） |

### 读码判断：小预算下分级与救援是否还合理

- **自适应分级**（`sts2-search/src/coordinator.rs` 的 `adaptive_tier_plan`、`adaptive_needs_widening`）：三级宽度 W / 2.5W / 3.33W、累计节点上限 N / 2.13N / 3.33N，都按束宽与节点上限等比缩放，小预算下形状不变。但「收工」判据是绝对的：第 2 级在第 1 级没达到「零掉血、付费药也改进不了」时就跑，第 3 级看「未胜 / 不干净 / 掉血 ≥ 18 或 ≥ 开局生命的 1/4」。小预算下第 1 级的结果更差，所以第 2 级几乎总跑：`w16` 的节点中位数恰好是 4 266 = 2 000 × 32/15，即中位根跑满了第 2 级。分级把每场成本抬到约 2–3 倍 N，但换来的质量是决定性的：关掉以后翻转从 2 根变 4–5 根、遗憾从 1.07 变 3.3–5.5（第 3 节），**所以分级保留**。
- **败局救援**（`run_defeat_rescue`）：只在分级一条胜路都没找到时触发，额外节点 ≤ 3.33N，所以只影响输的根的耗时（95 分位），不影响中位数。第 3 级的宽度是 `max(320, 2.5W)`，320 这个下限不随束宽缩放：N = 2 000 时救援第 3 级是「束宽 320、约 6 700 节点」，大概只能搜一两回合，效用存疑（推断，没有单独量）。因为它只在已经输了的根上花钱、关掉只可能多输，这次没有为它单列开 / 关配置，8 个配置名额给了分级的开 / 关。

## 3. 结果（三份语料的普通战，283 根）

语料：社区 22 根（场景文件）、恢复 20 根、守门 243 根（宿主请求根），共 285 根房间类型为 Monster 的根（清单由 `tools/fast_preset.py lists` 从三份 `manifest.json` 生成；恢复语料另有 2 根普通战没有宿主请求，不在表里）。生产档在守门语料的 2 根（`s4026-high-risk-f122`、`s4026-sweep-f015`）上求解报 `unsupported ContinuationFrame: unsupported_outer_unwind_frame`，比较时去掉，剩 283 根（`w48` 在 `f015`、`w96` 在这两根上同样报错；其余候选这两根能解出来）。

生产档的结果是**本次用同一个二进制重跑的**：`target/` 下现成的 `clone1-r0`（`../sts2-combat-kernel-wt-cli/target/v3/*/clone1-r0.json`）是第七轮规则修复与定价收拢之前的内核跑的，和本次的候选不可比。

| 配置 | 胜 | 翻转（胜→负 / 负→胜） | 翻转率 | 平均遗憾增量（点生命） | 变差 / 变好根 | 耗时中位 ms | 耗时 P95 ms | 节点中位 | 峰值内存 MB（最大 / 中位） |
|---|---|---|---|---|---|---|---|---|---|
| `prod` | 275 | — | — | — | — | 399 | 3 346 | 23 027 | 281 / 47 |
| `w16` | 270 | 5 / 0 | 1.77% | 2.58 | 84 / 4 | 54 | 219 | 4 266 | 111 / 18 |
| **`w24`** | 273 | 2 / 0 | **0.71%** | **1.07** | 64 / 5 | **105** | 418 | 6 655 | 134 / 20 |
| `w48` | 273 | 2 / 0 | 0.71% | 0.46 | 33 / 5 | 200 | 1 428 | 12 528 | 177 / 31 |
| `w96` | 274 | 1 / 0 | 0.35% | 0.02 | 2 / 0 | 389 | 2 975 | 23 027 | 325 / 48 |
| `w16s` | 270 | 5 / 0 | 1.77% | 6.12 | 148 / 1 | 14 | 70 | 991 | 93 / 14 |
| `w24s` | 270 | 5 / 0 | 1.77% | 5.50 | 132 / 2 | 21 | 135 | 1 508 | 95 / 15 |
| `w48s` | 271 | 4 / 0 | 1.41% | 3.30 | 109 / 3 | 43 | 229 | 3 056 | 104 / 17 |
| `w96s` | 272 | 3 / 0 | 1.06% | 2.26 | 88 / 2 | 86 | 531 | 6 018 | 126 / 22 |

口径：

- **平均遗憾增量** = 每根「候选相对参照表的遗憾 − 生产档相对参照表的遗憾」的平均，遗憾 = max(0, 参照 v2 − 本配置 v2)，v2 = `metricV2.adjustedCenti / 100`（`sts2-cli/src/outcome.rs`，与 `tools/reference.py` 相同），参照取三份 `corpus/*/reference.json` 的 `best.adjustedFinalHpV2`。本次每根参照都不低于两边，所以它与「生产档 v2 − 候选 v2」的有符号平均逐位相同；只计变差部分的平均也只多 0.01–0.06。
- **耗时** = `sts2 bench` 结果里每根的搜索耗时 `elapsedMs`（不含进程启动与读文件），**有负载**：`batch_bench.py run --jobs 2`，同机另有重型任务，扫描期间平均负载 4.6–8。
- **峰值内存** = `/usr/bin/time -l` 的最大常驻集（每根一个进程，含进程本身与内容表）。
- 翻转全部是「生产档赢、候选输」；生产档输的 8 根候选也都输。

### 最差 5 根（生产档 v2 − 候选 v2，点生命）

| 配置 | 最差 5 根 |
|---|---|
| `w16` | gk `s7001-sweep-f019`（静默，AXEBOTS）75；社区 `q007-o028-defect-axebots-normal` 53；gk `s7001-sweep-f037`（静默，CONSTRUCT_MENAGERIE）37；gk `s7001-sweep-f047`（愚者，THE_LOST_AND_FORGOTTEN）34；gk `s4026-sweep-f072`（铁甲，THE_OBSCURA）31 |
| `w24` | gk `s7002-sweep-f061`（静默，AXEBOTS，翻转）27；恢复 `q010-o045-ironclad-louse-progenitor-normal` 25；gk `s7002-sweep-f038`（故障机器人，OWL_MAGISTRATE）14；gk `s7001-sweep-f047` 12；gk `s7001-sweep-f069`（储君，DEVOTED_SCULPTOR_WEAK）12 |
| `w48` | gk `s7002-sweep-f061`（翻转）27；恢复 `q010-o045` 13；社区 `q011-o049-necrobinder-construct-menagerie-normal` 10；gk `s7001-sweep-f064` 6；gk `s7001-sweep-f069` 6 |
| `w96` | gk `s4026-sweep-f022`（亡灵契约师，FABRICATOR，翻转）4；社区 `q007-o028` 1；其余 0 |
| `w16s` | gk `s7001-sweep-f037` 89；gk `s7003-all-f023` 47；社区 `q001-q08-ironclad-ovicopter-normal` 42；gk `s4026-sweep-f041` 39；gk `s7003-all-f045` 39 |
| `w24s` | gk `s7001-sweep-f069` 72；gk `s7001-sweep-f037` 71；社区 `q001-q08` 54；gk `s7001-sweep-f019` 49；gk `s4026-sweep-f057` 48 |
| `w48s` | gk `s7001-sweep-f019` 44；恢复 `q010-o041-ironclad-hunter-killer-normal` 35；gk `s4026-sweep-f057` 34；gk `s4026-sweep-f059` 34；gk `s7001-sweep-f047` 34 |
| `w96s` | gk `s7001-sweep-f019` 27；gk `s7002-sweep-f061` 27；恢复 `q010-o045` 25；gk `s4026-sweep-f059` 25；gk `s4026-sweep-f057` 23 |

（翻转的根的 v2 差不一定大：输的路线 v2 也按终局生命折算，例如 `w96` 在 `f022` 上输了只差 4。）

## 4. 胜负翻转与卡组

| 配置 | 翻转的根 |
|---|---|
| `w16` | `s4026-sweep-f022`（亡灵契约师，FABRICATOR）、`s7001-sweep-f019`（静默，AXEBOTS）、`s7001-sweep-f047`（愚者，THE_LOST_AND_FORGOTTEN）、`s7002-sweep-f060`（铁甲，FROG_KNIGHT）、`s7002-sweep-f061`（静默，AXEBOTS） |
| `w24`、`w48` | `s4026-sweep-f022`、`s7002-sweep-f061` |
| `w96` | `s4026-sweep-f022` |
| 单趟四档 | 都含 `f022`、`f061`（`w96s` 外加 `f060`；`w16s` 另有 `s7001-sweep-f037`、`f047`、`f060`；`w24s` 另有 `f047`、`s7001-sweep-f069`、`f060`；`w48s` 另有 `f047`、`f060`） |

`f061` 是 `docs/REFERENCE-V3-2026-12-01.md` 第 0 节说的「原来所有候选都输、回合内去重之后才赢」的难根；`f022` 连束宽 96 / 5 万都输，只有 15 万档赢。全部在守门语料。

按角色的平均遗憾增量（点生命；括号里是根数、翻转数）：

| 配置 | 故障机器人 | 愚者 | 铁甲战士 | 亡灵契约师 | 储君 | 静默猎手 |
|---|---|---|---|---|---|---|
| `w16` | 2.75（44，0） | 2.42（40，1） | 1.98（60，1） | 1.82（39，1） | 2.22（45，0） | 4.05（55，2） |
| `w24` | 1.09（44，0） | 1.00（40，0） | 1.08（60，0） | 0.79（39，1） | 0.84（45，0） | 1.49（55，1） |
| `w48` | 0.16 | 0.15 | 0.55 | 0.74（1） | 0.18 | 0.85（1） |

静默猎手在每档都略高，AXEBOTS 遭遇在小预算下反复出现在最差根里；`w24` 上没有哪个角色明显掉队。

## 5. 哪条准入线最紧，以及可能的出路

| 准入线 | `w24`（分级开） | `w24s`（分级关） |
|---|---|---|
| 胜负翻转率 ≤ 1% | 0.71% 达标 | 1.77% 不达标 |
| 平均遗憾增量 ≤ 2–3 点 | 1.07 达标 | 5.50 不达标 |
| 耗时中位数 ≤ 20–30 ms | 105 ms（有负载）**不达标** | 21 ms 达标 |

- 最紧的是耗时：在现在的搜索单节点成本下（有负载约 13–17 微秒 / 节点，`w16` 中位 54 ms / 4 266 节点），30 毫秒只够约 2 000 个节点，而 2 000 节点量级的配置（`w16s`、`w24s`）都在翻转与遗憾上不达标。
- 达到准入线需要的不是换预设而是改搜索或改线，例如（都是推断，没有做）：降低单节点成本；小预算时让第 2 级的触发条件随预算缩放（现在「零掉血才收工」几乎让每根都跑第 2 级）；或者训练期接受约 100 毫秒一场。

## 6. 可执行性抽查（20 根，经常驻句柄的 C ABI）

用 `sts2-ffi/examples/resident_replay_check.rs`：一个常驻句柄，`fast-normal.json` 作策略，`returnFinalState: true`，每根求解后用单步执行（`sts2_rs_step_oracle` 同一段代码）从根把路线走一遍，核对胜负与累计掉血，并导出终局完整状态与随机数流。根取守门普通战名单每隔 15 根 1 根（16 根）、恢复普通战每隔 5 根 1 根（4 根）。

- **20 / 20 通过**：回放走完、胜负与搜索一致、赢的路线累计掉血一致；终局状态里玩家生命等于回放生命，`rngStreams` 都在。
- 与扫描里 `sts2 bench` 跑 `w24` 的结果**逐根相同**（胜负、掉血、节点数）：同一根状态文件、同一策略合并规则，常驻入口与命令行走的是同一个求解。
- 19 根赢、1 根输（`s7001-sweep-f027`，战斗假人 V2 超时，生产档也输，`GATEKEEPER-YARDSTICK` 第 4 节的两遍都输根）；输的那条路线停在回合中途（`outcome: Ok`，5 个动作，没掉血），回放与搜索一致。
- 常驻入口每根的总耗时（含 JSON 解析、导入、搜索、回放与导出）1–271 毫秒，同样有负载。

扫描本身另有一层核对：8 个配置 × 283 根的路线都经 `sts2 bench` 的进程内回放（`sts2-cli/src/outcome.rs` 的 `evaluate`），回放问题 0 根。

## 7. 复测命令（机器空闲、接电源时）

约 15 分钟（`--jobs 1`，9 个配置 × 285 根，生产档约占一半）。

```bash
set -o pipefail; cargo build --release -j 3 -p sts2-cli 2>&1 | grep -E "^error|Finished"
```

```bash
python3 -I tools/batch_bench.py prepare-host --host-requests corpus/gatekeeper/host-requests -o target/gk/hostroots && python3 -I tools/batch_bench.py prepare-host -o target/ref2/hostroots && python3 -I tools/fast_preset.py lists -o target/fast-idle
```

```bash
P=tools/policy-lab/policies; CFG=(--config 'prod=PROD --dop 1' --config "w16=--policy $P/fast-w16-n2k.json" --config "w24=--policy $P/fast-w24-n5k.json" --config "w48=--policy $P/fast-w48-n20k.json" --config "w96=--policy $P/fast-w96-n50k.json" --config "w16s=--policy $P/fast-w16-n2k-single.json" --config "w24s=--policy $P/fast-w24-n5k-single.json" --config "w48s=--policy $P/fast-w48-n20k-single.json" --config "w96s=--policy $P/fast-w96-n50k-single.json"); python3 -I tools/batch_bench.py run --corpus corpus/community/scenarios --only-roots "$(cat target/fast-idle/normal-community.txt)" --out-dir target/fast-idle/community --jobs 1 --timeout 600 --quiet "${CFG[@]}" && python3 -I tools/batch_bench.py run --host-roots target/ref2/hostroots --only-roots "$(cat target/fast-idle/normal-restored.txt)" --out-dir target/fast-idle/restored --jobs 1 --timeout 600 --quiet "${CFG[@]}" && python3 -I tools/batch_bench.py run --host-roots target/gk/hostroots --only-roots "$(cat target/fast-idle/normal-gatekeeper.txt)" --out-dir target/fast-idle/gk --jobs 1 --timeout 600 --quiet "${CFG[@]}"
```

```bash
python3 -I tools/fast_preset.py table target/fast-idle prod w16 w24 w48 w96 w16s w24s w48s w96s > target/fast-idle/summary.json
```

（Markdown 表打到终端；逐根翻转、最差 5 根在 `summary.json`。翻转、遗憾、节点数与本文应逐字相同——不限时、并行度 1，结果只取决于输入；只有耗时与内存会变。）

20 根可执行性抽查：

```bash
set -o pipefail; cargo build --release -j 3 -p sts2-ffi --example resident_replay_check 2>&1 | grep -E "^error|Finished"
```

```bash
target/release/examples/resident_replay_check --policy tools/policy-lab/policies/fast-normal.json target/gk/hostroots/s4026-high-risk-f002.json target/gk/hostroots/s4026-high-risk-f101.json target/gk/hostroots/s4026-sweep-f003.json target/gk/hostroots/s4026-sweep-f023.json target/gk/hostroots/s4026-sweep-f043.json target/gk/hostroots/s4026-sweep-f064.json target/gk/hostroots/s4026-synergy-f012.json target/gk/hostroots/s7001-sweep-f003.json target/gk/hostroots/s7001-sweep-f027.json target/gk/hostroots/s7001-sweep-f046.json target/gk/hostroots/s7001-sweep-f069.json target/gk/hostroots/s7002-sweep-f011.json target/gk/hostroots/s7002-sweep-f033.json target/gk/hostroots/s7002-sweep-f054.json target/gk/hostroots/s7002-sweep-f077.json target/gk/hostroots/s7003-all-f021.json target/ref2/hostroots/q001-q08-ironclad-ovicopter-normal.json target/ref2/hostroots/q007-o029-defect-sewer-clam-normal.json target/ref2/hostroots/q009-o036-silent-fogmog-normal.json target/ref2/hostroots/q010-o043-ironclad-spiny-toad-normal.json
```

## 8. 局限与最不确定的判断

- 耗时是有负载的粗略值；「空闲复测也过不了 30 毫秒」是按单节点成本外推的推断。
- 语料里的普通战以守门语料为主（243 / 285），社区与恢复语料只各 20 来根；翻转的 5 根全在守门语料。1% 的翻转线在 283 根上相当于不超过 2 根，`w24` 正好卡在 2 根上，样本再大一点结论可能变。
- 只比了生产档 15 万不重解；实战的满档如果带重解，相对它的遗憾会更大。
- 败局救援在小预算下的效用没有单独量（第 2 节）。
- 守门语料 2 根生产档报「不支持」的根没有参与比较；它们在极速档下能解出来，说明这类「不支持」与搜索走到哪里有关，训练期用极速档会遇到生产档不会遇到的路线（反之亦然）。

## 决定（2026-12-01，用户定）

质量与耗时不能兼得时**保质量**：`fast-normal.json` 定为束宽 24 / 节点 5 千（自适应分级开、败局救援开），不再是「暂定」。耗时准入线从「中位数不超过 20~30 毫秒」放宽为「约 100 毫秒以内」；按一局十几场普通战计，仍在整局 2~4 秒的预算内。空闲机器上的干净耗时仍待复测（命令见第 7 节末尾），复测结果只用来更新数字，不改这个选择。
