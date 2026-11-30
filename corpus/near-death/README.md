# 濒死局（near-death）：人为压低开战生命构造的「能赢但常规搜索输」的根

**这是人为构造的局面，不是真实对局。** 出发点是守门语料（`corpus/gatekeeper/`）里生产配置能赢的宿主根，只把玩家开战时的**当前生命**压低（最大生命与其余状态一律不动），找出关掉败局救援的生产配置开始输、但更强的搜索还能赢的生命值。用途：验证败局救援（`defeatRescue`，`docs/LOST-ROOTS-2026-11-30.md`）不是在 3 根样本上过拟合出来的，并作为一批对搜索有区分度的生死题。做法、结果与局限见 `docs/NEAR-DEATH-SET-2026-12-01.md`。

## 内容

| 路径 | 内容 |
|---|---|
| `debug-manifest.json` | 调试集一侧：探过的每根（生成单元、房间类型、原生命、状态、临界生命、关救援探过的全部生命点与胜负），以及每个候选根（关救援输）的改后生命、sha256、四个配置的胜负 / 终局生命 / 节点数 / v2、是否「确实能赢」（`winnable`）、救援是否救活（`rescued`） |
| `holdout-manifest.json` | 保留集一侧：**只造不看**——只有合计与根名 / 改后生命 / sha256 / `winnable`，不带逐配置结果；不要逐根看、不要据此改流程或调搜索 |

根文件不入库（两侧合计数百个候选、每个约 46 KB），由下面一条命令从宿主根确定地重新生成，并逐个核对清单里的 sha256。

## 改了什么

`tools/near_death.py` 的 `set_hp`：`player.currentHp` 与 `creatures[]` 里 `isPlayer` 那条的 `currentHp` 同时改成新值（内核导入两处分别读）；`maxHp`、`cumulativeHpLost`、`damageHistory` 不动。带红颅骨（`RELIC.RED_SKULL`）的根在新生命 ≤ 最大生命一半时补上它进房间时本该给的力量 +3 并置 `_strengthApplied`（本批候选里没有出现这种根）。根名是 `<原根名>-hp<新生命>`；原根旁的 `.policy.json`（`isNonFinalAct3Boss`）一并带上。

## 重新生成

```bash
cargo build -p sts2-cli --release -j 4
python3 -I tools/batch_bench.py prepare-host --host-requests corpus/gatekeeper/host-requests -o target/gk/hostroots
# 只要根文件：
python3 -I tools/near_death.py regen --manifest corpus/near-death/debug-manifest.json --winnable-only -o target/near-death/debug-winnable
python3 -I tools/near_death.py regen --manifest corpus/near-death/holdout-manifest.json --winnable-only -o target/near-death/holdout-winnable
```

去掉 `--winnable-only` 生成全部候选（含所有配置都输的）。从头重跑临界生命搜索与判定见文档的复现一节。
