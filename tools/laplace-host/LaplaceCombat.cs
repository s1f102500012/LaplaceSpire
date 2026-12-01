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
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>宿主的运行选项与进程级状态（一个进程一个桥、一个句柄）。</summary>
internal static class LaplaceHost
{
    /// <summary>求解：inproc = 常驻句柄（P/Invoke）；sub = 子进程 sts2 bench（摸底现状）。</summary>
    public static string Solve = "inproc";
    /// <summary>回放取内核步：inproc = sts2_rs_route_trace 一次取整条路线；sub = 每步子进程 sts2 step-host（摸底现状）。</summary>
    public static string Replay = "inproc";
    public static string Sts2 = "";
    public static string Repo = "";
    public static int Dop = 1;
    public static bool FaultTest;
    public static bool KeepFiles;
    /// <summary>路线逐步信息要全量响应（缺省瘦身）。</summary>
    public static bool TraceFull;
    public static RustKernelBridge? Bridge;
    public static string PolicyNormal = "";
    public static string PolicyBoss = "";
    public static string RunLabel = "";
    public static int GlobalCombats;
    public static double RunSolveMs;
    public static JsonObject? FaultResult;
    /// <summary>每场战斗记录写完后调用（主程序在这里采内存、按需 trim）。</summary>
    public static Action<JsonObject>? AfterCombat;
}

/// <summary>
/// 整场闭环：第 1 回合可操作时抓状态 → 求解（常驻句柄，带 returnFinalState）→ 进程内取整条路线的内核逐步信息
/// （sts2_rs_route_trace）→ 逐步放回真游戏（对拍器 RouteReplay 的映射：MapRouteAction / RouteCardSelector，选牌按身份）
/// → 在 Hook.AfterCombatEnd 入口取真游戏的值，与内核终局摘要比较（RouteReplay.CompareTerminalSummary）。
/// 战后结算与奖励由原版自己走（摸底的 RunShell）。
///
/// 摸底的局外流程（RunShell.DoCombat → SpikeCombat.FightCurrent → RustLockstepFuzzer.SpikeFight）不改：
/// 用 Harmony 前缀把 SpikeFight 改道到这里（不注入 __args）。子进程模式（--solve sub / --replay sub）照摸底
/// SpikeFight 的做法（sts2 bench + 每步 sts2 step-host），另加同样的终局摘要比较，用来与进程内版逐场对照。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    private const string LaplaceHarmonyId = "laplace.host.combat";

    internal static void InstallLaplaceCombat(Harmony h)
    {
        MethodInfo target = typeof(RustLockstepFuzzer).GetMethod(nameof(SpikeFight), BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public)
            ?? throw new MissingMethodException("RustLockstepFuzzer.SpikeFight");
        MethodInfo prefix = typeof(RustLockstepFuzzer).GetMethod(nameof(SpikeFightPrefix), BindingFlags.Static | BindingFlags.NonPublic)!;
        h.Patch(target, prefix: new HarmonyMethod(prefix) { priority = Priority.First });
        PatchCombatEnd();
    }

    internal static void UninstallLaplaceCombat()
    {
        new Harmony(EndHarmonyId).UnpatchAll(EndHarmonyId);
    }

    private static bool SpikeFightPrefix(SpikeCombat sc, RunShell shell, CombatRoom room, ref JsonObject __result)
    {
        __result = LaplaceFight(sc, shell, room);
        return false;
    }

    internal static void LaplaceInitModLogger(string dir) => InitReplayModLogger(dir);

    private static double Ms(Stopwatch sw) => Math.Round(sw.Elapsed.TotalMilliseconds, 3);

    private static byte[] BuildSolveRequest(string requestId, string rootText, string policyText, int dop, bool injectPanic = false, string? extra = null)
    {
        StringBuilder sb = new(rootText.Length + policyText.Length + 256);
        sb.Append("{\"requestId\":").Append(System.Text.Json.JsonSerializer.Serialize(requestId))
          .Append(",\"liveState\":").Append(rootText)
          .Append(",\"policy\":").Append(policyText)
          .Append(",\"maxDegreeOfParallelism\":").Append(dop)
          .Append(",\"returnFinalState\":true");
        if (injectPanic) sb.Append(",\"debugInjectPanic\":true");
        if (extra != null) sb.Append(',').Append(extra);
        sb.Append('}');
        return Encoding.UTF8.GetBytes(sb.ToString());
    }

    /// <summary>对象键按序数排序后的紧凑 JSON（只用于算指纹）。</summary>
    private static string SortedJson(JsonNode? n) => n switch
    {
        JsonObject o => "{" + string.Join(",", o.OrderBy(kv => kv.Key, StringComparer.Ordinal)
            .Select(kv => System.Text.Json.JsonSerializer.Serialize(kv.Key) + ":" + SortedJson(kv.Value))) + "}",
        JsonArray a => "[" + string.Join(",", a.Select(SortedJson)) + "]",
        null => "null",
        _ => n.ToJsonString(),
    };

    /// <summary>去掉计时字段后的规范化响应（确定性比较用）。</summary>
    private static string CanonicalSolve(JsonObject? resp)
    {
        if (resp == null) return "";
        JsonObject c = (JsonObject)resp.DeepClone();
        c.Remove("elapsedMs");
        c.Remove("requestId");
        if (c["solution"]?["stats"] is JsonObject st) st.Remove("elapsedMs");
        return c.ToJsonString();
    }

    private static JsonObject LaplaceFight(SpikeCombat sc, RunShell shell, CombatRoom room)
    {
        MainLoopContext loop = shell.Loop;
        int fightNo = sc.Fights++;
        int global = LaplaceHost.GlobalCombats++;
        string work = Path.Combine(sc.WorkDir, $"fight-{fightNo:D3}");
        JsonObject res = new()
        {
            ["run"] = LaplaceHost.RunLabel, ["fight"] = fightNo, ["global"] = global,
            ["encounter"] = room.Encounter.Id.Entry, ["roomType"] = room.RoomType.ToString(), ["floor"] = RunShell.S.TotalFloor,
            ["solveMode"] = LaplaceHost.Solve, ["replayMode"] = LaplaceHost.Replay,
        };
        JsonObject t = new();
        res["t"] = t;
        try
        {
            FightInner(sc, shell, room, loop, work, res, t);
        }
        finally
        {
            _endWatchPlayer = null;
            LaplaceHost.AfterCombat?.Invoke(res);
        }
        return res;
    }

    private static void FightInner(SpikeCombat sc, RunShell shell, CombatRoom room, MainLoopContext loop, string work, JsonObject res, JsonObject t)
    {
        CombatState combat = room.CombatState;
        Player player = LocalContext.GetMe(combat)!;
        Stopwatch sw = Stopwatch.StartNew();
        WaitPlayable(shell, combat, player);
        t["waitPlayable"] = Ms(sw);
        if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
        {
            res["status"] = "开局即结束";
            return;
        }
        res["start"] = $"{player.Creature.CurrentHp}/{player.Creature.MaxHp}";

        // ---- 抓状态 ----
        Stats stats = new();
        sw.Restart();
        InCombatRustHostMetadata meta0 = InCombatLiveStateCapturer.CaptureHostMetadata(combat);
        int imc = meta0.InitialEncounterMonsterCount;
        HostCtx hctx = new(meta0.ActIndex, meta0.MapCol, meta0.MapRow);
        JsonObject? root = TryCaptureJson(combat, imc, stats, out string? capFail);
        if (root != null)
        {
            root["actIndex"] = meta0.ActIndex;
            root["mapCol"] = meta0.MapCol;
            root["mapRow"] = meta0.MapRow;
        }
        t["capture"] = Ms(sw);
        if (root == null)
        {
            res["status"] = "抓取失败";
            res["error"] = capFail;
            throw new InvalidOperationException($"抓取失败：{capFail}");
        }

        // ---- 构造请求（JSON 序列化） ----
        sw.Restart();
        string rootText = root.ToJsonString();
        bool boss = root["roomType"]?.GetValue<string>() == "Boss";
        string policyText = boss ? LaplaceHost.PolicyBoss : LaplaceHost.PolicyNormal;
        string requestId = $"{LaplaceHost.RunLabel}/f{res["fight"]}";
        byte[] req = LaplaceHost.Solve == "inproc" ? BuildSolveRequest(requestId, rootText, policyText, LaplaceHost.Dop) : [];
        t["buildRequest"] = Ms(sw);
        res["rootSha"] = RunShell.Sha(rootText);
        res["rootBytes"] = rootText.Length;
        res["policy"] = boss ? "prod-boss" : "prod";

        if (LaplaceHost.FaultTest && LaplaceHost.Solve == "inproc" && LaplaceHost.FaultResult == null)
            LaplaceHost.FaultResult = RunFaultTest(rootText, policyText, requestId);

        // ---- 求解 ----
        JsonArray actions;
        JsonObject? solveTerminal = null;
        sw.Restart();
        if (LaplaceHost.Solve == "inproc")
        {
            KernelSolveResult r = LaplaceHost.Bridge!.Solve(req);
            t["solve"] = Ms(sw);
            t["solveCall"] = Math.Round(r.CallMs, 3);
            t["solveParse"] = Math.Round(r.ParseMs, 3);
            t["solveRust"] = Math.Round(r.RustElapsedMs, 3);
            res["solveStatus"] = r.Status.ToString();
            res["responseBytes"] = r.ResponseBytes;
            if (r.ErrorCode != null) res["solveErrorCode"] = r.ErrorCode;
            if (r.Error != null) res["solveError"] = Trim(r.Error, 300);
            if (r.Status is not (KernelSolveStatus.Won or KernelSolveStatus.Lost) || r.Actions == null)
            {
                res["status"] = "求解失败";
                throw new InvalidOperationException($"求解失败：{r.Status} {r.ErrorCode} {r.Error}");
            }
            actions = r.Actions;
            JsonObject sol = r.Response!["solution"]!.AsObject();
            res["claim"] = $"{(r.Status == KernelSolveStatus.Won ? "胜" : "负")}/hpLost{r.Response["hpLost"]}";
            res["claimWon"] = r.Status == KernelSolveStatus.Won;
            // 只存基本值：解析出来的 JsonValue（含 DeepClone 的结果）背后挂着整份响应的 JsonDocument，存进记录会把整份响应留在堆上。
            res["nodes"] = sol["nodesExpanded"]?.GetValue<long>();
            res["finalStateConsistent"] = r.Response["finalStateCheck"]?["consistent"]?.GetValue<bool>();
            solveTerminal = r.Response["finalState"]?["terminalSummary"] as JsonObject;
        }
        else
        {
            Directory.CreateDirectory(work);
            string rootPath = Path.Combine(work, "root.json");
            File.WriteAllText(rootPath, rootText);
            string outPath = Path.Combine(work, "bench.json");
            string pol = Path.Combine(LaplaceHost.Repo, "tools/policy-lab/policies");
            List<string> args = ["bench", rootPath, "--policy", Path.Combine(pol, "prod.json"), "--boss-policy", Path.Combine(pol, "prod-boss.json"), "--dop", LaplaceHost.Dop.ToString(), "-o", outPath];
            (int rc, string _, string se) = Exec(LaplaceHost.Sts2, args, stats);
            t["solve"] = Ms(sw);
            if (rc != 0 || !File.Exists(outPath))
            {
                res["status"] = "求解失败";
                res["solveError"] = Trim(se.Trim(), 300);
                throw new InvalidOperationException($"求解失败：{Trim(se.Trim(), 300)}");
            }
            JsonObject r0 = JsonNode.Parse(File.ReadAllText(outPath))!["roots"]![0]!.AsObject();
            if (r0["error"] != null)
            {
                res["status"] = "求解失败";
                res["solveError"] = r0["error"]!.ToJsonString();
                throw new InvalidOperationException($"求解失败：{r0["error"]}");
            }
            actions = r0["actions"]!.AsArray();
            bool won = r0["won"]?.GetValue<bool>() == true;
            res["solveStatus"] = won ? "Won" : "Lost";
            // bench 的 hpLost 与常驻响应的 hpLost 都是 solution.stats.hpLost（bench 先减后加根的累计掉血）。
            res["claim"] = $"{(won ? "胜" : "负")}/hpLost{r0["hpLost"]}";
            res["claimWon"] = won;
            res["nodes"] = r0["nodesExpanded"]?.GetValue<long>();
        }
        LaplaceHost.RunSolveMs += t["solve"]!.GetValue<double>();
        string actionsText = actions.ToJsonString();
        // 路线指纹按键排序后的规范 JSON 算：sts2 bench 经 serde_json::to_value 输出（键按字母排），常驻响应按结构体字段次序，
        // 内容相同、键序不同。
        res["routeSha"] = RunShell.Sha(SortedJson(actions));
        res["routeSteps"] = actions.Count;
        if (res["claimWon"]?.GetValue<bool>() != true)
        {
            // 不让一局跑到死亡（死亡分支的写盘路径另有任务在核对）：求解器自称败局时不回放，中止这一局。
            res["status"] = "求解自称败局，未回放";
            throw new InvalidOperationException("求解器自称败局，按约定不回放、中止这一局");
        }

        // ---- 回放 ----
        _endWatchPlayer = player;
        _endSnapshot = null;
        _endExtra = null;
        _genPotions.Clear();
        Dictionary<string, int> liveStartRun = RunRngCounters(player);
        Dictionary<string, int> liveStartPlayer = PlayerRngCounters(player);
        Stopwatch replaySw = Stopwatch.StartNew();
        Options o = new() { Sts2 = LaplaceHost.Sts2, OutDir = work, Anchor = "fight", Chain = "replay", StepCmd = "step-host", MaxReproPerClass = 0 };
        JsonArray? traceSteps = null;
        JsonObject rustCur;
        double kernelMs = 0, stepParseMs = 0;
        if (LaplaceHost.Replay == "inproc")
        {
            Stopwatch tw = Stopwatch.StartNew();
            // compact：每个响应只留回放要读的键（牌堆里的牌与候选牌、生物、药水栏、待决选择、终局摘要），体积约减半。
            byte[] treq = Encoding.UTF8.GetBytes($"{{\"state\":{rootText},\"actions\":{actionsText},\"compact\":{(LaplaceHost.TraceFull ? "false" : "true")}}}");
            RouteTraceResult tr = LaplaceHost.Bridge!.RouteTrace(treq);
            kernelMs = tw.Elapsed.TotalMilliseconds;
            t["traceCall"] = Math.Round(tr.CallMs, 3);
            t["traceParse"] = Math.Round(tr.ParseMs, 3);
            t["traceRust"] = Math.Round(tr.RustElapsedMs, 3);
            res["traceBytes"] = tr.ResponseBytes;
            if (tr.Response == null || tr.Response["outcome"]?.GetValue<string>() != "Ok" || tr.Response["initial"]?["state"] is not JsonObject rk0)
            {
                res["status"] = "Rust 根导入失败";
                res["error"] = tr.Error ?? $"{tr.Response?["errorCode"]} {tr.Response?["error"]}";
                throw new InvalidOperationException($"路线逐步信息失败：{res["error"]}");
            }
            traceSteps = tr.Response["steps"]!.AsArray();
            rustCur = rk0;
        }
        else
        {
            Directory.CreateDirectory(work);
            double before = stats.RustMs;
            JsonObject? r0s = CallStep(o, hctx, new JsonObject { ["state"] = root.DeepClone(), ["actions"] = new JsonArray() },
                Path.Combine(work, "req.json"), Path.Combine(work, "rk1.json"), stats);
            kernelMs += stats.RustMs - before;
            if (r0s?["outcome"]?.GetValue<string>() != "Ok" || r0s["state"] is not JsonObject rk)
            {
                res["status"] = "Rust 根导入失败";
                res["error"] = $"{r0s?["errorCode"]} {r0s?["error"]}";
                throw new InvalidOperationException($"Rust 根导入失败：{res["error"]}");
            }
            rustCur = (JsonObject)rk.DeepClone();
        }

        JsonArray prefix = [];
        HotCombatOutcome live = HotCombatOutcome.Ongoing;
        string status = "completed";
        int executed = 0;
        JsonObject? rustLast = null;
        double liveMs = 0;
        List<string> notes = [];
        for (int k = 0; k < actions.Count; k++)
        {
            JsonObject act = actions[k]!.AsObject();
            JsonObject? rustResp;
            List<RustWindow> windows;
            string? rustErr;
            if (traceSteps != null)
            {
                Stopwatch ks = Stopwatch.StartNew();
                rustResp = RustRouteStepFromTrace(traceSteps, k, act, out windows, out rustErr);
                stepParseMs += ks.Elapsed.TotalMilliseconds;
            }
            else
            {
                double before = stats.RustMs;
                rustResp = RunRustRouteStep(o, hctx, root, prefix, act, stats, work, out windows, out rustErr);
                kernelMs += stats.RustMs - before;
            }
            if (rustResp == null)
            {
                status = "rust_route_broken";
                res["stop"] = $"s{k} {rustErr}";
                break;
            }
            RealCombatAction? la = MapRouteAction(combat, player, rustCur, act, out string? why, out string? mapNote);
            if (la == null)
            {
                status = "live_map_fail";
                res["stop"] = $"s{k} {why}";
                break;
            }
            if (mapNote != null) notes.Add($"s{k} {mapNote}");
            RouteCardSelector selector = new(windows, player);
            Stopwatch lsw = Stopwatch.StartNew();
            try
            {
                using (RunManager.Instance.CardSelectorStack.PushSelector(player, selector))
                    live = RealCombatDriver.RunRealCombatAction(loop, combat, la.Value, externalErrorProbe: () => selector.LastError);
            }
            catch (Exception ex)
            {
                Exception e = ex;
                while (e is TargetInvocationException or AggregateException && e.InnerException != null) e = e.InnerException;
                status = selector.LastError != null ? "pick_map_fail" : "live_rejected";
                res["stop"] = $"s{k} {(selector.LastError?.Message ?? $"{e.GetType().Name}: {Trim(e.Message, 300)}")}";
                break;
            }
            liveMs += lsw.Elapsed.TotalMilliseconds;
            foreach (string n in selector.Notes) notes.Add($"s{k} {n}");
            if (selector.UnconsumedNonForced > 0) notes.Add($"s{k} 路线有 {selector.UnconsumedNonForced} 个选择窗口真游戏未问");
            executed++;
            prefix.Add(act.DeepClone());
            rustLast = rustResp;
            if (rustResp["state"] is JsonObject rk1) rustCur = traceSteps != null ? rk1 : (JsonObject)rk1.DeepClone();
            string rOut = rustResp["outcome"]!.GetValue<string>();
            if (live != HotCombatOutcome.Ongoing || rOut == "CombatEnded")
            {
                if (k + 1 < actions.Count) notes.Add($"s{k} 战斗已结束（真游戏 {live}，Rust {rOut}），路线还剩 {actions.Count - k - 1} 步");
                break;
            }
        }
        replaySw.Stop();
        if (status == "completed" && live == HotCombatOutcome.Ongoing) status = "route_unfinished";
        t["replay"] = Ms(replaySw);
        t["replayLive"] = Math.Round(liveMs, 3);
        t["replayKernel"] = Math.Round(kernelMs, 3);
        if (traceSteps != null) t["replayStepParse"] = Math.Round(stepParseMs, 3);
        res["status"] = status;
        res["executed"] = executed;
        res["live"] = live.ToString();
        res["rustOutcome"] = rustLast?["outcome"]?.GetValue<string>();
        res["endHp"] = $"{player.Creature.CurrentHp}/{player.Creature.MaxHp}";
        if (notes.Count > 0) res["notes"] = new JsonArray(notes.Take(20).Select(n => (JsonNode)n).ToArray());
        if (LaplaceHost.Replay == "sub") res["stepHostCalls"] = stats.RustCalls;

        // ---- 终局比较 ----
        sw.Restart();
        bool dead = player.Creature.CurrentHp <= 0 || live is HotCombatOutcome.Defeat or HotCombatOutcome.EventDefeat;
        bool liveWon = live == HotCombatOutcome.Victory && !dead;
        res["liveWon"] = liveWon;
        Dictionary<string, object?> liveExtra = _endExtra ?? LiveTerminalExtra(player, null);
        Dictionary<string, object?>? atEnd = _endSnapshot;
        if (atEnd != null) res["liveAtEnd"] = $"{atEnd["hp"]}/{atEnd["maxHp"]}/g{atEnd["gold"]}";
        if (rustLast?["terminalSummary"] is JsonObject tsum)
        {
            JsonObject cmp = new();
            try
            {
                Dictionary<string, object?> c = CompareTerminalSummary(tsum, liveExtra, liveStartRun, liveStartPlayer, liveWon);
                cmp = System.Text.Json.JsonSerializer.SerializeToNode(c)!.AsObject();
            }
            catch (Exception ex)
            {
                cmp["error"] = $"{ex.GetType().Name}: {Trim(ex.Message, 200)}";
            }
            // 结局（胜负与战斗结束那一刻的生命、最大生命、金币）：真游戏 Hook.AfterCombatEnd 入口 vs 内核摘要的 end。
            List<string> od = [];
            if (tsum["won"]?.GetValue<bool>() != liveWon) od.Add($"胜负 Rust {tsum["won"]} 真游戏 {liveWon}");
            if (atEnd != null)
            {
                int rh = tsum["hp"]!["end"]!.GetValue<int>(), rm = tsum["maxHp"]!["end"]!.GetValue<int>(), rg = tsum["gold"]!["end"]!.GetValue<int>();
                if (rh != (int)atEnd["hp"]! || rm != (int)atEnd["maxHp"]! || rg != (int)atEnd["gold"]!)
                    od.Add($"生命/最大生命/金币 Rust {rh}/{rm}/{rg} 真游戏 {atEnd["hp"]}/{atEnd["maxHp"]}/{atEnd["gold"]}");
            }
            else od.Add("没有 AfterCombatEnd 快照");
            cmp["outcome"] = new JsonObject { ["ok"] = od.Count == 0, ["diffs"] = new JsonArray(od.Select(x => (JsonNode)x).ToArray()) };
            string[] items = ["outcome", "rngRun", "rngPlayer", "deck", "deckFields", "relicCounters", "potions", "recoverableGold"];
            List<string> bad = items.Where(k => cmp[k]?["ok"]?.GetValue<bool>() != true).ToList();
            res["summaryOk"] = bad.Count == 0;
            if (bad.Count > 0) res["summaryBad"] = new JsonArray(bad.Select(x => (JsonNode)x).ToArray());
            res["summaryCmp"] = cmp;
            if (solveTerminal != null)
                res["traceSummaryEqualsSolve"] = JsonNode.DeepEquals(solveTerminal, tsum);
        }
        else
        {
            res["summaryOk"] = false;
            res["summaryBad"] = new JsonArray("没有内核终局摘要");
        }
        t["compare"] = Ms(sw);

        if (status != "completed")
        {
            if (LaplaceHost.Solve == "inproc" || LaplaceHost.KeepFiles)
            {
                Directory.CreateDirectory(work);
                File.WriteAllText(Path.Combine(work, "root.json"), rootText);
                File.WriteAllText(Path.Combine(work, "actions.json"), actionsText);
            }
            throw new InvalidOperationException($"回放没走完：{status} {res["stop"]}");
        }
    }

    /// <summary>
    /// 与 <see cref="RunRustRouteStep"/> 逐行同一逻辑，只是每个窗口的 Rust 响应取自 sts2_rs_route_trace 的第 k 步
    /// （probes[w] 对应「带前 w 个选择」的请求，response 对应「带全部选择」的请求），不起子进程。
    /// </summary>
    private static JsonObject? RustRouteStepFromTrace(JsonArray steps, int k, JsonObject act, out List<RustWindow> windows, out string? err)
    {
        windows = [];
        err = null;
        JsonObject? entry = k < steps.Count ? steps[k] as JsonObject : null;
        JsonArray? probes = entry?["probes"] as JsonArray;
        JsonArray? choices = act["choices"] as JsonArray;
        int n = choices?.Count ?? 0;
        for (int w = 0; w <= n; w++)
        {
            JsonObject? resp = w < n
                ? (probes != null && w < probes.Count ? probes[w] as JsonObject : null)
                : entry?["response"] as JsonObject;
            string outcome = resp?["outcome"]?.GetValue<string>() ?? "NoResponse";
            if (outcome is "Error" or "Unsupported" or "NoResponse")
            {
                err = $"Rust {outcome} {resp?["errorCode"]?.GetValue<string>()}: {Trim(resp?["error"]?.GetValue<string>() ?? "", 200)}";
                return null;
            }
            if (w == n)
            {
                if (outcome == "NeedsChoice")
                {
                    err = $"Rust 还要第 {n + 1} 个选择（{resp!["pendingChoice"]?["sourceId"]}），路线只给了 {n} 个";
                    return null;
                }
                return resp;
            }
            if (outcome != "NeedsChoice")
            {
                err = $"路线给了 {n} 个选择，当前内核只问了 {w} 个";
                return null;
            }
            JsonObject pc = resp!["pendingChoice"]!.AsObject();
            JsonArray cands = pc["candidates"]!.AsArray();
            Dictionary<int, RustCardIdentity> ids = IndexRustCards(resp["state"]!.AsObject(), resp["derived"]?["costs"] as JsonObject);
            List<RustPick> picks = [];
            foreach (JsonNode? ix in choices![w]!.AsArray())
            {
                int ci = ix!.GetValue<int>();
                if (ci < 0 || ci >= cands.Count)
                {
                    err = $"路线第 {w + 1} 个选择的下标 {ci} 超出候选数 {cands.Count}";
                    return null;
                }
                int h = cands[ci]!.GetValue<int>();
                if (!ids.TryGetValue(h, out RustCardIdentity? id))
                {
                    err = $"Rust 候选牌柄 {h} 不在状态里";
                    return null;
                }
                picks.Add(new RustPick(id.Pile, id.Rank, id.Key, ci));
            }
            windows.Add(new RustWindow(pc["minCount"]!.GetValue<int>(), pc["maxCount"]!.GetValue<int>(), cands.Count,
                pc["canSkip"]?.GetValue<bool>() ?? false, $"{pc["sourceId"]?.GetValue<string>() ?? "?"}@{pc["sourcePile"]?.GetValue<string>() ?? "?"}", picks));
        }
        return null;
    }

    /// <summary>
    /// 第 5 条的故障注入（只在第一场战斗做一次）：正常求解 A → 注入 panic → 正常求解 B（应与 A 逐字相同，句柄照常可用）
    /// → 不认识的遗物（不支持）→ 不认识的顶层键（请求不合法）→ 句柄信息。宿主进程不应崩。
    /// </summary>
    private static JsonObject RunFaultTest(string rootText, string policyText, string requestId)
    {
        RustKernelBridge b = LaplaceHost.Bridge!;
        JsonObject r = new();
        KernelSolveResult a = b.Solve(BuildSolveRequest(requestId + "/A", rootText, policyText, LaplaceHost.Dop));
        r["before"] = $"{a.Status} nodes={a.Response?["solution"]?["nodesExpanded"]}";
        KernelSolveResult p = b.Solve(BuildSolveRequest(requestId + "/panic", rootText, policyText, LaplaceHost.Dop, injectPanic: true));
        r["panic"] = new JsonObject { ["status"] = p.Status.ToString(), ["errorCode"] = p.ErrorCode, ["error"] = Trim(p.Error ?? "", 200), ["requestId"] = p.Response?["requestId"]?.DeepClone() };
        r["infoAfterPanic"] = b.Info();
        KernelSolveResult a2 = b.Solve(BuildSolveRequest(requestId + "/A", rootText, policyText, LaplaceHost.Dop));
        r["after"] = $"{a2.Status} nodes={a2.Response?["solution"]?["nodesExpanded"]}";
        r["afterEqualsBefore"] = CanonicalSolve(a.Response) == CanonicalSolve(a2.Response);
        JsonObject bad = JsonNode.Parse(rootText)!.AsObject();
        bad["relics"]!.AsArray().Add(new JsonObject
        {
            ["relicId"] = "RELIC.NOT_A_REAL_RELIC", ["isWax"] = false, ["isMelted"] = false, ["stackCount"] = 1, ["floorAddedToDeck"] = 1, ["privateFields"] = new JsonObject(),
        });
        KernelSolveResult u = b.Solve(BuildSolveRequest(requestId + "/unsupported", bad.ToJsonString(), policyText, LaplaceHost.Dop));
        r["unsupported"] = new JsonObject { ["status"] = u.Status.ToString(), ["errorCode"] = u.ErrorCode, ["error"] = Trim(u.Error ?? "", 200) };
        KernelSolveResult iv = b.Solve(BuildSolveRequest(requestId + "/invalid", rootText, policyText, LaplaceHost.Dop, extra: "\"notAField\":1"));
        r["invalidRequest"] = new JsonObject { ["status"] = iv.Status.ToString(), ["errorCode"] = iv.ErrorCode, ["error"] = Trim(iv.Error ?? "", 200) };
        KernelSolveResult a3 = b.Solve(BuildSolveRequest(requestId + "/A", rootText, policyText, LaplaceHost.Dop));
        r["afterAllEqualsBefore"] = CanonicalSolve(a.Response) == CanonicalSolve(a3.Response);
        r["infoEnd"] = b.Info();
        Console.WriteLine($"[fault-test] {r.ToJsonString()}");
        return r;
    }
}
