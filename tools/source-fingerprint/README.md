# 原版源码指纹（source-fingerprint）

给内核手写移植的每个实体（牌、能力、遗物、药水、怪物、充能球、附魔、苦痛、统御、遭遇）记下它在游戏原版源码里对应逻辑的指纹；游戏更新后重新算一遍、两份比对，列出哪些实体的原版逻辑变了、变在哪个子块，按影响排出需要人工同步的清单。指纹的定义、取舍、验证结果与已知风险见 [`docs/SOURCE-FINGERPRINT-2026-11-30.md`](../../docs/SOURCE-FINGERPRINT-2026-11-30.md)。

| 路径 | 内容 |
|---|---|
| `extractor/` | C# 控制台程序，用 .NET SDK 自带的 Roslyn 做纯语法分析，输出规范化语法树（JSONL，字符串只留哈希） |
| `fp.py` | `snapshot` / `diff` / `coverage` / `show` 四个命令；表现调用忽略表引用 `tools/transpile-pilot/py/lift.py` |
| `selftest.py` | 自测：在反编译源码副本上做「不该报警」与「应该报警」的改动；`--check-snapshot` 检查快照里没有源码原文 |
| `baselines/` | 入库的基线快照，文件名为游戏版本（当前 `v0.114.0.json`） |

下面的命令都在仓库根执行。`$DECOMPILED` 是某个游戏版本 `sts2.dll` 的全量反编译目录（含 `MegaCrit.Sts2.Core.Models.Cards` 等子目录与 `Properties/AssemblyInfo.cs`），`$GAME_RES` 是游戏安装目录里放 `release_info.json` 的目录。反编译源码是第三方受版权保护的代码，放在仓库外或 `.local/`，不要提交；快照只含名字与哈希，可以入库。中间文件写到 `target/source-fingerprint/`。只需要本机的 dotnet SDK（9.0）与 Python 3，不联网。

## 游戏更新后的操作步骤

### 1. 重新反编译

用与基线**相同版本、相同设置**的反编译器（基线用的是 `ilspycmd 9.1.0.7988 -p`，默认设置，快照的 `decompiler` 字段有记录）。换版本或改语言版本设置会改变输出的语法形状，产生大量误报（实测见设计文档）。ilspycmd 9.1 面向 .NET 8 运行时，只装了 .NET 9 时加 `DOTNET_ROLL_FORWARD=Major`。

```bash
ilspycmd -p -o "$DECOMPILED" "$GAME_DATA/sts2.dll"
```

`$GAME_DATA` 是游戏安装目录里放 `sts2.dll` 的目录。

### 2. 构建提取器

`fp.py` 发现提取器没构建或源码更新过会自动构建，也可以手动：

```bash
dotnet build tools/source-fingerprint/extractor/FpExtract.csproj -nologo -v q
```

Roslyn 的位置默认取 `$(RoslynTargetsPath)/bincore`（SDK 自带），需要时用 `-p:RoslynBin=<目录>` 指定。

### 3. 生成新版本快照

```bash
python3 tools/source-fingerprint/fp.py snapshot "$DECOMPILED" target/source-fingerprint/new.json --release-info "$GAME_RES/release_info.json" --decompiler "ilspycmd 9.1.0.7988 -p"
```

版本号取自 `release_info.json` 的 `version`（同时记下 `commit`）；反编译目录里只有程序集的 `AssemblyInformationalVersion`（形如 `0.1.0+<提交号>`，也记进快照），不含 `v0.x.y` 版本号。没有 `release_info.json` 时用 `--game-version v0.x.y` 手填。全量约 3 秒、内存约 130 MB。

### 4. 与基线比对

```bash
python3 tools/source-fingerprint/fp.py diff tools/source-fingerprint/baselines/v0.114.0.json target/source-fingerprint/new.json --kernel . --md target/source-fingerprint/diff.md --json target/source-fingerprint/diff.json
```

报告内容：按类别汇总；需要人工同步的清单（按分数排序，`--kernel` 给出时内核枚举里有的实体排在前面）；非框架基类的变化与受影响实体数；新增、删除的实体；每个行为变化实体的变化子块（`meta:` 元数据、`vars:` 数值声明、`upgrade:` 升级、`hook:` 钩子/`OnPlay`、`logic:` 带逻辑的重写属性、`helper:` 本类辅助成员、`field:` 字段、`nested:` 嵌套类型），辅助成员变化时列出调用它的成员；仅表现成员变化的实体（通常不用同步）；引擎层变化的类与成员、受影响实体数（估计）；引用了变化实体、自身指纹没变的「间接受影响」实体。两份快照的规范化版本、反编译器或表现规则不同时，报告开头有警告。

### 5. 核对覆盖

```bash
python3 tools/source-fingerprint/fp.py coverage target/source-fingerprint/new.json .
```

列出「游戏里有、内核枚举里没有」和反过来的实体，新版本新增的实体会出现在前一类里。

### 6. 按清单同步，然后更新基线

逐条对照原版改内核。排查某个实体到底哪些内容进了指纹，可以打印它规范化后的各成员（读上一次 `snapshot` 的中间文件）：

```bash
python3 tools/source-fingerprint/fp.py show Bash
```

引擎层的类加 `--which engine`。同步完成后把新快照存成 `baselines/<新版本>.json` 并提交；提交前检查快照里没有源码原文：

```bash
python3 tools/source-fingerprint/selftest.py "$DECOMPILED" --check-snapshot tools/source-fingerprint/baselines/v0.114.0.json
```

## 自测

改了提取器、`fp.py` 的规范化或忽略规则后跑一遍（约 10 秒，副本放在 `target/source-fingerprint/selftest/`，原始反编译目录只读）：

```bash
python3 tools/source-fingerprint/selftest.py "$DECOMPILED"
```

规范化结果变了（同一份源码的哈希会变）时，把 `fp.py` 里的 `NORM_VERSION` 加一，并用新工具重新生成基线，否则 `diff` 会把新旧规则的差异当成游戏变化。
