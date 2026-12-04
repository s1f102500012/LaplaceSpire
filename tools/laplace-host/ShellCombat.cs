using System.Diagnostics;
using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using CombatSolver;
using CombatSolver.HotKernel;
using HarmonyLib;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>solve_combat 的参数。</summary>
internal sealed class SolveOptions
{
    /// <summary>"auto"（普通战 fast-normal、精英 prod、首领 prod-boss）、某个策略文件名（不带 .json），或 "custom"（用 Policy）。</summary>
    public string Preset = "auto";
    public JsonObject? Policy;
    public JsonObject? Pricing;
    public int Dop = 1;
    public int MaxResolves = 3;
    public string? ReproDir;
    /// <summary>向常驻句柄请求胜利终局池（returnVictoryPool），记进战斗日志（不含动作序列）。缺省关。</summary>
    public bool VictoryPool;
    /// <summary>胜利终局池最多几条（victoryPoolLimit，句柄缺省 32、夹在 1..=256）；null 用句柄缺省。</summary>
    public int? VictoryPoolLimit;
    /// <summary>之前同一场战斗（同一个根）解出的路线（上一次 return_route 返回的 route 对象）：根指纹与策略指纹都对上的段跳过搜索、直接回放。</summary>
    public JsonObject? CachedRoute;
    /// <summary>战斗日志里带回可回放的路线（route：策略指纹 + 每段的根指纹与动作序列）。</summary>
    public bool ReturnRoute;
    /// <summary>
    /// 回放时路线里的选择怎么交给真游戏："pause"（缺省）= 本地选牌器（CardSelectorStack.UseLocalSelector，暂时摘掉外壳的测试选牌器），
    /// 选牌命令走正式游戏界面选择的分支：先 ReserveChoiceId + SignalPlayerChoiceBegun（暂停），回合开始的选择因此排在同回合
    /// AfterSideTurnStart 之后（与正式游戏、内核同一次序，fork-fixes-round9 第 3 节）；"push" = 旧做法（PushSelector，选牌器同步返回、不暂停）。
    /// 缺省值可用环境变量 LAPLACE_SHELL_SELECT_MODE 改。
    /// </summary>
    public string SelectMode = DefaultSelectMode;
    /// <summary>
    /// 单场战斗的墙钟兜底（毫秒，0 = 不设）：从开战算起（抓根 + 求解 + 回放 + 重解 / 接续），超过之后再开新的一段
    /// （发散重解或败局接续）时改用 OverBudgetPreset 求解，直到这场打完；战斗日志记 over_budget。
    /// 只在段与段之间检查：第一段（开战求解）和已经开始的那次求解不打断，所以只有一段的战斗结果不受影响。
    /// </summary>
    public int CombatBudgetMs;
    /// <summary>超过 CombatBudgetMs 之后用的求解预设（策略文件名，缺省 fast-normal）；原策略的 isNonFinalAct3Boss 与定价照搬。</summary>
    public string OverBudgetPreset = "fast-normal";
    public static readonly string DefaultSelectMode = Environment.GetEnvironmentVariable("LAPLACE_SHELL_SELECT_MODE") is "push" ? "push" : "pause";
}

/// <summary>
/// 回放用的「本地选牌器」作用域：摘掉静态测试选牌器（外壳的 ShellCardSelector），装上 RouteCardSelector 作为 LocalSelector。
/// 这样 GetSelector 为空，CardSelectCmd.FromXxx 走正式分支（预留选择编号、发暂停信号），最后在 ShouldSelectLocalCard 分支里
/// 由本地选牌器给出路线里的选择（不经界面、不同步给别的玩家）。
/// </summary>
internal sealed class ShellOnDispose(Action a) : IDisposable
{
    public void Dispose() => a();
}

internal sealed class ShellPauseSelectScope : IDisposable
{
    readonly IDisposable? _suspend;
    readonly IDisposable _local;

    public ShellPauseSelectScope(MegaCrit.Sts2.Core.TestSupport.ICardSelector selector)
    {
        _suspend = MegaCrit.Sts2.Core.CardSelection.CardSelectorStack._testSelector != null
            ? MegaCrit.Sts2.Core.CardSelection.CardSelectorStack.SuspendTestSelector() : null;
        try { _local = RunManager.Instance.CardSelectorStack.UseLocalSelector(selector); }
        catch { _suspend?.Dispose(); throw; }
    }

    public void Dispose()
    {
        _local.Dispose();
        _suspend?.Dispose();
    }
}

internal sealed partial class ShellDriver
{
    public PendingRewards? TopRewardsPublic => TopRewards;
    public int RewardsDepth => _rewards.Count;

    /// <summary>solve_combat：进程内求解 → 回放 → 原版战后结算。返回这一场的战斗日志条目。</summary>
    public JsonObject SolveCombat(SolveOptions opt, Func<string, JsonObject?> policyLoader)
    {
        if (!InProgress) throw new ShellError("no_run", "还没有 reset");
        if (AbortReason != null) throw new ShellError("run_aborted", $"这一局已中止：{AbortReason}");
        if (Screen() != "combat") throw new ShellError("wrong_screen", $"当前不是待解战斗（{Screen()}）");
        CombatRoom room = (CombatRoom)S.CurrentRoom!;
        int errBefore = Host.Errors.ErrorLines;
        RoomHadCombat = true;
        JsonObject log = RustLockstepFuzzer.ShellFight(this, room, opt, policyLoader);
        Stopwatch sw = Stopwatch.StartNew();
        try { Pump(null, "战斗之后"); }
        catch (ShellError ex) when (ex.Code == "stuck" && log["abort"] is JsonNode ab0)
        {
            // 战斗闭环已经中止（求解失败、发散后等不到可操作等），真游戏停在战斗里推不动是它的后果：
            // 中止原因写战斗闭环的那条（原来被 stuck 盖掉，看不出根因），stuck 附在后面
            log["postCombatStuck"] = ex.Message;
            Abort("combat", $"{ab0.GetValue<string>()}；战后泵：{ex.Message}");
            if (log["t"] is JsonObject t0) t0["postCombatPump"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3);
            CheckGameErrors(errBefore, "solve_combat");
            return log;
        }
        // 原版走完战后段（战后回血等、奖励已生成）之后的实际数值
        Player me = Me;
        log["afterPostCombat"] = new JsonObject { ["hp"] = me.Creature.CurrentHp, ["maxHp"] = me.Creature.MaxHp, ["gold"] = me.Gold, ["screen"] = Screen() };
        if (log["t"] is JsonObject t) t["postCombatPump"] = Math.Round(sw.Elapsed.TotalMilliseconds, 3);
        if (log["abort"] is JsonNode ab) Abort("combat", ab.GetValue<string>());
        CheckGameErrors(errBefore, "solve_combat");
        AfterAction();
        return log;
    }

    /// <summary>下一层可达的房间类型（从当前格的子节点看）。</summary>
    public static JsonArray NextRoomTypes()
    {
        RunState st = S;
        MapPoint? cur = st.CurrentMapPoint;
        IEnumerable<MapPoint> next = cur?.Children ?? (IEnumerable<MapPoint>)[];
        return new JsonArray(next.Select(p => p.PointType.ToString()).Distinct().OrderBy(x => x).Select(x => (JsonNode)x).ToArray());
    }
}

/// <summary>
/// 一场战斗的闭环（拷自第一块 LaplaceCombat 与摸底冒烟 SmokeFight 合并成正式版本）：等到可操作 → 抓根 → 常驻句柄求解
/// → sts2_rs_route_trace 取逐步信息 → 逐步放回真游戏（对拍器 RouteReplay 的映射）→ 在 Hook.AfterCombatEnd 入口取真游戏的值，
/// 与内核终局摘要比较。回放中途与内核发散（映射失败、真游戏拒绝、内核路线走不下去、路线放完战斗没结束）：存复现材料，
/// 从真游戏当前状态重新抓根、重解剩余部分接着打（最多 MaxResolves 次），日志打标记；重解也接不回就中止这一局。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    internal static void ShellInitModLogger(string dir) => InitReplayModLogger(dir);
    internal static void ShellInstallEndPatch() => PatchCombatEnd();

    static double Ms(Stopwatch sw) => Math.Round(sw.Elapsed.TotalMilliseconds, 3);

    static JsonObject DeckSummary(Player p) => new()
    {
        ["hp"] = p.Creature.CurrentHp, ["maxHp"] = p.Creature.MaxHp, ["gold"] = p.Gold,
        ["deck"] = new JsonArray(p.Deck.Cards.Select(c => (JsonNode)ShellObservation.CardJson(c)).ToArray()),
        ["relics"] = new JsonArray(p.Relics.Select(r => (JsonNode)ShellObservation.RelicJson(r)).ToArray()),
        ["potionSlots"] = new JsonArray(p.PotionSlots.Select(x => (JsonNode?)x?.Id.Entry).ToArray()),
    };

    internal static JsonObject ShellFight(ShellDriver d, CombatRoom room, SolveOptions opt, Func<string, JsonObject?> policyLoader)
    {
        RunState rs = ShellDriver.S;
        CombatState combat = room.CombatState;
        Player player = LocalContext.GetMe(combat)!;
        int combatNo = d.CombatNo++;
        string combatId = $"{d.RunId}/c{combatNo:D3}";
        string encClass = room.RoomType switch { RoomType.Boss => "boss", RoomType.Elite => "elite", _ => room.Encounter.IsWeak ? "weak" : "normal" };
        JsonObject log = new()
        {
            ["kind"] = "combat", ["combat_id"] = combatId, ["run_id"] = d.RunId, ["macro_step"] = d.StepNo,
            ["seed"] = d.Seed, ["character"] = d.Character, ["ascension"] = rs.AscensionLevel, ["game_mode"] = rs.GameMode.ToString(),
            ["act"] = rs.CurrentActIndex + 1, ["floor"] = rs.TotalFloor, ["act_floor"] = rs.ActFloor,
            ["room_type"] = room.RoomType.ToString(), ["encounter"] = room.Encounter.Id.Entry, ["encounter_class"] = encClass,
            ["parent_room"] = rs.CurrentRoomCount > 1 ? rs.BaseRoom?.GetType().Name : null,
            ["next_room_types"] = ShellDriver.NextRoomTypes(),
            ["start"] = DeckSummary(player),
            // 领域（恐惧模式）：dominion = 当前生效的领域（同 observation.run.dominion，首领战里为空）；
            // act_dominion = 本幕的领域（同 observation.omniscient.acts[i].dominion，首领战里也有）。标准模式都为 null。
            ["dominion"] = rs.Dominion?.Id.Entry,
            ["act_dominion"] = ActDominion(rs),
        };
        // 开战时的敌人（end_enemy_hp_ratio 的分母要算上战斗中死掉 / 被移出的敌人）
        List<(object Who, int MaxHp)> startEnemies = [];
        try { foreach (var e in combat.Enemies) startEnemies.Add((e, e.MaxHp)); } catch (Exception) { }
        log["start_enemy_max_hp"] = startEnemies.Sum(x => x.MaxHp);
        JsonObject t = new();
        log["t"] = t;
        JsonArray segs = [];
        log["segments"] = segs;
        List<string> mismatch = [];
        try
        {
            FightSegments(d, room, combat, player, opt, policyLoader, log, t, segs, mismatch, combatId);
        }
        catch (ShellError) { throw; }
        catch (Exception ex)
        {
            Exception e = ex;
            while (e is TargetInvocationException or AggregateException && e.InnerException != null) e = e.InnerException;
            log["abort"] = $"战斗闭环出错：{e.GetType().Name}: {Trim(e.Message, 300)}";
        }
        finally
        {
            _endWatchPlayer = null;
            EndEnemies(combat, log, startEnemies);
            log["mismatch"] =new JsonArray(mismatch.Distinct().Select(m => (JsonNode)m).ToArray());
            log["divergence"] = (log["resolves"]?.GetValue<int>() ?? 0) > 0 || log["abort"] != null;
        }
        return log;
    }

    /// <summary>
    /// 战斗结束（或中止）时真游戏一侧的敌人与回合数（protocol.md 第 9 节）：end_enemies = 这一刻还在战斗里的每个敌人的
    /// 生命 / 最大生命（死掉的敌人已被移出战斗，打赢时通常为空）；end_enemy_hp / end_enemy_max_hp 是它们的合计；
    /// end_enemy_hp_ratio = end_enemy_hp / （开战时全部敌人的最大生命 + 战斗中新出现、结束时还在的敌人的最大生命），没有敌人时 0；
    /// turns_played = CombatState.RoundNumber。取不到时写 null，不影响其它字段。
    /// </summary>
    static void EndEnemies(CombatState combat, JsonObject log, List<(object Who, int MaxHp)> startEnemies)
    {
        try
        {
            JsonArray arr = [];
            int hp = 0, max = 0, denom = startEnemies.Sum(x => x.MaxHp);
            foreach (var e in combat.Enemies)
            {
                int h = Math.Max(0, e.CurrentHp);
                arr.Add(new JsonObject { ["id"] = e.Monster?.Id.Entry, ["hp"] = h, ["maxHp"] = e.MaxHp, ["alive"] = e.IsAlive });
                hp += h;
                max += e.MaxHp;
                if (!startEnemies.Any(x => ReferenceEquals(x.Who, e))) denom += e.MaxHp;
            }
            log["end_enemies"] = arr;
            log["end_enemy_hp"] = hp;
            log["end_enemy_max_hp"] = max;
            log["end_enemy_hp_ratio"] = denom > 0 ? Math.Round((double)hp / denom, 4) : 0.0;
            log["turns_played"] = combat.RoundNumber;
        }
        catch (Exception ex)
        {
            log["end_enemies"] = null;
            log["end_enemies_error"] = $"{ex.GetType().Name}: {Trim(ex.Message, 120)}";
        }
    }

    static void FightSegments(ShellDriver d, CombatRoom room, CombatState combat, Player player, SolveOptions opt, Func<string, JsonObject?> policyLoader,
        JsonObject log, JsonObject t, JsonArray segs, List<string> mismatch, string combatId)
    {
        InCombatRustHostMetadata meta0 = InCombatLiveStateCapturer.CaptureHostMetadata(combat);
        int imc = meta0.InitialEncounterMonsterCount;
        // 策略：档位 + 定价覆盖
        string preset = opt.Preset == "auto"
            ? room.RoomType switch { RoomType.Boss => "prod-boss", RoomType.Elite => "prod", _ => "fast-normal" }
            : opt.Preset;
        JsonObject policy = opt.Preset == "custom" ? (JsonObject)(opt.Policy ?? throw new ShellError("bad_request", "preset=custom 要给 policy")).DeepClone()
            : policyLoader(preset) ?? throw new ShellError("bad_request", $"没有策略文件 {preset}.json");
        if (opt.Policy != null && opt.Preset != "custom") foreach (var kv in opt.Policy) policy[kv.Key] = kv.Value?.DeepClone();
        if (opt.Pricing != null) policy["pricing"] = opt.Pricing.DeepClone();
        // 第三幕双首领的第一只：照原版模组 ActEndingBossPolicy.ResolveHpRelief + SolverController（IsNonFinalAct3Boss）的同一判定，
        // 告诉内核这一战不是整局最后一战（生命 / 药水照普通战定价，见 docs/plan/integration-dec02.md 第 A 条）。
        // 调用方在 policy 里显式给了 isNonFinalAct3Boss 就不覆盖。写进策略，所以策略指纹（cached_route 的防误用）也跟着区分。
        bool nonFinalAct3Boss = IsNonFinalAct3Boss(room);
        if (!policy.ContainsKey("isNonFinalAct3Boss") && nonFinalAct3Boss) policy["isNonFinalAct3Boss"] = true;
        log["is_non_final_act3_boss"] = policy["isNonFinalAct3Boss"]?.GetValue<bool>() ?? false;
        log["is_non_final_act3_boss_auto"] = nonFinalAct3Boss;
        string policyText = policy.ToJsonString();
        string policySha = ShellUtil.Sha(policyText);
        log["preset"] = preset;
        log["select_mode"] = opt.SelectMode;
        log["policy_sha"] = policySha;
        JsonArray? routeSegs = opt.ReturnRoute ? [] : null;
        if (routeSegs != null) log["route"] = new JsonObject { ["policySha"] = policySha, ["segments"] = routeSegs };
        // cached_route 的防误用：策略指纹不同就整份不用；每段再按根指纹逐段匹配（对不上的段照常求解）
        JsonArray? cachedSegs = null;
        if (opt.CachedRoute != null)
        {
            string? cps = opt.CachedRoute["policySha"]?.GetValue<string>();
            if (cps != policySha) log["cached_route"] = $"rejected:policy {cps} != {policySha}";
            else cachedSegs = opt.CachedRoute["segments"] as JsonArray;
        }
        int cachedUsed = 0;
        log["policy"] = policy.DeepClone();
        log["pricing"] = opt.Pricing?.DeepClone();
        log["start_potion_slots"] = new JsonArray(player.PotionSlots.Select(x => (JsonNode?)x?.Id.Entry).ToArray());

        Stopwatch combatSw = Stopwatch.StartNew();
        string activePolicyText = policyText;
        bool overBudget = false;
        HotCombatOutcome live = HotCombatOutcome.Ongoing;
        int resolves = 0, lostContinuations = 0;
        double solveTotal = 0, replayTotal = 0, liveTotal = 0, kernelTotal = 0, captureTotal = 0;
        for (int segNo = 0; ; segNo++)
        {
            JsonObject seg = new() { ["seg"] = segNo, ["kind"] = segNo == 0 ? "开战" : "重解" };
            segs.Add(seg);
            // ---- 单场墙钟兜底：超了之后新开的段改用便宜的预设 ----
            if (segNo > 0 && !overBudget && opt.CombatBudgetMs > 0 && combatSw.ElapsedMilliseconds >= opt.CombatBudgetMs)
            {
                overBudget = true;
                JsonObject cheap = policyLoader(opt.OverBudgetPreset) ?? throw new ShellError("bad_request", $"没有策略文件 {opt.OverBudgetPreset}.json");
                foreach (string k in new[] { "isNonFinalAct3Boss", "pricing" })
                    if (policy[k] is JsonNode v) cheap[k] = v.DeepClone();
                activePolicyText = cheap.ToJsonString();
                log["over_budget"] = new JsonObject
                {
                    ["at_seg"] = segNo, ["elapsed_ms"] = combatSw.ElapsedMilliseconds, ["budget_ms"] = opt.CombatBudgetMs,
                    ["preset"] = opt.OverBudgetPreset, ["policy_sha"] = ShellUtil.Sha(activePolicyText),
                };
            }
            if (overBudget) seg["overBudget"] = true;
            // ---- 抓根 ----
            Stopwatch sw = Stopwatch.StartNew();
            Stats stats = new();
            JsonObject? root = TryCaptureJson(combat, imc, stats, out string? capFail);
            if (root == null)
            {
                seg["error"] = $"抓取失败：{capFail}";
                log["abort"] = $"抓根失败：{capFail}";
                return;
            }
            root["actIndex"] = meta0.ActIndex;
            root["mapCol"] = meta0.MapCol;
            root["mapRow"] = meta0.MapRow;
            string rootText = root.ToJsonString();
            captureTotal += sw.Elapsed.TotalMilliseconds;
            seg["rootSha"] = ShellUtil.Sha(rootText);

            // ---- 缓存的路线（根指纹对上才用）----
            JsonObject? cseg = null;
            if (cachedSegs != null && !overBudget)
            {
                foreach (JsonNode? cs in cachedSegs)
                    if (cs is JsonObject co && co["rootSha"]?.GetValue<string>() == seg["rootSha"]!.GetValue<string>() && co["actions"] is JsonArray
                        && co["overBudget"]?.GetValue<bool>() != true) { cseg = co; break; }
                if (cseg == null && segNo == 0) log["cached_route"] = $"rejected:root {seg["rootSha"]} 不在缓存路线里";
            }
            if (cseg != null)
            {
                cachedUsed++;
                if (segNo == 0) log["cached_route"] = "used";
                seg["cachedRoute"] = true;
            }

            // ---- 求解 ----
            if (cseg == null) DumpPendingSolve(combatId, segNo, rootText, activePolicyText);
            sw.Restart();
            KernelSolveResult r = cseg != null ? CachedResult(cseg)
                : d.Host.Bridge!.Solve(BuildShellRequest($"{combatId}/s{segNo}", rootText, activePolicyText, opt.Dop, opt.VictoryPool, opt.VictoryPoolLimit));
            double solveMs = sw.Elapsed.TotalMilliseconds;
            solveTotal += solveMs;
            seg["solveMs"] = Math.Round(solveMs, 3);
            seg["status"] = r.Status.ToString();
            if (r.ErrorCode != null) seg["errorCode"] = r.ErrorCode;
            if (r.Error != null) seg["error"] = Trim(r.Error, 300);
            // 「路线本身可执行、只是求解器自称的数值与内核重走对不上」（route_replay_mismatch：solution 与 finalState 照常给出）：
            // 不弃局，照常回放这条路线、让真游戏裁决；日志打标记、存复现材料。只有真的没有可执行路线时才中止。
            bool claimMismatch = r.Status == KernelSolveStatus.InternalError && r.ErrorCode == "route_replay_mismatch"
                && r.Actions != null && r.Response?["finalState"] is JsonObject;
            if (claimMismatch)
            {
                seg["solverError"] = new JsonObject
                {
                    ["status"] = r.Status.ToString(), ["errorCode"] = r.ErrorCode, ["error"] = Trim(r.Error ?? "", 300),
                    ["finalStateCheck"] = r.Response!["finalStateCheck"]?.DeepClone(),
                };
                SaveShellRepro(opt, combatId, segNo, "solve-claim-mismatch", rootText, r.Actions!.ToJsonString(), seg);
                if (log["solver_errors"] is not JsonArray se) log["solver_errors"] = se = [];
                se.Add($"s{segNo}:{r.ErrorCode}");
            }
            else if (r.Status is not (KernelSolveStatus.Won or KernelSolveStatus.Lost) || r.Actions == null)
            {
                SaveShellRepro(opt, combatId, segNo, "solve-error", rootText, null, seg);
                log["abort"] = $"求解失败：{r.Status} {r.ErrorCode} {Trim(r.Error ?? "", 200)}";
                return;
            }
            JsonArray actions = r.Actions!;
            JsonObject sol = r.Response!["solution"]!.AsObject();
            if (opt.VictoryPool)
            {
                JsonObject? pool = VictoryPoolSummary(r.Response["victoryPool"] as JsonObject);
                seg["victoryPool"] = pool;
                if (segNo == 0) log["victory_pool"] = pool?.DeepClone();
            }
            bool claimWon = claimMismatch ? r.Response["won"]?.GetValue<bool>() == true : r.Status == KernelSolveStatus.Won;
            seg["claim"] = claimWon ? "won" : "lost";
            seg["claimHpLost"] = r.Response["hpLost"]?.GetValue<int>();
            seg["nodes"] = sol["nodesExpanded"]?.GetValue<long>();
            seg["termination"] = (sol["termination"] ?? sol["stats"]?["termination"] ?? r.Response["termination"] ?? r.Response["status"])?.ToJsonString();
            seg["rustElapsedMs"] = Math.Round(r.RustElapsedMs, 3);
            seg["routeSteps"] = actions.Count;
            if (segNo == 0)
            {
                log["solver_claim"] = seg["claim"]!.DeepClone();
                log["solver_hp_lost"] = seg["claimHpLost"]?.DeepClone();
                log["solver_nodes"] = seg["nodes"]?.DeepClone();
                log["solver_termination"] = seg["termination"]?.DeepClone();
                log["solver_ms"] = Math.Round(solveMs, 3);
            }
            string actionsText = actions.ToJsonString();
            routeSegs?.Add(new JsonObject
            {
                ["rootSha"] = seg["rootSha"]!.GetValue<string>(), ["claim"] = seg["claim"]!.DeepClone(), ["claimHpLost"] = seg["claimHpLost"]?.DeepClone(),
                ["actions"] = actions.DeepClone(),
            });
            // 超时兜底段是另一套策略解出来的：标上，缓存路线不复用它
            if (overBudget && routeSegs != null) routeSegs[^1]!["overBudget"] = true;

            // ---- 逐步信息 ----
            sw.Restart();
            RouteTraceResult tr = d.Host.Bridge.RouteTrace(Encoding.UTF8.GetBytes($"{{\"state\":{rootText},\"actions\":{actionsText},\"compact\":true}}"));
            kernelTotal += sw.Elapsed.TotalMilliseconds;
            if (tr.Response == null || tr.Response["outcome"]?.GetValue<string>() != "Ok" || tr.Response["initial"]?["state"] is not JsonObject rk0)
            {
                seg["error"] = tr.Error ?? $"{tr.Response?["errorCode"]} {tr.Response?["error"]}";
                SaveShellRepro(opt, combatId, segNo, "trace-error", rootText, actionsText, seg);
                log["abort"] = $"路线逐步信息失败：{seg["error"]}";
                return;
            }
            JsonArray traceSteps = tr.Response["steps"]!.AsArray();

            // ---- 回放 ----
            _endWatchPlayer = player;
            _endSnapshot = null;
            _endExtra = null;
            if (segNo == 0) _genPotions.Clear();
            Dictionary<string, int> liveStartRun = RunRngCounters(player), liveStartPlayer = PlayerRngCounters(player);
            JsonObject rustCur = rk0;
            JsonObject? rustLast = null;
            string status = "completed";
            bool combatGone = false;
            string? stop = null;
            int executed = 0, liveWindows = 0;
            Stopwatch replaySw = Stopwatch.StartNew();
            double liveMs = 0, stepParse = 0;
            for (int k = 0; k < actions.Count; k++)
            {
                JsonObject act = actions[k]!.AsObject();
                Stopwatch ks = Stopwatch.StartNew();
                JsonObject? rustResp = ShellRouteStepFromTrace(traceSteps, k, act, out List<RustWindow> windows, out string? rustErr);
                stepParse += ks.Elapsed.TotalMilliseconds;
                if (rustResp == null) { status = "rust_route_broken"; stop = $"s{k} {rustErr}"; break; }
                RealCombatAction? la = MapRouteAction(combat, player, rustCur, act, out string? why, out _);
                if (la == null) { status = "live_map_fail"; stop = $"s{k} {why}"; break; }
                // SoftFail：选择对不上时不把异常抛进游戏（见 RouteCardSelector 的说明），动作照常走完后在下面按发散处理
                RouteCardSelector selector = new(windows, player) { SoftFail = true };
                Stopwatch lsw = Stopwatch.StartNew();
                try
                {
                    using var countWindows = new ShellOnDispose(() => liveWindows += selector.LiveWindows.Count);
                    using (opt.SelectMode == "push" ? RunManager.Instance.CardSelectorStack.PushSelector(player, selector) : new ShellPauseSelectScope(selector))
                        live = RealCombatDriver.RunRealCombatAction(d.Loop, combat, la.Value, externalErrorProbe: () => selector.LastError);
                }
                catch (Exception ex)
                {
                    Exception e = ex;
                    while (e is TargetInvocationException or AggregateException && e.InnerException != null) e = e.InnerException;
                    if (selector.LastError == null && (!CombatManager.Instance.IsInProgress || !ReferenceEquals(CombatManager.Instance.DebugOnlyGetState(), combat)))
                    {
                        // 真游戏的战斗在执行这一步时结束了：上一步执行完时还在战斗中（否则下面的 goneAfterStep 已经接住），
                        // 所以是这一步的动作打完了战斗。事件战（EnterCombatWithoutExitingEvent，BATTLEWORN_DUMMY 等）胜利后
                        // 立刻恢复父事件、离开战斗，RealCombatDriver 在动作之后找本地玩家时抛异常。这一步算已执行，
                        // 内核一侧也用这一步的响应比结局（同摸底 SmokeFight 的 goneDuringStep，fork-fixes-round8 甲 5）。
                        combatGone = true;
                        liveMs += lsw.Elapsed.TotalMilliseconds;
                        executed++;
                        rustLast = rustResp;
                        if (rustResp["state"] is JsonObject rkGone) rustCur = rkGone;
                        seg["goneDuringStep"] = k;
                        seg["goneInfo"] = $"{e.GetType().Name}: {Trim(e.Message, 120)}; room={ShellDriver.S.CurrentRoom?.GetType().Name} round={combat.RoundNumber}";
                        break;
                    }
                    status = selector.LastError != null ? "pick_map_fail" : "live_rejected";
                    stop = $"s{k} {selector.LastError?.Message ?? $"{e.GetType().Name}: {Trim(e.Message, 300)}"}";
                    break;
                }
                liveMs += lsw.Elapsed.TotalMilliseconds;
                executed++;
                if (selector.SoftError != null)
                {
                    // 这一步在真游戏里用兜底选择走完了，与路线（内核）已不同：不再信内核这一步的响应，按发散重新抓根重解。
                    // 真游戏的战斗若因这一步结束，照常走下面的结局分支（结局比较会报对不上）。
                    seg["pickFallback"] = $"s{k} 兜底 {selector.SoftFallbacks} 次：{Trim(selector.SoftError, 300)}";
                    bool endedNow = live != HotCombatOutcome.Ongoing
                        || !CombatManager.Instance.IsInProgress || !ReferenceEquals(CombatManager.Instance.DebugOnlyGetState(), combat);
                    if (!endedNow)
                    {
                        status = "pick_map_fail";
                        stop = $"s{k} {selector.SoftError}";
                        break;
                    }
                    if (live == HotCombatOutcome.Ongoing) { combatGone = true; seg["goneAfterStep"] = k; }
                    break;
                }
                rustLast = rustResp;
                if (rustResp["state"] is JsonObject rk1) rustCur = rk1;
                // 事件战等以逃跑方式结束时 GetLiveOutcome 仍报 Ongoing，但 CombatManager 已不在这场战斗中（冒烟文档外壳问题第 1 条）
                if (live == HotCombatOutcome.Ongoing && (!CombatManager.Instance.IsInProgress || !ReferenceEquals(CombatManager.Instance.DebugOnlyGetState(), combat)))
                {
                    combatGone = true;
                    seg["goneAfterStep"] = k;
                    break;
                }
                if (live != HotCombatOutcome.Ongoing || rustResp["outcome"]?.GetValue<string>() == "CombatEnded") break;
            }
            replaySw.Stop();
            replayTotal += replaySw.Elapsed.TotalMilliseconds;
            liveTotal += liveMs;
            string rustOutcome = rustLast?["outcome"]?.GetValue<string>() ?? "?";
            bool rustEnded = rustOutcome == "CombatEnded";
            if (status == "completed" && live == HotCombatOutcome.Ongoing && !combatGone) status = rustEnded ? "rust_ended_live_ongoing" : "route_unfinished";
            seg["replay"] = status;
            seg["executed"] = executed;
            seg["choiceWindows"] = liveWindows;
            seg["replayMs"] = Math.Round(replaySw.Elapsed.TotalMilliseconds, 3);
            if (stop != null) seg["stop"] = Trim(stop, 400);

            if (live != HotCombatOutcome.Ongoing || combatGone)
            {
                // 训练假人超时逃走（BattlewornDummyEventEncounter.RanOutOfTime）：父事件按失败收尾，内核记 EventDefeat，这里同样算负
                bool timedOut = room.Encounter is MegaCrit.Sts2.Core.Models.Encounters.BattlewornDummyEventEncounter bde && bde.RanOutOfTime;
                if (timedOut) seg["ranOutOfTime"] = true;
                bool dead = live is HotCombatOutcome.Defeat or HotCombatOutcome.EventDefeat || player.Creature.CurrentHp <= 0 || timedOut;
                bool liveWon = (live == HotCombatOutcome.Victory || combatGone) && !dead;
                bool rustWon = rustEnded && rustLast?["won"]?.GetValue<bool>() == true;
                log["live_outcome"] = combatGone ? "EndedWithoutOutcome" : live.ToString();
                log["live_won"] = liveWon;
                log["kernel_outcome"] = rustOutcome;
                Dictionary<string, object?> liveExtra = _endExtra ?? LiveTerminalExtra(player, null);
                Dictionary<string, object?>? atEnd = _endSnapshot;
                // 「战斗结束那一刻」：真游戏 Hook.AfterCombatEnd 入口
                log["at_combat_end"] = atEnd == null ? null : new JsonObject { ["hp"] = (int)atEnd["hp"]!, ["maxHp"] = (int)atEnd["maxHp"]!, ["gold"] = (int)atEnd["gold"]! };
                log["end_potion_slots"] = new JsonArray(player.PotionSlots.Select(x => (JsonNode?)x?.Id.Entry).ToArray());
                log["potions_used"] = PotionsUsed(log["start_potion_slots"]!.AsArray(), log["end_potion_slots"]!.AsArray());
                List<string> segMismatch = [];
                if (!rustEnded) segMismatch.Add("结局:真游戏已结束而内核未结束");
                else if (rustWon != liveWon) segMismatch.Add(rustWon ? "结局:内核胜真游戏负" : "结局:内核负真游戏胜");
                if (segNo == 0 && (log["solver_claim"]?.GetValue<string>() == "won") != liveWon)
                    segMismatch.Add(liveWon ? "结局:求解器自称负真游戏胜" : "结局:求解器自称胜真游戏负");
                JsonObject cmpOut = new();
                bool summaryOk = false;
                if (rustLast?["terminalSummary"] is JsonObject ts)
                {
                    log["kernel_terminal"] = new JsonObject
                    {
                        ["won"] = ts["won"]?.DeepClone(), ["hp"] = ts["hp"]?["end"]?.DeepClone(), ["maxHp"] = ts["maxHp"]?["end"]?.DeepClone(), ["gold"] = ts["gold"]?["end"]?.DeepClone(),
                    };
                    if (atEnd != null)
                        foreach ((string key, string jkey) in new[] { ("hp", "hp"), ("maxHp", "maxHp"), ("gold", "gold") })
                        {
                            int? rEnd = ts[jkey]?["end"]?.GetValue<int>();
                            int lEnd = (int)atEnd[key]!;
                            if (rEnd != lEnd) { segMismatch.Add($"终局:{key}"); cmpOut[key] = $"内核 {rEnd} 真游戏 {lEnd}"; }
                        }
                    try
                    {
                        Dictionary<string, object?> cmp = CompareTerminalSummary(ts, liveExtra, liveStartRun, liveStartPlayer, liveWon);
                        foreach ((string k, object? v) in cmp)
                            if (v is Dictionary<string, object?> dd && dd.TryGetValue("ok", out object? ok) && ok is false)
                            {
                                segMismatch.Add($"终局:{k}");
                                cmpOut[k] = System.Text.Json.JsonSerializer.SerializeToNode(dd["diffs"]);
                            }
                    }
                    catch (Exception ex)
                    {
                        segMismatch.Add("终局:比较出错");
                        cmpOut["error"] = $"{ex.GetType().Name}: {Trim(ex.Message, 200)}";
                    }
                    summaryOk = segMismatch.Count == 0;
                }
                else segMismatch.Add("终局:内核没有导出终局摘要");
                log["terminal_summary_ok"] = summaryOk;
                if (cmpOut.Count > 0) log["terminal_diffs"] = cmpOut;
                if (segMismatch.Count > 0)
                {
                    mismatch.AddRange(segMismatch);
                    seg["mismatch"] = new JsonArray(segMismatch.Select(m => (JsonNode)m).ToArray());
                    SaveShellRepro(opt, combatId, segNo, "terminal", rootText, actionsText, new JsonObject
                    {
                        ["classes"] = new JsonArray(segMismatch.Select(m => (JsonNode)m).ToArray()), ["diffs"] = cmpOut.DeepClone(),
                        ["live"] = live.ToString(), ["rustOutcome"] = rustOutcome, ["executed"] = executed,
                    }, rustLast);
                }
                log["resolves"] = resolves;
                log["lost_continuations"] = lostContinuations;
                break;
            }

            // 求解器自称败局时给的最好路线可能在战斗结束前就停了（败局里只给到比较点）：不是发散，从当前状态接着解（不计重解次数）
            if (status == "route_unfinished" && !rustEnded && !claimWon)
            {
                seg["continuation"] = "败局路线放完、战斗未结束，接着解";
                if (++lostContinuations > 60) { log["abort"] = "败局接续超过 60 段"; break; }
                // 这一段一步都没执行：真游戏状态没变，下一段抓到同一个根、（单线程确定性的）求解器给同一条路线，
                // 只会原样空转到 60 段上限。直接按同一结局（中止）收尾，省掉这几十次求解。
                // 下一段要切到超时兜底预设时策略不同，结果可能不同，不在这里收尾。
                bool switchingPolicy = !overBudget && opt.CombatBudgetMs > 0 && combatSw.ElapsedMilliseconds >= opt.CombatBudgetMs;
                if (executed == 0 && !switchingPolicy) { log["abort"] = $"败局接续没有进展（第 {lostContinuations} 段路线 0 步）"; break; }
                try { WaitCombatPlayable(d); } catch (Exception ex) { log["abort"] = $"等不到可操作：{Trim(ex.Message, 200)}"; break; }
                if (!CombatManager.Instance.IsInProgress) { log["live_outcome"] = "EndedAfterContinuation"; break; }
                continue;
            }
            // ---- 发散：存复现材料，从真游戏当前状态重新抓根重解 ----
            resolves++;
            mismatch.Add($"回放:{status}");
            SaveShellRepro(opt, combatId, segNo, status, rootText, actionsText, new JsonObject { ["status"] = status, ["stop"] = stop, ["executed"] = executed, ["rustOutcome"] = rustOutcome }, rustLast);
            if (resolves > opt.MaxResolves)
            {
                log["abort"] = $"重解 {opt.MaxResolves} 次后仍接不回：{status} {Trim(stop ?? "", 200)}";
                log["resolves"] = resolves;
                break;
            }
            try { WaitCombatPlayable(d); }
            catch (Exception ex)
            {
                log["abort"] = $"发散后等不到可操作：{Trim(ex.Message, 200)}";
                break;
            }
            if (!CombatManager.Instance.IsInProgress) { log["live_outcome"] = "EndedAfterDivergence"; log["resolves"] = resolves; break; }
        }
        if (cachedUsed > 0) log["cached_route_segments"] = cachedUsed;
        t["capture"] = Math.Round(captureTotal, 3);
        t["solve"] = Math.Round(solveTotal, 3);
        t["replay"] = Math.Round(replayTotal, 3);
        t["replayLive"] = Math.Round(liveTotal, 3);
        t["replayKernel"] = Math.Round(kernelTotal, 3);
    }

    /// <summary>本幕的领域（恐惧模式）：与观测 omniscient.acts[i].dominion 同一取法；标准模式为 null。</summary>
    static string? ActDominion(RunState rs)
    {
        if (rs.GameMode != GameMode.Dread) return null;
        try
        {
            ActModel a = rs.Act;
            return (a.SecondBossEncounter ?? a.BossEncounter)?.GetDominion()?.Id.Entry;
        }
        catch { return null; }
    }

    /// <summary>缓存段当成一次求解结果：状态取自缓存的自称（胜 / 负），动作序列原样；求解器自称的数值只有掉血。</summary>
    static KernelSolveResult CachedResult(JsonObject cseg)
    {
        bool won = cseg["claim"]?.GetValue<string>() == "won";
        JsonObject resp = new()
        {
            ["won"] = won, ["hpLost"] = cseg["claimHpLost"]?.DeepClone(),
            ["solution"] = new JsonObject { ["nodesExpanded"] = 0L, ["termination"] = "cached_route" },
        };
        resp["solution"]!["actions"] = cseg["actions"]!.DeepClone();
        return new KernelSolveResult(won ? KernelSolveStatus.Won : KernelSolveStatus.Lost, null, null, resp, 0, 0, 0, 0);
    }

    static JsonArray PotionsUsed(JsonArray start, JsonArray end)
    {
        JsonArray a = [];
        for (int i = 0; i < start.Count; i++)
        {
            string? s = start[i]?.GetValue<string>();
            string? e = i < end.Count ? end[i]?.GetValue<string>() : null;
            a.Add(s == null ? null : (JsonNode)(e != s));
        }
        return a;
    }

    static void WaitCombatPlayable(ShellDriver d)
    {
        DateTime deadline = DateTime.UtcNow.AddSeconds(30);
        while (CombatManager.Instance.IsInProgress && !ShellDriver.CombatPlayable())
        {
            if (d.Loop.DrainPending() == 0)
            {
                if (DateTime.UtcNow > deadline) throw new TimeoutException($"30s 内没有到可操作：{d.Describe()}");
                d.Loop.PumpOnce(1);
            }
        }
    }

    /// <summary>胜利终局池去掉每条的动作序列（控制日志体积），其余字段原样：资源向量（finalHp、potionSlotsUsed、maxHpDelta、goldDelta、
    /// growthDelta、runRngCounters）与目标值 objectiveCenti；以及池的计数（victoriesSeen / collected / replayedWon / nonDominated / limit / note）。</summary>
    static JsonObject? VictoryPoolSummary(JsonObject? pool)
    {
        if (pool == null) return null;
        JsonObject o = (JsonObject)pool.DeepClone();
        if (o["entries"] is JsonArray es)
            foreach (JsonNode? e in es)
                if (e is JsonObject eo) { eo["actionCount"] = (eo["actions"] as JsonArray)?.Count; eo.Remove("actions"); }
        return o;
    }

    /// <summary>
    /// 首领房、第三幕及以后（actIndex ≥ 2，内核只在这里区分）、是最后一幕、这一幕有第二只首领、且当前遭遇不是第二只
    /// = 双首领的第一只（原版 ActEndingBossPolicy.ResolveHpRelief 返回 None 的首领战）。按遭遇判定而不是按地图格，
    /// 调试进房（debug_enter_room Boss）解第一只首领时同样成立。
    /// </summary>
    internal static bool IsNonFinalAct3Boss(CombatRoom room)
    {
        if (room.RoomType != RoomType.Boss) return false;
        RunState rs = ShellDriver.S;
        if (rs.CurrentActIndex < 2 || rs.CurrentActIndex < rs.Acts.Count - 1) return false;
        return rs.Act.SecondBossEncounter is { } second && second.Id != room.Encounter.Id;
    }

    static byte[] BuildShellRequest(string requestId, string rootText, string policyText, int dop, bool victoryPool = false, int? victoryPoolLimit = null)
    {
        StringBuilder sb = new(rootText.Length + policyText.Length + 256);
        sb.Append("{\"requestId\":").Append(System.Text.Json.JsonSerializer.Serialize(requestId))
          .Append(",\"liveState\":").Append(rootText)
          .Append(",\"policy\":").Append(policyText)
          .Append(",\"maxDegreeOfParallelism\":").Append(dop)
          .Append(",\"returnFinalState\":true");
        if (victoryPool)
        {
            sb.Append(",\"returnVictoryPool\":true");
            if (victoryPoolLimit is int lim) sb.Append(",\"victoryPoolLimit\":").Append(lim);
        }
        sb.Append('}');
        return Encoding.UTF8.GetBytes(sb.ToString());
    }

    /// <summary>
    /// 调试用：环境变量 LAPLACE_DUMP_PENDING_SOLVE 给了目录时，每次调内核求解之前把根与策略写到
    /// &lt;目录&gt;/pending-solve/（root.json、policy.json、info.json，覆盖上一次）。外壳在求解里死掉 / 卡住时，
    /// 这里留着的就是那一次的根，可直接交给 <c>sts2 solve</c> 复现（见 docs/host/shell-silent-exit.md）。不给就什么都不做。
    /// </summary>
    static void DumpPendingSolve(string combatId, int segNo, string rootText, string policyText)
    {
        string? root = Environment.GetEnvironmentVariable("LAPLACE_DUMP_PENDING_SOLVE");
        if (string.IsNullOrEmpty(root)) return;
        string dir = Path.Combine(root, "pending-solve");
        Directory.CreateDirectory(dir);
        File.WriteAllText(Path.Combine(dir, "root.json"), rootText);
        File.WriteAllText(Path.Combine(dir, "policy.json"), policyText);
        File.WriteAllText(Path.Combine(dir, "info.json"), new JsonObject { ["combatId"] = combatId, ["seg"] = segNo, ["at"] = DateTime.Now.ToString("O") }.ToJsonString());
    }

    static void SaveShellRepro(SolveOptions opt, string combatId, int segNo, string cls, string rootText, string? actionsText, JsonObject info, JsonObject? rustLast = null)
    {
        if (opt.ReproDir == null) return;
        string dir = Path.Combine(opt.ReproDir, combatId.Replace('/', '_') + $"-seg{segNo}-{cls}");
        Directory.CreateDirectory(dir);
        File.WriteAllText(Path.Combine(dir, "root.json"), rootText);
        if (actionsText != null) File.WriteAllText(Path.Combine(dir, "route.json"), $"{{\"actions\":{actionsText}}}");
        File.WriteAllText(Path.Combine(dir, "info.json"), info.ToJsonString());
        if (rustLast != null) File.WriteAllText(Path.Combine(dir, "rust-last.json"), rustLast.ToJsonString());
    }

    /// <summary>与对拍器 RunRustRouteStep 逐行同一逻辑，每个窗口的 Rust 响应取自 sts2_rs_route_trace 的第 k 步（拷自第一块 LaplaceCombat）。</summary>
    static JsonObject? ShellRouteStepFromTrace(JsonArray steps, int k, JsonObject act, out List<RustWindow> windows, out string? err)
    {
        windows = [];
        err = null;
        JsonObject? entry = k < steps.Count ? steps[k] as JsonObject : null;
        JsonArray? probes = entry?["probes"] as JsonArray;
        JsonArray? choices = act["choices"] as JsonArray;
        int n = choices?.Count ?? 0;
        for (int w = 0; w <= n; w++)
        {
            JsonObject? resp = w < n ? (probes != null && w < probes.Count ? probes[w] as JsonObject : null) : entry?["response"] as JsonObject;
            string outcome = resp?["outcome"]?.GetValue<string>() ?? "NoResponse";
            if (outcome is "Error" or "Unsupported" or "NoResponse")
            {
                err = $"Rust {outcome} {resp?["errorCode"]?.GetValue<string>()}: {Trim(resp?["error"]?.GetValue<string>() ?? "", 200)}";
                return null;
            }
            if (w == n)
            {
                if (outcome == "NeedsChoice") { err = $"Rust 还要第 {n + 1} 个选择，路线只给了 {n} 个"; return null; }
                return resp;
            }
            if (outcome != "NeedsChoice") { err = $"路线给了 {n} 个选择，当前内核只问了 {w} 个"; return null; }
            JsonObject pc = resp!["pendingChoice"]!.AsObject();
            JsonArray cands = pc["candidates"]!.AsArray();
            Dictionary<int, RustCardIdentity> ids = IndexRustCards(resp["state"]!.AsObject(), resp["derived"]?["costs"] as JsonObject);
            List<RustPick> picks = [];
            foreach (JsonNode? ix in choices![w]!.AsArray())
            {
                int ci = ix!.GetValue<int>();
                if (ci < 0 || ci >= cands.Count) { err = $"选择下标 {ci} 超出候选数 {cands.Count}"; return null; }
                int h = cands[ci]!.GetValue<int>();
                if (!ids.TryGetValue(h, out RustCardIdentity? id)) { err = $"Rust 候选牌柄 {h} 不在状态里"; return null; }
                picks.Add(new RustPick(id.Pile, id.Rank, id.Key, ci));
            }
            windows.Add(new RustWindow(pc["minCount"]!.GetValue<int>(), pc["maxCount"]!.GetValue<int>(), cands.Count,
                pc["canSkip"]?.GetValue<bool>() ?? false, $"{pc["sourceId"]?.GetValue<string>() ?? "?"}@{pc["sourcePile"]?.GetValue<string>() ?? "?"}", picks));
        }
        return null;
    }
}
