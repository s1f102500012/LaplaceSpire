# 已知问题：内核写死数值与原版不一致

只收录逐条读过两边源码、确认 Rust 数值与《杀戮尖塔 2》v0.114.0 原版不同的条目。等价写法、脚本误报不在这里，见对应的审计文档。

追加规则：每条一个三级标题「实体中文名 EnglishName（类别）」，下面固定五个字段；新条目加在文件末尾，在「来源」里写明是哪次审计或哪个报告发现的。

影响判断取值：`会改变战斗结果` / `大概率无影响` / `不确定`，并写依据。

---

### 追命之刃 SeekingEdge（卡牌）

- **Rust 位置**：`sts2-content/src/cards/regent.rs:1459`，`CardId::SeekingEdge` 臂里 `apply_self_power(..., PowerId::SeekingEdgePower, if upg { 5 } else { 1 })`
- **Rust 值**：未升级施加 1 层 `SeekingEdgePower`，升级后 5 层
- **原版值**：`SeekingEdge.OnPlay` 固定施加 1 层（`PowerCmd.Apply<SeekingEdgePower>(..., 1m, ...)`），`OnUpgrade` 只把 `ForgeVar` 从 7 加到 11；Rust 的铸造值 7→11 正确
- **影响判断**：大概率无影响。`SeekingEdgePower` 自身没有任何钩子，`StackType` 为 Single，原版注释写明它只供 SovereignBlade 检查「有没有」（`SovereignBlade` 里 `HasPower<SeekingEdgePower>()` 决定单体还是全体）；Rust 里读它的两处都在 SovereignBlade（`sts2-content/src/cards/colorless_special.rs:2240` 判存在、`:4044` 判 `amount > 0`），也只看有无。差别只体现在层数显示、状态快照和以层数为键的去重上；若有别的效果按 buff 层数通算（本次没发现），才会改变结果
- **来源**：`tools/check_card_numbers.py` 升级数对检查，2026-11-30 人工复核；见 `docs/NUMBERS-AUDIT-2026-11-30.md`
