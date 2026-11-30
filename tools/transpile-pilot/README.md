# 规则转译小样（transpile-pilot）

验证「读游戏自己的源码，机器翻译成内核能执行的规则」能不能走通（[`docs/TRANSPILE-PILOT-2026-11-30.md`](../../docs/TRANSPILE-PILOT-2026-11-30.md)），之后扩成审计工具：对全部牌的 OnPlay、牌的 OnTurnEndInHand、药水 OnUse 生成实现，与手写内核逐张对拍（[`docs/TRANSPILE-ALL-CARDS-2026-11-30.md`](../../docs/TRANSPILE-ALL-CARDS-2026-11-30.md)）。

| 路径 | 内容 |
|---|---|
| `extractor/` | C# 控制台程序，用 .NET SDK 自带的 Roslyn 做纯语法分析，把反编译源码转成通用语法树 JSON |
| `py/astlib.py` | 语法树遍历、渲染、调用键 |
| `py/lift.py`、`py/extract.py` | 语法树 → IR（格式见 `IR.md`），统计结构完整率与失败原因（M1） |
| `py/vocab.py`、`api_map.tsv` | 词汇表与「游戏 API → 内核」对应表（M0） |
| `py/numbers.py` | 用 IR 对照内核的元数据表与手写数值（M1） |
| `py/gen.py` | IR → Rust：牌的 `OnPlay`（全部牌池）、`OnTurnEndInHand`、药水 `OnUse` |
| `py/funnel.py` | 各牌池漏斗表（总数 → 结构可提取 → 接口全部认识 → 成功生成 → 被有效测到 → 完全一致） |
| `py/gen_dispatch.py` | 从内核 `ContentDispatcher` 特质生成包装分发器 `harness/src/dispatch.rs` |
| `harness/` | 行为对拍 crate，独立工作区，路径依赖内核各包；`src/rt.rs` 是适配层（每个函数注明依据的游戏接口，`api_map.tsv` 第 5 列同步登记） |
| `py/survey.py` | 能力、遗物钩子方法的同口径调查（M4） |
| `samples/` | 几张牌（含选牌续接、OnTurnEndInHand）和一种药水的 IR 与生成代码样例 |

从游戏源码提出的全量语法树、IR、生成代码都写到仓库根的 `target/transpile-pilot/`，不入库。下面的命令都在仓库根执行，`$DECOMPILED` 是本机 v0.114.0 `sts2.dll` 的反编译目录（含 `MegaCrit.Sts2.Core.Models.Cards` 等子目录）。不需要联网：提取器只引用 SDK 里的 Roslyn，harness 用根目录的 `Cargo.lock` 与本机 cargo 缓存。

## 1. 构建提取器

```bash
dotnet build tools/transpile-pilot/extractor/Extractor.csproj -nologo -v q
```

Roslyn 的位置默认取 `$(RoslynTargetsPath)/bincore`（SDK 自带），需要时用 `-p:RoslynBin=<目录>` 指定。

## 2. 提取语法树

```bash
for ns in Cards CardPools Powers Relics Potions; do dotnet target/transpile-pilot/extractor/bin/Debug/net9.0/Extractor.dll "$DECOMPILED" target/transpile-pilot/ast/$(echo $ns | tr A-Z a-z).json MegaCrit.Sts2.Core.Models.$ns; done
```

## 3. 提升 IR 与覆盖率（M1）

```bash
python3 tools/transpile-pilot/py/extract.py target/transpile-pilot/ast target/transpile-pilot/ir -v
```

## 4. 词汇表与对应表覆盖（M0）

```bash
python3 tools/transpile-pilot/py/vocab.py target/transpile-pilot/ir/cards.json tools/transpile-pilot/api_map.tsv --json target/transpile-pilot/vocab.json
```

## 5. 数值比对（M1）

```bash
python3 tools/transpile-pilot/py/numbers.py target/transpile-pilot/ir/cards.json . -v
```

明细写到 `target/transpile-pilot/ir/numbers.json`。

## 6. 生成 Rust

第 3 步同时写出 `ir/cards.json`（含 `OnTurnEndInHand`）和 `ir/potions.json`。

```bash
python3 tools/transpile-pilot/py/gen.py target/transpile-pilot/ir/cards.json tools/transpile-pilot/api_map.tsv target/transpile-pilot/gen/all_gen.rs --pool all --potions target/transpile-pilot/ir/potions.json --report target/transpile-pilot/gen/report.json
```

`--pool` 可以是 `all` 或逗号分隔的牌池名（`Ironclad,Silent,…`）。报告里 `skipped` / `hook_skipped` / `potion_skipped` 写了每个未生成对象的原因。生成器遇到不认识的 IR 形态、未处理的命名参数一律拒绝，不猜。

内核的 `ContentDispatcher` 特质改了以后，重生成包装分发器（出牌、续接、`card_on_turn_end_in_hand`、`potion_on_use` 四个方法路由到生成代码，其余委托给 `Sts2Content`）：

```bash
python3 tools/transpile-pilot/py/gen_dispatch.py . tools/transpile-pilot/harness/src/dispatch.rs
```

## 7. 行为对拍

harness 用 `include!` 读第 6 步的 `all_gen.rs`，所以要先跑第 6 步。只用调试版、限制并行：

```bash
cargo build -j 2 --offline --manifest-path tools/transpile-pilot/harness/Cargo.toml --target-dir target/transpile-pilot/harness-target
```

```bash
H=target/transpile-pilot/harness-target/debug/transpile-pilot-harness
$H --seeds 20 --json target/transpile-pilot/onplay.json      # 牌的 OnPlay
$H --seeds 20 --hooks --json target/transpile-pilot/hooks.json  # 牌的 OnTurnEndInHand
$H --seeds 30 --potions --json target/transpile-pilot/potions.json  # 药水 OnUse
$H --show Wish 6 0                                          # 打印某张牌某个局面（种子 6、未升级）的牌堆
```

参数：`--seeds N` 每张牌每个升级状态的随机局面数（默认 30）；`--card Bash` 只跑一张；`--verbose` 打印不一致的例子。OnPlay 每行输出：用例数、`eff`（有效用例：手写实现的结果与「被测牌什么也不做」的基线不同）、状态比较次数、两边都报错的用例数（`both-err`，没测到）、导出一致但内部状态不同的用例数（`raw-neq`）、结论。随机局面按被测牌所属角色建局（无色等按种子轮换六个角色），带充能球、星、Osty、箭、伸展、中毒、灾厄等前置。

漏斗表：

```bash
python3 tools/transpile-pilot/py/funnel.py target/transpile-pilot/ir/cards.json tools/transpile-pilot/api_map.tsv target/transpile-pilot/gen/report.json target/transpile-pilot/onplay.json --min-eff 6 --md
```

## 7b. 变异测试

逐个把生成牌用到的变量 +1、逐条删掉效果语句，看对拍能否发现（只按导出状态判检出）；`--sample K` 每张牌每类最多取 K 个：

```bash
$H --seeds 20 --mutate --json target/transpile-pilot/mutate.json
```

## 8. 能力、遗物调查（M4）

```bash
python3 tools/transpile-pilot/py/survey.py target/transpile-pilot/ast tools/transpile-pilot/api_map.tsv .
```

结果写到 `target/transpile-pilot/survey.json`。
