using System.Text.Json.Nodes;

namespace OfflineSearchHarness;

/// <summary>
/// 比较前的归一化与针对性忽略（在 <c>sts2 diff-state --canonical</c> 之前，对 R_{k+1} 与 S_{k+1} 的副本做）。
///
/// 每条规则对应一类经过核实的「表示不同、语义相同」或「抓取口径」差异：
///   - 等价：把 Rust 的表示换算成抓取器（原版）的口径，换算只用 Rust 自己状态里的值；换算后仍不同的照常报出。
///   - 口径：真游戏一侧导出的是派生 / 哨兵值，Rust 一侧按同一口径换算后再比（同样只用 Rust 自己的值）。
///   - 忽略：只在写明的精确条件下删掉某个字段（两边都删或只删 Rust 独有的那一项），不整字段忽略。
/// 规则只改比较用的副本，不改 Rust 连走用的状态。每次运行的汇总列出各条规则改写了多少处（<c>norm_rules</c>）。
///
/// 每条规则可带一个「扰动」：在 Rust 的输入状态上把该字段换成等价的另一种表示（或翻转一个声称不被读取的字段），
/// 对拍器用 <c>--probe-norm</c> 在真实请求上各重跑一次、比较两次输出（都过归一化）：两次输出必须完全相同，
/// 否则说明这个字段会影响结算，等价 / 无害的判断不成立（计 probe_fail 并存包）。
/// 依据与核实记录见 docs/CAPTURE-GAPS-AND-PRIVATE-FIELDS-2026-12-01.md。
/// </summary>
internal static class CompareNormalizer
{
    internal sealed record Rule(
        string Id,
        string Kind,            // 等价 | 口径 | 忽略
        string Condition,       // 精确条件（给人看，汇总与文档里列出）
        Func<JsonObject, JsonObject, int> Apply,   // (Rust 状态, 真游戏状态) → 改写处数
        Func<JsonObject, int>? Perturb);           // Rust 输入状态上的等价扰动 → 改写处数（0 = 不适用）

    // ---------------- 小工具 ----------------

    private static IEnumerable<JsonObject> Objs(JsonNode? n) => (n as JsonArray)?.OfType<JsonObject>() ?? [];

    private static JsonObject Pf(JsonObject owner, string key = "privateFields")
    {
        if (owner[key] is JsonObject o) return o;
        JsonObject n = new();
        owner[key] = n;
        return n;
    }

    private static bool? GetBool(JsonObject fields, string k)
        => fields[k] is JsonObject fv && fv["boolValue"] is JsonNode b ? b.GetValue<bool>() : null;

    private static int? GetInt(JsonObject fields, string k)
        => fields[k] is JsonObject fv && fv["intValue"] is JsonNode b ? b.GetValue<int>() : null;

    private static decimal? GetDec(JsonObject fields, string k)
        => fields[k] is JsonObject fv && fv["decimalValue"] is JsonNode b ? b.GetValue<decimal>() : null;

    private static JsonObject BoolFv(bool v) => new() { ["kind"] = "Bool", ["boolValue"] = v };
    private static JsonObject IntFv(int v) => new() { ["kind"] = "Int", ["intValue"] = v };
    private static JsonObject DecFv(decimal v) => new() { ["kind"] = "Decimal", ["decimalValue"] = v };

    private static IEnumerable<JsonObject> Relics(JsonObject st, string id) => Objs(st["relics"]).Where(r => r["relicId"]?.GetValue<string>() == id);
    private static IEnumerable<JsonObject> Cards(JsonObject st, string id) => Objs(st["cards"]).Where(c => c["cardId"]?.GetValue<string>() == id);
    private static IEnumerable<JsonObject> Powers(JsonObject st, string id)
        => Objs(st["creatures"]).SelectMany(c => Objs(c["powers"])).Where(p => p["powerId"]?.GetValue<string>() == id);
    private static IEnumerable<JsonObject> Monsters(JsonObject st, string id)
        => Objs(st["creatures"]).Where(c => c["monsterId"]?.GetValue<string>() == id).Select(c => c["monster"] as JsonObject).OfType<JsonObject>();

    /// <summary>私有字段缺省 → Rust 读取方的缺省值（Rust 读不到这一项时就按这个值算）。</summary>
    private static int FillDefault(IEnumerable<JsonObject> owners, string key, Func<JsonObject> fv)
    {
        int n = 0;
        foreach (JsonObject o in owners)
        {
            JsonObject pf = Pf(o);
            if (pf[key] == null) { pf[key] = fv(); n++; }
        }
        return n;
    }

    // ---------------- 规则 ----------------

    internal static readonly Rule[] Rules =
    [
        // ---- F01 PaelsEye ----
        // 原版没有这个字段；抓取器导出 !used && wasPart。Rust 的值是「最近一次 BeforeSideTurnEndEarly 算出的本回合资格」，
        // 只在同一回合结束流程里紧接着的 ShouldTakeExtraTurnEarly 读。换算：用 Rust 自己的 used / wasPart 按抓取器公式重算。
        new("paels-eye-eligible", "等价",
            "relics[PAELS_EYE].privateFields.PaelsEye._eligibleForExtraTurn（Rust 侧）:= !_usedThisCombat(缺省 false) && _wasOwnerPartOfLastPlayerTurn(缺省 true)",
            static (r, _) =>
            {
                int n = 0;
                foreach (JsonObject rel in Relics(r, "RELIC.PAELS_EYE"))
                {
                    JsonObject pf = Pf(rel);
                    bool v = !(GetBool(pf, "PaelsEye._usedThisCombat") ?? false) && (GetBool(pf, "PaelsEye._wasOwnerPartOfLastPlayerTurn") ?? true);
                    if (GetBool(pf, "PaelsEye._eligibleForExtraTurn") != v) { pf["PaelsEye._eligibleForExtraTurn"] = BoolFv(v); n++; }
                }
                return n;
            },
            static s =>
            {
                int n = 0;
                foreach (JsonObject rel in Relics(s, "RELIC.PAELS_EYE"))
                {
                    JsonObject pf = Pf(rel);
                    pf["PaelsEye._eligibleForExtraTurn"] = BoolFv(!(GetBool(pf, "PaelsEye._eligibleForExtraTurn") ?? false));
                    n++;
                }
                return n;
            }),

        // ---- F07 充能球原始值 ----
        // Rust 新生成的球不写原始值（None），读取点一律按原版初值取：DarkOrb 引爆 6、GlassOrb 被动 4（orbs_enchantments_afflictions.rs）。
        new("orb-raw-default", "等价",
            "player.orbs[DARK_ORB].rawEvokeValue 为 null → 6；player.orbs[GLASS_ORB].rawPassiveValue 为 null → 4（Rust 侧）",
            static (r, _) => FillOrbDefaults(r),
            static s => FillOrbDefaults(s)),

        // ---- F16 / F27 剩余张数 ----
        new("power-cards-left-default", "等价",
            "AUTOMATION_POWER 缺 AutomationPower._cardsLeft → 10；CACOPHONY_POWER 缺 CacophonyPower._cardsLeft → 33（Rust 侧，batch_a_m.rs 读取缺省）",
            static (r, _) => FillDefault(Powers(r, "POWER.AUTOMATION_POWER"), "AutomationPower._cardsLeft", () => IntFv(10))
                           + FillDefault(Powers(r, "POWER.CACOPHONY_POWER"), "CacophonyPower._cardsLeft", () => IntFv(33)),
            static s => FillDefault(Powers(s, "POWER.AUTOMATION_POWER"), "AutomationPower._cardsLeft", () => IntFv(10))
                      + FillDefault(Powers(s, "POWER.CACOPHONY_POWER"), "CacophonyPower._cardsLeft", () => IntFv(33))),

        // ---- F09 卡牌伤害类私有字段 ----
        // Rust 只在改过之后才写这些字段，读取方按缺省值取（ironclad.rs rampage_damage：10、thrash_damage：4+2×升级；
        // defect.rs claw_*：3+升级 / 2+升级；regent.rs kingly_punch_damage：升级 ? 10 : 8）；
        // 抓取器总是导出动态变量的当前值。换算：Rust 缺这一项时按 Rust 读取方的缺省值补上（与升级等级有关的按这张牌的升级算）。
        new("card-private-defaults", "等价",
            "Rust 侧缺省补值：RAMPAGE 的 Rampage._damage → 10；CLAW 的 Claw._damage → 3+升级、Claw._increase → 2+升级；KINGLY_PUNCH 的 KinglyPunch._damage → 升级 ? 10 : 8；THRASH 的 Thrash._damage → 4+2×升级（Decimal）",
            static (r, _) => FillCardDefaults(r),
            static s => FillCardDefaults(s)),

        // ---- Bombardment._hasReplayed ----
        // 原版 v0.114.0 的 Bombardment 没有这个字段（每回合开始从消耗堆自动打出，没有「只重放一次」）；
        // 抓取器按「在消耗堆且历史里有它的自动打出」派生一个值导出；内核没有任何地方读这个键（grep 无结果）。
        new("bombardment-has-replayed", "忽略",
            "CARD.BOMBARDMENT 的私有字段 Bombardment._hasReplayed：两边都删（原版无此字段、抓取器派生、内核不读）",
            static (r, l) => DropCardField(r, "CARD.BOMBARDMENT", "Bombardment._hasReplayed") + DropCardField(l, "CARD.BOMBARDMENT", "Bombardment._hasReplayed"),
            static s =>
            {
                int n = 0;
                foreach (JsonObject c in Cards(s, "CARD.BOMBARDMENT")) { Pf(c)["Bombardment._hasReplayed"] = BoolFv(!(GetBool(Pf(c), "Bombardment._hasReplayed") ?? false)); n++; }
                return n;
            }),

        // ---- F14 PenNib ----
        // 原版的属性 setter 对 10 取模，抓取器导出取模后的值；Rust 不取模、按「是 10 的倍数」触发。换算：Rust 值对 10 取模。
        new("pen-nib-mod10", "等价",
            "relics[PEN_NIB].privateFields.PenNib._attacksPlayed（Rust 侧）:= 值 mod 10",
            static (r, _) =>
            {
                int n = 0;
                foreach (JsonObject rel in Relics(r, "RELIC.PEN_NIB"))
                {
                    JsonObject pf = Pf(rel);
                    if (GetInt(pf, "PenNib._attacksPlayed") is int v && v % 10 != v) { pf["PenNib._attacksPlayed"] = IntFv(v % 10); n++; }
                }
                return n;
            },
            static s =>
            {
                int n = 0;
                foreach (JsonObject rel in Relics(s, "RELIC.PEN_NIB"))
                {
                    JsonObject pf = Pf(rel);
                    pf["PenNib._attacksPlayed"] = IntFv((GetInt(pf, "PenNib._attacksPlayed") ?? 0) + 10);
                    n++;
                }
                return n;
            }),

        // ---- F08 TwoTailedRat ----
        new("two-tailed-rat-starter-slot", "等价",
            "TWO_TAILED_RAT：Rust 私有字段有 TwoTailedRat._starterMoveIndex 且设定字段没有 → 挪到设定字段（抓取器放设定字段，Rust 读取两处都查）",
            static (r, _) => MoveField(Monsters(r, "MONSTER.TWO_TAILED_RAT"), "TwoTailedRat._starterMoveIndex", "privateFields", "setupFields"),
            static s =>
            {
                // 扰动：私有字段里有就挪到设定字段，否则设定字段里有就挪到私有字段。
                int n = 0;
                foreach (JsonObject m in Monsters(s, "MONSTER.TWO_TAILED_RAT"))
                    n += (m["privateFields"] as JsonObject)?["TwoTailedRat._starterMoveIndex"] != null
                        ? MoveField([m], "TwoTailedRat._starterMoveIndex", "privateFields", "setupFields", onlyIfMissing: false)
                        : MoveField([m], "TwoTailedRat._starterMoveIndex", "setupFields", "privateFields", onlyIfMissing: false);
                return n;
            }),

        // ---- F06 Axebot ----
        new("axebot-setup-copy", "等价",
            "AXEBOT：Rust 设定字段 Axebot._stockAmount 与私有字段同名项同值 → 删设定字段那一份（重生传参的副本，抓取器只在私有字段导出）",
            static (r, _) => DropSetupCopy(Monsters(r, "MONSTER.AXEBOT"), "Axebot._stockAmount"),
            static s => DropSetupCopy(Monsters(s, "MONSTER.AXEBOT"), "Axebot._stockAmount")),

        // ---- F17 ToricToughness ----
        new("toric-stored-block-int", "等价",
            "TORIC_TOUGHNESS_POWER 的 <StoredBlock>k__BackingField：Rust 侧整数值的 Decimal → Int（抓取器写 Int，Rust 读取兼容两种）",
            static (r, _) => DecToInt(Powers(r, "POWER.TORIC_TOUGHNESS_POWER"), "ToricToughnessPower.<StoredBlock>k__BackingField"),
            static s => DecToInt(Powers(s, "POWER.TORIC_TOUGHNESS_POWER"), "ToricToughnessPower.<StoredBlock>k__BackingField")),

        // ---- F12 Fetch ----
        // 抓取器：本回合（同轮次、同阵营、同玩家回合）打出完成过 → 那次的轮次 / 阵营 / 回合；否则哨兵（-1 / 0 / 空）。
        // Rust 保留上次的记录，判定 fetch_has_been_played_this_turn 只看是否等于当前（necrobinder.rs）。换算：Rust 记录按同一判定，不是本回合的换成哨兵。
        new("fetch-not-this-turn-sentinel", "口径",
            "CARD.FETCH：Rust 记录的 (_finishedRound, _finishedSide, _finishedTurnNumbers) 不等于 Rust 自己的 (roundNumber, currentSide, player.turnNumber)、或 Rust 没有记录 → 换成抓取器的哨兵 (-1, 0, [])",
            static (r, _) => FetchSentinel(r, perturb: false),
            static s => FetchSentinel(s, perturb: true)),

        // ---- F04 ChainsOfBinding 与 semanticHistory.actorEvents 里的 BoundAfflicted ----
        // Rust 每次给牌加束缚记一条 BoundAfflicted 事件，按「本回合事件数」判断还能不能束缚（batch_a_m.rs）；
        // 抓取器不导出这种事件，改在能力私有字段 _cardsAfflictedThisTurn 里导出本回合计数（Rust 导入时据此补事件，snapshot.rs）。
        // 换算：Rust 的本回合 BoundAfflicted 事件数写进 ChainsOfBinding 的 _cardsAfflictedThisTurn，再删掉全部 BoundAfflicted 事件。
        new("chains-of-binding-events", "等价",
            "semanticHistory.actorEvents 里 kind=BoundAfflicted 的事件（Rust 侧）：本回合（turn 等于 Rust 的当前回合键）的条数写进玩家 CHAINS_OF_BINDING_POWER 的 _cardsAfflictedThisTurn，然后删掉全部 BoundAfflicted 事件",
            static (r, _) => FoldBoundEvents(r),
            null),

        // ---- 已逃走的怪物 ----
        // 原版逃走（CreatureCmd.Escape → CombatManager.RemoveCreature → MonsterModel.ResetStateMachine）后怪物没有招式状态机，
        // 补充抓取把它写成 monster: null（CaptureSupplement.cs）；Rust 逃走只把生物移进 escapedHandles、置 isDetached，
        // monster 段原样留着。换算：Rust 侧 escapedHandles 里、isDetached 为真的生物，monster 置 null（与 canonical 对已死亡脱离生物的处理同理）。
        new("escaped-monster-no-state", "等价",
            "Rust 侧：handle 在 escapedHandles 里且 isDetached=true 的生物，monster 置 null",
            static (r, _) => NullEscapedMonsters(r),
            static s => NullEscapedMonsters(s)),

        // ---- 指向已离开战斗的牌的引用 ----
        // Rust 导出时过滤掉已移出战斗的牌（snapshot.rs export_live_state 跳过 removed_from_state），指向它的柄在比较里成了
        // 悬空引用「?card#柄」；抓取器把被引用到的牌都列出，同一引用写成「off:牌ID+升级」（不在任何牌堆）。两边说的是同一件事
        // ——引用的牌已不在战斗牌堆里——只是 Rust 那边已经查不到牌 ID。换算：Rust 的悬空牌柄与真游戏指向牌堆外的牌柄
        // 都换成同一个哨兵（-77）。只在各自满足条件时换：Rust 悬空 vs 真游戏在牌堆里、或反过来，照常报出。
        // 覆盖：damageHistory[].cardSourceHandle、牌的 cloneOfHandle / deckCardHandle、各处 privateFields / setupFields 里 kind=CardHandle 的值
        // 以及 CardIntMap / CardPairArray 里的牌柄。
        new("off-pile-card-refs", "等价",
            "牌柄引用：Rust 侧柄不在 Rust 导出的 cards 里（悬空）或不在玩家任何牌堆里 → -77；真游戏侧柄指向的牌不在玩家任何牌堆里（off-pile）→ -77（只比「已离开牌堆」，不比牌 ID）",
            static (r, l) => OffPileRefs(r, rust: true) + OffPileRefs(l, rust: false),
            null),

        // ---- damageHistory 多重集先消去相同条目 ----
        // canonical 把 damageHistory 当多重集（排序后逐项比）。只要有一条不同，排序后的配对整体错位，差异报告满屏都是错位噪声。
        // 这里在比较前用同样的引用口径（生物按 combatId、牌按牌堆位置 + ID、离开牌堆的牌按 -77）把两边完全相同的条目成对消去，
        // 剩下的才交给 diff-state。消去成对相等的元素不改变多重集是否相等，只让剩下的差异落在真正不同的条目上。
        new("damage-history-cancel-equal", "等价",
            "damageHistory：两边按内容（引用换成 combatId / 牌堆位置 + 牌 ID）完全相同的条目成对删去，只留不同的",
            static (r, l) => CancelEqualEntries(r, l, "damageHistory"),
            null),

        // ---- X 费牌的本地费用修正 ----
        // 原版 CardEnergyCost 对 X 费牌的 GetWithModifiers / GetAmountToSpend / GetResolved 都在套本地修正之前返回，
        // 升级压值 UpgradeBy 也直接返回；唯一另一个读者 HasLocalModifiers 只给费用文字上色（CardCostHelper，且 X 费先返回）。
        // 所以原版照样往 X 费牌上记修正（如 SetThisCombat 0），但没有任何结算读它；Rust 不往 X 费牌上记。
        new("x-cost-local-modifiers", "忽略",
            "costsXEnergy=true 的牌：两边都删 localEnergyModifiers（原版所有取值入口对 X 费牌都不读本地修正）",
            static (r, l) => DropXCostModifiers(r) + DropXCostModifiers(l),
            null),

        // ---- 牌的 floorAddedToDeck ----
        // 原版：开局牌组的牌为 1，战斗中复制出的牌照抄原牌（MutableClone），战斗里没有任何结算读它（只给跑局历史界面）。
        // Rust：战斗中新建的牌一律不写（OptI16::NONE），规则内核不读它，只有搜索打包器把它当牌身份的一部分（packer.rs root_card_floors）。
        new("card-floor-added-null", "忽略",
            "牌的 floorAddedToDeck：Rust 为 null 且真游戏不为 null 时两边都删（战斗中新建的牌，原版照抄、Rust 不写；结算不读）",
            static (r, l) => DropFloorWhenRustNull(r, l),
            null),

        // ---- spawnedEnemyHandles 的次序 ----
        // 原版 Encounter.SpawnedEnemies 只被读来计数（逃跑比例、图鉴），内核只往里追加、从不读。按 combatId 排序后再比（集合语义）。
        new("spawned-enemies-as-set", "等价",
            "spawnedEnemyHandles：两边都按所指生物的 combatId 排序",
            static (r, l) => SortSpawned(r) + SortSpawned(l),
            null),

        // ---- F05 / F11 / F15 Rust 只写不读、抓取器不导出的怪物私有字段 ----
        new("monster-write-only-fields", "忽略",
            "怪物私有字段 CeremonialBeast._isInSecondPhase、CeremonialBeast._isStunnedByPlowRemoval、ThievingHopper._isHovering、Tunneler._isStunned：只在真游戏一侧没有这一项时删 Rust 那一项（抓取器从不导出它们；Rust 只写不读）",
            static (r, l) => DropRustOnlyMonsterFields(r, l),
            static s => FlipMonsterFields(s)),
    ];

    private static readonly (string Monster, string Key)[] WriteOnlyMonsterFields =
    [
        ("MONSTER.CEREMONIAL_BEAST", "CeremonialBeast._isInSecondPhase"),
        ("MONSTER.CEREMONIAL_BEAST", "CeremonialBeast._isStunnedByPlowRemoval"),
        ("MONSTER.THIEVING_HOPPER", "ThievingHopper._isHovering"),
        ("MONSTER.TUNNELER", "Tunneler._isStunned"),
    ];

    private static int DropRustOnlyMonsterFields(JsonObject r, JsonObject l)
    {
        int n = 0;
        foreach ((string mid, string key) in WriteOnlyMonsterFields)
        {
            bool liveHas = Monsters(l, mid).Any(m => (m["privateFields"] as JsonObject)?[key] != null);
            if (liveHas) continue;
            foreach (JsonObject m in Monsters(r, mid))
                if (m["privateFields"] is JsonObject pf && pf.Remove(key)) n++;
        }
        return n;
    }

    /// <summary>Rust 状态的当前回合键（与 actorEvents 的 turn 同形：roundNumber、side、playerTurnNumbers）。</summary>
    private static bool IsCurrentTurn(JsonObject st, JsonNode? turn)
    {
        if (turn is not JsonObject t) return false;
        int round = st["roundNumber"]?.GetValue<int>() ?? -1;
        string side = st["currentSide"]?.GetValue<string>() ?? "?";
        int pturn = st["player"]?["turnNumber"]?.GetValue<int>() ?? -1;
        int[] tn = (t["playerTurnNumbers"] as JsonArray)?.Select(static x => x?.GetValue<int>() ?? -1).ToArray() ?? [];
        return t["roundNumber"]?.GetValue<int>() == round && t["side"]?.GetValue<string>() == side && tn.Length == 1 && tn[0] == pturn;
    }

    private static int FoldBoundEvents(JsonObject r)
    {
        if (r["semanticHistory"]?["actorEvents"] is not JsonArray events) return 0;
        int thisTurn = 0, total = 0;
        for (int i = events.Count - 1; i >= 0; i--)
        {
            if (events[i]?["kind"]?.GetValue<string>() != "BoundAfflicted") continue;
            if (IsCurrentTurn(r, events[i]!["turn"])) thisTurn++;
            events.RemoveAt(i);
            total++;
        }
        if (total == 0) return 0;
        JsonObject? player = Objs(r["creatures"]).FirstOrDefault(static c => c["isPlayer"]?.GetValue<bool>() == true);
        foreach (JsonObject p in Objs(player?["powers"]).Where(static p => p["powerId"]?.GetValue<string>() == "POWER.CHAINS_OF_BINDING_POWER"))
            Pf(p)["ChainsOfBindingPower._cardsAfflictedThisTurn"] = IntFv(thisTurn);
        return total;
    }

    private static int NullEscapedMonsters(JsonObject st)
    {
        HashSet<int> esc = ((st["escapedHandles"] as JsonArray) ?? []).Where(static h => h != null).Select(static h => h!.GetValue<int>()).ToHashSet();
        int n = 0;
        foreach (JsonObject c in Objs(st["creatures"]))
            if (c["handle"] is JsonNode h && esc.Contains(h.GetValue<int>()) && c["isDetached"]?.GetValue<bool>() == true && c["monster"] is JsonObject)
            {
                c["monster"] = null;
                n++;
            }
        return n;
    }

    private const int OffPileSentinel = -77;

    private static int OffPileRefs(JsonObject st, bool rust)
    {
        HashSet<int> exported = Objs(st["cards"]).Select(static c => c["handle"]?.GetValue<int>() ?? int.MinValue).ToHashSet();
        HashSet<int> inPile = [];
        if (st["player"] is JsonObject pl)
            foreach (string k in new[] { "handHandles", "drawHandles", "discardHandles", "exhaustHandles", "playHandles", "deckHandles" })
                foreach (JsonNode? h in (pl[k] as JsonArray) ?? [])
                    if (h != null) inPile.Add(h.GetValue<int>());
        // Rust：悬空（没导出）或导出了但不在任何牌堆；真游戏：在 cards 里但不在任何牌堆。两边都只表示「引用的牌已不在战斗牌堆里」。
        bool Hit(int h) => rust ? !inPile.Contains(h) : exported.Contains(h) && !inPile.Contains(h);
        int n = 0;
        void Fix(JsonObject o, string key)
        {
            if (o[key] is JsonValue v && v.TryGetValue(out int h) && h != OffPileSentinel && Hit(h)) { o[key] = OffPileSentinel; n++; }
        }
        void FixFields(JsonNode? fields)
        {
            if (fields is not JsonObject f) return;
            foreach ((string _, JsonNode? fv) in f.ToList())
            {
                if (fv is not JsonObject o) continue;
                if (o["kind"]?.GetValue<string>() == "CardHandle") Fix(o, "intValue");
                foreach (JsonObject e in Objs(o["cardIntMapValue"])) Fix(e, "cardHandle");
                foreach (JsonObject e in Objs(o["cardPairArrayValue"])) { Fix(e, "originalCardHandle"); Fix(e, "cloneCardHandle"); }
            }
        }
        foreach (JsonObject e in Objs(st["damageHistory"])) Fix(e, "cardSourceHandle");
        foreach (JsonObject c in Objs(st["cards"]))
        {
            Fix(c, "cloneOfHandle");
            Fix(c, "deckCardHandle");
            FixFields(c["privateFields"]);
            FixFields((c["enchantment"] as JsonObject)?["privateFields"]);
        }
        foreach (JsonObject r in Objs(st["relics"])) FixFields(r["privateFields"]);
        foreach (JsonObject cr in Objs(st["creatures"]))
        {
            foreach (JsonObject p in Objs(cr["powers"])) FixFields(p["privateFields"]);
            if (cr["monster"] is JsonObject m) { FixFields(m["privateFields"]); FixFields(m["setupFields"]); }
        }
        return n;
    }

    private static readonly string[] PileKeys = ["handHandles", "drawHandles", "discardHandles", "exhaustHandles", "playHandles", "deckHandles"];
    private static readonly HashSet<string> CreatureRefFields = ["receiverCreatureHandle", "dealerCreatureHandle", "originalTargetCreatureHandle"];

    private static string EntryKey(JsonObject st, JsonObject e)
    {
        Dictionary<int, string> cardRef = [];
        foreach (string k in PileKeys)
        {
            JsonArray? a = st["player"]?[k] as JsonArray;
            for (int i = 0; a != null && i < a.Count; i++)
            {
                int h = a[i]!.GetValue<int>();
                cardRef.TryAdd(h, $"{k}[{i}]");
            }
        }
        Dictionary<int, string> ids = Objs(st["cards"]).ToDictionary(static c => c["handle"]!.GetValue<int>(), static c => $"{c["cardId"]}+{c["upgradeLevel"]}");
        Dictionary<int, string> cre = Objs(st["creatures"]).ToDictionary(static c => c["handle"]!.GetValue<int>(),
            static c => c["isPlayer"]?.GetValue<bool>() == true ? "player" : $"c{c["combatId"]}");
        JsonObject k2 = new();
        foreach ((string key, JsonNode? v) in e.OrderBy(static kv => kv.Key, StringComparer.Ordinal))
        {
            if (v is JsonValue jv && jv.TryGetValue(out int h))
            {
                if (CreatureRefFields.Contains(key)) { k2[key] = cre.GetValueOrDefault(h, $"?{h}"); continue; }
                if (key == "cardSourceHandle") { k2[key] = h == OffPileSentinel ? "off" : $"{cardRef.GetValueOrDefault(h, "off")}:{ids.GetValueOrDefault(h, "?")}"; continue; }
            }
            k2[key] = v?.DeepClone();
        }
        return k2.ToJsonString();
    }

    private static int CancelEqualEntries(JsonObject r, JsonObject l, string key)
    {
        if (r[key] is not JsonArray ra || l[key] is not JsonArray la) return 0;
        List<(string K, JsonNode? N)> rk = ra.Select(n => (n is JsonObject o ? EntryKey(r, o) : n?.ToJsonString() ?? "null", n)).ToList();
        List<(string K, JsonNode? N)> lk = la.Select(n => (n is JsonObject o ? EntryKey(l, o) : n?.ToJsonString() ?? "null", n)).ToList();
        Dictionary<string, int> lcount = lk.GroupBy(static x => x.K).ToDictionary(static g => g.Key, static g => g.Count());
        Dictionary<string, int> cancel = [];
        foreach ((string k, _) in rk)
            if (lcount.TryGetValue(k, out int c) && c > cancel.GetValueOrDefault(k)) cancel[k] = cancel.GetValueOrDefault(k) + 1;
        int n = cancel.Values.Sum();
        if (n == 0) return 0;
        JsonArray Keep(List<(string K, JsonNode? N)> src)
        {
            Dictionary<string, int> left = new(cancel);
            JsonArray outA = [];
            foreach ((string k, JsonNode? node) in src)
            {
                if (left.TryGetValue(k, out int c) && c > 0) { left[k] = c - 1; continue; }
                outA.Add(node?.DeepClone());
            }
            return outA;
        }
        r[key] = Keep(rk);
        l[key] = Keep(lk);
        return n;
    }

    private static int DropXCostModifiers(JsonObject st)
    {
        int n = 0;
        foreach (JsonObject c in Objs(st["cards"]))
            if (c["costsXEnergy"]?.GetValue<bool>() == true && c["localEnergyModifiers"] is JsonArray a && a.Count > 0)
            {
                c["localEnergyModifiers"] = new JsonArray();
                n++;
            }
        return n;
    }

    private static int DropFloorWhenRustNull(JsonObject r, JsonObject l)
    {
        // 按牌堆位置配对（与 canonical 的比较方式一致）：同一牌堆同一下标、同 cardId 的两张牌。
        int n = 0;
        Dictionary<int, JsonObject> rc = Objs(r["cards"]).ToDictionary(static c => c["handle"]!.GetValue<int>());
        Dictionary<int, JsonObject> lc = Objs(l["cards"]).ToDictionary(static c => c["handle"]!.GetValue<int>());
        foreach (string k in new[] { "handHandles", "drawHandles", "discardHandles", "exhaustHandles", "playHandles", "deckHandles" })
        {
            JsonArray? ra = r["player"]?[k] as JsonArray, la = l["player"]?[k] as JsonArray;
            if (ra == null || la == null) continue;
            for (int i = 0; i < Math.Min(ra.Count, la.Count); i++)
            {
                if (!rc.TryGetValue(ra[i]!.GetValue<int>(), out JsonObject? a) || !lc.TryGetValue(la[i]!.GetValue<int>(), out JsonObject? b)) continue;
                if (a["cardId"]?.GetValue<string>() != b["cardId"]?.GetValue<string>()) continue;
                if (a["floorAddedToDeck"] == null && b["floorAddedToDeck"] != null)
                {
                    a.Remove("floorAddedToDeck");
                    b.Remove("floorAddedToDeck");
                    n++;
                }
            }
        }
        return n;
    }

    private static int SortSpawned(JsonObject st)
    {
        if (st["spawnedEnemyHandles"] is not JsonArray arr || arr.Count < 2) return 0;
        Dictionary<int, long> cid = Objs(st["creatures"]).Where(static c => c["handle"] != null)
            .ToDictionary(static c => c["handle"]!.GetValue<int>(), static c => c["combatId"]?.GetValue<long>() ?? long.MaxValue);
        int[] hs = arr.Select(static x => x!.GetValue<int>()).ToArray();
        int[] sorted = hs.OrderBy(h => cid.GetValueOrDefault(h, long.MaxValue)).ThenBy(static h => h).ToArray();
        if (hs.SequenceEqual(sorted)) return 0;
        st["spawnedEnemyHandles"] = new JsonArray(sorted.Select(static h => (JsonNode?)JsonValue.Create(h)).ToArray());
        return 1;
    }

    private static int FlipMonsterFields(JsonObject s)
    {
        int n = 0;
        foreach ((string mid, string key) in WriteOnlyMonsterFields)
            foreach (JsonObject m in Monsters(s, mid))
            {
                JsonObject pf = Pf(m);
                pf[key] = BoolFv(!(GetBool(pf, key) ?? false));
                n++;
            }
        return n;
    }

    private static int FillCardDefaults(JsonObject st)
    {
        int n = 0;
        n += FillDefault(Cards(st, "CARD.RAMPAGE"), "Rampage._damage", () => DecFv(10));
        foreach (JsonObject c in Cards(st, "CARD.KINGLY_PUNCH"))
        {
            int upg = c["upgradeLevel"]?.GetValue<int>() ?? 0;
            n += FillDefault([c], "KinglyPunch._damage", () => DecFv(upg > 0 ? 10 : 8));
        }
        foreach (JsonObject c in Cards(st, "CARD.THRASH"))
        {
            int upg = c["upgradeLevel"]?.GetValue<int>() ?? 0;
            n += FillDefault([c], "Thrash._damage", () => DecFv(4 + 2 * upg));
        }
        foreach (JsonObject c in Cards(st, "CARD.CLAW"))
        {
            int upg = c["upgradeLevel"]?.GetValue<int>() ?? 0;
            n += FillDefault([c], "Claw._damage", () => DecFv(3 + upg));
            n += FillDefault([c], "Claw._increase", () => DecFv(2 + upg));
        }
        return n;
    }

    private static int DropCardField(JsonObject st, string cardId, string key)
    {
        int n = 0;
        foreach (JsonObject c in Cards(st, cardId))
            if (c["privateFields"] is JsonObject pf && pf.Remove(key)) n++;
        return n;
    }

    private static int FillOrbDefaults(JsonObject st)
    {
        int n = 0;
        foreach (JsonObject orb in Objs(st["player"]?["orbs"]))
        {
            string? id = orb["orbId"]?.GetValue<string>();
            if (id == "ORB.DARK_ORB" && orb["rawEvokeValue"] == null) { orb["rawEvokeValue"] = 6; n++; }
            if (id == "ORB.GLASS_ORB" && orb["rawPassiveValue"] == null) { orb["rawPassiveValue"] = 4; n++; }
        }
        return n;
    }

    private static int MoveField(IEnumerable<JsonObject> monsters, string key, string from, string to, bool onlyIfMissing = true)
    {
        int n = 0;
        foreach (JsonObject m in monsters)
        {
            if (m[from] is not JsonObject src || src[key] is not JsonNode v) continue;
            JsonObject dst = Pf(m, to);
            if (onlyIfMissing && dst[key] != null) continue;
            dst[key] = v.DeepClone();
            src.Remove(key);
            n++;
        }
        return n;
    }

    private static int DropSetupCopy(IEnumerable<JsonObject> monsters, string key)
    {
        int n = 0;
        foreach (JsonObject m in monsters)
        {
            if (m["setupFields"] is not JsonObject setup || setup[key] is not JsonObject sv) continue;
            if (m["privateFields"] is not JsonObject pf || pf[key] is not JsonObject pv) continue;
            int? a = sv["intValue"]?.GetValue<int>(), b = pv["intValue"]?.GetValue<int>();
            if (a == b) { setup.Remove(key); n++; }
        }
        return n;
    }

    private static int DecToInt(IEnumerable<JsonObject> owners, string key)
    {
        int n = 0;
        foreach (JsonObject o in owners)
        {
            JsonObject pf = Pf(o);
            if (GetDec(pf, key) is decimal d && d == decimal.Truncate(d) && pf[key]!["kind"]?.GetValue<string>() == "Decimal")
            {
                pf[key] = IntFv((int)d);
                n++;
            }
        }
        return n;
    }

    private static int FetchSentinel(JsonObject st, bool perturb)
    {
        int n = 0;
        int round = st["roundNumber"]?.GetValue<int>() ?? -999;
        int side = st["currentSide"]?.GetValue<string>() switch { "Player" => 1, "Enemy" => 2, _ => -999 };
        int turn = st["player"]?["turnNumber"]?.GetValue<int>() ?? -999;
        foreach (JsonObject c in Cards(st, "CARD.FETCH"))
        {
            JsonObject pf = Pf(c);
            int? r = GetInt(pf, "Fetch._finishedRound");
            int? s = GetInt(pf, "Fetch._finishedSide");
            int[]? t = (pf["Fetch._finishedTurnNumbers"]?["intArrayValue"] as JsonArray)?.Select(static x => x!.GetValue<int>()).ToArray();
            if (r == null && s == null && t == null)
            {
                // Rust 没有记录（从没打出过）＝不是本回合，抓取器同样写哨兵。
                if (!perturb)
                {
                    pf["Fetch._finishedRound"] = IntFv(-1);
                    pf["Fetch._finishedSide"] = IntFv(0);
                    pf["Fetch._finishedTurnNumbers"] = new JsonObject { ["kind"] = "IntArray", ["intArrayValue"] = new JsonArray() };
                    n++;
                }
                continue;
            }
            bool thisTurn = r == round && s == side && t is { Length: 1 } && t[0] == turn;
            if (thisTurn) continue;
            bool isSentinel = r == -1 && (s ?? 0) == 0 && (t == null || t.Length == 0);
            if (perturb)
            {
                // 扰动：把哨兵 / 过期记录换成另一份过期记录（上一轮），判定结果不变。
                pf["Fetch._finishedRound"] = IntFv(isSentinel ? Math.Max(0, round - 1) : -1);
                pf["Fetch._finishedSide"] = IntFv(isSentinel ? 1 : 0);
                pf["Fetch._finishedTurnNumbers"] = new JsonObject { ["kind"] = "IntArray", ["intArrayValue"] = isSentinel ? new JsonArray(Math.Max(0, turn - 1)) : new JsonArray() };
                n++;
                continue;
            }
            if (isSentinel) continue;
            pf["Fetch._finishedRound"] = IntFv(-1);
            pf["Fetch._finishedSide"] = IntFv(0);
            pf["Fetch._finishedTurnNumbers"] = new JsonObject { ["kind"] = "IntArray", ["intArrayValue"] = new JsonArray() };
            n++;
        }
        return n;
    }

    // ---------------- 入口 ----------------

    /// <summary>对一对状态（R_{k+1} 的 state、S_{k+1}）应用全部规则，返回 规则 → 改写处数（只列非 0 的）。</summary>
    public static Dictionary<string, int> Apply(JsonObject rState, JsonObject lState)
    {
        Dictionary<string, int> applied = new(StringComparer.Ordinal);
        foreach (Rule rule in Rules)
        {
            int n = rule.Apply(rState, lState);
            if (n > 0) applied[rule.Id] = n;
        }
        return applied;
    }

    /// <summary>只对 Rust 输出做归一化（扰动探针比较两份 Rust 输出时用；真游戏一侧传同一份）。</summary>
    public static void ApplyRustOnly(JsonObject rState, JsonObject reference)
    {
        // 有的规则两边都改（成对消去、两边删字段）：每次用参照的新副本，两臂面对同一份参照。
        JsonObject refCopy = (JsonObject)reference.DeepClone();
        foreach (Rule rule in Rules)
            rule.Apply(rState, refCopy);
    }
}
