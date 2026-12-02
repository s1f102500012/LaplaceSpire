using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.Entities.RestSite;
using MegaCrit.Sts2.Core.Events.Custom.CrystalSphereEvent;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Models.Events;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Random;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.TestSupport;
using MegaCrit.Sts2.Core.Unlocks;

namespace OfflineSearchHarness;

/// <summary>外壳返回给调用方的结构化错误。</summary>
internal sealed class ShellError(string code, string message) : Exception(message)
{
    public string Code { get; } = code;
}

/// <summary>一个待处理的奖励组（RewardsSet.Offer 在测试模式下调 testSelector，外壳挂起它，按调用方的动作逐项领取）。</summary>
internal sealed class PendingRewards(RewardsSet set)
{
    public readonly RewardsSet Set = set;
    public readonly TaskCompletionSource Gate = new();
    public bool Terminal => Set.Room is CombatRoom;
    /// <summary>已经领掉（关联奖励组里领了其中一项）的关联奖励组。</summary>
    public readonly HashSet<Reward> LinkedDone = new(ReferenceEqualityComparer.Instance);
}

/// <summary>合法动作：稳定的语义键 + 种类 + 目标引用（给调用方看的字段）+ 执行函数。</summary>
internal sealed class ShellAction(string key, string kind, JsonObject info, Action run)
{
    public readonly string Key = key;
    public readonly string Kind = kind;
    public readonly JsonObject Info = info;
    public readonly Action Run = run;
}

/// <summary>
/// 一局的驱动：用真游戏代码推进，所有续延都在 <see cref="MainLoopContext"/> 上同步泵。
/// 局外的每个选择点（地图、事件、休息处、商店、宝箱、奖励、卡牌奖励、选牌、三选一卡包、Crystal Sphere）都是挂起的决策点，
/// 由调用方用 step 给出动作；战斗停在「待解战斗」，由 solve_combat 交给进程内求解器并回放。
/// </summary>
internal sealed partial class ShellDriver : IDisposable
{
    public readonly MainLoopContext Loop;
    public readonly ShellHost Host;
    ShellUiFlows? _ui;
    static ShellDriver? _active;

    // ---- 这一局的设定 ----
    public string RunId = "";
    public string Character = "";
    public string Seed = "";
    public int Ascension;
    public GameMode Mode = GameMode.Standard;
    public bool InProgress;
    public int StepNo;
    public int CombatNo;
    public string? AbortReason;
    public string? AbortCategory;
    public bool GameOverHandled;
    public JsonObject? EndInfo;

    // ---- 奖励组（栈：领一个奖励可能再开一个奖励组） ----
    readonly List<PendingRewards> _rewards = [];

    // ---- 房间内的进度（按房间对象记） ----
    readonly HashSet<AbstractRoom> _shopLeft = new(ReferenceEqualityComparer.Instance);
    readonly HashSet<AbstractRoom> _restLeft = new(ReferenceEqualityComparer.Instance);
    readonly HashSet<AbstractRoom> _restChosen = new(ReferenceEqualityComparer.Instance);
    readonly Dictionary<AbstractRoom, int> _treasurePhase = new(ReferenceEqualityComparer.Instance);
    readonly HashSet<EventModel> _fakeMerchantLeft = new(ReferenceEqualityComparer.Instance);

    // ---- 进房快照与房内动作（peek 用：恢复进房快照再重放房内动作，回到当前状态） ----
    public RunSnapshot? EntrySnapshot;
    public readonly List<string> RoomActions = [];
    public bool RoomHadCombat;
    public bool Replaying;
    internal static bool CaptureEntry;

    /// <summary>各类操作的计时汇总（次数、总毫秒）。只留汇总不留逐次列表：束搜索 / 续跑的进程长期只 restore 不 reset，逐次列表会一直长。</summary>
    public readonly Dictionary<string, (int N, double Total)> Timings = new(StringComparer.Ordinal);

    // ---- 开过战的战斗（CombatManager.CombatBegan / CombatEnded 记下）：判断「进了战斗房却没开战」用 ----
    readonly HashSet<CombatState> _combatBegan = new(ReferenceEqualityComparer.Instance);

    /// <summary>
    /// 进程里的战斗管理器坏了（上一场的回合循环没结束、进了战斗房没开战）：这一局一律中止，恢复快照也不解除，直到下一次 reset
    /// （reset 时重新检查回合循环）。类别 combat_not_started / stale_turn_loop。
    /// </summary>
    public (string Category, string Reason)? Fatal;

    public ShellDriver(MainLoopContext loop, ShellHost host)
    {
        Loop = loop;
        Host = host;
        RewardsSet.testSelector = OfferRewards;
        _active = this;
        CombatManager.Instance.CombatBegan += OnCombatBegan;
        CombatManager.Instance.CombatEnded += OnCombatEnded;
    }

    void OnCombatBegan(CombatState s) => _combatBegan.Add(s);
    void OnCombatEnded(CombatRoom r) => _combatBegan.Add(r.CombatState);

    public void Dispose()
    {
        CombatManager.Instance.CombatBegan -= OnCombatBegan;
        CombatManager.Instance.CombatEnded -= OnCombatEnded;
        _ui?.Dispose();
        _ui = null;
        if (RewardsSet.testSelector == OfferRewards) RewardsSet.testSelector = null;
        if (_active == this) _active = null;
    }

    public static RunState S => RunManager.Instance.DebugOnlyGetState() ?? throw new ShellError("no_run", "没有进行中的跑局");
    public static Player Me => S.Players[0];

    public void Time(string key, Action f)
    {
        Stopwatch sw = Stopwatch.StartNew();
        try { f(); }
        finally
        {
            Timings.TryGetValue(key, out (int N, double Total) t);
            Timings[key] = (t.N + 1, t.Total + sw.Elapsed.TotalMilliseconds);
        }
    }

    // =====================================================================
    // 开局与清理
    // =====================================================================

    public void CleanUpRun()
    {
        _ui?.Dispose();
        _ui = null;
        try
        {
            // 与恢复快照同理：先把挂起的决策点以「不选」收尾，不让等着它们的旧任务（含战斗回合循环）跨 reset 挂着
            AbandonPendingDecisions();
            if (RunManager.Instance.IsInProgress) RunManager.Instance.CleanUp(graceful: false);
            else if (CombatManager.Instance.IsInProgress) CombatManager.Instance.Reset(graceful: false);
            Loop.DrainPending();
        }
        catch (Exception ex) { Console.Error.WriteLine($"[shell] 清理整局时出错：{ex.GetType().Name}: {ex.Message}"); }
        ShellDecisions.Reset();
        ShellScreens.ForgetOptions();
        _rewards.Clear();
        _shopLeft.Clear();
        _restLeft.Clear();
        _restChosen.Clear();
        _treasurePhase.Clear();
        _fakeMerchantLeft.Clear();
        EntrySnapshot = null;
        RoomActions.Clear();
        RoomHadCombat = false;
        _combatBegan.Clear();
        InProgress = false;
    }

    /// <summary>
    /// 上一场战斗的回合循环（CombatManager._turnLoopTask）必须已经结束：没结束时下一场战斗的 RunTurnLoopAfter 会先等它
    /// （WaitForPreviousTurnLoopToFinish，真实时间 10 s），外壳看到的就是「进了战斗房却不开战」（event-sweep 第 3.3 节）。
    /// 在恢复快照 / reset 拆掉旧局面之后调用；最多再泵 1 s 让被取消的循环退出，仍没结束就记为 Fatal（stale_turn_loop）。
    /// </summary>
    public void CheckTurnLoopDead(string where)
    {
        Task? tl = CombatManager.Instance.DebugOnlyCurrentTurnLoopTask;
        if (tl == null || tl.IsCompleted) return;
        DateTime until = DateTime.UtcNow.AddSeconds(1);
        while (!tl.IsCompleted && DateTime.UtcNow < until)
            if (Loop.DrainPending() == 0) Loop.PumpOnce(1);
        if (tl.IsCompleted) return;
        Fatal ??= ("stale_turn_loop", $"{where} 拆掉旧局面之后，上一场战斗的回合循环仍未结束（任务状态 {tl.Status}）：之后的战斗房不会开战");
    }

    /// <summary>
    /// 当前房间是没有预先结束的战斗房，却既不在战斗中、也没开过战（没有 CombatBegan / CombatEnded），也没有挂起的决策点、整局也没结束：
    /// 「进了战斗房却没开战」。返回说明，否则 null。
    /// </summary>
    string? UnstartedCombatRoom()
    {
        RunState? st = RunManager.Instance.DebugOnlyGetState();
        if (st?.CurrentRoom is not CombatRoom cr || cr.IsPreFinished) return null;
        if (CombatManager.Instance.IsInProgress || _combatBegan.Contains(cr.CombatState)) return null;
        if (DecisionPending() || RunEnded()) return null;
        Task? tl = CombatManager.Instance.DebugOnlyCurrentTurnLoopTask;
        return $"进了战斗房（{cr.RoomType} {cr.Encounter.Id.Entry}，第 {st.TotalFloor} 层）却没有开战；回合循环任务 {(tl == null ? "无" : tl.Status.ToString())}；{Describe()}";
    }

    public void AttachRunHooks()
    {
        _ui?.Dispose();
        _ui = new ShellUiFlows();
    }

    public void DetachRunHooks()
    {
        _ui?.Dispose();
        _ui = null;
    }

    /// <summary>
    /// 按游戏单人开局流程建局（StartRunLobby.BeginRunLocally 的选幕 + NGame.StartNewSingleplayerRun），全解锁，进入第一幕。
    /// 选幕与首领替换走正式分支（ShellFidelityPatches 关测试模式；进度里全部幕已发现 = 全解锁）。
    /// 恐惧模式：GameMode.Dread（RunState.CreateForNewRun 会加 DreadRunModel），进阶固定 10（StartRunLobby.SetGameMode）。
    /// </summary>
    public void Reset(string characterId, string seed, int ascension, GameMode mode, string runId)
    {
        CleanUpRun();
        Fatal = null;
        ShellWinCapture.BeforeKill = null;
        CheckTurnLoopDead("reset");
        ShellHost.RestoreBootProgress();
        RunId = runId;
        Character = characterId;
        Seed = seed;
        Mode = mode;
        Ascension = mode == GameMode.Dread ? 10 : ascension;
        StepNo = 0;
        CombatNo = 0;
        AbortReason = null;
        AbortCategory = null;
        GameOverHandled = false;
        EndInfo = null;
        DebugUsed = false;
        Timings.Clear();
        CharacterModel character = ModelDb.AllCharacters.FirstOrDefault(c => c.Id.Entry == characterId)
            ?? throw new ShellError("bad_request", $"没有角色 {characterId}；可选：{string.Join(",", ModelDb.AllCharacters.Select(c => c.Id.Entry))}");
        Time("开局", () =>
        {
            Rng actRng = new(StringHelper.GetDeterministicHashCode(seed), "act_selection");
            List<ActModel> acts = ActModel.GetRandomList(actRng, UnlockState.all, isMultiplayer: false).ToList();
            Player player = Player.CreateForNewRun(character, UnlockState.all, 1uL);
            RunState state = RunState.CreateForNewRun(new[] { player }, acts.Select(a => a.ToMutable()).ToList(),
                Array.Empty<ModifierModel>(), mode, isCustom: false, Ascension, seed);
            RunManager.Instance.SetUpNewSingleplayer(state, shouldSave: false);
            RunTask(RunManager.Instance.FinalizeStartingRelics(), "FinalizeStartingRelics");
            RunManager.Instance.Launch();
            AttachRunHooks();
            InProgress = true;
            CaptureEntry = true;
            try { Pump(RunManager.Instance.EnterAct(0, doTransition: false), "EnterAct(0)"); }
            finally { CaptureEntry = false; }
        });
        AfterAction();
    }

    // =====================================================================
    // 泵
    // =====================================================================

    void RunTask(Task t, string label, double timeoutS = 60)
    {
        DateTime deadline = DateTime.UtcNow.AddSeconds(timeoutS);
        while (!t.IsCompleted)
        {
            if (Loop.DrainPending() == 0)
            {
                if (t.IsCompleted) break;
                if (DateTime.UtcNow > deadline) throw new ShellError("stuck", $"{label} 在 {timeoutS}s 内没有完成：{Describe()}");
                Loop.PumpOnce(1);
            }
        }
        Loop.DrainPending();
        t.GetAwaiter().GetResult();
    }

    static bool ExecutorIdle()
    {
        ActionExecutor? ex = RunManager.Instance.ActionExecutor;
        return ex == null || (!ex.IsRunning && ex.FinishedExecutingActions().IsCompleted);
    }

    /// <summary>战斗停在玩家第 1 回合（或之后）可操作的安全边界（同 RealCombatDriver 的判定）。</summary>
    public static bool CombatPlayable()
    {
        CombatManager cm = CombatManager.Instance;
        CombatState? cs = cm.DebugOnlyGetState();
        if (!cm.IsInProgress || cs == null || cm.IsOverOrEnding) return false;
        Player? me = cs.Players.FirstOrDefault();
        return cs.CurrentSide == CombatSide.Player && me?.PlayerCombatState is { Phase: PlayerTurnPhase.Play }
            && !cm.PlayerActionsDisabled && ExecutorIdle();
    }

    bool DecisionPending() => ShellDecisions.AnyPending || _rewards.Count > 0;

    static bool RunEnded()
    {
        RunState? st = RunManager.Instance.DebugOnlyGetState();
        return st == null || st.IsGameOver || RunManager.Instance.HasRunEnded || (st.Players.Count > 0 && st.Players[0].Creature.IsDead);
    }

    /// <summary>
    /// 把续延泵到「需要调用方做决定」为止：有挂起的决策点、或战斗到了可操作的边界、或一切静默（任务完成、队列空、动作执行器空闲、不在换房间）、
    /// 或整局结束。不设固定的静默等待：队列为空且条件满足就返回；条件不满足时才最多等 1 ms 让线程池的续延投递回来。
    /// </summary>
    public void Pump(Task? t, string label, double timeoutS = 60)
    {
        DateTime deadline = DateTime.UtcNow.AddSeconds(timeoutS);
        DateTime? unstartedGrace = null;
        while (true)
        {
            int n = Loop.DrainPending();
            if (t is { IsFaulted: true }) t.GetAwaiter().GetResult();
            if (n > 0) continue;
            bool done = t == null || t.IsCompleted;
            if (DecisionPending() || RunEnded())
            {
                if (Loop.DrainPending() == 0) return;
                continue;
            }
            bool quiet = done && !RunManager.Instance.IsChangingRooms
                && (CombatManager.Instance.IsInProgress ? CombatPlayable() : ExecutorIdle());
            if (quiet)
            {
                // 进了战斗房却还没开战：正常开战在同一次泵里就到了，这里最多再等 2 s（不等满上一场回合循环的 10 s），
                // 仍没开战就返回，由 AfterAction 中止（combat_not_started）
                if (UnstartedCombatRoom() != null)
                {
                    unstartedGrace ??= DateTime.UtcNow.AddSeconds(2);
                    if (DateTime.UtcNow < unstartedGrace) { Loop.PumpOnce(1); continue; }
                }
                if (Loop.DrainPending() == 0) return;
                continue;
            }
            if (DateTime.UtcNow > deadline) throw new ShellError("stuck", $"{label} 在 {timeoutS}s 内没有到决策点：{Describe()}");
            Loop.PumpOnce(1);
        }
    }

    public string Describe()
    {
        RunState? st = RunManager.Instance.DebugOnlyGetState();
        ActionExecutor? ex = RunManager.Instance.ActionExecutor;
        return $"room={st?.CurrentRoom?.GetType().Name} changing={RunManager.Instance.IsChangingRooms} combat={CombatManager.Instance.IsInProgress} " +
            $"ending={CombatManager.Instance.IsEnding} exec_running={ex?.IsRunning} exec_paused={ex?.IsPaused} " +
            $"current_action={ex?.CurrentlyRunningAction?.GetType().Name} rewards={_rewards.Count} decisions={ShellDecisions.AnyPending} pumped={Loop.PumpedCallbacks}";
    }

    // =====================================================================
    // 奖励组
    // =====================================================================

    /// <summary>RewardsSet.testSelector：挂起，等调用方逐项领取（与 NRewardsScreen 一样，展示时对每项调 MarkContentAsSeen）。</summary>
    static async Task OfferRewards(RewardsSet set)
    {
        ShellDriver d = _active ?? throw new InvalidOperationException("没有活动的外壳");
        set.ThrowInTestIfRewardsNotTaken = false;
        foreach (Reward r in set.Rewards) r.MarkContentAsSeen();
        PendingRewards p = new(set);
        d._rewards.Add(p);
        await p.Gate.Task;
    }

    PendingRewards? TopRewards => _rewards.Count > 0 ? _rewards[^1] : null;

    void CloseRewards(PendingRewards p)
    {
        _rewards.Remove(p);
        p.Gate.TrySetResult();
    }

    /// <summary>领完一项之后：非终结组全部领完时界面自动关闭（NRewardsScreen.UpdateScreenState 里 NOverlayStack.Remove）。</summary>
    void AfterRewardTaken(PendingRewards p)
    {
        if (!_rewards.Contains(p)) return;
        if (!p.Terminal && RunManager.Instance.RewardsSetSynchronizer.IsRewardsSetCompleted(p.Set))
        {
            CloseRewards(p);
            Pump(null, "奖励组自动关闭后");
        }
    }

    /// <summary>NRewardsScreen.OnProceedButtonPressed 的分支（首领 / 双首领第一只 / 普通），非终结组是 SkipLocalRewardsSet。</summary>
    void ProceedRewards(PendingRewards p)
    {
        CloseRewards(p);
        Pump(null, "奖励界面关闭后");
        if (p.Terminal)
        {
            RunState st = S;
            bool firstOfDouble = st.Map.SecondBossMapPoint != null && st.CurrentMapPoint == st.Map.BossMapPoint;
            bool bossDone = (st.CurrentRoom?.RoomType == RoomType.Boss || (st.CurrentRoom?.IsVictoryRoom ?? false))
                && st.CurrentMapPoint == (st.Map.SecondBossMapPoint ?? st.Map.BossMapPoint);
            if (firstOfDouble) Pump(RunManager.Instance.ProceedFromTerminalRewardsScreenAsync(), "Proceed（双首领第一只）");
            else if (bossDone)
            {
                RunManager.Instance.ActChangeSynchronizer.SetLocalPlayerReady();
                Pump(null, "换幕");
            }
            else Pump(RunManager.Instance.ProceedFromTerminalRewardsScreenAsync(), "ProceedFromTerminalRewardsScreen");
        }
        else
        {
            if (!RunManager.Instance.RewardsSetSynchronizer.IsRewardsSetCompleted(p.Set)) RunManager.Instance.RewardsSetSynchronizer.SkipLocalRewardsSet();
            Pump(null, "跳过奖励组后");
        }
    }

    // =====================================================================
    // 界面识别
    // =====================================================================

    public string Screen()
    {
        if (!InProgress) return "none";
        if (AbortReason != null) return "aborted";
        if (RunEnded()) return "game_over";
        if (ShellDecisions.CardReward != null) return "card_reward";
        if (ShellDecisions.CardSelect != null) return "card_select";
        if (ShellDecisions.Bundle != null) return "choose_bundle";
        if (ShellDecisions.Crystal is { IsFinished: false }) return "crystal_sphere";
        if (_rewards.Count > 0) return "rewards";
        if (CombatManager.Instance.IsInProgress) return "combat";
        RunState st = S;
        switch (st.CurrentRoom)
        {
            case EventRoom:
                EventModel? ev = RunManager.Instance.EventSynchronizer.GetLocalEvent();
                // 假商人没有事件选项（GenerateInitialOptions 为空），SetEventState 在开场就把它标成 IsFinished；
                // 正式游戏里货架界面（NFakeMerchant）照样显示、要按「继续」才离开。所以不看 IsFinished，只看是否已离开（扔污秽药水开战不支持）。
                if (ev is FakeMerchant fm && !_fakeMerchantLeft.Contains(fm) && !fm.StartedFight) return "fake_merchant";
                if (ev is { IsFinished: false }) return "event";
                break;
            case RestSiteRoom r when !_restLeft.Contains(r):
                return "rest_site";
            case MerchantRoom m when !_shopLeft.Contains(m):
                return "shop";
            case TreasureRoom t when _treasurePhase.GetValueOrDefault(t) < 2:
                return "treasure";
        }
        return "map";
    }

    /// <summary>每个动作之后：整局结束补调 OnEnded；站到地图边界时把当前房间「离开」（见 EnsureRoomExited）。</summary>
    public void AfterAction()
    {
        if (!InProgress) return;
        if (Fatal is { } f && AbortReason == null) Abort(f.Category, f.Reason);
        if (AbortReason != null) return;
        if (RunEnded())
        {
            HandleGameOver();
            return;
        }
        // 进了战斗房却没开战：明确中止，不能当成房间已处理完回到地图（之前「试走后不再打战斗」就是这样悄悄污染结果的）
        if (UnstartedCombatRoom() is string why)
        {
            Fatal = ("combat_not_started", why);
            Abort("combat_not_started", why);
            return;
        }
        if (Screen() == "map") EnsureRoomExited();
    }

    /// <summary>
    /// 站到地图边界时，立刻按官方路径离开当前房间：LoadIntoLatestMapCoord(new MapRoom())——它走 EnterMapPointInternal：
    /// ExitCurrentRooms（未领奖励的 OnSkipped、各房间的 Exit 副作用：商店写本层历史、事件清理、休息处与宝箱的离开钩子），
    /// 然后站进一个不建新房的 MapRoom。快照恢复走的是完全相同的调用，所以「快照 → 恢复」与「不存取」之后的局面逐字一致；
    /// 也因此地图界面始终是合法的快照点（约定第 3.3 节的坑：快照必须在离开房间之后）。
    /// 与正式游戏的差别：离开房间的时刻从「投票进下一格时」提前到「当前房间处理完时」，中间只隔地图投票；
    /// 正式流程在离开前先把 ActFloor 设成下一格的行号，这里离开时 ActFloor 仍是当前格（见文档「已知边界」）。
    /// </summary>
    void EnsureRoomExited()
    {
        RunState st = S;
        if (st.CurrentRoom is MapRoom || st.VisitedMapCoords.Count == 0) return;
        Time("离开房间", () => Pump(RunManager.Instance.LoadIntoLatestMapCoord(new MapRoom()), "离开房间"));
        RoomActions.Clear();
        EntrySnapshot = null;
        RoomHadCombat = false;
    }

    void HandleGameOver()
    {
        if (GameOverHandled) return;
        GameOverHandled = true;
        RunState st = S;
        bool victory = RunManager.Instance.HasRunEnded && (st.CurrentRoom?.IsVictoryRoom ?? false);
        JsonObject info = new()
        {
            ["victory"] = victory, ["act"] = st.CurrentActIndex + 1, ["floor"] = st.TotalFloor, ["actFloor"] = st.ActFloor,
            ["room"] = st.CurrentRoom?.GetType().Name, ["hp"] = Me.Creature.CurrentHp, ["maxHp"] = Me.Creature.MaxHp,
        };
        // 通关：WinRun 在 OnEnded 之后把玩家杀死（GuaranteeKillAllPlayers），活的生命恒为 0。hp / maxHp 改用被杀之前那一刻的值，
        // 原值另记 hpAfterWinRun（ShellWinCapture）
        if (victory && ShellWinCapture.BeforeKill is { } bk)
        {
            info["hp"] = bk.Hp;
            info["maxHp"] = bk.MaxHp;
            info["hpAfterWinRun"] = Me.Creature.CurrentHp;
            info["hpSource"] = "before_win_run_kill";
        }
        if (!victory)
        {
            info["deathRoomType"] = st.CurrentRoom?.RoomType.ToString();
            info["deathEncounter"] = (st.CurrentRoom as CombatRoom)?.Encounter.Id.Entry;
            info["deathEvent"] = st.CurrentRoom is EventRoom ? RunManager.Instance.EventSynchronizer.GetLocalEvent()?.Id.Entry
                : st.BaseRoom is EventRoom ? RunManager.Instance.EventSynchronizer.GetLocalEvent()?.Id.Entry : null;
            // 测试模式下 CreatureCmd.Kill 的死亡分支不调 RunManager.OnEnded（正式游戏会调，审计 C7）。照正式游戏补调一次：
            // ShouldSave 为假时它只做 ToSave 与「败给的敌人」图鉴标记（内存里），写盘段全部跳过；写盘入口另有 ShellWriteGuard 兜底。
            if (!RunManager.Instance.HasRunEnded && !RunManager.Instance.ShouldSave)
            {
                try
                {
                    var r = RunManager.Instance.OnEnded(isVictory: false);
                    info["onEndedCalledByShell"] = true;
                    info["onEndedSuccess"] = r.success;
                }
                catch (Exception ex) { info["onEndedError"] = $"{ex.GetType().Name}: {ex.Message}"; }
            }
        }
        EndInfo = info;
    }

    public void Abort(string category, string reason)
    {
        AbortCategory = category;
        AbortReason = reason;
        EndInfo ??= new JsonObject();
        EndInfo["aborted"] = true;
        EndInfo["abortCategory"] = category;
        EndInfo["abortReason"] = reason;
    }

    // =====================================================================
    // 合法动作
    // =====================================================================

    static JsonObject J(params (string k, JsonNode? v)[] kv)
    {
        JsonObject o = new();
        foreach ((string k, JsonNode? v) in kv) o[k] = v;
        return o;
    }

    public List<ShellAction> LegalActions()
    {
        List<ShellAction> a = [];
        switch (Screen())
        {
            case "map": MapActions(a); break;
            case "event": EventActions(a); break;
            case "fake_merchant": FakeMerchantActions(a); break;
            case "rest_site": RestActions(a); break;
            case "shop": ShopActions(a); break;
            case "treasure": TreasureActions(a); break;
            case "rewards": RewardActions(a); break;
            case "card_reward": CardRewardActions(a); break;
            case "card_select": CardSelectActions(a); break;
            case "choose_bundle": BundleActions(a); break;
            case "crystal_sphere": CrystalActions(a); break;
        }
        return a;
    }

    public static string PointLabel(MapPoint p) => $"{p.coord.col},{p.coord.row}";

    void MapActions(List<ShellAction> a)
    {
        RunState st = S;
        // Hook.ShouldProceedToNextMapPoint 只由界面执行（审计 U5）：为假时不许投票。v0.114.0 没有任何实现覆盖它。
        if (!MegaCrit.Sts2.Core.Hooks.Hook.ShouldProceedToNextMapPoint(st)) return;
        foreach (MapPoint p in ShellMap.Travelable(st).OrderBy(p => p.coord.col))
        {
            MapPoint dest = p;
            a.Add(new ShellAction($"map:{PointLabel(p)}", "map", J(("col", p.coord.col), ("row", p.coord.row), ("pointType", p.PointType.ToString())),
                () => DoMapMove(dest)));
        }
    }

    void DoMapMove(MapPoint dest)
    {
        RunState st = S;
        AbstractRoom? before = st.CurrentRoom;
        RoomActions.Clear();
        EntrySnapshot = null;
        RoomHadCombat = false;
        Time("走地图进房间", () =>
        {
            MapVote vote = new() { coord = dest.coord, mapGenerationCount = RunManager.Instance.MapSelectionSynchronizer.MapGenerationCount };
            CaptureEntry = true;
            try
            {
                RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new VoteForMapCoordAction(Me, st.MapLocation, vote));
                DateTime deadline = DateTime.UtcNow.AddSeconds(30);
                while (ReferenceEquals(S.CurrentRoom, before) || RunManager.Instance.IsChangingRooms)
                {
                    if (Loop.DrainPending() == 0)
                    {
                        if (DecisionPending() || RunEnded()) break;
                        if (DateTime.UtcNow > deadline) throw new ShellError("stuck", $"投票后 30s 没有进房间：{Describe()}");
                        Loop.PumpOnce(1);
                    }
                }
                Pump(null, "进房间后");
            }
            finally { CaptureEntry = false; }
        });
    }

    /// <summary>不出现在合法动作里的事件选项（正式游戏里是「放弃本局」的确认弹窗之类，外壳不支持）。</summary>
    static bool UnsupportedEventOption(EventModel ev, MegaCrit.Sts2.Core.Events.EventOption o)
        => ev is Trial && o.TextKey == "TRIAL.pages.REJECT.options.DOUBLE_DOWN";

    void EventActions(List<ShellAction> a)
    {
        EventModel ev = RunManager.Instance.EventSynchronizer.GetLocalEvent()!;
        var opts = ev.CurrentOptions;
        for (int i = 0; i < opts.Count; i++)
        {
            var o = opts[i];
            if (o.IsLocked || UnsupportedEventOption(ev, o)) continue;
            int k = i;
            a.Add(new ShellAction($"event:{k}:{o.TextKey}", "event", J(("event", ev.Id.Entry), ("option", k), ("textKey", o.TextKey), ("proceed", o.IsProceed)),
                () => Time("事件选项", () =>
                {
                    // NEventRoom.OptionButtonClicked：「继续」类选项直接调 Chosen，其余经同步器
                    if (o.IsProceed) Pump(o.Chosen(), "EventOption.Chosen");
                    else
                    {
                        RunManager.Instance.EventSynchronizer.ChooseLocalOption(k);
                        Pump(null, "事件选项后");
                    }
                })));
        }
    }

    void FakeMerchantActions(List<ShellAction> a)
    {
        FakeMerchant fm = (FakeMerchant)RunManager.Instance.EventSynchronizer.GetLocalEvent()!;
        MerchantInventory inv = fm.Inventory;
        int i = 0;
        foreach (MerchantEntry e in inv.AllEntries)
        {
            int idx = i++;
            if (!e.IsStocked || !e.EnoughGold) continue;
            MerchantEntry entry = e;
            a.Add(new ShellAction($"fake_merchant:buy:{idx}:{EntryId(e)}", "fake_merchant_buy", J(("entry", idx), ("item", EntryId(e)), ("cost", e.Cost)),
                () => Time("商店购买", () => Pump(entry.OnTryPurchaseUnsynchronized(inv), "FakeMerchant 购买"))));
        }
        // 离开（NFakeMerchant 的继续按钮 → RunManager.Proceed，只开地图）；离开房间时 EventRoom.Exit 做事件清理
        a.Add(new ShellAction("fake_merchant:leave", "fake_merchant_leave", new JsonObject(), () => { _fakeMerchantLeft.Add(fm); }));
    }

    void RestActions(List<ShellAction> a)
    {
        RestSiteRoom room = (RestSiteRoom)S.CurrentRoom!;
        RestSiteSynchronizer sync = RunManager.Instance.RestSiteSynchronizer;
        IReadOnlyList<RestSiteOption> opts = sync.GetLocalOptions();
        bool anyEnabled = false;
        for (int i = 0; i < opts.Count; i++)
        {
            if (!opts[i].IsEnabled) continue;
            anyEnabled = true;
            int k = i;
            string id = opts[i].OptionId;
            a.Add(new ShellAction($"rest:{k}:{id}", "rest", J(("option", k), ("optionId", id)), () => Time("休息处选项", () =>
            {
                Task<bool> t = sync.ChooseLocalOption(k);
                Pump(t, "RestSiteSynchronizer.ChooseLocalOption");
                if (t.IsCompletedSuccessfully && t.Result) _restChosen.Add(room);
            })));
        }
        // 正式界面：选过一个（成功）之后才出现「继续」；所有选项都不可选时也允许离开（否则卡死）
        if (_restChosen.Contains(room) || !anyEnabled)
            a.Add(new ShellAction("rest:leave", "rest_leave", new JsonObject(), () => _restLeft.Add(room)));
    }

    static string EntryId(MerchantEntry e) => e switch
    {
        MerchantCardEntry c => c.CreationResult?.Card?.Id.Entry ?? "?",
        MerchantRelicEntry r => r.Model?.Id.Entry ?? "?",
        MerchantPotionEntry p => p.Model?.Id.Entry ?? "?",
        MerchantCardRemovalEntry => "CARD_REMOVAL",
        _ => e.GetType().Name,
    };

    void ShopActions(List<ShellAction> a)
    {
        MerchantRoom room = (MerchantRoom)S.CurrentRoom!;
        MerchantInventory inv = RunManager.Instance.MerchantSynchronizer.GetLocalInventory();
        Player me = Me;
        int i = 0;
        foreach (MerchantEntry e in inv.AllEntries)
        {
            int idx = i++;
            if (!e.IsStocked || !e.EnoughGold) continue;
            if (e is MerchantPotionEntry && !me.HasOpenPotionSlots) continue;
            if (e is MerchantCardRemovalEntry && !MegaCrit.Sts2.Core.Hooks.Hook.ShouldAllowMerchantCardRemoval(me.RunState, me)) continue;
            MerchantEntry entry = e;
            string kind = e switch { MerchantCardEntry => "card", MerchantRelicEntry => "relic", MerchantPotionEntry => "potion", MerchantCardRemovalEntry => "card_removal", _ => "other" };
            a.Add(new ShellAction($"shop:buy:{idx}:{EntryId(e)}", "shop_buy", J(("entry", idx), ("entryKind", kind), ("item", EntryId(e)), ("cost", e.Cost)),
                () => Time("商店购买", () => Pump(entry.OnTryPurchaseUnsynchronized(inv), "MerchantEntry.OnTryPurchaseUnsynchronized"))));
        }
        a.Add(new ShellAction("shop:leave", "shop_leave", new JsonObject(), () => _shopLeft.Add(room)));
    }

    void TreasureActions(List<ShellAction> a)
    {
        TreasureRoom room = (TreasureRoom)S.CurrentRoom!;
        int phase = _treasurePhase.GetValueOrDefault(room);
        TreasureRoomRelicSynchronizer sync = RunManager.Instance.TreasureRoomRelicSynchronizer;
        if (phase == 0)
        {
            // NTreasureRoom.OpenChest：先发金币（DoNormalRewards），再发额外奖励（可能弹奖励界面），然后进选遗物
            a.Add(new ShellAction("treasure:open", "treasure_open", new JsonObject(), () => Time("宝箱", () =>
            {
                _treasurePhase[room] = 1;
                Task t = OpenChest(room);
                Pump(t, "开宝箱");
            })));
            return;
        }
        var relics = sync.CurrentRelics;
        if (relics != null)
            for (int i = 0; i < relics.Count; i++)
            {
                int k = i;
                a.Add(new ShellAction($"treasure:pick:{k}:{relics[i].Id.Entry}", "treasure_pick", J(("index", k), ("relic", relics[i].Id.Entry)), () => Time("宝箱", () =>
                {
                    sync.PickRelicLocally(k);
                    Pump(null, "选宝箱遗物");
                    _treasurePhase[room] = 2;
                    Pump(RunManager.Instance.ProceedFromTerminalRewardsScreenAsync(), "Proceed（宝箱）");
                })));
            }
        // 跳过遗物（单人 2.5 秒后出现的「跳过」= SkipRelicLocally + Proceed）；没有遗物时就是「继续」
        a.Add(new ShellAction(relics is { Count: > 0 } ? "treasure:skip" : "treasure:leave", "treasure_skip", new JsonObject(), () => Time("宝箱", () =>
        {
            if (relics is { Count: > 0 }) { sync.SkipRelicLocally(); Pump(null, "跳过宝箱遗物"); }
            _treasurePhase[room] = 2;
            Pump(RunManager.Instance.ProceedFromTerminalRewardsScreenAsync(), "Proceed（宝箱）");
        })));
    }

    async Task OpenChest(TreasureRoom room)
    {
        await room.DoNormalRewards();
        await room.DoExtraRewardsIfNeeded();
        var sync = RunManager.Instance.TreasureRoomRelicSynchronizer;
        if (sync.CurrentRelics is { Count: 0 }) sync.CompleteWithNoRelics();
    }

    public static string RewardKind(Reward r) => r switch
    {
        GoldReward => "gold",
        PotionReward => "potion",
        RelicReward => "relic",
        CardReward => "card",
        SpecialCardReward => "special_card",
        CardRemovalReward => "card_removal",
        CardUpgradeReward => "card_upgrade",
        LinkedRewardSet => "linked",
        _ => r.GetType().Name,
    };

    void RewardActions(List<ShellAction> a)
    {
        PendingRewards p = TopRewards!;
        RewardsSetSynchronizer sync = RunManager.Instance.RewardsSetSynchronizer;
        Player me = Me;
        bool anyLeft = false;
        bool potionBlocked = false;
        List<Reward> list = p.Set.Rewards.ToList();
        for (int i = 0; i < list.Count; i++)
        {
            Reward r = list[i];
            if (r.SuccessfullySelected || p.LinkedDone.Contains(r)) continue;
            anyLeft = true;
            if (r is LinkedRewardSet linked)
            {
                List<Reward> kids = linked.Rewards.ToList();
                for (int j = 0; j < kids.Count; j++)
                {
                    Reward kid = kids[j];
                    if (kid is PotionReward && !me.HasOpenPotionSlots) { potionBlocked = true; continue; }
                    int ii = i, jj = j;
                    a.Add(new ShellAction($"reward:take:{ii}.{jj}:{RewardKind(kid)}", "reward_take", J(("index", ii), ("linkedIndex", jj), ("rewardKind", RewardKind(kid))),
                        () => Time("领奖励", () =>
                        {
                            Task<bool> t = sync.SelectLocalReward(kid);
                            Pump(t, "领关联奖励");
                            if (t.IsCompletedSuccessfully && t.Result)
                            {
                                linked.OnSkipped();
                                p.LinkedDone.Add(linked);
                            }
                            AfterRewardTaken(p);
                        })));
                }
                continue;
            }
            if (r is PotionReward && !me.HasOpenPotionSlots) { potionBlocked = true; continue; }
            int k = i;
            a.Add(new ShellAction($"reward:take:{k}:{RewardKind(r)}", "reward_take", J(("index", k), ("rewardKind", RewardKind(r))), () => Time("领奖励", () =>
            {
                Task<bool> t = sync.SelectLocalReward(r);
                Pump(t, "SelectLocalReward");
                if (ShellDecisions.CardReward == null && ShellDecisions.CardSelect == null) AfterRewardTaken(p);
            })));
        }
        // 药水栏满时可以先丢药水再领（正式游戏顶栏的药水弹窗 → DiscardPotionGameAction）
        if (potionBlocked)
        {
            IReadOnlyList<PotionModel?> slots = me.PotionSlots;
            for (int s = 0; s < slots.Count; s++)
            {
                if (slots[s] == null) continue;
                uint slot = (uint)s;
                a.Add(new ShellAction($"potion:discard:{s}:{slots[s]!.Id.Entry}", "potion_discard", J(("slot", s), ("potion", slots[s]!.Id.Entry)), () => Time("丢药水", () =>
                {
                    RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new DiscardPotionGameAction(me, slot, CombatManager.Instance.IsInProgress));
                    Pump(null, "丢药水");
                })));
            }
        }
        // 不许跳过的奖励组（RewardsSet.WithSkippingDisallowed，如 NeowsBones）：还有没领的就不出现「继续 / 跳过」（审计 U4，原由界面执行）
        if (!(p.Set.DisallowSkipping && anyLeft))
            a.Add(new ShellAction("reward:proceed", "reward_proceed", J(("terminal", p.Terminal), ("remaining", anyLeft)), () => Time("奖励继续", () => ProceedRewards(p))));
    }

    void CardRewardActions(List<ShellAction> a)
    {
        PendingCardReward p = ShellDecisions.CardReward!;
        for (int i = 0; i < p.Cards.Count; i++)
        {
            int k = i;
            a.Add(new ShellAction($"card_reward:pick:{k}:{p.Cards[i].Card.Id.Entry}", "card_reward_pick", J(("index", k), ("card", p.Cards[i].Card.Id.Entry), ("upgrades", p.Cards[i].Card.CurrentUpgradeLevel)),
                () => ResolveCardReward(p, k)));
        }
        for (int i = 0; i < p.Alternatives.Count; i++)
        {
            int k = p.Cards.Count + i;
            string id = p.Alternatives[i].OptionId;
            a.Add(new ShellAction($"card_reward:alt:{id}", "card_reward_alt", J(("option", id), ("after", p.Alternatives[i].AfterSelected.ToString())), () => ResolveCardReward(p, k)));
        }
    }

    void ResolveCardReward(PendingCardReward p, int index)
    {
        Time("卡牌奖励", () =>
        {
            p.Tcs.TrySetResult(index);
            Pump(null, "卡牌奖励选择后");
            if (ShellDecisions.CardReward == null && TopRewards is { } top) AfterRewardTaken(top);
        });
    }

    readonly List<CardModel> _selectChosen = [];
    PendingCardSelect? _selectFor;

    void CardSelectActions(List<ShellAction> a)
    {
        PendingCardSelect p = ShellDecisions.CardSelect!;
        if (!ReferenceEquals(_selectFor, p)) { _selectFor = p; _selectChosen.Clear(); }
        int min = p.Min, max = Math.Min(p.Max, p.Options.Count);
        // 三选一（FromChooseACardScreen）：选牌器路径恒为 min 0；正式界面 canSkip 为假时必须选一张（审计 U9）
        if (p.Ctx.Kind == "FromChooseACardScreen" && !p.Ctx.CanSkip && p.Options.Count > 0) min = Math.Max(min, 1);
        bool canEmpty = min == 0 || p.Ctx.Cancelable;
        if (max <= 1)
        {
            for (int i = 0; i < p.Options.Count; i++)
            {
                int k = i;
                a.Add(new ShellAction($"card_select:pick:{k}:{p.Options[i].Id.Entry}", "card_select_pick", J(("index", k), ("card", p.Options[i].Id.Entry)),
                    () => ResolveSelect(p, [p.Options[k]])));
            }
            if (canEmpty) a.Add(new ShellAction(p.Ctx.Cancelable && min > 0 ? "card_select:cancel" : "card_select:none", "card_select_none", new JsonObject(), () => ResolveSelect(p, [])));
            return;
        }
        // 多选：逐张加入，再确认（键里带下标与牌 ID）
        if (_selectChosen.Count < max)
            for (int i = 0; i < p.Options.Count; i++)
            {
                if (_selectChosen.Contains(p.Options[i])) continue;
                int k = i;
                a.Add(new ShellAction($"card_select:add:{k}:{p.Options[i].Id.Entry}", "card_select_add", J(("index", k), ("card", p.Options[i].Id.Entry)),
                    () => _selectChosen.Add(p.Options[k])));
            }
        if (_selectChosen.Count >= min && _selectChosen.Count <= max && (_selectChosen.Count > 0 || canEmpty))
            a.Add(new ShellAction("card_select:confirm", "card_select_confirm", J(("count", _selectChosen.Count)), () => ResolveSelect(p, [.. _selectChosen])));
        if (p.Ctx.Cancelable && min > 0 && _selectChosen.Count == 0)
            a.Add(new ShellAction("card_select:cancel", "card_select_none", new JsonObject(), () => ResolveSelect(p, [])));
    }

    public JsonArray SelectChosenJson() => new(_selectChosen.Select(c => (JsonNode)c.Id.Entry).ToArray());

    void ResolveSelect(PendingCardSelect p, List<CardModel> picked)
    {
        Time("选牌", () =>
        {
            _selectChosen.Clear();
            _selectFor = null;
            p.Tcs.TrySetResult(picked);
            Pump(null, "选牌后");
        });
    }

    void BundleActions(List<ShellAction> a)
    {
        PendingBundle p = ShellDecisions.Bundle!;
        for (int i = 0; i < p.Bundles.Count; i++)
        {
            int k = i;
            a.Add(new ShellAction($"bundle:pick:{k}", "bundle_pick", J(("index", k), ("cards", new JsonArray(p.Bundles[i].Select(c => (JsonNode)c.Id.Entry).ToArray()))),
                () => Time("卡包", () => { p.Tcs.TrySetResult(new[] { p.Bundles[k] }); Pump(null, "选卡包后"); })));
        }
        if (p.CanSkip)
            a.Add(new ShellAction("bundle:skip", "bundle_skip", new JsonObject(), () => Time("卡包", () => { p.Tcs.TrySetResult(Array.Empty<IReadOnlyList<CardModel>>()); Pump(null, "跳过卡包后"); })));
    }

    void CrystalActions(List<ShellAction> a)
    {
        CrystalSphereMinigame g = ShellDecisions.Crystal!;
        // NCrystalSphereScreen：两个工具按钮（大 / 小占卜），点仍被雾遮住的格子（MouseFilter 只对 IsHidden 的格子开）
        foreach (var tool in new[] { CrystalSphereMinigame.CrystalSphereToolType.Big, CrystalSphereMinigame.CrystalSphereToolType.Small })
        {
            if (g.CrystalSphereTool == tool) continue;
            var t = tool;
            a.Add(new ShellAction($"crystal:tool:{tool.ToString().ToLowerInvariant()}", "crystal_tool", J(("tool", tool.ToString())), () => g.SetTool(t)));
        }
        if (g.DivinationCount <= 0) return;
        for (int x = 0; x < g.cells.GetLength(0); x++)
            for (int y = 0; y < g.cells.GetLength(1); y++)
            {
                CrystalSphereCell c = g.cells[x, y];
                if (!c.IsHidden) continue;
                a.Add(new ShellAction($"crystal:click:{x},{y}", "crystal_click", J(("x", x), ("y", y)), () => Time("占卜", () => Pump(g.CellClicked(c), "CrystalSphere 点格子"))));
            }
    }

    // =====================================================================
    // 执行
    // =====================================================================

    /// <summary>执行一个合法动作（按语义键）。失败时抛 ShellError。</summary>
    public ShellAction Step(string key)
    {
        if (!InProgress) throw new ShellError("no_run", "还没有 reset");
        if (AbortReason != null) throw new ShellError("run_aborted", $"这一局已中止：{AbortReason}");
        string screen = Screen();
        if (screen == "game_over") throw new ShellError("game_over", "整局已结束");
        if (screen == "combat") throw new ShellError("pending_combat", "当前是待解战斗，请用 solve_combat");
        List<ShellAction> legal = LegalActions();
        ShellAction? act = legal.FirstOrDefault(x => x.Key == key)
            ?? throw new ShellError("illegal_action", $"「{key}」不是当前界面（{screen}）的合法动作；合法动作有 {legal.Count} 个");
        int errBefore = Host.Errors.ErrorLines;
        act.Run();
        if (!Replaying && act.Kind != "map") RoomActions.Add(key);
        CheckGameErrors(errBefore, $"step {key}");
        AfterAction();
        return act;
    }

    /// <summary>
    /// 动作执行期间游戏日志出现 [ERROR]（多半是某个任务抛了异常、被 TaskHelper 吞掉，效果被截断）：这一局中止，
    /// 不让它带着被截断的状态继续（冒烟文档第 4 节第 2 条的教训）。
    /// </summary>
    public void CheckGameErrors(int errBefore, string what)
    {
        if (Host.Errors.ErrorLines > errBefore)
            Abort("game_error", $"{what} 期间游戏日志出现 {Host.Errors.ErrorLines - errBefore} 行 [ERROR]：{Host.Errors.LastError}");
    }
}
