# 规则转译小样（transpile-pilot）

验证「读游戏自己的源码，机器翻译成内核能执行的规则」能不能走通。结论与数字见 [`docs/TRANSPILE-PILOT-2026-11-30.md`](../../docs/TRANSPILE-PILOT-2026-11-30.md)。

| 路径 | 内容 |
|---|---|
| `extractor/` | C# 控制台程序，用 .NET SDK 自带的 Roslyn 做纯语法分析，把反编译源码转成通用语法树 JSON |
| `py/astlib.py` | 语法树遍历、渲染、调用键 |
| `py/lift.py`、`py/extract.py` | 语法树 → IR（格式见 `IR.md`），统计结构完整率与失败原因（M1） |
| `py/vocab.py`、`api_map.tsv` | 词汇表与「游戏 API → 内核」对应表（M0） |
| `py/numbers.py` | 用 IR 对照内核的元数据表与手写数值（M1） |
| `py/gen.py` | IR → Rust（M2，目前只做 `OnPlay`） |
| `py/gen_dispatch.py` | 从内核 `ContentDispatcher` 特质生成包装分发器 `harness/src/dispatch.rs` |
| `harness/` | 行为对拍 crate（M3），独立工作区，路径依赖内核各包 |
| `py/survey.py` | 能力、遗物钩子方法的同口径调查（M4） |
| `samples/` | 四张牌的 IR 与生成代码样例 |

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

## 6. 生成铁甲战士的 Rust（M2）

```bash
python3 tools/transpile-pilot/py/gen.py target/transpile-pilot/ir/cards.json tools/transpile-pilot/api_map.tsv target/transpile-pilot/gen/ironclad_gen.rs --pool Ironclad --report target/transpile-pilot/gen/ironclad_report.json
```

内核的 `ContentDispatcher` 特质改了以后，重生成包装分发器：

```bash
python3 tools/transpile-pilot/py/gen_dispatch.py . tools/transpile-pilot/harness/src/dispatch.rs
```

## 7. 行为对拍（M3）

harness 用 `include!` 读第 6 步的生成文件，所以要先跑第 6 步。

```bash
cargo build --offline --manifest-path tools/transpile-pilot/harness/Cargo.toml --target-dir target/transpile-pilot/harness-target
```

```bash
target/transpile-pilot/harness-target/debug/transpile-pilot-harness --seeds 40 --json target/transpile-pilot/m3.json
```

参数：`--seeds N` 每张牌每个升级状态的随机局面数（默认 30）；`--card Bash` 只跑一张；`--verbose` 打印不一致的例子。每行输出：用例数、状态比较次数、两边都报错的用例数（`both-err`，这些用例实际上没测到）、导出一致但内部状态不同的用例数（`raw-neq`）、结论。

变异测试（逐个把生成牌用到的变量 +1，看对拍能否发现）：

```bash
target/transpile-pilot/harness-target/debug/transpile-pilot-harness --seeds 40 --mutate --json target/transpile-pilot/m3-mutate.json
```

## 8. 能力、遗物调查（M4）

```bash
python3 tools/transpile-pilot/py/survey.py target/transpile-pilot/ast tools/transpile-pilot/api_map.tsv .
```

结果写到 `target/transpile-pilot/survey.json`。
