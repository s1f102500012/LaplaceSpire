using System.Diagnostics;
using System.Globalization;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using CombatSolver;
using CombatSolver.HotKernel;
using CombatSolver.HotSearch;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Players;

namespace OfflineSearchHarness;

/// <summary>
/// 同时间对比（--timed-versus）：同一个真实根，C# 求解器与 Rust（单次搜索 / 含逐回合重解）在同样的墙钟预算与线程数下
/// 各求解若干次，路线都交给同一个裁判（Rust 内核进程内回放 + v2 口径，<c>sts2 teacher-convert</c> / <c>sts2 solve</c> 的
/// finalOutcome）打分。设计见 <c>docs/TIMED-VERSUS-2026-12-01.md</c>。
///
/// - 根：恢复出的社区原局（<c>--bundles</c>），或守门语料的随机阵容（<c>--gatekeeper 列表文件</c>，按种子/phase/场次重新生成）。
///   开战后第 1 回合可操作时取根，真游戏不执行任何动作。每场按当时的真游戏状态写一份宿主请求（<c>requests/&lt;场&gt;.json</c>），
///   Rust 一律从这份请求导入，保证两边面对同一个局面。
/// - 预算：<c>--budgets-ms</c> 每一档 B。C# 用 <c>SearchPolicySnapshot.BudgetOverrideMilliseconds = B</c>（与「最长求解秒数」
///   同一条软预算路径，只是允许 1 秒以下）；Rust 用 <c>sts2 solve --total-ms B</c>（主求解 + 重解共用）。
///   硬停：B + 余量（默认 max(50 ms, B/10)）。C# 到时取消，用已发出的阶段性结果（stage 1 的可用路线）；没有就记无路线。
///   Rust 到时置取消标志，搜索交回手里最好的路线。
/// - 预热：开测前在第一场上跑 <c>--warmup</c> 次 C# 求解（不记录），JIT 冷启动不算进前几根；Rust 也先跑一次（暖文件缓存）。
/// - 重复：每场每档每个配置跑 <c>--repeats</c> 次，配置顺序按（场号 + 次序）轮转。
/// - 断点续跑：<c>results.jsonl</c> 逐条追加；重启时读已有行，（场，档，次，配置）都齐了的跳过。
/// </summary>
internal static class TimedVersusRunner
{
    private sealed class Options
    {
        public string Sts2 = "";
        public string OutDir = Path.GetFullPath("timed-versus-out");
        public string? BundlesDir;
        public HashSet<string>? OnlyTags;
        public string? GatekeeperList;
        public int[] BudgetsMs = [500, 3000, 30000];
        public int Repeats = 3;
        public int Dop = 4;
        public string[] Configs = ["cs", "rust-single", "rust-refine"];
        public int RefineTurns = 3;
        public double MainShare = 0.7;
        public int RefineLanes = 4;      // rust-prefine 的默认形态：第 1~3 回合末 + 1 路备选开局
        public int RefineOpenings = 1;
        public int HostRefineLanes = 3;  // rust-host：solve-host 只沿主路线（不支持开局候选）
        public int? GraceMs;
        public int Warmup = 2;
        public string PolicyDir = "";
        public int MaxTurns = 30;
    }

    private static readonly JsonSerializerOptions LineJson = new() { WriteIndented = false };
    // rust-prefine：sts2 solve 并行重解（--refine-mode parallel，路数 --refine-lanes、开局候选 --refine-openings）；
    // rust-host：sts2 solve-host（游戏内入口，现默认主求解 + 并行重解 3 回合）；rust-host-single：solve-host --no-refine（旧行为）。
    private static readonly string[] KnownConfigs = ["cs", "rust-single", "rust-refine", "rust-prefine", "rust-host", "rust-host-single"];

    private sealed record Source(string Tag, Func<MainLoopContext, Dictionary<string, object?>, CombatState> Start);

    public static int Run(string[] args)
    {
        Options o = new();
        for (int i = 0; i < args.Length; i++)
        {
            string key = args[i];
            string Next() => i + 1 < args.Length ? args[++i] : throw new ArgumentException($"{key} 缺少参数");
            switch (key)
            {
                case "--sts2": o.Sts2 = Path.GetFullPath(Next()); break;
                case "--out": o.OutDir = Path.GetFullPath(Next()); break;
                case "--bundles": o.BundlesDir = Path.GetFullPath(Next()); break;
                case "--only": o.OnlyTags = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries).ToHashSet(); break;
                case "--gatekeeper": o.GatekeeperList = Path.GetFullPath(Next()); break;
                case "--budgets-ms": o.BudgetsMs = Next().Split(',', StringSplitOptions.RemoveEmptyEntries).Select(x => int.Parse(x.Trim(), CultureInfo.InvariantCulture)).ToArray(); break;
                case "--repeats": o.Repeats = Math.Max(1, int.Parse(Next(), CultureInfo.InvariantCulture)); break;
                case "--dop": o.Dop = int.Parse(Next(), CultureInfo.InvariantCulture); break;
                case "--configs": o.Configs = Next().Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries); break;
                case "--refine-turns": o.RefineTurns = int.Parse(Next(), CultureInfo.InvariantCulture); break;
                case "--main-share": o.MainShare = double.Parse(Next(), CultureInfo.InvariantCulture); break;
                case "--refine-lanes": o.RefineLanes = int.Parse(Next(), CultureInfo.InvariantCulture); break;
                case "--refine-openings": o.RefineOpenings = int.Parse(Next(), CultureInfo.InvariantCulture); break;
                case "--host-refine-lanes": o.HostRefineLanes = int.Parse(Next(), CultureInfo.InvariantCulture); break;
                case "--grace-ms": o.GraceMs = int.Parse(Next(), CultureInfo.InvariantCulture); break;
                case "--warmup": o.Warmup = Math.Max(0, int.Parse(Next(), CultureInfo.InvariantCulture)); break;
                case "--policy-dir": o.PolicyDir = Path.GetFullPath(Next()); break;
                default: throw new ArgumentException($"--timed-versus 未知选项：{key}");
            }
        }
        if (!File.Exists(o.Sts2))
            throw new FileNotFoundException($"找不到 sts2：{o.Sts2}（用 --sts2 指定）");
        if ((o.BundlesDir == null) == (o.GatekeeperList == null))
            throw new ArgumentException("--bundles 与 --gatekeeper 必须二选一");
        foreach (string c in o.Configs)
        {
            if (!KnownConfigs.Contains(c))
                throw new ArgumentException($"--configs 只认 {string.Join(",", KnownConfigs)}：{c}");
        }
        if (o.BudgetsMs.Length == 0 || o.BudgetsMs.Any(b => b < 1))
            throw new ArgumentException("--budgets-ms 至少一档、每档 ≥ 1");
        if (o.PolicyDir == "")
            o.PolicyDir = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../../../tools/policy-lab/policies"));
        string prodPolicy = Path.Combine(o.PolicyDir, "prod.json");
        string prodBossPolicy = Path.Combine(o.PolicyDir, "prod-boss.json");
        if (!File.Exists(prodPolicy) || !File.Exists(prodBossPolicy))
            throw new FileNotFoundException($"找不到 {prodPolicy} / {prodBossPolicy}（用 --policy-dir 指定）");

        Directory.CreateDirectory(o.OutDir);
        foreach (string d in new[] { "requests", "work", "routes" })
            Directory.CreateDirectory(Path.Combine(o.OutDir, d));
        string resultsPath = Path.Combine(o.OutDir, "results.jsonl");
        HashSet<string> done = LoadDone(resultsPath);

        Console.WriteLine($"=== --timed-versus (budgets={string.Join(",", o.BudgetsMs)}ms, repeats={o.Repeats}, dop={o.Dop}, configs={string.Join(",", o.Configs)}, refineTurns={o.RefineTurns}, refineLanes={o.RefineLanes}, refineOpenings={o.RefineOpenings}, mainShare={o.MainShare.ToString(CultureInfo.InvariantCulture)}, grace={(o.GraceMs?.ToString(CultureInfo.InvariantCulture) ?? "max(50,B/10)")}, warmup={o.Warmup}, source={o.BundlesDir ?? o.GatekeeperList}) ===");
        Console.WriteLine($"sts2={o.Sts2} out={o.OutDir} policies={o.PolicyDir} 已有 {done.Count} 条");

        HarnessLog.TraceInit = false;
        HarnessLog.VerboseGameLog = false;
        HarnessLog.Language = "eng";
        MainLoopContext loop = new();
        GameBootstrap.EnsureBootstrapped(loop);
        RestoreRunner.InitModLogger(Path.Combine(o.OutDir, "logs"));
        // 模组默认设置，只改并行度；「最长求解秒数」留默认（C# 走 BudgetOverrideMilliseconds，不读它）。
        SolverSettings.ApplyForTesting(new SolverSettingsData
        {
            PerformanceMigrationVersion = SolverSettings.CurrentPerformanceMigrationVersion,
            SearchMaxDegreeOfParallelism = o.Dop,
            OnlineStatisticsEnabled = false,
            SearchCompletionNotificationsEnabled = false,
        });
        SolverSettingsSnapshot s0 = SolverSettings.Capture();
        Console.WriteLine($"settings: profile={s0.Profile} potion={s0.PotionPolicy} maxSolveS={s0.MaxCombatSolveSeconds} dop={s0.SearchMaxDegreeOfParallelism} adaptive={s0.AdaptiveEscalationEnabled} acceptableLoss={s0.AcceptableBattleHpLoss} stopAtAcceptable={s0.StopAtAcceptableBattleHpLoss} fixedBudget={UnattendedTestRunner.FixedSearchBudget} budgetOverride={UnattendedTestRunner.SearchBudgetOverrideMilliseconds?.ToString() ?? "-"}");

        List<Source> sources = o.BundlesDir != null ? BundleSources(o) : GatekeeperSources(o);
        Console.WriteLine($"根 {sources.Count} 个");
        var pending = sources.Select((s, i) => (s, i)).Where(x => !AllDone(o, done, x.s.Tag)).ToList();
        Console.WriteLine($"待跑 {pending.Count} 个");

        Stopwatch total = Stopwatch.StartNew();
        bool warmed = false;
        using StreamWriter results = new(resultsPath, append: true, new UTF8Encoding(false));
        try
        {
            foreach ((Source src, int fightIdx) in pending)
            {
                var common = new Dictionary<string, object?> { ["tag"] = src.Tag, ["fight"] = fightIdx, ["dop"] = o.Dop };
                try
                {
                    CombatState combat = src.Start(loop, common);
                    if (RealCombatDriver.GetLiveOutcome(combat) != HotCombatOutcome.Ongoing)
                        throw new InvalidOperationException("开局即结束");
                    Player player = LocalContext.GetMe(combat)!;
                    BattleDamageSnapshot damage = BattleDamageTracker.Observe(combat);
                    SolverSettingsSnapshot settings = SolverSettings.Capture();
                    SolverTheftPolicy? theft = SolverController.ResolveTheftPolicy(combat);
                    SearchPolicySnapshot policy0 = SolverController.CaptureSearchPolicy(settings, combat, includeTurnSetup: false, theftPolicy: theft);
                    CombatRootSnapshot root0 = CombatRootSnapshot.Capture(combat, settings.PredictPotionReward, settings.PotionThresholds);
                    CombatHotState rs = root0.HotRoot.RootState;
                    common["startHp"] = rs.Player.CurrentHp;
                    common["startMaxHp"] = rs.Player.MaxHp;
                    common["startPotions"] = VersusRunner.CountPotions(in rs);
                    common["roomType"] = root0.EncounterRoomType?.ToString();
                    common["theftPolicy"] = theft?.ToString();
                    RustKernelRequestDto? req = VersusRunner.BuildProdRequest(combat, player, damage, settings, policy0, root0,
                        $"timed-{src.Tag}-{Guid.NewGuid():N}", out _, out string? unsupported);
                    string? reqPath = null;
                    if (req != null)
                    {
                        reqPath = Path.Combine(o.OutDir, "requests", $"{src.Tag}.json");
                        File.WriteAllBytes(reqPath, JsonSerializer.SerializeToUtf8Bytes(req, RustKernelAbi.JsonOptions));
                    }
                    else
                    {
                        common["rustPolicyUnsupported"] = unsupported;
                    }

                    if (!warmed)
                    {
                        Warmup(o, combat, settings, theft, damage, reqPath, prodPolicy, prodBossPolicy);
                        warmed = true;
                    }

                    foreach (int budget in o.BudgetsMs)
                    {
                        int grace = o.GraceMs ?? Math.Max(50, budget / 10);
                        for (int rep = 1; rep <= o.Repeats; rep++)
                        {
                            int n = o.Configs.Length;
                            int shift = (fightIdx + rep) % n;
                            IEnumerable<string> order = o.Configs.Skip(shift).Concat(o.Configs.Take(shift));
                            foreach (string cfg in order)
                            {
                                if (done.Contains(Key(src.Tag, budget, rep, cfg)))
                                    continue;
                                var row = new Dictionary<string, object?>(common)
                                {
                                    ["budgetMs"] = budget,
                                    ["graceMs"] = grace,
                                    ["rep"] = rep,
                                    ["cfg"] = cfg,
                                };
                                string runKey = $"{src.Tag}-b{budget}-r{rep}";
                                GC.Collect();
                                GC.WaitForPendingFinalizers();
                                GC.Collect();
                                try
                                {
                                    if (cfg == "cs")
                                        SolveCs(o, combat, settings, theft, damage, budget, grace, reqPath, prodPolicy, runKey, row);
                                    else if (reqPath == null)
                                        row["status"] = "no_request";
                                    else if (cfg == "rust-host" || cfg == "rust-host-single")
                                        SolveRustHost(o, req!, budget, grace, prodPolicy, runKey, cfg, row);
                                    else
                                        SolveRustCli(o, reqPath, budget, grace, cfg is "rust-refine" or "rust-prefine" ? o.RefineTurns : 0, prodPolicy, prodBossPolicy, runKey, cfg, row);
                                }
                                catch (Exception ex)
                                {
                                    row["status"] = "error";
                                    row["error"] = $"{ex.GetType().Name}: {ex.Message}";
                                }
                                Finish(row, budget, grace);
                                results.WriteLine(JsonSerializer.Serialize(row, LineJson));
                                results.Flush();
                                done.Add(Key(src.Tag, budget, rep, cfg));
                                Console.WriteLine($"[timed] {src.Tag} B={budget} r{rep} {cfg}: {row.GetValueOrDefault("status")} won={row.GetValueOrDefault("won")} v2={row.GetValueOrDefault("v2Centi")} wall={row.GetValueOrDefault("wallMs")}ms | {total.Elapsed.TotalSeconds:F0}s");
                            }
                        }
                    }
                }
                catch (Exception ex)
                {
                    Exception r = ex;
                    while (r is TargetInvocationException or AggregateException && r.InnerException != null)
                        r = r.InnerException;
                    // 整场失败（恢复失败等）：每个（档，次，配置）记一条，续跑时不再重试。
                    foreach (int budget in o.BudgetsMs)
                    {
                        for (int rep = 1; rep <= o.Repeats; rep++)
                        {
                            foreach (string cfg in o.Configs)
                            {
                                if (done.Contains(Key(src.Tag, budget, rep, cfg)))
                                    continue;
                                var row = new Dictionary<string, object?>(common) { ["budgetMs"] = budget, ["rep"] = rep, ["cfg"] = cfg, ["status"] = "fight_error", ["error"] = $"{r.GetType().Name}: {r.Message}" };
                                results.WriteLine(JsonSerializer.Serialize(row, LineJson));
                                done.Add(Key(src.Tag, budget, rep, cfg));
                            }
                        }
                    }
                    results.Flush();
                    Console.WriteLine($"[timed] {src.Tag}: 整场失败 {r.GetType().Name}: {r.Message}");
                }
                finally
                {
                    RealCombatDriver.CleanupActiveRun();
                    BattleDamageTracker.Reset();
                }
            }
        }
        finally
        {
            RealCombatDriver.CleanupActiveRun();
        }
        Console.WriteLine($"done in {total.Elapsed.TotalSeconds:F1}s");
        return 0;
    }

    private static string Key(string tag, int budget, int rep, string cfg) => $"{tag}|{budget}|{rep}|{cfg}";

    private static HashSet<string> LoadDone(string path)
    {
        var set = new HashSet<string>();
        if (!File.Exists(path))
            return set;
        foreach (string line in File.ReadLines(path))
        {
            if (string.IsNullOrWhiteSpace(line))
                continue;
            try
            {
                JsonNode? n = JsonNode.Parse(line);
                string? tag = n?["tag"]?.GetValue<string>();
                int? b = n?["budgetMs"]?.GetValue<int>();
                int? rep = n?["rep"]?.GetValue<int>();
                string? cfg = n?["cfg"]?.GetValue<string>();
                if (tag != null && b != null && rep != null && cfg != null)
                    set.Add(Key(tag, b.Value, rep.Value, cfg));
            }
            catch (JsonException)
            {
                // 断电等留下的半行：忽略，这一条会重跑
            }
        }
        return set;
    }

    private static bool AllDone(Options o, HashSet<string> done, string tag)
        => o.BudgetsMs.All(b => Enumerable.Range(1, o.Repeats).All(r => o.Configs.All(c => done.Contains(Key(tag, b, r, c)))));

    /// <summary>撞时限 / 超出硬停的标记（以各自的求解墙钟为准）。</summary>
    private static void Finish(Dictionary<string, object?> row, int budget, int grace)
    {
        if (row.GetValueOrDefault("wallMs") is double w)
        {
            row["hitLimit"] = w >= 0.95 * budget;
            row["overHard"] = w > budget + grace;
        }
    }

    // ---------------- 根的来源 ----------------

    private static List<Source> BundleSources(Options o)
    {
        var list = new List<Source>();
        foreach (string dir in Directory.GetDirectories(o.BundlesDir!).OrderBy(d => d, StringComparer.Ordinal))
        {
            string tag = Path.GetFileName(dir);
            if (o.OnlyTags != null && !o.OnlyTags.Contains(tag))
                continue;
            if (!File.Exists(Path.Combine(dir, "replay", "checkpoint.json")))
                continue;
            list.Add(new Source(tag, (loop, row) =>
            {
                BundleRestorer.Restored r = BundleRestorer.Restore(loop, dir, fixOrder: true, Path.Combine(o.OutDir, "work", tag));
                row["character"] = r.CharacterId;
                row["encounter"] = r.EncounterId;
                if (r.ReadyReplayStatePath != null && !BundleRestorer.Turn1PilesMatch(r.Combat, r.ReadyReplayStatePath, out _))
                    BundleRestorer.FixTurn1Order(r.Combat, r.ReadyReplayStatePath, r.ReadyRunStatePath);
                row["turn1PilesMatch"] = r.ReadyReplayStatePath != null && BundleRestorer.Turn1PilesMatch(r.Combat, r.ReadyReplayStatePath, out _);
                r.Dispose();
                return r.Combat;
            }));
        }
        return list;
    }

    /// <summary>守门语料：列表文件每行「名字 种子 phase 生成场数 场次」（tools/lockstep-host/timed_versus.py gatekeeper-sample 写），按同样参数重新生成场景。</summary>
    private static List<Source> GatekeeperSources(Options o)
    {
        var cache = new Dictionary<(int, string, int), List<FuzzScenarioSpec>>();
        var list = new List<Source>();
        foreach (string raw in File.ReadLines(o.GatekeeperList!))
        {
            string line = raw.Trim();
            if (line.Length == 0 || line.StartsWith('#'))
                continue;
            string[] f = line.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries);
            if (f.Length < 5)
                throw new FormatException($"守门列表行格式不对：{line}");
            string name = f[0];
            int seed = int.Parse(f[1], CultureInfo.InvariantCulture);
            string phase = f[2];
            int generated = int.Parse(f[3], CultureInfo.InvariantCulture);
            int fight = int.Parse(f[4], CultureInfo.InvariantCulture);
            if (o.OnlyTags != null && !o.OnlyTags.Contains(name))
                continue;
            if (!cache.TryGetValue((seed, phase, generated), out List<FuzzScenarioSpec>? specs))
                cache[(seed, phase, generated)] = specs = FuzzScenarioGenerator.Generate(generated, seed, phase, o.MaxTurns);
            FuzzScenarioSpec spec = specs[fight];
            list.Add(new Source(name, (loop, row) =>
            {
                row["character"] = spec.Setup.CharacterId;
                row["encounter"] = spec.Setup.EncounterId;
                row["generatorTag"] = spec.Tag;
                BattleDamageTracker.Reset();
                return RealCombatDriver.StartCombat(loop, spec.Setup);
            }));
        }
        return list;
    }

    // ---------------- 预热 ----------------

    private static void Warmup(Options o, CombatState combat, SolverSettingsSnapshot settings, SolverTheftPolicy? theft,
        BattleDamageSnapshot damage, string? reqPath, string prodPolicy, string prodBossPolicy)
    {
        // 固定 3 秒一次：只用 0.5 秒预算预热时 JIT 分层编译还没升级完，实测第一根节点数只有热态的 1/8。
        const int warmBudget = 3000;
        Stopwatch sw = Stopwatch.StartNew();
        if (o.Configs.Contains("cs"))
        {
            for (int i = 0; i < o.Warmup; i++)
            {
                (CombatRootSnapshot root, SolverDisplayNames names, SearchPolicySnapshot policy) = VersusRunner.FreshRoot(combat, settings, theft);
                Stopwatch one = Stopwatch.StartNew();
                HotSearchCoordinator.Solve(root, names, damage, policy with { BudgetOverrideMilliseconds = warmBudget }, CancellationToken.None, null);
                Console.WriteLine($"[warmup] C# 第 {i + 1} 次 {one.Elapsed.TotalMilliseconds:F0} ms（预算 {warmBudget} ms，不记录）");
            }
        }
        if (reqPath != null && o.Configs.Any(c => c.StartsWith("rust", StringComparison.Ordinal)))
        {
            string outPath = Path.Combine(o.OutDir, "work", "warmup-rust.json");
            (int exit, _, double wall) = RunSts2(o.Sts2, ["solve", reqPath, "--policy", prodPolicy, "--boss-policy", prodBossPolicy,
                "--dop", o.Dop.ToString(CultureInfo.InvariantCulture), "--total-ms", "500", "--json"], outPath, 60_000);
            Console.WriteLine($"[warmup] Rust exit={exit} {wall:F0} ms（不记录）");
        }
        Console.WriteLine($"[warmup] 用时 {sw.Elapsed.TotalSeconds:F1}s");
    }

    // ---------------- C# ----------------

    private static void SolveCs(Options o, CombatState combat, SolverSettingsSnapshot settings, SolverTheftPolicy? theft,
        BattleDamageSnapshot damage, int budget, int grace, string? reqPath, string prodPolicy, string runKey, Dictionary<string, object?> row)
    {
        (CombatRootSnapshot root, SolverDisplayNames names, SearchPolicySnapshot policy) = VersusRunner.FreshRoot(combat, settings, theft);
        SearchPolicySnapshot timed = policy with { BudgetOverrideMilliseconds = budget };
        SolverResult? preliminary = null;
        using CancellationTokenSource cts = new();
        cts.CancelAfter(budget + grace);
        Stopwatch sw = Stopwatch.StartNew();
        SolverResult? res;
        string status;
        try
        {
            res = HotSearchCoordinator.Solve(root, names, damage, timed, cts.Token, null, r => preliminary = r);
            // 取消令牌只在部分位置抛异常，别处收到取消会照常交回当时的结果（实测 grace=0 时如此）：记成硬停。
            status = cts.IsCancellationRequested && sw.Elapsed.TotalMilliseconds >= budget + grace ? "hard_stop_returned" : "ok";
        }
        catch (OperationCanceledException)
        {
            res = preliminary;
            status = res != null ? "hard_stop_preliminary" : "hard_stop_none";
        }
        sw.Stop();
        row["wallMs"] = Math.Round(sw.Elapsed.TotalMilliseconds, 1);
        row["hardStopped"] = status != "ok";
        row["status"] = status;
        if (res == null)
            return;
        row["searchMs"] = Math.Round(res.TotalSearchElapsed > TimeSpan.Zero ? res.TotalSearchElapsed.TotalMilliseconds : res.Elapsed.TotalMilliseconds, 1);
        row["nodes"] = res.TotalExpandedNodes > 0 ? res.TotalExpandedNodes : res.ExpandedNodes;
        row["escalationStage"] = res.EscalationStage;
        row["limitReason"] = res.RequestBudget?.LimitReason.ToString();
        var cs = new Dictionary<string, object?>();
        VersusRunner.FillJudgeFromResult(cs, res);
        row["csJudgeWon"] = cs["judgeWon"];
        row["csJudgeHp"] = cs["judgeHp"];
        row["csJudgePotions"] = cs["judgePotions"];
        row["boundary"] = cs["boundary"];

        List<RustKernelActionTraceDto>? traces = VersusRunner.TracesFromPlan(res, out string? convErr);
        if (traces is null)
        {
            row["judgeStatus"] = "convert_failed";
            row["judgeError"] = convErr;
            return;
        }
        if (reqPath == null)
        {
            row["judgeStatus"] = "no_request";
            return;
        }
        string dir = Path.Combine(o.OutDir, "routes", "cs");
        Directory.CreateDirectory(dir);
        string tracePath = Path.Combine(dir, $"{runKey}.json");
        File.WriteAllText(tracePath, JsonSerializer.Serialize(new Dictionary<string, object?> { ["tag"] = row["tag"], ["traces"] = traces }, RustKernelAbi.JsonOptions));
        JudgeTraces(o, reqPath, tracePath, prodPolicy, row);
    }

    /// <summary>裁判：sts2 teacher-convert 把宿主轨迹解析成 Rust 动作并进程内回放，取 finalOutcome（v2，计价策略 = 生产策略 + 请求的 isNonFinalAct3Boss）。</summary>
    private static void JudgeTraces(Options o, string reqPath, string tracePath, string prodPolicy, Dictionary<string, object?> row)
    {
        string judgePath = Path.ChangeExtension(tracePath, ".judge.json");
        (int exit, string err, _) = RunSts2(o.Sts2, ["teacher-convert", reqPath, tracePath, "--policy", prodPolicy, "--json-out", judgePath], null, 120_000);
        if (exit != 0 || !File.Exists(judgePath))
        {
            row["judgeStatus"] = "judge_error";
            row["judgeError"] = $"exit={exit} {err.Trim()}";
            return;
        }
        JsonNode j = JsonNode.Parse(File.ReadAllText(judgePath))!;
        if (j["ok"]?.GetValue<bool>() != true)
        {
            row["judgeStatus"] = "replay_failed";
            row["judgeError"] = $"第 {j["failStep"]} 步：{j["failReason"]}";
            return;
        }
        row["judgeStatus"] = "ok";
        FillOutcome(row, j["finalOutcome"]);
    }

    private static void FillOutcome(Dictionary<string, object?> row, JsonNode? fo)
    {
        if (fo == null)
            return;
        row["won"] = fo["metricWon"]?.GetValue<bool>();
        row["finalHp"] = fo["finalHp"]?.GetValue<int>();
        row["potionsUsed"] = fo["potionsUsed"]?.GetValue<int>();
        row["replayOk"] = fo["replay"]?["ok"]?.GetValue<bool>();
        row["v2Centi"] = fo["metricV2"]?["adjustedCenti"]?.GetValue<long>();
    }

    // ---------------- Rust ----------------

    private static void SolveRustCli(Options o, string reqPath, int budget, int grace, int refineTurns, string prodPolicy, string prodBossPolicy,
        string runKey, string cfg, Dictionary<string, object?> row)
    {
        string dir = Path.Combine(o.OutDir, "routes", cfg);
        Directory.CreateDirectory(dir);
        string outPath = Path.Combine(dir, $"{runKey}.json");
        var args = new List<string>
        {
            "solve", reqPath, "--policy", prodPolicy, "--boss-policy", prodBossPolicy,
            "--dop", o.Dop.ToString(CultureInfo.InvariantCulture),
            "--total-ms", budget.ToString(CultureInfo.InvariantCulture),
            "--grace-ms", grace.ToString(CultureInfo.InvariantCulture),
            "--json",
        };
        if (refineTurns > 0)
        {
            args.AddRange(["--refine-turns", refineTurns.ToString(CultureInfo.InvariantCulture),
                "--main-share", o.MainShare.ToString(CultureInfo.InvariantCulture)]);
            if (cfg == "rust-prefine")
            {
                args.AddRange(["--refine-mode", "parallel",
                    "--refine-lanes", o.RefineLanes.ToString(CultureInfo.InvariantCulture),
                    "--refine-openings", o.RefineOpenings.ToString(CultureInfo.InvariantCulture)]);
            }
        }
        // 子进程看门：硬停之后再给 30 秒（求解收尾、回放打分、写输出），还不退出就杀掉记 host_timeout。
        (int exit, string err, double wall) = RunSts2(o.Sts2, args, outPath, budget + grace + 30_000);
        row["processWallMs"] = Math.Round(wall, 1);
        if (exit == int.MinValue)
        {
            row["status"] = "host_timeout";
            return;
        }
        if (exit != 0 || !File.Exists(outPath))
        {
            row["status"] = "process_error";
            row["error"] = $"exit={exit} {err.Trim()}";
            return;
        }
        JsonNode j = JsonNode.Parse(File.ReadAllText(outPath))!;
        JsonNode? t = j["timing"];
        bool hard = t?["hardStopped"]?.GetValue<bool>() == true;
        row["status"] = hard ? "hard_stop" : "ok";
        row["hardStopped"] = hard;
        row["wallMs"] = t?["wallMs"]?.GetValue<double>();
        row["mainBudgetMs"] = t?["mainBudgetMs"]?.GetValue<double>();
        row["mainWallMs"] = t?["mainWallMs"]?.GetValue<double>();
        row["stoppedBy"] = t?["stoppedBy"]?.GetValue<string>();
        row["refineSolves"] = j["refine"]?["solves"]?.GetValue<int>();
        row["refineRounds"] = j["refine"]?["rounds"]?.GetValue<int>();
        row["criticalPathNodes"] = j["refine"]?["criticalPathNodes"]?.GetValue<long>();
        row["nodes"] = j["nodesExpandedTotal"]?.GetValue<long>() ?? j["nodesExpanded"]?.GetValue<long>();
        row["termination"] = j["stats"]?["termination"]?.GetValue<string>();
        row["searchMs"] = j["stats"]?["elapsedMs"]?.GetValue<double>();
        row["bossPolicy"] = j["bossPolicy"]?.GetValue<bool>();
        row["judgeStatus"] = "ok";
        FillOutcome(row, j["finalOutcome"]);
    }

    /// <summary>
    /// 游戏内入口的对照（可选配置 rust-host / rust-host-single）：<c>sts2 solve-host</c>，请求的软预算改成 B、整体超时照游戏内 B + 5 秒。
    /// rust-host 用 solve-host 的默认（主求解 + 并行重解 3 回合，共用 B，主求解占 --main-share，硬停 B + grace）；
    /// rust-host-single 加 --no-refine（单次搜索、没有硬停，旧行为）。路线同样交给 teacher-convert 裁判。
    /// </summary>
    private static void SolveRustHost(Options o, RustKernelRequestDto req, int budget, int grace, string prodPolicy, string runKey, string cfg, Dictionary<string, object?> row)
    {
        string dir = Path.Combine(o.OutDir, "routes", cfg);
        Directory.CreateDirectory(dir);
        RustKernelRequestDto timed = req with
        {
            SearchBudgetMilliseconds = budget,
            OverallTimeoutMilliseconds = budget + 5_000,
            Policy = req.Policy with { SoftTimeBudgetMilliseconds = budget },
        };
        string reqPath = Path.Combine(dir, $"{runKey}.request.json");
        string respPath = Path.Combine(dir, $"{runKey}.response.json");
        File.WriteAllBytes(reqPath, JsonSerializer.SerializeToUtf8Bytes(timed, RustKernelAbi.JsonOptions));
        var hostArgs = new List<string> { "solve-host", reqPath, "-o", respPath };
        if (cfg == "rust-host-single")
            hostArgs.Add("--no-refine");
        else
            hostArgs.AddRange(["--refine-turns", o.RefineTurns.ToString(CultureInfo.InvariantCulture),
                "--refine-lanes", o.HostRefineLanes.ToString(CultureInfo.InvariantCulture),
                "--main-share", o.MainShare.ToString(CultureInfo.InvariantCulture),
                "--grace-ms", grace.ToString(CultureInfo.InvariantCulture)]);
        (int exit, string err, double wall) = RunSts2(o.Sts2, hostArgs, null, budget + 5_000 + 30_000);
        row["processWallMs"] = Math.Round(wall, 1);
        var m = System.Text.RegularExpressions.Regex.Match(err, @"solve_wall_ms=([0-9.]+)");
        if (m.Success)
            row["wallMs"] = double.Parse(m.Groups[1].Value, CultureInfo.InvariantCulture);
        if (exit == int.MinValue)
        {
            row["status"] = "host_timeout";
            return;
        }
        if (exit != 0 || !File.Exists(respPath))
        {
            row["status"] = "process_error";
            row["error"] = $"exit={exit} {err.Trim()}";
            return;
        }
        JsonNode j = JsonNode.Parse(File.ReadAllText(respPath))!;
        string outcome = j["outcome"]?.GetValue<string>() ?? "?";
        JsonNode? result = j["result"];
        if (outcome != "Succeeded" || result == null)
        {
            row["status"] = "rust_failed";
            row["error"] = $"{outcome} {j["failureCode"]} {j["error"]}";
            return;
        }
        row["status"] = "ok";
        row["hardStopped"] = false;
        row["nodes"] = result["expandedNodes"]?.GetValue<long>();
        row["searchMs"] = result["searchElapsedMilliseconds"]?.GetValue<double>();
        string tracePath = Path.Combine(dir, $"{runKey}.json");
        File.WriteAllText(tracePath, new JsonObject { ["tag"] = (string?)row["tag"], ["traces"] = result["actions"]!.DeepClone() }.ToJsonString());
        JudgeTraces(o, reqPath, tracePath, prodPolicy, row);
    }

    /// <summary>跑一次 sts2 子进程；stdoutPath 给出时标准输出写进文件。超时杀掉，返回 exit = int.MinValue。</summary>
    private static (int Exit, string Stderr, double WallMs) RunSts2(string sts2, IEnumerable<string> args, string? stdoutPath, int timeoutMs)
    {
        var psi = new ProcessStartInfo(sts2)
        {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
        };
        foreach (string a in args)
            psi.ArgumentList.Add(a);
        Stopwatch sw = Stopwatch.StartNew();
        using Process p = Process.Start(psi)!;
        Task<string> so = p.StandardOutput.ReadToEndAsync();
        Task<string> se = p.StandardError.ReadToEndAsync();
        if (!p.WaitForExit(timeoutMs))
        {
            try { p.Kill(entireProcessTree: true); } catch (InvalidOperationException) { }
            p.WaitForExit();
            return (int.MinValue, $"超过 {timeoutMs} ms 未退出，已杀掉", sw.Elapsed.TotalMilliseconds);
        }
        p.WaitForExit();
        sw.Stop();
        string stdout = so.Result;
        if (stdoutPath != null)
            File.WriteAllText(stdoutPath, stdout);
        return (p.ExitCode, se.Result, sw.Elapsed.TotalMilliseconds);
    }
}
