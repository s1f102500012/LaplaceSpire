# policy-lab：搜索策略实验台

按场景**直接建局**（复用 `sts2-cli/src/scenario.rs`，`#[path]` 引入，不拷贝），用一份对 `SearchPolicy::default()` 的部分覆盖求解一批根，输出与 `sts2 bench -o` 兼容的结果 JSON，可直接交给 `sts2 compare` 和 `tools/reference.py regret`。结果里另带 `policy`（完整生效策略）、`policyOverrides`、`policyFile`、`wallMs`。

独立 crate：自带空 `[workspace]`，不加入根工作区；不改内核、不改 `sts2` 命令行。

正式命令行已支持同样的功能：`sts2 solve` / `sts2 bench` 的 `--policy <策略.json>`（同样的合并规则与未知键报错，结果另带终局字段与完整生效策略），新实验可以直接用它；本实验台保留作历史复现。实验报告见 [`docs/POLICY-LAB-2026-11-30.md`](../../docs/POLICY-LAB-2026-11-30.md)。

## 构建

在工程根目录运行，产物放 `target/policy-lab/build/`（不用默认目标目录）。`Cargo.lock` 是从根工作区拷来的，依赖版本与根工作区一致，可离线构建：

```bash
cargo build --release --offline --manifest-path tools/policy-lab/Cargo.toml --target-dir target/policy-lab/build
```

## 运行

```bash
target/policy-lab/build/release/policy-lab corpus/community/scenarios --policy tools/policy-lab/policies/pf-w30-120-480.json --beam 30 --nodes 2000000 --dop 4 -o target/policy-lab/runs/example.json
```

- 路径：目录（取其中 `*.json`，按文件名排序）或单个场景文件，可给多个。只接受场景文件；根状态 JSON 会报错（导出再导入的根和直接建局的根搜索结果有差异，参照表按直接建局生成）。
- `--policy`：必给。基准是 `SearchPolicy::default()`，但 `timeBudgetMs = 0`（与 `sts2 bench` 相同，不限时）。
- `--dop` / `--beam` / `--nodes` / `--time-ms`：在策略文件之后再覆盖对应字段，并记进结果的 `policyOverrides`。
- `--print-policy`：只打印生效策略后退出，用来查字段名：

```bash
target/policy-lab/build/release/policy-lab --policy tools/policy-lab/policies/default.json --print-policy
```

算遗憾（`--work-dir` 指到实验台自己的目录，不碰 `target/reference`）：

```bash
python3 -I tools/reference.py regret target/policy-lab/runs/example.json --sts2 target/queen-rel/release/sts2 --scenarios corpus/community/scenarios --work-dir target/policy-lab/refwork
```

## 策略 JSON

顶层是对象，键名是 `SearchPolicy` 的 serde 名字（camelCase）。对象逐键递归合并，其它值（数组、`null`、数字……）整体替换。不认识的键报错，包括嵌套在整体替换的值里的键（合并后反序列化再序列化，与合并结果逐项比对）。

```json
{
  "useBeamWidthPortfolio": true,
  "beamWidthPortfolioWidths": [30, 120, 480],
  "beamWidthPortfolioPlainBaselineMember": false
}
```

```json
{ "accelerations": { "enablePor": false } }
```

枚举写变体名，如 `"portfolioSchedulingMode": "Parallel"`。

## 等价性验证

空覆盖 + 束宽 60 + 节点 20000，与 `sts2 bench` 的历史结果逐字相同（64 根动作序列和节点数）：

```bash
target/policy-lab/build/release/policy-lab corpus/community/scenarios --policy tools/policy-lab/policies/mid-equivalence.json --dop 4 -o target/policy-lab/eq-mid.json
```

```bash
target/queen-rel/release/sts2 compare target/community/bench-mid.json target/policy-lab/eq-mid.json --exact
```

## 批量实验

`experiments.json` 列出本次的全部配置（名字、策略文件、束宽、组）；`suite.py` 逐个跑 policy-lab（节点上限 200 万、`--dop 4`、单个配置超过 300 秒中止），再跑 `regret`，结果放 `target/policy-lab/runs/`。已有结果的配置跳过，`--force` 重跑。

```bash
python3 -I tools/policy-lab/suite.py run --only base,pf
```

```bash
python3 -I tools/policy-lab/suite.py table --sort
```

`--only` 接受配置名、组名或 `前缀*`，逗号分隔。`table` 另把汇总（含逐根遗憾、按文件名排序后奇偶两半的遗憾）写到 `target/policy-lab/summary.json`。

`policies/` 里是本次用到的全部策略文件。

报告用的分析表（外部取最优重算、效率排序、超过参照的根、代表根、奇偶两半）：

```bash
python3 -I tools/policy-lab/analyze.py
```
