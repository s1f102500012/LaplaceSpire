using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.CardSelection;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.RestSite;
using MegaCrit.Sts2.Core.Entities.Rngs;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Random;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.TestSupport;
using MegaCrit.Sts2.Core.Unlocks;

namespace OfflineSearchHarness;

/// <summary>
/// 局外选择的策略（摸底用：固定规则 + 按「第几次决策」覆盖，B/C 用覆盖制造分叉）。
/// </summary>
internal sealed class SpikePolicy
{
    /// <summary>地图第 n 次选择（整局计数，从 0 起）改选第几个候选（按列排序）；没有覆盖时用路线规划。</summary>
    public Dictionary<int, int> MapPickAt = new();
    /// <summary>第 n 个卡牌奖励（整局计数）拿第几张；-1 = 跳过。没有覆盖时拿第 0 张。</summary>
    public Dictionary<int, int> CardPickAt = new();
    /// <summary>想尽早遇到的房间类型（路线规划按这个排）。</summary>
    public List<MapPointType> Wanted = [MapPointType.Unknown, MapPointType.Shop, MapPointType.RestSite, MapPointType.Elite, MapPointType.Treasure];

    /// <summary>冒烟用的固定局外规则（docs/LAPLACE-RUN-SMOKE-2026-12-01.md 第 1 节）：地图按生命比例的房型优先级、商店买第一件买得起的。</summary>
    public bool Smoke;

    public SpikePolicy Clone() => new()
    {
        MapPickAt = new(MapPickAt), CardPickAt = new(CardPickAt), Wanted = [.. Wanted], Smoke = Smoke,
    };
}

/// <summary>
/// 局外外壳摸底：在离线宿主里用真游戏代码把一局往前推。所有续延都在 <see cref="MainLoopContext"/> 上同步泵。
/// 驱动方式（每类房间调的真游戏入口）见文档 docs/LAPLACE-HOST-SPIKE-2026-12-01.md 第 2 节。
/// </summary>
internal sealed class RunShell : IDisposable
{
    public readonly MainLoopContext Loop;
    public readonly SpikeCombat Combat;
    public SpikePolicy Policy = new();
    public readonly List<JsonObject> Trace = [];
    public readonly Dictionary<string, List<double>> Timings = new(StringComparer.Ordinal);
    public int MapDecisions, CardRewards, RoomsEntered;
    public string? LastError;
    SpikeUiFlows? _ui;
    readonly IDisposable _selectorScope;
    readonly PolicySelector _selector;

    // 奖励界面：RewardsSet.Offer 在测试模式下调 testSelector，这里挂起成一个待处理的奖励组，由驱动在战斗回放结束、选牌器栈恢复后再领
    static RunShell? _active;
    RewardsSet? _pendingSet;
    TaskCompletionSource? _pendingGate;
    bool _terminalProceed;
    AbstractRoom? _terminalRoom;

    public RunShell(MainLoopContext loop, SpikeCombat combat)
    {
        Loop = loop;
        Combat = combat;
        _selector = new PolicySelector(this);
        // v0.113.0 起选牌器挂在每局的 CardSelectorStack 上；静态的测试选牌器在玩家栈为空时生效（战斗回放时 RouteCardSelector 压在它上面）
        _selectorScope = CardSelectorStack.SetTestSelector(_selector);
        RewardsSet.testSelector = OfferRewards;
        _active = this;
    }

    public void Dispose()
    {
        _ui?.Dispose();
        _ui = null;
        _selectorScope.Dispose();
        if (RewardsSet.testSelector == OfferRewards) RewardsSet.testSelector = null;
        if (_active == this) _active = null;
    }

    public static RunState S => RunManager.Instance.DebugOnlyGetState() ?? throw new InvalidOperationException("没有进行中的跑局");
    public static Player Me => S.Players[0];

    // ---------------- 计时 ----------------

    public T Time<T>(string key, Func<T> f)
    {
        Stopwatch sw = Stopwatch.StartNew();
        try { return f(); }
        finally
        {
            if (!Timings.TryGetValue(key, out var l)) Timings[key] = l = [];
            l.Add(sw.Elapsed.TotalMilliseconds);
        }
    }

    public void Time(string key, Action f) => Time<int>(key, () => { f(); return 0; });

    // ---------------- 泵 ----------------

    public void RunTask(Task t, string label, double timeoutS = 60)
    {
        T("task " + label);
        DateTime deadline = DateTime.UtcNow.AddSeconds(timeoutS);
        while (!t.IsCompleted)
        {
            Loop.DrainPending();
            if (t.IsCompleted) break;
            ResolvePendingRewardsIfAny();
            if (DateTime.UtcNow > deadline) throw new TimeoutException($"{label} 在 {timeoutS}s 内没有完成：{Describe()}");
            Loop.PumpOnce(1);
        }
        Loop.DrainPending();
        t.GetAwaiter().GetResult();
    }

    static bool ExecutorIdle()
    {
        var ex = RunManager.Instance.ActionExecutor;
        return ex == null || (!ex.IsRunning && ex.FinishedExecutingActions().IsCompleted);
    }

    /// <summary>把续延泵到静默：队列连续几次为空、动作执行器空闲、不在换房间；途中遇到挂起的奖励组就按策略领掉。</summary>
    public void Settle(string label, double timeoutS = 60)
    {
        T("settle " + label);
        DateTime deadline = DateTime.UtcNow.AddSeconds(timeoutS);
        int quiet = 0;
        while (quiet < 4)
        {
            int n = Loop.DrainPending();
            if (ResolvePendingRewardsIfAny()) { quiet = 0; continue; }
            if (_terminalProceed)
            {
                _terminalProceed = false;
                quiet = 0;
                // NRewardsScreen 的「继续」（AlphaDefect RunSession.AfterChoice 的分支）：首领房打完是换幕（双首领时第一只之后先进第二只）
                var st = S;
                if (_terminalRoom != null && (_terminalRoom.RoomType == RoomType.Boss || _terminalRoom.IsVictoryRoom)
                    && !(st.Map.SecondBossMapPoint != null && st.CurrentMapCoord == st.Map.BossMapPoint.coord))
                {
                    Log("act_change", new JsonObject { ["fromAct"] = st.CurrentActIndex });
                    RunManager.Instance.ActChangeSynchronizer.SetLocalPlayerReady();
                }
                else
                    RunTask(RunManager.Instance.ProceedFromTerminalRewardsScreenAsync(), "ProceedFromTerminalRewardsScreenAsync");
                continue;
            }
            bool busy = RunManager.Instance.IsChangingRooms || !ExecutorIdle();
            if (n == 0 && !busy) quiet++;
            else quiet = 0;
            if (DateTime.UtcNow > deadline) throw new TimeoutException($"{label} 在 {timeoutS}s 内没有静默：{Describe()}");
            if (quiet < 4) Loop.PumpOnce(1);
        }
    }

    public string Describe()
    {
        var st = RunManager.Instance.DebugOnlyGetState();
        var ex = RunManager.Instance.ActionExecutor;
        return $"room={st?.CurrentRoom?.GetType().Name} changing={RunManager.Instance.IsChangingRooms} combat={CombatManager.Instance.IsInProgress} " +
            $"ending={CombatManager.Instance.IsEnding} exec_running={ex?.IsRunning} exec_paused={ex?.IsPaused} " +
            $"current_action={ex?.CurrentlyRunningAction?.GetType().Name} pendingRewards={_pendingSet != null} pumped={Loop.PumpedCallbacks}";
    }

    // ---------------- 开局 ----------------

    /// <summary>按游戏单人开局流程建局（同 StartRunLobby.BeginRunLocally 的选幕与 NGame.StartNewSingleplayerRun），进入第一幕（先古之民 Neow）。</summary>
    public void StartNew(string characterId, int ascension, string seed)
    {
        Time("开局", () =>
        {
            CharacterModel character = ModelDb.AllCharacters.First(c => c.Id.Entry == characterId);
            var actRng = new Rng(StringHelper.GetDeterministicHashCode(seed), "act_selection");
            var acts = ActModel.GetRandomList(actRng, UnlockState.all, isMultiplayer: false).ToList();
            var player = Player.CreateForNewRun(character, UnlockState.all, 1uL);
            var state = RunState.CreateForNewRun(new[] { player }, acts.Select(a => a.ToMutable()).ToList(),
                Array.Empty<ModifierModel>(), GameMode.Standard, isCustom: false, ascension, seed);
            RunManager.Instance.SetUpNewSingleplayer(state, shouldSave: false);
            RunTask(RunManager.Instance.FinalizeStartingRelics(), "FinalizeStartingRelics");
            RunManager.Instance.Launch();
            AttachRunHooks();
            RunTask(RunManager.Instance.EnterAct(0, doTransition: false), "EnterAct(0)");
            Settle("开局后");
        });
        Log("start", new JsonObject
        {
            ["character"] = characterId, ["ascension"] = ascension, ["seed"] = seed,
            ["acts"] = new JsonArray(S.Acts.Select(a => (JsonNode)a.Id.Entry).ToArray()),
            ["room"] = S.CurrentRoom?.GetType().Name, ["event"] = CurrentEventId(),
        });
    }

    public void AttachRunHooks()
    {
        _ui?.Dispose();
        _ui = new SpikeUiFlows();
    }

    public void DetachRunHooks()
    {
        _ui?.Dispose();
        _ui = null;
    }

    // ---------------- 主循环 ----------------

    /// <summary>当前房间的事情处理完、站在地图上可以选下一格。</summary>
    public bool AtMapBoundary()
    {
        var st = RunManager.Instance.DebugOnlyGetState();
        if (st == null || st.IsGameOver) return false;
        if (CombatManager.Instance.IsInProgress || _pendingSet != null) return false;
        return st.CurrentRoom switch
        {
            EventRoom => RunManager.Instance.EventSynchronizer.GetLocalEvent() is not { IsFinished: false },
            _ => true,
        };
    }

    /// <summary>把当前房间处理完（事件选项、战斗、休息、商店、宝箱），停在地图边界。返回 false 表示整局结束（死亡）或卡住。</summary>
    public bool FinishRoom(int maxDecisions = 40)
    {
        for (int guard = 0; guard < maxDecisions; guard++)
        {
            Settle("房间内");
            var st = S;
            if (st.IsGameOver || Me.Creature.IsDead)
            {
                Log("game_over", new JsonObject
                {
                    ["hp"] = Me.Creature.CurrentHp, ["runEnded"] = RunManager.Instance.HasRunEnded,
                    ["victoryRoom"] = st.CurrentRoom?.IsVictoryRoom ?? false, ["room"] = st.CurrentRoom?.GetType().Name,
                });
                return false;
            }
            if (CombatManager.Instance.IsInProgress)
            {
                DoCombat();
                continue;
            }
            switch (st.CurrentRoom)
            {
                case EventRoom when RunManager.Instance.EventSynchronizer.GetLocalEvent() is { IsFinished: false } ev:
                    DoEventOption(ev);
                    continue;
                case RestSiteRoom r when !_roomDone.Contains(r):
                    DoRestSite(r);
                    continue;
                case MerchantRoom m when !_roomDone.Contains(m):
                    DoShop(m);
                    continue;
                case TreasureRoom t when !_roomDone.Contains(t):
                    DoTreasure(t);
                    continue;
            }
            return true;
        }
        throw new InvalidOperationException($"房间内决策超过 {maxDecisions} 次仍未结束：{Describe()}");
    }

    readonly HashSet<AbstractRoom> _roomDone = new(ReferenceEqualityComparer.Instance);

    /// <summary>选下一格并进入（VoteForMapCoordAction → MapSelectionSynchronizer → RunManager.EnterMapCoord）。</summary>
    public void MoveNext()
    {
        var st = S;
        List<MapPoint> next = SpikeMap.Travelable(st).OrderBy(p => p.coord.col).ToList();
        if (next.Count == 0) throw new InvalidOperationException($"地图上没有可去的点：{Describe()}");
        int pick = Policy.MapPickAt.TryGetValue(MapDecisions, out int forced) ? Math.Clamp(forced, 0, next.Count - 1)
            : Policy.Smoke ? SmokePick(next) : PlanPick(st, next);
        MapPoint dest = next[pick];
        int decision = MapDecisions++;
        AbstractRoom? before = st.CurrentRoom;
        T($"vote {dest.coord.col},{dest.coord.row} {dest.PointType}");
        Time("走地图进房间", () =>
        {
            var vote = new MapVote { coord = dest.coord, mapGenerationCount = RunManager.Instance.MapSelectionSynchronizer.MapGenerationCount };
            RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new VoteForMapCoordAction(Me, st.MapLocation, vote));
            DateTime deadline = DateTime.UtcNow.AddSeconds(30);
            while (ReferenceEquals(S.CurrentRoom, before) || RunManager.Instance.IsChangingRooms)
            {
                Loop.DrainPending();
                if (DateTime.UtcNow > deadline) throw new TimeoutException($"投票后 30s 没有进房间：{Describe()}");
                Loop.PumpOnce(1);
            }
            Settle("进房间后");
        });
        RoomsEntered++;
        var room = S.CurrentRoom;
        Log("enter", new JsonObject
        {
            ["decision"] = decision, ["options"] = new JsonArray(next.Select(p => (JsonNode)$"({p.coord.col},{p.coord.row}){p.PointType}").ToArray()),
            ["pick"] = pick, ["coord"] = $"({dest.coord.col},{dest.coord.row})", ["pointType"] = dest.PointType.ToString(),
            ["room"] = room?.GetType().Name, ["roomType"] = room?.RoomType.ToString(),
            ["encounter"] = (room as CombatRoom)?.Encounter.Id.Entry, ["event"] = CurrentEventId(),
            ["floor"] = S.TotalFloor, ["rng"] = RngCounters(),
        });
    }

    /// <summary>
    /// 冒烟的地图规则（只看下一格，确定、可复现）：按当前生命比例取房型优先级，同类取列号最小的。
    /// 生命 ≥ 70%：精英 > 宝箱 > 问号 > 普通 > 商店 > 休息；40%~70%：宝箱 > 问号 > 普通 > 商店 > 休息 > 精英；
    /// 低于 40%：休息 > 商店 > 宝箱 > 问号 > 普通 > 精英。其余类型（首领、先古之民）排最后（只有它一个可走时就是它）。
    /// </summary>
    static int SmokePick(List<MapPoint> next)
    {
        var c = Me.Creature;
        MapPointType[] order = c.CurrentHp * 10 >= c.MaxHp * 7
            ? [MapPointType.Elite, MapPointType.Treasure, MapPointType.Unknown, MapPointType.Monster, MapPointType.Shop, MapPointType.RestSite]
            : c.CurrentHp * 10 >= c.MaxHp * 4
                ? [MapPointType.Treasure, MapPointType.Unknown, MapPointType.Monster, MapPointType.Shop, MapPointType.RestSite, MapPointType.Elite]
                : [MapPointType.RestSite, MapPointType.Shop, MapPointType.Treasure, MapPointType.Unknown, MapPointType.Monster, MapPointType.Elite];
        int Rank(MapPoint p) { int i = Array.IndexOf(order, p.PointType); return i < 0 ? 99 : i; }
        int best = 0;
        for (int i = 1; i < next.Count; i++)
            if (Rank(next[i]) < Rank(next[best])) best = i;
        return best;
    }

    /// <summary>路线规划：从候选里选一条能最早遇到 Wanted 里还没去过的房间类型的路线（只看点类型，问号房按 Unknown）。</summary>
    int PlanPick(RunState st, List<MapPoint> next)
    {
        HashSet<MapPointType> seen = st.MapPointHistory.SelectMany(a => a).Select(e => e.MapPointType).ToHashSet();
        int best = 0;
        double bestScore = double.MinValue;
        for (int i = 0; i < next.Count; i++)
        {
            double sc = BestPathScore(next[i], seen, 0, new HashSet<MapPointType>(), 8);
            if (sc > bestScore) { bestScore = sc; best = i; }
        }
        return best;
    }

    double BestPathScore(MapPoint p, HashSet<MapPointType> seen, int depth, HashSet<MapPointType> got, int maxDepth)
    {
        double here = 0;
        bool added = false;
        int wi = Policy.Wanted.IndexOf(p.PointType);
        if (wi >= 0 && !seen.Contains(p.PointType) && !got.Contains(p.PointType))
        {
            here = 100.0 / (depth + 1) + (Policy.Wanted.Count - wi);
            got.Add(p.PointType);
            added = true;
        }
        double tail = 0;
        if (depth + 1 < maxDepth && p.Children.Count > 0)
            tail = p.Children.Max(c => BestPathScore(c, seen, depth + 1, got, maxDepth));
        if (added) got.Remove(p.PointType);
        return here + tail;
    }

    // ---------------- 各类房间 ----------------

    MegaCrit.Sts2.Core.Models.EventModel? _lastEvent;
    int _eventChoices;

    void DoEventOption(MegaCrit.Sts2.Core.Models.EventModel ev)
    {
        var opts = ev.CurrentOptions;
        int k = -1;
        for (int i = 0; i < opts.Count; i++)
            if (!opts[i].IsLocked) { k = i; break; }
        // 冒烟：同一事件里第 3 次及以后的选择改选最后一个可选项（通常是「离开」），免得反复选第一个把自己耗死（ABYSSAL_BATHS 的 LINGER）
        if (!ReferenceEquals(_lastEvent, ev)) { _lastEvent = ev; _eventChoices = 0; }
        if (Policy.Smoke && ++_eventChoices >= 3)
            for (int i = opts.Count - 1; i > k; i--)
                if (!opts[i].IsLocked) { k = i; break; }
        if (k < 0) throw new InvalidOperationException($"事件 {ev.Id.Entry} 没有可选项");
        var opt = opts[k];
        Log("event_option", new JsonObject
        {
            ["event"] = ev.Id.Entry, ["options"] = new JsonArray(opts.Select(o => (JsonNode)$"{o.TextKey}{(o.IsLocked ? "(锁)" : "")}").ToArray()),
            ["pick"] = k, ["proceed"] = opt.IsProceed,
        });
        Time("事件选项", () =>
        {
            // NEventRoom.OptionButtonClicked：「继续」类选项直接调 Chosen，其余经同步器
            if (opt.IsProceed) RunTask(opt.Chosen(), "EventOption.Chosen");
            else RunManager.Instance.EventSynchronizer.ChooseLocalOption(k);
            Settle("事件选项后");
        });
    }

    void DoRestSite(RestSiteRoom room)
    {
        var sync = RunManager.Instance.RestSiteSynchronizer;
        var opts = sync.GetLocalOptions();
        var me = Me;
        int k = -1;
        bool low = me.Creature.CurrentHp * 10 < me.Creature.MaxHp * 7;
        for (int i = 0; i < opts.Count && k < 0; i++)
            if (opts[i].IsEnabled && (low ? opts[i] is HealRestSiteOption : opts[i] is SmithRestSiteOption)) k = i;
        for (int i = 0; i < opts.Count && k < 0; i++)
            if (opts[i].IsEnabled) k = i;
        Log("rest", new JsonObject
        {
            ["options"] = new JsonArray(opts.Select(o => (JsonNode)$"{o.OptionId}{(o.IsEnabled ? "" : "(禁)")}").ToArray()),
            ["pick"] = k, ["hp"] = $"{me.Creature.CurrentHp}/{me.Creature.MaxHp}",
        });
        if (k >= 0)
        {
            bool ok = Time("休息处选项", () =>
            {
                Task<bool> t = sync.ChooseLocalOption(k);
                RunTask(t, "RestSiteSynchronizer.ChooseLocalOption");
                Settle("休息后");
                return t.Result;
            });
            Log("rest_done", new JsonObject { ["ok"] = ok, ["hp"] = $"{me.Creature.CurrentHp}/{me.Creature.MaxHp}", ["deck"] = DeckBrief() });
        }
        _roomDone.Add(room);
    }

    void DoShop(MerchantRoom room)
    {
        var inv = RunManager.Instance.MerchantSynchronizer.GetLocalInventory();
        var me = Me;
        // NMerchantCardRemoval：有遗物等禁止商店删牌时，进店即标记删牌已用（AlphaDefect ShopDecision 的做法）
        if (inv.CardRemovalEntry is { } cre && !MegaCrit.Sts2.Core.Hooks.Hook.ShouldAllowMerchantCardRemoval(me.RunState, me)) cre.SetUsed();
        JsonArray shelf = [];
        foreach (MerchantEntry e in inv.AllEntries)
            shelf.Add($"{EntryLabel(e)}:{e.Cost}{(e.IsStocked ? "" : "(空)")}");
        int goldBefore = me.Gold;
        // 策略：摸底买一张买得起的最便宜的牌（只为走一遍真实的购买代码）；冒烟按货架次序买第一件买得起的（牌、遗物、有空槽时的药水、删牌）
        MerchantEntry? buy = Policy.Smoke
            ? inv.AllEntries.FirstOrDefault(e => e.IsStocked && e.EnoughGold && (e is not MerchantPotionEntry || me.HasOpenPotionSlots))
            : inv.AllEntries.Where(e => e is MerchantCardEntry && e.IsStocked && e.EnoughGold).OrderBy(e => e.Cost).FirstOrDefault();
        bool? bought = null;
        string? buyLabel = buy == null ? null : $"{EntryLabel(buy)}:{buy.Cost}";
        if (buy != null)
        {
            bought = Time("商店购买", () =>
            {
                Task<bool> t = buy.OnTryPurchaseUnsynchronized(inv);
                RunTask(t, "MerchantEntry.OnTryPurchaseUnsynchronized");
                Settle("购买后");
                return t.Result;
            });
        }
        Log("shop", new JsonObject
        {
            ["shelf"] = shelf, ["buy"] = buyLabel, ["ok"] = bought,
            ["gold"] = $"{goldBefore}->{me.Gold}", ["deck"] = DeckBrief(), ["rng"] = RngCounters(),
        });
        _roomDone.Add(room);
    }

    static string EntryLabel(MerchantEntry e) => e switch
    {
        MerchantCardEntry c => "牌 " + (c.CreationResult?.Card?.Id.Entry ?? "?"),
        MerchantRelicEntry r => "遗物 " + (r.Model?.Id.Entry ?? "?"),
        MerchantPotionEntry p => "药水 " + (p.Model?.Id.Entry ?? "?"),
        MerchantCardRemovalEntry => "删牌",
        _ => e.GetType().Name,
    };

    void DoTreasure(TreasureRoom room)
    {
        Time("宝箱", () =>
        {
            RunTask(room.DoNormalRewards(), "TreasureRoom.DoNormalRewards");
            RunTask(room.DoExtraRewardsIfNeeded(), "TreasureRoom.DoExtraRewardsIfNeeded");
            Settle("开箱后");
            var sync = RunManager.Instance.TreasureRoomRelicSynchronizer;
            var relics = sync.CurrentRelics;
            Log("treasure", new JsonObject
            {
                ["relics"] = relics == null ? null : new JsonArray(relics.Select(r => (JsonNode)r.Id.Entry).ToArray()),
                ["gold"] = Me.Gold,
            });
            if (relics == null || relics.Count == 0)
            {
                if (relics != null) sync.CompleteWithNoRelics();
            }
            else
            {
                sync.PickRelicLocally(0);
                RunTask(RunManager.Instance.ProceedFromTerminalRewardsScreenAsync(), "Proceed（宝箱）");
            }
            Settle("宝箱后");
        });
        Log("treasure_done", new JsonObject { ["relics"] = new JsonArray(Me.Relics.Select(r => (JsonNode)r.Id.Entry).ToArray()) });
        _roomDone.Add(room);
    }

    void DoCombat()
    {
        var room = (CombatRoom)S.CurrentRoom!;
        JsonObject r = Combat.FightCurrent(this, room);
        Log("combat", r);
        Settle("战斗后");
    }

    // ---------------- 奖励 ----------------

    /// <summary>RewardsSet.testSelector：挂起，等驱动领（见 ResolvePendingRewardsIfAny）。</summary>
    static async Task OfferRewards(RewardsSet set)
    {
        RunShell shell = _active ?? throw new InvalidOperationException("没有活动的外壳");
        set.ThrowInTestIfRewardsNotTaken = false;
        T($"offer rewards {set.Rewards.Count}");
        var gate = new TaskCompletionSource();
        shell._pendingSet = set;
        shell._pendingGate = gate;
        await gate.Task;
        await shell.TakeRewards(set);
    }

    bool ResolvePendingRewardsIfAny()
    {
        if (_pendingGate == null) return false;
        var g = _pendingGate;
        _pendingGate = null;
        g.SetResult();
        Loop.DrainPending();
        return true;
    }

    /// <summary>按策略领奖励（照 AlphaDefect RewardsFlow.Select：逐个 RewardsSetSynchronizer.SelectLocalReward，与点奖励按钮等价）。</summary>
    async Task TakeRewards(RewardsSet set)
    {
        var sync = RunManager.Instance.RewardsSetSynchronizer;
        bool terminal = set.Room is CombatRoom;
        JsonArray offered = new(set.Rewards.Select(r => (JsonNode)RewardLabel(r)).ToArray());
        JsonArray taken = [];
        foreach (Reward r in set.Rewards.ToList())
        {
            if (r.SuccessfullySelected) continue;
            if (r is PotionReward && !set.Player.HasOpenPotionSlots) continue;
            if (r is CardReward && Policy.CardPickAt.TryGetValue(CardRewards, out int p0) && p0 < 0)
            {
                CardRewards++;
                taken.Add("跳过卡牌奖励");
                continue;
            }
            string label = RewardLabel(r);
            bool ok = await sync.SelectLocalReward(r);
            taken.Add($"{label}{(ok ? "" : "(失败)")}");
        }
        _pendingSet = null;
        if (terminal) { _terminalProceed = true; _terminalRoom = set.Room; }
        else if (!sync.IsRewardsSetCompleted(set)) sync.SkipLocalRewardsSet();
        Log("rewards", new JsonObject
        {
            ["terminal"] = terminal, ["offered"] = offered, ["taken"] = taken,
            ["hp"] = $"{Me.Creature.CurrentHp}/{Me.Creature.MaxHp}", ["gold"] = Me.Gold, ["rng"] = RngCounters(),
        });
    }

    static string RewardLabel(Reward r) => r switch
    {
        GoldReward g => $"金币 {g.Amount}",
        PotionReward p => "药水 " + p.Potion?.Id.Entry,
        RelicReward rr => "遗物 " + rr.Relic?.Id.Entry,
        CardReward cr => "卡牌奖励[" + string.Join(",", cr.Cards.Select(c => c.Id.Entry)) + "]",
        _ => r.GetType().Name,
    };

    /// <summary>局外（和开战期间）的选牌器：卡牌奖励按策略拿，其余选牌取前 max(min,1) 张。</summary>
    sealed class PolicySelector(RunShell shell) : ICardSelector
    {
        public Task<IEnumerable<CardModel>> GetSelectedCards(IEnumerable<CardModel> options, int minSelect, int maxSelect)
        {
            List<CardModel> list = options.ToList();
            int count = Math.Min(Math.Max(minSelect, Math.Min(1, maxSelect)), list.Count);
            shell.Log("card_select", new JsonObject
            {
                ["options"] = new JsonArray(list.Select(c => (JsonNode)c.Id.Entry).ToArray()), ["min"] = minSelect, ["max"] = maxSelect,
                ["picked"] = new JsonArray(list.Take(count).Select(c => (JsonNode)c.Id.Entry).ToArray()),
            });
            return Task.FromResult<IEnumerable<CardModel>>(list.Take(count).ToList());
        }

        public CardRewardSelection GetSelectedCardReward(IReadOnlyList<CardCreationResult> options, IReadOnlyList<CardRewardAlternative> alternatives)
        {
            int n = shell.CardRewards++;
            int pick = shell.Policy.CardPickAt.TryGetValue(n, out int p) ? p : 0;
            pick = Math.Clamp(pick, 0, Math.Max(0, options.Count - 1));
            shell.Log("card_reward", new JsonObject
            {
                ["n"] = n, ["cards"] = new JsonArray(options.Select(c => (JsonNode)$"{c.Card.Id.Entry}+{c.Card.CurrentUpgradeLevel}").ToArray()),
                ["alts"] = new JsonArray(alternatives.Select(a => (JsonNode)a.OptionId).ToArray()), ["pick"] = pick,
            });
            return new CardRewardSelection { card = options.Count > 0 ? options[pick].Card : null };
        }
    }

    // ---------------- 记录 ----------------

    public void Log(string kind, JsonObject o)
    {
        o["kind"] = kind;
        o["seq"] = Trace.Count;
        Trace.Add(o);
        T($"log {o.ToJsonString()}");
    }

    static readonly bool Tracing = Environment.GetEnvironmentVariable("LAPLACE_TRACE") == "1";

    /// <summary>逐步打点（段错误时托管栈会丢，最后一行就是崩在哪）。LAPLACE_TRACE=1 打开。</summary>
    public static void T(string s)
    {
        if (!Tracing) return;
        Console.WriteLine("[t] " + s);
        Console.Out.Flush();
    }

    static string? CurrentEventId()
    {
        try { return RunManager.Instance.DebugOnlyGetState()?.CurrentRoom is EventRoom ? RunManager.Instance.EventSynchronizer.GetLocalEvent()?.Id.Entry : null; }
        catch { return null; }
    }

    public static string DeckBrief() => string.Join(",", Me.Deck.Cards.Select(c => c.Id.Entry + (c.CurrentUpgradeLevel > 0 ? "+" : "")));

    /// <summary>各条随机数流的计数：跑局级 12 条 + 玩家级 4 条。</summary>
    public static JsonObject RngCounters()
    {
        var st = S;
        JsonObject run = new();
        foreach (RunRngType t in Enum.GetValues<RunRngType>()) run[t.ToString()] = st.Rng.GetRng(t).ToSerializable().counter;
        JsonObject pl = new();
        foreach (PlayerRngType t in Enum.GetValues<PlayerRngType>()) pl[t.ToString()] = Me.PlayerRng.GetRng(t).ToSerializable().counter;
        return new JsonObject { ["run"] = run, ["player"] = pl };
    }

    public static string Sha(string s) => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(s)))[..16];
}
