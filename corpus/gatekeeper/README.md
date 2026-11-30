# 守门语料（gatekeeper）：随机阵容的常规局面

**这是随机生成的阵容，不是真实对局。** 场景来自上游离线宿主的 `FuzzScenarioGenerator`（与锁步对拍 `--lockstep` 同一套生成：种子、phase、场次编号决定内容），在真游戏 `sts2.dll` 里开战到第 1 回合可操作时抓取，不执行任何动作。

用途：社区原局（`corpus/restored/`）和社区任务（`corpus/community/`）偏难。只在偏难语料上调搜索参数，可能让常规局面退步；这批语料用来守门——改搜索或口径后，在这里也跑一遍，确认常规局面没有变差。

## 内容

| 路径 | 内容 |
|---|---|
| `roots/<名>.json` | LiveStateJson + 宿主元数据（与 `--lockstep --export-roots` 同一写法），另补 `actIndex/mapCol/mapRow`；`sts2 solve` / `sts2 bench` 直接读 |
| `host-requests/<名>.json` | `sts2 solve-host` 的完整请求（同 `--restore-bundle`：生产配置策略、模组默认设置，最长求解 30 秒、并行度 4） |
| `manifest.json` | 每场一条：文件名、种子、phase、场次编号、生成器标签、角色、遭遇、房间类型、模式与统治、进阶、怪物数、幕与地图位置、开战生命；另有按 phase / 角色 / 房间类型 / 模式的计数与跳过原因 |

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

## 验证

抽 20 场用 `sts2 bench`（生产配置，带墙钟上限）确认能读能解，结果见 `docs/LOCKSTEP-COVERAGE-2026-11-30.md`「守门语料」一节。全量批跑不在这里做。
