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
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Runs;

namespace OfflineSearchHarness;

/// <summary>
/// 在随机生成的场景上回放给定路线（--replay-scenario-routes）：与 --replay-routes 相同（映射、逐步比较、结局），
/// 只是真游戏一侧不恢复社区对局包，而是按 <c>--fights/--seed/--phase/--max-turns</c> 与场号重建 --versus / --lockstep
/// 用的同一个随机场景（<see cref="FuzzScenarioGenerator"/> + <see cref="RealCombatDriver.StartCombat"/>）。
///
/// 路线文件：<c>{"routes":[{name, source, scenario:{fights, seed, phase, maxTurns, index} 或 {spec: 规格文件绝对路径}, root, actions, claim}]}</c>，
/// 给 <c>spec</c> 时真游戏用 --versus --specs 的同一个建局函数（<see cref="VersusRunner.StartSpecCombat"/>）。
/// <c>root</c> 是平铺的宿主请求（同 batch_bench.py prepare-host），<c>actions</c> 是 Rust 的 PlannedAction（柄号对应 root 导入后的状态），
/// 由 <c>tools/lockstep-host/scenario_routes.py</c> 从 --versus 的 <c>rustroute</c> / <c>requests</c> 生成。
///
/// 单条路线的流程是 RouteReplay.cs 的 <c>ReplayOne</c> 的副本（只换了开局一段，另加战斗结束那一刻的牌堆快照）；
/// RouteReplay.cs 正由另一分支修改，这里不动它，合并后可以把开局抽成参数、删掉副本。
/// 另外在 <c>Hook.AfterCombatEnd</c> 入口记真游戏的手牌、各牌堆张数、星、能量、金币（<c>livePilesAtEnd</c>），
/// 与 Rust 最后一步的同形摘要（<c>rustPilesAtEnd</c>）并排，供判断终局牌堆 / 星的分歧谁对。
/// </summary>
internal static partial class RustLockstepFuzzer
{
    private const string PileHarmonyId = "OfflineSearchHarness.ScenarioRoutes.Piles";
    private static Player? _pileWatchPlayer;
    private static Dictionary<string, object?>? _pileSnapshot;
    private static readonly Dictionary<string, List<FuzzScenarioSpec>> ScenarioCache = new(StringComparer.Ordinal);

    private static void AfterCombatEndPilePrefix()
    {
        if (_pileWatchPlayer is { } p && _pileSnapshot == null)
            _pileSnapshot = PileBrief(p);
    }

    private static Harmony PatchCombatEndPiles()
    {
        MethodInfo target = typeof(Hook).GetMethod("AfterCombatEnd", BindingFlags.Static | BindingFlags.Public)
            ?? throw new MissingMethodException("Hook.AfterCombatEnd");
        MethodInfo prefix = typeof(RustLockstepFuzzer).GetMethod(nameof(AfterCombatEndPilePrefix), BindingFlags.Static | BindingFlags.NonPublic)!;
        Harmony h = new(PileHarmonyId);
        h.Patch(target, prefix: new HarmonyMethod(prefix) { priority = Priority.First });
        return h;
    }

    private static string CardName(CardModel c) => c.Id.Entry + (c.CurrentUpgradeLevel > 0 ? "+" + c.CurrentUpgradeLevel : "");

    private static Dictionary<string, object?>? PileBrief(Player player)
    {
        PlayerCombatState? pcs = player.PlayerCombatState;
        if (pcs == null)
            return null;
        return new Dictionary<string, object?>
        {
            ["hand"] = pcs.Hand.Cards.Select(CardName).ToList(),
            ["draw"] = pcs.DrawPile.Cards.Count,
            ["discard"] = pcs.DiscardPile.Cards.Count,
            ["exhaust"] = pcs.ExhaustPile.Cards.Count,
            ["play"] = pcs.PlayPile.Cards.Select(CardName).ToList(),
            ["stars"] = pcs.Stars,
            ["energy"] = pcs.Energy,
            ["gold"] = player.Gold,
            ["hp"] = player.Creature.CurrentHp,
        };
    }

    private static Dictionary<string, object?> RustPileBrief(JsonObject st)
    {
        JsonObject p = st["player"]!.AsObject();
        var byHandle = new Dictionary<int, string>();
        if (st["cards"] is JsonArray cards)
        {
            foreach (JsonNode? c in cards)
            {
                if (c?["handle"] is JsonNode h)
                {
                    string id = c["cardId"]?.GetValue<string>() ?? "?";
                    id = id.Contains('.') ? id[(id.LastIndexOf('.') + 1)..] : id;
                    int up = c["upgradeLevel"]?.GetValue<int>() ?? 0;
                    byHandle[h.GetValue<int>()] = id + (up > 0 ? "+" + up : "");
                }
            }
        }
        List<string> Names(string key) => (p[key] as JsonArray)?.Select(x => byHandle.GetValueOrDefault(x!.GetValue<int>(), $"#{x}")).ToList() ?? [];
        int Count(string key) => (p[key] as JsonArray)?.Count ?? 0;
        return new Dictionary<string, object?>
        {
            ["hand"] = Names("handHandles"),
            ["draw"] = Count("drawHandles"),
            ["discard"] = Count("discardHandles"),
            ["exhaust"] = Count("exhaustHandles"),
            ["play"] = Names("playHandles"),
            ["stars"] = p["stars"]?.ToString(),
            ["energy"] = p["energy"]?.ToString(),
            ["gold"] = p["gold"]?.ToString(),
            ["hp"] = p["currentHp"]?.ToString(),
        };
    }

    private static FuzzScenarioSpec ScenarioFor(JsonObject scen)
    {
        int fights = scen["fights"]?.GetValue<int>() ?? 50;
        int seed = scen["seed"]!.GetValue<int>();
        string phase = scen["phase"]?.GetValue<string>() ?? "all";
        int maxTurns = scen["maxTurns"]?.GetValue<int>() ?? 30;
        int index = scen["index"]!.GetValue<int>();
        string key = $"{fights}|{seed}|{phase}|{maxTurns}";
        if (!ScenarioCache.TryGetValue(key, out List<FuzzScenarioSpec>? list))
            ScenarioCache[key] = list = FuzzScenarioGenerator.Generate(fights, seed, phase, maxTurns).ToList();
        return list[index];
    }

    public static int RunReplayScenarioRoutes(string[] args)
    {
        ReplayOptions ro = new();
        for (int i = 0; i < args.Length; i++)
        {
            string key = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{key} 缺少参数");
            switch (key)
            {
                case "--routes": ro.RoutesFile = Path.GetFullPath(Next()); break;
                case "--sts2": ro.Sts2 = Path.GetFullPath(Next()); break;
                case "--ignore-file": ro.IgnoreFile = Path.GetFullPath(Next()); break;
                case "--out": ro.OutDir = Path.GetFullPath(Next()); break;
                case "--only": ro.Only = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                case "--sources": ro.Sources = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                case "--max-steps": ro.MaxSteps = Math.Max(1, int.Parse(Next())); break;
                default: throw new ArgumentException($"--replay-scenario-routes 未知选项：{key}");
            }
        }
        if (!File.Exists(ro.RoutesFile)) throw new FileNotFoundException($"找不到路线文件：{ro.RoutesFile}（用 --routes 指定）");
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
        Console.WriteLine($"=== --replay-scenario-routes routes={routes.Count} out={ro.OutDir} ===");
        Console.WriteLine($"sts2={ro.Sts2} ignore={ro.IgnoreFile ?? "(无)"}");
        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        InitReplayModLogger(Path.Combine(ro.OutDir, "logs"));

        Stats stats = new();
        Stopwatch total = Stopwatch.StartNew();
        Harmony endPatch = PatchCombatEnd();
        Harmony pilePatch = PatchCombatEndPiles();
        using StreamWriter results = new(Path.Combine(ro.OutDir, "results.jsonl"), append: false, new UTF8Encoding(false));
        using StreamWriter stepLog = new(Path.Combine(ro.OutDir, "steps.jsonl"), append: false, new UTF8Encoding(false));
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
                Dictionary<string, object?> row = ReplayScenarioOne(o, ro, loop, route, idx, stats, work, stepLog);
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
            pilePatch.UnpatchAll(PileHarmonyId);
            endPatch.UnpatchAll(EndHarmonyId);
        }
        Console.WriteLine($"done ran={ran} in {total.Elapsed.TotalSeconds:F1}s rust_calls={stats.RustCalls}");
        return 0;
    }

    // ---------------- 单条路线（RouteReplay.cs ReplayOne 的副本，只换开局） ----------------

    private static Dictionary<string, object?> ReplayScenarioOne(Options o, ReplayOptions ro, MainLoopContext loop, JsonObject route, int idx,
        Stats stats, string work, StreamWriter stepLog)
    {
        string name = route["name"]!.GetValue<string>();
        string source = route["source"]!.GetValue<string>();
        JsonObject scen = route["scenario"]!.AsObject();
        string? specPath = scen["spec"]?.GetValue<string>();
        string bundle = specPath != null ? Path.GetFileName(specPath) : $"{scen["seed"]}#{scen["index"]}";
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
            // ---- 真游戏：按种子与场号重建随机场景（与 --versus / --lockstep 同一个生成器），第 1 回合可操作时开始 ----
            CombatState combat;
            if (specPath != null)
            {
                // 规格文件场景（--versus --specs）：与 --versus 同一个建局函数。
                combat = VersusRunner.StartSpecCombat(loop, specPath, name, Path.Combine(work, "evidence"), row);
                row["scenarioTag"] = Path.GetFileNameWithoutExtension(specPath);
            }
            else
            {
                FuzzScenarioSpec spec = ScenarioFor(scen);
                row["scenarioTag"] = spec.Tag;
                BattleDamageTracker.Reset();
                combat = RealCombatDriver.StartCombat(loop, spec.Setup);
            }
            if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
                throw new InvalidOperationException("恢复后开局即结束");
            Player player = LocalContext.GetMe(combat)!;
            row["liveStart"] = LiveBrief(combat, player);
            _endWatchPlayer = player;
            _endSnapshot = null;
            _pileWatchPlayer = player;
            _pileSnapshot = null;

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
            row["livePilesAtEnd"] = _pileSnapshot;
            row["livePilesAfter"] = PileBrief(player);
            row["rustPilesAtEnd"] = rustLast?["state"] is JsonObject rs ? RustPileBrief(rs) : null;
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
            _pileWatchPlayer = null;
            VersusRunner.DisposeSpecScope();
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
}
