# 已知问题：内核与原版不一致

只收录逐条读过两边源码、确认 Rust 的数值或行为与《杀戮尖塔 2》v0.114.0 原版不同的条目（行为类条目的「Rust 值」「原版值」两栏写的是行为）。按约定，与真游戏对拍完成、正式分叉之前只记录不修。等价写法、脚本误报不在这里，见对应的审计文档。

追加规则：每条一个三级标题「实体中文名 EnglishName（类别）」，下面固定五个字段；新条目加在文件末尾，在「来源」里写明是哪次审计或哪个报告发现的。

影响判断取值：`会改变战斗结果` / `大概率无影响` / `不确定`，并写依据。

---

### 追命之刃 SeekingEdge（卡牌）

- **Rust 位置**：`sts2-content/src/cards/regent.rs:1459`，`CardId::SeekingEdge` 臂里 `apply_self_power(..., PowerId::SeekingEdgePower, if upg { 5 } else { 1 })`
- **Rust 值**：未升级施加 1 层 `SeekingEdgePower`，升级后 5 层
- **原版值**：`SeekingEdge.OnPlay` 固定施加 1 层（`PowerCmd.Apply<SeekingEdgePower>(..., 1m, ...)`），`OnUpgrade` 只把 `ForgeVar` 从 7 加到 11；Rust 的铸造值 7→11 正确
- **影响判断**：大概率无影响。`SeekingEdgePower` 自身没有任何钩子，`StackType` 为 Single，原版注释写明它只供 SovereignBlade 检查「有没有」（`SovereignBlade` 里 `HasPower<SeekingEdgePower>()` 决定单体还是全体）；Rust 里读它的两处都在 SovereignBlade（`sts2-content/src/cards/colorless_special.rs:2240` 判存在、`:4044` 判 `amount > 0`），也只看有无。差别只体现在层数显示、状态快照和以层数为键的去重上；若有别的效果按 buff 层数通算（本次没发现），才会改变结果
- **来源**：`tools/check_card_numbers.py` 升级数对检查，2026-11-30 人工复核；见 `docs/NUMBERS-AUDIT-2026-11-30.md`

### 护臂（官方中文名未核对） Vambrace（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_n_z.rs:503` 的 `get_card_handle`（同文件 `:3423` Vambrace 的 `ModifyBlockMultiplicative` 读它）；空柄来源是 `sts2-kernel/src/snapshot.rs:623` 的 `"CardHandle" => FieldValue::CardHandle(dto.int_value.unwrap_or(0))`
- **Rust 值**：从抓取状态导入时，`Vambrace._triggeringCard` 为空（抓取器写 `{"kind":"CardHandle"}`，没有 intValue），被导入成柄 0；`get_card_handle` 不检查 `> 0`，于是返回 `Some(CardHandle(0))`，`triggering.is_none() || triggering == card_source` 不成立，倍率为 1，本场第一次用牌获得的格挡没有翻倍。同一个 getter 还被 `UnsettlingLamp._triggeringCard` 使用（`:3320` 起，读码，未实测）。`relics/batch_a_m.rs:460` 和 `powers/batch_n_z.rs:1386` 的同类 getter 都带 `if *h > 0` 守卫，没有这个问题
- **原版值**：`Vambrace.ModifyBlockMultiplicative` 在 `TriggeringCard == null` 时返回 2（`BeforeCombatStart` 会把它置为 null）
- **影响判断**：会改变战斗结果。锁步对拍实测（`sweep_010_necrobinder_standard_louse_progenitor_normal` 第 5 步，打出 WahCho+）：原版玩家格挡为 8，Rust 为 4。只要求解根是从游戏中途抓取的状态导入的就会触发，模组的游戏内 Rust 求解路径就是这样；Rust 自己从开战推进时，字段是缺失的，不受影响
- **来源**：`tools/lockstep-host` 锁步对拍 2026-11-30，复现包 `target/lockstep/m3-20/repro/player.block/`；见 `docs/LOCKSTEP-2026-11-30.md` J 类

### 幽灵种子（官方中文名未核对） GhostSeed（遗物）

- **Rust 位置**：`sts2-content/src/relics/batch_a_m.rs:2471`，`RelicId::GhostSeed` 臂只处理 `HookSlot::AfterRoomEntered`；掩码（生成表）含 `AfterCardEnteredCombat`，但没有对应处理代码
- **Rust 值**：只在开战时给手牌、抽牌堆、弃牌堆、消耗堆、打出区里的基础打击 / 防御加虚无；战斗中途进入战斗的牌不处理
- **原版值**：`GhostSeed.AfterRoomEntered` 处理开战时的全部牌，另外 `GhostSeed.AfterCardEnteredCombat` 让战斗中途进入战斗、本地关键词里没有虚无的基础打击 / 防御获得虚无
- **影响判断**：大概率无影响。复制牌会带上原牌的虚无，v0.114.0 里也没找到在战斗中新生成基础打击 / 防御的效果；只有先去掉某张打击 / 防御的虚无、再让它的复制品进入战斗这类组合才会出现差别
- **来源**：`tools/audit_hooks.py` 钩子覆盖对照，2026-11-30 人工复核；见 `docs/HOOKS-AUDIT-2026-11-30.md`
