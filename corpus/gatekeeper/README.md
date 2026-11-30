# 守门语料（gatekeeper）：随机阵容的常规局面

**这是随机生成的阵容，不是真实对局。** 场景来自上游离线宿主的 `FuzzScenarioGenerator`（与锁步对拍 `--lockstep` 同一套生成：种子、phase、场次编号决定内容），在真游戏 `sts2.dll` 里开战到第 1 回合可操作时抓取，不执行任何动作。

用途：社区原局（`corpus/restored/`）和社区任务（`corpus/community/`）偏难。只在偏难语料上调搜索参数，可能让常规局面退步；这批语料用来守门——改搜索或口径后，在这里也跑一遍，确认常规局面没有变差。

## 内容

| 路径 | 内容 |
|---|---|
| `roots/<名>.json` | LiveStateJson + 宿主元数据（与 `--lockstep --export-roots` 同一写法），另补 `actIndex/mapCol/mapRow`；`sts2 solve` / `sts2 bench` 直接读 |
| `host-requests/<名>.json` | `sts2 solve-host` 的完整请求（同 `--restore-bundle`：生产配置策略、模组默认设置，最长求解 30 秒、并行度 4） |
| `manifest.json` | 每场一条：文件名、种子、phase、场次编号、生成器标签、角色、遭遇、房间类型、模式与统治、进阶、怪物数、幕与地图位置、开战生命；另有按 phase / 角色 / 房间类型 / 模式的计数与跳过原因 |
| `split.json` | 分类（平凡 / 两遍都输 / 非平凡）与调试集 / 保留集 / 守门集划分，由 `tools/gatekeeper_split.py` 生成（规则、种子、各集名单、每根的生成单元、分布）；**已冻结**，建参照表、改搜索后不要重跑 |
| `teacher-csharp.json` | C# 求解器（模组默认设置，并行度 4、预算 30 秒）在真游戏状态上解出的 387 条路线，转成 Rust 动作序列并在 Rust 内核上回放验证（387/387 与 C# 自己的裁判一致）；`hostActions` 对应宿主请求 / `prepare-host` 的根。生成与用法见 `docs/GATEKEEPER-TEACHER-2026-12-01.md` |
| `reference.json` | 「已知最好结果」参照表（2026-12-01 V3 建，口径 v2，走宿主请求）：候选为生产配置 15 万 / 30 万 / 200 万 × 不重解 / 重解 3 回合 + 15 万重解 5 回合与 C# 老师路线，之后增量并入回合内去重后的新默认候选 `clone1-*`；387 根，参照 358 胜、v2 合计 25325.80；`split` 取自 `split.json`。数字与命令见 `docs/REFERENCE-V3-2026-12-01.md` |
| `force-debug.json` | 划分前后逐根看过（结果或 `STS2_ADAPTIVE_TRACE` 追踪）的根，连同所在生成单元强制进调试集，带原因 |

名字是 `s<种子>-<phase>-f<场次>`，场次是该种子、该 phase、生成场数下的全局编号（与对拍 `target/lockstep/cov-*/` 的 `fNN` 相同）。

## 抽样规则

见 `manifest.json` 的 `sampling` 字段（与下表一致）。每个（种子，phase，生成场数）只取前若干场：

- `sweep` 种子 4026、7001、7002，各生成 200 场，各取第 0–79 场（sweep 的角色按场次轮换 6 个角色，模式按 标准/标准/Dread/Dread/Blitz 轮换）；
- `high-risk` 种子 4026，生成 200 场：前 100 场是高风险清扫，取第 0–49 场；后 100 场是高风险协同，取第 100–129 场；
- `synergy` 种子 4026，生成 58 场，取第 0–28 场（29 个专项场景各一次）；
- `all` 种子 7003，生成 150 场，取第 0–49 场。

两种形式任一导出失败的场不收（`manifest.json` 的 `skipped` 记原因与数量）。抓取是在真游戏开战后的出牌阶段，没有开局停在待选项上的情形。

## 重新生成

前提同 `tools/lockstep-host/README.md`（上游模组已构建、宿主已构建）。每批经 `run.sh`（存档目录前后清单比对）：

```bash
for spec in "4026 sweep 200 0 80" "7001 sweep 200 0 80" "7002 sweep 200 0 80" "4026 high-risk 200 0 50" "4026 high-risk 200 100 30" "4026 synergy 58 0 29" "7003 all 150 0 50"; do
  set -- ${=spec}
  tools/lockstep-host/run.sh gk-$1-$2-$4 --export-gatekeeper --seed $1 --phase $2 --fights $3 --fight-start $4 --fight-count $5 --budget-s 30 --dop 4 --out $PWD/target/gatekeeper/raw
done
python3 -I tools/gatekeeper_corpus.py build target/gatekeeper/raw corpus/gatekeeper
```

内容只取决于游戏版本（v0.114.0）、上游副本与这些参数；宿主请求里的策略取决于模组默认设置。

## 评测用法（2026-12-01 起）

批跑与参照表一律走**宿主请求**（`python3 -I tools/batch_bench.py prepare-host --host-requests corpus/gatekeeper/host-requests -o target/gk/hostroots`，再 `run --host-roots target/gk/hostroots`）：入库 `roots/` 少了 `isNonFinalAct3Boss`，对 3 根第 3 幕非终局首领口径不对。

- 387 根 = 平凡 36（守门集，全部）+ 非平凡 351（调试集 176 / 保留集 175，含生产配置两遍都输的 30 根）。保留集只看合计，不逐根分析、不追踪。
- 建参照表、算遗憾、按集与房间类型汇总的完整命令见 `docs/REFERENCE-V3-2026-12-01.md` 的「复现」（`reference.py merge --split-file corpus/gatekeeper/split.json`；工具说明见 `docs/GATEKEEPER-YARDSTICK-2026-12-01.md` 第 6 节）。
- C# 老师路线（`teacher-csharp.json`）作参照候选：`merge` 加 `--teacher corpus/gatekeeper/teacher-csharp.json --teacher-actions hostActions`（`--scenarios` 用 `prepare-host` 的目录）。与 Rust 批跑逐根对比、按集 / 房间类型 / 角色 / phase 分栏：`python3 -I tools/gatekeeper_teacher.py compare r0=<bench.json> r3=<bench.json>`；调试集里 C# 更好的普通战：`… targets <bench.json>`；分级追踪 + `trace-ref`：`… trace <名单>`。2026-12-01 的结果（r0 合计差 −381、r3 +12.7，普通战仍落后）与普通战落后的原因见 `docs/GATEKEEPER-TEACHER-2026-12-01.md`。

## 验证

抽 20 场用 `sts2 bench`（生产配置，带墙钟上限）确认能读能解，结果见 `docs/LOCKSTEP-COVERAGE-2026-11-30.md`「守门语料」一节。全量批跑不在这里做。
