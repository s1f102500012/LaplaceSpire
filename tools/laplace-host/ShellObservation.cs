using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Rngs;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 观测：真游戏状态的无损结构化 JSON。无损的部分直接用官方存档序列化（save：SerializableRun，读档能完整重建这一局，
/// 含牌组的升级 / 附魔 / 私有数值、遗物计数、药水栏、各幕房间队列、遗物袋、全部随机数流的种子与计数、概率状态、地图）；
/// 另外给一份便于读的摘要（player / map / omniscient）与当前界面的内容（screen）。不做任何特征编码。
/// </summary>
internal static class ShellObservation
{
    public static JsonObject Build(ShellDriver d, bool includeSave)
    {
        JsonObject o = new() { ["formatVersion"] = 1, ["runId"] = d.RunId, ["step"] = d.StepNo };
        string screen = d.Screen();
        o["screenKind"] = screen;
        if (!d.InProgress) return o;
        RunState st = ShellDriver.S;
        Player me = st.Players[0];
        JsonObject save = JsonSerializer.SerializeToNode(RunManager.Instance.ToSave(null), JsonSerializationUtility.GetTypeInfo<SerializableRun>())!.AsObject();
        o["run"] = new JsonObject
        {
            ["character"] = d.Character, ["seed"] = d.Seed, ["ascension"] = st.AscensionLevel, ["gameMode"] = st.GameMode.ToString(),
            ["act"] = st.CurrentActIndex + 1, ["actId"] = st.Act.Id.Entry, ["acts"] = new JsonArray(st.Acts.Select(a => (JsonNode)a.Id.Entry).ToArray()),
            ["floor"] = st.TotalFloor, ["actFloor"] = st.ActFloor, ["dominion"] = st.Dominion?.Id.Entry, ["room"] = st.CurrentRoom?.GetType().Name, ["roomType"] = st.CurrentRoom?.RoomType.ToString(),
        };
        o["player"] = PlayerJson(me);
        // 通关后活的生命恒为 0（WinRun 剧情杀死玩家）：观测里的生命改成被杀之前那一刻的值，原值记 hpAfterWinRun
        if (d.EndInfo?["hpSource"]?.GetValue<string>() == "before_win_run_kill" && o["player"] is JsonObject pj)
        {
            pj["hpAfterWinRun"] = pj["hp"]?.DeepClone();
            pj["hp"] = d.EndInfo["hp"]!.DeepClone();
            pj["maxHp"] = d.EndInfo["maxHp"]!.DeepClone();
        }
        o["map"] = MapJson(st);
        o["rng"] = RngJson(st, me);
        o["omniscient"] = Omniscient(st);
        o["screen"] = ScreenJson(d, screen);
        if (d.EndInfo != null) o["end"] = d.EndInfo.DeepClone();
        if (includeSave) o["save"] = save;
        return o;
    }

    public static JsonObject CardJson(CardModel c) => new()
    {
        ["id"] = c.Id.Entry, ["upgrades"] = c.CurrentUpgradeLevel, ["type"] = c.Type.ToString(), ["rarity"] = c.Rarity.ToString(),
        ["enchantment"] = c.Enchantment == null ? null : new JsonObject { ["id"] = c.Enchantment.Id.Entry, ["amount"] = c.Enchantment.Amount },
        ["affliction"] = c.Affliction?.Id.Entry,
        ["growth"] = CardGrowth(c),
    };

    /// <summary>牌的永久成长值：官方存档里这张牌名为 Increased* 的整数存档字段之和（v0.114.0 有：GeneticAlgorithm.IncreasedBlock、
    /// TheScythe.IncreasedDamage、ShowOff.IncreasedAim，按牌实例跨战累积）；没有这类字段为 null。</summary>
    public static int? CardGrowth(CardModel c)
    {
        List<SavedProperties.SavedProperty<int>>? ints = SafeProps(() => SavedProperties.From(c))?.ints;
        if (ints == null) return null;
        int? g = null;
        foreach (var p in ints)
            if (p.name.StartsWith("Increased", StringComparison.Ordinal)) g = (g ?? 0) + p.value;
        return g;
    }

    /// <summary>遗物条目：ID、层数、跨战计数。counters = 官方存档里这件遗物的全部整数存档字段（名字 → 值，如 PenNib.AttacksPlayed），
    /// 没有为 null；counter = 只有一个整数存档字段时它的值，否则 null。观测 player.relics 与战斗日志 start.relics 共用这一种写法。</summary>
    public static JsonObject RelicJson(RelicModel r)
    {
        List<SavedProperties.SavedProperty<int>>? ints = SafeProps(() => SavedProperties.From(r))?.ints;
        JsonObject? counters = null;
        if (ints is { Count: > 0 })
        {
            counters = new JsonObject();
            foreach (var p in ints) counters[p.name] = p.value;
        }
        return new JsonObject
        {
            ["id"] = r.Id.Entry, ["stack"] = r.StackCount,
            ["counter"] = ints is { Count: 1 } ? ints[0].value : null,
            ["counters"] = counters,
        };
    }

    static SavedProperties? SafeProps(Func<SavedProperties?> f)
    {
        try { return f(); } catch { return null; }
    }

    static JsonObject PlayerJson(Player me)
    {
        JsonObject saved = JsonSerializer.SerializeToNode(me.ToSerializable(), JsonSerializationUtility.GetTypeInfo<MegaCrit.Sts2.Core.Saves.Runs.SerializablePlayer>())!.AsObject();
        return new JsonObject
        {
            ["hp"] = me.Creature.CurrentHp, ["maxHp"] = me.Creature.MaxHp, ["gold"] = me.Gold,
            ["deck"] = new JsonArray(me.Deck.Cards.Select(c => (JsonNode)CardJson(c)).ToArray()),
            ["relics"] = new JsonArray(me.Relics.Select(r => (JsonNode)RelicJson(r)).ToArray()),
            ["potionSlots"] = new JsonArray(me.PotionSlots.Select(p => (JsonNode?)(p == null ? null : p.Id.Entry)).ToArray()),
            // 无损：官方存档里的整份玩家（牌的私有数值、遗物的计数字段、玩家级随机数流、概率状态、遗物袋……）
            ["saved"] = saved,
        };
    }

    static JsonObject MapJson(RunState st)
    {
        ActMap m = st.Map;
        JsonArray nodes = [];
        IEnumerable<MapPoint> pts = m.GetAllMapPoints().Append(m.StartingMapPoint).Append(m.BossMapPoint);
        if (m.SecondBossMapPoint != null) pts = pts.Append(m.SecondBossMapPoint);
        foreach (MapPoint p in pts.Distinct())
            nodes.Add(new JsonObject
            {
                ["col"] = p.coord.col, ["row"] = p.coord.row, ["type"] = p.PointType.ToString(),
                ["children"] = new JsonArray(p.Children.Select(c => (JsonNode)ShellDriver.PointLabel(c)).ToArray()),
            });
        return new JsonObject
        {
            ["nodes"] = nodes,
            ["visited"] = new JsonArray(st.VisitedMapCoords.Select(c => (JsonNode)$"{c.col},{c.row}").ToArray()),
            ["current"] = st.VisitedMapCoords.Count > 0 ? $"{st.VisitedMapCoords[^1].col},{st.VisitedMapCoords[^1].row}" : null,
            ["boss"] = ShellDriver.PointLabel(m.BossMapPoint),
            ["secondBoss"] = m.SecondBossMapPoint == null ? null : ShellDriver.PointLabel(m.SecondBossMapPoint),
        };
    }

    public static JsonObject RngJson(RunState st, Player me)
    {
        JsonObject run = new();
        foreach (RunRngType t in Enum.GetValues<RunRngType>()) run[t.ToString()] = st.Rng.GetRng(t).ToSerializable().counter;
        JsonObject pl = new();
        foreach (PlayerRngType t in Enum.GetValues<PlayerRngType>()) pl[t.ToString()] = me.PlayerRng.GetRng(t).ToSerializable().counter;
        return new JsonObject { ["run"] = run, ["player"] = pl };
    }

    /// <summary>内存里直接读得到的全知信息：三幕的房间 / 遭遇 / 事件 / 首领队列（含已访问计数）、遗物袋前几件。</summary>
    static JsonObject Omniscient(RunState st)
    {
        JsonArray acts = [];
        bool dread = st.GameMode == GameMode.Dread;
        JsonArray dominions = [];
        for (int i = 0; i < st.Acts.Count; i++)
        {
            ActModel a = st.Acts[i];
            RoomSet rs = a._rooms;
            // 恐惧模式下每幕的领域 = 该幕 (SecondBossEncounter ?? BossEncounter).GetDominion()（DreadRunModel.ApplyCurrentDominion），开局就确定；标准模式为空
            string? dom = dread ? Safe(() => (a.SecondBossEncounter ?? a.BossEncounter)?.GetDominion()?.Id.Entry) : null;
            if (dread) dominions.Add(dom);
            acts.Add(new JsonObject
            {
                ["dominion"] = dom,
                ["act"] = i + 1, ["id"] = a.Id.Entry,
                ["normal"] = new JsonArray(rs.normalEncounters.Select(e => (JsonNode)e.Id.Entry).ToArray()), ["normalVisited"] = rs.normalEncountersVisited,
                ["elite"] = new JsonArray(rs.eliteEncounters.Select(e => (JsonNode)e.Id.Entry).ToArray()), ["eliteVisited"] = rs.eliteEncountersVisited,
                ["events"] = new JsonArray(rs.events.Select(e => (JsonNode)e.Id.Entry).ToArray()), ["eventsVisited"] = rs.eventsVisited,
                ["boss"] = Safe(() => rs.Boss.Id.Entry), ["secondBoss"] = Safe(() => rs.SecondBoss?.Id.Entry), ["bossVisited"] = rs.bossEncountersVisited,
                ["ancient"] = Safe(() => rs.HasAncient ? rs.Ancient.Id.Entry : null),
                // 本幕及以后各幕：先古之民按当前牌组 / 遗物将会给出的初始选项（见 ShellAncient）；已过去的幕不给
                ["ancientOptions"] = i >= st.CurrentActIndex ? ShellAncient.Options(st, rs) : null,
            });
        }
        return new JsonObject
        {
            ["acts"] = acts,
            ["dominions"] = dominions,
            ["relicBags"] = new JsonObject
            {
                ["player"] = BagJson(st.Players[0].RelicGrabBag), ["shared"] = BagJson(st.SharedRelicGrabBag),
            },
        };
    }

    static string? Safe(Func<string?> f) { try { return f(); } catch { return null; } }

    static JsonNode? BagJson(MegaCrit.Sts2.Core.Runs.RelicGrabBag bag)
    {
        try
        {
            JsonNode? n = JsonSerializer.SerializeToNode(bag.ToSerializable(), JsonSerializationUtility.GetTypeInfo<MegaCrit.Sts2.Core.Saves.Runs.SerializableRelicGrabBag>());
            return n;
        }
        catch (Exception ex) { return $"error: {ex.Message}"; }
    }

    public static JsonArray Shop(MerchantInventory inv)
    {
        JsonArray a = [];
        int i = 0;
        foreach (MerchantEntry e in inv.AllEntries)
        {
            JsonObject o = new() { ["entry"] = i++, ["cost"] = e.Cost, ["stocked"] = e.IsStocked, ["affordable"] = e.EnoughGold };
            switch (e)
            {
                case MerchantCardEntry c: o["kind"] = "card"; o["card"] = c.CreationResult?.Card == null ? null : CardJson(c.CreationResult.Card); break;
                case MerchantRelicEntry r: o["kind"] = "relic"; o["relic"] = r.Model?.Id.Entry; break;
                case MerchantPotionEntry p: o["kind"] = "potion"; o["potion"] = p.Model?.Id.Entry; break;
                case MerchantCardRemovalEntry: o["kind"] = "card_removal"; break;
                default: o["kind"] = e.GetType().Name; break;
            }
            a.Add(o);
        }
        return a;
    }

    public static JsonObject RewardJson(Reward r) => r switch
    {
        GoldReward g => new JsonObject { ["kind"] = "gold", ["amount"] = g.Amount },
        PotionReward p => new JsonObject { ["kind"] = "potion", ["potion"] = p.Potion?.Id.Entry },
        RelicReward rr => new JsonObject { ["kind"] = "relic", ["relic"] = rr.Relic?.Id.Entry },
        CardReward cr => new JsonObject { ["kind"] = "card", ["cards"] = new JsonArray(cr.Cards.Select(c => (JsonNode)CardJson(c)).ToArray()) },
        LinkedRewardSet l => new JsonObject { ["kind"] = "linked", ["rewards"] = new JsonArray(l.Rewards.Select(x => (JsonNode)RewardJson(x)).ToArray()) },
        _ => new JsonObject { ["kind"] = ShellDriver.RewardKind(r) },
    };

    public static JsonArray RewardsJson(RewardsSet set)
    {
        JsonArray a = [];
        foreach (Reward r in set.Rewards)
        {
            JsonObject o = RewardJson(r);
            o["taken"] = r.SuccessfullySelected;
            a.Add(o);
        }
        return a;
    }

    public static JsonObject ScreenJson(ShellDriver d, string screen)
    {
        JsonObject o = new() { ["kind"] = screen };
        try
        {
            switch (screen)
            {
                case "event":
                {
                    EventModel ev = RunManager.Instance.EventSynchronizer.GetLocalEvent()!;
                    o["event"] = ev.Id.Entry;
                    o["options"] = new JsonArray(ev.CurrentOptions.Select((x, i) => (JsonNode)new JsonObject { ["index"] = i, ["textKey"] = x.TextKey, ["locked"] = x.IsLocked, ["proceed"] = x.IsProceed }).ToArray());
                    break;
                }
                case "fake_merchant":
                    o["shop"] = Shop(((MegaCrit.Sts2.Core.Models.Events.FakeMerchant)RunManager.Instance.EventSynchronizer.GetLocalEvent()!).Inventory);
                    break;
                case "shop":
                    o["shop"] = Shop(RunManager.Instance.MerchantSynchronizer.GetLocalInventory());
                    break;
                case "rest_site":
                    o["options"] = new JsonArray(RunManager.Instance.RestSiteSynchronizer.GetLocalOptions().Select(x => (JsonNode)new JsonObject { ["id"] = x.OptionId, ["enabled"] = x.IsEnabled }).ToArray());
                    break;
                case "treasure":
                    o["relics"] = new JsonArray((RunManager.Instance.TreasureRoomRelicSynchronizer.CurrentRelics ?? []).Select(r => (JsonNode)r.Id.Entry).ToArray());
                    break;
                case "rewards":
                {
                    PendingRewards p = d.TopRewardsPublic!;
                    o["terminal"] = p.Terminal;
                    o["skipDisallowed"] = p.Set.DisallowSkipping;
                    o["rewards"] = RewardsJson(p.Set);
                    o["depth"] = d.RewardsDepth;
                    break;
                }
                case "card_reward":
                {
                    var p = ShellDecisions.CardReward!;
                    o["cards"] = new JsonArray(p.Cards.Select(c => (JsonNode)CardJson(c.Card)).ToArray());
                    o["alternatives"] = new JsonArray(p.Alternatives.Select(x => (JsonNode)x.OptionId).ToArray());
                    break;
                }
                case "card_select":
                {
                    var p = ShellDecisions.CardSelect!;
                    o["options"] = new JsonArray(p.Options.Select(c => (JsonNode)CardJson(c)).ToArray());
                    o["min"] = p.Min;
                    o["max"] = p.Max;
                    o["context"] = new JsonObject { ["kind"] = p.Ctx.Kind, ["cancelable"] = p.Ctx.Cancelable, ["canSkip"] = p.Ctx.CanSkip, ["prompt"] = p.Ctx.Prompt, ["source"] = p.Ctx.Source };
                    o["chosen"] = d.SelectChosenJson();
                    o["inCombat"] = MegaCrit.Sts2.Core.Combat.CombatManager.Instance.IsInProgress;
                    break;
                }
                case "choose_bundle":
                    o["bundles"] = new JsonArray(ShellDecisions.Bundle!.Bundles.Select(b => (JsonNode)new JsonArray(b.Select(c => (JsonNode)CardJson(c)).ToArray())).ToArray());
                    o["canSkip"] = ShellDecisions.Bundle.CanSkip;
                    break;
                case "crystal_sphere":
                {
                    var g = ShellDecisions.Crystal!;
                    o["divinationsLeft"] = g.DivinationCount;
                    o["tool"] = g.CrystalSphereTool.ToString();
                    JsonArray rows = [];
                    for (int y = 0; y < g.cells.GetLength(1); y++)
                    {
                        System.Text.StringBuilder sb = new();
                        for (int x = 0; x < g.cells.GetLength(0); x++) sb.Append(g.cells[x, y].IsHidden ? '#' : '.');
                        rows.Add(sb.ToString());
                    }
                    o["hiddenGrid"] = rows;
                    break;
                }
                case "combat":
                {
                    var room = ShellDriver.S.CurrentRoom as CombatRoom;
                    o["encounter"] = room?.Encounter.Id.Entry;
                    o["roomType"] = room?.RoomType.ToString();
                    o["playable"] = ShellDriver.CombatPlayable();
                    break;
                }
                case "map":
                    o["travelable"] = new JsonArray(ShellMap.Travelable(ShellDriver.S).OrderBy(p => p.coord.col).Select(p => (JsonNode)new JsonObject { ["col"] = p.coord.col, ["row"] = p.coord.row, ["type"] = p.PointType.ToString() }).ToArray());
                    break;
            }
        }
        catch (Exception ex) { o["error"] = $"{ex.GetType().Name}: {ex.Message}"; }
        return o;
    }
}
