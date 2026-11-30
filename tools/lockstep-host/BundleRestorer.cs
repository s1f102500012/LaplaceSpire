using System.Diagnostics;
using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using CombatSolver;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Rngs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 把社区对局包恢复成原局第 1 回合可操作的真游戏战斗，并补上牌序与洗牌随机数流。
///
/// 恢复本身直接调用上游宿主 <c>PlayerBeatReplayRunner</c> 的私有方法 <c>LoadBundle</c> 与
/// <c>RestoreBundleToTurn1Playable</c>（反射；源文件已链接进本程序集，不改上游）：origin.save 反序列化 →
/// FromSerializable → SetUpSavedSingleplayer → EnterRoomDebug，由真游戏自己开战抽牌。存档层是 GameBootstrap 装的
/// MemorySaveStore，<c>ShouldSave=false</c>，不碰磁盘存档。
///
/// 补的部分（本文件）：在 <c>CombatManager.CombatBegan</c> 上先于上游的回调挂一个回调。这个事件在
/// <c>PopulateCombatState</c>（开战洗牌）与 BeforeCombatStart 钩子之后、第 1 回合 StartTurn（固有牌置顶、抽牌、回合开始钩子）
/// 之前触发，正是包里 combat_start 检查点抓状态的时点。回调里：
///   1. 按 combat_start 的 replay-state 里有序的抽牌堆，把真游戏抽牌堆里同一批牌重排成原局顺序（按牌 ID + 升级 + 附魔 + 苦痛 + 入组层数匹配）；
///   2. 用 combat_start 的 run-state 里的 <c>rng.rngs.shuffle</c> 覆盖洗牌随机数流。
/// 之后照常由真游戏抽牌，回合开始效果（如抽到后升级）也由真游戏自己做。
/// 如果到第 1 回合可操作时手牌/抽牌堆仍与第 1 回合检查点不一致（第二级），再按第 1 回合的有序牌堆直接重排，
/// 并用第 1 回合 run-state 的洗牌流覆盖；两级各记一笔，供报告区分。
/// </summary>
internal static class BundleRestorer
{
    private const BindingFlags Any = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance;

    private static readonly MethodInfo LoadBundleMi = typeof(PlayerBeatReplayRunner).GetMethod("LoadBundle", Any)
        ?? throw new MissingMethodException("PlayerBeatReplayRunner.LoadBundle");
    private static readonly MethodInfo RestoreMi = typeof(PlayerBeatReplayRunner).GetMethod("RestoreBundleToTurn1Playable", Any)
        ?? throw new MissingMethodException("PlayerBeatReplayRunner.RestoreBundleToTurn1Playable");
    private static readonly MethodInfo CaptureReplayStateMi = typeof(CombatBugReportExporter).GetMethod("CaptureReplayState", Any)
        ?? throw new MissingMethodException("CombatBugReportExporter.CaptureReplayState");
    private static readonly MethodInfo SerializeSnapshotMi = typeof(CombatBugReportExporter).GetMethod("SerializeSnapshotToUtf8Bytes", Any)
        ?? throw new MissingMethodException("CombatBugReportExporter.SerializeSnapshotToUtf8Bytes");

    internal sealed class Restored : IDisposable
    {
        public required CombatState Combat { get; init; }
        public required IDisposable Bundle { get; init; }
        public required JsonObject Report { get; init; }
        public string? ReadyReplayStatePath { get; init; }
        public string? ReadyRunStatePath { get; init; }
        /// <summary>CombatBegan 时（第一级重排之后、抽牌之前）用 replay-state 抓取器抓的状态，对应包里的 combat_start。</summary>
        public byte[]? CombatStartCapture { get; init; }
        public string? CombatStartReplayStatePath { get; init; }
        public (string Origin, string Kind)[] Events { get; init; } = [];
        public required string CharacterId { get; init; }
        public required string EncounterId { get; init; }
        public void Dispose() => Bundle.Dispose();
    }

    private static object? P(object o, string name) => o.GetType().GetProperty(name, Any)?.GetValue(o);

    /// <param name="fixOrder">false 时只走上游恢复（对照用）。</param>
    /// <param name="workDir">放迁移后存档副本的目录（只在需要迁移时写）。</param>
    public static Restored Restore(MainLoopContext loop, string bundleDir, bool fixOrder, string workDir)
    {
        if (!Directory.Exists(bundleDir))
            throw new DirectoryNotFoundException($"只接受已解开的对局包目录：{bundleDir}");
        object bundle = Invoke(LoadBundleMi, [Path.GetFullPath(bundleDir), null]);
        try
        {
            JsonArray migrations = MigrateOriginSave(bundle, workDir);
            object start = P(bundle, "StartCheckpoint")!;
            object? ready = P(bundle, "ReadyCheckpoint");
            object gt = P(bundle, "GroundTruth")!;
            string? startReplayState = (string?)P(start, "ReplayStatePath");
            string? startRunState = (string?)P(start, "RunStatePath");
            JsonObject report = new()
            {
                ["startCheckpoint"] = (string?)P(start, "Label"),
                ["readyCheckpoint"] = ready == null ? null : (string?)P(ready, "Label"),
                ["readyEventCursor"] = ready == null ? null : (int?)P(ready, "EventCursor"),
                ["modelHashMatches"] = (bool)P(bundle, "ModelHashMatches")!,
                ["saveMigrations"] = migrations,
            };

            JsonObject stage0 = new() { ["enabled"] = fixOrder };
            bool fired0 = false;
            void OnSetUp(CombatState cs)
            {
                if (fired0 || !fixOrder)
                    return;
                fired0 = true;
                try
                {
                    FixCombatStartOrder(cs, startReplayState, startRunState, stage0, fixUpgrades: false);
                }
                catch (Exception ex)
                {
                    stage0["error"] = $"{ex.GetType().Name}: {ex.Message}";
                }
            }

            JsonObject stage1 = new() { ["enabled"] = fixOrder };
            byte[]? combatStartCapture = null;
            bool fired = false;
            void OnBegan(CombatState cs)
            {
                if (fired || !fixOrder)
                    return;
                fired = true;
                try
                {
                    FixCombatStartOrder(cs, startReplayState, startRunState, stage1, fixUpgrades: true);
                    combatStartCapture = CaptureReplayStateJson(cs);
                }
                catch (Exception ex)
                {
                    stage1["error"] = $"{ex.GetType().Name}: {ex.Message}";
                }
            }

            // 先于上游 RestoreBundleToTurn1Playable 内部挂的回调订阅，保证先执行。
            // 第零级：CombatSetUp 在开战洗牌（PopulateCombatState）之后、BeforeCombatStart 钩子之前。先排一次序，
            // 让开战钩子里「从抽牌堆随机挑牌」的效果（如 STONE_CRACKER 升级两张）在同一顺序上挑；
            // CombatBegan 时再按 combat_start 快照严格排一次，纠正钩子挪动过的牌。
            CombatManager.Instance.CombatSetUp += OnSetUp;
            CombatManager.Instance.CombatBegan += OnBegan;
            CombatState combat;
            object?[] args = [loop, bundle, null];
            Stopwatch sw = Stopwatch.StartNew();
            try
            {
                combat = (CombatState)Invoke(RestoreMi, args);
            }
            finally
            {
                CombatManager.Instance.CombatBegan -= OnBegan;
                CombatManager.Instance.CombatSetUp -= OnSetUp;
            }
            sw.Stop();
            report["restoreMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 1);
            report["upstreamVerification"] = JsonSerializer.SerializeToNode(args[2]);
            stage1["fired"] = fired;
            stage0["fired"] = fired0;
            report["stage0"] = stage0;
            report["stage1"] = stage1;

            string? readyReplayState = ready == null ? null : (string?)P(ready, "ReplayStatePath");
            string? readyRunState = ready == null ? null : (string?)P(ready, "RunStatePath");
            int? readyCursor = ready == null ? null : (int?)P(ready, "EventCursor");
            int opening = (int)P(args[2]!, "OpeningEventsReplayed")!;
            // 与上游同一判据：第一个可搜索检查点的事件游标等于开战时回放掉的事件数，才是「第 1 回合可操作」那一刻。
            // 放宽一点：开战选择后的 ResumeAction 这类系统事件不改变可操作状态，游标落在它们之后也算同一时刻。
            (string Origin, string Kind)[] evs = ((System.Collections.IEnumerable)P(bundle, "Events")!).Cast<object>()
                .Select(e => ((string?)P(e, "Origin") ?? "", (string?)P(e, "Kind") ?? "")).ToArray();
            bool readyIsHere = readyCursor is int rc && rc >= opening && rc <= evs.Length
                && evs[opening..rc].All(e => e.Origin == "system" && e.Kind == "ResumeAction");
            report["openingEventsReplayed"] = opening;
            report["readyIsTurn1Opening"] = readyIsHere;

            return new Restored
            {
                Combat = combat,
                Bundle = (IDisposable)bundle,
                Report = report,
                ReadyReplayStatePath = readyIsHere ? readyReplayState : null,
                ReadyRunStatePath = readyIsHere ? readyRunState : null,
                CombatStartCapture = combatStartCapture,
                CombatStartReplayStatePath = startReplayState,
                Events = ((System.Collections.IEnumerable)P(bundle, "Events")!).Cast<object>()
                    .Select(e => ((string?)P(e, "Origin") ?? "", (string?)P(e, "Kind") ?? "")).ToArray(),
                CharacterId = (string)P(gt, "CharacterId")!,
                EncounterId = (string)P(gt, "EncounterId")!,
            };
        }
        catch
        {
            ((IDisposable)bundle).Dispose();
            throw;
        }
    }

    /// <summary>
    /// v0.114.0 的 <c>GameMode</c> 只有 standard/dread/blitz，v0.111.0 的自定义模式存档（game_mode=custom）反序列化不了。
    /// 自定义模式且没有任何修饰时，把 game_mode 改成 standard 写一份副本到 workDir，并把包对象的 OriginSavePath 指过去。
    /// 有修饰的自定义模式不迁移（照常失败）。原包文件不动。
    /// </summary>
    private static JsonArray MigrateOriginSave(object bundle, string workDir)
    {
        var log = new JsonArray();
        string path = (string)P(bundle, "OriginSavePath")!;
        JsonNode? save = JsonNode.Parse(File.ReadAllText(path));
        if (save is not JsonObject obj || obj["game_mode"]?.GetValue<string>() != "custom")
            return log;
        if (obj["modifiers"] is JsonArray mods && mods.Count > 0)
            return log;
        obj["game_mode"] = "standard";
        Directory.CreateDirectory(workDir);
        string dst = Path.Combine(workDir, "origin-migrated.save");
        File.WriteAllText(dst, obj.ToJsonString());
        FieldInfo f = bundle.GetType().GetField("<OriginSavePath>k__BackingField", Any)
            ?? throw new MissingFieldException("PreparedBundle.OriginSavePath");
        f.SetValue(bundle, dst);
        log.Add("game_mode custom->standard（无修饰的自定义模式；v0.114.0 已无该枚举值）");
        return log;
    }

    private static object Invoke(MethodInfo mi, object?[] args)
    {
        try
        {
            return mi.Invoke(null, args)!;
        }
        catch (TargetInvocationException ex) when (ex.InnerException != null)
        {
            System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(ex.InnerException).Throw();
            throw;
        }
    }

    // ---------------- 第一级：开战时重排抽牌堆、覆盖洗牌流 ----------------

    private static void FixCombatStartOrder(CombatState cs, string? replayStatePath, string? runStatePath, JsonObject log, bool fixUpgrades)
    {
        if (replayStatePath == null || !File.Exists(replayStatePath))
        {
            log["skipped"] = "combat_start 检查点没有 replay-state";
            return;
        }
        Player player = LocalContext.GetMe(cs) ?? cs.Players.Single();
        PlayerCombatState pcs = player.PlayerCombatState ?? throw new InvalidOperationException("开战时玩家没有战斗状态");
        using JsonDocument doc = JsonDocument.Parse(File.ReadAllText(replayStatePath));
        JsonElement savedPlayer = doc.RootElement.GetProperty("players")[0];
        var pileReport = new JsonObject();
        foreach (JsonElement savedPile in savedPlayer.GetProperty("piles").EnumerateArray())
        {
            string name = savedPile.GetProperty("pile").GetString()!;
            JsonElement[] cards = savedPile.GetProperty("cards").EnumerateArray().ToArray();
            CardPile? pile = name switch
            {
                "Hand" => pcs.Hand,
                "Draw" => pcs.DrawPile,
                "Discard" => pcs.DiscardPile,
                "Exhaust" => pcs.ExhaustPile,
                _ => null,
            };
            if (pile == null)
                continue;
            if (cards.Length == 0 && pile.Cards.Count == 0)
                continue;
            JsonObject pr = Reorder(pile, cards);
            if (fixUpgrades && pr["result"]?.GetValue<string>() == "reordered_loose")
            {
                pr["upgradeFix"] = FixUpgrades(cs, player, pile, cards);
                pr["afterUpgradeFix"] = Reorder(pile, cards);
            }
            pileReport[name] = pr;
        }
        log["piles"] = pileReport;
        // 第零级只覆盖洗牌流；第一级（combat_start 时点）覆盖全部跑局随机数流：开战钩子在两版里消耗随机数的方式
        // 可能不同（如 STONE_CRACKER 挑牌），combat_start 快照是钩子之后的值。改了哪些流记在 runRng 里。
        if (runStatePath != null && File.Exists(runStatePath))
        {
            if (fixUpgrades)
                log["runRng"] = LoadAllRunRngs((RunState)cs.RunState, runStatePath);
            else
                log["shuffleRng"] = LoadShuffleRng((RunState)cs.RunState, runStatePath);
        }
        else
            log["shuffleRng"] = "combat_start 检查点没有 run-state，没覆盖";
    }

    /// <summary>把 pile 里的牌按 saved 的顺序重排（index 0 = 顶）。只动顺序，不增删牌。返回匹配情况。</summary>
    internal static JsonObject Reorder(CardPile pile, JsonElement[] saved)
    {
        List<CardModel> pool = pile.Cards.ToList();
        var r = new JsonObject { ["recorded"] = saved.Length, ["live"] = pool.Count };
        if (pool.Count != saved.Length)
        {
            r["result"] = "count_mismatch";
            return r;
        }
        // 三级匹配：严格（ID+升级+附魔+苦痛+入组层数）→ ID+升级+附魔 → 只看 ID。
        List<CardModel?> ordered = new(new CardModel?[saved.Length]);
        int[] levelUsed = new int[3];
        for (int level = 0; level < 3; level++)
        {
            for (int i = 0; i < saved.Length; i++)
            {
                if (ordered[i] != null)
                    continue;
                string want = SavedKey(saved[i], level);
                int hit = pool.FindIndex(c => LiveKey(c, level) == want);
                if (hit < 0)
                    continue;
                ordered[i] = pool[hit];
                pool.RemoveAt(hit);
                levelUsed[level]++;
            }
        }
        r["strict"] = levelUsed[0];
        r["loose"] = levelUsed[1];
        r["idOnly"] = levelUsed[2];
        if (ordered.Any(c => c == null))
        {
            r["result"] = "unmatched";
            r["unmatchedRecorded"] = new JsonArray(saved.Where((_, i) => ordered[i] == null).Select(s => (JsonNode)SavedKey(s, 0)).ToArray());
            r["unmatchedLive"] = new JsonArray(pool.Select(c => (JsonNode)LiveKey(c, 0)).ToArray());
            return r;
        }
        CardModel[] seq = ordered.Select(c => c!).ToArray();
        bool alreadySame = pile.Cards.SequenceEqual(seq);
        foreach (CardModel c in seq)
        {
            pile.RemoveInternal(c, silent: true);
            pile.AddInternal(c, -1, silent: true);
        }
        bool ok = pile.Cards.SequenceEqual(seq);
        r["alreadyInOrder"] = alreadySame;
        r["result"] = ok ? (levelUsed[1] + levelUsed[2] == 0 ? "reordered_strict" : "reordered_loose") : "reorder_failed";
        return r;
    }

    private static string SavedKey(JsonElement c, int level)
    {
        string id = c.GetProperty("id").GetString()!;
        if (level == 2)
            return id;
        int up = c.GetProperty("currentUpgradeLevel").GetInt32();
        JsonElement ench = c.GetProperty("enchantment");
        string e = ench.ValueKind == JsonValueKind.Null ? "-" : $"{ench.GetProperty("id").GetString()}:{ench.GetProperty("amount").GetInt32()}";
        if (level == 1)
            return $"{id}+{up}@{e}";
        JsonElement aff = c.GetProperty("affliction");
        string a = aff.ValueKind == JsonValueKind.Null ? "-" : $"{aff.GetProperty("id").GetString()}:{aff.GetProperty("amount").GetInt32()}";
        string floor = "-";
        if (c.TryGetProperty("serialized", out JsonElement ser) && ser.ValueKind == JsonValueKind.Object
            && ser.TryGetProperty("floor_added_to_deck", out JsonElement f) && f.ValueKind == JsonValueKind.Number)
            floor = f.GetInt32().ToString();
        return $"{id}+{up}@{e}|{a}|{floor}";
    }

    private static string LiveKey(CardModel c, int level)
    {
        string id = c.Id.Entry;
        if (level == 2)
            return id;
        string e = c.Enchantment == null ? "-" : $"{c.Enchantment.Id.Entry}:{c.Enchantment.Amount}";
        if (level == 1)
            return $"{id}+{c.CurrentUpgradeLevel}@{e}";
        string a = c.Affliction == null ? "-" : $"{c.Affliction.Id.Entry}:{c.Affliction.Amount}";
        int? floor = c.ToSerializable().FloorAddedToDeck;
        return $"{id}+{c.CurrentUpgradeLevel}@{e}|{a}|{(floor?.ToString() ?? "-")}";
    }

    internal static string LoadShuffleRng(RunState runState, string runStatePath)
    {
        using JsonDocument doc = JsonDocument.Parse(File.ReadAllText(runStatePath));
        if (!doc.RootElement.TryGetProperty("rng", out JsonElement rng)
            || !rng.TryGetProperty("rngs", out JsonElement rngs)
            || !rngs.TryGetProperty("shuffle", out JsonElement v))
            return "run-state 没有 shuffle 流，没覆盖";
        int before = runState.Rng.GetRng(RunRngType.Shuffle)._counter;
        runState.Rng.GetRng(RunRngType.Shuffle).LoadFromSerializable(new SerializableRng
        {
            counter = v.GetProperty("counter").GetInt32(),
            state0 = v.GetProperty("s0").GetUInt64(),
            state1 = v.GetProperty("s1").GetUInt64(),
            state2 = v.GetProperty("s2").GetUInt64(),
            state3 = v.GetProperty("s3").GetUInt64(),
        });
        return $"counter {before} -> {runState.Rng.GetRng(RunRngType.Shuffle)._counter}";
    }

    // ---------------- 第二级：第 1 回合可操作时直接按第 1 回合检查点重排 ----------------

    /// <summary>手牌与抽牌堆的逐张顺序（牌名+升级+附魔）是否已与第 1 回合检查点一致。</summary>
    public static bool Turn1PilesMatch(CombatState combat, string readyReplayStatePath, out JsonObject detail)
    {
        Player player = LocalContext.GetMe(combat)!;
        PlayerCombatState pcs = player.PlayerCombatState!;
        using JsonDocument doc = JsonDocument.Parse(File.ReadAllText(readyReplayStatePath));
        detail = new JsonObject();
        bool all = true;
        foreach (JsonElement savedPile in doc.RootElement.GetProperty("players")[0].GetProperty("piles").EnumerateArray())
        {
            string name = savedPile.GetProperty("pile").GetString()!;
            CardPile? pile = name switch { "Hand" => pcs.Hand, "Draw" => pcs.DrawPile, "Discard" => pcs.DiscardPile, "Exhaust" => pcs.ExhaustPile, _ => null };
            if (pile == null)
                continue;
            string[] want = savedPile.GetProperty("cards").EnumerateArray().Select(c => SavedKey(c, 0)).ToArray();
            string[] have = pile.Cards.Select(c => LiveKey(c, 0)).ToArray();
            bool eq = want.SequenceEqual(have);
            detail[name] = eq;
            all &= eq;
        }
        return all;
    }

    public static JsonObject FixTurn1Order(CombatState combat, string readyReplayStatePath, string? readyRunStatePath)
    {
        Player player = LocalContext.GetMe(combat)!;
        PlayerCombatState pcs = player.PlayerCombatState!;
        using JsonDocument doc = JsonDocument.Parse(File.ReadAllText(readyReplayStatePath));
        var log = new JsonObject();
        JsonElement[] piles = doc.RootElement.GetProperty("players")[0].GetProperty("piles").EnumerateArray().ToArray();
        JsonElement[] Saved(string name) => piles.First(p => p.GetProperty("pile").GetString() == name).GetProperty("cards").EnumerateArray().ToArray();
        // 先试跨堆：四堆合起来的牌与录制相同（回合开始的随机抽取/检索、开战选择挑中了另一张同名牌），就把牌挪回录制的位置。
        log["across"] = ReorderAcross([(pcs.Hand, Saved("Hand")), (pcs.DrawPile, Saved("Draw")), (pcs.DiscardPile, Saved("Discard")), (pcs.ExhaustPile, Saved("Exhaust"))]);
        foreach (JsonElement savedPile in piles)
        {
            string name = savedPile.GetProperty("pile").GetString()!;
            CardPile? pile = name switch { "Hand" => pcs.Hand, "Draw" => pcs.DrawPile, _ => null };
            if (pile == null)
                continue;
            JsonElement[] saved = savedPile.GetProperty("cards").EnumerateArray().ToArray();
            JsonObject r = Reorder(pile, saved);
            if (r["result"]?.GetValue<string>() == "unmatched")
            {
                // 战斗中生成的牌（入组层数为空，如开战/回合开始随机加入手牌的牌）两版生成结果不同时，换成录制的那张。
                r["generatedReplaced"] = ReplaceGenerated(combat, player, pile, saved);
                r["afterReplace"] = Reorder(pile, saved);
            }
            log[name] = r;
        }
        if (readyRunStatePath != null && File.Exists(readyRunStatePath))
            log["runRng"] = LoadAllRunRngs((RunState)combat.RunState, readyRunStatePath);
        // 牌已在录制位置上：费用修正（本地修正、临时星耗）按录制逐张恢复，回合开始随机给牌降费这类效果两版挑中的牌可能不同。
        log["costs"] = RestoreCostsForPiles(pcs, piles);
        return log;
    }

    /// <summary>手牌/抽牌堆/弃牌堆/消耗堆整体按录制重排（只在几堆合起来能逐张严格/宽松匹配上时动手）。</summary>
    private static string ReorderAcross((CardPile Pile, JsonElement[] Saved)[] piles)
    {
        List<CardModel> pool = piles.SelectMany(p => p.Pile.Cards).ToList();
        JsonElement[] all = piles.SelectMany(p => p.Saved).ToArray();
        if (pool.Count != all.Length)
            return "skip: 张数不同";
        CardModel?[] ordered = new CardModel?[all.Length];
        for (int level = 0; level < 2; level++)
        {
            for (int i = 0; i < all.Length; i++)
            {
                if (ordered[i] != null)
                    continue;
                string want = SavedKey(all[i], level);
                int hit = pool.FindIndex(c => LiveKey(c, level) == want);
                if (hit < 0)
                    continue;
                ordered[i] = pool[hit];
                pool.RemoveAt(hit);
            }
        }
        if (ordered.Any(c => c == null))
            return "skip: 几堆合起来也对不上";
        int k = 0;
        bool already = true;
        foreach ((CardPile pile, JsonElement[] saved) in piles)
        {
            already &= pile.Cards.SequenceEqual(ordered.Skip(k).Take(saved.Length)!);
            k += saved.Length;
        }
        if (already)
            return "already";
        foreach ((CardPile pile, _) in piles)
            foreach (CardModel c in pile.Cards.ToArray())
                pile.RemoveInternal(c, silent: true);
        k = 0;
        foreach ((CardPile pile, JsonElement[] saved) in piles)
            for (int i = 0; i < saved.Length; i++)
                pile.AddInternal(ordered[k++]!, -1, silent: true);
        return "moved";
    }

    /// <summary>
    /// 按位置把升级次数对齐录制：开战钩子随机升级抽牌堆里的牌（如 STONE_CRACKER）在两版挑中的牌不同。
    /// 当前比录制低：用 CardCmd.Upgrade 补；当前比录制高：用 CombatState.CreateCard 按录制的次数新造一张、
    /// 沿用原牌的 DeckVersion，替换到同一位置（只处理没有附魔/苦痛的牌）。返回改动记录。
    /// </summary>
    private static JsonArray FixUpgrades(CombatState combat, Player player, CardPile pile, JsonElement[] saved)
    {
        var log = new JsonArray();
        CardModel[] cards = pile.Cards.ToArray();
        for (int i = 0; i < saved.Length && i < cards.Length; i++)
        {
            CardModel c = cards[i];
            JsonElement s = saved[i];
            if (c.Id.Entry != s.GetProperty("id").GetString())
                continue;
            int want = s.GetProperty("currentUpgradeLevel").GetInt32();
            if (c.CurrentUpgradeLevel == want)
                continue;
            if (c.CurrentUpgradeLevel < want)
            {
                int from = c.CurrentUpgradeLevel;
                while (c.CurrentUpgradeLevel < want && c.IsUpgradable)
                    MegaCrit.Sts2.Core.Commands.CardCmd.Upgrade(c, MegaCrit.Sts2.Core.Nodes.CommonUi.CardPreviewStyle.None);
                log.Add($"[{i}] {c.Id.Entry} 升级 {from}->{c.CurrentUpgradeLevel}");
                continue;
            }
            if (c.Enchantment != null || c.Affliction != null)
            {
                log.Add($"[{i}] {c.Id.Entry} 当前 +{c.CurrentUpgradeLevel} 高于录制 +{want}，有附魔/苦痛，没处理");
                continue;
            }
            CardModel fresh = combat.CreateCard(ModelDb.AllCards.First(m => m.Id.Entry == c.Id.Entry), player);
            while (fresh.CurrentUpgradeLevel < want && fresh.IsUpgradable)
                MegaCrit.Sts2.Core.Commands.CardCmd.Upgrade(fresh, MegaCrit.Sts2.Core.Nodes.CommonUi.CardPreviewStyle.None);
            fresh.DeckVersion = c.DeckVersion;
            typeof(CardModel).GetField("_floorAddedToDeck", BindingFlags.Instance | BindingFlags.NonPublic)?.SetValue(fresh,
                typeof(CardModel).GetField("_floorAddedToDeck", BindingFlags.Instance | BindingFlags.NonPublic)?.GetValue(c));
            pile.RemoveInternal(c, silent: true);
            pile.AddInternal(fresh, i, silent: true);
            combat.RemoveCard(c);
            log.Add($"[{i}] {c.Id.Entry} 降级 +{c.CurrentUpgradeLevel}->+{fresh.CurrentUpgradeLevel}（新造，沿用 DeckVersion）");
        }
        return log;
    }

    /// <summary>
    /// 两边都对不上、且都是战斗中生成（入组层数为空）的牌，按出现顺序一一替换：用 CombatState.CreateCard 造录制的那张、
    /// 补上升级次数与录制的本地费用修正，放到被替换牌的位置，被替换的牌移出战斗。返回替换记录。
    /// </summary>
    private static JsonArray ReplaceGenerated(CombatState combat, Player player, CardPile pile, JsonElement[] saved)
    {
        var log = new JsonArray();
        List<CardModel> pool = pile.Cards.ToList();
        List<JsonElement> wanted = [];
        foreach (JsonElement s in saved)
        {
            int hit = pool.FindIndex(c => LiveKey(c, 1) == SavedKey(s, 1));
            if (hit >= 0)
                pool.RemoveAt(hit);
            else
                wanted.Add(s);
        }
        List<CardModel> extra = pool.Where(c => c.ToSerializable().FloorAddedToDeck == null).ToList();
        List<JsonElement> wantGen = wanted.Where(s => !s.GetProperty("serialized").TryGetProperty("floor_added_to_deck", out JsonElement f)
            || f.ValueKind != JsonValueKind.Number).ToList();
        if (extra.Count != wanted.Count || wantGen.Count != wanted.Count)
        {
            log.Add($"skip: 对不上的牌 录制 {wanted.Count}（生成的 {wantGen.Count}）/ 当前 {pool.Count}（生成的 {extra.Count}），只处理两边全是生成牌的情况");
            return log;
        }
        for (int i = 0; i < wanted.Count; i++)
        {
            JsonElement s = wanted[i];
            CardModel old = extra[i];
            string id = s.GetProperty("id").GetString()!;
            CardModel canonical = ModelDb.AllCards.First(c => c.Id.Entry == id);
            CardModel card = combat.CreateCard(canonical, player);
            int up = s.GetProperty("currentUpgradeLevel").GetInt32();
            for (int l = 0; l < up && card.IsUpgradable; l++)
                MegaCrit.Sts2.Core.Commands.CardCmd.Upgrade(card, MegaCrit.Sts2.Core.Nodes.CommonUi.CardPreviewStyle.None);
            RestoreLocalCostModifiers(card, s);
            int idx = pile.Cards.ToList().IndexOf(old);
            pile.RemoveInternal(old, silent: true);
            pile.AddInternal(card, idx, silent: true);
            combat.RemoveCard(old);
            log.Add($"{LiveKey(old, 1)} -> {LiveKey(card, 1)}");
        }
        return log;
    }

    /// <summary>照上游 UnattendedTestRunner.RestoreReplayCardCosts 的写法恢复录制的本地费用修正（如「本回合 0 费」）。</summary>
    private static int RestoreCostsForPiles(PlayerCombatState pcs, JsonElement[] piles)
    {
        int changed = 0;
        foreach (JsonElement savedPile in piles)
        {
            CardPile? pile = savedPile.GetProperty("pile").GetString() switch { "Hand" => pcs.Hand, "Draw" => pcs.DrawPile, _ => null };
            if (pile == null)
                continue;
            JsonElement[] saved = savedPile.GetProperty("cards").EnumerateArray().ToArray();
            CardModel[] cards = pile.Cards.ToArray();
            if (cards.Length != saved.Length)
                continue;
            for (int i = 0; i < cards.Length; i++)
            {
                if (cards[i].Id.Entry != saved[i].GetProperty("id").GetString())
                    continue;
                string before = CostKey(cards[i]);
                RestoreLocalCostModifiers(cards[i], saved[i]);
                RestoreTemporaryStarCosts(cards[i], saved[i]);
                if (CostKey(cards[i]) != before)
                    changed++;
            }
        }
        return changed;
    }

    private static string CostKey(CardModel c)
    {
        var lm = (System.Collections.IEnumerable?)typeof(CardEnergyCost).GetField("_localModifiers", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(c.EnergyCost);
        var ts = (System.Collections.IEnumerable?)typeof(CardModel).GetField("_temporaryStarCosts", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(c);
        return $"{string.Join(",", lm?.Cast<object>() ?? [])}|{string.Join(",", ts?.Cast<object>() ?? [])}";
    }

    private static void RestoreTemporaryStarCosts(CardModel card, JsonElement saved)
    {
        if (!saved.GetProperty("fields").TryGetProperty("CardModel._temporaryStarCosts", out JsonElement arr) || arr.ValueKind != JsonValueKind.Array)
            return;
        List<TemporaryCardCost> list = [];
        foreach (JsonElement t in arr.EnumerateArray())
        {
            list.Add(new TemporaryCardCost
            {
                Cost = t.GetProperty("<Cost>k__BackingField").GetInt32(),
                ClearsWhenTurnEnds = t.GetProperty("<ClearsWhenTurnEnds>k__BackingField").GetBoolean(),
                ClearsWhenCardIsPlayed = t.GetProperty("<ClearsWhenCardIsPlayed>k__BackingField").GetBoolean(),
            });
        }
        typeof(CardModel).GetField("_temporaryStarCosts", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(card, list);
    }

    /// <summary>第二级用：按第 1 回合 run-state 覆盖全部跑局随机数流（名字与上游 UnattendedTestRunner.ParseRunRng 同一张表）。</summary>
    internal static string LoadAllRunRngs(RunState runState, string runStatePath)
    {
        using JsonDocument doc = JsonDocument.Parse(File.ReadAllText(runStatePath));
        if (!doc.RootElement.TryGetProperty("rng", out JsonElement rng) || !rng.TryGetProperty("rngs", out JsonElement rngs))
            return "run-state 没有 rng";
        var changed = new List<string>();
        foreach (JsonProperty prop in rngs.EnumerateObject())
        {
            RunRngType? t = prop.Name switch
            {
                "up_front" => RunRngType.UpFront,
                "shuffle" => RunRngType.Shuffle,
                "unknown_map_point" => RunRngType.UnknownMapPoint,
                "combat_card_generation" => RunRngType.CombatCardGeneration,
                "combat_potion_generation" => RunRngType.CombatPotionGeneration,
                "combat_card_selection" => RunRngType.CombatCardSelection,
                "combat_energy_costs" => RunRngType.CombatEnergyCosts,
                "combat_targets" => RunRngType.CombatTargets,
                "monster_ai" => RunRngType.MonsterAi,
                "niche" => RunRngType.Niche,
                "combat_orbs" => RunRngType.CombatOrbs,
                "treasure_room_relics" => RunRngType.TreasureRoomRelics,
                _ => null,
            };
            if (t is not RunRngType type)
                continue;
            JsonElement v = prop.Value;
            int before = runState.Rng.GetRng(type)._counter;
            int want = v.GetProperty("counter").GetInt32();
            runState.Rng.GetRng(type).LoadFromSerializable(new SerializableRng
            {
                counter = want,
                state0 = v.GetProperty("s0").GetUInt64(),
                state1 = v.GetProperty("s1").GetUInt64(),
                state2 = v.GetProperty("s2").GetUInt64(),
                state3 = v.GetProperty("s3").GetUInt64(),
            });
            if (before != want)
                changed.Add($"{prop.Name} {before}->{want}");
        }
        return changed.Count == 0 ? "无变化" : string.Join("; ", changed);
    }

    private static void RestoreLocalCostModifiers(CardModel card, JsonElement saved)
    {
        JsonElement fields = saved.GetProperty("energyCost").GetProperty("fields");
        if (!fields.TryGetProperty("CardEnergyCost._localModifiers", out JsonElement mods))
            return;
        List<LocalCostModifier> list = [];
        foreach (JsonElement m in mods.EnumerateArray())
        {
            list.Add(new LocalCostModifier(
                m.GetProperty("<Amount>k__BackingField").GetInt32(),
                Enum.Parse<LocalCostType>(m.GetProperty("<Type>k__BackingField").GetString()!, false),
                Enum.Parse<LocalCostModifierExpiration>(m.GetProperty("<Expiration>k__BackingField").GetString()!, false),
                m.GetProperty("<IsReduceOnly>k__BackingField").GetBoolean()));
        }
        typeof(CardEnergyCost).GetField("_localModifiers", BindingFlags.Instance | BindingFlags.NonPublic)!.SetValue(card.EnergyCost, list);
    }

    // ---------------- 抓取 ----------------

    /// <summary>用模组自己的 replay-state 抓取器（与包里 replay-state 同一份代码，1.0.6 版）抓当前状态。</summary>
    public static byte[] CaptureReplayStateJson(CombatState combat)
    {
        object capture = Invoke(CaptureReplayStateMi, [combat]);
        return (byte[])Invoke(SerializeSnapshotMi, [capture]);
    }
}
