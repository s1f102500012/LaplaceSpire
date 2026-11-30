using System.Diagnostics;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using CombatSolver;
using CombatSolver.HotKernel;
using HarmonyLib;
using MegaCrit.Sts2.Core.Hooks;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.TestSupport;

namespace OfflineSearchHarness;

/// <summary>
/// 回放给定路线（--replay-routes）：把 Rust 求解器给出的整条路线放回真游戏里走一遍。
///
/// - 真游戏：用 <see cref="BundleRestorer"/> 把恢复语料的原局带到第 1 回合可操作（与 --versus --bundles 同一流程），
///   然后逐步执行路线。
/// - Rust：从路线求解时的同一个根状态（宿主请求平铺成的根，见 tools/batch_bench.py prepare-host）出发，
///   每步以「根 + 已走过的全部动作 + 本步」一次 sts2 step-host 请求连走（与 --anchor fight --chain replay 相同），
///   从不按真游戏重新对齐：Rust 走的就是路线本身。
/// - 映射（Rust 动作 → 真游戏动作，柄号取 Rust 当前状态 R_k）：
///   出牌 = R_k 手牌里该牌柄的位置，真游戏同位置的牌身份键（PickMapping 的键，不含费用）必须相同；
///   同位置不同就按「同键名次」找（第几张同键副本），仍找不到即映射失败；
///   目标 = R_k 里该生物的 combatId（玩家记为无目标，同上游 BindToLiveAction）；药水 = 槽位 + 药水 ID。
///   选牌：先逐窗口问 Rust，记下路线每个窗口选中的牌在 NeedsChoice 那一刻的（牌堆、身份键、同键名次 / 生成候选下标），
///   真游戏每次调选择器时按同一身份在候选里找（<see cref="RouteCardSelector"/>）。
///   任何一处映射不上：报出原因并停在这一步，不猜。
/// - 每步比较 R_{k+1} 与 S_{k+1}（复用 --lockstep 的 CompareStep：diff-state --canonical、实际费用、三层分层），
///   记第一处实质分歧；最后比较结局（胜负、终局生命、最大生命、金币、药水）。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    private sealed class ReplayOptions
    {
        public string RoutesFile = "";
        public string BundlesDir = "";
        public string Sts2 = "";
        public string? IgnoreFile;
        public string OutDir = Path.GetFullPath("replay-out");
        public HashSet<string>? Only;
        public HashSet<string>? Sources;
        public int MaxSteps = 600;
    }

    /// <summary>路线某一步里 Rust 的一个选择窗口：路线选中的候选（身份）与窗口约束。</summary>
    private sealed record RustWindow(int Min, int Max, int CandCount, bool CanSkip, string Source, List<RustPick> Picks)
    {
        public bool Forced => CandCount <= Min;
    }

    private sealed record RustPick(string Pile, int Rank, string Key, int CandIndex)
    {
        public override string ToString() => $"{Pile}#{Rank} c{CandIndex} {Key}";
    }

    /// <summary>
    /// 真游戏选择器：按路线在 Rust 侧记下的窗口，逐窗口用身份键 + 牌堆 + 同键名次（生成候选用候选下标）在真游戏候选里找牌。
    /// - Rust 强制窗口（候选 ≤ 最少选数）真游戏一般不调选择器（原版自动全选）：对不上时跳过它试下一个。
    /// - 真游戏强制窗口（候选 ≤ 最少选数，只因要求手动确认才调了选择器）Rust 没有对应：照原版全选，不消耗 Rust 窗口。
    /// - 其余对不上：记错误并抛出，RunRealCombatAction 经 externalErrorProbe 停下。
    /// </summary>
    private sealed class RouteCardSelector(List<RustWindow> windows, Player player) : ICardSelector
    {
        private int _cursor;
        public Exception? LastError { get; private set; }
        public List<string> Notes { get; } = [];
        public List<string> LiveWindows { get; } = [];
        public int Consumed => _cursor;
        public int UnconsumedNonForced => windows.Skip(_cursor).Count(static w => !w.Forced);

        public Task<IEnumerable<CardModel>> GetSelectedCards(IEnumerable<CardModel> options, int minSelect, int maxSelect)
        {
            List<CardModel> opt = options.ToList();
            List<LiveCardIdentity> ids = opt.Select(c => IdentifyLiveCard(player, c, opt)).ToList();
            LiveWindows.Add($"min={minSelect} max={maxSelect} opts={opt.Count}");
            string? why = null;
            while (_cursor < windows.Count)
            {
                RustWindow w = windows[_cursor];
                List<int>? sel = MatchRustWindow(w, ids, out why);
                if (sel != null && (sel.Count < minSelect || sel.Count > maxSelect))
                {
                    why = $"路线选 {sel.Count} 张，真游戏窗口要求 {minSelect}–{maxSelect} 张";
                    sel = null;
                }
                if (sel != null)
                {
                    _cursor++;
                    return Task.FromResult<IEnumerable<CardModel>>(sel.Select(i => opt[i]).ToList());
                }
                if (w.Forced)
                {
                    Notes.Add($"Rust 强制窗口 {w.Source} 真游戏未问，跳过");
                    _cursor++;
                    continue;
                }
                break;
            }
            if (opt.Count <= minSelect)
            {
                Notes.Add($"真游戏强制窗口（{opt.Count} 张 ≤ 最少 {minSelect}）Rust 没有对应，按原版全选");
                return Task.FromResult<IEnumerable<CardModel>>(opt);
            }
            string msg = _cursor >= windows.Count
                ? $"选牌映射失败:真游戏多出一个选择窗口（min={minSelect} max={maxSelect} 候选 {opt.Count}），路线里没有对应的选择"
                : $"选牌映射失败:{why}";
            LastError ??= new LockstepChoiceMismatchException(msg);
            throw LastError;
        }

        public CardRewardSelection GetSelectedCardReward(IReadOnlyList<CardCreationResult> options, IReadOnlyList<CardRewardAlternative> alternatives)
            => throw (LastError ??= new LockstepChoiceMismatchException("选牌映射失败:战斗中出现了卡牌奖励选择（不支持）"));
    }

    private static List<int>? MatchRustWindow(RustWindow w, List<LiveCardIdentity> ids, out string? why)
    {
        why = null;
        List<int> sel = [];
        foreach (RustPick p in w.Picks)
        {
            int exact = -1, first = -1;
            for (int i = 0; i < ids.Count; i++)
            {
                if (sel.Contains(i) || ids[i].Pile != p.Pile || ids[i].Key != p.Key)
                    continue;
                if (first < 0)
                    first = i;
                if ((p.Pile != "none" && ids[i].Rank == p.Rank) || (p.Pile == "none" && i == p.CandIndex))
                {
                    exact = i;
                    break;
                }
            }
            int found = exact >= 0 ? exact : first;
            if (found < 0)
            {
                string id = p.Key[..p.Key.IndexOf('|')];
                List<string> same = ids.Where(x => x.Key.StartsWith(id + "|", StringComparison.Ordinal)).Select(static x => x.ToString()).ToList();
                why = $"路线 {w.Source} 选 {p}；真游戏同 ID 候选 {(same.Count == 0 ? "无" : string.Join(" / ", same))}";
                return null;
            }
            sel.Add(found);
        }
        return sel;
    }

    private static readonly JsonSerializerOptions LineJsonOpts = new() { WriteIndented = false };

    // ---------------- 战斗结束那一刻的快照 ----------------
    // 胜利时原版 EndCombatInternal 先 Hook.AfterCombatEnd（燃烧之血回血等）、再 AfterCombatVictory，之后才回到宿主；
    // Rust 的 CombatEnded 状态与求解器口径都不含这些战后结算。所以在 Hook.AfterCombatEnd 入口（Harmony 前缀）
    // 记下玩家的生命、最大生命、金币、药水，作为与 Rust 对比的「战斗结束时」结局；战后的变化另列。
    private const string EndHarmonyId = "OfflineSearchHarness.ReplayRoutes.CombatEnd";
    private static Player? _endWatchPlayer;
    private static Dictionary<string, object?>? _endSnapshot;

    private static void AfterCombatEndPrefix()
    {
        if (_endWatchPlayer is { } p && _endSnapshot == null)
            _endSnapshot = LiveBrief(null, p);
    }

    private static Harmony PatchCombatEnd()
    {
        MethodInfo target = typeof(Hook).GetMethod("AfterCombatEnd", BindingFlags.Static | BindingFlags.Public)
            ?? throw new MissingMethodException("Hook.AfterCombatEnd");
        MethodInfo prefix = typeof(RustLockstepFuzzer).GetMethod(nameof(AfterCombatEndPrefix), BindingFlags.Static | BindingFlags.NonPublic)!;
        Harmony h = new(EndHarmonyId);
        h.Patch(target, prefix: new HarmonyMethod(prefix) { priority = Priority.First });
        return h;
    }

    public static int RunReplayRoutes(string[] args)
    {
        ReplayOptions ro = new();
        for (int i = 0; i < args.Length; i++)
        {
            string key = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{key} 缺少参数");
            switch (key)
            {
                case "--routes": ro.RoutesFile = Path.GetFullPath(Next()); break;
                case "--bundles": ro.BundlesDir = Path.GetFullPath(Next()); break;
                case "--sts2": ro.Sts2 = Path.GetFullPath(Next()); break;
                case "--ignore-file": ro.IgnoreFile = Path.GetFullPath(Next()); break;
                case "--out": ro.OutDir = Path.GetFullPath(Next()); break;
                case "--only": ro.Only = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                case "--sources": ro.Sources = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                case "--max-steps": ro.MaxSteps = Math.Max(1, int.Parse(Next())); break;
                default: throw new ArgumentException($"--replay-routes 未知选项：{key}");
            }
        }
        if (!File.Exists(ro.RoutesFile)) throw new FileNotFoundException($"找不到路线文件：{ro.RoutesFile}（用 --routes 指定）");
        if (!Directory.Exists(ro.BundlesDir)) throw new DirectoryNotFoundException($"找不到对局包目录：{ro.BundlesDir}（用 --bundles 指定）");
        if (!File.Exists(ro.Sts2)) throw new FileNotFoundException($"找不到 sts2：{ro.Sts2}（用 --sts2 指定）");
        if (ro.IgnoreFile != null && !File.Exists(ro.IgnoreFile)) throw new FileNotFoundException($"找不到忽略名单：{ro.IgnoreFile}");

        Directory.CreateDirectory(ro.OutDir);
        string work = Path.Combine(ro.OutDir, "work");
        Directory.CreateDirectory(work);
        Options o = new()
        {
            Sts2 = ro.Sts2, IgnoreFile = ro.IgnoreFile, OutDir = ro.OutDir,
            Anchor = "fight", Chain = "replay", StepCmd = "step-host", MaxReproPerClass = 0,
        };

        JsonArray routes = JsonNode.Parse(File.ReadAllText(ro.RoutesFile))!["routes"]!.AsArray();
        string resultsPath = Path.Combine(ro.OutDir, "results.jsonl");
        HashSet<string> done = new(StringComparer.Ordinal);
        if (File.Exists(resultsPath))
        {
            foreach (string line in File.ReadLines(resultsPath))
            {
                if (line.Trim().Length == 0) continue;
                JsonNode? n = JsonNode.Parse(line);
                done.Add($"{n!["name"]}|{n["source"]}");
            }
        }

        Console.WriteLine($"=== --replay-routes routes={routes.Count} done={done.Count} out={ro.OutDir} ===");
        Console.WriteLine($"sts2={ro.Sts2} bundles={ro.BundlesDir} ignore={ro.IgnoreFile ?? "(无)"}");
        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        InitReplayModLogger(Path.Combine(ro.OutDir, "logs"));

        Stats stats = new();
        Stopwatch total = Stopwatch.StartNew();
        Harmony endPatch = PatchCombatEnd();
        using StreamWriter results = new(resultsPath, append: true, new UTF8Encoding(false));
        using StreamWriter stepLog = new(Path.Combine(ro.OutDir, "steps.jsonl"), append: true, new UTF8Encoding(false));
        int idx = 0, ran = 0;
        try
        {
            foreach (JsonNode? rn in routes)
            {
                JsonObject route = rn!.AsObject();
                string name = route["name"]!.GetValue<string>();
                string source = route["source"]!.GetValue<string>();
                idx++;
                if (ro.Only != null && !ro.Only.Contains(name)) continue;
                if (ro.Sources != null && !ro.Sources.Contains(source)) continue;
                if (done.Contains($"{name}|{source}")) continue;
                Dictionary<string, object?> row = ReplayOne(o, ro, loop, route, idx, stats, work, stepLog);
                results.WriteLine(JsonSerializer.Serialize(row, LineJsonOpts));
                results.Flush();
                stepLog.Flush();
                ran++;
                Console.WriteLine($"[replay] {idx}/{routes.Count} {name} {source} | {row.GetValueOrDefault("status")} " +
                    $"live={row.GetValueOrDefault("liveSummary")} rust={row.GetValueOrDefault("rustSummary")} claim={row.GetValueOrDefault("claimSummary")} " +
                    $"firstDiv={row.GetValueOrDefault("firstDivergenceStep") ?? "-"} | {total.Elapsed.TotalSeconds:F1}s");
            }
        }
        finally
        {
            RealCombatDriver.CleanupActiveRun();
            endPatch.UnpatchAll(EndHarmonyId);
        }
        Console.WriteLine($"done ran={ran} in {total.Elapsed.TotalSeconds:F1}s rust_calls={stats.RustCalls}");
        return 0;
    }

    private static void InitReplayModLogger(string dir)
    {
        Directory.CreateDirectory(dir);
        PropertyInfo prop = typeof(Entry).GetProperty("Logger", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic)!;
        prop.GetSetMethod(nonPublic: true)!.Invoke(null, [new CombatSolverLog(dir)]);
    }

    // ---------------- 单条路线 ----------------

    private static Dictionary<string, object?> ReplayOne(Options o, ReplayOptions ro, MainLoopContext loop, JsonObject route, int idx,
        Stats stats, string work, StreamWriter stepLog)
    {
        string name = route["name"]!.GetValue<string>();
        string source = route["source"]!.GetValue<string>();
        string bundle = route["bundle"]!.GetValue<string>();
        JsonArray actions = route["actions"]!.AsArray();
        var row = new Dictionary<string, object?>
        {
            ["name"] = name, ["source"] = source, ["bundle"] = bundle, ["actions"] = actions.Count,
            ["claim"] = route["claim"]?.DeepClone(),
            ["restoreLevel"] = route["restoreLevel"]?.GetValue<string>(),
        };
        string routeDir = Path.Combine(ro.OutDir, "routes", $"{name}--{source}");
        Directory.CreateDirectory(routeDir);
        JsonObject root = JsonNode.Parse(File.ReadAllText(route["root"]!.GetValue<string>()))!.AsObject();
        HostCtx hctx = new(root["actIndex"]?.GetValue<int>() ?? 0, root["mapCol"]?.GetValue<int>() ?? 0, root["mapRow"]?.GetValue<int>() ?? 0);
        int imc = root["initialEncounterMonsterCount"]?.GetValue<int>() ?? 0;
        row["rustStart"] = StateBrief(root);
        row["claimSummary"] = ClaimBrief(route["claim"] as JsonObject);

        string status = "completed";
        string? stopReason = null;
        int? stopStep = null;
        int executed = 0, substSteps = 0, comparedSteps = 0;
        JsonObject? rustLast = null;
        List<string> notes = [];
        int liveUsePotion = 0;
        try
        {
            // ---- 真游戏：恢复原局到第 1 回合可操作（同 --versus --bundles） ----
            string bdir = Path.Combine(ro.BundlesDir, bundle);
            BundleRestorer.Restored r = BundleRestorer.Restore(loop, bdir, fixOrder: true, Path.Combine(work, "restore", bundle));
            if (r.ReadyReplayStatePath != null && !BundleRestorer.Turn1PilesMatch(r.Combat, r.ReadyReplayStatePath, out _))
                row["restoreStage2"] = BundleRestorer.FixTurn1Order(r.Combat, r.ReadyReplayStatePath, r.ReadyRunStatePath).ToJsonString();
            row["turn1PilesMatch"] = r.ReadyReplayStatePath != null && BundleRestorer.Turn1PilesMatch(r.Combat, r.ReadyReplayStatePath, out _);
            r.Dispose();
            CombatState combat = r.Combat;
            if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
                throw new InvalidOperationException("恢复后开局即结束");
            Player player = LocalContext.GetMe(combat)!;
            row["liveStart"] = LiveBrief(combat, player);
            _endWatchPlayer = player;
            _endSnapshot = null;

            // ---- 恢复忠实度：S_0 与路线求解时的根状态比 ----
            JsonObject? s0 = TryCaptureJson(combat, imc, stats, out string? fail0);
            if (s0 == null)
            {
                row["rootDiff"] = $"S_0 抓取失败:{fail0}";
            }
            else
            {
                string rootPath = Path.Combine(work, "root.json"), s0Path = Path.Combine(work, "s0.json");
                File.WriteAllText(rootPath, root.ToJsonString());
                File.WriteAllText(s0Path, s0.ToJsonString());
                DiffResult? d0 = RunDiff(o, rootPath, s0Path, stats);
                if (d0 != null)
                {
                    List<string> cls = d0.Diffs.Select(x => ClassOf(x.PlainPath)).Distinct().ToList();
                    row["rootDiffSubst"] = cls.Where(c => LayerOf(c) == Layer.Subst).ToList();
                    row["rootDiffOther"] = cls.Where(c => LayerOf(c) == Layer.Other).ToList();
                    row["rootDiffBook"] = cls.Where(c => LayerOf(c) == Layer.Book).Count();
                    if (d0.Diffs.Count > 0)
                        File.WriteAllText(Path.Combine(routeDir, "root-diff.json"), d0.RawJson);
                }
            }

            // ---- Rust：根状态导入（R_0） ----
            JsonObject? r0 = CallStep(o, hctx, new JsonObject { ["state"] = root.DeepClone(), ["actions"] = new JsonArray() },
                Path.Combine(work, "req.json"), Path.Combine(work, "rk1.json"), stats);
            if (r0?["outcome"]?.GetValue<string>() != "Ok" || r0["state"] is not JsonObject rk)
                throw new InvalidOperationException($"Rust 根状态导入失败：{r0?["errorCode"]} {r0?["error"]}");
            rustLast = r0;
            Chain chain = new() { AnchorState = root, RustCur = (JsonObject)rk.DeepClone(), AnchorReason = "开战" };
            JsonArray prefix = [];
            HotCombatOutcome liveOutcome = HotCombatOutcome.Ongoing;

            for (int k = 0; k < actions.Count; k++)
            {
                if (k >= ro.MaxSteps)
                {
                    status = "max_steps";
                    stopStep = k;
                    break;
                }
                JsonObject act = actions[k]!.AsObject();
                string kind = act["kind"]!.GetValue<string>();
                int turn = player.PlayerCombatState?.TurnNumber ?? -1;
                string entity = DescribeRouteAction(chain.RustCur, act);
                StepRecord rec = new(idx, name, k, turn, kind, entity, (act["choices"] as JsonArray)?.Count ?? 0);
                string stepTag = $"{Sanitize(name)}-{source}-s{k:D3}";

                // ---- Rust：逐窗口取路线的选牌身份，再整步执行 ----
                JsonObject? rustResp = RunRustRouteStep(o, hctx, root, prefix, act, stats, work, out List<RustWindow> windows, out string? rustErr);
                if (rustResp == null)
                {
                    status = "rust_route_broken";
                    stopReason = rustErr;
                    stopStep = k;
                    WriteStep(stepLog, rec, source, "rust_route_broken", rustErr, null);
                    // 取证：到这一步为止两边状态一致时，这个动作在真游戏里能不能执行（路线的选择拿不到 Rust 候选，只能不带选择试；
                    // 真游戏要选牌时记为选牌映射失败）。只记录，不再往下走。
                    RealCombatAction? probe = MapRouteAction(combat, player, chain.RustCur, act, out string? probeWhy, out _);
                    if (probe == null)
                    {
                        row["brokenStepLive"] = $"映射不上:{probeWhy}";
                    }
                    else
                    {
                        RouteCardSelector ps = new([], player);
                        try
                        {
                            using (RunManager.Instance.CardSelectorStack.PushSelector(player, ps))
                                RealCombatDriver.RunRealCombatAction(loop, combat, probe.Value, externalErrorProbe: () => ps.LastError);
                            row["brokenStepLive"] = "真游戏接受";
                        }
                        catch (Exception ex)
                        {
                            Exception e2 = ex;
                            while (e2 is TargetInvocationException or AggregateException && e2.InnerException != null)
                                e2 = e2.InnerException;
                            row["brokenStepLive"] = ps.LastError != null ? $"真游戏接受，停在选牌（{Trim(ps.LastError.Message, 120)}）"
                                : $"真游戏拒绝:{e2.GetType().Name}: {Trim(e2.Message, 200)}";
                        }
                    }
                    break;
                }

                // ---- 映射到真游戏动作 ----
                StepEnv env = new(Path.Combine(work, "sk.json"), new JsonObject(), imc);
                JsonObject? sk = TryCaptureJson(combat, imc, stats, out string? failK);
                File.WriteAllText(env.SkPath, sk?.ToJsonString() ?? "{}");
                if (sk != null) env = env with { Sk = sk };
                RealCombatAction? live = MapRouteAction(combat, player, chain.RustCur, act, out string? mapWhy, out string? mapNote);
                if (live == null)
                {
                    status = "live_map_fail";
                    stopReason = mapWhy;
                    stopStep = k;
                    WriteStep(stepLog, rec, source, "live_map_fail", mapWhy, null);
                    break;
                }
                if (mapNote != null) notes.Add($"s{k} {mapNote}");

                RouteCardSelector selector = new(windows, player);
                try
                {
                    using (RunManager.Instance.CardSelectorStack.PushSelector(player, selector))
                        liveOutcome = RealCombatDriver.RunRealCombatAction(loop, combat, live.Value, externalErrorProbe: () => selector.LastError);
                }
                catch (Exception ex)
                {
                    Exception rootEx = ex;
                    while (rootEx is TargetInvocationException or AggregateException && rootEx.InnerException != null)
                        rootEx = rootEx.InnerException;
                    bool pick = selector.LastError != null;
                    status = pick ? "pick_map_fail" : "live_rejected";
                    stopReason = pick ? selector.LastError!.Message : $"{rootEx.GetType().Name}: {Trim(rootEx.Message, 300)}";
                    stopStep = k;
                    WriteStep(stepLog, rec, source, status, stopReason, null);
                    break;
                }
                executed++;
                if (kind == "UsePotion") liveUsePotion++;
                foreach (string n in selector.Notes) notes.Add($"s{k} {n}");
                if (selector.UnconsumedNonForced > 0)
                    notes.Add($"s{k} 路线有 {selector.UnconsumedNonForced} 个选择窗口真游戏未问");

                // ---- 比较 R_{k+1} 与 S_{k+1} ----
                List<string>? subst = CompareStep(o, combat, player, imc, liveOutcome, env, chain, act, rustResp, stats, work, rec, stepTag);
                if (rec.Status is "compared" or "outcomeOnly") comparedSteps++;
                if (subst is { Count: > 0 })
                {
                    substSteps++;
                    if (row.GetValueOrDefault("firstDivergenceStep") == null)
                    {
                        row["firstDivergenceStep"] = k;
                        row["firstDivergenceTurn"] = turn;
                        row["firstDivergenceAction"] = entity;
                        row["firstDivergenceClasses"] = subst.Take(12).ToList();
                        SaveFirstDivergence(o, stats, routeDir, work, rec, k);
                    }
                }
                WriteStep(stepLog, rec, source, rec.Status, rec.Reason, subst);
                rustLast = rustResp;
                prefix.Add(act.DeepClone());
                if (rustResp["state"] is JsonObject rk1)
                    chain.RustCur = (JsonObject)rk1.DeepClone();

                string rOut = rustResp["outcome"]!.GetValue<string>();
                if (liveOutcome != HotCombatOutcome.Ongoing || rOut == "CombatEnded")
                {
                    if (k + 1 < actions.Count)
                        notes.Add($"s{k} 战斗已结束（真游戏 {liveOutcome}，Rust {rOut}），路线还剩 {actions.Count - k - 1} 步");
                    break;
                }
            }
            if (status == "completed" && liveOutcome == HotCombatOutcome.Ongoing && rustLast?["outcome"]?.GetValue<string>() != "CombatEnded")
                status = "route_unfinished";

            // ---- 结局 ----
            row["live"] = LiveFinal(combat, player, liveOutcome, liveUsePotion, row["liveStart"] as Dictionary<string, object?>, _endSnapshot);
        }
        catch (Exception ex)
        {
            Exception rootEx = ex;
            while (rootEx is TargetInvocationException or AggregateException && rootEx.InnerException != null)
                rootEx = rootEx.InnerException;
            status = "error";
            stopReason = $"{rootEx.GetType().Name}: {Trim(rootEx.Message, 300)}";
        }
        finally
        {
            _endWatchPlayer = null;
            RealCombatDriver.CleanupActiveRun();
        }
        row["status"] = status;
        row["stopReason"] = stopReason;
        row["stopStep"] = stopStep;
        row["executed"] = executed;
        row["comparedSteps"] = comparedSteps;
        row["substDiffSteps"] = substSteps;
        row["notes"] = notes.Take(40).ToList();
        if (rustLast != null)
            row["rust"] = RustFinal(rustLast, root, prefixCount: executed, actions);
        row["liveSummary"] = OutcomeBrief(row.GetValueOrDefault("live") as Dictionary<string, object?>);
        row["rustSummary"] = OutcomeBrief(row.GetValueOrDefault("rust") as Dictionary<string, object?>);
        return row;
    }

    /// <summary>
    /// Rust 侧一步：路线本步有 n 个选择时，先用前 0..n-1 个选择各请求一次拿到每个 NeedsChoice 窗口（记下路线选中的候选身份），
    /// 最后带全部选择请求一次，写 work/req.json 与 work/rk1.json（CompareStep 读后者）。返回最后的响应；路线在当前内核上走不通返回 null。
    /// </summary>
    private static JsonObject? RunRustRouteStep(Options o, HostCtx hctx, JsonObject root, JsonArray prefix, JsonObject act, Stats stats, string work,
        out List<RustWindow> windows, out string? err)
    {
        windows = [];
        err = null;
        JsonArray? choices = act["choices"] as JsonArray;
        int n = choices?.Count ?? 0;
        for (int w = 0; w <= n; w++)
        {
            JsonObject a = (JsonObject)act.DeepClone();
            if (w < n)
            {
                if (w == 0) a.Remove("choices");
                else a["choices"] = new JsonArray(choices!.Take(w).Select(static c => c!.DeepClone()).ToArray());
            }
            JsonArray acts = [];
            foreach (JsonNode? p in prefix) acts.Add(p!.DeepClone());
            acts.Add(a);
            JsonObject req = new() { ["state"] = root.DeepClone(), ["actions"] = acts };
            JsonObject? resp = CallStep(o, hctx, req, Path.Combine(work, "req.json"), Path.Combine(work, "rk1.json"), stats);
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
                // 路线给的选择比当前内核要的多：路线不是当前内核走出来的，按走不通处理。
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

    /// <summary>Rust 动作 → 真游戏动作（柄号取 R_k）。映射不上返回 null 与原因。</summary>
    private static RealCombatAction? MapRouteAction(CombatState combat, Player player, JsonObject rk, JsonObject act, out string? why, out string? note)
    {
        why = null;
        note = null;
        Creature? target = null;
        if (act["targetHandle"] is JsonValue tv && tv.TryGetValue(out int th))
        {
            JsonObject? rc = rk["creatures"]!.AsArray().FirstOrDefault(c => c!["handle"]!.GetValue<int>() == th)?.AsObject();
            if (rc == null)
            {
                why = $"R_k 里没有目标柄 {th}";
                return null;
            }
            if (rc["isPlayer"]?.GetValue<bool>() != true)
            {
                uint cid = rc["combatId"]!.GetValue<uint>();
                target = combat.GetCreature(cid);
                if (target == null)
                {
                    why = $"真游戏找不到目标 combatId={cid}";
                    return null;
                }
                if (!target.IsAlive)
                {
                    why = $"真游戏目标 combatId={cid} 已死";
                    return null;
                }
            }
        }
        switch (act["kind"]!.GetValue<string>())
        {
            case "EndTurn":
                return RealCombatAction.EndTurn();
            case "UsePotion":
            {
                int slot = act["potionSlot"]!.GetValue<int>();
                string? rp = (rk["player"]!["potionSlots"] as JsonArray) is { } ps && slot < ps.Count ? ps[slot]?.GetValue<string>() : null;
                PotionModel? lp = player.GetPotionAtSlotIndex(slot);
                if (lp == null || rp == null || !SameModelId(lp.Id.ToString(), rp))
                {
                    why = $"药水槽 {slot}：Rust {rp ?? "空"}，真游戏 {lp?.Id.ToString() ?? "空"}";
                    return null;
                }
                return RealCombatAction.UsePotion(lp, target);
            }
            case "PlayCard":
            {
                int h = act["cardHandle"]!.GetValue<int>();
                JsonArray rh = rk["player"]!["handHandles"]!.AsArray();
                int idx = rh.Select(static x => x!.GetValue<int>()).ToList().IndexOf(h);
                if (idx < 0)
                {
                    why = $"R_k 手牌里没有牌柄 {h}";
                    return null;
                }
                string key = JsonPlayIdentity(rk, idx);
                IReadOnlyList<CardModel> hand = player.PlayerCombatState!.Hand.Cards;
                if (idx < hand.Count && LiveIdentityKey(hand[idx], withCost: false) == key)
                    return RealCombatAction.PlayCard(hand[idx], target);
                // 同位置不是同一张（手牌已分歧）：按同键名次找第几张同样的牌。
                int rank = 0;
                for (int i = 0; i < idx; i++)
                    if (JsonPlayIdentity(rk, i) == key) rank++;
                int seen = 0;
                for (int i = 0; i < hand.Count; i++)
                {
                    if (LiveIdentityKey(hand[i], withCost: false) != key) continue;
                    if (seen++ == rank)
                    {
                        note = $"出牌按同键名次映射：Rust 手牌[{idx}] → 真游戏手牌[{i}] {key[..key.IndexOf('|')]}";
                        return RealCombatAction.PlayCard(hand[i], target);
                    }
                }
                why = $"真游戏手牌里没有第 {rank + 1} 张 {key}（Rust 手牌[{idx}]；真游戏手牌 {string.Join(",", hand.Select(static c => c.Id.Entry + (c.CurrentUpgradeLevel > 0 ? "+" + c.CurrentUpgradeLevel : "")))}）";
                return null;
            }
        }
        why = $"未知动作类型 {act["kind"]}";
        return null;
    }

    private static bool SameModelId(string a, string b)
    {
        static string Entry(string s) => s.Contains('.') ? s[(s.LastIndexOf('.') + 1)..] : s;
        return a == b || Entry(a) == Entry(b);
    }

    private static string DescribeRouteAction(JsonObject rk, JsonObject act)
    {
        string kind = act["kind"]!.GetValue<string>();
        string t = act["targetHandle"] is JsonValue tv && tv.TryGetValue(out int th)
            ? $"→{rk["creatures"]!.AsArray().FirstOrDefault(c => c!["handle"]!.GetValue<int>() == th)?["combatId"]?.ToJsonString() ?? "?"}" : "";
        string ch = act["choices"] is JsonArray ca && ca.Count > 0 ? $" choices={ca.ToJsonString()}" : "";
        if (kind == "PlayCard")
        {
            int h = act["cardHandle"]!.GetValue<int>();
            JsonNode? c = rk["cards"]!.AsArray().FirstOrDefault(c => c!["handle"]!.GetValue<int>() == h);
            return $"{c?["cardId"]?.GetValue<string>() ?? "?"}+{c?["upgradeLevel"]?.GetValue<int>() ?? 0}{t}{ch}";
        }
        if (kind == "UsePotion")
        {
            int slot = act["potionSlot"]!.GetValue<int>();
            string? p = (rk["player"]!["potionSlots"] as JsonArray) is { } ps && slot < ps.Count ? ps[slot]?.GetValue<string>() : null;
            return $"{p ?? "?"}@{slot}{t}{ch}";
        }
        return kind + ch;
    }

    // ---------------- 结局与摘要 ----------------

    private static int CountJsonPotions(JsonObject st)
        => (st["player"]?["potionSlots"] as JsonArray)?.Count(static p => p != null) ?? 0;

    private static Dictionary<string, object?> StateBrief(JsonObject st) => new()
    {
        ["hp"] = st["player"]?["currentHp"]?.GetValue<int>(),
        ["maxHp"] = st["player"]?["maxHp"]?.GetValue<int>(),
        ["gold"] = st["player"]?["gold"]?.GetValue<int>(),
        ["potions"] = (st["player"]?["potionSlots"] as JsonArray)?.Where(static p => p != null).Select(static p => p!.GetValue<string>()).ToList(),
    };

    private static Dictionary<string, object?> LiveBrief(CombatState? combat, Player player) => new()
    {
        ["hp"] = player.Creature.CurrentHp,
        ["maxHp"] = player.Creature.MaxHp,
        ["gold"] = player.Gold,
        ["potions"] = Enumerable.Range(0, player.PotionSlots.Count).Select(player.GetPotionAtSlotIndex).Where(static p => p != null).Select(static p => p!.Id.ToString()).ToList(),
    };

    /// <summary>
    /// 真游戏结局。hp/maxHp/gold/potions 取战斗结束那一刻（胜利时是 Hook.AfterCombatEnd 入口的快照，没有快照时取当前），
    /// 战后结算之后的值另记 after*。
    /// </summary>
    private static Dictionary<string, object?> LiveFinal(CombatState combat, Player player, HotCombatOutcome outcome, int usePotion,
        Dictionary<string, object?>? start, Dictionary<string, object?>? atEnd)
    {
        Dictionary<string, object?> after = LiveBrief(combat, player);
        Dictionary<string, object?> d = atEnd != null ? new(atEnd) : new(after);
        d["endSnapshot"] = atEnd != null;
        d["afterHp"] = after["hp"];
        d["afterMaxHp"] = after["maxHp"];
        d["afterGold"] = after["gold"];
        d["afterPotions"] = after["potions"];
        bool dead = outcome is HotCombatOutcome.Defeat or HotCombatOutcome.EventDefeat || player.Creature.CurrentHp <= 0;
        d["outcome"] = outcome.ToString();
        d["won"] = outcome == HotCombatOutcome.Victory && !dead;
        d["dead"] = dead;
        d["turn"] = player.PlayerCombatState?.TurnNumber;
        int startN = (start?["potions"] as List<string>)?.Count ?? 0;
        int endN = ((List<string>)d["potions"]!).Count;
        d["potionUseActions"] = usePotion;
        d["potionsUsed"] = Math.Max(usePotion, startN - endN);
        return d;
    }

    private static Dictionary<string, object?> RustFinal(JsonObject resp, JsonObject root, int prefixCount, JsonArray actions)
    {
        JsonObject st = resp["state"] as JsonObject ?? root;
        Dictionary<string, object?> d = StateBrief(st);
        string outcome = resp["outcome"]?.GetValue<string>() ?? "?";
        bool? won = resp["won"]?.GetValue<bool>();
        d["outcome"] = outcome;
        d["won"] = outcome == "CombatEnded" && won == true;
        int usePotion = actions.Take(prefixCount).Count(static a => a!["kind"]!.GetValue<string>() == "UsePotion");
        d["potionUseActions"] = usePotion;
        d["potionsUsed"] = Math.Max(usePotion, CountJsonPotions(root) - CountJsonPotions(st));
        return d;
    }

    private static string? OutcomeBrief(Dictionary<string, object?>? d)
        => d == null ? null : $"{((d.GetValueOrDefault("won") as bool?) == true ? "胜" : "负")}/{d.GetValueOrDefault("hp")}/{d.GetValueOrDefault("maxHp")}/p{d.GetValueOrDefault("potionsUsed")}/g{d.GetValueOrDefault("gold")}";

    private static string? ClaimBrief(JsonObject? c)
        => c == null ? null : $"{(c["won"]?.GetValue<bool>() == true ? "胜" : "负")}/{c["finalHp"]}/{c["maxHp"]}/p{c["potionsUsed"]}";

    private static void WriteStep(StreamWriter log, StepRecord rec, string source, string status, string? reason, List<string>? subst)
    {
        log.WriteLine(JsonSerializer.Serialize(new
        {
            route = rec.Tag, source, step = rec.Step, turn = rec.Turn, kind = rec.Kind, entity = rec.Entity,
            status, reason, rustOutcome = rec.RustOutcome, liveOutcome = rec.LiveOutcome,
            subst = subst ?? rec.SubstClasses.ToList(), other = rec.OtherClasses, book = rec.BookClasses.Count, costs = rec.CostDetails,
        }, LineJsonOpts));
    }

    /// <summary>第一处实质分歧存一个包：本步之前真游戏状态、本步请求（根 + 全部动作，可直接 sts2 step-host）、Rust 与真游戏的下一状态、差异。</summary>
    private static void SaveFirstDivergence(Options o, Stats stats, string routeDir, string work, StepRecord rec, int k)
    {
        string dir = Path.Combine(routeDir, $"first-div-s{k:D3}");
        Directory.CreateDirectory(dir);
        foreach ((string from, string to) in new[] { ("sk.json", "s_k.json"), ("req.json", "step-request.json"), ("rk1.json", "r_k1.json"), ("sk1.json", "s_k1.json") })
        {
            string p = Path.Combine(work, from);
            if (File.Exists(p) && (from != "sk1.json" || rec.Status == "compared"))
                File.Copy(p, Path.Combine(dir, to), true);
        }
        if (rec.Status == "compared")
        {
            DiffResult? d = RunDiff(o, Path.Combine(work, "rk1.json"), Path.Combine(work, "sk1.json"), stats);
            if (d != null) File.WriteAllText(Path.Combine(dir, "diff.json"), d.RawJson);
        }
        File.WriteAllText(Path.Combine(dir, "meta.json"), JsonSerializer.Serialize(rec, Pretty));
    }
}
