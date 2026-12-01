using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using CombatSolver;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.MonsterMoves.MonsterMoveStateMachine;
using MegaCrit.Sts2.Core.Context;

namespace OfflineSearchHarness;

/// <summary>
/// 补充抓取：上游抓取器（upstream InCombatLiveStateCapturer，只读）对两类真实状态抛「不支持」，
/// 这里不改上游，在本宿主里「临时改写 → 照常抓取 → 立即还原 → 把抓到的那几处改写成内核的表示」。
/// 只在上游抓取抛出 <c>InCombatLiveCaptureUnsupportedException</c> 之后才用（能抓的步与原来逐字相同）。
///
/// 1. 已逃走的怪物（FatGremlin、ThievingHopper 的 FLEE）：原版 <c>CombatManager.RemoveCreature</c> 调
///    <c>MonsterModel.ResetStateMachine</c> 把状态机清成 null，但生物仍在 <c>EscapedCreatures</c> 里、仍活着，
///    上游判「缺状态机」抛 <c>live_monster_state_unmapped</c>。原版此时根本没有招式状态，这里抓成 <c>monster: null</c>
///    （与上游对「已死亡且已脱离」的怪物同一写法）。抓取时临时塞一个新生成的状态机让上游走得下去，抓完立即还原为 null，
///    那只生物的 monster 段整段丢弃（临时状态机的内容不进结果）。
/// 2. 一张牌上叠了多层「本回合」星费（<c>TemporaryCardCost.ThisTurn</c>，如 BulletTime 的 SetToFreeThisTurn 叠在
///    MummifiedHand 等给的同一层上）：上游只收一层，抛 <c>live_card_cost_unsupported</c>。原版 <c>CurrentStarCost</c> 取
///    最后一层，打出或回合末所有「本回合」层一起清掉；内核只有一个槽位 <c>temporaryStarCostOverrideThisTurn</c>，
///    后写覆盖。所以多层折成最后一层就是内核的表示。v0.114.0 里设星费的入口只有 SetStarCost*(0)（全是 0），
///    升级压值 <c>UpgradeStarCostBy</c> 只删高于新基础值的层，0 层永远不会被删，折叠无损。
///    抓取时临时把这张牌的星费层换成一层哨兵值（7000+序号），抓完立即还原，再按哨兵找回这张牌、写入折叠后的值。
///    折叠后按内核的取值规则（ordering::resolve_local_star_cost_card）算出的星费与原版 CurrentStarCost 不同、
///    或出现非 0 的「直到打出 / 本场」星费层（内核只有「免费」标志，没有非 0 的表示），都判为内核缺表示，补充失败。
/// </summary>
internal static class CaptureSupplement
{
    internal sealed class Result
    {
        public required JsonObject State;
        public List<string> Applied { get; } = [];
    }

    private const int Sentinel = 7000;

    private static readonly MethodInfo GenerateSm = typeof(MonsterModel).GetMethod(
        "GenerateMoveStateMachine", BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public)
        ?? throw new MissingMethodException("MonsterModel.GenerateMoveStateMachine");

    /// <summary>
    /// 尝试补充抓取。成功返回结果（State 已是 DTO 序列化后的 JSON，尚未并入宿主元数据）；
    /// 补不了返回 null，<paramref name="why"/> 写明原因（含内核缺表示的情形）。
    /// </summary>
    public static Result? TryCapture(CombatState combat, out string? why)
    {
        why = null;
        Player? player = LocalContext.GetMe(combat);
        if (player?.PlayerCombatState is not { } pcs)
        {
            why = "无玩家战斗状态";
            return null;
        }

        // ---- 1. 逃走的怪物 ----
        List<(MonsterModel M, uint? CombatId)> escaped = [];
        foreach (Creature c in combat.EscapedCreatures)
        {
            if (c.Monster is { } m && m._moveStateMachine is null)
                escaped.Add((m, c.CombatId));
        }

        // ---- 2. 叠层的本回合星费 ----
        List<(CardModel Card, List<TemporaryCardCost> Orig, int Sentinel, int? Override, bool FreeUntilPlayed, bool FreeThisCombat)> stars = [];
        HashSet<CardModel> seen = new(ReferenceEqualityComparer.Instance);
        IEnumerable<CardModel> allCards = player.Deck.Cards.Concat(pcs.AllPiles.SelectMany(static p => p.Cards));
        foreach (CardModel card in allCards)
        {
            if (!seen.Add(card) || card._temporaryStarCosts.Count == 0)
                continue;
            List<TemporaryCardCost> layers = card._temporaryStarCosts.Where(static l => l is not null).ToList();
            int turnLayers = layers.Count(static l => l.ClearsWhenTurnEnds && l.ClearsWhenCardIsPlayed);
            bool otherUnsupported = layers.Any(static l =>
                !(l.ClearsWhenTurnEnds && l.ClearsWhenCardIsPlayed)
                && !(!l.ClearsWhenTurnEnds && l.Cost == 0));
            if (turnLayers <= 1 && !otherUnsupported)
                continue; // 上游自己能抓
            string desc = $"{card.Id.Entry}[{string.Join(",", layers.Select(Describe))}]";
            if (otherUnsupported)
            {
                why = $"内核缺表示:非0的直到打出/本场星费层 {desc}";
                return null;
            }
            int? ov = layers.LastOrDefault(static l => l.ClearsWhenTurnEnds && l.ClearsWhenCardIsPlayed)?.Cost;
            bool fup = layers.Any(static l => !l.ClearsWhenTurnEnds && l.ClearsWhenCardIsPlayed && l.Cost == 0);
            bool ftc = layers.Any(static l => !l.ClearsWhenTurnEnds && !l.ClearsWhenCardIsPlayed && l.Cost == 0);
            // 内核取值：本回合覆盖值优先，否则任一免费标志为 0，否则基础星费；为 0 且基础星费为负时仍取基础星费。
            int rust = ov ?? (fup || ftc ? 0 : card.BaseStarCost);
            if (rust == 0 && card.BaseStarCost < 0)
                rust = card.BaseStarCost;
            if (rust != card.CurrentStarCost)
            {
                why = $"内核缺表示:折叠后星费 {rust} 与原版 {card.CurrentStarCost} 不同 {desc}";
                return null;
            }
            stars.Add((card, card._temporaryStarCosts, Sentinel + stars.Count, ov, fup, ftc));
        }

        if (escaped.Count == 0 && stars.Count == 0)
        {
            why = "没有可补的已知情形";
            return null;
        }

        // ---- 临时改写 → 抓取 → 还原 ----
        RustKernelLiveStateDto dto;
        try
        {
            foreach ((MonsterModel m, _) in escaped)
                m._moveStateMachine = (MonsterMoveStateMachine)GenerateSm.Invoke(m, null)!;
            foreach (var s in stars)
                s.Card._temporaryStarCosts = [TemporaryCardCost.ThisTurn(s.Sentinel)];
            (dto, _) = InCombatLiveStateCapturer.Capture(combat, new BattleDamageSnapshot(0, 0, 0, Array.Empty<string>()));
        }
        catch (InCombatLiveCaptureUnsupportedException ex)
        {
            why = $"补充后仍不支持:{ex.FailureCode}@{ex.FieldPath ?? "-"}";
            return null;
        }
        finally
        {
            foreach ((MonsterModel m, _) in escaped)
                m._moveStateMachine = null;
            foreach (var s in stars)
                s.Card._temporaryStarCosts = s.Orig;
        }

        JsonObject obj = JsonSerializer.SerializeToNode(dto, RustKernelAbi.JsonOptions)!.AsObject();
        Result r = new() { State = obj };

        // ---- 改写成内核表示 ----
        foreach ((MonsterModel m, uint? cid) in escaped)
        {
            JsonObject? cr = obj["creatures"]!.AsArray().OfType<JsonObject>()
                .FirstOrDefault(c => cid != null && c["combatId"]?.GetValue<uint>() == cid);
            if (cr == null)
            {
                why = $"补充后找不到逃走的怪物 {m.Id.Entry}";
                return null;
            }
            cr["monster"] = null;
            r.Applied.Add($"逃走怪物无状态机:{m.Id.Entry}");
        }
        foreach (var s in stars)
        {
            JsonObject? card = obj["cards"]!.AsArray().OfType<JsonObject>()
                .FirstOrDefault(c => c["temporaryStarCostOverrideThisTurn"]?.GetValue<int>() == s.Sentinel);
            if (card == null)
            {
                why = $"补充后找不到星费哨兵 {s.Card.Id.Entry}";
                return null;
            }
            card["temporaryStarCostOverrideThisTurn"] = s.Override;
            card["temporaryFreeUntilPlayed"] = s.FreeUntilPlayed;
            card["temporaryFreeThisCombat"] = s.FreeThisCombat;
            r.Applied.Add($"本回合星费叠层折叠:{s.Card.Id.Entry}x{s.Orig.Count(static l => l is not null && l.ClearsWhenTurnEnds && l.ClearsWhenCardIsPlayed)}");
        }
        return r;
    }

    /// <summary>
    /// 上游抓取器没有分支、原版是普通私有字段、Rust 会读的遗物状态（遗物覆盖对拍发现，docs/RELIC-COVERAGE-2026-12-01.md）。
    /// 字段名逐个对照原版类核实（都是 <c>private int</c>）；键名照抓取器的「类名.字段名」写法。
    /// 只在抓取结果里这一项缺失时补，不覆盖抓取器自己写的值。
    /// </summary>
    private static readonly (Type Relic, string Field)[] RelicIntFields =
    [
        (typeof(MegaCrit.Sts2.Core.Models.Relics.PumpkinCandle), "_kindleCount"),      // >0 时每回合 +1 最大能量，每场战斗结束 −1
        (typeof(MegaCrit.Sts2.Core.Models.Relics.BoneTea), "_combatsLeft"),
        (typeof(MegaCrit.Sts2.Core.Models.Relics.EmberTea), "_combatsLeft"),
        (typeof(MegaCrit.Sts2.Core.Models.Relics.TeaOfDiscourtesy), "_combatsLeft"),
        (typeof(MegaCrit.Sts2.Core.Models.Relics.Girya), "_timesLifted"),
    ];

    /// <summary>
    /// 给一次成功的抓取补上 <see cref="RelicIntFields"/> 里的遗物私有字段，返回补了几项。
    /// 抓取器按 <c>player.Relics</c> 的次序导出遗物，这里按同一次序逐个配对（并核对 relicId）。只读游戏状态（反射取字段值）。
    /// </summary>
    public static int AugmentRelicFields(CombatState combat, JsonObject state, Dictionary<string, int>? counter = null)
    {
        Player? player = LocalContext.GetMe(combat);
        if (player == null || state["relics"] is not JsonArray arr) return 0;
        int n = 0;
        for (int i = 0; i < player.Relics.Count && i < arr.Count; i++)
        {
            RelicModel relic = player.Relics[i];
            if (arr[i] is not JsonObject r || r["relicId"]?.GetValue<string>() != relic.Id.ToString()) continue;
            foreach ((Type t, string field) in RelicIntFields)
            {
                if (relic.GetType() != t) continue;
                FieldInfo? fi = t.GetField(field, BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public);
                if (fi?.GetValue(relic) is not int v) continue;
                if (r["privateFields"] is not JsonObject pf) { pf = new JsonObject(); r["privateFields"] = pf; }
                string key = $"{t.Name}.{field}";
                if (pf[key] != null) continue;
                pf[key] = new JsonObject { ["kind"] = "Int", ["intValue"] = v };
                n++;
                if (counter != null) counter[key] = counter.GetValueOrDefault(key) + 1;
            }
        }
        return n;
    }

    /// <summary>
    /// 去掉状态里的 <c>RELIC.DEPRECATED_RELIC</c>，返回去掉的个数。
    /// 原版 <c>SaveUtil</c> 把存档里认不出的遗物（社区原局里玩家带的内容模组遗物）换成 DeprecatedRelic；这个类只覆写了
    /// Rarity 与 IsStackable，没有任何钩子，战斗里也没有按遗物个数结算的效果（只有成就与事件计数），所以在本宿主恢复出的
    /// 原版战斗里它不起作用。内核没有这个 ID（导入报 unsupported Relic），去掉它与原版的战斗行为相同；遗物之间的相对次序不变。
    /// 注意：这等价于原版对这局的处理，不等价于玩家当时装着那个模组时的真实对局。
    /// </summary>
    public static int StripDeprecatedRelics(JsonObject state)
    {
        if (state["relics"] is not JsonArray relics) return 0;
        int n = 0;
        for (int i = relics.Count - 1; i >= 0; i--)
        {
            if (relics[i]?["relicId"]?.GetValue<string>() == "RELIC.DEPRECATED_RELIC")
            {
                relics.RemoveAt(i);
                n++;
            }
        }
        return n;
    }

    private static string Describe(TemporaryCardCost l)
        => (l.ClearsWhenTurnEnds, l.ClearsWhenCardIsPlayed) switch
        {
            (true, true) => $"本回合{l.Cost}",
            (false, true) => $"直到打出{l.Cost}",
            (false, false) => $"本场{l.Cost}",
            _ => $"?{l.Cost}",
        };
}
